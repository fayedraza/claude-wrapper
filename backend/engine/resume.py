"""Continue an unfinished run as a new one (Story 3.10).

Resuming never touches the old run beyond linking to its successor. It
makes an ordinary plan, with a note of which agents keep their results from
the old run, and that plan goes through Pre-Flight and `start_run` like any
other. Only agents that will run are shown for approval.
"""

from __future__ import annotations

from pathlib import Path

import redis

from brain.meta_planner.estimate import estimate_plan, with_aggregates
from brain.meta_planner.models import DagBlueprint

from .agent_call import fingerprint
from .errors import RunNotResumableError
from .mirror import Mirror
from .models import (
    PlannedBlueprint,
    ResumeAgent,
    ResumeNote,
    ResumePreview,
    RunAgentView,
    RunView,
)
from .plan_store import load_plan, save_plan

NOT_COMPLETED_REASONS = {
    "failed": "It failed",
    "cancelled": "It was stopped or not run",
}


def original_plan(client: redis.Redis, run: RunView) -> DagBlueprint:
    """The full plan a run came from, before any access was decided."""
    stored = Mirror(client).read_plan(run.run_id)
    # Runs from before Story 3.10 don't carry their plan.
    return stored or load_plan(client, run.plan_id)


def _resumable_run(client: redis.Redis, run_id: str) -> RunView:
    run = Mirror(client).read_run(run_id)
    if run.resumed_by:
        raise RunNotResumableError("This run was already continued in a newer run.")
    if not run.can_resume:
        raise RunNotResumableError(run.resume_note or "This run has nothing left to resume.")
    return run


def _changed_files(agent: RunAgentView, project_root: Path) -> list[str]:
    recorded = agent.file_fingerprints or {}
    return [path for path, before in recorded.items() if fingerprint(project_root, path) != before]


def _reasons_to_run(run: RunView, rerun: set[str]) -> dict[str, str]:
    """Why each agent that will run has to: it didn't complete, the user
    asked, or something it depends on runs again."""
    reasons: dict[str, str] = {}
    for agent in run.agents:
        if agent.status != "completed":
            reasons[agent.agent_id] = NOT_COMPLETED_REASONS.get(agent.status or "", "It did not finish")
        elif agent.agent_id in rerun:
            reasons[agent.agent_id] = "You chose to run it again"
    while True:
        new = {
            a.agent_id: f"It depends on {dep}, which runs again"
            for a in run.agents
            if a.agent_id not in reasons
            for dep in a.depends_on
            if dep in reasons
        }
        if not new:
            return reasons
        reasons |= new


def preview_resume(client: redis.Redis, run_id: str, rerun: set[str], project_root: Path) -> ResumePreview:
    """What resuming would keep and run. Starts and saves nothing."""
    run = _resumable_run(client, run_id)
    reasons = _reasons_to_run(run, rerun)
    return ResumePreview(
        run_id=run_id,
        agents=[
            ResumeAgent(
                agent_id=agent.agent_id,
                runs=agent.agent_id in reasons,
                reason=reasons.get(agent.agent_id),
                completed=agent.status == "completed",
                changed_files=_changed_files(agent, project_root) if agent.status == "completed" else [],
                changes_unknown=agent.status == "completed" and agent.file_fingerprints is None,
            )
            for agent in run.agents
        ],
    )


def plan_resume(client: redis.Redis, run_id: str, rerun: set[str], project_root: Path, model: str) -> PlannedBlueprint:
    """Save a plan that continues the run, in `project_root` (the run's own
    project). Returns only the agents that will
    run, which is what Pre-Flight then asks about, estimated for `model`
    with the kept agents' real results as their dependents' input."""
    run = _resumable_run(client, run_id)
    reasons = _reasons_to_run(run, rerun)
    plan = original_plan(client, run)
    note = ResumeNote(run_id=run_id, kept=[a.agent_id for a in run.agents if a.agent_id not in reasons])
    # The continuing plan runs in the project of the run it continues.
    plan_id = save_plan(client, plan, resume=note, project_root=project_root)
    estimated = estimate_plan(agents_to_run(plan, note), project_root, model, kept_results(run, note), planned=plan)
    return PlannedBlueprint(**estimated.model_dump(), plan_id=plan_id)


def kept_results(source: RunView | None, note: ResumeNote | None) -> dict[str, str | None]:
    """The results of the agents a resumed run keeps, by agent id: None
    for one whose result is missing."""
    if source is None or note is None:
        return {}
    results: dict[str, str | None] = dict.fromkeys(note.kept)
    results |= {a.agent_id: a.result for a in source.agents if a.agent_id in note.kept}
    return results


def agents_to_run(plan: DagBlueprint, note: ResumeNote | None) -> DagBlueprint:
    """The part of a plan that will run: all of it, unless it resumes. Its
    estimates are the plan's own; `estimate_plan` them again with the kept
    results to count those at their real length."""
    if note is None:
        return plan
    return with_aggregates(plan.model_copy(update={"agents": [a for a in plan.agents if a.node_id not in note.kept]}))


def with_kept_agents(approved: DagBlueprint, plan: DagBlueprint, source: RunView) -> DagBlueprint:
    """Put kept agents back into an approved plan, in the plan's order, with
    the context they actually used in the source run."""
    running = {a.node_id: a for a in approved.agents}
    used = {a.agent_id: a.nodes for a in source.agents}
    return approved.model_copy(
        update={
            "agents": [
                running.get(a.node_id) or a.model_copy(update={"nodes": used.get(a.node_id, [])}) for a in plan.agents
            ]
        }
    )
