"""Finding public MCP servers in the official MCP Registry (Story 4.3a).

Searching: each missing-capability keyword the planner named (sanitised to
`[a-z0-9 -]`, at most 40 characters, at most 5 keywords) is split into
words (Story 4.3c: the registry matches one word against server names);
words under 3 characters and stopwords are dropped, and each word is
searched once, at most 8, at
`https://registry.modelcontextprotocol.io/v0/servers?search=<word>`, all
in parallel, 5 seconds per request and 10 seconds in all (the GitHub
checks included). Only those words are sent: never the intent, file names
or code.

Kept: the latest version of each server, and only runnable ones -- an npm,
pypi or oci package with stdio transport whose identifier and version pass
strict patterns, or a streamable-http or sse remote at a plain https URL.
Story 4.3c: each is ranked by how many of its keyword's words its name or
description has, then by GitHub stars, and offered only if its GitHub
repository passes the trust gate (`trust.py`): at most 5 per keyword and
10 in all, after the gate. Story 4.3d: an official server (a two-label
domain namespace hosted on that domain) skips the GitHub gate, runs only
from its official remote, and is ranked first. Every text the registry
returns is untrusted: cleaned and capped before it is stored or shown.

Running: a found server's `ServerConfig` is built here, at run time, from
fixed templates only (`npx -y <pkg>@<ver>`, `uvx <pkg>==<ver>`,
`docker run -i --rm -e VAR... <image>:<ver>`, or the remote URL), after
checking the install spec against the same patterns again. Nothing here
takes a command from Claude, the client or the registry.

Tests point local packages at a stand-in server with
`CLAUDE_WRAPPER_TEST_REGISTRY_COMMAND` (a JSON list: the command and its
arguments), so they never run npx, uvx or docker.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import socket
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from mcp import McpError
from mcp.client.auth.exceptions import OAuthFlowError

from .discovery import (
    START_TIMEOUT_SECONDS,
    ToolListing,
    clean_text,
    failure_reason,
    list_tools,
)
from .models import (
    FixedValue,
    InstallSpec,
    ServerConfig,
    ServerSummary,
    ServerTool,
    SetupNeed,
)
from . import trust
from .scrub import secret_parts

logger = logging.getLogger(__name__)

REGISTRY_URL = "https://registry.modelcontextprotocol.io/v0/servers"
REQUEST_TIMEOUT_SECONDS = 5.0
OVERALL_TIMEOUT_SECONDS = 10.0
MAX_KEYWORDS = 5
MAX_KEYWORD_CHARS = 40
MAX_PER_KEYWORD = 5
MAX_FOUND = 10
MAX_DESCRIPTION_CHARS = 300
MAX_NEED_DESCRIPTION_CHARS = 200
MAX_URL_CHARS = 300
MAX_NEEDS = 10
# The largest registry reply read, in bytes.
MAX_RESPONSE_BYTES = 2_000_000

TEST_COMMAND_ENV = "CLAUDE_WRAPPER_TEST_REGISTRY_COMMAND"
# Test only: hosted servers may be at a local http URL (127.0.0.1).
TEST_LOCAL_URLS_ENV = "CLAUDE_WRAPPER_TEST_REGISTRY_LOCAL_URLS"
DIGEST_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")
MAX_FIXED_VALUE_CHARS = 1000

# A registry name: reverse-DNS namespace, a slash, a server name.
NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,99}/[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
# Exact versions only: starting with a digit (never a flag), no ranges.
VERSION_PATTERN = re.compile(r"^[0-9][0-9A-Za-z.+-]{0,63}$")
_IDENTIFIER_PATTERNS = {
    "npm": re.compile(r"^(@[a-z0-9][a-z0-9._-]{0,100}/)?[a-z0-9][a-z0-9._-]{0,100}$"),
    "pypi": re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,100}[A-Za-z0-9])?$"),
    # An image without a tag or digest: the version is the tag.
    "oci": re.compile(r"^[a-z0-9][a-z0-9._-]{0,100}(?:\.[a-z0-9-]+)*(?::[0-9]{1,5})?(?:/[a-z0-9][a-z0-9._-]{0,100}){0,4}$"),
}
ENV_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
HEADER_NAME_PATTERN = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_REMOTE_TYPES = {"streamable-http": "http", "http": "http", "sse": "sse"}
_OFFICIAL_META = "io.modelcontextprotocol.registry/official"


def sanitize_keyword(text: str) -> str:
    """A keyword as sent to the registry: accents removed, lower case, only
    letters, digits, spaces and hyphens, at most 40 characters."""
    folded = unicodedata.normalize("NFKD", str(text))
    folded = "".join(c for c in folded if not unicodedata.combining(c)).lower()
    folded = re.sub(r"[^a-z0-9 -]+", " ", folded)
    folded = " ".join(folded.split())[:MAX_KEYWORD_CHARS]
    return folded.strip(" -")


def sanitize_keywords(keywords: Iterable[str]) -> list[str]:
    """At most 5 distinct, non-empty sanitised keywords, in order."""
    out: list[str] = []
    for keyword in keywords:
        if not isinstance(keyword, str):
            continue
        clean = sanitize_keyword(keyword)
        if clean and clean not in out:
            out.append(clean)
        if len(out) == MAX_KEYWORDS:
            break
    return out


def _text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = clean_text(value)
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1] + "…"


def local_urls_allowed() -> bool:
    """Test only: hosted servers on this machine over plain http."""
    return os.environ.get(TEST_LOCAL_URLS_ENV) == "1"


def _private(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified


def _local_host(host: str) -> bool:
    """localhost, or a private, loopback or link-local IP literal."""
    host = host.strip("[]").lower().rstrip(".")
    return host == "localhost" or host.endswith(".localhost") or _private(host)


def _https_url(value: Any) -> str | None:
    """A plain https URL (no credentials, no templates) to a public host,
    or None."""
    if not isinstance(value, str) or len(value) > MAX_URL_CHARS or any(c in value for c in "{}<> \"'\\"):
        return None
    try:
        split = urlsplit(value)
    except ValueError:
        return None
    if not split.hostname or split.username or split.password:
        return None
    if local_urls_allowed() and split.scheme == "http" and split.hostname == "127.0.0.1":
        return value
    if split.scheme != "https" or _local_host(split.hostname):
        return None
    return value


def _resolve(host: str) -> list[str]:
    """The addresses `host` resolves to (tests replace this)."""
    return [str(info[4][0]) for info in socket.getaddrinfo(host, None)]


def resolves_to_private(url: str) -> bool:
    """Whether a URL's host resolves to a private, loopback or link-local
    address (checked before connecting, never at search time)."""
    if local_urls_allowed() and urlsplit(url).hostname == "127.0.0.1":
        return False
    host = urlsplit(url).hostname or ""
    try:
        addresses = _resolve(host)
    except OSError:
        return False  # it won't connect anyway; reported as a start failure
    return any(_private(address) for address in addresses)


def publisher_of(registry_name: str) -> str:
    """Who publishes a server, from its namespace: `io.github.ann/x` is
    "ann (GitHub)", `com.example/x` is "example.com"."""
    namespace = registry_name.split("/", 1)[0]
    parts = namespace.split(".")
    if len(parts) >= 3 and parts[0] == "io" and parts[1] == "github":
        return f"{'.'.join(parts[2:])} (GitHub)"
    return ".".join(reversed(parts))


def host_of(install: InstallSpec) -> str | None:
    return urlsplit(install.remote_url or "").hostname if install.remote_url else None


def version_note(install: InstallSpec) -> str | None:
    """What pinning the version does and doesn't fix."""
    if install.package_type == "oci" and install.digest:
        return "Pinned to an exact image digest."
    if install.package_type is not None:
        return "Pins the package version; its dependencies may change."
    return None


