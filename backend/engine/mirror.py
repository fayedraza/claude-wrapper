"""Flat Redis mirror of live run state (AD-9, Story 3.1b).

The LangGraph checkpoint is the source of truth for dispatch; on every
status change the Engine also writes these flat hashes, and the Gateway
reads only these (never checkpoint blobs):

- `run:<run_id>`: model (and where it was configured), agent order (with
  each agent's responsibility and `depends_on`), overall status, timestamps.
- `node:<run_id>:<agent_id>`: status, result, error, token usage (and,
  while it streams, `live_input_tokens`/`live_output_tokens`, Story 3.5),
  timestamps, and the context nodes it reported entering (`current_node`,
  `entered_nodes`, Story 3.4), and for trouble (Story 3.7) its reason,
  the text it had written so far (`kept_text`, never shown as a result), and
  its newest thinking; for a question (Story 3.8), the question, with the
  same kept text and thinking; for a found MCP server's credentials
  (Story 4.3a), `setup` (JSON: names and descriptions, never values).
  `tool_calls` and `server_problems` (JSON,
  Story 4.1b) hold its MCP tool calls and server problems;
  `unavailable_servers` (JSON, Story 4.1c) the servers its current or last
  call couldn't use, and `active_tool_calls` the calls running now, read
  only while it executes and never kept or saved. Absent until the agent is
  first touched ("planned").
  `run:<run_id>` also keeps `revocations` (JSON, Story 4.2): each server
  revoked during the run, when, and the agents it stopped.
  `pauses` (JSON) holds each wait on the developer as `[start, end]`: a
  write that enters a pause status opens one, and a write that leaves it or
  finishes the agent closes it, in the same transaction.

Runs are kept for good, so these keys never expire. Each write is also
announced on the run's channel, which live streams follow (Story 3.2).
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

import redis
from pydantic import TypeAdapter, ValidationError

from brain.meta_planner.models import AgentSpec, DagBlueprint

from .errors import RunCorruptError, RunNotFoundError
from .models import (
    PAUSE_STATUSES,
    TERMINAL_STATUSES,
    ActiveToolCall,
    AgentSetup,
    RunAgentView,
    RunSummary,
    RunView,
    ServerRevocation,
    ToolCallRecord,
    UnavailableServer,
)
from .store import redis_call

logger = logging.getLogger(__name__)

# Engine checkpoints and start claims, needed only around an active run.
CHECKPOINT_TTL_SECONDS = 7 * 24 * 60 * 60

PLAN_GONE_MESSAGE = "This run can't be resumed, because the plan it was made from is no longer stored."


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


def _planned_path(agent: AgentSpec) -> list[str]:
    """The agent's flight path, limited to the context it uses."""
    used = {node.node_id for node in agent.nodes if node.required}
    return [node_id for node_id in dict.fromkeys(agent.flight_path) if node_id in used]


def _entered_json(agent: RunAgentView) -> str | None:
    return json.dumps([e.model_dump() for e in agent.entered_nodes]) if agent.entered_nodes else None


def _tools_json(agent: RunAgentView) -> dict[str, str | None]:
    return {
        "tool_calls": json.dumps([c.model_dump() for c in agent.tool_calls]) if agent.tool_calls else None,
        "server_problems": json.dumps(agent.server_problems) if agent.server_problems else None,
        "unavailable_servers": json.dumps([u.model_dump() for u in agent.unavailable_servers])
        if agent.unavailable_servers
        else None,
    }


def _kept_fields(agent: RunAgentView, source_run_id: str) -> dict[str, str]:
    """An agent's result from an earlier run, with the tool calls that
    produced it. Its tokens stay with the run that spent them."""
    return _encode(
        {
            "status": "completed",
            "result": agent.result or "",
            "kept_from": agent.kept_from or source_run_id,
            "file_fingerprints": None if agent.file_fingerprints is None else json.dumps(agent.file_fingerprints),
            "entered_nodes": _entered_json(agent),
            **_tools_json(agent),
        }
    )


