"""Story 4.3f: signing in to a company's own hosted MCP server during a run.
A fake company on this machine (`oauth_server.py`: an MCP server that wants
a Bearer token, and its OAuth authorization server) and the fake Claude
client; the browser is simulated (`approve_in_browser`). Never a real
company, registry or Claude."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from dynamic_tools import credentials, oauth, registry, runtime
from dynamic_tools.models import InstallSpec, ServerSummary
from engine.saved_runs import save_run
from engine.stop import SetupValuesError, give_setup, stop_run
from gateway.main import app

from .conftest import ToolReply, agent, blueprint, node, wait_until
from .oauth_server import FakeCompany, approve_in_browser, browser_quiet
from .test_found_servers import launch, view

NAME = "com.slack/mcp"
PREFIX = runtime.tool_prefix(NAME)
CLIENT_SECRET = "SENTINEL-client-secret-77"
REDIRECT = "http://localhost:8000/api/oauth/callback"


def listed(url: str, auth: str, title: str = "Slack") -> ServerSummary:
    """A server from the built-in list, at the fake company's local URL."""
    return ServerSummary(
        name=NAME,
        scope="run",
        origin="registry",
        install=InstallSpec(registry_name=NAME, version="2026-12-22", remote_url=url, remote_type="http"),
        publisher="slack.com",
        website_url="https://slack.com",
        official="slack.com",
        listed=True,
        service="slack",
        service_title=title,
        auth=auth,  # type: ignore[arg-type]
        signup_url="https://slack.com",
        recommended=True,
    )


def uses(summary: ServerSummary, agent_id: str = "a"):
    return agent(agent_id, parent_id=None, nodes=[node("chat", source="mcp", source_ref=NAME, mcp_server=summary)])


def reads_then_answers(fake, *agent_ids: str) -> None:
    """Each agent reads a channel once, then answers."""

    def behavior_for(agent_id: str):
        def behavior(kwargs):
            if len(fake.calls_for(agent_id)) == 1:
                return ToolReply([("t1", f"{PREFIX}read_channel", {"name": "general"})])
            return "All quiet."

        return behavior

    for agent_id in agent_ids or ("a",):
        fake.behaviors[agent_id] = behavior_for(agent_id)


@pytest.fixture
def company(tmp_path: Path, monkeypatch):
    from tests.dynamic_tools.test_remote import _free_port

    monkeypatch.setenv(registry.TEST_LOCAL_URLS_ENV, "1")
    made: list[FakeCompany] = []

    def make(**options) -> FakeCompany:
        made.append(FakeCompany(tmp_path / f"company{len(made)}", _free_port(), **options))
        return made[-1]

    yield make
    for running in made:
        running.stop()


@pytest.fixture
def api() -> TestClient:
    return TestClient(app)


def pause(fake_redis, run_id: str, agent_id: str = "a"):
    a = view(fake_redis, run_id, agent_id)
    return a.setup if a.status == "waiting_input" else None


def wait_for_link(fake_redis, run_id: str, agent_id: str = "a"):
    wait_until(lambda: (pause(fake_redis, run_id, agent_id) or _NONE).sign_in_url is not None, 20)
    return pause(fake_redis, run_id, agent_id)


class _None:
    sign_in_url = None
    kind = None
    error = None


_NONE = _None()


def done(fake_redis, run_id: str, agent_id: str = "a") -> None:
    wait_until(lambda: view(fake_redis, run_id, agent_id).status == "completed", 30)


