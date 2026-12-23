"""Pydantic contract for the Meta-Planner (Story 2.1, extended in Story 2.2).

`DagBlueprint` is the exact shape `client.messages.parse()` is asked to fill
in (see `decompose.py`), mirroring the Settings Router's
`SettingsRouterOutput` precedent (`brain/settings_router/models.py`). Per
spec Boundaries: "`node_id`s are sanitized and dedup-checked server-side --
never trust the LLM's slug for uniqueness" -- the `node_id` (and any
`parent_id`/`depends_on` reference to it) on a parsed `AgentSpec` is treated
as an unvalidated hint only; `decompose.decompose_task()` overwrites every
`node_id` with a sanitized, deduped slug and remaps references accordingly
before returning. Story 2.2 extends this same treatment to each agent's
`Node.node_id`/`neighbors`, in that node's own per-agent namespace (Design
Notes: a node_id only needs to be unique within its own agent's `nodes`
list, never globally).

Design Notes: `AgentSpec.nodes` (Story 2.2) is the unified `Node` model --
per AD-2, one entity carries both context-graph fields (topic, source,
neighbors -- populated by the Meta-Planner at planning time) and
execution/telemetry fields (`status`, `telemetry`, `live_stream`,
`checkpoint_ref` -- left `None`, pre-provisioned for the Engine to write
later). The Meta-Planner never writes to the checkpoint store and never
sets execution fields itself (AD-8).
"""

from typing import Literal

from pydantic import BaseModel, Field, create_model, model_validator

from dynamic_tools.models import ServerSummary


class Node(BaseModel):
    """One subtopic node in an agent's context graph (Story 2.2).

    Context-graph fields (`topic`, `source`, `source_ref`, `neighbors`) are
    populated by the Meta-Planner at planning time. `required` (Story 2.3)
    is the semantic judgment call of whether the agent actually needs this
    node -- it has no default, so the LLM must always explicitly set it
    rather than silently omitting it and having that read as an implicit
    `false`. Execution/telemetry fields are pre-provisioned but left unset
    (`None`) here -- the Engine is the sole writer of `status` and the rest,
    once a run actually executes (AD-2/AD-8). This is the same `Node`
    entity, not a separate context-only type.
    """

    node_id: str = Field(
        description=(
            "A short, descriptive identifier for this node, unique within "
            "its own agent's nodes list only (naming hint, not "
            "guaranteed-unique -- sanitized server-side, mirroring "
            "AgentSpec.node_id)."
        )
    )
    topic: str = Field(description="Short, plain-language subtopic this node represents.")
    source: Literal["mcp", "local_docs", "codebase_file", "claude_context"] = Field(
        description=(
            "Where this node's context comes from. 'codebase_file' only "
            "when the project snapshot shows real source files to cite -- "
            "never invent a path for a new/empty codebase. 'mcp' only for "
            "an available server listed under 'Your MCP servers', named "
            "exactly in source_ref."
        )
    )
    source_ref: str | None = Field(
        default=None,
        description=(
            "A concrete reference for this node's source, e.g. a real "
            "relative file path when source='codebase_file', or the exact "
            "name of an available listed MCP server when source='mcp'. May be null "
            "for sources with no single concrete reference."
        ),
    )
    neighbors: list[str] = Field(
        default_factory=list,
        description=(
            "node_ids of topically-related nodes on this same agent. Every "
            "entry must be a node_id present elsewhere in this same "
            "agent's nodes list -- never a dangling reference."
        ),
    )
    required: bool = Field(
        description=(
            "Whether this agent actually needs this node to do its work "
            "(true) or it is merely supplementary (false). A judgment call "
            "per node; used as-is."
        ),
    )

    # Story 4.3a: why an mcp node's server is needed, in the planner's own
    # words: which missing capability it covers and what the agent will use
    # it for. Cleaned and capped server-side; None on other nodes.
    reason: str | None = Field(
        default=None,
        description=(
            "Only for an mcp node using a server under 'Servers found online': one "
            "short sentence on the capability it covers and what this agent uses it "
            "for. Null otherwise."
        ),
    )

    # Story 4.1a: the configured server an `mcp` node uses -- name, scope
    # and tools, never its configuration. Always server-filled.
    mcp_server: ServerSummary | None = Field(
        default=None, description="Server-filled. Always null from the Meta-Planner."
    )
    # Story 4.3d: an optional node the server added for another server
    # found for the same capability: the node_id of the recommended
    # server's row it is an alternative to. Never from the planner.
    alternative_of: str | None = Field(
        default=None, description="Server-filled. Always null from the Meta-Planner."
    )

    # Execution/telemetry fields (AD-2): pre-provisioned, always unset by
    # the Meta-Planner. The Engine (never the Brain) writes these once a
    # run executes (AD-8/AD-5). Kept loosely typed here -- the pinned
    # `TelemetryEvent`/status-enum contracts are introduced by the Engine
    # stories that actually write them.
    status: str | None = Field(default=None, description="Engine-owned. Always null from the Meta-Planner.")
    telemetry: dict | None = Field(default=None, description="Engine-owned. Always null from the Meta-Planner.")
    live_stream: dict | None = Field(default=None, description="Engine-owned. Always null from the Meta-Planner.")
    checkpoint_ref: str | None = Field(default=None, description="Engine-owned. Always null from the Meta-Planner.")

    @model_validator(mode="after")
    def _codebase_file_requires_source_ref(self) -> "Node":
        if self.source == "codebase_file" and not (self.source_ref or "").strip():
            raise ValueError("source_ref must be a non-empty string when source='codebase_file'")
        return self


