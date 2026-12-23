"""Story 4.3f, review fixes: the sign-in link's nonce cookie (login CSRF),
which hosts a sign-in may use, the checks on every request that carries a
code or a secret, nothing kept after the run, the auth method, the refresh
(one at a time across agents, keeping the refresh token), a second sign-in
in one flow, the per-server cancel, and what the backend says at start.
Local fake company only."""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from mcp.shared.auth import OAuthMetadata, OAuthToken

from dynamic_tools import credentials, discovery, oauth, registry
from gateway.main import app

from .conftest import wait_until
from .oauth_server import approve_in_browser, browser_quiet
from .test_sign_in import NAME, api, company, listed  # noqa: F401

KEY = (NAME, "run")


def signed_in(run_id: str, company_, api_, auth: str = "oauth"):
    """Sign in to `company_` for `run_id`, outside any agent."""
    summary = listed(company_.url, auth, "Notion")
    credentials.open_run(run_id)
    oauth.ensure(run_id, summary)
    wait_until(lambda: oauth.ensure(run_id, summary).sign_in_url is not None, 20)
    approve_in_browser(api_, oauth.ensure(run_id, summary).sign_in_url)
    wait_until(lambda: oauth.ensure(run_id, summary).state == "signed_in", 20)
    return summary


@pytest.fixture
def run_ids():
    used: list[str] = []
    yield used
    for run_id in used:
        credentials.clear(run_id)
        oauth.end_run(run_id)


# --- 1. the nonce cookie, and a single-use link ----------------------------------------


def test_a_callback_without_the_links_cookie_is_refused_and_the_real_one_still_works(company, api, run_ids) -> None:  # noqa: F811
    notion = company(dcr=True)
    run_ids.append("run-c")
    summary = listed(notion.url, "oauth", "Notion")
    credentials.open_run("run-c")
    oauth.ensure("run-c", summary)
    wait_until(lambda: oauth.ensure("run-c", summary).sign_in_url is not None, 20)
    link = urlsplit(oauth.ensure("run-c", summary).sign_in_url).path

    with browser_quiet():
        opened = api.get(link, follow_redirects=False)
        cookie = opened.headers["set-cookie"]
        assert "HttpOnly" in cookie and "SameSite=lax" in cookie and "Path=/api/oauth" in cookie
        # Single use: the link can't be opened again.
        assert api.get(link, follow_redirects=False).status_code == 404
        back = urlsplit(httpx.get(opened.headers["location"], follow_redirects=False).headers["location"])
        callback = f"{back.path}?{back.query}"
        # Another browser (an attacker's page) brings no nonce: refused, and
        # the sign-in still waits for the real one.
        assert TestClient(app).get(callback).status_code == 400
        forged = TestClient(app, cookies={oauth.nonce_cookie(link.rsplit("/", 1)[-1]): "x" * 43})
        assert forged.get(callback).status_code == 400
        assert api.get(callback).status_code == 200

    wait_until(lambda: oauth.ensure("run-c", summary).state == "signed_in", 20)


def test_the_access_log_hides_sign_in_link_ids(caplog) -> None:
    oauth.install_log_filter()
    caplog.set_level(logging.INFO, logger="uvicorn.access")

    logging.getLogger("uvicorn.access").info('"%s %s HTTP/1.1" %d', "GET", "/api/oauth/sign-in/SENTINEL-flow-id", 302)

    assert "SENTINEL" not in caplog.text and "/api/oauth/sign-in/[hidden]" in caplog.text


# --- 2. which hosts a sign-in may use ----------------------------------------------------


def _provider(server_url: str, auth_server_url: str | None, metadata: dict | None):
    s = oauth._SignIn(run_id="r", key=KEY, title="T", url=server_url, transport="http")
    provider = oauth._Provider(s, lambda url: None, lambda: None)
    provider.context.auth_server_url = auth_server_url
    provider.context.oauth_metadata = OAuthMetadata.model_validate(metadata) if metadata else None
    return provider


