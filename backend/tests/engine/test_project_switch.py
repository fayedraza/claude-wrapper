"""Story 1.5a: a run keeps the project it started in. Switching projects
never moves a run in progress, and its resume, save and file-change checks
use its own project, never the current one."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

from brain.meta_planner.models import AgentSpec, DagBlueprint
from engine.agent_call import fingerprint
from engine.mirror import Mirror
from engine.plan_store import load_plan_project, save_plan
from engine.runs import get_run
from gateway.main import (
    app,
    get_agent_client,
    get_anthropic_client,
    get_checkpointer,
    get_run_launcher,
)

from .conftest import agent, agent_client_factory, blueprint, node

DECISIONS = [{"agent_id": "worker-a", "node_id": "f", "approved": True}]


@pytest.fixture(autouse=True)
def _no_env_override(monkeypatch) -> None:
    monkeypatch.delenv("CLAUDE_WRAPPER_CLAUDE_DIR", raising=False)


@pytest.fixture
def two_projects(tmp_path: Path) -> tuple[Path, Path]:
    a, b = tmp_path / "project-a", tmp_path / "project-b"
    for root in (a, b):
        (root / ".claude").mkdir(parents=True)
        (root / "a.py").write_text(f"in {root.name}")
    return a, b


@pytest.fixture
def deferred() -> list:
    """Runs' dispatch, held until the test lets it go."""
    return []


@pytest.fixture
def api(fake_agent_client, deferred):
    app.dependency_overrides[get_checkpointer] = lambda: InMemorySaver()
    app.dependency_overrides[get_run_launcher] = lambda: deferred.append
    app.dependency_overrides[get_agent_client] = lambda: agent_client_factory(fake_agent_client)
    try:
        yield TestClient(app)
    finally:
        for dep in (get_checkpointer, get_run_launcher, get_agent_client, get_anthropic_client):
            app.dependency_overrides.pop(dep, None)


def _choose(api: TestClient, root: Path) -> None:
    assert api.put("/api/projects/current", json={"path": str(root)}).status_code == 200


def _plan() -> DagBlueprint:
    return blueprint(
        [
            agent("worker-a", parent_id=None, nodes=[node("f", source="codebase_file", source_ref="a.py")]),
            agent("worker-b", depends_on=["worker-a"]),
        ]
    )


def test_decompose_stores_the_project_with_the_plan(api, fake_redis, two_projects) -> None:
    a, _ = two_projects
    _choose(api, a)

    class _Planner:
        class messages:  # noqa: N801
            @staticmethod
            def parse(**kwargs):
                plan = DagBlueprint(intent="x", agents=[AgentSpec(node_id="main", parent_id=None, responsibility="Do")])
                return type("R", (), {"parsed_output": plan})()

    app.dependency_overrides[get_anthropic_client] = lambda: _Planner()
    plan_id = api.post("/api/meta-planner/decompose", json={"intent": "x"}).json()["plan_id"]

    assert load_plan_project(fake_redis, plan_id) == a


def test_switching_mid_run_leaves_the_run_in_its_project(api, fake_redis, fake_agent_client, two_projects, deferred) -> None:
    a, b = two_projects
    _choose(api, a)
    plan_id = save_plan(fake_redis, _plan(), project_root=a)
    run_id = api.post("/api/runs", json={"plan_id": plan_id, "decisions": DECISIONS}).json()["run_id"]

    _choose(api, b)
    (dispatch,) = deferred
    dispatch()

    run = get_run(fake_redis, run_id)
    assert run.status == "completed"
    assert run.project_root == str(a)
    # The agent read A's file, not B's.
    assert "in project-a" in json.dumps(fake_agent_client.calls)
    assert "in project-b" not in json.dumps(fake_agent_client.calls)

    # The list shows the current project's runs only.
    assert api.get("/api/runs").json()["runs"] == []
    _choose(api, a)
    assert [r["run_id"] for r in api.get("/api/runs").json()["runs"]] == [run_id]