# The kind of work an agent does (Story 3.3).
TaskType = Literal["coordinate", "research", "plan", "build", "test", "review", "document"]


class AgentSpec(BaseModel):
    """One agent in a decomposed task: the main orchestrator or one subagent."""

    node_id: str = Field(
        description="A short descriptive id, e.g. 'main_orchestrator'; only a hint, made unique server-side."
    )
    parent_id: str | None = Field(
        description="The node_id of this agent's coordinator; null for exactly one agent, the main orchestrator."
    )
    responsibility: str = Field(
        description="One-line, plain-language description of what this agent is responsible for."
    )
    # None only for plans and runs from before Story 3.3: a new plan must
    # name one (`PlannedAgent`).
    task_type: TaskType | None = Field(
        default=None, description="The kind of work this agent does."
    )
    depends_on: list[str] = Field(
        default_factory=list,
        description="node_ids of other agents in this response whose results this one needs; it starts after them.",
    )
    nodes: list[Node] = Field(
        default_factory=list,
        description="This agent's context graph: subtopic nodes it draws from, each with a source and same-agent neighbors.",
    )
    flight_path: list[str] = Field(
        default_factory=list,
        description=(
            "Server-computed (Story 2.3): ordered node_ids of this agent's "
            "required nodes only. Exists in this schema so the LLM's own "
            "value round-trips harmlessly, but `decompose_task` always "
            "overwrites it with `flight_path.select_flight_path`'s result "
            "-- never trust the LLM for this field."
        ),
    )
    estimated_tokens: int = Field(
        default=0,
        description=(
            "Server-computed: estimated input plus output tokens for this "
            "agent's call. Always overwritten by `estimate.estimate_plan` "
            "-- never trust the LLM for this field."
        ),
    )
    estimated_duration_seconds: float = Field(
        default=0.0,
        description=(
            "Server-computed: estimated duration of this agent's call. "
            "Always overwritten by `estimate.estimate_plan` -- never trust "
            "the LLM for this field."
        ),
    )
    estimated_cost_usd: float = Field(
        default=0.0,
        description=(
            "Server-computed: estimated dollar cost of this agent's call at "
            "the configured model's input and output prices. Always "
            "overwritten by `estimate.estimate_plan` -- never trust the LLM "
            "for this field."
        ),
    )


class DagBlueprint(BaseModel):
    """Top-level structured-output schema for one decomposition call."""

    intent: str = Field(description="The original developer intent this blueprint decomposes.")
    agents: list[AgentSpec] = Field(default_factory=list)
    aggregate_estimated_tokens: int = Field(
        default=0,
        description=(
            "Server-computed: sum of every agent's own estimated_tokens. "
            "Always overwritten by `estimate.estimate_plan` -- never trust the LLM for this field."
        ),
    )
    aggregate_estimated_duration_seconds: float = Field(
        default=0.0,
        description=(
            "Server-computed: the longest chain of estimated_duration_seconds "
            "through depends_on, since independent agents run in parallel. "
            "Always overwritten by `estimate.estimate_plan` -- never trust the LLM for this field."
        ),
    )
    aggregate_estimated_cost_usd: float = Field(
        default=0.0,
        description=(
            "Server-computed: sum of every agent's own estimated_cost_usd. "
            "Always overwritten by `estimate.estimate_plan` -- never trust the LLM for this field."
        ),
    )
    # Story 4.3e: the service chosen per missing capability. Server-filled.
    service_choices: list["ServiceChoice"] = Field(
        default_factory=list, description="Server-filled. Always empty from the Meta-Planner."
    )


class PlannedAgent(AgentSpec):
    """What the planner must produce: an agent with a task type."""

    task_type: TaskType = Field(description="The kind of work this agent does.")


class ServiceCandidate(BaseModel):
    """Story 4.3e: one service that could provide a missing capability."""

    service: str = Field(description="The service's name as one lower-case word, e.g. 'notion'.")
    reason: str = Field(default="", description="One short line: why it fits.")


class FallsShort(BaseModel):
    """Story 4.4: one of the developer's servers meant for a capability
    that lacks what the task needs from it."""

    server: str = Field(description="Its exact name.")
    missing: str = Field(description="What it lacks, a short phrase.")


