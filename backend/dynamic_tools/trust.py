"""Whether a server found in the MCP Registry is well-established enough to
offer (Story 4.3c).

The bar (developer decision, 2026-12-22): a public GitHub repository with
at least 100 stars, pushed to in the last 183 days, not archived, with a
licence. And (developer decision after review, 2026-12-22) the publisher
must own it: the server's registry name is `io.github.<owner>/...`, or a
two-label domain namespace like `com.<owner>/...`, and <owner> is the
repository's owner, case-insensitive. A registry listing
names its own repository, so without this a copycat could borrow a famous
repository's stars. A server with no GitHub repository, another namespace,
an owner that doesn't match, one below the bar, and one whose check failed
(GitHub down, slow or rate-limited) is never offered.

Checking: `https://api.github.com/repos/<owner>/<repo>`, unauthenticated,
5 seconds per request. Only the owner and repo name are sent (in the URL
path); never the intent, keywords or anything from the project. One
redirect (a moved repository) is followed, only to `https://api.github.com`
under `/repos/` or `/repositories/<id>`; any other is below the bar. When
GitHub says the rate limit is used up, no request is made until it resets
(at most an hour).

Answers are cached for 24 hours from when they were checked, per
repository, in memory and in Redis (when one is given), so planning again
doesn't ask GitHub again. Failed checks are never cached. Redis is only
ever used from a worker thread, never on the event loop.

A repository URL into a subfolder (`/tree/<ref>/<path>`, a file under a
folder with `/blob/<ref>/...`, or the registry's `subfolder` field) points
into a monorepo: the whole repository's signals apply, and Pre-Flight says
"part of <owner/repo>".

Story 4.3d: an official server (a two-label domain namespace hosted on that
domain, see `official_remotes`) is offered without the GitHub bar.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from .models import RepoTrust

logger = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com/repos"
GITHUB_API_HOST = "api.github.com"
REQUEST_TIMEOUT_SECONDS = 5.0
MIN_STARS = 100
MAX_AGE_DAYS = 183
CACHE_SECONDS = 24 * 60 * 60
# The longest GitHub is left alone after saying the rate limit is used up.
MAX_RATE_LIMIT_SECONDS = 60 * 60
REDIS_PREFIX = "github-repo:"
MAX_LICENSE_CHARS = 60
# The largest GitHub reply read, in bytes.
MAX_RESPONSE_BYTES = 500_000

_OWNER = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_REPO = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_REDIRECT_PATH = re.compile(r"^/(?:repos/[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}|repositories/[0-9]{1,20})$")
_REDIRECTS = {301, 302, 307, 308}


@dataclass(frozen=True)
class GitHubRepo:
    owner: str
    name: str
    # The URL points into a subfolder of the repository.
    subfolder: bool = False

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def key(self) -> str:
        return self.slug.lower()


def _subfolder_path(parts: list[str]) -> bool:
    """Whether the path after `owner/repo` names a subfolder:
    `tree/<ref>/<path>`, or `blob/<ref>/<folder>/<file>`."""
    if len(parts) < 2 or parts[0] not in ("tree", "blob"):
        return False
    path = parts[2:]
    return len(path) >= (1 if parts[0] == "tree" else 2)


def github_repo(url: str | None) -> GitHubRepo | None:
    """The GitHub repository a registry entry's repository URL names, or
    None if it isn't a plain `https://github.com/<owner>/<repo>` URL."""
    if not isinstance(url, str):
        return None
    try:
        split = urlsplit(url)
        port = split.port
    except ValueError:
        return None
    if split.scheme != "https" or (split.hostname or "").lower() not in ("github.com", "www.github.com"):
        return None
    if port is not None or split.username or split.password:
        return None
    parts = [p for p in split.path.split("/") if p]
    if len(parts) < 2:
        return None
    owner, name = parts[0], parts[1]
    if name.endswith(".git"):
        name = name[:-4]
    if not _OWNER.match(owner) or not _REPO.match(name) or name in (".", ".."):
        return None
    return GitHubRepo(owner=owner, name=name, subfolder=_subfolder_path(parts[2:]))


