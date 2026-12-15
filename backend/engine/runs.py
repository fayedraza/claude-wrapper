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
from .mirror import MIRROR_TTL_SECONDS, Mirror, utc_now
from .models import RunView
from .plan_store import load_plan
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
    approved = apply_decisions(plan, decisions, project_root)

    run_id = uuid.uuid4().hex
    with redis_call():
        claimed = redis_client.set(_plan_run_key(plan_id), run_id, nx=True, ex=MIRROR_TTL_SECONDS)
    if not claimed:
        # Another request started this plan between our check and claim.
        with redis_call():
            return redis_client.get(_plan_run_key(plan_id)) or run_id

    mirror = Mirror(redis_client)
    try:
        mirror.provision_run(run_id, plan_id, approved, model.model, model.source)
    except Exception:
        # Release the claim so the plan can be started again.
        try:
            with redis_call():
                redis_client.delete(_plan_run_key(plan_id))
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
