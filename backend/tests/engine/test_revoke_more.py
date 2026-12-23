"""Story 4.2 review: revoke edge cases. Most runs here are staged in the
mirror with a registered control and no threads (statuses written by the
test), so which agents are stopped is checked exactly; the rest run real
FastMCP stdio servers in a temp folder. Never a real server, registry,
DNS or Claude."""

from __future__ import annotations

import json
import sys
import threading
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from brain.meta_planner.models import AgentSpec
from dynamic_tools import credentials, discovery, keep, processes, registry, revoked
from dynamic_tools.models import InstallSpec, ServerSummary, ServerTool
from dynamic_tools.runtime import approved_servers
from engine import revoke as revoke_module
from engine.dispatch import setup_for, setup_needed
from engine.errors import StoreUnavailableError
from engine.mirror import Mirror
from engine.revoke import revoke_server
from engine.runs import get_run
from engine.stop import RunControl, register, run_lock, unregister
from gateway.main import app

from .conftest import ToolReply, agent, blueprint, node, wait_until
from .test_revoke import finished, launch, none_left, view
from .tool_servers import DemoServer, scripted, tool_agent

SLOW = ToolReply([("toolu_1", "demo__slow", {"seconds": 60})])


@pytest.fixture(autouse=True)
def _fresh():
    discovery.clear_cache()
    revoked.clear_all()
    staged_runs.clear()
    yield
    for run_id in staged_runs:
        unregister(run_id)
    discovery.clear_cache()
    revoked.clear_all()


@pytest.fixture
def started(monkeypatch) -> list[tuple[int, int]]:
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


# --- staged runs ----------------------------------------------------------------

staged_runs: list[str] = []


def summary(name: str = "demo", scope: str = "local", **extra) -> ServerSummary:
    return ServerSummary(name=name, scope=scope, tools=[ServerTool(name="search")], **extra)


def using(agent_id: str, *servers: ServerSummary, depends_on=()) -> AgentSpec:
    nodes = [node(f"n{i}", source="mcp", source_ref=s.name, mcp_server=s) for i, s in enumerate(servers)]
    return agent(agent_id, parent_id=None, depends_on=depends_on, nodes=nodes)


def staged(fake_redis, project_root: Path, agents: list[AgentSpec], statuses: dict[str, dict]) -> str:
    """A run registered here, as `start_run` registers it, with no thread:
    each agent's status as given (absent: not started)."""
    bp = blueprint(agents)
    run_id = uuid.uuid4().hex
    control = RunControl(
        [a.node_id for a in bp.agents],
        project_root=project_root.resolve(),
        servers={a.node_id: {(s.name, s.scope) for s in approved_servers(a)} for a in bp.agents},
    )
    register(run_id, control)
    staged_runs.append(run_id)
    mirror = Mirror(fake_redis)
    mirror.provision_run(run_id, "plan", bp, "m", project_root=str(project_root.resolve()))
    for agent_id, fields in statuses.items():
        mirror.transition(run_id, agent_id, **fields)
    return run_id


def status(fake_redis, run_id: str) -> dict[str, tuple[str | None, str | None]]:
    return {a.agent_id: (a.status, a.error) for a in get_run(fake_redis, run_id).agents}


EXECUTING = {"status": "executing"}
STOPPED = ("cancelled", "Stopped: you revoked demo")


def test_the_server_is_marked_before_the_run_is_read(fake_redis, project_root, monkeypatch) -> None:
    run_id = staged(fake_redis, project_root, [using("a", summary())], {"a": EXECUTING})
    seen: list[bool] = []
    real = Mirror.read_run

    def read(self, rid):
        seen.append(revoked.is_revoked(rid, ("demo", "local")))
        return real(self, rid)

    monkeypatch.setattr(Mirror, "read_run", read)

    revoke_server(fake_redis, run_id, "demo")

    # Every read of the run, the first included, sees it revoked already.
    assert seen and all(seen)


def test_an_agent_that_starts_between_the_check_and_the_read_is_stopped(fake_redis, project_root, monkeypatch) -> None:
    run_id = staged(fake_redis, project_root, [using("a", summary())], {})
    real = Mirror.read_run

    def read(self, rid):
        # It starts just after the server was marked.
        if Mirror(fake_redis).read_node(rid, "a").get("status") is None:
            Mirror(fake_redis).transition(rid, "a", status="executing")
        return real(self, rid)

    monkeypatch.setattr(Mirror, "read_run", read)

    result = revoke_server(fake_redis, run_id, "demo")

    assert result.stopped == ["a"]
    assert status(fake_redis, run_id)["a"] == STOPPED


