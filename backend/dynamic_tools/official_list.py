"""The built-in, reviewed list of companies' own hosted MCP servers (Story 4.3e).

Many companies' own servers aren't in the public MCP Registry (Slack's,
at `https://mcp.slack.com/mcp`, isn't), so the registry alone can't find
them. `official_servers.json` lists them: each entry was probed (an MCP
`initialize` answered with 401 plus `WWW-Authenticate`, or 200 for one that
needs no sign-in) before it was added. Adding an entry that wasn't probed
needs the developer's OK.

Looked up by a sanitised service word (its `service` or one of its
`aliases`, case-insensitive), before the registry: the list wins. Nothing
here makes a network call.

Loaded and validated once, on first use. An invalid file is a test failure
(`load` raises); at runtime it is logged and the list is treated as empty.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import threading
from datetime import date
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .models import InstallSpec, ServerSummary

logger = logging.getLogger(__name__)

LIST_PATH = Path(__file__).with_name("official_servers.json")

# "oauth": the app can register itself with the server's sign-in (dynamic
# client registration). "oauth-client": you create an app and give its
# client ID. "token": you paste a personal token. "none": no sign-in.
Auth = Literal["oauth", "oauth-client", "token", "none"]

_WORD = re.compile(r"^[a-z0-9]{2,40}$")
_DOMAIN = re.compile(r"^(?=.{4,100}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
_URL = re.compile(r"^https://[a-z0-9.-]+(?:/[A-Za-z0-9._~/-]*)?$")


class ListedServer(BaseModel):
    """One reviewed entry: a company's own hosted MCP server."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    service: str
    aliases: list[str] = Field(default_factory=list)
    title: str = Field(min_length=1, max_length=60)
    url: str = Field(max_length=300)
    transport: Literal["http", "sse"]
    domain: str
    # Reviewed hosts other than `domain` the server may be at (Sentry's is
    # on sentry.dev, GitHub's on githubcopilot.com).
    hosts: list[str] = Field(default_factory=list)
    signup_url: str = Field(max_length=300)
    # Story 4.3f: where to create a personal token ("token"), when known.
    token_url: str | None = Field(default=None, max_length=300)
    auth: Auth
    verified: date

    @field_validator("service")
    @classmethod
    def _service_word(cls, value: str) -> str:
        if not _WORD.match(value):
            raise ValueError("service must be one lower-case word")
        return value

    @field_validator("aliases")
    @classmethod
    def _alias_words(cls, value: list[str]) -> list[str]:
        if any(not _WORD.match(alias) for alias in value) or len(set(value)) != len(value):
            raise ValueError("aliases must be distinct lower-case words")
        return value

    @field_validator("url", "signup_url", "token_url")
    @classmethod
    def _https(cls, value: str | None) -> str | None:
        if value is not None and not _URL.match(value):
            raise ValueError("must be a plain https URL")
        return value

    @field_validator("domain")
    @classmethod
    def _domain(cls, value: str) -> str:
        if not _is_domain(value):
            raise ValueError("domain must be a lower-case domain name")
        return value

    @field_validator("hosts")
    @classmethod
    def _hosts(cls, value: list[str]) -> list[str]:
        if any(not _is_domain(host) for host in value):
            raise ValueError("hosts must be lower-case domain names")
        return value

    @model_validator(mode="after")
    def _checked(self) -> "ListedServer":
        if self.service in self.aliases:
            raise ValueError("an alias repeats the service")
        if not _on(_host(self.url), [self.domain, *self.hosts]):
            raise ValueError("url must be on its domain or one of its reviewed hosts")
        if not _on(_host(self.signup_url), [self.domain]):
            raise ValueError("signup_url must be on its domain")
        if self.token_url is not None and not _on(_host(self.token_url), [self.domain]):
            raise ValueError("token_url must be on its domain")
        return self

    @property
    def host(self) -> str:
        return _host(self.url)

    @property
    def words(self) -> list[str]:
        return [self.service, *self.aliases]

    @property
    def registry_name(self) -> str:
        """The name it goes by in the plan: its domain's namespace, as the
        registry would write it (`slack.com` is `com.slack/mcp`)."""
        return ".".join(reversed(self.domain.split("."))) + "/mcp"


def _is_domain(value: str) -> bool:
    """A lower-case domain name of at least two labels, not an IP address."""
    if not isinstance(value, str) or not _DOMAIN.match(value):
        return False
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return not value.rsplit(".", 1)[-1].isdigit()
    return False


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _on(host: str, domains: list[str]) -> bool:
    """A domain-name host (never an IP literal or a single label) on one of
    `domains` or a subdomain of one."""
    if not _is_domain(host):
        return False
    return any(host == domain or host.endswith("." + domain) for domain in domains)