META = {
    "issuer": "https://auth.example.com",
    "authorization_endpoint": "https://login.example.com/authorize",
    "token_endpoint": "https://tokens.example.com/token",
}


@pytest.mark.parametrize(
    ("auth_server", "metadata", "hosts"),
    [
        # Validated (issuer on the host it came from): its endpoints too.
        ("https://auth.example.com", META, {"auth.example.com", "login.example.com", "tokens.example.com"}),
        # A self-declared issuer elsewhere: only the host it came from.
        ("https://auth.example.com", {**META, "issuer": "https://evil.example.com"}, {"auth.example.com"}),
        # No authorization server named: the MCP server's own host is where
        # the metadata came from.
        (None, {**META, "issuer": "https://mcp.example.com"}, {"mcp.example.com", "login.example.com", "tokens.example.com"}),
        (None, META, {"mcp.example.com"}),
        (None, None, {"mcp.example.com"}),
    ],
)
def test_the_allowed_hosts_come_from_validated_metadata(auth_server, metadata, hosts) -> None:
    assert oauth._allowed_hosts(_provider("https://mcp.example.com/mcp", auth_server, metadata)) == hosts


def test_a_sign_in_page_is_refused_for_its_scheme_its_address_or_its_host(monkeypatch) -> None:
    allowed = {"auth.example.com"}
    assert oauth.sign_in_url_problem("https://auth.example.com/authorize", allowed) is None
    assert oauth.sign_in_url_problem("http://auth.example.com/authorize", allowed) == "isn't https"
    assert oauth.sign_in_url_problem("https://login.example.com/authorize", allowed) == "isn't on its authorization server"
    monkeypatch.setattr(registry, "_resolve", lambda host: ["10.0.0.7"])
    assert oauth.sign_in_url_problem("https://auth.example.com/authorize", allowed) == "is on a private network"


# --- 3. where a code or a secret may go -------------------------------------------------


@pytest.mark.parametrize(
    ("options", "why"),
    [
        # Validated metadata, but its token endpoint is plain http.
        ({"token_endpoint": "http://localhost:9/token"}, "isn't https"),
        # Its metadata isn't validated (a self-declared issuer), so its
        # token endpoint on another host is never sent the code.
        ({"issuer": "https://other.example.com", "token_endpoint": "https://other.example.com/token"}, "validated"),
    ],
)
def test_the_code_is_never_sent_to_an_unchecked_token_endpoint(company, api, run_ids, options, why) -> None:  # noqa: F811
    notion = company(dcr=True, **options)
    run_ids.append("run-t")
    summary = listed(notion.url, "oauth", "Notion")
    credentials.open_run("run-t")
    oauth.ensure("run-t", summary)
    wait_until(lambda: oauth.ensure("run-t", summary).sign_in_url is not None, 20)

    approve_in_browser(api, oauth.ensure("run-t", summary).sign_in_url)

    wait_until(lambda: credentials.skipped("run-t", KEY), 20)
    assert why in (credentials.skip_reason("run-t", KEY) or "")
    assert not any(r["path"] == "/token" for r in notion.requests())


def test_a_private_address_is_never_a_sign_in_endpoint(monkeypatch) -> None:
    monkeypatch.setattr(registry, "_resolve", lambda host: ["192.168.1.2"])
    assert oauth.endpoint_problem("https://tokens.example.com/token") == "is on a private network"
    assert oauth.endpoint_problem("https://user:pw@tokens.example.com/token") == "isn't a valid address"


# --- 4. nothing kept once the run ended -----------------------------------------------