def test_who_is_stopped_and_who_goes_on_without_it(fake_redis, project_root) -> None:
    other = summary("other", "run", origin="registry")
    setup_other = setup_for("r", other, None).model_dump_json()
    setup_demo = setup_for("r", summary(), None).model_dump_json()
    run_id = staged(
        fake_redis,
        project_root,
        [
            using("run", summary()),
            using("ask", summary()),
            using("trouble", summary()),
            using("other-setup", summary(), other),
            using("own-setup", summary()),
            using("later", summary()),
            using("failed-start", summary()),
            using("after", depends_on=["run"]),
        ],
        {
            "run": EXECUTING,
            "ask": {"status": "waiting_input", "question": "which?"},
            "trouble": {"status": "trouble", "trouble_reason": "two candidates"},
            "other-setup": {"status": "waiting_input", "setup": setup_other},
            "own-setup": {"status": "waiting_input", "setup": setup_demo},
            "failed-start": {
                "status": "executing",
                "unavailable_servers": json.dumps([{"server": "demo", "scope": "local", "reason_kind": "failed_to_start"}]),
            },
        },
    )

    result = revoke_server(fake_redis, run_id, "demo")

    assert sorted(result.stopped) == ["ask", "own-setup", "run"]
    assert result.cancelled == ["after"]
    shown = status(fake_redis, run_id)
    assert shown["run"] == shown["ask"] == shown["own-setup"] == STOPPED
    assert shown["after"] == ("cancelled", "Not run because you stopped run.")
    # Developer decision: these hold no process now, and go on without it.
    assert shown["trouble"][0] == "trouble"
    assert shown["other-setup"][0] == "waiting_input"
    assert shown["failed-start"][0] == "executing"
    assert shown["later"] == (None, None)
    assert revoked.is_revoked(run_id, ("demo", "local"))


def test_each_scope_records_only_its_own_agents(fake_redis, project_root) -> None:
    run_id = staged(
        fake_redis,
        project_root,
        [using("a", summary(scope="local")), using("b", summary(scope="user"))],
        {"a": EXECUTING, "b": EXECUTING},
    )

    result = revoke_server(fake_redis, run_id, "demo")

    assert sorted(result.stopped) == ["a", "b"]
    lines = {(r.scope, tuple(r.stopped)) for r in get_run(fake_redis, run_id).revocations}
    assert lines == {("local", ("a",)), ("user", ("b",))}


def test_a_scope_in_the_request_revokes_only_that_one(fake_redis, project_root, api) -> None:
    run_id = staged(
        fake_redis,
        project_root,
        [using("a", summary(scope="local")), using("b", summary(scope="project"))],
        {"a": EXECUTING, "b": EXECUTING},
    )

    body = api.post(f"/api/runs/{run_id}/servers/demo/revoke", json={"scope": "project"}).json()

    assert body["stopped"] == ["b"]
    assert status(fake_redis, run_id)["a"] == ("executing", None)
    assert not revoked.is_revoked(run_id, ("demo", "local"))
    assert api.post(f"/api/runs/{run_id}/servers/demo/revoke", json={"scope": "user"}).json()["revoked"] is False


def test_nothing_left_using_it_says_so(fake_redis, project_root) -> None:
    run_id = staged(fake_redis, project_root, [using("a", summary())], {"a": {"status": "completed"}})
    assert revoke_server(fake_redis, run_id, "demo").message == (
        "Revoked demo. No agent is using it right now; none will start it."
    )


# --- saving fails ---------------------------------------------------------------


def test_a_history_line_that_fails_is_retried_then_saved_with_the_next_revoke(
    fake_redis, project_root, monkeypatch
) -> None:
    monkeypatch.setattr(revoke_module, "HISTORY_BACKOFF", ())
    run_id = staged(fake_redis, project_root, [using("a", summary())], {"a": EXECUTING})
    real = Mirror.add_revocation
    calls: list[int] = []

    def flaky(self, rid, line):
        calls.append(1)
        if len(calls) == 1:
            raise StoreUnavailableError("down")
        return real(self, rid, line)

    monkeypatch.setattr(Mirror, "add_revocation", flaky)

    first = revoke_server(fake_redis, run_id, "demo")
    assert first.history_error and first.stopped == ["a"]
    assert get_run(fake_redis, run_id).revocations == []

    again = revoke_server(fake_redis, run_id, "demo")

    assert again.revoked and again.history_error is None
    assert len(get_run(fake_redis, run_id).revocations) == 1
    assert revoke_server(fake_redis, run_id, "demo").message == "demo was already revoked in this run."


