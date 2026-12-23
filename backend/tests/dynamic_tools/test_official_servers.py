"""Story 4.3d: a company's own server -- its registry namespace is a domain
(`com.example`) and it is hosted on that domain (`mcp.example.com`) -- is
offered without the GitHub bar, ranked first, and run only from that
remote; one that asks for a sign-in when listed can't be ticked. Example
domains only; the registry, GitHub and every remote are stand-ins."""

from __future__ import annotations

import asyncio
import http.server
import threading
from pathlib import Path

import httpx
import pytest
from mcp import McpError
from mcp.types import ErrorData

from dynamic_tools import registry, trust
from dynamic_tools.models import InstallSpec, ServerSummary
from dynamic_tools.registry import summary_of
from tests.dynamic_tools.test_mcp_registry import find, github, npm_entry, repo_reply, serving


def hosted(name: str = "com.example/mcp", url: str = "https://mcp.example.com/mcp", **server) -> dict:
    """A registry entry with one keyless remote and no repository."""
    return {
        "server": {
            "name": name,
            "description": "Example notes.",
            "version": "1.0.0",
            "remotes": [{"type": "streamable-http", "url": url}],
            **server,
        },
        "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active", "isLatest": True}},
    }


def community(name: str, repo: str, description: str = "Example notes.") -> dict:
    entry = npm_entry(name, description=description)
    entry["server"]["repository"] = {"url": f"https://github.com/{repo}", "source": "github"}
    entry["server"]["packages"][0]["environmentVariables"] = []
    return entry


def names(result: registry.SearchResult) -> list[str]:
    return [s.name for s in result.servers]


# --- the official check: every row of the matrix ------------------------------------


@pytest.mark.parametrize(
    ("name", "url", "domain"),
    [
        ("com.example/mcp", "https://mcp.example.com/mcp", "example.com"),
        ("com.acme/x", "https://acme.com/mcp", "acme.com"),
        ("com.example/x", "https://deep.mcp.example.com/mcp", "example.com"),
        ("com.example/x", "https://mcp.example.com:443/mcp", "example.com"),
        ("COM.Example/x", "https://MCP.EXAMPLE.COM/mcp", "example.com"),
    ],
)
def test_a_server_hosted_on_its_namespace_domain_is_official(name: str, url: str, domain: str) -> None:
    assert trust.official_domain(hosted(name, url)) == domain
    summary = summary_of(hosted(name, url), "notes")
    assert summary is not None and summary.official == domain
    assert summary.install is not None and summary.install.remote_url == url


@pytest.mark.parametrize(
    ("name", "url"),
    [
        ("com.example/x", "https://mcp.example.com.evil.io/mcp"),  # look-alike host
        ("com.example/x", "https://evilexample.com/mcp"),  # look-alike host
        ("com.example/x", "https://example.other.io/mcp"),  # another domain
        ("com.example/x", "https://example-mcp.other.io/mcp"),
        ("com.example/x", "http://mcp.example.com/mcp"),  # not https
        ("com.example/x", "https://mcp.example.com:8443/mcp"),  # another port
        ("com.example/x", "https://user@mcp.example.com/mcp"),  # userinfo
        ("app.vercel.example/x", "https://example.vercel.app/mcp"),  # three labels
        ("ai.payments.managed/x", "https://managed.payments.ai/mcp"),
        ("io.github/x", "https://github.io/mcp"),
        ("io.github.ann/x", "https://ann.github.io/mcp"),
        ("com.example-/x", "https://mcp.example-.com/mcp"),  # not a DNS label
        ("com.-example/x", "https://mcp.-example.com/mcp"),
    ],
)
def test_anything_else_is_not_official(name: str, url: str) -> None:
    assert trust.official_domain(hosted(name, url)) is None
    # Otherwise runnable (a package too): a summary, run from the package.
    entry = hosted(name, url)
    entry["server"]["packages"] = npm_entry(name)["server"]["packages"]
    summary = summary_of(entry, "notes")
    assert summary is not None and summary.official is None and summary.install.package_type == "npm"


