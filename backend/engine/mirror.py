"""Flat Redis mirror of live run state (AD-9, Story 3.1b).

The LangGraph checkpoint is the source of truth for dispatch; on every
status change the Engine also writes these flat hashes, and the Gateway
reads only these (never checkpoint blobs):

- `run:<run_id>`: model (and where it was configured), agent order (with
  each agent's responsibility and `depends_on`), overall status, timestamps.
- `node:<run_id>:<agent_id>`: status, result, error, token usage, and
  timestamps. Absent until the agent is first touched ("planned").

Every key expires `MIRROR_TTL_SECONDS` after its last write.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import redis
from pydantic import ValidationError

from brain.meta_planner.models import DagBlueprint

from .errors import RunCorruptError, RunNotFoundError
from .models import TERMINAL_STATUSES, RunAgentView, RunView
from .store import redis_call

MIRROR_TTL_SECONDS = 7 * 24 * 60 * 60


def utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def run_key(run_id: str) -> str:
    return f"run:{run_id}"


def node_key(run_id: str, agent_id: str) -> str:
    return f"node:{run_id}:{agent_id}"


def _encode(fields: dict[str, Any]) -> dict[str, str]:
    return {k: str(v) for k, v in fields.items() if v is not None}


def _optional_int(raw: str | None) -> int | None:
    return None if raw is None else int(raw)


class Mirror:
    def __init__(self, client: redis.Redis) -> None:
        self._client = client

    def _write(self, key: str, fields: dict[str, Any]) -> None:
        with redis_call():
            pipe = self._client.pipeline()
            pipe.hset(key, mapping=_encode(fields))
            pipe.expire(key, MIRROR_TTL_SECONDS)
            pipe.execute()

    def provision_run(
        self, run_id: str, plan_id: str, blueprint: DagBlueprint, model: str, model_source: str = ""
    ) -> None:
        agents = [
            {"agent_id": a.node_id, "responsibility": a.responsibility, "depends_on": list(a.depends_on)}
            for a in blueprint.agents
        ]
        self._write(
            run_key(run_id),
            {
                "plan_id": plan_id,
                "intent": blueprint.intent,
                "model": model,
                "model_source": model_source,
                "status": "executing",
                "created_at": utc_now(),
                "agents": json.dumps(agents),
            },
        )

    def write_run(self, run_id: str, **fields: Any) -> None:
        self._write(run_key(run_id), fields)

    def write_node(self, run_id: str, agent_id: str, **fields: Any) -> None:
        self._write(node_key(run_id, agent_id), fields)

    def read_node(self, run_id: str, agent_id: str) -> dict[str, str]:
        with redis_call():
            return self._client.hgetall(node_key(run_id, agent_id))

    def settle_node(self, run_id: str, agent_id: str, message: str) -> str:
        """Give a non-terminal agent a terminal status after an engine-level
        failure: in-flight agents fail, unstarted ones are cancelled. A
        terminal status is never overwritten (WATCH/MULTI compare-and-set).
        Returns the agent's status afterwards."""
        key = node_key(run_id, agent_id)
        with redis_call():
            with self._client.pipeline() as pipe:
                while True:
                    try:
                        pipe.watch(key)
                        current = pipe.hget(key, "status")
                        if current in TERMINAL_STATUSES:
                            pipe.unwatch()
                            return current
                        new_status = "cancelled" if current is None else "failed"
                        pipe.multi()
                        pipe.hset(
                            key, mapping=_encode({"status": new_status, "error": message, "finished_at": utc_now()})
                        )
                        pipe.expire(key, MIRROR_TTL_SECONDS)
                        pipe.execute()
                        return new_status
                    except redis.exceptions.WatchError:
                        continue

    def read_run(self, run_id: str) -> RunView:
        with redis_call():
            run = self._client.hgetall(run_key(run_id))
        if not run:
            raise RunNotFoundError(f"Run {run_id!r} was not found.")
        try:
            agents = json.loads(run["agents"])
            with redis_call():
                pipe = self._client.pipeline(transaction=False)
                for agent in agents:
                    pipe.hgetall(node_key(run_id, agent["agent_id"]))
                nodes = pipe.execute()
            views = [
                RunAgentView(
                    agent_id=agent["agent_id"],
                    responsibility=agent["responsibility"],
                    depends_on=agent["depends_on"],
                    status=node.get("status"),
                    result=node.get("result"),
                    error=node.get("error"),
                    input_tokens=_optional_int(node.get("input_tokens")),
                    output_tokens=_optional_int(node.get("output_tokens")),
                    started_at=node.get("started_at"),
                    finished_at=node.get("finished_at"),
                )
                for agent, node in zip(agents, nodes, strict=True)
            ]
            return RunView(
                run_id=run_id,
                plan_id=run["plan_id"],
                intent=run["intent"],
                model=run["model"],
                model_source=run.get("model_source") or None,
                status=run["status"],
                created_at=run["created_at"],
                finished_at=run.get("finished_at"),
                error=run.get("error"),
                agents=views,
            )
        except (ValueError, KeyError, TypeError, ValidationError) as exc:
            # json.JSONDecodeError and int() failures are ValueErrors.
            raise RunCorruptError(f"Run {run_id!r} has unreadable status data and can't be shown: {exc}") from exc