def runs_on(install: InstallSpec) -> str:
    """How a found server runs, in words."""
    if install.package_type is not None:
        kind = {"npm": "npm", "pypi": "pypi", "oci": "docker"}[install.package_type]
        return f"Runs on your machine ({kind})"
    host = urlsplit(install.remote_url or "").hostname or "an unknown host"
    return f"Hosted at {host}"


# ---- reading registry entries ------------------------------------------


def _needs(items: Any, kind: str) -> list[SetupNeed] | None:
    """The required credentials in an env-var or header list; None if one
    can't be used (a bad name)."""
    needs: list[SetupNeed] = []
    if items is None:
        return needs
    if not isinstance(items, list):
        return None
    pattern = ENV_NAME_PATTERN if kind == "env" else HEADER_NAME_PATTERN
    for item in items:
        if not isinstance(item, dict) or item.get("isRequired") is not True:
            continue
        # A value or default the server is told itself needs no setup.
        if isinstance(item.get("default"), str) or isinstance(item.get("value"), str):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not pattern.match(name):
            return None
        if any(n.name == name for n in needs):
            continue
        needs.append(
            SetupNeed(name=name, description=_text(item.get("description"), MAX_NEED_DESCRIPTION_CHARS), kind=kind)
        )
    return needs


def _fixed(items: Any, kind: str) -> list[FixedValue]:
    """Values the registry declares for env vars or headers (a fixed
    `value` or a `default`), without templates."""
    if not isinstance(items, list):
        return []
    pattern = ENV_NAME_PATTERN if kind == "env" else HEADER_NAME_PATTERN
    out: list[FixedValue] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        value = item.get("value") if isinstance(item.get("value"), str) else item.get("default")
        name = item.get("name")
        if not isinstance(value, str) or not isinstance(name, str) or not pattern.match(name):
            continue
        if "{" in value or len(value) > MAX_FIXED_VALUE_CHARS or any(v.name == name for v in out):
            continue
        out.append(FixedValue(name=name, value=value, secret=item.get("isSecret") is True))
    return out[:MAX_NEEDS]


