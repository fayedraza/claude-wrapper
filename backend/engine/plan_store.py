"""Server-side plan store (Story 3.1b).

Decompose saves the blueprint here under a `plan_id`; the Pre-Flight
checklist and run start work only from this stored copy, never from a
blueprint sent back by the browser. Plans expire after 24 hours.
"""

from __future__ import annotations

import uuid

import redis

from brain.meta_planner.models import DagBlueprint

from .errors import PlanNotFoundError
from .store import redis_call

PLAN_TTL_SECONDS = 24 * 60 * 60


def _plan_key(plan_id: str) -> str:
    return f"plan:{plan_id}"


def save_plan(client: redis.Redis, blueprint: DagBlueprint) -> str:
    plan_id = uuid.uuid4().hex
    with redis_call():
        client.set(_plan_key(plan_id), blueprint.model_dump_json(), ex=PLAN_TTL_SECONDS)
    return plan_id


def load_plan(client: redis.Redis, plan_id: str) -> DagBlueprint:
    with redis_call():
        raw = client.get(_plan_key(plan_id))
    if raw is None:
        raise PlanNotFoundError(f"Plan {plan_id!r} was not found or has expired. Plan the task again.")
    return DagBlueprint.model_validate_json(raw)