def test_a_plan_made_in_one_project_starts_there(api, fake_redis, two_projects, deferred) -> None:
    a, b = two_projects
    plan_id = save_plan(fake_redis, _plan(), project_root=a)
    _choose(api, b)

    run_id = api.post("/api/runs", json={"plan_id": plan_id, "decisions": DECISIONS}).json()["run_id"]

    assert get_run(fake_redis, run_id).project_root == str(a)


def _failed_run_in(fake_redis, root: Path, run_id: str = "e" * 32) -> str:
    plan = _plan()
    mirror = Mirror(fake_redis)
    mirror.provision_run(run_id, "p", plan, "claude-x", plan=plan, project_root=str(root))
    mirror.write_node(
        run_id, "worker-a", status="completed", result="ok",
        file_fingerprints=json.dumps({"a.py": fingerprint(root, "a.py")}),
    )
    mirror.write_node(run_id, "worker-b", status="failed", error="broke")
    mirror.write_run(run_id, status="failed", finished_at="2026-12-15T12:02:00Z")
    return run_id


def test_resume_and_save_use_the_runs_project(api, fake_redis, two_projects) -> None:
    a, b = two_projects
    run_id = _failed_run_in(fake_redis, a)
    _choose(api, b)
    (b / "a.py").write_text("changed in b only")

    # A's file is unchanged, whatever B holds.
    preview = api.get(f"/api/runs/{run_id}/resume").json()
    assert preview["agents"][0]["changed_files"] == []
    (a / "a.py").write_text("changed in a")
    assert api.get(f"/api/runs/{run_id}/resume").json()["agents"][0]["changed_files"] == ["a.py"]

    plan_id = api.post(f"/api/runs/{run_id}/resume", json={}).json()["plan_id"]
    assert load_plan_project(fake_redis, plan_id) == a

    saved = api.post(f"/api/runs/{run_id}/save", json={})
    assert saved.status_code == 200, saved.json()
    assert (a / "claude-wrapper-output" / "index.md").exists()
    assert not (b / "claude-wrapper-output").exists()


def test_runs_from_before_show_in_every_project(api, fake_redis, two_projects) -> None:
    a, b = two_projects
    plan = _plan()
    Mirror(fake_redis).provision_run("o" * 32, "p", plan, "claude-x", plan=plan)
    for root in (a, b):
        _choose(api, root)
        assert [r["run_id"] for r in api.get("/api/runs").json()["runs"]] == ["o" * 32]


def test_a_stored_run_opens_without_a_project(api, fake_redis, two_projects) -> None:
    run_id = _failed_run_in(fake_redis, two_projects[0])
    assert api.get(f"/api/runs/{run_id}").status_code == 200


# --- review follow-ups --------------------------------------------------------


def _set_model(root: Path, model: str) -> None:
    (root / ".claude" / "settings.json").write_text(json.dumps({"model": model}))


def test_a_plan_runs_with_its_own_projects_model(api, fake_redis, two_projects, deferred, monkeypatch) -> None:
    import gateway.main as gateway_main

    a, b = two_projects
    _set_model(a, "claude-haiku-4-5")
    _set_model(b, "claude-sonnet-4-5")
    plan_id = save_plan(fake_redis, _plan(), project_root=a)
    _choose(api, b)

    run_id = api.post("/api/runs", json={"plan_id": plan_id, "decisions": DECISIONS}).json()["run_id"]
    assert get_run(fake_redis, run_id).model == "claude-haiku-4-5"

    # Resuming a run in A while B is current plans with A's model.
    failed = _failed_run_in(fake_redis, a)
    seen: list[str] = []
    real = gateway_main.plan_resume
    monkeypatch.setattr(
        gateway_main, "plan_resume", lambda client, run_id, rerun, root, model: seen.append(model) or real(client, run_id, rerun, root, model)
    )
    assert api.post(f"/api/runs/{failed}/resume", json={}).status_code == 200
    assert seen == ["claude-haiku-4-5"]


