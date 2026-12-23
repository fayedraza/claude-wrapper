"""Server-side plan store (Story 3.1b).

Decompose saves the blueprint here under a `plan_id`; the Pre-Flight
checklist and run start work only from this stored copy, never from a
blueprint sent back by the browser. Plans expire after 24 hours; a run
keeps its own copy of the plan it started from. A plan that continues an
earlier run carries a `ResumeNote`. Story 4.3a: a plan keeps notes on what
its MCP Registry search came to. Each plan also keeps the project folder
it was made in (Story 1.5a), so Pre-Flight and the run use that project
even if the developer switches meanwhile.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import redis

from brain.meta_planner.models import DagBlueprint
from dynamic_tools.models import ServerTool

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


def _notes_key(plan_id: str) -> str:
    return f"plan:{plan_id}:registry-notes"


def new_plan_id() -> str:
    return uuid.uuid4().hex


def save_plan(
    client: redis.Redis,
    blueprint: DagBlueprint,
    *,
    resume: ResumeNote | None = None,
    project_root: Path | None = None,
    registry_notes: list[str] | None = None,
    plan_id: str | None = None,
) -> str:
    """Store a plan; returns its id. Story 4.4: `plan_id` may be chosen
    beforehand (custom servers are built for it while planning)."""
    plan_id = plan_id or new_plan_id()
    with redis_call():
        # Story 4.3a: what planning's MCP Registry search came to.
        if registry_notes:
            client.set(_notes_key(plan_id), json.dumps(registry_notes), ex=PLAN_TTL_SECONDS + 60)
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


def load_registry_notes(client: redis.Redis, plan_id: str) -> list[str]:
    """What planning's MCP Registry search came to, for Pre-Flight."""
    with redis_call():
        raw = client.get(_notes_key(plan_id))
    try:
        notes = json.loads(raw) if raw else []
    except ValueError:
        return []
    return [n for n in notes if isinstance(n, str)] if isinstance(notes, list) else []


def _found_tools_key(plan_id: str) -> str:
    return f"plan:{plan_id}:found-tools"


def save_found_tools(client: redis.Redis, plan_id: str, server: str, tools: list[ServerTool]) -> None:
    """Story 4.3a: the tools a found server listed when it was ticked in
    Pre-Flight, kept with the plan (same lifetime), so the run offers only
    the ones ticked even after a backend restart."""
    key = _found_tools_key(plan_id)
    with redis_call():
        client.hset(key, mapping={server: json.dumps([t.model_dump() for t in tools])})
        client.expire(key, PLAN_TTL_SECONDS + 60)


def load_found_tools(client: redis.Redis, plan_id: str) -> dict[str, list[ServerTool]]:
    """Every found server's Pre-Flight listing for a plan, by server name.
    Unreadable entries count as never listed."""
    with redis_call():
        raw = client.hgetall(_found_tools_key(plan_id)) or {}
    listings: dict[str, list[ServerTool]] = {}
    for server, value in raw.items():
        try:
            listings[server] = [ServerTool.model_validate(t) for t in json.loads(value)]
        except (ValueError, TypeError):
            continue
    return listings


def _sign_in_key(plan_id: str) -> str:
    return f"plan:{plan_id}:sign-in"


def save_sign_in_needed(client: redis.Redis, plan_id: str, server: str) -> None:
    """Story 4.3d: listing a found server for this plan asked for a sign-in.
    Kept with the plan (same lifetime), so after a restart, or once the
    in-memory listing expires, it isn't asked again; Story 4.3f: approved,
    it signs you in during the run."""
    key = _sign_in_key(plan_id)
    with redis_call():
        client.hset(key, mapping={server: "1"})
        client.expire(key, PLAN_TTL_SECONDS + 60)


def load_sign_in_needed(client: redis.Redis, plan_id: str) -> set[str]:
    """The found servers of a plan that asked for a sign-in, by name."""
    with redis_call():
        raw = client.hgetall(_sign_in_key(plan_id)) or {}
    return {str(server) for server in raw}