@pytest.mark.parametrize(
    "url",
    [
        "https://mcp.example.com.evil.io/mcp",
        "https://evilexample.com/mcp",
        "https://example.other.io/mcp",
        "https://mcp.example.com:8443/mcp",
    ],
)
def test_a_runnable_remote_off_the_domain_is_offered_as_third_party(url: str) -> None:
    summary = summary_of(hosted("com.example/x", url), "notes")

    assert summary is not None and summary.official is None and summary.install.remote_url == url


def test_a_package_only_entry_is_not_official() -> None:
    entry = npm_entry("com.example/x")
    entry["server"].pop("repository")

    summary = summary_of(entry, "notes")

    assert summary is not None and summary.official is None and summary.install.package_type == "npm"


def test_only_the_official_remote_is_used_never_a_package_or_another_remote() -> None:
    entry = npm_entry("com.example/x")
    entry["server"]["remotes"] = [
        {"type": "streamable-http", "url": "https://elsewhere.other.io/mcp"},
        {"type": "sse", "url": "https://mcp.example.com/sse"},
    ]

    summary = summary_of(entry, "notes")

    assert summary is not None and summary.official == "example.com"
    assert summary.install == InstallSpec(
        registry_name="com.example/x", version="1.2.0", remote_url="https://mcp.example.com/sse", remote_type="sse"
    )
    assert registry.config_entry(summary, None) == {"type": "sse", "url": "https://mcp.example.com/sse"}


@pytest.mark.parametrize(
    "first",
    [
        {"type": "streamable-http", "url": "https://mcp.example.com/{tenant}/mcp", "variables": {"tenant": {}}},
        {"type": "websocket", "url": "https://mcp.example.com/ws"},
    ],
)
def test_the_first_on_domain_remote_that_can_run_is_used(first: dict) -> None:
    entry = npm_entry("com.example/x")
    entry["server"]["remotes"] = [first, {"type": "streamable-http", "url": "https://api.example.com/mcp"}]

    summary = summary_of(entry, "notes")

    assert summary is not None and summary.official == "example.com"
    assert (summary.install.package_type, summary.install.remote_url) == (None, "https://api.example.com/mcp")


def test_an_official_remote_that_cant_be_run_makes_it_not_official() -> None:
    entry = hosted()
    entry["server"]["remotes"][0]["variables"] = {"tenant": {"isRequired": True}}

    assert summary_of(entry, "notes") is None


def test_the_latest_version_decides_and_no_repository_is_needed() -> None:
    old = hosted()
    old["_meta"]["io.modelcontextprotocol.registry/official"]["isLatest"] = False

    assert summary_of(old, "notes") is None
    assert summary_of(hosted(), "notes").repo_url is None


def test_the_labels() -> None:
    assert trust.official_line("example.com") == "official · hosted by example.com"
    assert trust.sign_in_note("example.com") == "Needs an example.com sign-in, which this app can't do yet"
    assert trust.sign_in_note("acme.com") == "Needs an acme.com sign-in, which this app can't do yet"
    assert trust.sign_in_note("notes.dev") == "Needs a notes.dev sign-in, which this app can't do yet"


# --- searching: offered without GitHub, ranked first ---------------------------------


def test_an_official_server_is_offered_with_no_github_call() -> None:
    seen: list[httpx.Request] = []

    result = find(["example"], serving({"example": [hosted()]}), github(seen=seen))

    assert names(result) == ["com.example/mcp"] and seen == []
    assert result.servers[0].official == "example.com" and result.servers[0].trust is None
    assert result.notes == []


def test_an_official_server_with_a_repository_still_skips_github() -> None:
    entry = hosted()
    entry["server"]["repository"] = {"url": "https://github.com/example/mcp", "source": "github"}
    seen: list[httpx.Request] = []

    result = find(["example"], serving({"example": [entry]}), github(seen=seen))

    assert names(result) == ["com.example/mcp"] and seen == []