def _required_arguments(items: Any) -> bool:
    """Whether a package needs arguments the fixed templates can't give."""
    if not isinstance(items, list):
        return False
    return any(
        isinstance(item, dict)
        and item.get("isRequired") is True
        and not isinstance(item.get("value"), str)
        and not isinstance(item.get("default"), str)
        for item in items
    )


def _package_spec(name: str, version: str, package: Any) -> tuple[InstallSpec, list[SetupNeed]] | None:
    if not isinstance(package, dict):
        return None
    kind = package.get("registryType") or package.get("registry_type")
    if kind not in _IDENTIFIER_PATTERNS:
        return None
    transport = package.get("transport")
    transport_type = transport.get("type") if isinstance(transport, dict) else None
    if transport_type != "stdio":
        return None
    identifier = package.get("identifier")
    package_version = package.get("version") or version
    if not isinstance(identifier, str) or not isinstance(package_version, str):
        return None
    digest = None
    if kind == "oci":
        if "@" in identifier:
            identifier, _, digest = identifier.partition("@")
        elif isinstance(package.get("digest"), str):
            digest = package["digest"]
        if digest is not None and not DIGEST_PATTERN.match(digest):
            return None
    if not _IDENTIFIER_PATTERNS[kind].match(identifier) or not VERSION_PATTERN.match(package_version):
        return None
    if _required_arguments(package.get("packageArguments")) or _required_arguments(package.get("runtimeArguments")):
        return None
    needs = _needs(package.get("environmentVariables"), "env")
    if needs is None or len(needs) > MAX_NEEDS:
        return None
    install = InstallSpec(
        registry_name=name,
        version=version,
        package_type=kind,
        identifier=identifier,
        package_version=package_version,
        digest=digest,
        fixed_env=_fixed(package.get("environmentVariables"), "env"),
    )
    return install, needs


def _remote_spec(name: str, version: str, remote: Any) -> tuple[InstallSpec, list[SetupNeed]] | None:
    if not isinstance(remote, dict):
        return None
    kind = _REMOTE_TYPES.get(str(remote.get("type") or "").lower())
    url = _https_url(remote.get("url"))
    if kind is None or url is None:
        return None
    if isinstance(remote.get("variables"), dict) and remote["variables"]:
        return None
    needs = _needs(remote.get("headers"), "header")
    if needs is None or len(needs) > MAX_NEEDS:
        return None
    install = InstallSpec(
        registry_name=name,
        version=version,
        remote_url=url,
        remote_type=kind,
        fixed_headers=_fixed(remote.get("headers"), "header"),
    )
    return install, needs


def summary_of(entry: Any, capability: str, allow_official: bool = True) -> ServerSummary | None:
    """A registry entry as the plan stores it, or None if it isn't the
    latest version or can't be run. With `allow_official` False it is
    never official (it goes through the GitHub gate instead)."""
    if not isinstance(entry, dict):
        return None
    server = entry.get("server") if isinstance(entry.get("server"), dict) else entry
    meta = entry.get("_meta") if isinstance(entry.get("_meta"), dict) else {}
    official = meta.get(_OFFICIAL_META) if isinstance(meta.get(_OFFICIAL_META), dict) else {}
    if official.get("isLatest") is False or official.get("status") in ("deleted", "deprecated"):
        return None
    if server.get("status") in ("deleted", "deprecated"):
        return None
    name = server.get("name")
    version = server.get("version")
    if not isinstance(name, str) or not NAME_PATTERN.match(name):
        return None
    if not isinstance(version, str) or not VERSION_PATTERN.match(version):
        return None
    spec = None
    official: str | None = None
    # Story 4.3d: an official server runs only from its official remote,
    # never a package or another remote of the same entry.
    found_official = trust.official_remotes(server) if allow_official else None
    for remote in found_official[1] if found_official is not None else []:
        spec = _remote_spec(name, version, remote)
        if spec is not None:
            official = found_official[0]  # type: ignore[index]
            break
    packages = server.get("packages") if isinstance(server.get("packages"), list) else []
    remotes = server.get("remotes") if isinstance(server.get("remotes"), list) else []
    for package in packages if spec is None else []:
        spec = _package_spec(name, version, package)
        if spec is not None:
            break
    if spec is None:
        for remote in remotes:
            spec = _remote_spec(name, version, remote)
            if spec is not None:
                break
    if spec is None:
        return None
    install, needs = spec
    repository = server.get("repository")
    return ServerSummary(
        name=name,
        scope="run",
        origin="registry",
        install=install,
        setup_needs=needs,
        uses_credentials=bool(needs),
        publisher=publisher_of(name),
        repo_url=_https_url(repository.get("url")) if isinstance(repository, dict) else None,
        website_url=_https_url(server.get("websiteUrl")),
        description=_text(server.get("description"), MAX_DESCRIPTION_CHARS) or None,
        capability=capability,
        official=official,
    )