def test_the_checklist_uses_the_plans_projects_grants(api, fake_redis, two_projects) -> None:
    from brain.settings_router.grants import add_grant

    a, b = two_projects
    add_grant(a / ".claude", "file", "a.py")
    plan_id = save_plan(fake_redis, _plan(), project_root=a)
    _choose(api, b)

    (group,) = [g for g in api.post("/api/preflight/checklist", json={"plan_id": plan_id}).json()["agents"] if g["items"]]
    assert group["items"][0]["saved_grant"] is True

    # And the other way round: B's grants don't count for A's plan.
    plan_b = save_plan(fake_redis, _plan(), project_root=b)
    (group,) = [g for g in api.post("/api/preflight/checklist", json={"plan_id": plan_b}).json()["agents"] if g["items"]]
    assert group["items"][0]["saved_grant"] is False


def test_a_plan_whose_folder_is_gone_is_refused(api, fake_redis, two_projects) -> None:
    import shutil

    a, b = two_projects
    plan_id = save_plan(fake_redis, _plan(), project_root=a)
    _choose(api, b)
    shutil.rmtree(a)

    for response in (
        api.post("/api/preflight/checklist", json={"plan_id": plan_id}),
        api.post("/api/runs", json={"plan_id": plan_id, "decisions": DECISIONS}),
    ):
        assert response.status_code == 400
        assert response.json()["error_code"] == "project.invalid_folder"
        assert "plan's project folder is gone" in response.json()["message"]


def test_legacy_runs_open_but_cannot_be_resumed_or_saved(api, fake_redis, two_projects) -> None:
    _choose(api, two_projects[1])
    plan = _plan()
    legacy = "f" * 32
    Mirror(fake_redis).provision_run(legacy, "p", plan, "m", plan=plan)
    Mirror(fake_redis).write_node(legacy, "worker-a", status="failed", error="x")
    Mirror(fake_redis).write_run(legacy, status="failed", finished_at="2026-12-15T12:02:00Z")

    opened = api.get(f"/api/runs/{legacy}")
    assert opened.status_code == 200
    assert opened.json()["project_root"] is None
    for response in (
        api.get(f"/api/runs/{legacy}/resume"),
        api.post(f"/api/runs/{legacy}/resume", json={}),
        api.get(f"/api/runs/{legacy}/save"),
        api.post(f"/api/runs/{legacy}/save", json={}),
    ):
        assert response.status_code == 409
        assert response.json() == {
            "error_code": "runs.project_unknown",
            "message": "This run is from before projects were recorded, so it can't be resumed or saved.",
            "node_id": None,
        }
    assert not (two_projects[1] / "claude-wrapper-output").exists()


def test_a_run_saved_only_on_disk_opens_once_its_project_is_chosen(api, fake_redis, two_projects) -> None:
    from engine.saved_runs import save_run
    from gateway.main import get_redis
    from tests.conftest import FakeRedis

    a, _ = two_projects
    run_id = _failed_run_in(fake_redis, a)
    save_run(fake_redis, run_id, a)
    empty = FakeRedis()
    app.dependency_overrides[get_redis] = lambda: empty

    # No current project: nowhere to look.
    assert api.get(f"/api/runs/{run_id}").status_code == 404
    _choose(api, a)
    opened = api.get(f"/api/runs/{run_id}")
    assert opened.status_code == 200
    assert opened.json()["project_root"] == str(a.resolve())


def test_in_project_compares_resolved_paths(tmp_path: Path) -> None:
    from engine.models import RunSummary
    from engine.runs import in_project

    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)

    assert in_project(RunSummary(run_id="x", project_root=str(link)), real)
    assert in_project(RunSummary(run_id="x", project_root=str(real)), link)
    assert in_project(RunSummary(run_id="x", project_root=""), real)
    assert not in_project(RunSummary(run_id="x", project_root=str(tmp_path)), real)


def test_a_run_started_through_a_link_is_stored_resolved(api, fake_redis, two_projects, tmp_path) -> None:
    a, _ = two_projects
    link = tmp_path / "link-to-a"
    link.symlink_to(a)
    plan_id = save_plan(fake_redis, _plan(), project_root=link)
    run_id = api.post("/api/runs", json={"plan_id": plan_id, "decisions": DECISIONS}).json()["run_id"]

    assert get_run(fake_redis, run_id).project_root == str(a.resolve())
    _choose(api, a)
    assert [r["run_id"] for r in api.get("/api/runs").json()["runs"]] == [run_id]