# What the run hash keeps per agent; the rest is in each agent's node hash.
_RUN_AGENT_FIELDS = {
    "agent_id",
    "responsibility",
    "task_type",
    "depends_on",
    "nodes",
    "flight_path",
    "estimated_tokens",
    "estimated_duration_seconds",
}


_TOOL_CALLS = TypeAdapter(list[ToolCallRecord])
_PROBLEMS = TypeAdapter(list[str])
_UNAVAILABLE = TypeAdapter(list[UnavailableServer])
_ACTIVE = TypeAdapter(list[ActiveToolCall])
_REVOCATIONS = TypeAdapter(list[ServerRevocation])


def _revocations(raw: str | None, run_id: str) -> list[ServerRevocation]:
    """The run's revoke history (Story 4.2); unreadable data is shown as
    none (and logged), so the rest of the run still loads."""
    if not raw:
        return []
    try:
        return _REVOCATIONS.validate_python(json.loads(raw))
    except (ValueError, ValidationError) as exc:
        logger.warning("unreadable revocations for %s, shown as none: %s", run_id, exc)
        return []


def _json_list(node: dict[str, str], name: str, adapter: TypeAdapter, run_id: str, agent_id: str) -> list:
    """A tool-activity list from a node hash; unreadable data is shown as
    none (and logged), so the rest of the run still loads."""
    raw = node.get(name)
    if not raw:
        return []
    try:
        return adapter.validate_python(json.loads(raw))
    except (ValueError, ValidationError) as exc:
        logger.warning("unreadable %s for %s/%s, shown as none: %s", name, run_id, agent_id, exc)
        return []


def _setup(node: dict[str, str], run_id: str, agent_id: str) -> AgentSetup | None:
    """The setup an agent waits on (Story 4.3a), only while it waits."""
    raw = node.get("setup")
    if node.get("status") != "waiting_input" or not raw:
        return None
    try:
        return AgentSetup.model_validate_json(raw)
    except (ValueError, ValidationError) as exc:
        logger.warning("unreadable setup for %s/%s, shown as none: %s", run_id, agent_id, exc)
        return None


def _encode(fields: dict[str, Any]) -> dict[str, str]:
    return {k: str(v) for k, v in fields.items() if v is not None}


def _pauses(raw: str | None) -> list[list[str | None]]:
    """The stored pauses; raises ValueError if they aren't a list of
    `[start, end]` pairs (end None while open)."""
    if not raw:
        return []
    pauses = json.loads(raw)
    if not isinstance(pauses, list) or not all(
        isinstance(p, list)
        and len(p) == 2
        and isinstance(p[0], str)
        and (p[1] is None or isinstance(p[1], str))
        for p in pauses
    ):
        raise ValueError("pauses must be a list of [start, end] pairs")
    return pauses


def paused_fields(raw_pauses: str | None, fields: dict[str, Any], now: str) -> dict[str, str]:
    """The `pauses` write that goes with `fields`: entering a pause status
    opens a pause; any other status closes an open one. Both at the write's
    own instant: its `finished_at` or `started_at` if it has one, else
    `now`. Stored pauses that can't be read count as none, so a status
    write never fails because of them."""
    new = fields.get("status")
    if new is None:
        return {}
    try:
        pauses = _pauses(raw_pauses)
    except ValueError:
        logger.warning("unreadable pauses replaced: %r", raw_pauses)
        pauses = []
    at = fields.get("finished_at") or fields.get("started_at") or now
    is_open = bool(pauses) and pauses[-1][1] is None
    if new in PAUSE_STATUSES and not is_open:
        pauses.append([at, None])
    elif new not in PAUSE_STATUSES and is_open:
        pauses[-1][1] = at
    else:
        return {}
    return {"pauses": json.dumps(pauses)}


def _optional_int(raw: str | None) -> int | None:
    return None if raw is None else int(raw)