# ---- searching -----------------------------------------------------------

# Story 4.3c: the registry matches a search word against server names, so
# each keyword is searched one word at a time. Words too short or too
# common to find anything useful are dropped.
MAX_SEARCHES = 8
MIN_WORD_CHARS = 3
STOPWORDS = frozenset(
    """
    the and for with from into onto that this these those over under about
    any all are was were has have had not but you your our their its can
    get set use using via per new api apis tool tools service services
    server servers mcp app apps info information live real
    to of in on at by an or is it as be
    """.split()
)
# At most this many candidates per keyword, and in all, are checked on
# GitHub (unauthenticated: 60 requests an hour). Candidates are checked in
# order of how well they match; among equal matches, those already cached
# first, then in the registry's order.
MAX_CHECKED_PER_KEYWORD = 10
MAX_CHECKED = 30

# Redis is used from these threads only, never on the event loop; one that
# hangs doesn't hold up the search (or `asyncio.run`'s shutdown).
_redis_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="github-cache")


def words_of(keyword: str) -> list[str]:
    """A sanitised keyword's search words: split on spaces and hyphens,
    at least 3 characters, no stopwords, each once. A keyword with only
    shorter words (e.g. "qr", "s3") is searched by its first 2-character
    word that isn't a stopword."""
    out: list[str] = []
    split = [w for w in re.split(r"[\s-]+", sanitize_keyword(keyword)) if w]
    for word in split:
        if len(word) >= MIN_WORD_CHARS and word not in STOPWORDS and word not in out:
            out.append(word)
    if not out and all(len(w) < MIN_WORD_CHARS for w in split):
        short = [w for w in split if len(w) == 2 and w not in STOPWORDS]
        out = short[:1]
    return out


def search_words(keywords: Iterable[str]) -> list[str]:
    """Every keyword's words, each once, at most 8."""
    out: list[str] = []
    for keyword in keywords:
        for word in words_of(keyword):
            if word not in out and len(out) < MAX_SEARCHES:
                out.append(word)
    return out


def _folded(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text)
    return "".join(c for c in folded if not unicodedata.combining(c)).lower()