def test_nothing_is_stored_or_registered_after_the_run_ended(company, api, run_ids, tmp_path: Path) -> None:  # noqa: F811
    notion = company(dcr=True)
    run_ids.append("run-e")
    summary = signed_in("run-e", notion, api)
    auth = oauth.provider_for("run-e", summary)
    with oauth._lock:
        s = oauth._sign_ins[("run-e", KEY)]
    registrations = len([r for r in notion.requests() if r["path"] == "/register"])

    oauth.end_run("run-e")

    storage = oauth._Storage(s)
    asyncio.run(storage.set_tokens(OAuthToken(access_token="SENTINEL-late")))
    assert s.tokens is None
    config = registry.server_config(summary, None, tmp_path, auth=auth)
    with pytest.raises(BaseException):
        asyncio.run(discovery.list_tools(config, 10.0))
    assert len([r for r in notion.requests() if r["path"] == "/register"]) == registrations


# --- 6/7/8. the token endpoint: auth method, refresh token, one refresh at a time -------


@pytest.mark.parametrize(
    ("methods", "used"),
    [(["client_secret_basic"], "basic"), (["client_secret_post", "client_secret_basic"], "post"), (None, "post")],
)
def test_the_secret_goes_the_way_the_metadata_lists(company, api, run_ids, methods, used) -> None:  # noqa: F811
    options = {"auth_methods": methods} if methods else {}
    slack = company(client_id="app-1", client_secret="SENTINEL-s", **options)
    run_ids.append("run-m")
    credentials.open_run("run-m")
    credentials.give("run-m", KEY, {"client_id": "app-1", "client_secret": "SENTINEL-s"}, hold=False)
    summary = listed(slack.url, "oauth-client")
    oauth.ensure("run-m", summary)
    wait_until(lambda: oauth.ensure("run-m", summary).sign_in_url is not None, 20)
    approve_in_browser(api, oauth.ensure("run-m", summary).sign_in_url)
    wait_until(lambda: oauth.ensure("run-m", summary).state == "signed_in", 20)

    (token,) = [r for r in slack.requests() if r.get("grant") == "authorization_code"]
    assert (token["method"], token["secret_ok"]) == (used, True)


def test_a_refresh_with_no_new_refresh_token_keeps_the_old_one(company, api, run_ids, tmp_path: Path) -> None:  # noqa: F811
    notion = company(dcr=True, refresh_without_rt=True)
    run_ids.append("run-k")
    summary = signed_in("run-k", notion, api)
    with oauth._lock:
        s = oauth._sign_ins[("run-k", KEY)]
        old = s.tokens.refresh_token
        s.expiry = 1.0

    config = registry.server_config(summary, None, tmp_path, auth=oauth.provider_for("run-k", summary))
    asyncio.run(discovery.list_tools(config, 10.0))

    assert [r.get("grant") for r in notion.requests() if r["path"] == "/token"] == ["authorization_code", "refresh_token"]
    with oauth._lock:
        assert s.tokens.refresh_token == old and s.expiry > 1.0


def test_two_agents_with_an_expired_token_refresh_once(company, api, run_ids, tmp_path: Path) -> None:  # noqa: F811
    # The company rotates refresh tokens: a second refresh with the old one
    # would fail.
    notion = company(dcr=True)
    run_ids.append("run-2")
    summary = signed_in("run-2", notion, api)
    with oauth._lock:
        oauth._sign_ins[("run-2", KEY)].expiry = 1.0

    def one_agent() -> list[str]:
        config = registry.server_config(summary, None, tmp_path, auth=oauth.provider_for("run-2", summary))
        return [t.name for t in asyncio.run(discovery.list_tools(config, 10.0)).tools]

    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: one_agent(), range(2)))

    assert results == [["read_channel"], ["read_channel"]]
    assert [r.get("grant") for r in notion.requests() if r["path"] == "/token"] == ["authorization_code", "refresh_token"]


# --- 9. a second sign-in in one flow ----------------------------------------------------


