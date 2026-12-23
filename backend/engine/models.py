"""Engine-facing data shapes (Story 3.1b)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

from brain.meta_planner.models import DagBlueprint, Node, TaskType
from brain.meta_planner.preflight import PreflightDecision
from dynamic_tools.models import SetupNeed

from .secret_scan import SecretFinding

# Architecture status enum. Only the Engine writes it. An agent that hasn't
# started has no status at all (the UI shows it as "planned").
AgentStatus = Literal["waiting_input", "executing", "trouble", "completed", "cancelled", "failed"]
TERMINAL_STATUSES: frozenset[str] = frozenset({"completed", "cancelled", "failed"})
# Statuses in which an agent waits on the developer: a decision in trouble
# (Story 3.7) or an answer to its question (Story 3.8, `waiting_input`, which
# the engine writes only for a question). Entering one opens a pause;
# leaving it, or finishing, closes the pause.
PAUSE_STATUSES: frozenset[str] = frozenset({"trouble", "waiting_input"})


class PlannedBlueprint(DagBlueprint):
    """A decomposed blueprint plus the id it is stored under server-side."""

    plan_id: str


class StartRunRequest(BaseModel):
    plan_id: str
    decisions: list[PreflightDecision]


class StartRunResponse(BaseModel):
    run_id: str


class ResumeNote(BaseModel):
    """Stored with a plan that continues an earlier run."""

    run_id: str
    # Agents whose results are reused instead of running again.
    kept: list[str]


class ResumeRequest(BaseModel):
    # Completed agents the user wants to run again.
    rerun: list[str] = []


class ResumeAgent(BaseModel):
    agent_id: str
    runs: bool
    # Why it runs; None when its result is kept.
    reason: str | None = None
    completed: bool
    changed_files: list[str] = []
    # It ran before file fingerprints were recorded.
    changes_unknown: bool = False


class ResumePreview(BaseModel):
    run_id: str
    agents: list[ResumeAgent]


class SavedFile(BaseModel):
    path: str
    bytes: int


class SavePreview(BaseModel):
    """What saving a run would write (Story 3.11). Writes nothing."""

    folder: str
    # True when this run is already saved there.
    updating: bool
    # With likely secrets hidden.
    files: list[SavedFile]
    secrets: list[SecretFinding]
    # Plain notes about what the files hold (Story 4.1b: tool calls).
    notes: list[str] = []


class SaveRequest(BaseModel):
    hide_secrets: bool = True


class SaveResponse(BaseModel):
    folder: str


class RunSummary(BaseModel):
    """One line of the Runs list."""

    run_id: str
    # False when the stored run can't be read; the fields below are then empty.
    readable: bool = True
    intent: str = ""
    status: AgentStatus | None = None
    created_at: str | None = None
    agent_count: int = 0
    completed_count: int = 0
    resumed_from: str | None = None
    resumed_by: str | None = None
    # The folder it is saved in, if it is.
    saved_in: str | None = None
    # Why it can't be read, when known.
    problem: str | None = None
    # The project folder it ran in (Story 1.5a); None for older runs.
    project_root: str | None = None


class RunList(BaseModel):
    runs: list[RunSummary]
    # Set when only saved runs could be listed, because Redis is down.
    store_error: str | None = None


# Most context-node entries kept for one agent; later ones aren't recorded.
MAX_ENTERED_NODES = 1000


class EnteredNode(BaseModel):
    """A context node an agent reported starting to work from (Story 3.4)."""

    node_id: str
    at: str


# ok / error: it ran (or its server wasn't running). refused: never run (an
# unknown tool, invalid input, over the limit), and not counted. cancelled:
# stopped by you while it ran, so it may have run.
ToolCallOutcome = Literal["ok", "error", "refused", "cancelled"]


class ToolCallRecord(BaseModel):
    """One MCP tool call an agent made (Story 4.1b). Summaries are short and
    scrubbed of the server's configured secrets."""

    # The server's name; empty when the agent named a tool it wasn't given.
    server: str
    tool: str
    # As approved in Pre-Flight: the tool isn't declared read-only.
    can_make_changes: bool = False
    input_summary: str
    outcome: ToolCallOutcome
    result_summary: str
    duration_seconds: float
    at: str