class OfficialList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    servers: list[ListedServer]

    @model_validator(mode="after")
    def _unique(self) -> "OfficialList":
        seen: set[str] = set()
        for server in self.servers:
            for word in server.words:
                if word in seen:
                    raise ValueError(f"{word!r} names more than one entry")
                seen.add(word)
        names = [s.registry_name for s in self.servers]
        if len(set(names)) != len(names):
            raise ValueError("two entries share a domain")
        return self


class InvalidOfficialList(ValueError):
    """The built-in list file can't be read or doesn't validate."""


def load(path: Path = LIST_PATH) -> list[ListedServer]:
    """Read and validate the list. Raises `InvalidOfficialList`."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return OfficialList.model_validate(data).servers
    except (OSError, ValueError, ValidationError) as exc:
        raise InvalidOfficialList(f"The built-in list of official MCP servers is invalid: {exc}") from exc


_loaded: list[ListedServer] | None = None
_lock = threading.Lock()


def servers() -> list[ListedServer]:
    """The list, loaded once. Invalid: logged, and treated as empty."""
    global _loaded
    with _lock:
        if _loaded is None:
            try:
                _loaded = load()
            except InvalidOfficialList as exc:
                logger.error("%s; using no built-in official servers", exc)
                _loaded = []
        return _loaded


def reset() -> None:
    """Load the list again on next use (tests)."""
    global _loaded
    with _lock:
        _loaded = None


def lookup(word: str) -> ListedServer | None:
    """The entry a service word names (its service or an alias), or None."""
    folded = (word or "").strip().casefold()
    return next((server for server in servers() if folded in server.words), None)


def summary_of(server: ListedServer, capability: str | None = None) -> ServerSummary:
    """A listed server as the plan stores it: like an official registry
    server (origin "registry", run only from its remote), plus how you sign
    in and where to sign up."""
    install = InstallSpec(
        registry_name=server.registry_name,
        version=server.verified.isoformat(),
        remote_url=server.url,
        remote_type=server.transport,
    )
    return ServerSummary(
        name=server.registry_name,
        scope="run",
        origin="registry",
        install=install,
        publisher=server.domain,
        website_url=server.signup_url,
        description=f"{server.title}'s own hosted MCP server.",
        capability=capability,
        official=server.domain,
        listed=True,
        service=server.service,
        service_title=server.title,
        auth=server.auth,
        signup_url=server.signup_url,
        token_url=server.token_url,
    )


def _article(word: str) -> str:
    return "an" if word[:1].lower() in "aeiou" else "a"


def access_need(server: ServerSummary) -> str | None:
    """What a server from the list needs from you, from how it signs you
    in: "Needs a Slack sign-in" (oauth), "Needs a Slack app's client ID"
    (oauth-client), "Needs a GitHub token" (token). None for one that needs
    nothing, or not from the list."""
    if not server.listed or server.auth in (None, "none"):
        return None
    title = server.service_title or server.official or server.name
    if server.auth == "oauth":
        return f"Needs {_article(title)} {title} sign-in"
    if server.auth == "oauth-client":
        return f"Needs {_article(title)} {title} app's client ID"
    return f"Needs {_article(title)} {title} token"


def sign_in_warning_for(auth: str | None, title: str) -> str | None:
    """Story 4.3f: what you'll be asked for during the run, from how a
    server signs you in."""
    if auth == "oauth":
        return f"You'll be asked to sign in to {title} when the agent needs it."
    if auth == "oauth-client":
        return f"You'll be asked for {_article(title)} {title} app's client ID and to sign in when the agent needs it."
    if auth == "token":
        return f"You'll be asked for {_article(title)} {title} token when the agent needs it."
    return None


def sign_in_warning(server: ServerSummary, signed_out: bool = False) -> str | None:
    """Story 4.3f: the Pre-Flight warning for a server that signs you in
    during the run: from the list's auth, or (a registry server that asked
    for a sign-in when listed, `signed_out`) as for "oauth"."""
    title = server.service_title or server.official or server.name
    if server.listed and server.auth not in (None, "none"):
        return sign_in_warning_for(server.auth, title)
    if signed_out or server.auth in ("oauth", "oauth-client", "token"):
        return sign_in_warning_for(server.auth if server.auth in ("oauth-client", "token") else "oauth", title)
    return None


def official_label(server: ServerSummary) -> str | None:
    """How Pre-Flight labels an official server: a list server by its title
    and the host it is really at; a registry-only one by its domain, saying
    it isn't on the reviewed list."""
    if server.official is None:
        return None
    if server.listed:
        host = (urlsplit(server.install.remote_url or "").hostname if server.install else None) or server.official
        return f"official · {server.service_title or server.official}'s server at {host}"
    return f"official · hosted by {server.official} — not on the reviewed list"
