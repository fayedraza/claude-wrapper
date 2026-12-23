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

from dynamic_tools.runtime import approved_servers

from .agent_call import AgentClientFactory
from .dispatch import execute_run, settle_unfinished
from .errors import StoreUnavailableError
from .git_state import git_state
from .mirror import CHECKPOINT_TTL_SECONDS, Mirror, run_key, utc_now
from .models import RunAgentView, RunList, RunSummary, RunView
from .plan_store import load_found_tools, load_plan, load_resume_note, load_sign_in_needed
from .resume import agents_to_run, kept_results, with_kept_agents
from .saved_runs import list_saved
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
    # A resumed run's kept results are part of its agents' estimates.
    source = mirror.read_run(note.run_id) if note is not None else None
    approved = apply_decisions(
        agents_to_run(plan, note),
        decisions,
        project_root,
        model=model.model,
        kept_results=kept_results(source, note),
        planned=plan,
        # Story 4.3a: the tools found servers listed when ticked, kept
        # with the plan so a restart doesn't lose them.
        found_tools=load_found_tools(redis_client, plan_id),
        # Story 4.3d: one that asked for a sign-in can't be approved.
        needs_sign_in=load_sign_in_needed(redis_client, plan_id),
    )
    kept: list[RunAgentView] = []
    if source is not None and note is not None:
        if source.resumed_by:
            return source.resumed_by
        approved = with_kept_agents(approved, plan, source)
        kept = [a for a in source.agents if a.agent_id in note.kept]

    # Before claiming the plan: it takes a moment, and a claimed run that
    # isn't stored yet would be reported as missing.
    git = git_state(project_root)
    run_id = uuid.uuid4().hex
    with redis_call():
        claimed = redis_client.set(_plan_run_key(plan_id), run_id, nx=True, ex=CHECKPOINT_TTL_SECONDS)
    if not claimed:
        # Another request started this plan between our check and claim.
        with redis_call():
            return redis_client.get(_plan_run_key(plan_id)) or run_id

    # Story 4.2: registered before the run is visible, so a revoke of it
    # always finds its lock and its agents.
    control = RunControl(
        (a.node_id for a in approved.agents),
        project_root=_resolved(project_root),
        servers={a.node_id: {(s.name, s.scope) for s in approved_servers(a)} for a in approved.agents},
    )
    register(run_id, control)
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
            git=git,
            project_root=str(_resolved(project_root)),
        )
        if winner != run_id:
            unregister(run_id)
            # Someone else continued it first: theirs is the one to open.
            with redis_call():
                redis_client.set(_plan_run_key(plan_id), winner, ex=CHECKPOINT_TTL_SECONDS)
            return winner
    except Exception as exc:
        unregister(run_id)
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


def _resolved(path: str | Path) -> Path:
    try:
        return Path(path).resolve()
    except (OSError, RuntimeError):
        return Path(path)


def in_project(run: RunSummary, project_root: Path) -> bool:
    """Whether a stored run belongs in this project's list, comparing
    resolved paths. Runs from before Story 1.5a don't know their project,
    so they show in every one."""
    return not run.project_root or _resolved(run.project_root) == _resolved(project_root)


def list_all_runs(redis_client: redis.Redis, project_root: Path) -> RunList:
    """The project's runs in Redis and runs saved in the project, as one
    list, newest first and unreadable ones last. Saved runs are listed even
    when Redis is down."""
    saved = list_saved(project_root)
    store_error = None
    try:
        stored = [r for r in list_runs(redis_client) if in_project(r, project_root)]
    except StoreUnavailableError as exc:
        stored, store_error = [], str(exc)
    folders = {r.run_id: r.saved_in for r in saved if r.readable}
    here = {r.run_id for r in stored}
    for run in stored:
        # An unreadable one here says nothing about the saved copy.
        run.saved_in = folders.get(run.run_id) if run.readable else None
    runs = stored + [r for r in saved if not r.readable or r.run_id not in here]
    return RunList(runs=sorted(runs, key=lambda r: r.created_at or "", reverse=True), store_error=store_error)
