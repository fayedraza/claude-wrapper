"""Story 4.2: revoking an MCP server mid-run cuts off every agent using it,
through Stop's path, and stops its processes. Real FastMCP stdio servers in
a temp folder (`tool_servers.py`), configured in a temp HOME; the fake
Claude client. Never a real server, registry or Claude."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

from brain.claude_model import ResolvedModel
from dynamic_tools import credentials, discovery, processes, revoked
from engine.plan_store import save_plan
from engine.revoke import (
    ENDED_MESSAGE,
    already_message,
    grant_cut_offs,
    grant_server,
    revoke_server,
    stopped_message,
)
from engine.runs import get_run, launch_in_thread, start_run
from engine.saved_runs import save_run
from engine.stop import answer_agent, stop_agent, stop_run
from gateway.main import app

from .conftest import ToolReply, agent, agent_client_factory, blueprint, wait_until
from .test_tools import approve_all
from .tool_servers import DemoServer, all_stopped, scripted, tool_agent

SLOW = ToolReply([("toolu_1", "demo__slow", {"seconds": 60})])


@pytest.fixture(autouse=True)
def _fresh():
    discovery.clear_cache()
    revoked.clear_all()
    yield
    discovery.clear_cache()
    revoked.clear_all()


@pytest.fixture
def started(monkeypatch) -> list[tuple[int, int]]:
    """Every server process started: (pid, process group)."""
    seen: list[tuple[int, int]] = []
    real = processes.remember

    def remember(pid: int, pgid: int):
        seen.append((pid, pgid))
        return real(pid, pgid)

    monkeypatch.setattr(processes, "remember", remember)
    return seen


@pytest.fixture
def demo(tmp_path: Path, project_root: Path) -> DemoServer:
    server = DemoServer(tmp_path / "server")
    server.configure(project_root)
    return server


@pytest.fixture
def api(claude_dir: Path) -> TestClient:
    from gateway.main import get_claude_dir

    app.dependency_overrides[get_claude_dir] = lambda: claude_dir
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_claude_dir, None)


def launch(fake_redis, fake, project_root: Path, *agents) -> str:
    bp = blueprint(list(agents))
    return start_run(
        save_plan(fake_redis, bp),
        approve_all(bp, project_root),
        redis_client=fake_redis,
        project_root=project_root,
        model=ResolvedModel("m", "test"),
        make_client=agent_client_factory(fake),
        checkpointer=InMemorySaver(),
        launch=launch_in_thread,
    )


def view(fake_redis, run_id: str, agent_id: str = "a"):
    return {a.agent_id: a for a in get_run(fake_redis, run_id).agents}[agent_id]


def finished(fake_redis, run_id: str) -> bool:
    return get_run(fake_redis, run_id).finished_at is not None


def group_alive(pgid: int) -> bool:
    import os

    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def none_left(started: list[tuple[int, int]]) -> None:
    """Every server process, and its process group, is gone, and none is
    still recorded."""
    assert started
    assert all_stopped([pid for pid, _ in started], 15)
    wait_until(lambda: not any(group_alive(pgid) for _, pgid in started), 10)
    wait_until(lambda: processes._read() == [], 10)


# --- the run view's Revoke -------------------------------------------------------


def test_one_agent_using_it_is_stopped_and_its_process_is_gone(
    fake_redis, fake_agent_client, project_root, demo, started, api
) -> None:
    scripted(fake_agent_client, "a", [SLOW, "Never."])
    run_id = launch(fake_redis, fake_agent_client, project_root, tool_agent(parent_id=None))
    wait_until(lambda: demo.calls() == ["slow 60.0"], 15)

    response = api.post(f"/api/runs/{run_id}/servers/demo/revoke")

    assert response.status_code == 200
    body = response.json()
    assert (body["revoked"], body["stopped"]) == (True, ["a"])
    assert body["message"] == "Revoked demo. Stopped 1 agent: a."
    a = view(fake_redis, run_id)
    assert (a.status, a.error) == ("cancelled", stopped_message("demo")) == ("cancelled", "Stopped: you revoked demo")
    wait_until(lambda: finished(fake_redis, run_id), 15)
    none_left(started)
    assert len(fake_agent_client.calls) == 1
    (line,) = get_run(fake_redis, run_id).revocations
    assert (line.server, line.scope, line.stopped, line.source) == ("demo", "local", ["a"], "run")
    assert get_run(fake_redis, run_id).status == "cancelled"


def test_two_agents_sharing_it_are_both_stopped_and_dependents_cancelled(
    fake_redis, fake_agent_client, project_root, demo, started
) -> None:
    for agent_id in ("a", "b"):
        scripted(fake_agent_client, agent_id, [SLOW, "Never."])
    fake_agent_client.behaviors["c"] = lambda kwargs: "Never."
    run_id = launch(
        fake_redis,
        fake_agent_client,
        project_root,
        tool_agent("a", parent_id=None),
        tool_agent("b", parent_id=None),
        agent("c", depends_on=["a"], parent_id=None),
    )
    wait_until(lambda: demo.calls() == ["slow 60.0", "slow 60.0"], 20)

    result = revoke_server(fake_redis, run_id, "demo")

    assert (sorted(result.stopped), result.cancelled) == (["a", "b"], ["c"])
    assert view(fake_redis, run_id, "c").error == "Not run because you stopped a."
    wait_until(lambda: finished(fake_redis, run_id), 15)
    none_left(started)
    assert len(started) == 2
    assert fake_agent_client.calls_for("c") == []


def test_an_agent_not_started_yet_runs_without_it_and_nothing_starts_it(
    fake_redis, fake_agent_client, project_root, demo, started
) -> None:
    fake_agent_client.behaviors["x"] = lambda kwargs: (
        "@@question: which?\n" if len(fake_agent_client.calls_for("x")) == 1 else "Done."
    )
    scripted(fake_agent_client, "b", ["Done without it."])
    run_id = launch(
        fake_redis,
        fake_agent_client,
        project_root,
        agent("x", parent_id=None),
        tool_agent("b", depends_on=["x"], parent_id=None),
    )
    wait_until(lambda: view(fake_redis, run_id, "x").status == "waiting_input", 15)

    result = revoke_server(fake_redis, run_id, "demo")

    # No agent was using it yet: nothing stopped, but it's revoked.
    assert (result.revoked, result.stopped) == (True, [])
    assert result.message == "Revoked demo. No agent is using it right now; none will start it."
    answer_agent(fake_redis, run_id, "x", "the first")
    wait_until(lambda: view(fake_redis, run_id, "b").status == "completed", 15)
    b = view(fake_redis, run_id, "b")
    assert "You revoked demo during the run." in b.server_problems
    assert [(u.server, u.reason_kind) for u in b.unavailable_servers] == [("demo", "revoked")]
    assert started == [] and demo.pids() == []
    assert "tools" not in fake_agent_client.calls_for("b")[0]
    # The history and the revoked server are kept in a saved run.
    wait_until(lambda: finished(fake_redis, run_id), 15)
    folder = save_run(fake_redis, run_id, project_root, hide_secrets=False)
    saved = json.loads((project_root / folder / "run.json").read_text())
    assert [(r["server"], r["stopped"]) for r in saved["revocations"]] == [("demo", [])]
    assert {"server": "demo", "scope": "local", "reason_kind": "revoked"} in saved["agents"][1]["unavailable_servers"]


# --- the Permission Manager -------------------------------------------------------


def test_grant_names_its_server() -> None:
    assert grant_server("slack") == "slack"
    assert grant_server("mcp__slack") == "slack"
    assert grant_server("mcp__slack__*") == "slack"
    assert grant_server("mcp__github__create_issue") == "github"
    assert grant_server("  ") is None and grant_server("mcp__") is None


@pytest.mark.parametrize("target", ["mcp__demo__*", "demo"])
def test_revoking_a_grant_cuts_off_every_active_run_using_it(
    fake_redis, fake_agent_client, project_root, demo, started, api, target
) -> None:
    for agent_id in ("a", "b"):
        scripted(fake_agent_client, agent_id, [SLOW, "Never."])
    first = launch(fake_redis, fake_agent_client, project_root, tool_agent("a", parent_id=None))
    second = launch(fake_redis, fake_agent_client, project_root, tool_agent("b", parent_id=None))
    wait_until(lambda: demo.calls() == ["slow 60.0", "slow 60.0"], 20)
    grant = api.post("/api/permission-grants", json={"kind": "mcp", "target": target}).json()

    assert api.get("/api/permission-grants/cut-offs").json() == {"agents": {grant["id"]: 2}, "without": {}}
    response = api.delete(f"/api/permission-grants/{grant['id']}")

    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["id"]) == ("revoked", grant["id"])
    assert sorted((r["run_id"], r["stopped"]) for r in body["cut_off"]) == sorted([(first, ["a"]), (second, ["b"])])
    # The rule is gone from its file.
    assert api.get("/api/permission-grants").json()["grants"] == []
    assert view(fake_redis, first, "a").error == view(fake_redis, second, "b").error == "Stopped: you revoked demo"
    assert get_run(fake_redis, first).revocations[0].source == "grant"
    for run_id in (first, second):
        wait_until(lambda run_id=run_id: finished(fake_redis, run_id), 15)
    none_left(started)
    assert api.get("/api/permission-grants/cut-offs").json() == {"agents": {}, "without": {}}


def test_a_tool_rule_cuts_off_only_its_servers_agents(
    fake_redis, fake_agent_client, project_root, demo, tmp_path, started, api
) -> None:
    other = DemoServer(tmp_path / "other")
    other.configure(project_root, name="other")
    scripted(fake_agent_client, "a", [SLOW, "Never."])
    scripted(fake_agent_client, "b", ["Done."])
    run_id = launch(
        fake_redis,
        fake_agent_client,
        project_root,
        tool_agent("a", parent_id=None),
        tool_agent("b", server="other", parent_id=None),
    )
    wait_until(lambda: demo.calls() == ["slow 60.0"], 15)
    wait_until(lambda: view(fake_redis, run_id, "b").status == "completed", 15)
    grant = api.post("/api/permission-grants", json={"kind": "mcp", "target": "mcp__demo__create_issue"}).json()

    body = api.delete(f"/api/permission-grants/{grant['id']}").json()

    assert [(r["server"], r["stopped"]) for r in body["cut_off"]] == [("demo", ["a"])]
    wait_until(lambda: finished(fake_redis, run_id), 15)
    none_left(started)
    assert view(fake_redis, run_id, "b").status == "completed"


def test_a_grant_never_cuts_off_another_projects_run(
    fake_redis, fake_agent_client, project_root, demo, started, tmp_path
) -> None:
    scripted(fake_agent_client, "a", [SLOW, "Never."])
    run_id = launch(fake_redis, fake_agent_client, project_root, tool_agent(parent_id=None))
    wait_until(lambda: demo.calls() == ["slow 60.0"], 15)

    assert grant_cut_offs(fake_redis, tmp_path / "elsewhere", "demo") == {}
    assert grant_cut_offs(fake_redis, project_root, "other") == {}
    assert grant_cut_offs(fake_redis, project_root, "mcp__demo") == {run_id: (["a"], [])}
    assert view(fake_redis, run_id).status == "executing"
    stop_run(fake_redis, run_id)
    wait_until(lambda: finished(fake_redis, run_id), 15)


def test_revoking_a_grant_with_no_run_going_only_removes_the_rule(api) -> None:
    grant = api.post("/api/permission-grants", json={"kind": "mcp", "target": "slack"}).json()

    body = api.delete(f"/api/permission-grants/{grant['id']}").json()

    assert body == {"status": "revoked", "id": grant["id"], "cut_off": []}


# --- idempotence and races ----------------------------------------------------------


def test_revoking_twice_or_after_the_run_is_a_no_op(fake_redis, fake_agent_client, project_root, demo, started) -> None:
    scripted(fake_agent_client, "a", [SLOW, "Never."])
    run_id = launch(fake_redis, fake_agent_client, project_root, tool_agent(parent_id=None))
    wait_until(lambda: demo.calls() == ["slow 60.0"], 15)

    assert revoke_server(fake_redis, run_id, "demo").revoked
    again = revoke_server(fake_redis, run_id, "demo")

    assert (again.revoked, again.message) == (False, already_message("demo"))
    wait_until(lambda: finished(fake_redis, run_id), 15)
    none_left(started)
    ended = revoke_server(fake_redis, run_id, "demo")
    assert (ended.revoked, ended.message) == (False, ENDED_MESSAGE)
    assert len(get_run(fake_redis, run_id).revocations) == 1
    unknown = revoke_server(fake_redis, run_id, "nothing")
    assert (unknown.revoked, unknown.message) == (False, "No agent in this run was approved to use nothing.")


def test_an_unknown_run_is_not_found(api) -> None:
    response = api.post("/api/runs/nope/servers/demo/revoke")
    assert response.status_code == 404


@pytest.mark.parametrize("first", ["stop", "revoke"])
def test_revoke_and_stop_at_once_one_wins_cleanly(
    fake_redis, fake_agent_client, project_root, demo, started, first
) -> None:
    scripted(fake_agent_client, "a", [SLOW, "Never."])
    run_id = launch(fake_redis, fake_agent_client, project_root, tool_agent(parent_id=None))
    wait_until(lambda: demo.calls() == ["slow 60.0"], 15)
    gate = threading.Barrier(2)
    errors: list[BaseException] = []

    def do(what: str) -> None:
        gate.wait()
        try:
            if what == "stop":
                stop_agent(fake_redis, run_id, "a")
            else:
                revoke_server(fake_redis, run_id, "demo")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    order = ["stop", "revoke"] if first == "stop" else ["revoke", "stop"]
    threads = [threading.Thread(target=do, args=(what,)) for what in order]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)

    assert errors == []
    a = view(fake_redis, run_id)
    assert a.status == "cancelled" and a.error in ("Stopped by you", "Stopped: you revoked demo")
    # One stop only: the pause history and the tokens are recorded once.
    (line,) = get_run(fake_redis, run_id).revocations
    assert line.stopped == (["a"] if a.error.startswith("Stopped: you revoked") else [])
    wait_until(lambda: finished(fake_redis, run_id), 15)
    none_left(started)


# --- sign-ins and custom servers -------------------------------------------------------


def test_an_agent_waiting_on_its_sign_in_is_stopped_and_the_sign_in_cancelled(
    fake_redis, fake_agent_client, project_root, monkeypatch, tmp_path
) -> None:
    from dynamic_tools import oauth, registry
    from tests.dynamic_tools.test_remote import _free_port

    from .oauth_server import FakeCompany
    from .test_sign_in import NAME, listed, uses, wait_for_link

    monkeypatch.setenv(registry.TEST_LOCAL_URLS_ENV, "1")
    notion = FakeCompany(tmp_path / "company", _free_port(), dcr=True)
    try:
        run_id = launch(fake_redis, fake_agent_client, project_root, uses(listed(notion.url, "oauth", "Notion")))
        wait_for_link(fake_redis, run_id)

        result = revoke_server(fake_redis, run_id, NAME)

        assert result.stopped == ["a"]
        assert view(fake_redis, run_id).error == f"Stopped: you revoked {NAME}"
        with oauth._lock:
            assert not any(rid == run_id for rid, _ in oauth._sign_ins)
        assert credentials.get(run_id, (NAME, "run")) is None
        wait_until(lambda: finished(fake_redis, run_id), 15)
        assert fake_agent_client.calls == []
    finally:
        notion.stop()


def test_a_custom_server_is_cut_off_and_its_key_dropped(
    fake_redis, fake_agent_client, project_root, monkeypatch, started
) -> None:
    from dynamic_tools import registry
    from engine.stop import give_setup

    from ..dynamic_tools.test_custom_template import FakeApi
    from .test_custom_servers import NAME, PREFIX, custom_agent

    monkeypatch.setenv(registry.TEST_LOCAL_URLS_ENV, "1")
    fake_api = FakeApi()
    try:
        scripted(fake_agent_client, "a", [ToolReply([("t1", f"{PREFIX}slow", {})]), "Never."])
        run_id = launch(fake_redis, fake_agent_client, project_root, custom_agent(fake_api))
        wait_until(lambda: view(fake_redis, run_id).setup is not None, 15)
        give_setup(fake_redis, run_id, "a", NAME, "run", {"CUSTOM_API_KEY": "SENTINEL-revoked-key-42"})
        wait_until(lambda: any(r["target"] == "/v1/slow" for r in fake_api.requests), 30)

        result = revoke_server(fake_redis, run_id, NAME)

        assert result.stopped == ["a"]
        assert credentials.get(run_id, (NAME, "run")) is None
        wait_until(lambda: finished(fake_redis, run_id), 15)
        none_left(started)
    finally:
        fake_api.close()
