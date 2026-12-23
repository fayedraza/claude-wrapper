"""List the tools of the developer's configured MCP servers (Story 4.1a).

Each server Claude Code would start (see `config.py`) is started or
connected once, all in parallel, with a timeout each; its tools' names,
descriptions and annotations are read and it is stopped again straight
away, timeouts included (a stdio server's whole process group is stopped,
see `stdio.py`). A server the policy blocks, Claude Code hasn't approved,
or whose config can't be used is reported without ever being started.

Results are cached per project and server: a listing for 10 minutes, a
failure for 30 seconds, and a changed config is listed again. Concurrent
requests for the same server share one start. A failure's reason is
scrubbed of every configured value that could carry a credential.

`known_servers` reports the same records from config and the cache only,
never starting anything (for Pre-Flight). Agents call tools through
`runtime.py` (Story 4.1b), which reuses `open_session`.
"""

from __future__ import annotations

import asyncio
import hashlib
import tempfile
import threading
import time
import unicodedata
from collections.abc import AsyncIterator
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import anyio
import httpx
from mcp import ClientSession, McpError, StdioServerParameters
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client

from . import scrub
from .config import BLOCKED_REASON, load_server_configs
from .models import ConfiguredServer, ServerConfig, ServerTool
from .stdio import stdio_group_client

START_TIMEOUT_SECONDS = 15.0
CACHE_SECONDS = 600.0
FAILURE_CACHE_SECONDS = 30.0
# How long a result is still shown in Pre-Flight (never used to skip a start).
DISPLAY_SECONDS = 3600.0
MAX_TOOL_PAGES = 20
MAX_DESCRIPTION_CHARS = 500
_MAX_REASON_CHARS = 200

NOT_APPROVED_REASON = "Not approved in Claude Code yet"


# ---- text --------------------------------------------------------------


