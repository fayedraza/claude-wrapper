"""Story 4.3f, more: a pasted token (Bearer), refused tokens, the token's
refresh, the sign-in endpoints on their own, the checks on a sign-in URL,
the access log, and keeping a server that signs you in (its URL only).
Local fake company only (`oauth_server.py`)."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dynamic_tools import credentials, discovery, oauth, registry
from dynamic_tools.models import ServerSummary
from engine.stop import give_setup

from .conftest import blueprint, wait_until
from .oauth_server import approve_in_browser
from .test_found_servers import launch, view
from .test_sign_in import NAME, _NONE, api, company, done, listed, nowhere_but_memory, pause, reads_then_answers, uses  # noqa: F401
GOOD = "SENTINEL-good-token-9"


def github(url: str) -> ServerSummary:
    return listed(url, "token", "GitHub")


def waiting_for_token(fake_redis, run_id: str) -> bool:
    return (pause(fake_redis, run_id) or _NONE).kind == "token"


# --- a personal token ---------------------------------------------------------------


def test_a_pasted_token_is_sent_as_bearer_and_a_rejected_one_is_asked_for_again(
    fake_redis, fake_agent_client, project_root, company, api, caplog  # noqa: F811
) -> None:
    caplog.set_level(logging.DEBUG)
    hub = company(static_token=GOOD)
    reads_then_answers(fake_agent_client)
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([uses(github(hub.url))]))

    wait_until(lambda: waiting_for_token(fake_redis, run_id), 20)
    asked = pause(fake_redis, run_id)
    assert [n.name for n in asked.needs] == ["token"] and asked.title == "GitHub" and asked.error is None
    # No token page on the list: only the sign-up link is shown.
    assert asked.docs_url is None and asked.signup_url == "https://slack.com" and asked.sign_in_url is None
    assert hub.requests() == []

    give_setup(fake_redis, run_id, "a", NAME, "run", {"token": "SENTINEL-wrong-1"})

    wait_until(lambda: waiting_for_token(fake_redis, run_id) and pause(fake_redis, run_id).error is not None, 20)
    assert pause(fake_redis, run_id).error.startswith("That token was rejected")
    assert fake_agent_client.calls == []
    give_setup(fake_redis, run_id, "a", NAME, "run", {"token": GOOD})
    done(fake_redis, run_id)
    assert [(c.tool, c.outcome) for c in view(fake_redis, run_id).tool_calls] == [("read_channel", "ok")]
    assert [r["ok"] for r in hub.requests() if r["path"] == "/mcp"][:1] == [False]
    assert any(r["ok"] for r in hub.requests() if r["path"] == "/mcp")
    # Never held for a Keep offer.
    assert credentials.held(run_id, (NAME, "run")) is None
    nowhere_but_memory(["SENTINEL-"], fake_redis, fake_agent_client, api, run_id, caplog, project_root)


def test_three_rejected_tokens_and_the_run_goes_on_without_it(
    fake_redis, fake_agent_client, project_root, company  # noqa: F811
) -> None:
    hub = company(static_token=GOOD)
    fake_agent_client.behaviors["a"] = lambda kwargs: "Done without it."
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([uses(github(hub.url))]))
    for attempt in range(credentials.MAX_REJECTIONS):
        # Each ask is a pause of its own.
        wait_until(
            lambda: waiting_for_token(fake_redis, run_id) and len(view(fake_redis, run_id).pauses) == attempt + 1, 20
        )
        give_setup(fake_redis, run_id, "a", NAME, "run", {"token": f"SENTINEL-wrong-{attempt}"})

    done(fake_redis, run_id)

    a = view(fake_redis, run_id)
    assert any("refused 3 times" in p for p in a.server_problems)
    assert [u.reason_kind for u in a.unavailable_servers] == ["skipped"]
    assert all("SENTINEL-wrong" not in p for p in a.server_problems)


# --- the refresh, with the SDK ------------------------------------------------------


def test_an_expired_token_is_refreshed_for_the_agents_call(company, api, tmp_path: Path) -> None:  # noqa: F811
    notion = company(dcr=True)
    summary = listed(notion.url, "oauth", "Notion")
    key = (NAME, "run")
    credentials.open_run("run-r")
    try:
        assert oauth.ensure("run-r", summary).state == "pending"
        wait_until(lambda: oauth.ensure("run-r", summary).sign_in_url is not None, 20)
        approve_in_browser(api, oauth.ensure("run-r", summary).sign_in_url)
        wait_until(lambda: oauth.ensure("run-r", summary).state == "signed_in", 20)
        with oauth._lock:
            first = oauth._sign_ins[("run-r", key)].tokens.access_token
            oauth._sign_ins[("run-r", key)].expiry = 1.0  # long expired

        config = registry.server_config(summary, None, tmp_path, auth=oauth.provider_for("run-r", summary))
        listing = asyncio.run(discovery.list_tools(config, 10.0))

        assert [t.name for t in listing.tools] == ["read_channel"]
        assert [r.get("grant") for r in notion.requests() if r["path"] == "/token"] == ["authorization_code", "refresh_token"]
        with oauth._lock:
            assert oauth._sign_ins[("run-r", key)].tokens.access_token != first
    finally:
        credentials.clear("run-r")
        oauth.end_run("run-r")
    with oauth._lock:
        assert ("run-r", key) not in oauth._sign_ins


def test_a_server_asking_for_a_sign_in_during_a_call_is_refused_not_signed_into(company, tmp_path: Path) -> None:  # noqa: F811
    notion = company(dcr=True)
    summary = listed(notion.url, "oauth", "Notion")
    credentials.open_run("run-s")
    try:
        with oauth._lock:
            signed = oauth._sign_in_of("run-s", summary)
            signed.connected = True  # but no token: the server wants a sign-in
        config = registry.server_config(summary, None, tmp_path, auth=oauth.provider_for("run-s", summary))
        with pytest.raises(BaseException) as raised:
            asyncio.run(discovery.list_tools(config, 10.0))
        from dynamic_tools.runtime import _auth_failure

        assert _auth_failure(raised.value)
        assert not any(r["path"] == "/authorize" for r in notion.requests())
        assert not oauth._by_state
    finally:
        credentials.clear("run-s")
        oauth.end_run("run-s")


# --- the endpoints on their own -------------------------------------------------------


def test_a_callback_for_an_unknown_state_is_refused_and_echoes_nothing(api: TestClient) -> None:  # noqa: F811
    for query in ("?code=SENTINEL-c1&state=SENTINEL-s1", "?code=SENTINEL-c2", "", "?state=" + "x" * 600):
        answer = api.get(f"/api/oauth/callback{query}", follow_redirects=False)
        assert answer.status_code == 400
        assert "SENTINEL" not in answer.text and "location" not in answer.headers
        assert answer.headers["cache-control"] == "no-store"
    assert api.get("/api/oauth/sign-in/not-a-flow", follow_redirects=False).status_code == 404


def test_the_redirect_uri_comes_from_configuration_never_the_request(monkeypatch, api: TestClient) -> None:  # noqa: F811
    assert oauth.redirect_uri() == "http://localhost:8000/api/oauth/callback"
    monkeypatch.setenv(oauth.PORT_ENV, "8123")
    assert oauth.redirect_uri() == "http://localhost:8123/api/oauth/callback"
    assert oauth.sign_in_link("abc") == "http://localhost:8123/api/oauth/sign-in/abc"
    monkeypatch.setenv(oauth.PORT_ENV, "evil.example.com")
    assert oauth.redirect_uri() == "http://localhost:8000/api/oauth/callback"


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("https://auth.example.com/authorize?state=s", True),
        ("http://auth.example.com/authorize?state=s", False),
        ("https://other.example.com/authorize?state=s", False),
        ("https://user:pw@auth.example.com/authorize", False),
        ("javascript:alert(1)", False),
        ("https://auth.example.com.evil.io/authorize", False),
        ("http://127.0.0.1:9/authorize", False),  # local http only with the test switch
    ],
)
def test_a_sign_in_page_must_be_https_on_the_authorization_server(url: str, ok: bool) -> None:
    assert oauth.sign_in_url_ok(url, {"auth.example.com", "127.0.0.1"}) is ok


def test_the_access_log_never_shows_a_callbacks_query(caplog) -> None:
    oauth.install_log_filter()
    oauth.install_log_filter()  # once is enough
    access = logging.getLogger("uvicorn.access")
    assert access.filters.count(oauth._FILTER) == 1
    caplog.set_level(logging.INFO, logger="uvicorn.access")

    access.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:5", "GET", "/api/oauth/callback?code=SENTINEL-x&state=SENTINEL-y", "1.1", 200)

    assert "SENTINEL" not in caplog.text and "/api/oauth/callback?[hidden]" in caplog.text


def test_the_pre_flight_warning_says_what_youll_be_asked_for() -> None:
    from dynamic_tools.official_list import sign_in_warning_for

    assert sign_in_warning_for("oauth-client", "Slack") == (
        "You'll be asked for a Slack app's client ID and to sign in when the agent needs it."
    )
    assert sign_in_warning_for("oauth", "Notion") == "You'll be asked to sign in to Notion when the agent needs it."
    assert sign_in_warning_for("token", "GitHub") == "You'll be asked for a GitHub token when the agent needs it."
    assert sign_in_warning_for("none", "Hugging Face") is None


def test_the_sign_in_limit_is_ten_minutes() -> None:
    assert oauth.SIGN_IN_TIMEOUT_SECONDS == 600.0
    assert oauth.timed_out_message() == "you didn't finish signing in within 10 minutes"


# --- keeping a server that signs you in -------------------------------------------------


def _kept(client, run_id: str, place: str):
    base = f"/api/runs/{run_id}/keep-offers"
    wait_until(lambda: [o["state"] for o in client.get(base).json()["offers"]] == ["offered"], 10)
    shown = client.post(f"{base}/{NAME}/preview", json={"place": place})
    assert shown.status_code == 200, shown.text
    kept = client.post(f"{base}/{NAME}/keep", json={"place": place, "expected_hash": shown.json()["expected_hash"]})
    assert kept.status_code == 200, kept.text
    return shown, kept


@pytest.mark.parametrize("place", ["project", "local"])
def test_a_kept_token_server_refers_to_a_variable_never_the_token(
    fake_redis, fake_agent_client, project_root, company, api, claude_dir, place  # noqa: F811
) -> None:
    hub = company(static_token=GOOD)
    reads_then_answers(fake_agent_client)
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([uses(github(hub.url))]))
    wait_until(lambda: waiting_for_token(fake_redis, run_id), 20)
    give_setup(fake_redis, run_id, "a", NAME, "run", {"token": GOOD})
    done(fake_redis, run_id)

    shown, kept = _kept(api, run_id, place)

    preview = shown.json()
    expected = {"type": "http", "url": hub.url, "headers": {"Authorization": "Bearer ${SLACK_TOKEN}"}}
    assert preview["sign_in_note"] == "Set SLACK_TOKEN to your GitHub token in your environment before using it."
    assert "Set SLACK_TOKEN in your environment before using it" in preview["env_notes"]
    written = (project_root / ".mcp.json") if place == "project" else (Path.home() / ".claude.json")
    data = json.loads(written.read_text())
    servers = data["mcpServers"] if place == "project" else data["projects"][str(project_root)]["mcpServers"]
    assert servers["slack"] == expected
    for text in (written.read_text(), shown.text, kept.text):
        assert "SENTINEL" not in text


@pytest.mark.parametrize("place", ["project", "local"])
def test_a_kept_client_id_server_is_its_url_only(
    fake_redis, fake_agent_client, project_root, company, api, claude_dir, place  # noqa: F811
) -> None:
    secret = "SENTINEL-keep-secret"
    slack = company(client_id="slack-app-1", client_secret=secret)
    reads_then_answers(fake_agent_client)
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([uses(listed(slack.url, "oauth-client"))]))
    wait_until(lambda: (pause(fake_redis, run_id) or _NONE).kind == "oauth-client", 20)
    give_setup(fake_redis, run_id, "a", NAME, "run", {"client_id": "slack-app-1", "client_secret": secret})
    wait_until(lambda: (pause(fake_redis, run_id) or _NONE).sign_in_url is not None, 20)
    approve_in_browser(api, pause(fake_redis, run_id).sign_in_url)
    done(fake_redis, run_id)

    shown, kept = _kept(api, run_id, place)

    assert shown.json()["sign_in_note"] == "Claude Code will need your Slack app's client ID when you sign in."
    written = (project_root / ".mcp.json") if place == "project" else (Path.home() / ".claude.json")
    data = json.loads(written.read_text())
    servers = data["mcpServers"] if place == "project" else data["projects"][str(project_root)]["mcpServers"]
    assert servers["slack"] == {"type": "http", "url": slack.url}
    for text in (written.read_text(), shown.text, kept.text):
        assert "SENTINEL" not in text and "slack-app-1" not in text


def test_a_sign_in_the_policy_denies_is_never_started(monkeypatch, company) -> None:  # noqa: F811
    notion = company(dcr=True)

    class Denying:
        @staticmethod
        def blocks(name, command, url) -> bool:
            return True

    monkeypatch.setattr(oauth, "current_policy", lambda: Denying())
    credentials.open_run("run-p")
    try:
        assert oauth.ensure("run-p", listed(notion.url, "oauth", "Notion")).state == "skipped"
        assert credentials.skip_reason("run-p", (NAME, "run")) == "Blocked by your organisation's policy"
        assert notion.requests() == [] and not oauth._by_id
    finally:
        credentials.clear("run-p")
        oauth.end_run("run-p")
