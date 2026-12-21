"""Server-side plan store (Story 3.1b).

Decompose saves the blueprint here under a `plan_id`; the Pre-Flight
checklist and run start work only from this stored copy, never from a
blueprint sent back by the browser. Plans expire after 24 hours; a run
keeps its own copy of the plan it started from. A plan that continues an
earlier run carries a `ResumeNote`. Each plan also keeps the project folder
it was made in (Story 1.5a), so Pre-Flight and the run use that project
even if the developer switches meanwhile.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import redis

from brain.meta_planner.models import DagBlueprint

from .errors import PlanNotFoundError
from .models import ResumeNote
from .store import redis_call

PLAN_TTL_SECONDS = 24 * 60 * 60


def _plan_key(plan_id: str) -> str:
    return f"plan:{plan_id}"


def _resume_key(plan_id: str) -> str:
    return f"plan:{plan_id}:resume"


def _project_key(plan_id: str) -> str:
    return f"plan:{plan_id}:project"


def save_plan(
    client: redis.Redis,
    blueprint: DagBlueprint,
    *,
    resume: ResumeNote | None = None,
    project_root: Path | None = None,
) -> str:
    plan_id = uuid.uuid4().hex
    with redis_call():
        # The note and project first: a plan must never be found without them.
        if project_root is not None:
            client.set(_project_key(plan_id), str(project_root.resolve()), ex=PLAN_TTL_SECONDS + 60)
        if resume is not None:
            client.set(_resume_key(plan_id), resume.model_dump_json(), ex=PLAN_TTL_SECONDS + 60)
        client.set(_plan_key(plan_id), blueprint.model_dump_json(), ex=PLAN_TTL_SECONDS)
    return plan_id


def load_plan(client: redis.Redis, plan_id: str) -> DagBlueprint:
    with redis_call():
        raw = client.get(_plan_key(plan_id))
    if raw is None:
        raise PlanNotFoundError(f"Plan {plan_id!r} was not found or has expired. Plan the task again.")
    return DagBlueprint.model_validate_json(raw)


def load_resume_note(client: redis.Redis, plan_id: str) -> ResumeNote | None:
    with redis_call():
        raw = client.get(_resume_key(plan_id))
    return None if raw is None else ResumeNote.model_validate_json(raw)


def load_plan_project(client: redis.Redis, plan_id: str) -> Path | None:
    """The project a plan was made in; None for plans from before Story 1.5a."""
    with redis_call():
        raw = client.get(_project_key(plan_id))
    return Path(raw) if raw else None