def test_a_retry_while_agents_still_use_it_stops_them_again(fake_redis, project_root) -> None:
    run_id = staged(fake_redis, project_root, [using("a", summary())], {"a": EXECUTING})
    # An earlier revoke marked it, but its stop wasn't saved.
    revoked.revoke(run_id, ("demo", "local"))

    result = revoke_server(fake_redis, run_id, "demo")

    assert result.revoked and result.stopped == ["a"]
    assert status(fake_redis, run_id)["a"] == STOPPED


def test_a_stop_that_cant_be_saved_still_ends_the_agent_and_its_process(
    fake_redis, fake_agent_client, project_root, demo, started, monkeypatch
) -> None:
    scripted(fake_agent_client, "a", [SLOW, "Never."])
    run_id = launch(fake_redis, fake_agent_client, project_root, tool_agent(parent_id=None))
    wait_until(lambda: demo.calls() == ["slow 60.0"], 15)
    real = Mirror.transitions
    failed: list[bool] = []

    def once(self, *args, **kwargs):
        if not failed:
            failed.append(revoked.is_revoked(run_id, ("demo", "local")))
            raise StoreUnavailableError("Run storage (Redis) is not reachable.")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Mirror, "transitions", once)

    with pytest.raises(StoreUnavailableError):
        revoke_server(fake_redis, run_id, "demo")

    # Signalled in memory: its call ends, and its own write saves why.
    wait_until(lambda: finished(fake_redis, run_id), 15)
    none_left(started)
    assert view(fake_redis, run_id).error == "Stopped: you revoked demo"
    # It was revoked before the failed save, and stayed so.
    assert failed == [True]


def test_revoking_a_grant_while_redis_is_down_still_cuts_off_and_reports(
    fake_redis, fake_agent_client, project_root, demo, started, api
) -> None:
    scripted(fake_agent_client, "a", [SLOW, "Never."])
    run_id = launch(fake_redis, fake_agent_client, project_root, tool_agent(parent_id=None))
    wait_until(lambda: demo.calls() == ["slow 60.0"], 15)
    grant = api.post("/api/permission-grants", json={"kind": "mcp", "target": "demo"}).json()

    fake_redis.down = True
    try:
        response = api.delete(f"/api/permission-grants/{grant['id']}")
        assert revoked.is_revoked(run_id, ("demo", "local"))
    finally:
        fake_redis.down = False

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "revoked" and run_id in body["cut_off_error"]
    assert api.get("/api/permission-grants").json()["grants"] == []
    wait_until(lambda: finished(fake_redis, run_id), 20)
    none_left(started)


# --- grants ----------------------------------------------------------------------


def grant(api, target: str, scope: str = "local") -> str:
    return api.post("/api/permission-grants", json={"kind": "mcp", "target": target, "scope": scope}).json()["id"]


def test_a_server_still_granted_elsewhere_is_not_cut_off(fake_redis, project_root, api) -> None:
    run_id = staged(fake_redis, project_root, [using("a", summary())], {"a": EXECUTING})
    local, team = grant(api, "demo"), grant(api, "demo", "team")
    tool_rule, wildcard = grant(api, "mcp__demo__create_issue"), grant(api, "mcp__demo__*")

    assert api.get("/api/permission-grants/cut-offs").json() == {"agents": {}, "without": {}}
    for grant_id in (local, team, tool_rule):
        body = api.delete(f"/api/permission-grants/{grant_id}").json()
        assert body["cut_off"] == [] and body["still_granted"] is True
    assert status(fake_redis, run_id)["a"] == ("executing", None)

    assert api.get("/api/permission-grants/cut-offs").json() == {"agents": {wildcard: 1}, "without": {}}
    body = api.delete(f"/api/permission-grants/{wildcard}").json()

    assert [r["stopped"] for r in body["cut_off"]] == [["a"]]
    assert status(fake_redis, run_id)["a"] == STOPPED


def test_changing_a_grants_target_cuts_off_the_server_it_no_longer_names(fake_redis, project_root, api) -> None:
    run_id = staged(fake_redis, project_root, [using("a", summary())], {"a": EXECUTING})
    grant_id = grant(api, "demo")

    moved = api.patch(f"/api/permission-grants/{grant_id}", json={"scope": "team"}).json()
    assert "cut_off" not in moved and status(fake_redis, run_id)["a"] == ("executing", None)

    body = api.patch(f"/api/permission-grants/{grant_id}", json={"target": "other"}).json()

    assert body["target"] == "other" and [r["stopped"] for r in body["cut_off"]] == [["a"]]
    assert status(fake_redis, run_id)["a"] == STOPPED


