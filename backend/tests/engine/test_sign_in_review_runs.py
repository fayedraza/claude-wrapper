"""Story 4.3f, review fixes during a run: a refused sign-in keeps your client
ID (only a refused client forgets it), a sign-in lost during a tool call
(HTTP and SSE) ends the call at once and is asked for again, signing in to
an SSE server, "continue without it" waking every agent waiting on the
server, and the secrets never leaving memory during the flow and after
Stop. Local fake company only."""

from __future__ import annotations

import json
import logging
from urllib.parse import parse_qs, urlsplit

import pytest

from dynamic_tools import credentials, oauth
from engine.stop import give_setup, stop_run

from .conftest import ToolReply, blueprint, wait_until
from .oauth_server import approve_in_browser, browser_quiet
from .test_found_servers import launch, view
from .test_sign_in import (  # noqa: F401
    NAME,
    PREFIX,
    _NONE,
    api,
    company,
    done,
    listed,
    nowhere_but_memory,
    pause,
    reads_then_answers,
    uses,
    wait_for_link,
)

KEY = (NAME, "run")


def stored(fake_redis) -> str:
    return json.dumps({"h": fake_redis.hashes, "s": fake_redis.strings}, default=str)


def client_pause(fake_redis, run_id: str) -> bool:
    setup = pause(fake_redis, run_id) or _NONE
    return setup.kind == "oauth-client" and not setup.sign_in_url and bool(getattr(setup, "needs", []))


# --- 5. a refused sign-in keeps the client ID --------------------------------------------


def test_a_denied_sign_in_asks_to_sign_in_again_and_keeps_the_client_id(
    fake_redis, fake_agent_client, project_root, company, api  # noqa: F811
) -> None:
    slack = company(client_id="slack-app-1", deny=True)
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([uses(listed(slack.url, "oauth-client"))]))
    wait_until(lambda: client_pause(fake_redis, run_id), 20)
    give_setup(fake_redis, run_id, "a", NAME, "run", {"client_id": "slack-app-1"})
    first = wait_for_link(fake_redis, run_id)

    approve_in_browser(api, first.sign_in_url)

    wait_until(
        lambda: (pause(fake_redis, run_id) or _NONE).sign_in_url not in (None, first.sign_in_url), 20
    )
    again = pause(fake_redis, run_id)
    assert again.needs == [] and again.error == "Slack didn't complete the sign-in (access_denied): sign in again"
    assert credentials.get(run_id, KEY) == {"client_id": "slack-app-1"}


def test_a_refused_client_secret_asks_for_the_client_details_again(
    fake_redis, fake_agent_client, project_root, company, api  # noqa: F811
) -> None:
    slack = company(client_id="slack-app-1", client_secret="SENTINEL-right")
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([uses(listed(slack.url, "oauth-client"))]))
    wait_until(lambda: client_pause(fake_redis, run_id), 20)
    give_setup(fake_redis, run_id, "a", NAME, "run", {"client_id": "slack-app-1", "client_secret": "SENTINEL-wrong"})

    approve_in_browser(api, wait_for_link(fake_redis, run_id).sign_in_url)

    wait_until(lambda: client_pause(fake_redis, run_id) and pause(fake_redis, run_id).error is not None, 20)
    assert pause(fake_redis, run_id).error == (
        "Slack didn't accept that client ID or secret: check them and give them again"
    )
    assert credentials.get(run_id, KEY) is None


# --- 10. a sign-in lost during a tool call ------------------------------------------------


def _sse(summary):
    install = summary.install.model_copy(update={"remote_type": "sse"})
    return summary.model_copy(update={"install": install})