def nowhere_but_memory(values: list[str], fake_redis, fake, api, run_id: str, caplog, project_root: Path) -> None:
    """None of `values` is in Redis, the API, Claude's requests, the logs or
    a saved run."""
    stored = json.dumps({"h": fake_redis.hashes, "s": fake_redis.strings}, default=str)
    sent = json.dumps(fake.calls, default=str)
    shown = api.get(f"/api/runs/{run_id}").text + api.get("/api/runs").text
    if view(fake_redis, run_id).status in ("completed", "failed", "cancelled"):
        # The live updates of a finished run: one snapshot, then it ends.
        shown += api.get(f"/api/runs/{run_id}/events").text
    folder = save_run(fake_redis, run_id, project_root, hide_secrets=False)
    saved = "".join(p.read_text(errors="replace") for p in Path(folder).rglob("*") if p.is_file())
    for value in values:
        assert value not in stored, value
        assert value not in sent, value
        assert value not in shown, value
        assert value not in caplog.text, value
        assert value not in saved, value


def ended(run_id: str) -> bool:
    with oauth._lock:
        return not any(rid == run_id for rid, _ in oauth._sign_ins)


# --- oauth: the app registers itself --------------------------------------------------


def test_signing_in_lets_the_agent_use_the_server_and_nothing_leaves_memory(
    fake_redis, fake_agent_client, project_root, company, api, caplog
) -> None:
    caplog.set_level(logging.DEBUG)
    notion = company(dcr=True)
    reads_then_answers(fake_agent_client)
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([uses(listed(notion.url, "oauth", "Notion"))]))

    setup = wait_for_link(fake_redis, run_id)
    assert (setup.kind, setup.title, setup.needs, setup.redirect_uri) == ("oauth", "Notion", [], None)
    assert setup.signup_url == "https://slack.com"
    assert setup.sign_in_url.startswith("http://localhost:8000/api/oauth/sign-in/")
    # No Claude call while it waits.
    assert fake_agent_client.calls == []

    page, callback, answer = approve_in_browser(api, setup.sign_in_url)

    state = parse_qs(urlsplit(page).query)["state"][0]
    code = parse_qs(urlsplit(callback).query)["code"][0]
    assert answer.status_code == 200 and "Finishing the sign-in — go back to the app." in answer.text
    assert answer.headers["cache-control"] == "no-store"
    assert state not in answer.text and code not in answer.text and "location" not in answer.headers
    # The company page is never in the mirror: only this app's own link.
    assert state not in setup.model_dump_json()
    done(fake_redis, run_id)
    a = view(fake_redis, run_id)
    assert a.result == "All quiet." and a.setup is None
    assert [(c.tool, c.outcome) for c in a.tool_calls] == [("read_channel", "ok")]
    assert [r["path"] for r in notion.requests() if r["path"] == "/register"] == ["/register"]
    # The callback can't be used again, nor the sign-in link.
    with browser_quiet():
        assert api.get(callback).status_code == 400
        assert api.get(urlsplit(setup.sign_in_url).path, follow_redirects=False).status_code == 404
    # The tokens, the code and the state never leave memory, and the run's
    # sign-in goes with it.
    wait_until(lambda: ended(run_id), 10)
    nowhere_but_memory(["SENTINEL-", state, code], fake_redis, fake_agent_client, api, run_id, caplog, project_root)


def test_two_agents_waiting_on_one_server_are_woken_by_one_sign_in(
    fake_redis, fake_agent_client, project_root, company, api
) -> None:
    notion = company(dcr=True)
    reads_then_answers(fake_agent_client, "a", "b")
    summary = listed(notion.url, "oauth", "Notion")
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([uses(summary, "a"), uses(summary, "b")]))

    first = wait_for_link(fake_redis, run_id, "a")
    second = wait_for_link(fake_redis, run_id, "b")
    assert first.sign_in_url == second.sign_in_url

    approve_in_browser(api, first.sign_in_url)

    done(fake_redis, run_id, "a")
    done(fake_redis, run_id, "b")
    assert len([r for r in notion.requests() if r["path"] == "/register"]) == 1
    assert len([r for r in notion.requests() if r.get("grant") == "authorization_code"]) == 1