class MissingCapability(BaseModel):
    """Story 4.3e: a capability the task needs from an outside service that
    none of the developer's servers provides. Sanitised server-side; only
    these words are ever looked up."""

    need: str = Field(description="One generic word, e.g. 'notes', 'messaging'.")
    named_service: str | None = Field(
        default=None, description="The service the developer named for it, as one word; else null."
    )
    candidates: list[ServiceCandidate] = Field(
        default_factory=list,
        description="Up to 4 services, best first; only the named one if named.",
    )
    # Story 4.4: what a custom server for it would need, and a server of
    # the developer's own that falls short of it.
    tools_needed: list[str] = Field(default_factory=list, description="Up to 5 short tool phrases.")
    falls_short: FallsShort | None = None


class ServiceMention(BaseModel):
    """A service the plan considered: its word and its title. `checked` is
    False when no one could say whether it has an official server (the
    registry was off, down, or the word too short to search)."""

    service: str
    title: str
    checked: bool = True


class ServiceChoice(BaseModel):
    """Story 4.3e, server-filled: for one missing capability, the service
    chosen and why. `server` is the name of its official server, or None:
    then a custom FastMCP server will be built for its API (Story 4.4),
    and Pre-Flight shows a placeholder row. `without_official` are the
    other services considered that have no official server."""

    need: str
    service: str
    title: str
    named: bool = False
    server: str | None = None
    reason: str
    without_official: list[ServiceMention] = Field(default_factory=list)
    # Story 4.4: the custom FastMCP server built for this capability (its
    # name), or why none was: `custom_problem` (the build failed) or
    # `custom_off` (Settings). `falls_short`: one of the developer's own
    # servers was passed over for it, and what it lacks (cleaned).
    custom_server: str | None = None
    custom_problem: str | None = None
    custom_off: bool = False
    falls_short: FallsShort | None = None


class PlannerOutput(DagBlueprint):
    agents: list[PlannedAgent]
    # Story 4.3e: per capability the task needs from an outside service, the
    # services that could provide it. Sanitised server-side; never stored
    # with the plan.
    capabilities: list[MissingCapability] = Field(
        default_factory=list,
        description=(
            "Only for what the task needs from an outside service that none of the listed MCP "
            "servers provides, at most 4. Words only: never a project, file, person or code."
        ),
    )


# --- what Claude is asked to write ---------------------------------------------
#
# The planner reply schema holds only the fields the planner itself writes.
# Every other field (estimates, flight paths, the MCP server summary, run
# state) is filled in on the server afterwards. Sending the full models as the
# structured-output schema made the compiled grammar too large for the API
# ("The compiled grammar is too large"), and it would grow with every
# server-side field. Field descriptions carry over from the models above.

_NODE_FIELDS = ("node_id", "topic", "source", "source_ref", "neighbors", "required", "reason")
_AGENT_FIELDS = ("node_id", "parent_id", "responsibility", "task_type", "depends_on", "nodes")
_PLAN_FIELDS = ("intent", "agents", "capabilities")


def _reply_model(
    name: str, model: type[BaseModel], fields: tuple[str, ...], doc: str, overrides: dict | None = None
) -> type[BaseModel]:
    """A model with only `fields` of `model` that it actually has, each with
    its own annotation (or the override) and its Field info (description,
    default). `doc` is a short description of its own: the models'
    docstrings are about the server, not for the planner, and would only
    grow the grammar."""
    overrides = overrides or {}
    kept = {
        field: (overrides.get(field, model.model_fields[field].annotation), model.model_fields[field])
        for field in fields
        if field in model.model_fields
    }
    return create_model(name, __doc__=doc, **kept)


PlannerReplyNode = _reply_model("PlannerReplyNode", Node, _NODE_FIELDS, "One subtopic node in an agent's context graph.")
PlannerReplyAgent = _reply_model(
    "PlannerReplyAgent", PlannedAgent, _AGENT_FIELDS, "One agent of the plan.", {"nodes": list[PlannerReplyNode]}
)
PlannerReplyCandidate = _reply_model(
    "PlannerReplyCandidate", ServiceCandidate, ("service", "reason"), "A service that could do it."
)
PlannerReplyFallsShort = _reply_model("PlannerReplyFallsShort", FallsShort, ("server", "missing"), "Your server lacking it.")
PlannerReplyCapability = _reply_model(
    "PlannerReplyCapability",
    MissingCapability,
    ("need", "named_service", "candidates", "tools_needed", "falls_short"),
    "A missing capability.",
    {"candidates": list[PlannerReplyCandidate], "falls_short": PlannerReplyFallsShort | None},
)
PlannerReply = _reply_model(
    "PlannerReply",
    PlannerOutput,
    _PLAN_FIELDS,
    "The plan.",
    {"agents": list[PlannerReplyAgent], "capabilities": list[PlannerReplyCapability]},
)


def planner_output_from_reply(reply: BaseModel) -> "PlannerOutput":
    """The full plan model from Claude's slim reply; server-filled fields take
    their defaults and are set later."""
    return PlannerOutput.model_validate(reply.model_dump())


DagBlueprint.model_rebuild()
PlannerOutput.model_rebuild()