@pytest.mark.parametrize("transport", ["http", "sse"])
def test_a_sign_in_lost_mid_call_ends_the_call_and_is_asked_for_again(
    fake_redis, fake_agent_client, project_root, company, api, transport  # noqa: F811
) -> None:
    notion = company(dcr=True, transport=transport)
    summary = listed(notion.url, "oauth", "Notion")
    if transport == "sse":
        summary = _sse(summary)
    seen: list[str | None] = []

    def behavior(kwargs):
        calls = len(fake_agent_client.calls_for("a"))
        if calls == 1:
            notion.revoke()  # the company drops the sign-in
            return ToolReply([("t1", f"{PREFIX}read_channel", {"name": "general"})])
        seen.append(oauth.phase(run_id_box[0], summary))
        return "Went on without it."

    run_id_box: list[str] = []
    fake_agent_client.behaviors["a"] = behavior
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([uses(summary)]))
    run_id_box.append(run_id)
    approve_in_browser(api, wait_for_link(fake_redis, run_id).sign_in_url)

    # Well before the 60 s tool timeout.
    done(fake_redis, run_id)

    (call,) = view(fake_redis, run_id).tool_calls
    assert call.outcome == "error"
    assert "The Notion sign-in expired; you'll be asked to sign in again." in call.result_summary
    # Forgotten: the next start asks you to sign in again.
    assert seen == ["sign_in"]
    sent = json.dumps(fake_agent_client.calls, default=str)
    assert "SENTINEL" not in sent and "/api/oauth" not in sent


def test_signing_in_to_an_sse_server_lets_the_agent_use_it(
    fake_redis, fake_agent_client, project_root, company, api  # noqa: F811
) -> None:
    notion = company(dcr=True, transport="sse")
    reads_then_answers(fake_agent_client)
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([uses(_sse(listed(notion.url, "oauth", "Notion")))]))

    approve_in_browser(api, wait_for_link(fake_redis, run_id).sign_in_url)

    done(fake_redis, run_id)
    assert [(c.tool, c.outcome) for c in view(fake_redis, run_id).tool_calls] == [("read_channel", "ok")]


# --- 16. continue without it, and secrets during the flow and after Stop -------------------


def test_continuing_without_it_wakes_every_agent_waiting_on_the_server(
    fake_redis, fake_agent_client, project_root, company  # noqa: F811
) -> None:
    notion = company(dcr=True)
    for agent_id in ("a", "b"):
        fake_agent_client.behaviors[agent_id] = lambda kwargs: "Done without it."
    summary = listed(notion.url, "oauth", "Notion")
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([uses(summary, "a"), uses(summary, "b")]))
    wait_for_link(fake_redis, run_id, "a")
    wait_for_link(fake_redis, run_id, "b")

    give_setup(fake_redis, run_id, "a", NAME, "run", None)

    done(fake_redis, run_id, "a")
    done(fake_redis, run_id, "b")
    for agent_id in ("a", "b"):
        assert [u.reason_kind for u in view(fake_redis, run_id, agent_id).unavailable_servers] == ["skipped"]


def test_nothing_secret_reaches_redis_during_the_flow_or_after_stop(
    fake_redis, fake_agent_client, project_root, company, api, caplog  # noqa: F811
) -> None:
    caplog.set_level(logging.DEBUG)
    slack = company(client_id="slack-app-1", client_secret="SENTINEL-flow-secret")
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([uses(listed(slack.url, "oauth-client"))]))
    wait_until(lambda: client_pause(fake_redis, run_id), 20)
    give_setup(fake_redis, run_id, "a", NAME, "run", {"client_id": "slack-app-1", "client_secret": "SENTINEL-flow-secret"})
    setup = wait_for_link(fake_redis, run_id)
    assert "SENTINEL" not in stored(fake_redis)
    with browser_quiet():
        page = api.get(urlsplit(setup.sign_in_url).path, follow_redirects=False).headers["location"]
    state = parse_qs(urlsplit(page).query)["state"][0]
    nonce = next(v for k, v in api.cookies.items() if k.startswith("cw_sign_in_"))
    # Mid-flow: neither the state, the nonce nor the secret is in Redis.
    for value in (state, nonce, "SENTINEL"):
        assert value not in stored(fake_redis)

    stop_run(fake_redis, run_id)

    wait_until(lambda: view(fake_redis, run_id).status == "cancelled", 10)
    wait_until(lambda: not any(rid == run_id for rid, _ in oauth._sign_ins), 10)
    nowhere_but_memory([state, nonce, "SENTINEL"], fake_redis, fake_agent_client, api, run_id, caplog, project_root)