class ActiveToolCall(BaseModel):
    """An MCP tool call running now (Story 4.1c). Live only: shown while
    the agent executes, never saved in run files."""

    model_config = ConfigDict(extra="forbid")

    server: str
    tool: str
    can_make_changes: bool = False
    started_at: str


# Why a server wasn't available to an agent's current or last call.
# Story 4.3a: `skipped`, a found server the developer chose to go on without.
# Story 4.2: `revoked`, one you revoked during the run.
UnavailableReason = Literal["failed_to_start", "not_configured", "moved_scope", "stopped", "skipped", "revoked"]


class UnavailableServer(BaseModel):
    """A server an agent's current or last call couldn't use (Story 4.1c).
    The matching text is in `server_problems`."""

    server: str
    scope: str
    reason_kind: UnavailableReason


# Story 4.3f: what the setup pause asks for. keys: a found server's
# credentials (4.3a). token: a personal token. oauth-client: an app's
# client ID (and secret), then a sign-in. oauth: a sign-in.
SetupKind = Literal["keys", "token", "oauth-client", "oauth"]


class AgentSetup(BaseModel):
    """A found MCP server an agent waits on credentials for (Story 4.3a):
    which credentials (names and descriptions, never values) and where to
    get them. `error` says why the last ones were rejected.

    Story 4.3f: a company's own hosted server may instead need a token, an
    app's client ID, or a sign-in in the browser (`kind`). `sign_in_url`
    is this app's own link that sends the browser on to the company's
    sign-in page (never that page's URL, which carries the sign-in's
    `state`), once known; `redirect_uri` is the address to add to your own
    app. Never a value, a code or a token."""

    server: str
    scope: str
    needs: list[SetupNeed]
    repo_url: str | None = None
    website_url: str | None = None
    error: str | None = None
    kind: SetupKind = "keys"
    title: str | None = None
    sign_in_url: str | None = None
    redirect_uri: str | None = None
    signup_url: str | None = None
    docs_url: str | None = None
    # Story 4.4: the key of a custom server this app built (never held for
    # a Keep offer).
    custom: bool = False


