"""Story 4.1b: an agent's MCP servers over its life -- stopped while it
waits on the developer and started again after, stopped on Stop, and swept
after a backend crash -- and the tool loop through the real Anthropic SDK."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from brain.claude_model import ResolvedModel
from dynamic_tools import discovery, processes
from engine.plan_store import save_plan
from engine.runs import get_run, launch_in_thread, start_run
from engine.saved_runs import SavedAgent
from engine.stop import answer_agent, push_agent, stop_agent

from .conftest import ToolReply, agent_client_factory, blueprint, wait_until
from .test_stop import FakeClaude
from .test_tools import approve_all, results_of
from .tool_servers import DemoServer, alive, all_stopped, scripted, tool_agent

BACKEND = Path(__file__).resolve().parents[2]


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


def launch(fake_redis, make_client, project_root: Path, *agents) -> str:
    bp = blueprint(list(agents))
    return start_run(
        save_plan(fake_redis, bp),
        approve_all(bp, project_root),
        redis_client=fake_redis,
        project_root=project_root,
        model=ResolvedModel("m", "test"),
        make_client=make_client,
        checkpointer=InMemorySaver(),
        launch=launch_in_thread,
    )


def status_of(fake_redis, run_id: str, agent_id: str = "a") -> str | None:
    return fake_redis.hashes.get(f"node:{run_id}:{agent_id}", {}).get("status")


def agent_view(fake_redis, run_id: str, agent_id: str = "a"):
    return {a.agent_id: a for a in get_run(fake_redis, run_id).agents}[agent_id]


SEARCH = ToolReply([("toolu_1", "demo__search_issues", {"query": "login"})], text="Looking.\n")


@pytest.mark.parametrize("pause", ["question", "trouble"])
def test_a_pause_after_tools_stops_the_servers_and_the_reply_continues_with_full_history(
    fake_redis, fake_agent_client, project_root, demo, pause
) -> None:
    marker = "@@question: which one?" if pause == "question" else "@@trouble: two candidates"
    scripted(fake_agent_client, "a", [SEARCH, f"Found two.\n{marker}\n", "Used the first."])
    run_id = launch(fake_redis, agent_client_factory(fake_agent_client), project_root, tool_agent(parent_id=None))
    waiting = "waiting_input" if pause == "question" else "trouble"
    wait_until(lambda: status_of(fake_redis, run_id) == waiting, 15)

    # Nothing runs while it waits on the developer.
    (first,) = demo.pids()
    assert all_stopped([first])
    assert len(agent_view(fake_redis, run_id).tool_calls) == 1

    (answer_agent if pause == "question" else push_agent)(fake_redis, run_id, "a", "the first")
    wait_until(lambda: status_of(fake_redis, run_id) == "completed", 15)

    # Started again for the reply, and stopped once it finished.
    assert len(demo.pids()) == 2 and all_stopped(demo.pids())
    one, two, three = fake_agent_client.calls
    assert three["tools"] == one["tools"]
    messages = three["messages"]
    assert messages[0] == one["messages"][0]
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant", "user"]
    assert messages[1]["content"][1]["type"] == "tool_use"
    assert results_of({"messages": messages[:3]})[0]["content"] == "found: login"
    # The paused message keeps only its text.
    assert messages[3] == {"role": "assistant", "content": "Found two."}
    assert "the first" in messages[4]["content"]
    a = agent_view(fake_redis, run_id)
    assert a.result == "Looking.\n\nFound two.\n\nUsed the first."
    assert len(a.tool_calls) == 1


def test_a_server_that_fails_on_resume_is_told_after_the_reply(
    fake_redis, fake_agent_client, project_root, demo
) -> None:
    scripted(fake_agent_client, "a", [SEARCH, "@@question: which one?\n", "Done."])
    run_id = launch(fake_redis, agent_client_factory(fake_agent_client), project_root, tool_agent(parent_id=None))
    wait_until(lambda: status_of(fake_redis, run_id) == "waiting_input", 15)
    demo.configure(project_root, command="/nonexistent/demo")

    answer_agent(fake_redis, run_id, "a", "any")
    wait_until(lambda: status_of(fake_redis, run_id) == "completed", 15)

    three = fake_agent_client.calls[2]
    # The task is as first sent; the news follows the answer.
    assert three["messages"][0] == fake_agent_client.calls[0]["messages"][0]
    last = three["messages"][-1]["content"]
    last_text = last if isinstance(last, str) else last[-1]["text"]
    assert "These MCP servers aren't available now:\n- demo: Couldn't start demo" in last_text
    assert agent_view(fake_redis, run_id).server_problems == ["Couldn't start demo: its command wasn't found"]


def test_stop_during_a_tool_call_cancels_it_and_stops_the_server(
    fake_redis, fake_agent_client, project_root, demo
) -> None:
    scripted(fake_agent_client, "a", [ToolReply([("toolu_1", "demo__slow", {"seconds": 60})])])
    run_id = launch(fake_redis, agent_client_factory(fake_agent_client), project_root, tool_agent(parent_id=None))
    wait_until(lambda: demo.calls() == ["slow 60.0"], 15)

    pressed = time.monotonic()
    stop_agent(fake_redis, run_id, "a")
    wait_until(lambda: get_run(fake_redis, run_id).finished_at is not None, 15)

    assert all_stopped(demo.pids(), 10)
    assert time.monotonic() - pressed < 10
    a = agent_view(fake_redis, run_id)
    assert (a.status, a.error) == ("cancelled", "Stopped by you")
    assert len(fake_agent_client.calls) == 1
    assert json.loads(processes.registry_path().read_text()) == []


# --- after a crash ------------------------------------------------------------

_CRASHING = """\
import asyncio, sys
from dynamic_tools.discovery import open_session
from dynamic_tools.models import ServerConfig