def match_score(summary: ServerSummary, words: list[str]) -> int:
    """How many of a keyword's words appear as whole words in a server's
    name or description (case- and accent-insensitive)."""
    text = _folded(f"{summary.name} {summary.description or ''}")
    return sum(1 for word in words if re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", text))


@dataclass
class SearchResult:
    servers: list[ServerSummary] = field(default_factory=list)
    # Every search failed (timeout, connection, 5xx, bad reply).
    unreachable: bool = False
    # Some searches failed, others answered.
    partial: bool = False
    # Story 4.3c: per keyword, why servers found weren't offered.
    notes: list[str] = field(default_factory=list)


@dataclass
class _Candidate:
    summary: ServerSummary
    score: int
    repo: trust.GitHubRepo | None
    # Its registry name's `io.github.<owner>` is the repository's owner.
    owned: bool = False
    # Its place in the registry's reply (official servers are ranked by it).
    order: int = 0

    @property
    def official(self) -> bool:
        return self.summary.official is not None


def _matches(data: Any, word: str) -> list[_Candidate]:
    """Every runnable latest-version server in a registry reply, each once
    (not yet ranked or checked)."""
    items = data.get("servers") if isinstance(data, dict) else None
    found: list[_Candidate] = []
    seen: set[str] = set()
    for item in items if isinstance(items, list) else []:
        # An official server must be the searched service's own: the domain
        # `waystation.ai` hosting a Slack server is not Slack's (`slack`).
        summary = summary_of(item, word, allow_official=_is_service_of(item, word))
        if summary is None or summary.name in seen:
            continue
        seen.add(summary.name)
        repo = _repo_of(item, summary)
        # Story 4.3d: an official server needs no GitHub check.
        owned = summary.official is None and repo is not None and trust.owner_matches(summary.name, repo.owner)
        found.append(_Candidate(summary, 0, repo, owned))
    return found


def _is_service_of(item: Any, word: str) -> bool:
    """Whether a registry entry's domain namespace names the searched word
    itself (`com.slack/...` for "slack"), so an official server is that
    service's own and not a third party hosting one for it."""
    server = item.get("server") if isinstance(item, dict) and isinstance(item.get("server"), dict) else item
    name = server.get("name") if isinstance(server, dict) else None
    domain = trust.namespace_domain(name) if isinstance(name, str) else None
    return domain is not None and domain.split(".", 1)[0].casefold() == word.casefold()


def _repo_of(item: Any, summary: ServerSummary) -> trust.GitHubRepo | None:
    """The GitHub repository a registry entry names, flagged as a monorepo
    when it points into a subfolder (in its URL or `subfolder` field)."""
    repo = trust.github_repo(summary.repo_url)
    if repo is None:
        return None
    server = item.get("server") if isinstance(item, dict) and isinstance(item.get("server"), dict) else item
    repository = server.get("repository") if isinstance(server, dict) else None
    return trust.with_subfolder(repo, repository.get("subfolder") if isinstance(repository, dict) else None)


async def _search_one(client: httpx.AsyncClient, word: str) -> list[_Candidate]:
    # Only the word is sent; the URL is built here, never taken from input.
    url = f"{REGISTRY_URL}?search={quote(word, safe='')}"
    async with client.stream("GET", url, timeout=REQUEST_TIMEOUT_SECONDS) as response:
        response.raise_for_status()
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > MAX_RESPONSE_BYTES:
                raise ValueError("the registry's reply was too large")
    return _matches(json.loads(bytes(body)), word)


def _default_transport() -> httpx.AsyncBaseTransport | None:
    """The transport for real searches (None: httpx's own). Tests replace
    this, so they never reach the real registry."""
    return None


async def _wait(tasks: list[asyncio.Future], timeout: float) -> set[asyncio.Future]:
    """Wait for `tasks` until `timeout`; cancel the rest. The done ones."""
    if not tasks:
        return set()
    done, pending = await asyncio.wait(tasks, timeout=max(timeout, 0.0))
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    return done


async def _in_thread(fn: Callable[[], bool], timeout: float) -> bool:
    """Run a blocking Redis call on the cache threads, waiting at most
    `timeout`. False if it failed or took too long."""
    if timeout <= 0:
        return False
    future = asyncio.get_running_loop().run_in_executor(_redis_pool, fn)
    try:
        return bool(await asyncio.wait_for(future, timeout))
    except (TimeoutError, asyncio.TimeoutError):
        logger.warning("The GitHub check cache was too slow; not using it for this search")
        return False


def _servers(count: int) -> str:
    return "1 server" if count == 1 else f"{count} servers"


@dataclass
class _Tally:
    """Per keyword: why candidates weren't offered."""

    below: int = 0  # judged: no GitHub repo, owner mismatch, below the bar
    unchecked: int = 0  # GitHub didn't answer (or rate-limited)
    out_of_time: int = 0  # the budget ran out before the check was sent


async def search(
    keywords: list[str],
    transport: httpx.AsyncBaseTransport | None = None,
    github_transport: httpx.AsyncBaseTransport | None = None,
    redis_client: Any | None = None,
) -> SearchResult:
    """Search the registry for each keyword's words, rank what is found by
    how well it matches the keyword, and keep only servers that pass the
    trust gate (`trust.py`), best match first, then most stars.
    `redis_client` caches the GitHub checks."""
    keywords = sanitize_keywords(keywords)
    result = SearchResult()
    words = search_words(keywords)
    searched_for = {kw: [w for w in words_of(kw) if w in words] for kw in keywords}
    for keyword, own in searched_for.items():
        if not own:
            result.notes.append(f"Didn't search for {keyword} (too general)")
    if not words:
        return result
    started = time.monotonic()

    def remaining() -> float:
        return OVERALL_TIMEOUT_SECONDS - (time.monotonic() - started)

    transport = transport if transport is not None else _default_transport()
    by_word: dict[str, list[_Candidate]] = {}
    async with httpx.AsyncClient(
        transport=transport,
        timeout=REQUEST_TIMEOUT_SECONDS,
        follow_redirects=False,
        headers={"Accept": "application/json", "User-Agent": "claude-wrapper"},
    ) as client:
        tasks = {word: asyncio.ensure_future(_search_one(client, word)) for word in words}
        done = await _wait(list(tasks.values()), OVERALL_TIMEOUT_SECONDS)
        failed = 0
        for word, task in tasks.items():
            exc = task.exception() if task in done else None
            if task not in done or exc is not None:
                if exc is not None:
                    logger.warning("MCP Registry search failed: %s", type(exc).__name__)
                failed += 1
                continue
            by_word[word] = task.result()
    result.unreachable = failed == len(tasks)
    result.partial = 0 < failed < len(tasks)

    # Each keyword's candidates: from its words' searches, only those that
    # match at least one of its words.
    per_keyword: dict[str, list[_Candidate]] = {}
    for keyword, own in searched_for.items():
        seen: set[str] = set()
        matched: list[_Candidate] = []
        for word in own:
            for candidate in by_word.get(word, []):
                if candidate.summary.name in seen:
                    continue
                seen.add(candidate.summary.name)
                summary = candidate.summary.model_copy(update={"capability": keyword})
                score = match_score(summary, words_of(keyword))
                if score > 0:
                    matched.append(_Candidate(summary, score, candidate.repo, candidate.owned, len(matched)))
        if matched:
            per_keyword[keyword] = matched

    # Cached answers first (Redis read once, off the event loop).
    owned_keys = list(dict.fromkeys(c.repo.key for cs in per_keyword.values() for c in cs if c.owned and c.repo))
    use_redis = redis_client is not None
    if use_redis and owned_keys:
        use_redis = await _in_thread(lambda: trust.read_redis(redis_client, owned_keys), remaining())

    def is_cached(c: _Candidate) -> bool:
        return c.repo is not None and trust.cached(c.repo.key) is not None

    # Rank: best match, then already cached, then the registry's order.
    for keyword, matched in per_keyword.items():
        per_keyword[keyword] = sorted(matched, key=lambda c: (-c.score, not is_cached(c)))

    # The repositories to check, within the caps; publishers who don't own
    # their repository are never checked.
    to_check: dict[str, trust.GitHubRepo] = {}
    for matched in per_keyword.values():
        for candidate in [c for c in matched if c.owned][:MAX_CHECKED_PER_KEYWORD]:
            assert candidate.repo is not None
            if candidate.repo.key not in to_check and len(to_check) < MAX_CHECKED:
                to_check[candidate.repo.key] = candidate.repo
    signals: dict[str, trust.RepoSignals | None] = {}
    unsent: set[str] = set()
    new: dict[str, trust.RepoSignals] = {}
    if to_check:
        cached_now = {key: trust.cached(key) for key in to_check}
        signals.update({key: found for key, found in cached_now.items() if found is not None})
        asking = {key: repo for key, repo in to_check.items() if key not in signals}
        if asking and remaining() <= 0:
            unsent.update(asking)
        elif asking:
            async with trust.client(github_transport) as github:
                checks = {key: asyncio.ensure_future(trust.check(github, repo)) for key, repo in asking.items()}
                done = await _wait(list(checks.values()), remaining())
                for key, task in checks.items():
                    ok = task in done and not task.cancelled() and task.exception() is None
                    signals[key] = task.result() if ok else None
                    if signals[key] is not None:
                        new[key] = signals[key]
    if use_redis and new:
        await _in_thread(lambda: trust.write_redis(redis_client, new), remaining())

    # The gate, then at most 5 per keyword and 10 in all, each once.
    # Story 4.3d: ranked official first (in registry order), then by how
    # well it matches, stars, and the most recent push.
    offered: set[str] = set()
    for keyword, matched in per_keyword.items():
        passed: list[tuple[tuple, ServerSummary]] = []
        tally = _Tally()
        for candidate in matched:
            if candidate.official:
                passed.append(((0, candidate.order, 0, 0.0), candidate.summary))
                continue
            repo = candidate.repo
            if repo is None or not candidate.owned:
                tally.below += 1  # no GitHub repository, or not the publisher's
                continue
            if repo.key in unsent:
                tally.out_of_time += 1
                continue
            if repo.key not in signals:
                continue  # past the check caps: not judged
            found = signals[repo.key]
            if found is None:
                tally.unchecked += 1
            elif trust.passes(found) and trust.owner_matches(candidate.summary.name, found.slug.split("/", 1)[0]):
                summary = candidate.summary.model_copy(update={"trust": trust.repo_trust(found, repo)})
                passed.append(((1, -candidate.score, -found.stars, -trust.pushed_timestamp(found)), summary))
            else:
                tally.below += 1
        passed.sort(key=lambda p: p[0])
        kept = 0
        for _, summary in passed:
            if kept == MAX_PER_KEYWORD or len(result.servers) >= MAX_FOUND:
                break
            if summary.name in offered:
                continue
            offered.add(summary.name)
            result.servers.append(summary)
            kept += 1
        if not passed and tally.below:
            result.notes.append(f"Found {_servers(tally.below)} for {keyword}, none well-established enough")
        if tally.unchecked:
            result.notes.append(f"Couldn't check {_servers(tally.unchecked)} for {keyword} (GitHub didn't answer)")
        if tally.out_of_time:
            result.notes.append(f"Ran out of time checking {_servers(tally.out_of_time)} for {keyword}")
    return result


def search_sync(keywords: list[str], redis_client: Any | None = None) -> SearchResult:
    """`search`, from a worker thread (never inside a running event loop)."""
    return asyncio.run(search(keywords, redis_client=redis_client))


# ---- running -------------------------------------------------------------


class InvalidInstallSpec(ValueError):
    """An install spec that fails the patterns: never run."""


def check_install(install: InstallSpec | None) -> InstallSpec:
    """The install spec, re-checked against the strict patterns."""
    if install is None:
        raise InvalidInstallSpec("no install spec")
    if not NAME_PATTERN.match(install.registry_name) or not VERSION_PATTERN.match(install.version):
        raise InvalidInstallSpec("bad registry name or version")
    if install.package_type is not None:
        identifier, version = install.identifier or "", install.package_version or ""
        if not _IDENTIFIER_PATTERNS[install.package_type].match(identifier) or not VERSION_PATTERN.match(version):
            raise InvalidInstallSpec("bad package identifier or version")
        if install.digest is not None and (install.package_type != "oci" or not DIGEST_PATTERN.match(install.digest)):
            raise InvalidInstallSpec("bad image digest")
        return install
    if install.remote_type not in ("http", "sse") or _https_url(install.remote_url) is None:
        raise InvalidInstallSpec("bad remote")
    if resolves_to_private(install.remote_url or ""):
        raise InvalidInstallSpec("its host is on a private network")
    return install


def _test_command() -> list[str] | None:
    raw = os.environ.get(TEST_COMMAND_ENV)
    if not raw:
        return None
    try:
        argv = json.loads(raw)
    except ValueError:
        return None
    if isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv):
        return argv
    return None