def with_subfolder(repo: GitHubRepo, subfolder: Any) -> GitHubRepo:
    """The repository, marked as a monorepo when the registry's
    `subfolder` field names a real subfolder (not empty, `.` or `./`)."""
    if isinstance(subfolder, str) and subfolder.strip().strip("/") not in ("", ".", "./"):
        return replace(repo, subfolder=True)
    return repo


def namespace_owner(registry_name: str) -> str | None:
    """The GitHub owner a registry name's namespace claims, or None.

    - `io.github.<owner>/...`: the registry verified <owner> by GitHub sign-in.
    - `<tld>.<name>/...` (exactly two labels, e.g. `com.stripe`): the registry
      verified the publisher controls the domain `<name>.<tld>`, and <name>
      must also be the repository's owner. Longer namespaces (a subdomain,
      such as `app.vercel.<x>` on a shared host) claim no owner, so they are
      never offered: anyone can get a subdomain there.
    """
    namespace = registry_name.split("/", 1)[0]
    parts = namespace.split(".")
    if len(parts) == 3 and parts[0] == "io" and parts[1] == "github":
        return parts[2] if _OWNER.match(parts[2]) else None
    if len(parts) == 2 and parts != ["io", "github"] and parts[0].isalpha():
        return parts[1] if _OWNER.match(parts[1]) else None
    return None


def owner_matches(registry_name: str, owner: str) -> bool:
    """Whether the publisher's namespace is the repository's owner."""
    claimed = namespace_owner(registry_name)
    return claimed is not None and claimed.casefold() == owner.casefold()


# ---- official servers (Story 4.3d) ----------------------------------------------
#
# A company's own server: its registry name is a two-label domain namespace
# (`com.example/...`), which the registry verified the publisher controls,
# and one of its remotes is hosted on that domain or a subdomain of it
# (`https://mcp.example.com/...`). Decided from the registry entry alone: no
# network call, and no GitHub repository needed.

_DNS_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def namespace_domain(registry_name: str) -> str | None:
    """The domain a two-label namespace names (`com.example/x` is
    `example.com`), or None: longer namespaces (`app.vercel.x`), shorter
    ones, `io.github`, and labels that aren't valid DNS labels."""
    if not isinstance(registry_name, str) or "/" not in registry_name:
        return None
    parts = registry_name.split("/", 1)[0].lower().split(".")
    if len(parts) != 2 or parts == ["io", "github"]:
        return None
    if not all(_DNS_LABEL.match(part) for part in parts):
        return None
    tld, name = parts
    return f"{name}.{tld}"


def hosted_on(url: Any, domain: str) -> bool:
    """Whether `url` is an https URL on `domain` or a subdomain of it, with
    no credentials and no port other than 443."""
    if not isinstance(url, str):
        return False
    try:
        split = urlsplit(url)
        port = split.port
    except ValueError:
        return False
    if split.scheme.lower() != "https" or split.username is not None or split.password is not None:
        return False
    if port not in (None, 443):
        return False
    host = (split.hostname or "").lower()
    return host == domain or host.endswith("." + domain)


def official_remotes(server: Any) -> tuple[str, list[dict]] | None:
    """The domain and every remote of a registry server (the `server`
    object of an entry) hosted on it, in order, or None if there is none.
    The first of them that can be run makes the server official."""
    if not isinstance(server, dict):
        return None
    domain = namespace_domain(server.get("name"))  # type: ignore[arg-type]
    if domain is None:
        return None
    remotes = server.get("remotes") if isinstance(server.get("remotes"), list) else []
    on_domain = [r for r in remotes if isinstance(r, dict) and hosted_on(r.get("url"), domain)]
    return (domain, on_domain) if on_domain else None


def official_domain(entry: Any) -> str | None:
    """The domain an official registry entry is hosted on, or None."""
    if not isinstance(entry, dict):
        return None
    server = entry.get("server") if isinstance(entry.get("server"), dict) else entry
    found = official_remotes(server)
    return found[0] if found is not None else None