def _tokens(node: dict[str, str]) -> tuple[int | None, int | None, bool]:
    """An agent's actual tokens: the final count once written, otherwise
    what it had used so far while streaming (output a lower bound). Work
    that was stopped counts only as cancelled tokens, never here."""
    live_in, live_out = _optional_int(node.get("live_input_tokens")), _optional_int(node.get("live_output_tokens"))
    if node.get("status") in ("trouble", "waiting_input"):
        # Every call so far, summed when it went into trouble (Story 3.7)
        # or asked a question (Story 3.8).
        return live_in, live_out, node.get("tokens_estimated") == "True"
    if node.get("status") == "cancelled":
        return _optional_int(node.get("input_tokens")), _optional_int(node.get("output_tokens")), False
    if "input_tokens" not in node and "output_tokens" not in node:
        return live_in, live_out, live_in is not None or live_out is not None
    final_in, final_out = _optional_int(node.get("input_tokens")), _optional_int(node.get("output_tokens"))
    estimated = node.get("tokens_estimated") == "True"
    if node.get("status") == "failed":
        # A partial count never shows less than was already shown live.
        if live_out is not None and (final_out is None or live_out > final_out):
            final_out, estimated = live_out, True
        if live_in is not None and (final_in is None or live_in > final_in):
            final_in = live_in
    return final_in, final_out, estimated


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
            pipe.persist(key)  # runs from before Story 3.10 had an expiry
            pipe.execute()
        self._announce(run_id)

    def provision_run(
        self,
        run_id: str,
        plan_id: str,
        blueprint: DagBlueprint,
        model: str,
        model_source: str = "",
        *,
        plan: DagBlueprint | None = None,
        source: RunView | None = None,
        kept: Iterable[RunAgentView] = (),
        git: tuple[str | None, bool | None] = (None, None),
        project_root: str | None = None,
    ) -> str:
        """`blueprint` is what runs; `plan` is the full plan it came from,
        kept so the run can be resumed. With a `source`, the run continues
        it, with the `kept` agents already completed. Returns the run to
        use, which is another one if the source was continued meanwhile.
        Each agent that runs keeps its approved estimate (Story 3.5); kept
        agents spend nothing here, so they have none."""
        kept = list(kept)
        kept_ids = {a.agent_id for a in kept}
        agents = [
            {
                "agent_id": a.node_id,
                "responsibility": a.responsibility,
                "task_type": a.task_type,
                "depends_on": list(a.depends_on),
                "nodes": _used_nodes(a),
                "flight_path": _planned_path(a),
                "estimated_tokens": None if a.node_id in kept_ids else a.estimated_tokens,
                "estimated_duration_seconds": None if a.node_id in kept_ids else a.estimated_duration_seconds,
            }
            for a in blueprint.agents
        ]
        fields = _encode(
            {
                "plan_id": plan_id,
                "intent": blueprint.intent,
                "model": model,
                "model_source": model_source,
                "status": "executing",
                "created_at": utc_now(),
                "agents": json.dumps(agents),
                "plan": plan.model_dump_json() if plan is not None else None,
                "resumed_from": source.run_id if source else None,
                "git_commit": git[0],
                "git_dirty": git[1],
                "project_root": project_root,
            }
        )
        if source is None:
            self._write(run_id, run_key(run_id), fields)
            return run_id
        return self._provision_resumed(run_id, fields, source, kept)

    def _provision_resumed(
        self, run_id: str, fields: dict[str, str], source: RunView, kept: Iterable[RunAgentView]
    ) -> str:
        """Save the new run, its kept results and the link from the source
        in one transaction, so there is never a half-made run that could be
        resumed and pay for finished agents again. Only the first resume of
        a source is saved; returns the run that won."""
        source_key = run_key(source.run_id)
        with redis_call():
            with self._client.pipeline() as pipe:
                while True:
                    try:
                        pipe.watch(source_key)
                        winner = pipe.hget(source_key, "resumed_by")
                        if winner is not None:
                            # Possibly this run: its reply may have been lost.
                            pipe.unwatch()
                            return winner
                        pipe.multi()
                        pipe.hset(run_key(run_id), mapping=fields)
                        for agent in kept:
                            pipe.hset(node_key(run_id, agent.agent_id), mapping=_kept_fields(agent, source.run_id))
                        pipe.hset(source_key, mapping={"resumed_by": run_id})
                        # A source from before Story 3.10 had an expiry.
                        for key in (source_key, *(node_key(source.run_id, a.agent_id) for a in source.agents)):
                            pipe.persist(key)
                        pipe.execute()
                        return run_id
                    except redis.exceptions.WatchError:
                        continue

    def run_exists(self, run_id: str) -> bool:
        with redis_call():
            return bool(self._client.exists(run_key(run_id)))

    def import_run(self, run: RunView, plan: DagBlueprint | None) -> None:
        """Add a finished run saved elsewhere, unless it is already here."""
        key = run_key(run.run_id)
        agents = [
            a.model_dump(mode="json", include=_RUN_AGENT_FIELDS)
            for a in run.agents
        ]
        fields = run.model_dump(
            include={"plan_id", "intent", "model", "status", "error", "created_at", "finished_at", "resumed_from",
                     "resumed_by", "git_commit", "git_dirty", "project_root"}
        )
        with redis_call():
            with self._client.pipeline() as pipe:
                while True:
                    try:
                        pipe.watch(key)
                        if pipe.exists(key):
                            pipe.unwatch()
                            return
                        pipe.multi()
                        pipe.hset(
                            key,
                            mapping=_encode(
                                {
                                    **fields,
                                    "agents": json.dumps(agents),
                                    "plan": plan.model_dump_json() if plan else None,
                                    "revocations": _REVOCATIONS.dump_json(run.revocations).decode()
                                    if run.revocations
                                    else None,
                                }
                            ),
                        )
                        for agent in run.agents:
                            data = agent.model_dump(exclude=_RUN_AGENT_FIELDS)
                            if data["file_fingerprints"] is not None:
                                data["file_fingerprints"] = json.dumps(data["file_fingerprints"])
                            data["entered_nodes"] = _entered_json(agent)
                            data.update(_tools_json(agent))
                            # Live only: an imported run has no call running.
                            data.pop("active_tool_calls", None)
                            data["pauses"] = json.dumps(data["pauses"]) if data["pauses"] else None
                            data["tokens_estimated"] = data["tokens_estimated"] or None
                            pipe.hset(node_key(run.run_id, agent.agent_id), mapping=_encode(data))
                        pipe.execute()
                        return
                    except redis.exceptions.WatchError:
                        continue

    def keep_for_good(self, run_id: str, agent_ids: list[str]) -> None:
        """Remove the expiry that runs from before Story 3.10 had."""
        with redis_call():
            pipe = self._client.pipeline()
            for key in (run_key(run_id), *(node_key(run_id, a) for a in agent_ids)):
                pipe.persist(key)
            pipe.execute()

    def read_plan(self, run_id: str) -> DagBlueprint | None:
        with redis_call():
            raw = self._client.hget(run_key(run_id), "plan")
        return None if raw is None else DagBlueprint.model_validate_json(raw)

    def read_project(self, run_id: str) -> str | None:
        """The project folder the run ran in; None for runs from before Story 1.5a."""
        with redis_call():
            return self._client.hget(run_key(run_id), "project_root") or None

    def list_runs(self) -> list[RunSummary]:
        """Every stored run, newest first, unreadable ones last."""
        fields = ("intent", "status", "created_at", "agents", "resumed_from", "resumed_by", "project_root")
        with redis_call():
            keys = [k for k in self._client.scan_iter(match="run:*", count=200) if self._client.type(k) == "hash"]
            pipe = self._client.pipeline(transaction=False)
            for key in keys:
                pipe.hmget(key, fields)
            rows = pipe.execute()
        runs = [self._summary(key.removeprefix("run:"), *row) for key, row in zip(keys, rows, strict=True)]
        return sorted(runs, key=lambda r: r.created_at or "", reverse=True)

    def _summary(
        self, run_id: str, intent, status, created_at, agents, resumed_from, resumed_by, project_root
    ) -> RunSummary:
        try:
            agent_ids = [a["agent_id"] for a in json.loads(agents)]
            with redis_call():
                pipe = self._client.pipeline(transaction=False)
                for agent_id in agent_ids:
                    pipe.hget(node_key(run_id, agent_id), "status")
                statuses = pipe.execute()
            return RunSummary(
                run_id=run_id,
                intent=intent,
                status=status,
                created_at=created_at,
                agent_count=len(agent_ids),
                completed_count=statuses.count("completed"),
                resumed_from=resumed_from,
                resumed_by=resumed_by,
                project_root=project_root or None,
            )
        except (ValueError, KeyError, TypeError, ValidationError):
            logger.warning("run %s has unreadable data", run_id)
            return RunSummary(run_id=run_id, readable=False, project_root=project_root or None)

    def write_run(self, run_id: str, **fields: Any) -> None:
        self._write(run_id, run_key(run_id), fields)

    def add_revocation(self, run_id: str, revocation: ServerRevocation) -> None:
        """Add one line to the run's revoke history (Story 4.2), in one
        compare-and-set so two revokes never lose one another's line."""
        key = run_key(run_id)
        with redis_call():
            with self._client.pipeline() as pipe:
                while True:
                    try:
                        pipe.watch(key)
                        history = _revocations(pipe.hget(key, "revocations"), run_id)
                        history.append(revocation)
                        pipe.multi()
                        pipe.hset(key, mapping={"revocations": _REVOCATIONS.dump_json(history).decode()})
                        pipe.persist(key)
                        pipe.execute()
                        break
                    except redis.exceptions.WatchError:
                        continue
        self._announce(run_id)

    def write_node(self, run_id: str, agent_id: str, **fields: Any) -> None:
        self._write(run_id, node_key(run_id, agent_id), fields)

    def transitions(
        self,
        run_id: str,
        changes: dict[str, dict[str, Any]],
        *,
        only_if_open: str | None = None,
        only_if_status: str | None = None,
    ) -> list[str]:
        """Write to several agents in one transaction, skipping any that
        already have a terminal status, and return the ones written. With
        `only_if_open`, write nothing at all if that agent is terminal, or,
        with `only_if_status` too, if it doesn't have that status.

        A compare-and-set (WATCH/MULTI), so of a stop and a finish at the
        same moment exactly one wins. Each call leaves its own `write_id`:
        if the connection drops after Redis applied the write, redis-py
        reports a conflict, and the retry must recognise its own write
        instead of taking it for someone else's."""
        if only_if_status is not None and only_if_open is None:
            raise ValueError("only_if_status needs only_if_open")
        keys = {agent_id: node_key(run_id, agent_id) for agent_id in changes}
        write_id = uuid.uuid4().hex
        # One instant for every pause this write opens or closes.
        now = utc_now()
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
                        if only_if_status is not None and pipe.hget(keys[only_if_open], "status") != only_if_status:
                            pipe.unwatch()
                            return []
                        pauses = {
                            a: paused_fields(pipe.hget(keys[a], "pauses"), changes[a], now)
                            if "status" in changes[a]
                            else {}
                            for a in written
                        }
                        pipe.multi()
                        for agent_id in written:
                            pipe.hset(
                                keys[agent_id],
                                mapping=_encode({**changes[agent_id], **pauses[agent_id], "write_id": write_id}),
                            )
                            pipe.persist(keys[agent_id])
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
                        now = utc_now()
                        fields = {"status": new_status, "error": message, "finished_at": now, "kept_text": "", "question": "", "question_context": ""}
                        fields.update(paused_fields(pipe.hget(key, "pauses"), fields, now))
                        pipe.multi()
                        pipe.hset(key, mapping=_encode(fields))
                        pipe.persist(key)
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
                pipe.exists(f"plan:{run['plan_id']}")
                *nodes, plan_stored = pipe.execute()
            tokens = [_tokens(node) for node in nodes]
            views = [
                RunAgentView(
                    agent_id=agent["agent_id"],
                    responsibility=agent["responsibility"],
                    task_type=agent.get("task_type"),
                    depends_on=agent["depends_on"],
                    nodes=agent.get("nodes", []),
                    flight_path=agent.get("flight_path", []),
                    current_node=(node.get("current_node") or None) if node.get("status") != "completed" else None,
                    entered_nodes=json.loads(node["entered_nodes"]) if "entered_nodes" in node else [],
                    tool_calls=_json_list(node, "tool_calls", _TOOL_CALLS, run_id, agent["agent_id"]),
                    server_problems=_json_list(node, "server_problems", _PROBLEMS, run_id, agent["agent_id"]),
                    unavailable_servers=_json_list(node, "unavailable_servers", _UNAVAILABLE, run_id, agent["agent_id"]),
                    # Only while it executes: a list left by a crash never shows.
                    active_tool_calls=_json_list(node, "active_tool_calls", _ACTIVE, run_id, agent["agent_id"])
                    if node.get("status") == "executing"
                    else [],
                    status=node.get("status"),
                    result=node.get("result"),
                    error=node.get("error"),
                    trouble_reason=(node.get("trouble_reason") or None) if node.get("status") == "trouble" else None,
                    trouble_kind=(node.get("trouble_kind") or None) if node.get("status") == "trouble" else None,
                    question=(node.get("question") or None) if node.get("status") == "waiting_input" else None,
                    question_context=(node.get("question_context") or None) if node.get("status") == "waiting_input" else None,
                    setup=_setup(node, run_id, agent["agent_id"]),
                    thinking=node.get("thinking") or None,
                    thinking_available=node.get("thinking_available") != "False",
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cancelled_input_tokens=_optional_int(node.get("cancelled_input_tokens")),
                    cancelled_output_tokens=_optional_int(node.get("cancelled_output_tokens")),
                    kept_from=node.get("kept_from"),
                    file_fingerprints=json.loads(node["file_fingerprints"]) if "file_fingerprints" in node else None,
                    tokens_estimated=tokens_estimated,
                    started_at=node.get("started_at"),
                    finished_at=node.get("finished_at"),
                    pauses=_pauses(node.get("pauses")),
                    estimated_tokens=agent.get("estimated_tokens"),
                    estimated_duration_seconds=agent.get("estimated_duration_seconds"),
                )
                for agent, node, (input_tokens, output_tokens, tokens_estimated) in zip(
                    agents, nodes, tokens, strict=True
                )
            ]
            unfinished = run["status"] in TERMINAL_STATUSES and any(v.status != "completed" for v in views)
            has_plan = "plan" in run or bool(plan_stored)
            continued = "resumed_by" in run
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
                git_commit=run.get("git_commit"),
                git_dirty=run["git_dirty"] == "True" if "git_dirty" in run else None,
                project_root=run.get("project_root") or None,
                resumed_from=run.get("resumed_from"),
                resumed_by=run.get("resumed_by"),
                can_resume=unfinished and has_plan and not continued,
                resume_note=PLAN_GONE_MESSAGE if unfinished and not has_plan and not continued else None,
                server_time=utc_now(),
                revocations=_revocations(run.get("revocations"), run_id),
                agents=views,
            )
        except (ValueError, KeyError, TypeError, ValidationError) as exc:
            # json.JSONDecodeError and int() failures are ValueErrors.
            raise RunCorruptError(f"Run {run_id!r} has unreadable status data and can't be shown: {exc}") from exc