def command_for(install: InstallSpec, env_names: list[str]) -> tuple[str, tuple[str, ...]]:
    """The fixed command template for a local package."""
    override = _test_command()
    if override is not None:
        return override[0], tuple(override[1:])
    identifier, version = install.identifier or "", install.package_version or ""
    if install.package_type == "npm":
        return "npx", ("-y", f"{identifier}@{version}")
    if install.package_type == "pypi":
        return "uvx", (f"{identifier}=={version}",)
    if install.package_type == "oci":
        passed = tuple(arg for name in env_names for arg in ("-e", name))
        image = f"{identifier}@{install.digest}" if install.digest else f"{identifier}:{version}"
        return "docker", ("run", "-i", "--rm", *passed, image)
    raise InvalidInstallSpec("not a local package")


@dataclass(frozen=True)
class _Built:
    """A found server as the fixed templates build it: the one source of
    both its runtime `ServerConfig` and its saved config entry."""

    install: InstallSpec
    kind: str
    command: str = ""
    args: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    url: str = ""
    headers: tuple[tuple[str, str], ...] = ()
    given_env: tuple[str, ...] = ()
    given_headers: tuple[str, ...] = ()


def _build(
    summary: ServerSummary,
    values: Mapping[str, str] | None,
    fixed: Callable[[FixedValue], str] | None = None,
) -> _Built:
    """Apply the fixed templates. `values` are the credentials (name ->
    value, or a `${VAR}` reference for a saved entry); `fixed` may replace
    a declared value (e.g. a declared-secret one by a reference)."""
    install = check_install(summary.install)
    values = dict(values or {})
    given_env = [(n.name, values[n.name]) for n in summary.setup_needs if n.kind == "env" and n.name in values]
    given_headers = [(n.name, values[n.name]) for n in summary.setup_needs if n.kind == "header" and n.name in values]
    value_of = fixed or (lambda v: v.value)
    # Declared values first; what the developer gave wins a clash.
    env_map = {v.name: value_of(v) for v in install.fixed_env if ENV_NAME_PATTERN.match(v.name)} | dict(given_env)
    header_map = {v.name: value_of(v) for v in install.fixed_headers if HEADER_NAME_PATTERN.match(v.name)} | dict(
        given_headers
    )
    env = tuple(env_map.items())
    headers = tuple(header_map.items())
    given = {"given_env": tuple(v for _, v in given_env), "given_headers": tuple(v for _, v in given_headers)}
    if install.local:
        command, args = command_for(install, [name for name, _ in env])
        return _Built(install, "stdio", command=command, args=args, env=env, **given)
    return _Built(install, install.remote_type or "http", url=install.remote_url or "", headers=headers, **given)


