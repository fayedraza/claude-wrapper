"""Run provisioning and lookup (Story 3.1b).

`start_run` loads the stored plan, applies the Pre-Flight decisions to it,
provisions the run in the mirror, and hands the dispatch to `launch`
(a background thread in the Gateway). One run per plan: starting a plan
that already started returns the existing `run_id`. `get_run` reads only
the mirror.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from pathlib import Path

import redis
from langgraph.checkpoint.base import BaseCheckpointSaver

from brain.claude_model import ResolvedModel
from brain.meta_planner.preflight import PreflightDecision, apply_decisions

from .agent_call import AgentClientFactory
from .dispatch import execute_run, settle_unfinished
from .mirror import CHECKPOINT_TTL_SECONDS, Mirror, run_key, utc_now
from .models import RunAgentView, RunSummary, RunView
from .plan_store import load_plan, load_resume_note
from .resume import agents_to_run, with_kept_agents
from .stop import RunControl, register, unregister
from .store import redis_call

Launcher = Callable[[Callable[[], object]], None]

LAUNCH_FAILED_MESSAGE = "The run could not be started"

# The one sanctioned in-memory state: background task handles.
_run_threads: set[threading.Thread] = set()


def launch_in_thread(task: Callable[[], object]) -> None:
    thread = threading.Thread(target=task, name="engine-run", daemon=True)
    # Drop finished handles so the registry doesn't grow unbounded.
    _run_threads.difference_update({t for t in _run_threads if not t.is_alive()})
    _run_threads.add(thread)
    thread.start()


def _plan_run_key(plan_id: str) -> str:
    return f"plan:{plan_id}:run"


def _fail_if_provisioned(redis_client: redis.Redis, mirror: Mirror, run_id: str, message: str) -> None:
    if redis_client.exists(run_key(run_id)):
        mirror.write_run(run_id, status="failed", error=message, finished_at=utc_now())


def start_run(
    plan_id: str,
    decisions: list[PreflightDecision],
    *,
    redis_client: redis.Redis,
    project_root: Path,
    model: ResolvedModel,
    make_client: AgentClientFactory,
    checkpointer: BaseCheckpointSaver,
    launch: Launcher = launch_in_thread,
) -> str:
    plan = load_plan(redis_client, plan_id)
    with redis_call():
        existing = redis_client.get(_plan_run_key(plan_id))
    if existing:
        return existing
    mirror = Mirror(redis_client)
    note = load_resume_note(redis_client, plan_id)
    approved = apply_decisions(agents_to_run(plan, note), decisions, project_root)
    source: RunView | None = None
    kept: list[RunAgentView] = []
    if note is not None:
        source = mirror.read_run(note.run_id)
        if source.resumed_by:
            return source.resumed_by
        approved = with_kept_agents(approved, plan, source)
        kept = [a for a in source.agents if a.agent_id in note.kept]

    run_id = uuid.uuid4().hex
    with redis_call():
        claimed = redis_client.set(_plan_run_key(plan_id), run_id, nx=True, ex=CHECKPOINT_TTL_SECONDS)
    if not claimed:
        # Another request started this plan between our check and claim.
        with redis_call():
            return redis_client.get(_plan_run_key(plan_id)) or run_id

    try:
        winner = mirror.provision_run(
            run_id,
            plan_id,
            approved,
            model.model,
            model.source,
            plan=plan,
            source=source,
            kept=kept,
        )
        if winner != run_id:
            # Someone else continued it first: theirs is the one to open.
            with redis_call():
                redis_client.set(_plan_run_key(plan_id), winner, ex=CHECKPOINT_TTL_SECONDS)
            return winner
    except Exception as exc:
        # Release the claim so the plan can be started again. If the run was
        # saved after all (only Redis's reply was lost), nothing is working
        # on it, so don't leave it looking active. All best effort.
        message = f"{LAUNCH_FAILED_MESSAGE}: {exc}"
        for cleanup in (
            lambda: redis_client.delete(_plan_run_key(plan_id)),
            lambda: _fail_if_provisioned(redis_client, mirror, run_id, message),
        ):
            try:
                with redis_call():
                    cleanup()
            except Exception:  # noqa: BLE001
                pass
        raise

    control = RunControl(a.node_id for a in approved.agents)

    def execute() -> None:
        try:
            execute_run(
                run_id,
                approved,
                model=model,
                project_root=project_root,
                make_client=make_client,
                mirror=mirror,
                checkpointer=checkpointer,
                control=control,
                kept_results={a.agent_id: a.result or "" for a in kept},
            )
        finally:
            unregister(run_id)

    register(run_id, control)
    try:
        launch(execute)
    except Exception as exc:
        unregister(run_id)
        message = f"{LAUNCH_FAILED_MESSAGE}: {exc}"
        settle_unfinished(run_id, approved, mirror, message)
        try:
            mirror.write_run(run_id, status="failed", finished_at=utc_now())
        except Exception:  # noqa: BLE001
            pass
        raise
    return run_id


def get_run(redis_client: redis.Redis, run_id: str) -> RunView:
    return Mirror(redis_client).read_run(run_id)


def list_runs(redis_client: redis.Redis) -> list[RunSummary]:
    return Mirror(redis_client).list_runs()
