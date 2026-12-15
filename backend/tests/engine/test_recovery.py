"""Startup recovery: runs left `executing` by a backend restart are marked
interrupted (not resumed)."""

from __future__ import annotations

import logging

from fastapi.testclient import TestClient

from engine.mirror import Mirror
from engine.recovery import INTERRUPTED_MESSAGE, recover_interrupted_runs
from engine.runs import get_run
from gateway.main import app

from .conftest import agent, blueprint


def _provision(fake_redis, project_root, run_id: str):
    bp = blueprint(
        [
            agent("done", project_root, parent_id=None),
            agent("running", project_root),
            agent("broke", project_root),
            agent("unstarted", project_root, depends_on=["running"]),
        ]
    )
    mirror = Mirror(fake_redis)
    mirror.provision_run(run_id, "p1", bp, "claude-opus-5-5")
    return mirror


def test_executing_run_is_settled_and_terminal_agents_untouched(fake_redis, project_root) -> None:
    mirror = _provision(fake_redis, project_root, "r1")
    mirror.write_node("r1", "done", status="completed", result="ok")
    mirror.write_node("r1", "running", status="executing")
    mirror.write_node("r1", "broke", status="failed", error="original")

    assert recover_interrupted_runs(fake_redis) == ["r1"]

    run = get_run(fake_redis, "r1")
    agents = {a.agent_id: a for a in run.agents}
    assert (run.status, run.error) == ("failed", INTERRUPTED_MESSAGE)
    assert run.finished_at is not None
    assert (agents["done"].status, agents["done"].result, agents["done"].error) == ("completed", "ok", None)
    assert (agents["running"].status, agents["running"].error) == ("failed", INTERRUPTED_MESSAGE)
    assert (agents["broke"].status, agents["broke"].error) == ("failed", "original")
    assert (agents["unstarted"].status, agents["unstarted"].error) == ("cancelled", INTERRUPTED_MESSAGE)
    # Every agent is terminal, so the run view's polling stops.
    assert all(a.status in {"completed", "failed", "cancelled"} for a in run.agents)


def test_finished_runs_are_untouched(fake_redis, project_root) -> None:
    mirror = _provision(fake_redis, project_root, "r2")
    mirror.write_run("r2", status="completed", finished_at="2026-12-15T10:00:00Z")
    before = {k: dict(v) for k, v in fake_redis.hashes.items()}

    assert recover_interrupted_runs(fake_redis) == []
    assert fake_redis.hashes == before


def test_other_keys_are_ignored(fake_redis) -> None:
    fake_redis.set("plan:abc", "{}")
    fake_redis.set("plan:abc:run", "r9")
    fake_redis.hset("node:r9:a", mapping={"status": "executing"})

    assert recover_interrupted_runs(fake_redis) == []
    assert fake_redis.hashes["node:r9:a"]["status"] == "executing"


def test_unreadable_agents_still_marks_run(fake_redis) -> None:
    fake_redis.hset("run:r3", mapping={"status": "executing", "agents": "{nope"})

    assert recover_interrupted_runs(fake_redis) == ["r3"]
    assert fake_redis.hashes["run:r3"]["status"] == "failed"


def test_startup_settles_interrupted_runs(fake_redis, project_root) -> None:
    mirror = _provision(fake_redis, project_root, "r4")
    mirror.write_node("r4", "running", status="executing")

    with TestClient(app) as client:  # `with` runs the lifespan
        run = client.get("/api/runs/r4").json()

    assert run["status"] == "failed"
    assert run["error"] == INTERRUPTED_MESSAGE
    assert {a["agent_id"]: a["status"] for a in run["agents"]}["running"] == "failed"


def test_startup_with_redis_down_logs_and_serves(fake_redis, caplog) -> None:
    fake_redis.down = True

    with caplog.at_level(logging.WARNING, logger="gateway.main"):
        with TestClient(app) as client:
            assert client.get("/health").json() == {"status": "ok"}

    assert "Could not check for interrupted runs" in caplog.text