def test_the_count_is_who_would_be_stopped_and_who_would_go_on_without_it(fake_redis, project_root, api) -> None:
    staged(
        fake_redis,
        project_root,
        [using("a", summary()), using("b", summary()), using("c", summary())],
        {"a": EXECUTING, "b": {"status": "trouble", "trouble_reason": "x"}},
    )
    grant_id = grant(api, "mcp__demo")

    assert api.get("/api/permission-grants/cut-offs").json() == {"agents": {grant_id: 1}, "without": {grant_id: 2}}


def test_a_project_server_of_the_same_name_is_never_cut_off_by_a_grant(
    fake_redis, fake_agent_client, project_root, tmp_path, started, api
) -> None:
    project = DemoServer(tmp_path / "project-server")
    (project_root / ".mcp.json").write_text(json.dumps({"mcpServers": {"demo": project.entry()}}))
    (project_root / ".claude" / "settings.json").write_text(json.dumps({"enableAllProjectMcpServers": True}))
    scripted(fake_agent_client, "a", [SLOW, "Never."])
    run_id = launch(fake_redis, fake_agent_client, project_root, tool_agent(scope="project", parent_id=None))
    wait_until(lambda: project.calls() == ["slow 60.0"], 15)
    grant_id = grant(api, "demo")

    body = api.delete(f"/api/permission-grants/{grant_id}").json()

    assert body["cut_off"] == []
    assert view(fake_redis, run_id).status == "executing"
    assert not revoked.is_revoked(run_id, ("demo", "project"))
    # It can still be revoked from the run view.
    assert api.post(f"/api/runs/{run_id}/servers/demo/revoke", json={"scope": "project"}).json()["stopped"] == ["a"]
    wait_until(lambda: finished(fake_redis, run_id), 15)
    none_left(started)


# --- only this app may revoke ------------------------------------------------------


@pytest.mark.parametrize(
    ("base_url", "headers", "code"),
    [
        ("http://localhost:8000", {"origin": "https://evil.example", "content-type": "application/json"}, 403),
        ("http://evil.example:8000", {"content-type": "application/json"}, 403),
        ("http://localhost:8000", {"content-type": "text/plain"}, 415),
        ("http://localhost:8000", {"content-type": "application/x-www-form-urlencoded"}, 415),
    ],
)
def test_state_changing_requests_only_come_from_this_app(
    fake_redis, project_root, claude_dir, base_url, headers, code
) -> None:
    from gateway.main import get_claude_dir

    run_id = staged(fake_redis, project_root, [using("a", summary())], {"a": EXECUTING})
    app.dependency_overrides[get_claude_dir] = lambda: claude_dir
    try:
        client = TestClient(app, base_url=base_url)
        for method, path in [
            ("POST", f"/api/runs/{run_id}/servers/demo/revoke"),
            ("POST", f"/api/runs/{run_id}/stop"),
            ("POST", f"/api/runs/{run_id}/agents/a/stop"),
            ("POST", f"/api/runs/{run_id}/agents/a/cancel"),
            ("POST", f"/api/runs/{run_id}/agents/a/push"),
            ("POST", f"/api/runs/{run_id}/agents/a/answer"),
            ("POST", f"/api/runs/{run_id}/agents/a/setup"),
            ("POST", f"/api/runs/{run_id}/agents/a/stop-waiting"),
            ("POST", f"/api/runs/{run_id}/keep-offers/demo/keep"),
            ("POST", f"/api/runs/{run_id}/keep-offers/demo/dismiss"),
            ("DELETE", "/api/permission-grants/any"),
            ("PATCH", "/api/permission-grants/any"),
            ("POST", "/api/permission-grants"),
        ]:
            response = client.request(method, path, content=b"{}", headers=headers)
            assert response.status_code == code, (method, path, response.text)
    finally:
        app.dependency_overrides.pop(get_claude_dir, None)
    assert status(fake_redis, run_id)["a"] == ("executing", None)


# --- locks, setup, keep and credentials ----------------------------------------------


def test_a_runs_lock_is_its_own_while_it_runs_and_its_revokes_go_with_it(fake_redis, project_root) -> None:
    run_id = staged(fake_redis, project_root, [using("a", summary())], {})
    assert run_lock(run_id) is run_lock(run_id)
    assert run_lock("not-running") is run_lock("also-not-running")
    revoked.revoke(run_id, ("demo", "local"))

    unregister(run_id)

    assert not revoked.is_revoked(run_id, ("demo", "local"))
    assert revoke_server(fake_redis, run_id, "demo").message == "This run has ended, so nothing was cut off."