async def main():
    config = ServerConfig(name="d", scope="user", kind="stdio", command=sys.executable, args=tuple(sys.argv[1:]))
    async with open_session(config):
        print("ready", flush=True)
        await asyncio.sleep(120)

asyncio.run(main())
"""


def test_after_a_crash_the_servers_it_left_are_stopped_on_start(tmp_path: Path, demo) -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", _CRASHING, str(demo.script), str(demo.log)],
        cwd=BACKEND,
        env={**os.environ, "HOME": str(Path.home()), "PYTHONPATH": str(BACKEND)},
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline().strip() == "ready"
        (server,) = demo.pids()
        os.kill(child.pid, signal.SIGKILL)  # the backend dies; its server doesn't
        child.wait(10)
        assert alive(server)
        assert len(json.loads(processes.registry_path().read_text())) == 1

        assert processes.sweep() == 1

        assert all_stopped([server])
        assert json.loads(processes.registry_path().read_text()) == []
    finally:
        if child.poll() is None:
            child.kill()


def test_a_stale_or_reused_pid_is_never_signalled(tmp_path: Path) -> None:
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        started, command = processes.identity(other.pid)
        entries = [
            # The pid now belongs to another process: a different start.
            {"id": "1", "pid": other.pid, "pgid": other.pid, "started": "Mon Jan  1 00:00:00 2001", "command_sha256": command},
            # Or a different command.
            {"id": "2", "pid": other.pid, "pgid": other.pid, "started": started, "command_sha256": "0" * 64},
            # Or gone.
            {"id": "3", "pid": 999_999, "pgid": 999_999, "started": started, "command_sha256": command},
            {"id": "4", "pid": "x"},
        ]
        processes._write(entries)

        assert processes.sweep() == 0

        assert alive(other.pid)
        assert json.loads(processes.registry_path().read_text()) == []
    finally:
        other.kill()
        other.wait()


def test_the_backend_sweeps_on_start(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from gateway.main import app

    calls: list[bool] = []
    monkeypatch.setattr(processes, "sweep", lambda: calls.append(True) or 0)
    with TestClient(app):
        pass
    assert calls == [True]


# --- through the real SDK ------------------------------------------------------


def test_thinking_and_tool_use_go_back_unchanged_through_the_sdk(
    fake_redis, project_root, demo, monkeypatch
) -> None:
    claude = FakeClaude()
    try:
        claude.thinking = "Searching first."
        claude.script = {
            "a": [{"text": "Looking.\n", "tool_uses": [("toolu_1", "demo__search_issues", {"query": "x"})]}, "Done."]
        }
        run_id = launch(fake_redis, claude.client, project_root, tool_agent(parent_id=None))
        wait_until(lambda: status_of(fake_redis, run_id) == "completed", 15)

        first, second = claude.bodies
        assert first["tool_choice"] == {"type": "auto"} and first["tools"][0]["name"] == "demo__search_issues"
        assistant = second["messages"][1]
        assert assistant == {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "Searching first.", "signature": "s"},
                {"type": "text", "text": "Looking.\n"},
                {"type": "tool_use", "id": "toolu_1", "name": "demo__search_issues", "input": {"query": "x"}},
            ],
        }
        assert second["messages"][2]["content"] == [
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": "found: x", "is_error": False}
        ]
        a = agent_view(fake_redis, run_id)
        assert a.result == "Looking.\n\nDone."
        # Both rounds' tokens: 500 in each, as the fake reports.
        assert a.input_tokens == 1000
    finally:
        claude.close()


# --- saved runs -----------------------------------------------------------------


def test_older_saved_agents_read_as_having_made_no_tool_calls() -> None:
    older = {
        "agent_id": "a",
        "responsibility": "r",
        "depends_on": [],
        "nodes": [],
        "status": "completed",
        "result": "x",
        "error": None,
        "input_tokens": 1,
        "output_tokens": 1,
        "tokens_estimated": False,
        "cancelled_input_tokens": None,
        "cancelled_output_tokens": None,
        "kept_from": None,
        "file_fingerprints": None,
        "started_at": None,
        "finished_at": None,
    }
    agent = SavedAgent.model_validate(older)
    assert (agent.tool_calls, agent.server_problems) == ([], [])
