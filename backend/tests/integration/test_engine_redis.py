"""Story 3.1b: one end-to-end Engine run against real Redis (plan store,
mirror, and `langgraph-checkpoint-redis`). Start Redis with
`docker compose up -d redis`; skipped when it isn't reachable (CI has no
Redis service)."""

from __future__ import annotations

import asyncio
import os
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
import redis

from brain.claude_model import ResolvedModel
from brain.meta_planner.models import AgentSpec, DagBlueprint
from engine.mirror import MIRROR_TTL_SECONDS, Mirror
from engine.plan_store import save_plan
from engine.runs import get_run, start_run
from engine.stream import RunSubscription, stream_run

pytestmark = pytest.mark.integration

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")


@pytest.fixture
def real_redis() -> redis.Redis:
    client = redis.Redis.from_url(REDIS_URL, decode_responses=True, socket_connect_timeout=1)
    try:
        client.ping()
    except redis.exceptions.RedisError:
        pytest.skip(f"Redis not reachable at {REDIS_URL}")
    return client


class _Client:
    """One agent call's async client, and its message stream."""

    def __init__(self) -> None:
        self.messages = SimpleNamespace(stream=self._stream)

    def _stream(self, **kwargs) -> "_Client":
        self._kwargs = kwargs
        return self

    async def __aenter__(self) -> "_Client":
        return self

    async def __aexit__(self, *exc) -> None: ...

    async def get_final_message(self):
        kwargs = self._kwargs
        agent_id = re.search(r"Your agent id: (\S+)", kwargs["messages"][0]["content"]).group(1)
        if agent_id == "a":
            raise TypeError("Could not resolve authentication method")
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=f"{agent_id} done")],
            usage=SimpleNamespace(input_tokens=3, output_tokens=2),
            stop_reason="end_turn",
        )


def test_run_against_real_redis(real_redis, tmp_path: Path) -> None:
    from langgraph.checkpoint.redis import RedisSaver

    saver_client = redis.Redis.from_url(REDIS_URL)
    saver = RedisSaver(redis_client=saver_client, ttl={"default_ttl": MIRROR_TTL_SECONDS // 60})
    saver.setup()
    bp = DagBlueprint(
        intent="integration",
        agents=[
            AgentSpec(node_id="main", parent_id=None, responsibility="coordinate"),
            AgentSpec(node_id="a", parent_id="main", responsibility="fails"),
            AgentSpec(node_id="b", parent_id="main", responsibility="after a", depends_on=["a"]),
            AgentSpec(node_id="c", parent_id="main", responsibility="after main", depends_on=["main"]),
        ],
    )
    plan_id = save_plan(real_redis, bp)
    run_id = None
    try:
        assert 0 < real_redis.ttl(f"plan:{plan_id}") <= 86400

        run_id = start_run(
            plan_id,
            [],
            redis_client=real_redis,
            project_root=tmp_path,
            model=ResolvedModel("claude-opus-5-5", "test"),
            make_client=_Client,
            checkpointer=saver,
            launch=lambda task: task(),
        )

        run = get_run(real_redis, run_id)
        statuses = {a.agent_id: a.status for a in run.agents}
        assert statuses == {"main": "completed", "a": "failed", "b": "cancelled", "c": "completed"}
        assert run.status == "failed"
        assert real_redis.hgetall(f"node:{run_id}:c")["result"] == "c done"
        assert 0 < real_redis.ttl(f"run:{run_id}") <= MIRROR_TTL_SECONDS
        assert 0 < real_redis.ttl(f"node:{run_id}:c") <= MIRROR_TTL_SECONDS
        checkpoint = saver.get_tuple({"configurable": {"thread_id": run_id}})
        assert checkpoint is not None
        assert checkpoint.checkpoint["channel_values"]["statuses"]["main"] == "completed"

        # One run per plan.
        again = start_run(
            plan_id,
            [],
            redis_client=real_redis,
            project_root=tmp_path,
            model=ResolvedModel("claude-opus-5-5", "test"),
            make_client=_Client,
            checkpointer=saver,
            launch=lambda task: task(),
        )
        assert again == run_id
    finally:
        keys = [f"plan:{plan_id}", f"plan:{plan_id}:run"]
        if run_id:
            keys += [f"run:{run_id}"] + [f"node:{run_id}:{a.node_id}" for a in bp.agents]
            saver.delete_thread(run_id)
        real_redis.delete(*keys)
        saver_client.close()


def test_a_status_change_reaches_the_stream_in_under_a_second(real_redis) -> None:
    run_id = f"test-{uuid.uuid4().hex}"
    mirror = Mirror(real_redis)
    bp = DagBlueprint(intent="stream", agents=[AgentSpec(node_id="main", parent_id=None, responsibility="r")])
    mirror.provision_run(run_id, "p", bp, "m")

    async def scenario() -> None:
        events = stream_run(RunSubscription(real_redis, run_id))
        assert '"status":null' in await anext(events)
        for status in ("executing", "completed"):
            # Written while the stream is already waiting.
            waiting = asyncio.create_task(anext(events))
            await asyncio.sleep(0.2)
            written = time.monotonic()
            mirror.write_node(run_id, "main", status=status)
            assert f'"status":"{status}"' in await waiting
            assert time.monotonic() - written < 1
        await events.aclose()

    try:
        asyncio.run(scenario())
        assert real_redis.pubsub_numsub(f"run-events:{run_id}")[0][1] == 0
    finally:
        real_redis.delete(f"run:{run_id}", f"node:{run_id}:main")


def test_exactly_one_of_a_stop_and_a_finish_wins(real_redis) -> None:
    """The mirror's WATCH/MULTI compare-and-set, with genuine contention."""
    run_id = f"test-{uuid.uuid4().hex}"
    mirror = Mirror(real_redis)
    statuses = ["completed", "cancelled"] * 4
    try:
        with ThreadPoolExecutor(len(statuses)) as pool:
            for i in range(25):
                agent_id = f"a{i}"
                mirror.write_node(run_id, agent_id, status="executing")
                won = list(pool.map(lambda s, a=agent_id: mirror.transition(run_id, a, status=s, result=s), statuses))
                assert won.count(True) == 1
                node = mirror.read_node(run_id, agent_id)
                assert node["status"] == node["result"] == statuses[won.index(True)]
    finally:
        real_redis.delete(*[f"node:{run_id}:a{i}" for i in range(25)])
