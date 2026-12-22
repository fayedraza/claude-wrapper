"""Keeping MCP server credentials out of error messages and logs (Story 4.1a).

`secret_parts` lists every configured value that could carry a credential,
and the parts of one that could appear on their own (the token after
`Bearer `, a value after `=` in an argument, URL userinfo and query
values), plus their URL-encoded forms. `scrub` replaces them.

The values of every configured server seen are kept in a registry for the
life of the process, and a log-record factory scrubs every record (message,
arguments and exception text) of every logger -- including `mcp.*`,
`httpx*` and `httpcore*` child loggers -- before any handler sees it.
"""

from __future__ import annotations

import logging
import re
import threading
import traceback
from collections.abc import Iterable
from urllib.parse import parse_qsl, quote, quote_plus, unquote, urlsplit

HIDDEN = "[hidden]"
# Below this length a value from args, command or url is too likely to be
# an ordinary word to be worth hiding. Env and header values have no floor.
_MIN_PLAIN_CHARS = 4
_AUTH_SCHEMES = re.compile(r"^\s*(bearer|basic|token)\s+(.+)$", re.IGNORECASE)


def _with_encoded(values: Iterable[str]) -> set[str]:
    out: set[str] = set()
    for value in values:
        if not value:
            continue
        out.add(value)
        for encoded in (quote(value, safe=""), quote_plus(value, safe=""), unquote(value)):
            if encoded:
                out.add(encoded)
    return out


def _url_parts(url: str) -> list[str]:
    parts: list[str] = []
    try:
        split = urlsplit(url)
    except ValueError:
        return parts
    if split.username:
        parts.append(split.username)
    if split.password:
        parts.append(split.password)
    if "@" in split.netloc:
        parts.append(split.netloc.rsplit("@", 1)[0])
    if split.query:
        parts.append(split.query)
        parts.extend(value for _, value in parse_qsl(split.query, keep_blank_values=False))
    return parts


def secret_parts(
    *,
    command: str = "",
    args: Iterable[str] = (),
    env: Iterable[str] = (),
    url: str = "",
    headers: Iterable[str] = (),
) -> tuple[str, ...]:
    """Every value to hide for one server, longest first."""
    unfloored: list[str] = []
    for value in [*env, *headers]:
        unfloored.append(value)
        match = _AUTH_SCHEMES.match(value)
        if match:
            unfloored.append(match.group(2).strip())
    floored: list[str] = [command, url, *_url_parts(url)]
    for arg in args:
        floored.append(arg)
        if "=" in arg:
            floored.append(arg.split("=", 1)[1])
        match = _AUTH_SCHEMES.match(arg)
        if match:
            floored.append(match.group(2).strip())
    values = _with_encoded(v.strip() for v in unfloored) | {
        v for v in _with_encoded(v.strip() for v in floored) if len(v) >= _MIN_PLAIN_CHARS
    }
    return tuple(sorted(values, key=len, reverse=True))


def scrub(text: str, secrets: Iterable[str]) -> str:
    """`text` with every secret replaced. A value shorter than four
    characters is only replaced where it stands alone, so a one-character
    env value doesn't eat digits out of ordinary words."""
    for value in secrets:
        if not value or value not in text:
            continue
        if len(value) < _MIN_PLAIN_CHARS:
            text = re.sub(rf"(?<![A-Za-z0-9]){re.escape(value)}(?![A-Za-z0-9])", HIDDEN, text)
        else:
            text = text.replace(value, HIDDEN)
    return text


# ---- registry and logging ----------------------------------------------

_registry: dict[str, tuple[str, ...]] = {}
_all: tuple[str, ...] = ()
_lock = threading.Lock()


def register(owner: str, secrets: Iterable[str]) -> None:
    """Remember `owner`'s secrets (one project's configured servers),
    replacing what it registered before."""
    global _all
    with _lock:
        _registry[owner] = tuple(secrets)
        _all = tuple(sorted({s for values in _registry.values() for s in values}, key=len, reverse=True))


def known_secrets() -> tuple[str, ...]:
    return _all


def scrub_known(text: str) -> str:
    secrets = _all
    return scrub(text, secrets) if secrets else text


_previous_factory = logging.getLogRecordFactory()


def _scrubbing_factory(*args, **kwargs) -> logging.LogRecord:
    record = _previous_factory(*args, **kwargs)
    secrets = _all
    if not secrets:
        return record
    try:
        message = record.getMessage()
    except Exception:  # noqa: BLE001 -- a malformed record is left to logging
        return record
    cleaned = scrub(message, secrets)
    if cleaned != message:
        record.msg, record.args = cleaned, ()
    if record.exc_info and record.exc_info[1] is not None:
        text = "".join(traceback.format_exception(*record.exc_info)).rstrip("\n")
        cleaned_text = scrub(text, secrets)
        if cleaned_text != text:
            # Formatters print `exc_text` as-is once it is set.
            record.exc_text, record.exc_info = cleaned_text, None
    elif record.exc_text:
        record.exc_text = scrub(record.exc_text, secrets)
    if record.stack_info:
        record.stack_info = scrub(record.stack_info, secrets)
    return record


def install() -> None:
    """Scrub every log record from now on. Idempotent."""
    if logging.getLogRecordFactory() is not _scrubbing_factory:
        logging.setLogRecordFactory(_scrubbing_factory)


install()