def test_a_company_hosting_a_server_for_another_service_is_not_official() -> None:
    # `com.hoster` hosts a server on hoster.com for the "example" service: it
    # is the hoster's, not example's, so it needs the GitHub bar, and its
    # stale repository fails it.
    entry = hosted("com.hoster/example", "https://hoster.com/example/mcp")
    entry["server"]["repository"] = {"url": "https://github.com/hoster/mcp", "source": "github"}
    repos = {"hoster/mcp": repo_reply("hoster/mcp", stars=500, days_ago=365)}

    result = find(["example"], serving({"example": [entry]}), github(repos))

    assert result.servers == []
    assert result.notes == ["Found 1 server for example, none well-established enough"]


def test_a_company_hosting_another_service_is_third_party_even_when_it_passes() -> None:
    entry = hosted("com.hoster/example", "https://hoster.com/example/mcp")
    entry["server"]["repository"] = {"url": "https://github.com/hoster/mcp", "source": "github"}

    result = find(["example"], serving({"example": [entry]}), github())

    assert names(result) == ["com.hoster/example"]
    assert result.servers[0].official is None and result.servers[0].trust is not None


def test_a_look_alike_goes_through_the_github_gate() -> None:
    look_alike = hosted("com.example/x", "https://mcp.example.com.evil.io/mcp")
    seen: list[httpx.Request] = []

    result = find(["notes"], serving({"notes": [look_alike]}), github(seen=seen))

    assert result.servers == [] and seen == []
    assert result.notes == ["Found 1 server for notes, none well-established enough"]


def test_official_first_then_stars_then_the_most_recent_push() -> None:
    entries = {
        "example": [
            community("io.github.a/notes", "a/notes"),
            community("io.github.b/notes", "b/notes"),
            community("io.github.c/notes", "c/notes"),
            hosted("com.example/mcp"),
        ]
    }
    repos = {
        "a/notes": repo_reply("a/notes", stars=300, days_ago=90),
        "b/notes": repo_reply("b/notes", stars=900),
        "c/notes": repo_reply("c/notes", stars=300, days_ago=2),
    }

    result = find(["example"], serving(entries), github(repos))

    assert names(result) == [
        "com.example/mcp",
        "io.github.b/notes",
        "io.github.c/notes",
        "io.github.a/notes",
    ]


def test_caps_apply_after_ranking_with_official_servers_mixed_in() -> None:
    third_party = [community(f"io.github.p/n{i}", f"p/n{i}") for i in range(6)]
    official = [hosted("com.example/notes", "https://mcp.example.com/mcp")]
    other = [community(f"io.github.w/w{i}", f"w/w{i}", "Example weather.") for i in range(5)]

    repos = {f"p/n{i}": repo_reply(f"p/n{i}", stars=1000 - i) for i in range(6)}
    repos |= {f"w/w{i}": repo_reply(f"w/w{i}", stars=1000 - i) for i in range(5)}

    result = find(["example", "weather"], serving({"example": third_party + official, "weather": other}), github(repos))

    assert names(result)[:5] == ["com.example/notes", "io.github.p/n0", "io.github.p/n1", "io.github.p/n2", "io.github.p/n3"]
    assert len(result.servers) == 10 and [s.capability for s in result.servers].count("weather") == 5


# --- listing: a sign-in it can't do ---------------------------------------------------


def official_summary(url: str = "https://mcp.example.com/mcp", official: str | None = "example.com") -> ServerSummary:
    return ServerSummary(
        name="com.example/mcp",
        scope="run",
        origin="registry",
        install=InstallSpec(registry_name="com.example/mcp", version="1.0.0", remote_url=url, remote_type="http"),
        official=official,
        capability="notes",
    )


def _unauthorized(headers: dict[str, str]) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://mcp.example.com/mcp")
    response = httpx.Response(401, headers=headers, request=request)
    return httpx.HTTPStatusError("401", request=request, response=response)


def _listing_raising(monkeypatch, exc: BaseException, root: Path) -> registry.FoundListing:
    async def failing(config, timeout):
        raise exc

    monkeypatch.setattr(registry, "list_tools", failing)
    return asyncio.run(registry.list_found_tools("plan-1", official_summary(), root))