def test_continuing_without_it_ends_the_sign_in(fake_redis, fake_agent_client, project_root, company, api) -> None:
    notion = company(dcr=True)
    fake_agent_client.behaviors["a"] = lambda kwargs: "Done without it."
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([uses(listed(notion.url, "oauth", "Notion"))]))
    setup = wait_for_link(fake_redis, run_id)
    # A sign-in takes no values here, only the browser.
    with pytest.raises(SetupValuesError):
        give_setup(fake_redis, run_id, "a", NAME, "run", {"token": "x"})

    give_setup(fake_redis, run_id, "a", NAME, "run", None)

    done(fake_redis, run_id)
    a = view(fake_redis, run_id)
    assert [(u.server, u.reason_kind) for u in a.unavailable_servers] == [(NAME, "skipped")]
    assert "tools" not in fake_agent_client.calls[0]
    flow_id = setup.sign_in_url.rsplit("/", 1)[-1]
    assert oauth.authorization_url(flow_id) is None
    assert api.get(urlsplit(setup.sign_in_url).path, follow_redirects=False).status_code == 404
    assert not any(r.get("grant") for r in notion.requests())


def test_no_sign_in_within_the_limit_goes_on_without_it_and_says_why(
    fake_redis, fake_agent_client, project_root, company, monkeypatch
) -> None:
    monkeypatch.setattr(oauth, "SIGN_IN_TIMEOUT_SECONDS", 0.5)
    notion = company(dcr=True)
    fake_agent_client.behaviors["a"] = lambda kwargs: "Done without it."
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([uses(listed(notion.url, "oauth", "Notion"))]))

    done(fake_redis, run_id)

    a = view(fake_redis, run_id)
    assert [(u.server, u.reason_kind) for u in a.unavailable_servers] == [(NAME, "skipped")]
    assert any("you didn't finish signing in within 0.5 seconds" in p for p in a.server_problems)
    assert "tools" not in fake_agent_client.calls[0]


def test_stop_mid_sign_in_cancels_it_and_keeps_nothing(fake_redis, fake_agent_client, project_root, company, api) -> None:
    notion = company(dcr=True)
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([uses(listed(notion.url, "oauth", "Notion"))]))
    setup = wait_for_link(fake_redis, run_id)
    page = api.get(urlsplit(setup.sign_in_url).path, follow_redirects=False).headers["location"]
    state = parse_qs(urlsplit(page).query)["state"][0]

    stop_run(fake_redis, run_id)

    wait_until(lambda: view(fake_redis, run_id).status == "cancelled", 10)
    assert ended(run_id)
    # The company sends the browser back anyway: nothing is left to resolve.
    import httpx

    back = urlsplit(httpx.get(page, follow_redirects=False).headers["location"])
    assert api.get(f"{back.path}?{back.query}").status_code == 400
    assert oauth.complete(state, "SENTINEL-CODE-x") is False
    assert not any(r.get("grant") for r in notion.requests())


def test_a_sign_in_page_off_the_authorization_server_is_refused(
    fake_redis, fake_agent_client, project_root, company, caplog
) -> None:
    # https, but on a host its metadata names for itself (the issuer isn't
    # on the host the metadata came from, so it isn't trusted).
    sneaky = company(dcr=True, issuer="https://evil.example.com", authorize_base="https://evil.example.com")
    fake_agent_client.behaviors["a"] = lambda kwargs: "Done without it."
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([uses(listed(sneaky.url, "oauth", "Notion"))]))

    done(fake_redis, run_id)

    a = view(fake_redis, run_id)
    assert any(oauth.OFF_HOST in p for p in a.server_problems)
    assert "isn't on its authorization server" in caplog.text
    assert [u.reason_kind for u in a.unavailable_servers] == ["skipped"]
    assert not oauth._by_id and not oauth._by_state
    assert not any(r["path"] == "/authorize" for r in sneaky.requests())


# --- oauth-client: your own app's client ID ------------------------------------------


