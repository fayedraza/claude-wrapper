"""Story 3.1b: one end-to-end Engine run against real Redis (plan store,
mirror, and `langgraph-checkpoint-redis`). Start Redis with
`docker compose up -d redis`; skipped when it isn't reachable (CI has no
Redis service)."""

from __future__ import annotations

import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import redis

from brain.claude_model import ResolvedModel
from brain.meta_planner.models import AgentSpec, DagBlueprint
from engine.mirror import MIRROR_TTL_SECONDS
from engine.plan_store import save_plan
from engine.runs import get_run, start_run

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
    def __init__(self) -> None:
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        agent_id = re.search(r"Your agent id: (\S+)", kwargs["messages"][0]["content"]).group(1)
        if agent_id == "a":
            raise TypeError("Could not resolve authentication method")
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=f"{agent_id} done")],
            usage=SimpleNamespace(input_tokens=3, output_tokens=2),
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
            client=_Client(),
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
            client=_Client(),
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
