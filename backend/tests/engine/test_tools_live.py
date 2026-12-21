"""Story 4.1c: the tool calls an agent is making right now -- shown while
they run, gone once they end, and cleared on Stop and pause; never shown on
a finished agent or saved in run files."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from brain.claude_model import ResolvedModel
from dynamic_tools import discovery
from dynamic_tools.models import ServerConfig, ServerSummary, ServerTool
from dynamic_tools.runtime import Route, ToolActivity, ToolBox, ToolUse, _Running
from engine.mirror import Mirror
from engine.models import RunAgentView
from engine.plan_store import save_plan
from engine.runs import get_run, start_run
from engine.saved_runs import SavedAgent, save_run
from engine.stop import answer_agent, push_agent, stop_agent

from .conftest import ToolReply, agent, agent_client_factory, blueprint, node, wait_until
from .test_tools import approve_all, run_inline, use
from .test_tools_more import launch, node_of
from .tool_servers import DemoServer, scripted, tool_agent


@pytest.fixture(autouse=True)
def _fresh_cache():
    discovery.clear_cache()
    yield
    discovery.clear_cache()


@pytest.fixture
def demo(tmp_path: Path, project_root: Path) -> DemoServer:
    server = DemoServer(tmp_path / "server")
    server.configure(project_root)
    return server


def view(fake_redis, run_id: str) -> RunAgentView:
    return get_run(fake_redis, run_id).agents[0]


def raw_active(fake_redis, run_id: str) -> list:
    return json.loads(node_of(fake_redis, run_id).get("active_tool_calls", "[]"))


def test_a_running_call_shows_while_it_runs_and_goes_when_it_ends(
    fake_redis, fake_agent_client, project_root, demo
) -> None:
    scripted(fake_agent_client, "a", [use("slow", {"seconds": 1.5}), "Done."])
    run_id = launch(fake_redis, fake_agent_client, project_root, tool_agent(parent_id=None))
    wait_until(lambda: bool(view(fake_redis, run_id).active_tool_calls), 15)

    live = view(fake_redis, run_id)
    assert live.status == "executing"
    (call,) = live.active_tool_calls
    assert (call.server, call.tool, call.can_make_changes) == ("demo", "slow", True)
    assert call.started_at.endswith("Z")
    assert live.tool_calls == []

    wait_until(lambda: view(fake_redis, run_id).status == "completed", 15)
    done = view(fake_redis, run_id)
    assert done.active_tool_calls == []
    assert raw_active(fake_redis, run_id) == []
    assert [(c.tool, c.outcome) for c in done.tool_calls] == [("slow", "ok")]


def test_two_running_calls_both_show(fake_redis, fake_agent_client, project_root, demo) -> None:
    two = ToolReply([("t1", "demo__slow", {"seconds": 1.5}), ("t2", "demo__slow", {"seconds": 1.5})])
    scripted(fake_agent_client, "a", [two, "Done."])
    run_id = launch(fake_redis, fake_agent_client, project_root, tool_agent(parent_id=None))
    wait_until(lambda: len(view(fake_redis, run_id).active_tool_calls) == 2, 15)
    wait_until(lambda: view(fake_redis, run_id).status == "completed", 15)
    assert view(fake_redis, run_id).active_tool_calls == []
    assert len(view(fake_redis, run_id).tool_calls) == 2


def test_a_refused_call_never_shows_as_running(fake_redis, fake_agent_client, project_root, demo) -> None:
    scripted(fake_agent_client, "a", [use("nope", {}), "Done."])
    run_id, agents = run_inline(blueprint([tool_agent(parent_id=None)]), fake_redis, fake_agent_client, project_root)
    a = agents["a"]
    assert [c.outcome for c in a.tool_calls] == ["refused"]
    assert a.active_tool_calls == []
    assert raw_active(fake_redis, run_id) == []


def test_stop_mid_call_clears_the_running_list_and_counts_the_call(
    fake_redis, fake_agent_client, project_root, demo
) -> None:
    scripted(fake_agent_client, "a", [use("slow", {"seconds": 60})])
    run_id = launch(fake_redis, fake_agent_client, project_root, tool_agent(parent_id=None))
    wait_until(lambda: bool(view(fake_redis, run_id).active_tool_calls), 15)

    stop_agent(fake_redis, run_id, "a")
    wait_until(lambda: len(view(fake_redis, run_id).tool_calls) == 1, 15)

    a = view(fake_redis, run_id)
    assert a.status == "cancelled"
    assert a.active_tool_calls == []
    assert [c.outcome for c in a.tool_calls] == ["cancelled"]
    wait_until(lambda: raw_active(fake_redis, run_id) == [], 10)


@pytest.mark.parametrize("marker", ["@@question: which one?", "@@trouble: two candidates"])
def test_a_pause_clears_the_running_list_and_keeps_the_count(
    fake_redis, fake_agent_client, project_root, demo, marker
) -> None:
    scripted(fake_agent_client, "a", [use("slow", {"seconds": 0.5}), f"{marker}\n", "Done."])
    run_id = launch(fake_redis, fake_agent_client, project_root, tool_agent(parent_id=None))
    paused = "waiting_input" if "question" in marker else "trouble"
    wait_until(lambda: view(fake_redis, run_id).status == paused, 15)

    waiting = view(fake_redis, run_id)
    assert waiting.active_tool_calls == []
    assert raw_active(fake_redis, run_id) == []
    assert len(waiting.tool_calls) == 1

    (answer_agent if paused == "waiting_input" else push_agent)(fake_redis, run_id, "a", "the first")
    wait_until(lambda: view(fake_redis, run_id).status == "completed", 15)
    assert view(fake_redis, run_id).active_tool_calls == []
    assert len(view(fake_redis, run_id).tool_calls) == 1


def test_a_call_left_running_by_a_crash_is_cleared_when_the_agent_starts(
    fake_redis, fake_agent_client, project_root
) -> None:
    bp = blueprint([agent("a", parent_id=None)])
    pending: list = []
    run_id = start_run(
        save_plan(fake_redis, bp),
        approve_all(bp, project_root),
        redis_client=fake_redis,
        project_root=project_root,
        model=ResolvedModel("m", "test"),
        make_client=agent_client_factory(fake_agent_client),
        checkpointer=InMemorySaver(),
        launch=pending.append,
    )
    # What a backend that died mid-call left behind.
    entry = {"server": "demo", "tool": "slow", "can_make_changes": True, "started_at": "2026-12-21T00:00:00Z"}
    Mirror(fake_redis).write_node(run_id, "a", status="executing", active_tool_calls=json.dumps([entry]))
    seen: list = []

    def behavior(_kwargs):
        seen.append((view(fake_redis, run_id).status, raw_active(fake_redis, run_id)))
        return "Done."

    fake_agent_client.behaviors["a"] = behavior
    (task,) = pending
    task()

    assert seen == [("executing", [])]
    assert view(fake_redis, run_id).active_tool_calls == []


def test_running_calls_left_on_a_finished_agent_are_never_shown(
    fake_redis, fake_agent_client, project_root, demo
) -> None:
    scripted(fake_agent_client, "a", [use("search_issues", {"query": "x"}), "Done."])
    run_id, _ = run_inline(blueprint([tool_agent(parent_id=None)]), fake_redis, fake_agent_client, project_root)
    entry = {"server": "demo", "tool": "slow", "can_make_changes": True, "started_at": "2026-12-21T00:00:00Z"}
    # As if a crash came between writes.
    Mirror(fake_redis).write_node(run_id, "a", active_tool_calls=json.dumps([entry]))
    assert view(fake_redis, run_id).active_tool_calls == []


def test_running_calls_are_never_saved(fake_redis, fake_agent_client, project_root, demo) -> None:
    assert "active_tool_calls" not in SavedAgent.model_fields
    scripted(fake_agent_client, "a", [use("search_issues", {"query": "x"}), "Done."])
    run_id, agents = run_inline(blueprint([tool_agent(parent_id=None)]), fake_redis, fake_agent_client, project_root)
    assert "active_tool_calls" in node_of(fake_redis, run_id)
    folder = project_root / save_run(fake_redis, run_id, project_root)
    for path in folder.rglob("*"):
        if path.is_file():
            assert "active_tool_calls" not in path.read_text()


def test_the_running_list_is_changed_once_per_start_and_end() -> None:
    changes: list[int] = []
    activity = ToolActivity()
    activity.on_change = lambda what: changes.append((what, len(activity.active)))
    entry = {"server": "s", "tool": "t", "can_make_changes": False, "started_at": "x"}
    activity.start(entry)
    activity.record({"tool": "t"}, ending=entry)
    # A start changes only the running list; an end, the record too.
    assert changes == [("active", 1), ("record", 0)]
    assert activity.active == [] and len(activity.calls) == 1
    # Ending one already ended changes nothing.
    activity.end(entry)
    assert changes == [("active", 1), ("record", 0)]


# --- the running entry always goes ----------------------------------------------


def _box() -> tuple[ToolBox, Route, ToolActivity]:
    activity = ToolActivity()
    box = ToolBox(Path("."), [], activity)
    config = ServerConfig(name="s", scope="user", kind="stdio", command="x")
    done = asyncio.Event()
    box._running[("s", "user")] = _Running(config=config, done=done, task=asyncio.create_task(done.wait()))
    return box, Route(server="s", scope="user", tool="t", schema={}), activity


@pytest.mark.parametrize("failing", ["call", "scrub"])
def test_a_running_entry_goes_when_the_call_or_its_scrubbing_fails(failing) -> None:
    async def main() -> ToolActivity:
        box, route, activity = _box()
        seen: list[int] = []

        async def call(*_args):
            seen.append(len(activity.active))
            if failing == "call":
                raise RuntimeError("broke")
            return "text", False

        def fit(_text):
            raise RuntimeError("scrub broke")

        box._call = call
        if failing == "scrub":
            box._fit = fit
        with pytest.raises(RuntimeError):
            await box._one(ToolUse("1", "s__t", {}), route, None)
        assert seen == [1]
        box._running[("s", "user")].done.set()
        return activity

    assert asyncio.run(main()).active == []


def test_a_cancelled_call_is_recorded_and_its_running_entry_goes() -> None:
    async def main() -> ToolActivity:
        box, route, activity = _box()

        async def call(*_args):
            await asyncio.sleep(60)

        box._call = call
        task = asyncio.create_task(box._one(ToolUse("1", "s__t", {}), route, None))
        await asyncio.sleep(0.05)
        assert len(activity.active) == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        box._running[("s", "user")].done.set()
        return activity

    activity = asyncio.run(main())
    assert activity.active == []
    assert [c["outcome"] for c in activity.calls] == ["cancelled"]


# --- servers a call couldn't use -----------------------------------------------


def _unavailable(agent_view: RunAgentView) -> list[tuple[str, str, str]]:
    return [(u.server, u.scope, u.reason_kind) for u in agent_view.unavailable_servers]


def test_each_reason_a_server_is_unavailable_is_recorded(fake_redis, fake_agent_client, project_root, demo) -> None:
    demo.configure(project_root, name="broken", command="/nonexistent/x")
    crash = ToolReply([("toolu_1", "demo__crash", {})])
    scripted(fake_agent_client, "a", [crash, "Went on."])
    agents = [
        tool_agent("a", parent_id=None),
        tool_agent("b", server="broken", parent_id=None),
        tool_agent("c", server="gone", parent_id=None),
        tool_agent("d", scope="user", parent_id=None),
    ]
    _, views = run_inline(blueprint(agents), fake_redis, fake_agent_client, project_root)

    assert _unavailable(views["a"]) == [("demo", "local", "stopped")]
    assert _unavailable(views["b"]) == [("broken", "local", "failed_to_start")]
    assert _unavailable(views["c"]) == [("gone", "local", "not_configured")]
    assert _unavailable(views["d"]) == [("demo", "user", "moved_scope")]


def test_unavailable_servers_are_reset_when_the_next_call_starts_them(
    fake_redis, fake_agent_client, project_root, demo
) -> None:
    demo.configure(project_root, command="/nonexistent/demo")
    scripted(fake_agent_client, "a", ["@@question: which one?\n", "Done."])
    run_id = launch(fake_redis, fake_agent_client, project_root, tool_agent(parent_id=None))
    wait_until(lambda: view(fake_redis, run_id).status == "waiting_input", 15)
    assert _unavailable(view(fake_redis, run_id)) == [("demo", "local", "failed_to_start")]

    demo.configure(project_root)
    answer_agent(fake_redis, run_id, "a", "any")
    wait_until(lambda: view(fake_redis, run_id).status == "completed", 15)

    a = view(fake_redis, run_id)
    assert a.unavailable_servers == []
    # The text of what happened earlier stays.
    assert a.server_problems == ["Couldn't start demo: its command wasn't found"]


def test_unreadable_tool_activity_is_shown_as_none(fake_redis, fake_agent_client, project_root, demo, caplog) -> None:
    scripted(fake_agent_client, "a", [use("search_issues", {"query": "x"}), "Done."])
    run_id, _ = run_inline(blueprint([tool_agent(parent_id=None)]), fake_redis, fake_agent_client, project_root)
    Mirror(fake_redis).write_node(
        run_id,
        "a",
        status="executing",
        tool_calls="{not json",
        server_problems=json.dumps([1]),
        unavailable_servers=json.dumps([{"server": "x"}]),
        active_tool_calls=json.dumps([{"server": "s", "tool": "t", "started_at": "x", "extra": 1}]),
    )
    a = view(fake_redis, run_id)
    assert (a.tool_calls, a.server_problems, a.unavailable_servers, a.active_tool_calls) == ([], [], [], [])
    assert "unreadable active_tool_calls" in caplog.text


def test_unavailable_servers_are_saved_and_read_back_elsewhere(
    fake_redis, fake_agent_client, project_root, demo
) -> None:
    from tests.conftest import FakeRedis

    from engine.saved_runs import import_if_missing

    demo.configure(project_root, name="broken", command="/nonexistent/x")
    both = tool_agent(parent_id=None)
    both.nodes.append(
        node("b2", source="mcp", source_ref="broken", mcp_server=ServerSummary(name="broken", scope="local", tools=[ServerTool(name="x")]))
    )
    scripted(fake_agent_client, "a", [use("search_issues", {"query": "x"}), "Done."])
    run_id, agents = run_inline(blueprint([both]), fake_redis, fake_agent_client, project_root)
    assert _unavailable(agents["a"]) == [("broken", "local", "failed_to_start")]

    folder = project_root / save_run(fake_redis, run_id, project_root)
    # Names, scopes and kinds only: the secret scan leaves them as they are.
    saved = json.loads((folder / "run.json").read_text())
    (saved_agent,) = saved["agents"]
    assert saved_agent["unavailable_servers"] == [{"server": "broken", "scope": "local", "reason_kind": "failed_to_start"}]

    elsewhere = FakeRedis()
    import_if_missing(elsewhere, run_id, project_root)
    opened = Mirror(elsewhere).read_run(run_id).agents[0]
    assert opened.unavailable_servers == agents["a"].unavailable_servers
    assert opened.active_tool_calls == []
    # What the card lists as in use: its servers less those it couldn't use.
    off = {(u.server, u.scope) for u in opened.unavailable_servers}
    in_use = [n.mcp_server.name for n in opened.nodes if n.mcp_server and (n.mcp_server.name, n.mcp_server.scope) not in off]
    assert in_use == ["demo"]
