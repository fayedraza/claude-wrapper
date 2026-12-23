"""Story 4.3e: the built-in, reviewed list of companies' own hosted MCP
servers: loaded and validated, looked up by service or alias, stored like an
official registry server, and never contacted before the run when it signs
you in. No test reaches any company's endpoint."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest

from dynamic_tools import official_list, registry
from dynamic_tools.official_list import InvalidOfficialList, ListedServer, access_need, load, lookup, summary_of


def _entry(**update) -> dict:
    entry = {
        "service": "example",
        "aliases": [],
        "title": "Example",
        "url": "https://mcp.example.com/mcp",
        "transport": "http",
        "domain": "example.com",
        "signup_url": "https://example.com",
        "auth": "oauth",
        "verified": "2026-12-22",
    }
    return entry | update


def _write(tmp_path: Path, data) -> Path:
    path = tmp_path / "list.json"
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


# --- the seed list -----------------------------------------------------------------


def test_the_seed_list_is_valid_https_with_unique_services_and_aliases() -> None:
    servers = load()

    assert len(servers) == 33
    services = [s.service for s in servers]
    assert len(set(services)) == len(services)
    words = [w for s in servers for w in s.words]
    assert len(set(words)) == len(words)  # no alias shared between entries, or with a service
    for server in servers:
        assert server.url.startswith("https://") and server.signup_url.startswith("https://")
        assert server.signup_url == f"https://{server.domain}"
        assert registry._https_url(server.url) == server.url
        assert server.verified.isoformat() == "2026-12-22"


def test_the_seed_list_has_the_probed_entries() -> None:
    by_service = {s.service: s for s in load()}

    slack = by_service["slack"]
    assert (slack.url, slack.domain, slack.auth, slack.transport) == (
        "https://mcp.slack.com/mcp",
        "slack.com",
        "oauth-client",
        "http",
    )
    assert by_service["atlassian"].aliases == ["jira", "confluence"]
    assert by_service["square"].transport == "sse"
    assert by_service["github"].auth == "token"
    assert by_service["huggingface"].auth == "none"


# --- validation ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        _entry(url="http://mcp.example.com/mcp"),
        _entry(signup_url="javascript:alert(1)"),
        _entry(url="https://user@mcp.example.com/mcp"),
        _entry(service="Two Words"),
        _entry(aliases=["Bad Alias"]),
        _entry(aliases=["example"]),
        _entry(transport="websocket"),
        _entry(auth="password"),
        _entry(domain="not a domain"),
        _entry(verified="someday"),
        _entry(extra="field"),
    ],
)
def test_a_bad_entry_fails_to_load(tmp_path: Path, bad: dict) -> None:
    with pytest.raises(InvalidOfficialList):
        load(_write(tmp_path, {"servers": [bad]}))


@pytest.mark.parametrize(
    "servers",
    [
        [_entry(), _entry(domain="other.com")],  # the same service twice
        [_entry(aliases=["notes"]), _entry(service="other", domain="other.com", aliases=["notes"])],  # a shared alias
        [_entry(), _entry(service="notes", domain="other.com", aliases=["example"])],  # an alias that is a service
        [_entry(), _entry(service="other")],  # the same domain twice
    ],
)
def test_entries_must_not_share_a_word_or_domain(tmp_path: Path, servers: list[dict]) -> None:
    with pytest.raises(InvalidOfficialList):
        load(_write(tmp_path, {"servers": servers}))


@pytest.mark.parametrize("raw", ["{not json", "[]", '{"servers": "x"}'])
def test_a_damaged_file_fails_to_load(tmp_path: Path, raw: str) -> None:
    with pytest.raises(InvalidOfficialList):
        load(_write(tmp_path, raw))


def test_at_runtime_a_bad_file_is_logged_and_the_list_is_empty(tmp_path: Path, monkeypatch, caplog) -> None:
    monkeypatch.setattr(official_list, "LIST_PATH", _write(tmp_path, "{not json"))
    # The default argument was bound at import: load the bad file instead.
    monkeypatch.setattr(official_list, "load", lambda: load(official_list.LIST_PATH))

    with caplog.at_level(logging.ERROR):
        assert official_list.servers() == []
    assert lookup("slack") is None
    assert "built-in list of official MCP servers is invalid" in caplog.text


# --- looking up ---------------------------------------------------------------------------


@pytest.mark.parametrize(("word", "service"), [("slack", "slack"), ("Slack", "slack"), ("jira", "atlassian"), ("CONFLUENCE", "atlassian")])
def test_a_service_or_alias_finds_its_entry(word: str, service: str) -> None:
    found = lookup(word)

    assert found is not None and found.service == service


def test_an_unknown_word_finds_nothing() -> None:
    assert lookup("evernote") is None and lookup("") is None


def test_a_listed_server_is_stored_like_an_official_registry_server(tmp_path: Path) -> None:
    summary = summary_of(lookup("slack"), "messaging")

    assert (summary.name, summary.origin, summary.scope, summary.official, summary.listed) == (
        "com.slack/mcp",
        "registry",
        "run",
        "slack.com",
        True,
    )
    assert (summary.service, summary.service_title, summary.auth, summary.signup_url) == (
        "slack",
        "Slack",
        "oauth-client",
        "https://slack.com",
    )
    assert summary.capability == "messaging" and summary.setup_needs == []
    # It runs from the list's URL only, through the same fixed templates.
    assert registry.config_entry(summary, None) == {"type": "http", "url": "https://mcp.slack.com/mcp"}
    config = registry.server_config(summary, None, tmp_path)
    assert (config.kind, config.url) == ("http", "https://mcp.slack.com/mcp")


def test_names_come_from_the_domain() -> None:
    names = {s.service: s.registry_name for s in load()}

    assert names["github"] == "com.github/mcp" and names["huggingface"] == "co.huggingface/mcp"


# --- what it needs from you ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("word", "line"),
    [
        ("notion", "Needs a Notion sign-in"),
        ("slack", "Needs a Slack app's client ID"),
        ("asana", "Needs an Asana app's client ID"),
        ("github", "Needs a GitHub token"),
        ("huggingface", None),
    ],
)
def test_the_need_line_comes_from_how_it_signs_you_in(word: str, line: str | None) -> None:
    assert access_need(summary_of(lookup(word))) == line


def test_a_server_that_signs_you_in_is_never_contacted_before_the_run(monkeypatch, tmp_path: Path) -> None:
    async def never(config, timeout):  # pragma: no cover -- must not be called
        raise AssertionError("contacted before the run")

    monkeypatch.setattr(registry, "list_tools", never)
    for word in ("notion", "slack", "github"):
        summary = summary_of(lookup(word))
        assert registry.signs_in_first(summary)
        listing = asyncio.run(registry.list_found_tools("plan-1", summary, tmp_path))
        assert listing.needs_sign_in and listing.tools == []
        # Story 4.3f: what you'll be asked for during the run.
        assert listing.reason == official_list.sign_in_warning(summary)


def test_a_server_that_needs_no_sign_in_can_be_listed() -> None:
    assert not registry.signs_in_first(summary_of(lookup("huggingface")))


def test_a_listed_server_model_is_frozen() -> None:
    server = lookup("slack")

    assert isinstance(server, ListedServer)
    with pytest.raises(Exception):
        server.url = "https://evil.example/mcp"  # type: ignore[misc]


# --- Story 4.3e review: every seed entry, hosts, and the network guard ----------------------------


SEED = [
    # service, url, domain, auth, aliases, hosts
    ("slack", "https://mcp.slack.com/mcp", "slack.com", "oauth-client", [], []),
    ("notion", "https://mcp.notion.com/mcp", "notion.com", "oauth", [], []),
    ("linear", "https://mcp.linear.app/mcp", "linear.app", "oauth", [], []),
    ("sentry", "https://mcp.sentry.dev/mcp", "sentry.io", "oauth", [], ["sentry.dev"]),
    ("atlassian", "https://mcp.atlassian.com/v1/mcp", "atlassian.com", "oauth", ["jira", "confluence"], []),
    ("github", "https://api.githubcopilot.com/mcp/", "github.com", "token", [], ["githubcopilot.com"]),
    ("stripe", "https://mcp.stripe.com", "stripe.com", "oauth-client", [], []),
    ("paypal", "https://mcp.paypal.com/mcp", "paypal.com", "oauth", [], []),
    ("asana", "https://mcp.asana.com/v2/mcp", "asana.com", "oauth-client", [], []),
    ("vercel", "https://mcp.vercel.com", "vercel.com", "oauth", [], []),
    ("canva", "https://mcp.canva.com/mcp", "canva.com", "oauth", [], []),
    ("figma", "https://mcp.figma.com/mcp", "figma.com", "oauth", [], []),
    ("intercom", "https://mcp.intercom.com/mcp", "intercom.com", "oauth", [], []),
    ("square", "https://mcp.squareup.com/sse", "squareup.com", "oauth", [], []),
    ("webflow", "https://mcp.webflow.com/mcp", "webflow.com", "oauth", [], []),
    ("wix", "https://mcp.wix.com/mcp", "wix.com", "oauth", [], []),
    ("monday", "https://mcp.monday.com/mcp", "monday.com", "oauth", [], []),
    ("box", "https://mcp.box.com", "box.com", "oauth-client", [], []),
    ("hubspot", "https://mcp.hubspot.com", "hubspot.com", "oauth-client", [], []),
    ("supabase", "https://mcp.supabase.com/mcp", "supabase.com", "oauth", [], []),
    ("neon", "https://mcp.neon.tech/mcp", "neon.tech", "oauth", [], []),
    ("cloudflare", "https://mcp.cloudflare.com/mcp", "cloudflare.com", "oauth", [], []),
    ("airtable", "https://mcp.airtable.com/mcp", "airtable.com", "oauth", [], []),
    ("clickup", "https://mcp.clickup.com/mcp", "clickup.com", "oauth", [], []),
    ("dropbox", "https://mcp.dropbox.com/mcp", "dropbox.com", "oauth", [], []),
    ("plaid", "https://mcp.plaid.com/mcp", "plaid.com", "oauth", [], []),
    ("miro", "https://mcp.miro.com/", "miro.com", "oauth", [], []),
    ("close", "https://mcp.close.com/mcp", "close.com", "oauth", [], []),
    ("posthog", "https://mcp.posthog.com/mcp", "posthog.com", "oauth", [], []),
    ("netlify", "https://mcp.netlify.com/mcp", "netlify.com", "oauth", [], []),
    ("prisma", "https://mcp.prisma.io/mcp", "prisma.io", "oauth", [], []),
    ("apify", "https://mcp.apify.com", "apify.com", "oauth", [], []),
    ("huggingface", "https://huggingface.co/mcp", "huggingface.co", "none", [], []),
]


def test_the_seed_table_covers_every_entry() -> None:
    assert [row[0] for row in SEED] == [s.service for s in load()]


@pytest.mark.parametrize(("service", "url", "domain", "auth", "aliases", "hosts"), SEED)
def test_each_seed_entry_is_as_probed(service, url, domain, auth, aliases, hosts) -> None:
    entry = {s.service: s for s in load()}[service]

    assert (entry.url, entry.domain, entry.auth, entry.aliases, entry.hosts) == (url, domain, auth, aliases, hosts)
    assert entry.transport == ("sse" if url.endswith("/sse") else "http")
    assert entry.signup_url == f"https://{domain}" and entry.verified.isoformat() == "2026-12-22"


@pytest.mark.parametrize(
    "bad",
    [
        _entry(url="https://mcp.other.com/mcp"),  # not on its domain, no reviewed host
        _entry(url="https://mcp.example.com.evil.io/mcp"),
        _entry(url="https://1.2.3.4/mcp"),  # an IP literal
        _entry(url="https://intranet/mcp"),  # a single label
        _entry(signup_url="https://signup.other.com"),
        _entry(hosts=["10.0.0.1"]),
        _entry(hosts=["single"]),
        _entry(url="https://mcp.other.dev/mcp", hosts=["another.dev"]),
    ],
)
def test_a_url_must_be_on_its_domain_or_a_reviewed_host(tmp_path: Path, bad: dict) -> None:
    with pytest.raises(InvalidOfficialList):
        load(_write(tmp_path, {"servers": [bad]}))


def test_a_reviewed_host_is_allowed(tmp_path: Path) -> None:
    (server,) = load(_write(tmp_path, {"servers": [_entry(url="https://mcp.example.dev/mcp", hosts=["example.dev"])]}))

    assert server.host == "mcp.example.dev"


@pytest.mark.parametrize(
    ("word", "label"),
    [
        ("github", "official · GitHub's server at api.githubcopilot.com"),
        ("sentry", "official · Sentry's server at mcp.sentry.dev"),
        ("slack", "official · Slack's server at mcp.slack.com"),
    ],
)
def test_the_label_shows_the_real_host(word: str, label: str) -> None:
    assert official_list.official_label(summary_of(lookup(word))) == label


@pytest.mark.parametrize(
    ("word", "note"),
    [
        ("notion", "You'll be asked to sign in to Notion when the agent needs it."),
        ("slack", "You'll be asked for a Slack app's client ID and to sign in when the agent needs it."),
        ("asana", "You'll be asked for an Asana app's client ID and to sign in when the agent needs it."),
        ("github", "You'll be asked for a GitHub token when the agent needs it."),
        ("huggingface", None),
    ],
)
def test_the_sign_in_warning_comes_from_the_auth(word: str, note: str | None) -> None:
    # Story 4.3f.
    assert official_list.sign_in_warning(summary_of(lookup(word))) == note


def test_the_default_config_name_of_a_listed_server_is_its_service() -> None:
    from dynamic_tools import keep

    assert keep._default_name(summary_of(lookup("huggingface"))) == "huggingface"
    assert keep.config_name("io.github.ann/pokemon-tcg") == "pokemon-tcg"


def test_no_real_request_leaves_the_machine() -> None:
    import httpx

    for url in ("https://mcp.slack.com/mcp", "https://api.github.com/repos/a/b", "https://registry.modelcontextprotocol.io/v0/servers"):
        with pytest.raises(httpx.ConnectError, match="tests never reach"):
            httpx.get(url)

        async def get(target: str = url) -> None:
            async with httpx.AsyncClient() as client:
                await client.get(target)

        with pytest.raises(httpx.ConnectError, match="tests never reach"):
            asyncio.run(get())


def test_the_gateway_loads_the_list_at_startup(monkeypatch, caplog) -> None:
    from fastapi.testclient import TestClient

    from gateway.main import app

    loaded: list[bool] = []
    monkeypatch.setattr(official_list, "servers", lambda: loaded.append(True) or [])
    with caplog.at_level(logging.ERROR), TestClient(app):
        pass

    assert loaded and "No built-in official MCP servers are loaded" in caplog.text