def server_config(
    summary: ServerSummary,
    values: Mapping[str, str] | None,
    project_root: Path,
    blocks: Callable[[str, list[str] | None, str | None], bool] | None = None,
) -> ServerConfig:
    """The config a found server runs with, from its install spec and the
    credentials given for this run. Raises `InvalidInstallSpec` if the spec
    fails the patterns."""
    built = _build(summary, values)
    install = built.install
    declared_secret = [v.value for v in [*install.fixed_env, *install.fixed_headers] if v.secret]
    secrets = secret_parts(env=[*built.given_env, *declared_secret], headers=list(built.given_headers))
    base: dict[str, Any] = {
        "name": summary.name,
        "scope": "run",
        "cwd": str(project_root),
        "uses_credentials": bool(built.given_env or built.given_headers),
        "secrets": secrets,
    }
    if built.kind == "stdio":
        blocked = blocks(summary.name, [built.command, *built.args], None) if blocks is not None else False
        return ServerConfig(
            **base, kind="stdio", command=built.command, args=built.args, env=built.env, blocked=blocked
        )
    blocked = blocks(summary.name, None, built.url) if blocks is not None else False
    return ServerConfig(**base, kind=built.kind, url=built.url, headers=built.headers, blocked=blocked)


def config_entry(
    summary: ServerSummary,
    values: Mapping[str, str] | None,
    fixed: Callable[[FixedValue], str] | None = None,
) -> dict[str, Any]:
    """A found server's Claude Code config entry (Story 4.3b), built by the
    same templates it runs with: stdio `type`/`command`/`args`/`env`, or
    remote `type`/`url`/`headers`. Empty `env`/`headers` are left out.
    Raises `InvalidInstallSpec` if the spec fails the patterns."""
    built = _build(summary, values, fixed)
    if built.kind == "stdio":
        entry: dict[str, Any] = {"type": "stdio", "command": built.command, "args": list(built.args)}
        if built.env:
            entry["env"] = dict(built.env)
        return entry
    entry = {"type": built.kind, "url": built.url}
    if built.headers:
        entry["headers"] = dict(built.headers)
    return entry