@pytest.mark.parametrize(
    "exc",
    [
        _unauthorized({"WWW-Authenticate": 'Bearer resource_metadata="https://mcp.example.com/.well-known/x"'}),
        ExceptionGroup("tg", [_unauthorized({"www-authenticate": "Bearer"})]),
        McpError(ErrorData(code=-32001, message="Unauthorized: sign in first")),
    ],
)
def test_a_sign_in_request_says_so(monkeypatch, exc: BaseException, tmp_path: Path) -> None:
    listing = _listing_raising(monkeypatch, exc, tmp_path)

    assert listing.needs_sign_in and listing.tools == []
    assert listing.reason == "Needs an example.com sign-in, which this app can't do yet"
    assert registry.listings_for("plan-1")["com.example/mcp"].needs_sign_in


@pytest.mark.parametrize(
    "exc",
    [_unauthorized({}), TimeoutError(), httpx.ConnectError("down"), McpError(ErrorData(code=-1, message="boom"))],
)
def test_other_failures_are_failed_listings(monkeypatch, exc: BaseException, tmp_path: Path) -> None:
    listing = _listing_raising(monkeypatch, exc, tmp_path)

    assert not listing.needs_sign_in and listing.reason


def test_a_third_party_server_asking_for_a_sign_in_is_a_failed_listing(monkeypatch, tmp_path: Path) -> None:
    async def failing(config, timeout):
        raise _unauthorized({"WWW-Authenticate": "Bearer"})

    monkeypatch.setattr(registry, "list_tools", failing)
    listing = asyncio.run(registry.list_found_tools("plan-1", official_summary(official=None), tmp_path))

    assert not listing.needs_sign_in and "HTTP 401" in (listing.reason or "")


class _SignIn(http.server.BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Bearer realm="example"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST

    def log_message(self, *args) -> None:
        pass


def test_a_real_401_with_www_authenticate_is_a_sign_in(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv(registry.TEST_LOCAL_URLS_ENV, "1")
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SignIn)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        summary = official_summary(url=f"http://127.0.0.1:{httpd.server_address[1]}/mcp")
        listing = asyncio.run(registry.list_found_tools("plan-1", summary, tmp_path, timeout=5.0))
    finally:
        httpd.shutdown()

    assert listing.needs_sign_in and listing.reason == "Needs an example.com sign-in, which this app can't do yet"


class _SseSignIn(_SignIn):
    """An SSE endpoint that asks for a sign-in on its event stream."""


def test_a_real_sse_401_with_www_authenticate_is_a_sign_in(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv(registry.TEST_LOCAL_URLS_ENV, "1")
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SseSignIn)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{httpd.server_address[1]}/sse"
        summary = official_summary(url=url).model_copy(
            update={"install": InstallSpec(registry_name="com.example/mcp", version="1.0.0", remote_url=url, remote_type="sse")}
        )
        listing = asyncio.run(registry.list_found_tools("plan-1", summary, tmp_path, timeout=5.0))
    finally:
        httpd.shutdown()

    assert listing.needs_sign_in and listing.reason == "Needs an example.com sign-in, which this app can't do yet"


def test_tests_never_reach_a_remote_mcp_server(tmp_path: Path) -> None:
    listing = asyncio.run(registry.list_found_tools("plan-2", official_summary(), tmp_path, timeout=1.0))

    assert not listing.needs_sign_in and "connect" in (listing.reason or "")


def test_known_tool_names_come_from_an_earlier_listing(monkeypatch, tmp_path: Path) -> None:
    from dynamic_tools.discovery import ToolListing
    from dynamic_tools.models import ServerTool

    async def listing(config, timeout):
        return ToolListing([ServerTool(name="add_note"), ServerTool(name="search_notes")])

    monkeypatch.setattr(registry, "list_tools", listing)
    assert registry.listed_tool_names("com.example/mcp") is None

    asyncio.run(registry.list_found_tools("plan-1", official_summary(), tmp_path))

    assert registry.listed_tool_names("com.example/mcp") == ["add_note", "search_notes"]