class RunAgentView(BaseModel):
    agent_id: str
    responsibility: str
    # None for runs from before Story 3.3.
    task_type: TaskType | None = None
    depends_on: list[str]
    # The approved context the agent uses. Empty for runs started before
    # Story 3.2.
    nodes: list[Node] = []
    # Planned order of `nodes` (Story 2.3). Empty for runs from before 3.4.
    flight_path: list[str] = []
    # The node it is working from now: while it runs, or where it was when
    # it stopped or failed. None once completed, or if it never reported.
    current_node: str | None = None
    # Every node it reported entering, in order, which may differ from the
    # plan (Story 3.4). Empty if it never reported.
    entered_nodes: list[EnteredNode] = []
    # Every MCP tool call it made, in order (Story 4.1b), and its server
    # problems (one that couldn't start, tools not offered), as plain text.
    tool_calls: list[ToolCallRecord] = []
    server_problems: list[str] = []
    # The tool calls running now (Story 4.1c), while it executes; empty
    # once it pauses or ends. Never saved in run files.
    active_tool_calls: list[ActiveToolCall] = []
    # The servers its current or last call couldn't use (Story 4.1c).
    unavailable_servers: list[UnavailableServer] = []
    status: AgentStatus | None = None
    result: str | None = None
    error: str | None = None
    # Why it is in trouble, in plain words (Story 3.7). None otherwise.
    trouble_reason: str | None = None
    # "reported" when Claude reported it, "failure" for a recoverable failure.
    trouble_kind: Literal["reported", "failure"] | None = None
    # The question it is waiting on an answer to (Story 3.8), while
    # `waiting_input`. None otherwise. Never saved in run files.
    question: str | None = None
    # What the agent wrote just before asking, shown with the question, while
    # `waiting_input`. None otherwise. Never saved in run files.
    question_context: str | None = None
    # The found server it waits on credentials for (Story 4.3a), while
    # `waiting_input` with no question. None otherwise. Never saved.
    setup: AgentSetup | None = None
    # Claude's newest summarized thinking, at most about 4,000 characters
    # (Story 3.7). Never saved in run files.
    thinking: str | None = None
    # False when the model can't show its thinking (Claude 4.5 and older).
    thinking_available: bool = True
    input_tokens: int | None = None
    output_tokens: int | None = None
    # The reply ended before Claude reported its output, so the count above
    # is a lower bound.
    tokens_estimated: bool = False
    # Spent on work that was stopped and discarded; never part of the totals
    # above. Output is a lower bound when the reply was cut short.
    cancelled_input_tokens: int | None = None
    cancelled_output_tokens: int | None = None
    # The run this result was kept from, if this run didn't produce it.
    kept_from: str | None = None
    # SHA-256 of each file the agent read; None for a file that wasn't there.
    file_fingerprints: dict[str, str | None] | None = None
    started_at: str | None = None
    finished_at: str | None = None
    # Each time it waited on the developer, as [start, end]; end is None
    # while it waits. Working time leaves these out (`engine.timing`).
    pauses: list[tuple[str, str | None]] = []
    # The approved estimate it ran with (Story 3.5): input and output
    # together. None for kept agents and runs from before 3.5.
    estimated_tokens: int | None = None
    estimated_duration_seconds: float | None = None


# Story 4.2: where a revoke came from: the run view's Revoke, or revoking a
# Permission Manager grant.
RevokeSource = Literal["run", "grant"]


class ServerRevocation(BaseModel):
    """One server revoked during the run (Story 4.2), for its history:
    "<server> revoked at <at>; stopped: <stopped>"."""

    server: str
    scope: str
    at: str
    # The agents it stopped (not their dependents).
    stopped: list[str] = []
    source: RevokeSource = "run"


class RevokeResult(BaseModel):
    """What a revoke did (Story 4.2). `revoked` False: nothing changed
    (revoked already, the run has ended, or no such server), and `message`
    says why."""

    run_id: str
    server: str
    revoked: bool
    message: str
    # The agents stopped because they were using it.
    stopped: list[str] = []
    # Their dependents, cancelled as Stop cancels them.
    cancelled: list[str] = []
    # The run's history couldn't be saved (Redis); it is saved with the
    # next revoke of the run.
    history_error: str | None = None
    run: RunView | None = None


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
    # The project's Git commit when the run started; None if unknown.
    git_commit: str | None = None
    git_dirty: bool | None = None
    # The project folder it runs in (Story 1.5a); None for runs from before.
    project_root: str | None = None
    # Links between a run and the one that continues it (Story 3.10).
    resumed_from: str | None = None
    resumed_by: str | None = None
    can_resume: bool = False
    # Why an unfinished run can't be resumed, when there is something to say.
    resume_note: str | None = None
    # The backend's clock when this view was read (ISO 8601 UTC, Story
    # 4.1c), so the page can time running calls by the backend's clock.
    # Not part of what changed: compare views with `same_as`.
    server_time: str | None = None
    # Story 4.2: the servers revoked during the run, oldest first.
    revocations: list[ServerRevocation] = []
    agents: list[RunAgentView]

    def same_as(self, other: RunView) -> bool:
        """Equal apart from when each was read."""
        return self.model_copy(update={"server_time": None}) == other.model_copy(update={"server_time": None})


RevokeResult.model_rebuild()