# ---- listing in Pre-Flight ---------------------------------------------------

LISTING_SECONDS = 24 * 60 * 60


@dataclass(frozen=True)
class FoundListing:
    """A found server's tools as listed when it was ticked, or why not."""

    tools: list[ServerTool]
    truncated: bool = False
    reason: str | None = None
    # Blocked by the organisation's policy: never started.
    blocked: bool = False
    # Story 4.3d: an official server that asked for a sign-in (OAuth),
    # which this app can't do yet: it can't be ticked.
    needs_sign_in: bool = False


_listings: dict[tuple[str, str], tuple[float, FoundListing]] = {}
_listings_lock = threading.Lock()


def cached_listing(plan_id: str, server: str) -> FoundListing | None:
    with _listings_lock:
        entry = _listings.get((plan_id, server))
    if entry is None or entry[0] < time.monotonic():
        return None
    return entry[1]


def listings_for(plan_id: str) -> dict[str, FoundListing]:
    """Every listing of a plan's found servers, by server name."""
    now = time.monotonic()
    with _listings_lock:
        return {name: listing for (pid, name), (until, listing) in _listings.items() if pid == plan_id and until > now}


def _remember(plan_id: str, server: str, listing: FoundListing) -> None:
    now = time.monotonic()
    with _listings_lock:
        for key in [k for k, (until, _) in _listings.items() if until <= now]:
            del _listings[key]
        _listings[(plan_id, server)] = (now + LISTING_SECONDS, listing)


def listed_tool_names(server: str) -> list[str] | None:
    """Story 4.3d: the tool names a found server listed for any plan, when
    one is still remembered (the latest), else None."""
    now = time.monotonic()
    with _listings_lock:
        found = [
            (until, listing)
            for (_, name), (until, listing) in _listings.items()
            if name == server and until > now and listing.reason is None
        ]
    if not found:
        return None
    return [tool.name for tool in max(found, key=lambda pair: pair[0])[1].tools]


_SIGN_IN_WORDS = re.compile(r"\b(?:unauthori[sz]ed|authentication required|auth(?:entication|orization)? error|401)\b", re.I)


def _leaves(exc: BaseException) -> list[BaseException]:
    if isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        return [leaf for inner in exc.exceptions for leaf in _leaves(inner)]
    return [exc]


def asks_for_sign_in(exc: BaseException) -> bool:
    """Story 4.3d: whether a failed listing means the server wants a sign-in:
    HTTP 401 with a `WWW-Authenticate` header, or an MCP auth error."""
    for leaf in _leaves(exc):
        if isinstance(leaf, httpx.HTTPStatusError):
            response = leaf.response
            if response.status_code == 401 and "www-authenticate" in response.headers:
                return True
        elif isinstance(leaf, OAuthFlowError):
            return True
        elif isinstance(leaf, McpError) and _SIGN_IN_WORDS.search(str(leaf) or ""):
            return True
    return False


def clear_listings() -> None:
    with _listings_lock:
        _listings.clear()


async def list_found_tools(
    plan_id: str,
    summary: ServerSummary,
    project_root: Path,
    blocks: Callable[[str, list[str] | None, str | None], bool] | None = None,
    timeout: float = START_TIMEOUT_SECONDS,
) -> FoundListing:
    """Start a keyless found server from its stored install spec, list its
    tools and stop it (its process group too). Cached per plan and server.
    Cancelling this (the developer unticked it) stops the server."""
    cached = cached_listing(plan_id, summary.name)
    if cached is not None:
        return cached
    try:
        config = server_config(summary, None, project_root, blocks)
    except InvalidInstallSpec as exc:
        listing = FoundListing([], reason=f"its install details aren't valid ({exc})")
        _remember(plan_id, summary.name, listing)
        return listing
    if config.blocked:
        listing = FoundListing([], reason="Blocked by your organisation's policy", blocked=True)
        _remember(plan_id, summary.name, listing)
        return listing
    try:
        found: ToolListing = await list_tools(config, timeout)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 -- shown on the row
        if summary.official is not None and asks_for_sign_in(exc):
            listing = FoundListing([], reason=trust.sign_in_note(summary.official), needs_sign_in=True)
        else:
            listing = FoundListing([], reason=failure_reason(exc, config, timeout))
    else:
        listing = FoundListing(found.tools, truncated=found.truncated)
    _remember(plan_id, summary.name, listing)
    return listing
