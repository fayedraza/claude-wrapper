"""Flat Redis mirror of live run state (AD-9, Story 3.1b).

The LangGraph checkpoint is the source of truth for dispatch; on every
status change the Engine also writes these flat hashes, and the Gateway
reads only these (never checkpoint blobs):

- `run:<run_id>`: model (and where it was configured), agent order (with
  each agent's responsibility and `depends_on`), overall status, timestamps.
- `node:<run_id>:<agent_id>`: status, result, error, token usage, and
  timestamps. Absent until the agent is first touched ("planned").

Every key expires `MIRROR_TTL_SECONDS` after its last write. Each write is
also announced on the run's channel, which live streams follow (Story 3.2).
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

import redis
from pydantic import ValidationError

from brain.meta_planner.models import AgentSpec, DagBlueprint

from .errors import RunCorruptError, RunNotFoundError
from .models import TERMINAL_STATUSES, RunAgentView, RunView
from .store import redis_call

logger = logging.getLogger(__name__)

MIRROR_TTL_SECONDS = 7 * 24 * 60 * 60


def utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def run_key(run_id: str) -> str:
    return f"run:{run_id}"


def node_key(run_id: str, agent_id: str) -> str:
    return f"node:{run_id}:{agent_id}"


def run_channel(run_id: str) -> str:
    return f"run-events:{run_id}"


def _used_nodes(agent: AgentSpec) -> list[dict[str, Any]]:
    """The approved context an agent actually uses, for the run view."""
    used = [node for node in agent.nodes if node.required]
    ids = {node.node_id for node in used}
    return [
        node.model_copy(update={"neighbors": [n for n in node.neighbors if n in ids]}).model_dump(mode="json")
        for node in used
    ]


def _encode(fields: dict[str, Any]) -> dict[str, str]:
    return {k: str(v) for k, v in fields.items() if v is not None}


def _optional_int(raw: str | None) -> int | None:
    return None if raw is None else int(raw)


class Mirror:
    def __init__(self, client: redis.Redis) -> None:
        self._client = client

    def _announce(self, run_id: str) -> None:
        """Tell live streams the run changed. Best effort: the write already
        happened, and streams re-read on their own every few seconds."""
        try:
            self._client.publish(run_channel(run_id), "changed")
        except redis.exceptions.RedisError as exc:
            logger.warning("could not announce a change to run %s: %s", run_id, exc)

    def _write(self, run_id: str, key: str, fields: dict[str, Any]) -> None:
        with redis_call():
            pipe = self._client.pipeline()
            pipe.hset(key, mapping=_encode(fields))
            pipe.expire(key, MIRROR_TTL_SECONDS)
            pipe.execute()
        self._announce(run_id)

    def provision_run(
        self, run_id: str, plan_id: str, blueprint: DagBlueprint, model: str, model_source: str = ""
    ) -> None:
        agents = [
            {
                "agent_id": a.node_id,
                "responsibility": a.responsibility,
                "depends_on": list(a.depends_on),
                "nodes": _used_nodes(a),
            }
            for a in blueprint.agents
        ]
        self._write(
            run_id,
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
        self._write(run_id, run_key(run_id), fields)

    def write_node(self, run_id: str, agent_id: str, **fields: Any) -> None:
        self._write(run_id, node_key(run_id, agent_id), fields)

    def transitions(
        self, run_id: str, changes: dict[str, dict[str, Any]], *, only_if_open: str | None = None
    ) -> list[str]:
        """Write to several agents in one transaction, skipping any that
        already have a terminal status, and return the ones written. With
        `only_if_open`, write nothing at all if that agent is terminal.

        A compare-and-set (WATCH/MULTI), so of a stop and a finish at the
        same moment exactly one wins. Each call leaves its own `write_id`:
        if the connection drops after Redis applied the write, redis-py
        reports a conflict, and the retry must recognise its own write
        instead of taking it for someone else's."""
        keys = {agent_id: node_key(run_id, agent_id) for agent_id in changes}
        write_id = uuid.uuid4().hex
        with redis_call():
            with self._client.pipeline() as pipe:
                while True:
                    try:
                        pipe.watch(*keys.values())
                        written = [a for a, key in keys.items() if pipe.hget(key, "write_id") == write_id]
                        if written:
                            pipe.unwatch()
                            break
                        written = [a for a, key in keys.items() if pipe.hget(key, "status") not in TERMINAL_STATUSES]
                        if not written or (only_if_open is not None and only_if_open not in written):
                            pipe.unwatch()
                            return []
                        pipe.multi()
                        for agent_id in written:
                            pipe.hset(keys[agent_id], mapping=_encode({**changes[agent_id], "write_id": write_id}))
                            pipe.expire(keys[agent_id], MIRROR_TTL_SECONDS)
                        pipe.execute()
                        break
                    except redis.exceptions.WatchError:
                        continue
        self._announce(run_id)
        return written

    def transition(self, run_id: str, agent_id: str, **fields: Any) -> bool:
        """`transitions` for one agent: False if it was already terminal."""
        return bool(self.transitions(run_id, {agent_id: fields}))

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
                        break
                    except redis.exceptions.WatchError:
                        continue
        self._announce(run_id)
        return new_status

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
                    nodes=agent.get("nodes", []),
                    status=node.get("status"),
                    result=node.get("result"),
                    error=node.get("error"),
                    input_tokens=_optional_int(node.get("input_tokens")),
                    output_tokens=_optional_int(node.get("output_tokens")),
                    cancelled_input_tokens=_optional_int(node.get("cancelled_input_tokens")),
                    cancelled_output_tokens=_optional_int(node.get("cancelled_output_tokens")),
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