def clean_text(text: str) -> str:
    """Collapse whitespace and control/format characters to single spaces."""
    chars = [" " if c.isspace() or unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") else c for c in text]
    return " ".join("".join(chars).split())


def _cap(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _seconds(value: float) -> str:
    return "1 second" if value == 1 else f"{value:g} seconds"


def _leaves(exc: BaseException) -> list[BaseException]:
    if isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        return [leaf for inner in exc.exceptions for leaf in _leaves(inner)]
    return [exc]


def _one_reason(exc: BaseException, timeout: float) -> str:
    if isinstance(exc, TimeoutError):
        return f"it didn't respond within {_seconds(timeout)}"
    if isinstance(exc, FileNotFoundError):
        return "its command wasn't found"
    if isinstance(exc, PermissionError):
        return "its command can't be run (permission denied)"
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return f"the server answered HTTP {code}" + (" (check its credentials)" if code in (401, 403) else "")
    if isinstance(exc, httpx.ConnectError):
        return "couldn't connect to the server"
    if isinstance(exc, httpx.HTTPError):
        return f"connection failed ({type(exc).__name__})"
    if isinstance(exc, McpError):
        return str(exc) or "the server reported an error"
    detail = str(exc).strip()
    return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__


def failure_reason(exc: BaseException, config: ServerConfig, timeout: float) -> str:
    """A short, plain reason for a failed start: every distinct leaf of an
    exception group, with every configured value that could carry a
    credential replaced."""
    reasons = list(dict.fromkeys(clean_text(_one_reason(leaf, timeout)) for leaf in _leaves(exc)))
    reason = "; ".join(reasons)
    reason = scrub.scrub(reason, config.secrets)
    return _cap(scrub.scrub_known(reason), _MAX_REASON_CHARS)


# ---- connecting --------------------------------------------------------


def _http_client(headers: dict[str, str], timeout: float, auth: httpx.Auth | None = None) -> httpx.AsyncClient:
    """An httpx client with the MCP SDK's defaults. The helper is private
    to the SDK, so fall back to the same settings if it moves."""
    try:
        from mcp.shared._httpx_utils import create_mcp_http_client
    except ImportError:
        return httpx.AsyncClient(headers=headers, timeout=httpx.Timeout(timeout), follow_redirects=True, auth=auth)
    return create_mcp_http_client(headers=headers, timeout=httpx.Timeout(timeout), auth=auth)


@asynccontextmanager
async def open_session(
    config: ServerConfig, timeout: float = START_TIMEOUT_SECONDS, call_timeout: float | None = None
) -> AsyncIterator[ClientSession]:
    """An initialized session with one server. A stdio server's process
    group is stopped when the context exits, however it exits. Its stderr
    is discarded, never logged. `timeout` limits starting or connecting;
    `call_timeout` (default: the same) each request after that. Story
    4.3f: a remote server's `auth` (an OAuth sign-in) goes with its HTTP
    requests."""
    read_timeout = timedelta(seconds=call_timeout if call_timeout is not None else timeout)
    if config.kind == "stdio":
        params = StdioServerParameters(
            command=config.command, args=list(config.args), env=dict(config.env), cwd=config.cwd
        )
        with tempfile.TemporaryFile("w+") as errlog:
            async with (
                stdio_group_client(params, errlog) as (read, write),
                ClientSession(read, write, read_timeout_seconds=read_timeout) as session,
            ):
                with anyio.fail_after(timeout):
                    await session.initialize()
                yield session
        return
    headers = dict(config.headers)
    # An HTTP request must be allowed to last as long as a call may.
    http_timeout = max(timeout, call_timeout or 0.0)
    if config.kind == "sse":
        async with (
            sse_client(config.url, headers=headers, timeout=http_timeout, auth=config.auth) as (read, write),
            ClientSession(read, write, read_timeout_seconds=read_timeout) as session,
        ):
            with anyio.fail_after(timeout):
                await session.initialize()
            yield session
        return
    if config.kind == "http":
        async with (
            _http_client(headers, http_timeout, config.auth) as http_client,
            streamable_http_client(config.url, http_client=http_client) as (read, write, _),
            ClientSession(read, write, read_timeout_seconds=read_timeout) as session,
        ):
            with anyio.fail_after(timeout):
                await session.initialize()
            yield session
        return
    raise ValueError(f"unsupported server type {config.kind!r}")


@dataclass(frozen=True)
class ToolListing:
    tools: list[ServerTool]
    # More pages were left when the page cap was reached.
    truncated: bool = False


async def list_tools(config: ServerConfig, timeout: float = START_TIMEOUT_SECONDS) -> ToolListing:
    tools: dict[str, ServerTool] = {}
    truncated = False
    # The outer limit is a last resort: the inner ones end a stuck start
    # cleanly, so the server is stopped by the normal shutdown path.
    with anyio.fail_after(timeout * 2 + 5):
        async with open_session(config, timeout) as session:
            cursor: str | None = None
            for page in range(MAX_TOOL_PAGES):
                with anyio.fail_after(timeout):
                    result = await session.list_tools(cursor)
                for tool in result.tools:
                    name = clean_text(tool.name)
                    if not name or name in tools:
                        continue
                    read_only = bool(tool.annotations and tool.annotations.readOnlyHint is True)
                    description = _cap(clean_text(tool.description or ""), MAX_DESCRIPTION_CHARS)
                    tools[name] = ServerTool(name=name, description=description, can_make_changes=not read_only)
                cursor = result.nextCursor
                if not cursor:
                    break
                if page == MAX_TOOL_PAGES - 1:
                    truncated = True
    return ToolListing(list(tools.values()), truncated)


# ---- cache -------------------------------------------------------------


@dataclass(frozen=True)
class _Entry:
    fingerprint: str
    usable_until: float
    shown_until: float
    listing: ToolListing
    reason: str | None


_Key = tuple[str, str, str]  # (project, scope, server name)
_cache: dict[_Key, _Entry] = {}
_cache_lock = threading.Lock()
_inflight: dict[_Key, threading.Lock] = {}


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()
        _inflight.clear()


def _fingerprint(config: ServerConfig) -> str:
    parts = repr(
        (config.name, config.scope, config.kind, config.command, config.args, config.env, config.url,
         config.headers, config.cwd)
    )
    return hashlib.sha256(parts.encode()).hexdigest()


def _cached(key: _Key, fingerprint: str, *, for_display: bool) -> _Entry | None:
    now = time.monotonic()
    with _cache_lock:
        entry = _cache.get(key)
    if entry is None or entry.fingerprint != fingerprint:
        return None
    return entry if (entry.shown_until if for_display else entry.usable_until) > now else None


def _store(key: _Key, entry: _Entry) -> None:
    now = time.monotonic()
    with _cache_lock:
        # Writing replaces the key's older fingerprint, and drops whatever
        # is no longer even shown.
        _cache[key] = entry
        for stale in [k for k, e in _cache.items() if e.shown_until <= now]:
            del _cache[stale]


def _lock_for(key: _Key) -> threading.Lock:
    with _cache_lock:
        return _inflight.setdefault(key, threading.Lock())


# ---- discovery ---------------------------------------------------------


def _base(config: ServerConfig) -> dict:
    return {
        "name": config.name,
        "scope": config.scope,
        "transport": config.transport,
        "uses_credentials": config.uses_credentials,
    }


def without_starting(config: ServerConfig) -> ConfiguredServer | None:
    """The record of a server that must not be started, or None."""
    base = _base(config)
    if config.blocked:
        return ConfiguredServer(**base, status="blocked", reason=BLOCKED_REASON)
    if not config.approved:
        return ConfiguredServer(**base, status="not_approved", reason=NOT_APPROVED_REASON)
    if config.problem is not None:
        return ConfiguredServer(**base, status=config.problem_status or "invalid_config", reason=config.problem)
    if config.kind not in ("stdio", "http", "sse"):
        kind = _cap(clean_text(config.kind), 30)
        return ConfiguredServer(**base, status="unsupported", reason=f"Type {kind} isn't supported yet")
    if config.kind == "stdio" and not config.command.strip():
        return ConfiguredServer(**base, status="invalid_config", reason="Invalid config: no command")
    if config.kind != "stdio" and not config.url.strip():
        return ConfiguredServer(**base, status="invalid_config", reason="Invalid config: no URL")
    return None


def _result(config: ServerConfig, entry: _Entry) -> ConfiguredServer:
    return ConfiguredServer(
        **_base(config),
        status="failed" if entry.reason is not None else "available",
        reason=f"Couldn't start: {entry.reason}" if entry.reason is not None else None,
        tools=list(entry.listing.tools),
        tools_truncated=entry.listing.truncated,
    )


async def _probe(config: ServerConfig, timeout: float) -> tuple[ToolListing, str | None]:
    try:
        return await list_tools(config, timeout), None
    except Exception as exc:  # noqa: BLE001 -- any failure is reported on the server
        return ToolListing([]), failure_reason(exc, config, timeout)


async def _probe_all(configs: list[ServerConfig], timeout: float) -> list[tuple[ToolListing, str | None]]:
    return await asyncio.gather(*(_probe(c, timeout) for c in configs))


def _load(project_root: Path) -> tuple[str, list[ServerConfig]]:
    project_key = str(project_root.resolve())
    configs = load_server_configs(project_root)
    # Remembered for the life of the process, so these values are
    # scrubbed from every log record, not only while a server starts.
    scrub.register(project_key, [s for c in configs for s in c.secrets])
    return project_key, configs


def discover_servers(project_root: Path, *, timeout: float = START_TIMEOUT_SECONDS) -> list[ConfiguredServer]:
    """Every configured server for `project_root`, with its tools when it
    could be started. Blocking; call from a worker thread, never inside a
    running event loop."""
    project_key, configs = _load(project_root)
    servers: dict[str, ConfiguredServer] = {}
    wanted: list[tuple[ServerConfig, _Key, str]] = []
    for config in configs:
        record = without_starting(config)
        if record is not None:
            servers[config.name] = record
        else:
            wanted.append((config, (project_key, config.scope, config.name), _fingerprint(config)))

    with ExitStack() as held:
        # One start per server at a time: a second request waits here and
        # then reads what the first one listed.
        for key in sorted({key for _, key, _ in wanted}):
            lock = _lock_for(key)
            lock.acquire()
            held.callback(lock.release)
        to_start: list[tuple[ServerConfig, _Key, str]] = []
        for config, key, fingerprint in wanted:
            entry = _cached(key, fingerprint, for_display=False)
            if entry is not None:
                servers[config.name] = _result(config, entry)
            else:
                to_start.append((config, key, fingerprint))
        if to_start:
            results = asyncio.run(_probe_all([c for c, _, _ in to_start], timeout))
            now = time.monotonic()
            for (config, key, fingerprint), (listing, reason) in zip(to_start, results, strict=True):
                keep = FAILURE_CACHE_SECONDS if reason is not None else CACHE_SECONDS
                entry = _Entry(fingerprint, now + keep, now + max(keep, DISPLAY_SECONDS), listing, reason)
                _store(key, entry)
                servers[config.name] = _result(config, entry)

    return [servers[c.name] for c in configs]


def known_servers(project_root: Path) -> list[ConfiguredServer]:
    """The same records as `discover_servers`, from config and what was
    last listed only: never starts a server. One not listed recently is
    `not_checked`."""
    project_key, configs = _load(project_root)
    servers: list[ConfiguredServer] = []
    for config in configs:
        record = without_starting(config)
        if record is None:
            entry = _cached((project_key, config.scope, config.name), _fingerprint(config), for_display=True)
            record = (
                _result(config, entry)
                if entry is not None
                else ConfiguredServer(**_base(config), status="not_checked", reason="Tools not listed recently")
            )
        servers.append(record)
    return servers


def configured_servers(project_root: Path) -> list[ServerConfig]:
    """The project's server configs (read only), for re-checking a plan."""
    return _load(project_root)[1]