def official_line(domain: str) -> str:
    """How Pre-Flight labels an official server, in place of its trust line."""
    return f"official · hosted by {domain}"


def sign_in_note(domain: str) -> str:
    """Why an official server that needs a sign-in can't be ticked."""
    article = "an" if domain[:1].lower() in "aeiou" else "a"
    return f"Needs {article} {domain} sign-in, which this app can't do yet"


# ---- the answer and the bar ----------------------------------------------------

@dataclass(frozen=True)
class RepoSignals:
    """What GitHub says about a repository (None fields: not given)."""

    slug: str
    stars: int
    pushed_at: str | None
    archived: bool
    license: str | None
    # GitHub answered 404: no such public repository.
    missing: bool = False
    # GitHub redirected somewhere this doesn't follow.
    moved: bool = False
    # When it was checked (seconds since the epoch): cached 24 h from then.
    checked_at: float = 0.0

    def to_json(self) -> str:
        return json.dumps(
            {
                "slug": self.slug,
                "stars": self.stars,
                "pushed_at": self.pushed_at,
                "archived": self.archived,
                "license": self.license,
                "missing": self.missing,
                "moved": self.moved,
                "checked_at": self.checked_at,
            }
        )

    @classmethod
    def from_json(cls, raw: str) -> RepoSignals | None:
        try:
            data = json.loads(raw)
            checked_at = data["checked_at"]
            if not isinstance(checked_at, (int, float)) or isinstance(checked_at, bool):
                return None
            return cls(
                slug=str(data["slug"]),
                stars=int(data["stars"]),
                pushed_at=data["pushed_at"] if isinstance(data.get("pushed_at"), str) else None,
                archived=data["archived"] is True,
                license=data["license"] if isinstance(data.get("license"), str) else None,
                missing=data.get("missing") is True,
                moved=data.get("moved") is True,
                checked_at=float(checked_at),
            )
        except (ValueError, TypeError, KeyError):
            return None

    @property
    def fresh(self) -> bool:
        return 0 <= time.time() - self.checked_at < CACHE_SECONDS


def _parse_time(value: str | None) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _clean_license(text: Any) -> str | None:
    if not isinstance(text, str) or not text.strip() or text.strip() == "NOASSERTION":
        return None
    return re.sub(r"[^A-Za-z0-9 .+()-]", "", text.strip())[:MAX_LICENSE_CHARS] or None


def _license_of(value: Any) -> str | None:
    """The licence's SPDX id, or its name; "Other" for a licence GitHub
    couldn't identify (NOASSERTION). None without a licence key or name."""
    if not isinstance(value, dict):
        return None
    spdx, name = value.get("spdx_id"), value.get("name")
    has_any = any(isinstance(v, str) and v.strip() for v in (spdx, name, value.get("key")))
    if not has_any:
        return None
    return _clean_license(spdx) or _clean_license(name) or "Other"


def signals_of(data: Any, repo: GitHubRepo) -> RepoSignals | None:
    """GitHub's repository reply as signals, or None if it isn't one."""
    if not isinstance(data, dict):
        return None
    stars = data.get("stargazers_count")
    if not isinstance(stars, int) or isinstance(stars, bool):
        return None
    full_name = data.get("full_name")
    slug = full_name if isinstance(full_name, str) and "/" in full_name and len(full_name) <= 140 else repo.slug
    owner, _, name = slug.partition("/")
    if not _OWNER.match(owner) or not _REPO.match(name):
        slug = repo.slug
    pushed = data.get("pushed_at")
    return RepoSignals(
        slug=slug,
        stars=max(stars, 0),
        pushed_at=pushed if _parse_time(pushed) is not None else None,
        # Not saying it isn't archived counts as archived.
        archived=data.get("archived") is not False,
        license=_license_of(data.get("license")),
        checked_at=time.time(),
    )


