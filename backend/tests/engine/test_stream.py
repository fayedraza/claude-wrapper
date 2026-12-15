"""Story 3.2: live run updates over Server-Sent Events."""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from engine import stream
from engine.mirror import Mirror, run_key
from engine.stream import RunSubscription, stream_run
from gateway.main import app

from .conftest import agent, blueprint, node


@pytest.fixture
def mirror(fake_redis, project_root) -> Mirror:
    mirror = Mirror(fake_redis)
    nodes = [
        node("code", source="codebase_file", source_ref="a.py", neighbors=["unused"]),
        node("unused", source="claude_context", required=False),
    ]
    mirror.provision_run(
        "r1", "p1", blueprint([agent("a", project_root, parent_id=None, nodes=nodes), agent("b", project_root)]), "m"
    )
    return mirror


def _parse(text: str) -> tuple[str, dict] | None:
    if text.startswith(":"):
        return None
    name, data = text.rstrip("\n").split("\n")
    return name.removeprefix("event: "), json.loads(data.removeprefix("data: "))


async def _next_event(events) -> tuple[str, dict]:
    async with asyncio.timeout(5):
        while True:
            event = _parse(await anext(events))
            if event is not None:
                return event


def _statuses(data: dict) -> dict:
    return {a["agent_id"]: a["status"] for a in data["agents"]}


def test_snapshot_then_each_change_until_finished(fake_redis, mirror) -> None:
    async def scenario() -> None:
        events = stream_run(RunSubscription(fake_redis, "r1"))
        assert _statuses((await _next_event(events))[1]) == {"a": None, "b": None}

        mirror.write_node("r1", "a", status="executing")
        assert _statuses((await _next_event(events))[1])["a"] == "executing"

        mirror.settle_node("r1", "a", "stopped")
        assert _statuses((await _next_event(events))[1])["a"] == "failed"

        mirror.write_run("r1", status="failed")
        name, data = await _next_event(events)
        assert (name, data["status"]) == ("run", "failed")
        with pytest.raises(StopAsyncIteration):
            await anext(events)

    asyncio.run(scenario())
    assert fake_redis.subscribers == []


def test_lost_announcement_is_corrected_and_never_fails_the_write(fake_redis, mirror, monkeypatch) -> None:
    monkeypatch.setattr(stream, "REFRESH_SECONDS", 0.1)
    fake_redis.publish_fails = True

    async def scenario() -> None:
        events = stream_run(RunSubscription(fake_redis, "r1"))
        await _next_event(events)
        mirror.write_node("r1", "a", status="executing")
        assert _statuses((await _next_event(events))[1])["a"] == "executing"
        await events.aclose()

    asyncio.run(scenario())


def test_idle_stream_sends_only_comments(fake_redis, mirror, monkeypatch) -> None:
    monkeypatch.setattr(stream, "REFRESH_SECONDS", 0.05)

    async def scenario() -> None:
        events = stream_run(RunSubscription(fake_redis, "r1"))
        await anext(events)
        assert (await anext(events)).startswith(":")
        await events.aclose()

    asyncio.run(scenario())


def test_leaving_the_page_ends_the_subscription(fake_redis, mirror) -> None:
    async def scenario() -> None:
        events = stream_run(RunSubscription(fake_redis, "r1"))
        await anext(events)
        waiting = asyncio.create_task(anext(events))
        await asyncio.sleep(0.05)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting

    asyncio.run(scenario())
    assert fake_redis.subscribers == []


def test_redis_failing_mid_stream_sends_the_error_envelope(fake_redis, mirror) -> None:
    async def scenario() -> None:
        events = stream_run(RunSubscription(fake_redis, "r1"))
        await _next_event(events)
        fake_redis.down = True
        name, data = await _next_event(events)
        assert name == "error"
        assert data["error_code"] == "runs.store_unavailable"
        assert "docker compose up -d redis" in data["message"]
        assert data["node_id"] is None
        with pytest.raises(StopAsyncIteration):
            await anext(events)

    asyncio.run(scenario())


def test_endpoint_sends_one_snapshot_for_a_finished_run(fake_redis, mirror) -> None:
    mirror.write_run("r1", status="completed")

    response = TestClient(app).get("/api/runs/r1/events")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    (event,) = [part for part in response.text.split("\n\n") if part]
    assert _parse(event)[1]["status"] == "completed"


def test_endpoint_unknown_run_is_404(fake_redis) -> None:
    response = TestClient(app).get("/api/runs/nope/events")

    assert response.status_code == 404
    assert response.json()["error_code"] == "runs.not_found"
    assert fake_redis.subscribers == []


def test_endpoint_redis_down_is_503(fake_redis) -> None:
    fake_redis.down = True

    response = TestClient(app).get("/api/runs/r1/events")

    assert response.status_code == 503
    assert response.json()["error_code"] == "runs.store_unavailable"


def test_run_view_has_the_context_each_agent_uses(fake_redis, mirror) -> None:
    run = mirror.read_run("r1")

    assert [(n.node_id, n.source_ref, n.neighbors) for n in run.agents[0].nodes] == [("code", "a.py", [])]
    assert run.agents[1].nodes == []


def test_run_started_before_this_story_still_loads(fake_redis, mirror) -> None:
    agents = json.loads(fake_redis.hget(run_key("r1"), "agents"))
    for entry in agents:
        del entry["nodes"]
    fake_redis.hset(run_key("r1"), {"agents": json.dumps(agents)})

    assert [a.nodes for a in mirror.read_run("r1").agents] == [[], []]


def test_a_lost_announcement_is_corrected_within_five_seconds() -> None:
    assert stream.REFRESH_SECONDS + stream.WAIT_SECONDS <= 5


def test_a_change_made_while_connecting_is_not_missed(fake_redis, mirror, monkeypatch) -> None:
    read_run = Mirror.read_run

    def read_then_change(self, run_id):
        run = read_run(self, run_id)
        mirror.write_node(run_id, "a", status="executing")
        return run

    monkeypatch.setattr(Mirror, "read_run", read_then_change)
    subscription = RunSubscription(fake_redis, "r1")
    monkeypatch.undo()

    assert subscription.first.agents[0].status is None
    assert subscription.wait() is True
    assert subscription.read().agents[0].status == "executing"
    subscription.close()
