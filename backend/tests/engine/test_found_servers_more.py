"""Story 4.3a, more of running found servers: a hosted server that refuses
a key (HTTP 401) and the cap on asking again, several found servers on one
agent, one server shared by two agents, stopping what started when a key
is refused, restarts, saved runs, and ticking a found server in Pre-Flight
to list its tools. Real FastMCP servers, through the test-only command
override and local URLs; never real npx, uvx or docker, never the real
registry."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dynamic_tools import credentials, registry, runtime
from dynamic_tools.models import InstallSpec, ServerSummary, SetupNeed
from engine.errors import AgentNotWaitingError
from engine.mirror import Mirror
from engine.plan_store import save_plan
from engine.recovery import INTERRUPTED_MESSAGE, recover_interrupted_runs
from engine.runs import get_run
from engine.saved_runs import import_if_missing, save_run
from engine.stop import RESTARTED_SETUP_MESSAGE, give_setup, unregister
from gateway.main import app

from .conftest import ToolReply, agent, blueprint, node, wait_until
from .test_found_servers import NAME, StandIn, found, found_agent, launch, scripted, view, waiting_setup
from .tool_servers import all_stopped
from tests.conftest import FakeRedis

HOSTED = "com.example/cards"

# A hosted server that answers 401 unless the Authorization header is
# `Bearer <argv[2]>`; it logs each header and says "ready" once listening.
AUTH_SERVER = '''\
import sys
import uvicorn
from fastmcp import FastMCP

log, expected, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
mcp = FastMCP("hosted")


@mcp.tool(annotations={"readOnlyHint": True})
def card_price(name: str) -> str:
    """Look up a card's price."""
    return f"{name}: $4"


app = mcp.http_app(transport="http")


async def guarded(scope, receive, send):
    if scope["type"] == "http":
        auth = dict(scope["headers"]).get(b"authorization", b"").decode()
        with open(log, "a") as f:
            f.write(auth + "\\n")
        if auth != "Bearer " + expected:
            await send({"type": "http.response.start", "status": 401, "headers": [(b"content-type", b"text/plain")]})
            await send({"type": "http.response.body", "body": b"unauthorized"})
            return
    await app(scope, receive, send)


class Server(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets)
        print("ready", flush=True)


