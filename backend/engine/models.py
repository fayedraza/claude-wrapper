"""Engine-facing data shapes (Story 3.1b)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from brain.meta_planner.models import DagBlueprint, Node
from brain.meta_planner.preflight import PreflightDecision

# Architecture status enum. Only the Engine writes it. An agent that hasn't
# started has no status at all (the UI shows it as "planned").
AgentStatus = Literal["waiting_input", "executing", "trouble", "completed", "cancelled", "failed"]
TERMINAL_STATUSES: frozenset[str] = frozenset({"completed", "cancelled", "failed"})


class PlannedBlueprint(DagBlueprint):
    """A decomposed blueprint plus the id it is stored under server-side."""

    plan_id: str


class StartRunRequest(BaseModel):
    plan_id: str
    decisions: list[PreflightDecision]


class StartRunResponse(BaseModel):
    run_id: str


class RunAgentView(BaseModel):
    agent_id: str
    responsibility: str
    depends_on: list[str]
    # The approved context the agent uses. Empty for runs started before
    # Story 3.2.
    nodes: list[Node] = []
    status: AgentStatus | None = None
    result: str | None = None
    error: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    # Spent on work that was stopped and discarded; never part of the totals
    # above. Output is a lower bound when the reply was cut short.
    cancelled_input_tokens: int | None = None
    cancelled_output_tokens: int | None = None
    started_at: str | None = None
    finished_at: str | None = None


class RunView(BaseModel):
    run_id: str
    plan_id: str
    intent: str
    model: str
    # Where the model was configured (env var, settings file, or default).
    model_source: str | None = None
    status: AgentStatus
    created_at: str
    finished_at: str | None = None
    # Why the run ended early, when the engine (not an agent) ended it.
    error: str | None = None
    agents: list[RunAgentView]