def passes(signals: RepoSignals, now: datetime | None = None) -> bool:
    """The bar: >= 100 stars, pushed within 183 days, not archived, licensed."""
    if signals.missing or signals.moved or signals.archived or signals.license is None or signals.stars < MIN_STARS:
        return False
    pushed = _parse_time(signals.pushed_at)
    if pushed is None:
        return False
    now = now or datetime.now(UTC)
    return now - pushed <= timedelta(days=MAX_AGE_DAYS)


def pushed_timestamp(signals: RepoSignals) -> float:
    """When the repository was last pushed to (seconds since the epoch), 0
    if unknown: for ranking equal servers by the most recent push."""
    pushed = _parse_time(signals.pushed_at)
    return pushed.timestamp() if pushed is not None else 0.0


def repo_trust(signals: RepoSignals, repo: GitHubRepo) -> RepoTrust:
    return RepoTrust(
        repo=signals.slug,
        stars=signals.stars,
        pushed_at=signals.pushed_at or "",
        license=signals.license or "",
        monorepo=repo.subfolder,
    )


# ---- the cache -----------------------------------------------------------------

_memory: dict[str, RepoSignals] = {}
_memory_lock = threading.Lock()


def clear_cache() -> None:
    global _rate_limited_until
    with _memory_lock:
        _memory.clear()
        _rate_limited_until = 0.0


def cached(key: str) -> RepoSignals | None:
    """A repository's signals from memory, while still fresh."""
    with _memory_lock:
        signals = _memory.get(key)
        if signals is not None and not signals.fresh:
            del _memory[key]
            return None
    return signals


def remember(key: str, signals: RepoSignals) -> None:
    with _memory_lock:
        for stale in [k for k, s in _memory.items() if not s.fresh]:
            del _memory[stale]
        if signals.fresh:
            _memory[key] = signals


def read_redis(redis_client: Any, keys: list[str]) -> bool:
    """Load fresh cached signals for `keys` from Redis into memory. Blocking:
    call it from a worker thread. False after the first Redis error."""
    for key in keys:
        if cached(key) is not None:
            continue
        try:
            raw = redis_client.get(REDIS_PREFIX + key)
        except Exception as exc:  # noqa: BLE001 -- the cache is optional
            logger.warning("Couldn't read the GitHub check cache: %s", type(exc).__name__)
            return False
        if not raw:
            continue
        signals = RepoSignals.from_json(raw.decode() if isinstance(raw, bytes) else str(raw))
        if signals is not None and signals.fresh:
            remember(key, signals)
    return True


def write_redis(redis_client: Any, entries: dict[str, RepoSignals]) -> bool:
    """Store new signals in Redis until 24 h after they were checked.
    Blocking: call it from a worker thread. False after the first error."""
    for key, signals in entries.items():
        remaining = int(CACHE_SECONDS - (time.time() - signals.checked_at))
        if remaining <= 0:
            continue
        try:
            redis_client.set(REDIS_PREFIX + key, signals.to_json(), ex=remaining)
        except Exception as exc:  # noqa: BLE001 -- the cache is optional
            logger.warning("Couldn't write the GitHub check cache: %s", type(exc).__name__)
            return False
    return True


# ---- the rate limit ----------------------------------------------------------------

_rate_limited_until = 0.0


def rate_limited() -> bool:
    """GitHub said the rate limit is used up, and it hasn't reset yet."""
    with _memory_lock:
        return time.time() < _rate_limited_until


def _note_rate_limit(response: httpx.Response) -> None:
    global _rate_limited_until
    if response.status_code not in (403, 429) or response.headers.get("x-ratelimit-remaining") != "0":
        return
    now = time.time()
    try:
        reset = float(response.headers.get("x-ratelimit-reset", ""))
    except ValueError:
        reset = now + MAX_RATE_LIMIT_SECONDS
    until = min(max(reset, now), now + MAX_RATE_LIMIT_SECONDS)
    with _memory_lock:
        _rate_limited_until = max(_rate_limited_until, until)
    logger.warning("GitHub's rate limit is used up; not checking repositories for %d s", int(until - now))