Server(uvicorn.Config(guarded, host="127.0.0.1", port=port, log_level="error")).run()
'''

GOOD = "the-good-hosted-key"


@pytest.fixture
def stand_in(tmp_path: Path, monkeypatch) -> StandIn:
    return StandIn(tmp_path / "stand_in", monkeypatch)


@pytest.fixture
def hosted(tmp_path: Path, monkeypatch):
    from tests.dynamic_tools.test_remote import _free_port

    monkeypatch.setenv(registry.TEST_LOCAL_URLS_ENV, "1")
    script = tmp_path / "auth_server.py"
    script.write_text(AUTH_SERVER, encoding="utf-8")
    log = tmp_path / "auth.log"
    port = _free_port()
    process = subprocess.Popen(
        [sys.executable, str(script), str(log), GOOD, str(port)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True
    )
    assert process.stdout is not None and process.stdout.readline().strip() == "ready"
    try:
        yield f"http://127.0.0.1:{port}/mcp", log
    finally:
        process.terminate()
        process.wait(timeout=10)


def hosted_server(url: str) -> ServerSummary:
    return ServerSummary(
        name=HOSTED,
        scope="run",
        origin="registry",
        official="example.com",  # Story 4.3e: only a company's own server runs
        install=InstallSpec(registry_name=HOSTED, version="2.0.0", remote_url=url, remote_type="http"),
        setup_needs=[SetupNeed(name="Authorization", description="Bearer token", kind="header")],
        uses_credentials=True,
    )


def mcp(node_id: str, summary: ServerSummary):
    return node(node_id, source="mcp", source_ref=summary.name, mcp_server=summary)


def setup_of(fake_redis, run_id: str, agent_id: str = "a"):
    return view(fake_redis, run_id, agent_id).setup


# --- a refused key ------------------------------------------------------------------


def test_a_refused_hosted_key_asks_again_with_the_reason(fake_redis, fake_agent_client, project_root, hosted) -> None:
    url, log = hosted
    scripted(fake_agent_client, ["Done."])
    bp = blueprint([agent("a", parent_id=None, nodes=[mcp("h", hosted_server(url))])])
    run_id = launch(fake_redis, fake_agent_client, project_root, bp)
    wait_until(lambda: waiting_setup(fake_redis, run_id), 15)

    give_setup(fake_redis, run_id, "a", HOSTED, "run", {"Authorization": "Bearer wrong-hosted-key"})

    wait_until(lambda: (setup_of(fake_redis, run_id) or None) is not None and setup_of(fake_redis, run_id).error, 20)
    error = setup_of(fake_redis, run_id).error
    assert error.startswith(f"{HOSTED} didn't start with that key: ") and "401" in error
    assert "wrong-hosted-key" not in error and fake_agent_client.calls == []

    give_setup(fake_redis, run_id, "a", HOSTED, "run", {"Authorization": f"Bearer {GOOD}"})

    wait_until(lambda: view(fake_redis, run_id).status == "completed", 20)
    assert view(fake_redis, run_id).server_problems == []
    assert f"Bearer {GOOD}" in log.read_text()


def test_after_three_refused_keys_the_run_goes_on_without_it(fake_redis, fake_agent_client, project_root, hosted) -> None:
    url, _log = hosted
    scripted(fake_agent_client, ["Done without it."])
    bp = blueprint([agent("a", parent_id=None, nodes=[mcp("h", hosted_server(url))])])
    run_id = launch(fake_redis, fake_agent_client, project_root, bp)

    for attempt in range(credentials.MAX_REJECTIONS):
        wait_until(
            lambda: waiting_setup(fake_redis, run_id) and (attempt == 0 or setup_of(fake_redis, run_id).error), 20
        )
        give_setup(fake_redis, run_id, "a", HOSTED, "run", {"Authorization": f"Bearer wrong-{attempt}"})
        wait_until(lambda: not waiting_setup(fake_redis, run_id) or setup_of(fake_redis, run_id).error, 20)

    wait_until(lambda: view(fake_redis, run_id).status == "completed", 20)
    a = view(fake_redis, run_id)
    assert [(u.server, u.reason_kind) for u in a.unavailable_servers] == [(HOSTED, "skipped")]
    assert any("refused 3 times" in p for p in a.server_problems)
    assert len(fake_agent_client.calls) == 1


# --- several servers, several agents -----------------------------------------------


def test_one_agent_needing_keys_for_two_servers_is_asked_for_each(
    fake_redis, fake_agent_client, project_root, stand_in, hosted
) -> None:
    url, log = hosted
    scripted(fake_agent_client, ["Done."])
    bp = blueprint([agent("a", parent_id=None, nodes=[mcp("c", found()), mcp("h", hosted_server(url))])])
    run_id = launch(fake_redis, fake_agent_client, project_root, bp)

    wait_until(lambda: waiting_setup(fake_redis, run_id), 15)
    first = setup_of(fake_redis, run_id).server
    give_setup(fake_redis, run_id, "a", NAME, "run", {"PTCG_API_KEY": "cards-key"}) if first == NAME else None
    wait_until(lambda: waiting_setup(fake_redis, run_id) and setup_of(fake_redis, run_id).server == HOSTED, 15)
    give_setup(fake_redis, run_id, "a", HOSTED, "run", {"Authorization": f"Bearer {GOOD}"})

    wait_until(lambda: view(fake_redis, run_id).status == "completed", 20)
    assert first == NAME and stand_in.starts() == ["start cards-key"]
    assert f"Bearer {GOOD}" in log.read_text()
    assert len(fake_agent_client.calls[0]["tools"]) == 4


def test_one_server_shared_by_two_agents_takes_one_key_and_wakes_both(
    fake_redis, fake_agent_client, project_root, stand_in
) -> None:
    bp = blueprint(
        [
            agent("main", parent_id=None),
            agent("a", nodes=[mcp("c", found())]),
            agent("b", nodes=[mcp("c", found())]),
        ]
    )
    run_id = launch(fake_redis, fake_agent_client, project_root, bp)
    wait_until(lambda: waiting_setup(fake_redis, run_id, "a") and waiting_setup(fake_redis, run_id, "b"), 15)

    give_setup(fake_redis, run_id, "a", NAME, "run", {"PTCG_API_KEY": "shared-key"})

    wait_until(lambda: all(view(fake_redis, run_id, x).status == "completed" for x in ("a", "b")), 20)
    assert stand_in.starts() == ["start shared-key", "start shared-key"]


def test_servers_started_before_a_refused_key_are_stopped(
    fake_redis, fake_agent_client, project_root, stand_in, hosted
) -> None:
    url, _log = hosted
    keyless = found(needs=False)
    bp = blueprint([agent("a", parent_id=None, nodes=[mcp("c", keyless), mcp("h", hosted_server(url))])])
    run_id = launch(fake_redis, fake_agent_client, project_root, bp)
    wait_until(lambda: waiting_setup(fake_redis, run_id), 15)

    give_setup(fake_redis, run_id, "a", HOSTED, "run", {"Authorization": "Bearer nope"})

    wait_until(lambda: waiting_setup(fake_redis, run_id) and setup_of(fake_redis, run_id).error, 20)
    assert len(stand_in.pids()) == 1
    assert all_stopped(stand_in.pids())
    assert fake_agent_client.calls == []


# --- restarts and saved runs ----------------------------------------------------------


def test_a_setup_pause_left_by_a_restart_is_settled_and_cant_be_given_a_key(
    fake_redis, fake_agent_client, project_root
) -> None:
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([found_agent()]), inline=False)
    wait_until(lambda: waiting_setup(fake_redis, run_id), 15)
    # As after a restart: nothing in this process works on the run. Its
    # waiting thread is stopped at the end, so it outlives no test.
    from engine import stop as stop_module

    control = stop_module._control(run_id)
    unregister(run_id)
    try:
        _restarted(fake_redis, run_id)
    finally:
        for signal in control._signals.values():
            signal.stop()


def _restarted(fake_redis, run_id: str) -> None:
    with pytest.raises(AgentNotWaitingError, match="restarted"):
        give_setup(fake_redis, run_id, "a", NAME, "run", {"PTCG_API_KEY": "k"})
    response = TestClient(app).post(
        f"/api/runs/{run_id}/agents/a/setup", json={"server": NAME, "scope": "run", "values": {"PTCG_API_KEY": "k"}}
    )
    assert response.status_code == 409 and response.json()["message"] == RESTARTED_SETUP_MESSAGE

    assert recover_interrupted_runs(fake_redis) == [run_id]
    a = view(fake_redis, run_id)
    assert (a.status, a.error, a.setup) == ("failed", INTERRUPTED_MESSAGE, None)


def test_a_skipped_server_is_saved_and_read_back(fake_redis, fake_agent_client, project_root, stand_in) -> None:
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([found_agent()]))
    wait_until(lambda: waiting_setup(fake_redis, run_id), 15)
    give_setup(fake_redis, run_id, "a", NAME, "run", None)
    wait_until(lambda: get_run(fake_redis, run_id).finished_at is not None, 15)

    save_run(fake_redis, run_id, project_root)
    fresh = FakeRedis()
    import_if_missing(fresh, run_id, project_root)

    (a,) = get_run(fresh, run_id).agents
    assert [(u.server, u.reason_kind) for u in a.unavailable_servers] == [(NAME, "skipped")]


def test_an_unreadable_setup_value_is_shown_as_none(fake_redis, fake_agent_client, project_root) -> None:
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([found_agent()]), inline=False)
    wait_until(lambda: waiting_setup(fake_redis, run_id), 15)

    Mirror(fake_redis).write_node(run_id, "a", setup="{not json")

    a = view(fake_redis, run_id)
    assert a.status == "waiting_input" and a.setup is None


def test_credentials_cant_be_given_once_the_run_has_ended() -> None:
    with pytest.raises(credentials.RunNotOpenError):
        credentials.give("no-such-run", (NAME, "run"), {"K": "v"})


# --- ticking a found server in Pre-Flight lists its tools -----------------------------


def _found_tools(plan_id: str, node_id: str = "cards"):
    return TestClient(app).post("/api/preflight/found-tools", json={"plan_id": plan_id, "agent_id": "a", "node_id": node_id})


def test_ticking_a_keyless_server_lists_its_tools_then_stops_it(fake_redis, project_root, stand_in, claude_dir) -> None:
    plan_id = save_plan(fake_redis, blueprint([found_agent(found(needs=False))]), project_root=project_root)

    listed = _found_tools(plan_id)

    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["status"] == "listed"
    assert {t["name"]: t["can_make_changes"] for t in body["tools"]} == {
        "card_price": False,
        "buy_card": True,
        "echo_key": False,
    }
    assert len(stand_in.pids()) == 1 and all_stopped(stand_in.pids())
    # Cached per plan and server: not started again.
    assert _found_tools(plan_id).json() == body and len(stand_in.pids()) == 1


def test_only_the_tools_ticked_are_offered_at_run_time(fake_redis, fake_agent_client, project_root, stand_in, claude_dir) -> None:
    from langgraph.checkpoint.memory import InMemorySaver

    from brain.claude_model import ResolvedModel
    from brain.meta_planner.preflight import PreflightDecision
    from engine.runs import start_run

    from .conftest import agent_client_factory

    bp = blueprint([found_agent(found(needs=False))])
    plan_id = save_plan(fake_redis, bp, project_root=project_root)
    assert _found_tools(plan_id).json()["status"] == "listed"
    prefix = runtime.tool_prefix(NAME)
    scripted(fake_agent_client, [ToolReply([("t1", f"{prefix}buy_card", {"name": "Mew"})]), "Done."])

    run_id = start_run(
        plan_id,
        [PreflightDecision(agent_id="a", node_id="cards", approved=True, tools=["card_price", "not-listed"])],
        redis_client=fake_redis,
        project_root=project_root,
        model=ResolvedModel("m", "test"),
        make_client=agent_client_factory(fake_agent_client),
        checkpointer=InMemorySaver(),
        launch=lambda task: task(),
    )

    assert [t["name"] for t in fake_agent_client.calls[0]["tools"]] == [f"{prefix}card_price"]
    (call,) = view(fake_redis, run_id).tool_calls
    assert call.outcome == "refused"
    assert any("1 new tool" in p or "2 new tools" in p for p in view(fake_redis, run_id).server_problems)


def test_a_server_that_fails_to_list_says_why(fake_redis, project_root, stand_in, claude_dir) -> None:
    stand_in.expect("a-key-it-will-never-get")
    plan_id = save_plan(fake_redis, blueprint([found_agent(found(needs=False))]), project_root=project_root)

    body = _found_tools(plan_id).json()

    assert body["status"] == "failed" and body["reason"] and body["tools"] == []
    assert all_stopped(stand_in.pids())


def test_a_server_needing_a_key_isnt_started_in_preflight(fake_redis, project_root, stand_in, claude_dir) -> None:
    plan_id = save_plan(fake_redis, blueprint([found_agent()]), project_root=project_root)

    assert _found_tools(plan_id).json() == {"status": "needs_setup", "tools": [], "tools_truncated": False, "reason": None}
    assert stand_in.starts() == []


def test_a_found_server_the_policy_denies_isnt_started_in_preflight(fake_redis, project_root, stand_in, claude_dir) -> None:
    import brain.claude_model as claude_model

    (claude_model.default_managed_dir() / "managed-settings.json").write_text(
        json.dumps({"deniedMcpServers": [{"serverName": NAME}]})
    )
    plan_id = save_plan(fake_redis, blueprint([found_agent(found(needs=False))]), project_root=project_root)

    assert _found_tools(plan_id).json()["status"] == "blocked"
    assert stand_in.starts() == []


def test_only_a_found_server_in_the_stored_plan_can_be_listed(fake_redis, project_root, claude_dir) -> None:
    plan_id = save_plan(fake_redis, blueprint([found_agent(found(needs=False))]), project_root=project_root)

    assert _found_tools(plan_id, node_id="nope").status_code == 400


def test_unticking_while_it_lists_cancels_and_stops_the_server(tmp_path: Path, monkeypatch, project_root) -> None:
    pid_file = tmp_path / "silent.pids"
    silent = tmp_path / "silent.py"
    silent.write_text(
        "import os, signal, sys\nopen(sys.argv[1], 'a').write(f'{os.getpid()}\\n')\nsignal.pause()\n", encoding="utf-8"
    )
    monkeypatch.setenv(registry.TEST_COMMAND_ENV, json.dumps([sys.executable, str(silent), str(pid_file)]))

    async def tick_then_untick() -> None:
        task = asyncio.ensure_future(registry.list_found_tools("plan-x", found(needs=False), project_root))
        for _ in range(200):
            if pid_file.exists() and pid_file.read_text().strip():
                break
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(tick_then_untick())

    pids = [int(p) for p in pid_file.read_text().split()]
    assert pids and all_stopped(pids)
    assert registry.cached_listing("plan-x", NAME) is None


def _start_with(fake_redis, fake_agent_client, project_root: Path, plan_id: str, tools: list[str]) -> str:
    from langgraph.checkpoint.memory import InMemorySaver

    from brain.claude_model import ResolvedModel
    from brain.meta_planner.preflight import PreflightDecision
    from engine.runs import start_run

    from .conftest import agent_client_factory

    return start_run(
        plan_id,
        [PreflightDecision(agent_id="a", node_id="cards", approved=True, tools=tools)],
        redis_client=fake_redis,
        project_root=project_root,
        model=ResolvedModel("m", "test"),
        make_client=agent_client_factory(fake_agent_client),
        checkpointer=InMemorySaver(),
        launch=lambda task: task(),
    )


def test_unticked_tools_stay_out_after_a_backend_restart(fake_redis, fake_agent_client, project_root, stand_in, claude_dir) -> None:
    plan_id = save_plan(fake_redis, blueprint([found_agent(found(needs=False))]), project_root=project_root)
    assert _found_tools(plan_id).json()["status"] == "listed"
    # A restart: the in-memory listings are gone; the plan store keeps them.
    registry.clear_listings()

    _start_with(fake_redis, fake_agent_client, project_root, plan_id, ["card_price", "echo_key"])

    prefix = runtime.tool_prefix(NAME)
    assert sorted(t["name"] for t in fake_agent_client.calls[0]["tools"]) == [f"{prefix}card_price", f"{prefix}echo_key"]


def test_with_its_listing_gone_only_the_ticked_names_it_lists_are_offered(
    fake_redis, fake_agent_client, project_root, stand_in, claude_dir
) -> None:
    plan_id = save_plan(fake_redis, blueprint([found_agent(found(needs=False))]), project_root=project_root)
    assert _found_tools(plan_id).json()["status"] == "listed"
    # Expired, or lost: neither the plan store nor memory has it.
    registry.clear_listings()
    fake_redis.delete(f"plan:{plan_id}:found-tools")

    run_id = _start_with(fake_redis, fake_agent_client, project_root, plan_id, ["card_price", "renamed_tool"])

    prefix = runtime.tool_prefix(NAME)
    assert [t["name"] for t in fake_agent_client.calls[0]["tools"]] == [f"{prefix}card_price"]
    problems = view(fake_redis, run_id).server_problems
    assert any("ticked tool not listed now" in p and "renamed_tool" in p for p in problems)