def test_an_unstarted_agent_never_waits_on_a_revoked_servers_setup() -> None:
    found = summary("found", "run", origin="registry", setup_needs=[{"name": "KEY", "description": "k"}])
    spec = using("a", found)
    credentials.open_run("r1")
    try:
        assert setup_needed("r1", spec) is not None
        revoked.revoke("r1", ("found", "run"))
        assert setup_needed("r1", spec) is None
    finally:
        credentials.clear("r1")


def test_a_revoked_server_is_never_offered_to_keep_and_its_values_go(fake_redis, project_root) -> None:
    found = summary(
        "found",
        "run",
        origin="registry",
        install=InstallSpec(registry_name="found", version="1", package_type="npm", identifier="f", package_version="1"),
    )
    run_id = staged(fake_redis, project_root, [using("a", found)], {"a": EXECUTING})
    credentials.give(run_id, ("found", "run"), {"KEY": "SENTINEL-keep-42"})
    credentials.mark_started(run_id, ("found", "run"))
    Mirror(fake_redis).transition(run_id, "a", status="completed")
    Mirror(fake_redis).write_run(run_id, status="completed")
    assert [c.summary.name for c in keep._candidates(get_run(fake_redis, run_id))] == ["found"]

    credentials.revoke(run_id, ("found", "run"))
    Mirror(fake_redis).add_revocation(
        run_id, revoke_module.ServerRevocation(server="found", scope="run", at="2026-12-23T10:00:00Z")
    )

    assert credentials.started(run_id) == set()
    assert credentials.get(run_id, ("found", "run")) is None
    assert keep._candidates(get_run(fake_redis, run_id)) == []


def test_revoke_and_stop_at_once_undo_once(fake_redis, project_root, monkeypatch) -> None:
    run_id = staged(fake_redis, project_root, [using("a", summary())], {"a": EXECUTING})
    real = Mirror.transitions
    cancelled: list[str] = []

    def count(self, rid, changes, **kwargs):
        written = real(self, rid, changes, **kwargs)
        cancelled.extend(a for a in written if changes[a].get("status") == "cancelled")
        return written

    monkeypatch.setattr(Mirror, "transitions", count)
    from engine.stop import stop_agent

    gate = threading.Barrier(2)
    threads = [
        threading.Thread(target=lambda: (gate.wait(), stop_agent(fake_redis, run_id, "a"))),
        threading.Thread(target=lambda: (gate.wait(), revoke_server(fake_redis, run_id, "demo"))),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    # Saved once: one cancelled write, one closed pause list, one end.
    assert cancelled == ["a"]
    node = Mirror(fake_redis).read_node(run_id, "a")
    assert node["status"] == "cancelled" and json.loads(node.get("pauses") or "[]") == []


# --- a found server -------------------------------------------------------------------

_FOUND = '''\
import os, sys, time
from fastmcp import FastMCP
log = sys.argv[1]
with open(log, "a") as f:
    f.write(f"{os.getpid()}\\n")
mcp = FastMCP("found")


@mcp.tool
def slow() -> str:
    """Takes a while."""
    with open(log + ".calls", "a") as f:
        f.write("slow\\n")
    time.sleep(60)
    return "slept"


mcp.run(show_banner=False)
'''


def test_an_official_found_stdio_server_is_cut_off(
    fake_redis, fake_agent_client, project_root, tmp_path, started, monkeypatch
) -> None:
    script, log = tmp_path / "found.py", tmp_path / "found.log"
    script.write_text(_FOUND, encoding="utf-8")
    monkeypatch.setenv(registry.TEST_COMMAND_ENV, json.dumps([sys.executable, str(script), str(log)]))
    name = "io.github.example/found"
    found = ServerSummary(
        name=name,
        scope="run",
        origin="registry",
        official="example.com",
        install=InstallSpec(registry_name=name, version="1.0.0", package_type="npm", identifier="found", package_version="1.0.0"),
    )
    from dynamic_tools.runtime import tool_prefix

    scripted(fake_agent_client, "a", [ToolReply([("t1", f"{tool_prefix(name)}slow", {})]), "Never."])
    run_id = launch(fake_redis, fake_agent_client, project_root, using("a", found))
    calls = Path(f"{log}.calls")
    wait_until(lambda: calls.exists() and calls.read_text() == "slow\n", 30)

    result = revoke_server(fake_redis, run_id, name)

    assert result.stopped == ["a"]
    wait_until(lambda: finished(fake_redis, run_id), 15)
    none_left(started)