def test_a_client_id_is_asked_for_with_the_redirect_uri_then_a_sign_in(
    fake_redis, fake_agent_client, project_root, company, api, caplog
) -> None:
    caplog.set_level(logging.DEBUG)
    slack = company(client_id="slack-app-1", client_secret=CLIENT_SECRET)
    reads_then_answers(fake_agent_client)
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([uses(listed(slack.url, "oauth-client"))]))

    wait_until(lambda: (pause(fake_redis, run_id) or _NONE).kind == "oauth-client", 20)
    asked = pause(fake_redis, run_id)
    assert [(n.name, n.optional) for n in asked.needs] == [("client_id", False), ("client_secret", True)]
    assert asked.redirect_uri == REDIRECT and asked.sign_in_url is None
    # Nothing reaches the company before you give the client ID.
    assert slack.requests() == []

    given = give_setup(fake_redis, run_id, "a", NAME, "run", {"client_id": "slack-app-1", "client_secret": CLIENT_SECRET})

    assert CLIENT_SECRET not in given.model_dump_json()
    setup = wait_for_link(fake_redis, run_id)
    assert (setup.kind, setup.needs, setup.redirect_uri) == ("oauth-client", [], REDIRECT)
    approve_in_browser(api, setup.sign_in_url)
    done(fake_redis, run_id)
    token_requests = [r for r in slack.requests() if r.get("grant") == "authorization_code"]
    assert [(r["client_id"], r["secret_ok"]) for r in token_requests] == [("slack-app-1", True)]
    wait_until(lambda: ended(run_id), 10)
    # Not held for a Keep offer either.
    assert credentials.held(run_id, (NAME, "run")) is None
    nowhere_but_memory(["SENTINEL-", CLIENT_SECRET], fake_redis, fake_agent_client, api, run_id, caplog, project_root)


def test_a_client_id_alone_is_enough_when_the_app_has_no_secret(
    fake_redis, fake_agent_client, project_root, company, api
) -> None:
    slack = company(client_id="public-app")
    reads_then_answers(fake_agent_client)
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([uses(listed(slack.url, "oauth-client"))]))
    wait_until(lambda: (pause(fake_redis, run_id) or _NONE).kind == "oauth-client", 20)
    with pytest.raises(SetupValuesError):
        give_setup(fake_redis, run_id, "a", NAME, "run", {"client_secret": "only-a-secret"})

    give_setup(fake_redis, run_id, "a", NAME, "run", {"client_id": "public-app", "client_secret": ""})

    approve_in_browser(api, wait_for_link(fake_redis, run_id).sign_in_url)
    done(fake_redis, run_id)
    assert [r["secret"] for r in slack.requests() if r.get("grant") == "authorization_code"] == [False]


def test_a_refused_client_id_is_asked_for_again_with_the_reason(
    fake_redis, fake_agent_client, project_root, company, api
) -> None:
    slack = company(client_id="slack-app-1")
    reads_then_answers(fake_agent_client)
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([uses(listed(slack.url, "oauth-client"))]))
    wait_until(lambda: (pause(fake_redis, run_id) or _NONE).kind == "oauth-client", 20)
    give_setup(fake_redis, run_id, "a", NAME, "run", {"client_id": "not-my-app"})

    _, _, answer = approve_in_browser(api, wait_for_link(fake_redis, run_id).sign_in_url)

    assert answer.status_code == 200 and "wasn't completed" in answer.text
    wait_until(lambda: bool((pause(fake_redis, run_id) or _NONE).error) and not pause(fake_redis, run_id).sign_in_url, 20)
    again = pause(fake_redis, run_id)
    assert again.kind == "oauth-client" and [n.name for n in again.needs] == ["client_id", "client_secret"]
    assert again.error == "Slack didn't accept that client ID (unauthorized_client): check it and give it again"
    give_setup(fake_redis, run_id, "a", NAME, "run", {"client_id": "slack-app-1"})
    approve_in_browser(api, wait_for_link(fake_redis, run_id).sign_in_url)
    done(fake_redis, run_id)