def test_asking_for_more_access_mid_sign_in_ends_it_clearly(company, api, run_ids) -> None:  # noqa: F811
    # Its first authorized request works; the next asks for more access.
    notion = company(dcr=True, step_up=1)
    run_ids.append("run-u")
    summary = listed(notion.url, "oauth", "Notion")
    credentials.open_run("run-u")
    oauth.ensure("run-u", summary)
    wait_until(lambda: oauth.ensure("run-u", summary).sign_in_url is not None, 20)

    approve_in_browser(api, oauth.ensure("run-u", summary).sign_in_url)

    wait_until(lambda: credentials.skipped("run-u", KEY), 20)
    assert credentials.skip_reason("run-u", KEY) == "Notion asked for more access during the sign-in than this app can ask for"


# --- 15. one server's sign-in cancelled (for Story 4.2's revoke) ---------------------------


def test_cancelling_one_servers_sign_in_ends_its_flow_and_drops_its_tokens(company, api, run_ids) -> None:  # noqa: F811
    notion = company(dcr=True)
    run_ids.append("run-x")
    summary = listed(notion.url, "oauth", "Notion")
    credentials.open_run("run-x")
    oauth.ensure("run-x", summary)
    wait_until(lambda: oauth.ensure("run-x", summary).sign_in_url is not None, 20)
    flow_id = oauth.ensure("run-x", summary).sign_in_url.rsplit("/", 1)[-1]
    woken: list[int] = []
    oauth.listen("run-x", KEY, lambda: woken.append(1))

    oauth.cancel_server("run-x", KEY)

    assert oauth.authorization_url(flow_id) is None and woken
    with oauth._lock:
        assert ("run-x", KEY) not in oauth._sign_ins
    assert oauth.phase("run-x", summary) == "sign_in"


# --- 12/16. what the backend says at start ---------------------------------------------


def test_the_lifespan_installs_the_log_filter_and_logs_the_redirect_uri(caplog) -> None:
    access = logging.getLogger("uvicorn.access")
    if oauth._FILTER in access.filters:
        access.removeFilter(oauth._FILTER)
    caplog.set_level(logging.INFO)

    with TestClient(app):
        assert oauth._FILTER in access.filters

    assert "Sign-in redirect URI: http://localhost:8000/api/oauth/callback" in caplog.text


def test_a_port_that_isnt_the_configured_one_is_warned_about(monkeypatch) -> None:
    assert [level for level, _ in oauth.startup_notes(["uvicorn", "gateway.main:app", "--port", "8000"])] == [logging.INFO]
    notes = oauth.startup_notes(["uvicorn", "gateway.main:app", "--port=8123"])
    assert notes[-1] == (
        logging.WARNING,
        "The backend serves on port 8123 but sign-ins use port 8000: set CLAUDE_WRAPPER_BACKEND_PORT=8123",
    )
    monkeypatch.setenv(oauth.PORT_ENV, "8123")
    assert len(oauth.startup_notes(["--port", "8123"])) == 1


# --- 11. what keeping each kind writes ------------------------------------------------------


@pytest.mark.parametrize(
    ("auth", "entry", "note"),
    [
        ("oauth", {"type": "http", "url": "https://mcp.slack.com/mcp"}, "Claude Code will ask you to sign in."),
        (
            "oauth-client",
            {"type": "http", "url": "https://mcp.slack.com/mcp"},
            "Claude Code will need your Notion app's client ID when you sign in.",
        ),
        (
            "token",
            {"type": "http", "url": "https://mcp.slack.com/mcp", "headers": {"Authorization": "Bearer ${SLACK_TOKEN}"}},
            "Set SLACK_TOKEN to your Notion token in your environment before using it.",
        ),
    ],
)
def test_keeping_saves_no_value_for_any_kind(auth: str, entry: dict, note: str) -> None:
    from dynamic_tools import keep

    summary = listed("https://mcp.slack.com/mcp", auth, "Notion")
    for place in ("project", "local"):
        assert keep._entry(summary, place, {"token": "SENTINEL-x"}, masked=False) == entry
    assert keep.sign_in_note(summary) == note