# ---- checking ------------------------------------------------------------------


def _default_transport() -> httpx.AsyncBaseTransport | None:
    """The transport for real checks (None: httpx's own). Tests replace
    this, so they never reach the real GitHub API."""
    return None


def client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """An unauthenticated GitHub API client: no token, no cookies."""
    return httpx.AsyncClient(
        transport=transport if transport is not None else _default_transport(),
        timeout=REQUEST_TIMEOUT_SECONDS,
        follow_redirects=False,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "claude-wrapper"},
    )


def _redirect_target(response: httpx.Response) -> str | None:
    """Where a moved repository now is, if that stays on the GitHub API
    under /repos/ or /repositories/<id>; else None."""
    location = response.headers.get("location")
    if not location:
        return None
    target = urljoin(str(response.request.url), location)
    try:
        split = urlsplit(target)
        port = split.port
    except ValueError:
        return None
    if split.scheme != "https" or split.hostname != GITHUB_API_HOST or port is not None:
        return None
    if split.username or split.password or split.query or split.fragment or not _REDIRECT_PATH.match(split.path):
        return None
    return f"https://{GITHUB_API_HOST}{split.path}"


def _below(repo: GitHubRepo, **flags: bool) -> RepoSignals:
    return RepoSignals(
        slug=repo.slug, stars=0, pushed_at=None, archived=False, license=None, checked_at=time.time(), **flags
    )


async def _read(http: httpx.AsyncClient, url: str) -> tuple[httpx.Response, Any]:
    async with http.stream("GET", url, timeout=REQUEST_TIMEOUT_SECONDS) as response:
        if response.status_code != 200:
            return response, None
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > MAX_RESPONSE_BYTES:
                raise ValueError("GitHub's reply was too large")
    return response, json.loads(bytes(body))


async def check(http: httpx.AsyncClient, repo: GitHubRepo) -> RepoSignals | None:
    """The repository's signals, from the memory cache or GitHub; None if
    the check failed (GitHub down, slow, rate-limited or a bad reply). New
    answers are put in the memory cache; the caller writes them to Redis."""
    found = cached(repo.key)
    if found is not None:
        return found
    if rate_limited():
        return None
    # Only the owner and repo name are sent, in the path.
    url = f"{GITHUB_API}/{repo.owner}/{repo.name}"
    try:
        for hop in range(2):
            response, data = await _read(http, url)
            if response.status_code in _REDIRECTS:
                target = _redirect_target(response)
                if target is None or hop == 1:
                    signals: RepoSignals | None = _below(repo, moved=True)
                    break
                url = target
                continue
            if response.status_code == 404:
                signals = _below(repo, missing=True)
                break
            _note_rate_limit(response)
            response.raise_for_status()
            signals = signals_of(data, repo)
            break
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Couldn't check a found server's GitHub repository: %s", type(exc).__name__)
        return None
    if signals is None:
        return None
    remember(repo.key, signals)
    return signals


# ---- how Pre-Flight shows it ---------------------------------------------------------


def relative_time(iso: str, now: datetime | None = None) -> str:
    """'today', 'yesterday', '3 days ago', '2 weeks ago', '5 months ago'."""
    when = _parse_time(iso)
    if when is None:
        return "at an unknown time"
    days = max(((now or datetime.now(UTC)) - when).days, 0)
    if days == 0:
        return "today"
    if days == 1:
        return "yesterday"
    if days < 14:
        return f"{days} days ago"
    if days < 60:
        return f"{days // 7} weeks ago"
    if days < 365:
        return f"{days // 30} months ago"
    years = days // 365
    return "1 year ago" if years == 1 else f"{years} years ago"


def trust_line(trust: RepoTrust, now: datetime | None = None) -> str:
    """'★ 1,234 · updated 3 weeks ago · MIT · github.com/owner/repo'."""
    return f"★ {trust.stars:,} · updated {relative_time(trust.pushed_at, now)} · {trust.license} · github.com/{trust.repo}"
