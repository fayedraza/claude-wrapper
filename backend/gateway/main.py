"""FastAPI Gateway entrypoint.

Story 1.1 scaffolded a bare `/health` endpoint. Story 1.2 adds the Settings
Router surface (FR-1/FR-2): `POST /api/settings/propose` classifies a
natural-language request into proposed `.claude/` changes without writing
anything; `POST /api/settings/apply` writes exactly one approved change.
Story 1.3 adds `GET /api/settings/current` (FR-3): a strictly read-only
summary of what's already configured in `.claude/`, walked fresh on every
request. Story 1.4 adds the Permission Manager surface (FR-6 + the standing
half of FR-5): `GET/POST /api/permission-grants`,
`PATCH /api/permission-grants/{id}`, and `DELETE /api/permission-grants/{id}`
-- reading/writing both `.claude/settings.local.json` (personal) and
`.claude/settings.json` (team), tagging each grant with which one it lives
in. Story 2.1 adds the Meta-Planner surface: `POST /api/meta-planner/decompose`
asks Claude to decompose a submitted intent into a `DagBlueprint` (main
orchestrator + subagents) -- read-only preview, nothing written or executed.
Story 3.1a adds the Pre-Flight checklist. Story 3.1b stores each decomposed
plan server-side under a `plan_id` (the checklist and run start work only
from that stored copy), adds `POST /api/runs` (apply decisions, provision,
dispatch agents in the background) and `GET /api/runs/{run_id}` (reads only
the Redis mirror), and resolves the user's configured Claude model per
request for every Claude call. WebSocket/SSE streaming is built in later
stories -- see
`_bmad-output/planning-artifacts/architecture/architecture-claude-wrapper-2026-08-30/ARCHITECTURE-SPINE.md`.
"""

import logging
import os
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path

import anthropic
import redis
from fastapi import Depends, FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from langgraph.checkpoint.base import BaseCheckpointSaver
from pydantic import BaseModel, Field, field_validator

from brain.claude_model import ResolvedModel, model_rejection_message, resolve_model_with_source
from brain.meta_planner.decompose import (
    MetaPlannerLLMError,
    MetaPlannerValidationError,
    decompose_task,
)
from brain.meta_planner.preflight import (
    PreflightBlueprintError,
    PreflightChecklist,
    PreflightValidationError,
    build_checklist,
)
from brain.settings_router.apply import apply_action
from brain.settings_router.grants import (
    PermissionGrantNotFoundError,
    PermissionGrantValidationError,
    add_grant,
    list_grants,
    revoke_grant,
    update_grant,
)
from brain.settings_router.models import (
    AddPermissionGrantRequest,
    CurrentConfiguration,
    PermissionGrant,
    PermissionGrantsList,
    SettingAction,
    SettingsRouterOutput,
    UpdatePermissionGrantRequest,
)
from brain.settings_router.router import SettingsPathError, classify_request
from brain.settings_router.summary import get_current_configuration
from engine.agent_call import AgentClientFactory
from engine.errors import AgentNotInTroubleError, AgentNotWaitingError, PlanNotFoundError, RunCorruptError, RunNotFoundError, RunNotResumableError, RunNotSaveableError, SaveFailedError, StoreUnavailableError
from engine.models import (
    PlannedBlueprint,
    ResumePreview,
    ResumeRequest,
    RunList,
    RunView,
    SavePreview,
    SaveRequest,
    SaveResponse,
    StartRunRequest,
    StartRunResponse,
)
from engine.plan_store import load_plan, load_resume_note, save_plan
from engine.recovery import recover_interrupted_runs
from engine.resume import agents_to_run, plan_resume, preview_resume
from engine.saved_runs import import_if_missing, preview_save, save_run
from engine.runs import Launcher, get_run, launch_in_thread, list_all_runs, start_run
from engine.mirror import CHECKPOINT_TTL_SECONDS
from engine.stop import answer_agent, push_agent, stop_agent, stop_run
from engine.stream import RunSubscription, stream_run
from engine.store import STORE_UNAVAILABLE_MESSAGE, redis_call
from gateway.errors import ErrorEnvelope

@asynccontextmanager
async def lifespan(app_: FastAPI) -> AsyncIterator[None]:
    # Before serving: runs a previous process left `executing` can never
    # finish, so mark them interrupted. Never blocks startup on Redis.
    redis_provider = app_.dependency_overrides.get(get_redis, get_redis)
    try:
        settled = recover_interrupted_runs(redis_provider())
        if settled:
            logger.warning("Marked %d run(s) interrupted by a backend restart: %s", len(settled), ", ".join(settled))
    except Exception as exc:  # noqa: BLE001 -- startup must not depend on Redis
        logger.warning("Could not check for interrupted runs at startup: %s", exc)
    yield
    close_checkpointer()


logger = logging.getLogger(__name__)

app = FastAPI(title="Claude Wrapper Gateway", version="0.1.0", lifespan=lifespan)

# Local dev only (AD notes: no staging/production distinction in v1) -- the
# frontend dev server runs on a different origin (Next.js default :3000)
# than the gateway (:8000).
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# backend/gateway/main.py -> parents[1] is backend/, parents[2] is the repo
# root, where the git-aware .claude/ control center Story 1.1 confirmed
# lives. Overridable two ways: pytest's TestClient-based tests override
# get_claude_dir() in-process via dependency_overrides; a live server
# process (e.g. an E2E test run driving a real browser against a real
# backend, where dependency_overrides isn't reachable) instead sets
# CLAUDE_WRAPPER_CLAUDE_DIR before startup to point at an isolated temp
# directory -- without this, such a run would read and write this repo's
# own real, git-tracked .claude/ (confirmed: .claude/settings.json is
# tracked, not gitignored).
_claude_dir_override = os.environ.get("CLAUDE_WRAPPER_CLAUDE_DIR")
DEFAULT_CLAUDE_DIR = Path(_claude_dir_override) if _claude_dir_override else Path(__file__).resolve().parents[2] / ".claude"


def get_claude_dir() -> Path:
    """FastAPI dependency for the `.claude/` control-center directory. Overridden in tests."""
    return DEFAULT_CLAUDE_DIR


def get_anthropic_client() -> anthropic.Anthropic:
    """FastAPI dependency for the Anthropic client (env-based auth). Overridden in tests
    so no test ever calls the live API."""
    return anthropic.Anthropic()


def get_agent_client() -> AgentClientFactory:
    """FastAPI dependency for the clients agents use in the background: one
    async client per call, so a stop can close its connection. Overridden in
    tests."""
    return anthropic.AsyncAnthropic


REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")


def get_model(claude_dir: Path = Depends(get_claude_dir)) -> ResolvedModel:
    """FastAPI dependency: the Claude model the user already has configured
    (env, project settings, then ~/.claude/settings.json) and where it came
    from, resolved fresh per request."""
    return resolve_model_with_source(claude_dir)


@lru_cache(maxsize=1)
def _redis_client() -> redis.Redis:
    # Lazy: constructing the client doesn't connect, so the app starts
    # without Redis; calls fail later with StoreUnavailableError.
    return redis.Redis.from_url(REDIS_URL, decode_responses=True, socket_connect_timeout=2, socket_timeout=5)


def get_redis() -> redis.Redis:
    """FastAPI dependency for the plan store / mirror Redis client. Overridden in tests."""
    return _redis_client()


_checkpointer: BaseCheckpointSaver | None = None
_checkpointer_redis: redis.Redis | None = None
_checkpointer_lock = threading.Lock()


def get_checkpointer() -> BaseCheckpointSaver:
    """FastAPI dependency for LangGraph's Redis checkpointer. Set up once on
    first use under a lock; a failed setup is not cached, so the next request
    tries again. Checkpoints expire with the run mirror. Overridden in tests."""
    global _checkpointer, _checkpointer_redis
    if _checkpointer is not None:
        return _checkpointer
    with _checkpointer_lock:
        if _checkpointer is None:
            from langgraph.checkpoint.redis import RedisSaver

            client = redis.Redis.from_url(REDIS_URL, socket_connect_timeout=2, socket_timeout=10)
            try:
                saver = RedisSaver(redis_client=client, ttl={"default_ttl": CHECKPOINT_TTL_SECONDS // 60})
                saver.setup()
            except Exception as exc:  # noqa: BLE001 -- any setup failure means the store is unavailable
                client.close()
                raise StoreUnavailableError(f"{STORE_UNAVAILABLE_MESSAGE} ({exc})") from exc
            _checkpointer, _checkpointer_redis = saver, client
    return _checkpointer


def close_checkpointer() -> None:
    """Close the checkpointer's Redis connection (app shutdown)."""
    global _checkpointer, _checkpointer_redis
    with _checkpointer_lock:
        if _checkpointer_redis is not None:
            _checkpointer_redis.close()
        _checkpointer, _checkpointer_redis = None, None


def get_run_launcher() -> Launcher:
    """FastAPI dependency: how a run's dispatch is started (a background
    thread). Overridden in tests to run inline."""
    return launch_in_thread


class PreflightChecklistRequest(BaseModel):
    plan_id: str


class ProposeRequest(BaseModel):
    request: str


class DecomposeRequest(BaseModel):
    intent: str


@app.exception_handler(SettingsPathError)
async def handle_settings_path_error(request: Request, exc: SettingsPathError) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content=ErrorEnvelope(error_code="settings.invalid_path", message=str(exc)).model_dump(),
    )


@app.exception_handler(anthropic.AnthropicError)
async def handle_anthropic_error(request: Request, exc: anthropic.AnthropicError) -> JSONResponse:
    # Covers every anthropic.APIError subclass (rate limit, timeout, auth, ...) --
    # see router.classify_request for the one additional case normalized into this
    # family: the SDK's local credential-resolution failure (raised as a bare
    # TypeError, not an APIError, when no credentials can be resolved at all).
    return JSONResponse(
        status_code=502,
        content=ErrorEnvelope(error_code="settings.llm_error", message=str(exc)).model_dump(),
    )


@app.exception_handler(OSError)
async def handle_os_error(request: Request, exc: OSError) -> JSONResponse:
    # Filesystem failures during apply_action (permission denied, disk full, a
    # path colliding with an existing directory of the same name, filename too
    # long, ...) -- surface the same error envelope instead of a raw 500.
    return JSONResponse(
        status_code=500,
        content=ErrorEnvelope(error_code="settings.io_error", message=str(exc)).model_dump(),
    )


@app.exception_handler(PermissionGrantValidationError)
async def handle_permission_grant_validation_error(request: Request, exc: PermissionGrantValidationError) -> JSONResponse:
    # I/O matrix: "Add with empty/whitespace target -- Rejected, 400 envelope".
    return JSONResponse(
        status_code=400,
        content=ErrorEnvelope(error_code="permission_grants.invalid_target", message=str(exc)).model_dump(),
    )


@app.exception_handler(MetaPlannerValidationError)
async def handle_meta_planner_validation_error(request: Request, exc: MetaPlannerValidationError) -> JSONResponse:
    # I/O matrix: blank/whitespace intent -- 400, no LLM call.
    return JSONResponse(
        status_code=400,
        content=ErrorEnvelope(error_code="meta_planner.invalid_intent", message=str(exc)).model_dump(),
    )


@app.exception_handler(MetaPlannerLLMError)
async def handle_meta_planner_llm_error(request: Request, exc: MetaPlannerLLMError) -> JSONResponse:
    # I/O matrix: LLM fails / unparseable (API error, timeout, no creds, or
    # parsed_output is None) -- 502. MetaPlannerLLMError subclasses
    # anthropic.AnthropicError, but Starlette's handler lookup walks the
    # exception's MRO and matches this more specific handler first, so this
    # takes precedence over handle_anthropic_error below.
    return JSONResponse(
        status_code=502,
        content=ErrorEnvelope(error_code="meta_planner.llm_error", message=str(exc)).model_dump(),
    )


@app.exception_handler(PreflightBlueprintError)
async def handle_preflight_blueprint_error(request: Request, exc: PreflightBlueprintError) -> JSONResponse:
    # Story 3.1a: the submitted blueprint has duplicate ids (two agents share
    # a node_id, or one agent repeats a node id), so item identity is
    # ambiguous. Subclasses PreflightValidationError; Starlette matches this
    # more specific handler first via the exception's MRO.
    return JSONResponse(
        status_code=400,
        content=ErrorEnvelope(error_code="preflight.invalid_blueprint", message=str(exc)).model_dump(),
    )


@app.exception_handler(PreflightValidationError)
async def handle_preflight_validation_error(request: Request, exc: PreflightValidationError) -> JSONResponse:
    # Story 3.1a: a decision is rejected when it references an unknown agent
    # or node (stale keys, I/O matrix), names a node that isn't a checklist
    # item (claude_context or non-required), duplicates another decision for
    # the same item, or when any item has no decision at all.
    return JSONResponse(
        status_code=400,
        content=ErrorEnvelope(error_code="preflight.invalid_decision", message=str(exc)).model_dump(),
    )


@app.exception_handler(PlanNotFoundError)
async def handle_plan_not_found(request: Request, exc: PlanNotFoundError) -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content=ErrorEnvelope(error_code="preflight.plan_not_found", message=str(exc)).model_dump(),
    )


@app.exception_handler(RunNotSaveableError)
async def handle_run_not_saveable(request: Request, exc: RunNotSaveableError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content=ErrorEnvelope(error_code="runs.not_saveable", message=str(exc)).model_dump(),
    )


@app.exception_handler(SaveFailedError)
async def handle_save_failed(request: Request, exc: SaveFailedError) -> JSONResponse:
    return JSONResponse(
        status_code=500,
        content=ErrorEnvelope(error_code="runs.save_failed", message=str(exc)).model_dump(),
    )


@app.exception_handler(RunNotResumableError)
async def handle_run_not_resumable(request: Request, exc: RunNotResumableError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content=ErrorEnvelope(error_code="runs.not_resumable", message=str(exc)).model_dump(),
    )


@app.exception_handler(AgentNotInTroubleError)
async def handle_not_in_trouble(request: Request, exc: AgentNotInTroubleError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content=ErrorEnvelope(error_code="runs.not_in_trouble", message=str(exc)).model_dump(),
    )


@app.exception_handler(AgentNotWaitingError)
async def handle_not_waiting(request: Request, exc: AgentNotWaitingError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content=ErrorEnvelope(error_code="runs.not_waiting_input", message=str(exc)).model_dump(),
    )


@app.exception_handler(RunNotFoundError)
async def handle_run_not_found(request: Request, exc: RunNotFoundError) -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content=ErrorEnvelope(error_code="runs.not_found", message=str(exc)).model_dump(),
    )


@app.exception_handler(RunCorruptError)
async def handle_run_corrupt(request: Request, exc: RunCorruptError) -> JSONResponse:
    return JSONResponse(
        status_code=500,
        content=ErrorEnvelope(error_code="runs.corrupt", message=str(exc)).model_dump(),
    )


@app.exception_handler(StoreUnavailableError)
async def handle_store_unavailable(request: Request, exc: StoreUnavailableError) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content=ErrorEnvelope(error_code="runs.store_unavailable", message=str(exc)).model_dump(),
    )


@app.exception_handler(redis.exceptions.RedisError)
async def handle_redis_error(request: Request, exc: redis.exceptions.RedisError) -> JSONResponse:
    # Safety net: Engine code wraps Redis calls in StoreUnavailableError.
    return JSONResponse(
        status_code=503,
        content=ErrorEnvelope(
            error_code="runs.store_unavailable", message=f"{STORE_UNAVAILABLE_MESSAGE} ({exc})"
        ).model_dump(),
    )


@app.exception_handler(PermissionGrantNotFoundError)
async def handle_permission_grant_not_found_error(request: Request, exc: PermissionGrantNotFoundError) -> JSONResponse:
    # I/O matrix: "Revoke unknown/already-revoked id -- Error shown, list re-fetches", 404 envelope.
    return JSONResponse(
        status_code=404,
        content=ErrorEnvelope(error_code="permission_grants.not_found", message=str(exc)).model_dump(),
    )


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/settings/propose", response_model=SettingsRouterOutput)
def propose_settings(
    payload: ProposeRequest,
    claude_dir: Path = Depends(get_claude_dir),
    client: anthropic.Anthropic = Depends(get_anthropic_client),
    model: ResolvedModel = Depends(get_model),
) -> SettingsRouterOutput:
    """FR-1: classify a natural-language request into proposed changes.

    Reads live on-disk `.claude/` state as context and never writes
    anything -- writing only happens via `/api/settings/apply` after
    explicit approval.
    """
    try:
        return classify_request(payload.request, claude_dir, client, model=model.model)
    except anthropic.AnthropicError as exc:
        message = model_rejection_message(exc, model)
        if message is None:
            raise
        raise anthropic.AnthropicError(message) from exc


@app.post("/api/meta-planner/decompose", response_model=PlannedBlueprint)
def decompose(
    payload: DecomposeRequest,
    claude_dir: Path = Depends(get_claude_dir),
    client: anthropic.Anthropic = Depends(get_anthropic_client),
    model: ResolvedModel = Depends(get_model),
    redis_client: redis.Redis = Depends(get_redis),
) -> PlannedBlueprint:
    """Story 2.1: decompose a submitted intent into a `DagBlueprint` preview
    (main orchestrator + subagents). Story 3.1b: the blueprint is stored
    server-side (24 h) and returned with its `plan_id`.

    No `.claude/` write and nothing executes. The project root is
    `claude_dir`'s parent -- the same repo root `get_claude_dir()` resolves
    relative to.
    """
    project_root = claude_dir.parent
    # Check the plan store first, so a down Redis costs no Claude call.
    with redis_call():
        redis_client.ping()
    try:
        blueprint = decompose_task(payload.intent, project_root, client, model=model.model)
    except MetaPlannerLLMError as exc:
        message = model_rejection_message(exc.__cause__, model) if exc.__cause__ else None
        if message is None:
            raise
        raise MetaPlannerLLMError(message) from exc
    plan_id = save_plan(redis_client, blueprint)
    return PlannedBlueprint(**blueprint.model_dump(), plan_id=plan_id)


@app.post("/api/preflight/checklist", response_model=PreflightChecklist)
def preflight_checklist(
    payload: PreflightChecklistRequest,
    claude_dir: Path = Depends(get_claude_dir),
    redis_client: redis.Redis = Depends(get_redis),
) -> PreflightChecklist:
    """Story 3.1a/3.1b: derive the per-agent file/MCP checklist for a stored
    plan. Saved grants are read only to pre-check matching items; nothing
    is written."""
    plan = load_plan(redis_client, payload.plan_id)
    return build_checklist(agents_to_run(plan, load_resume_note(redis_client, payload.plan_id)), claude_dir)


@app.post("/api/runs", response_model=StartRunResponse)
def create_run(
    payload: StartRunRequest,
    claude_dir: Path = Depends(get_claude_dir),
    make_client: AgentClientFactory = Depends(get_agent_client),
    model: ResolvedModel = Depends(get_model),
    redis_client: redis.Redis = Depends(get_redis),
    checkpointer: BaseCheckpointSaver = Depends(get_checkpointer),
    launch: Launcher = Depends(get_run_launcher),
) -> StartRunResponse:
    """Story 3.1b: apply the Pre-Flight decisions to the stored plan, have
    the Engine provision the run, and dispatch its agents in the
    background. Agents are read-only: no tools, no writes."""
    run_id = start_run(
        payload.plan_id,
        payload.decisions,
        redis_client=redis_client,
        project_root=claude_dir.parent,
        model=model,
        make_client=make_client,
        checkpointer=checkpointer,
        launch=launch,
    )
    return StartRunResponse(run_id=run_id)


def open_run(
    run_id: str, claude_dir: Path = Depends(get_claude_dir), redis_client: redis.Redis = Depends(get_redis)
) -> str:
    """Dependency for pages about one past run: a run that is only saved in
    the project (Story 3.11) is loaded first, then works like any other."""
    import_if_missing(redis_client, run_id, claude_dir.parent)
    return run_id


@app.get("/api/runs", response_model=RunList)
def read_runs(
    claude_dir: Path = Depends(get_claude_dir), redis_client: redis.Redis = Depends(get_redis)
) -> RunList:
    """Stories 3.10 and 3.11: every stored or saved run, newest first."""
    return list_all_runs(redis_client, claude_dir.parent)


@app.get("/api/runs/{run_id}/save", response_model=SavePreview)
def read_save(
    run_id: str = Depends(open_run),
    claude_dir: Path = Depends(get_claude_dir),
    redis_client: redis.Redis = Depends(get_redis),
) -> SavePreview:
    """Story 3.11: what saving would write, and likely secrets in it."""
    return preview_save(redis_client, run_id, claude_dir.parent)


@app.post("/api/runs/{run_id}/save", response_model=SaveResponse)
def create_save(
    payload: SaveRequest,
    run_id: str = Depends(open_run),
    claude_dir: Path = Depends(get_claude_dir),
    redis_client: redis.Redis = Depends(get_redis),
) -> SaveResponse:
    """Story 3.11: write the run to the project as files. Never commits."""
    return SaveResponse(folder=save_run(redis_client, run_id, claude_dir.parent, hide_secrets=payload.hide_secrets))


@app.get("/api/runs/{run_id}/resume", response_model=ResumePreview)
def read_resume(
    run_id: str = Depends(open_run),
    rerun: list[str] = Query(default=[]),
    claude_dir: Path = Depends(get_claude_dir),
    redis_client: redis.Redis = Depends(get_redis),
) -> ResumePreview:
    """Story 3.10: which agents resuming would keep and run, and which kept
    ones read files that have changed. Starts nothing."""
    return preview_resume(redis_client, run_id, set(rerun), claude_dir.parent)


@app.post("/api/runs/{run_id}/resume", response_model=PlannedBlueprint)
def create_resume_plan(
    payload: ResumeRequest,
    run_id: str = Depends(open_run),
    claude_dir: Path = Depends(get_claude_dir),
    redis_client: redis.Redis = Depends(get_redis),
    model: ResolvedModel = Depends(get_model),
) -> PlannedBlueprint:
    """Story 3.10: a plan that continues this run, for Pre-Flight to
    approve, estimated for the configured model. Starts nothing; no Claude
    call."""
    return plan_resume(redis_client, run_id, set(payload.rerun), claude_dir.parent, model.model)


@app.get("/api/runs/{run_id}", response_model=RunView)
def read_run(run_id: str = Depends(open_run), redis_client: redis.Redis = Depends(get_redis)) -> RunView:
    """Story 3.1b: the run's status list, read only from the Redis mirror."""
    return get_run(redis_client, run_id)


@app.get("/api/runs/{run_id}/events", response_class=StreamingResponse)
def run_events(run_id: str = Depends(open_run), redis_client: redis.Redis = Depends(get_redis)) -> StreamingResponse:
    """Story 3.2: the run as Server-Sent Events, one full snapshot now and
    one per change until it finishes. Reads only the Redis mirror. An
    unknown run or unreachable Redis fails here with the usual envelope,
    before any streaming starts."""
    return StreamingResponse(
        stream_run(RunSubscription(redis_client, run_id)),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/runs/{run_id}/agents/{agent_id}/stop", response_model=RunView)
def stop_run_agent(run_id: str, agent_id: str, redis_client: redis.Redis = Depends(get_redis)) -> RunView:
    """Story 3.6: stop one agent now and cancel everything that depends on
    it. Does nothing to an agent that already finished."""
    return stop_agent(redis_client, run_id, agent_id)


class PushRequest(BaseModel):
    # Empty means "continue".
    guidance: str = Field(default="", max_length=10_000)


@app.post("/api/runs/{run_id}/agents/{agent_id}/push", response_model=RunView)
def push_run_agent(
    run_id: str, agent_id: str, payload: PushRequest, redis_client: redis.Redis = Depends(get_redis)
) -> RunView:
    """Story 3.7: push an agent in trouble on with optional guidance. It
    continues from the text it had written. 409 if it isn't in trouble."""
    return push_agent(redis_client, run_id, agent_id, payload.guidance)


class AnswerRequest(BaseModel):
    answer: str = Field(max_length=10_000)

    @field_validator("answer")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Write an answer first.")
        return value


@app.post("/api/runs/{run_id}/agents/{agent_id}/answer", response_model=RunView)
def answer_run_agent(
    run_id: str, agent_id: str, payload: AnswerRequest, redis_client: redis.Redis = Depends(get_redis)
) -> RunView:
    """Story 3.8: answer the question an agent is waiting on. It continues
    from the text it had written. 409 if it isn't waiting on a question."""
    return answer_agent(redis_client, run_id, agent_id, payload.answer)


@app.post("/api/runs/{run_id}/agents/{agent_id}/stop-waiting", response_model=RunView)
def stop_waiting_run_agent(run_id: str, agent_id: str, redis_client: redis.Redis = Depends(get_redis)) -> RunView:
    """Story 3.8: Stop on an agent's question, as Stop does, cancelling what
    depends on it. 409 if it isn't waiting on an answer any more (an answer
    got there first), so a resumed agent is never stopped by a stale drawer."""
    return stop_agent(redis_client, run_id, agent_id, only_if_waiting=True)


@app.post("/api/runs/{run_id}/agents/{agent_id}/cancel", response_model=RunView)
def cancel_run_agent(run_id: str, agent_id: str, redis_client: redis.Redis = Depends(get_redis)) -> RunView:
    """Story 3.7: cancel an agent in trouble, as Stop does, cancelling what
    depends on it. 409 if it isn't in trouble (a push got there first)."""
    return stop_agent(redis_client, run_id, agent_id, only_in_trouble=True)


@app.post("/api/runs/{run_id}/stop", response_model=RunView)
def stop_whole_run(run_id: str, redis_client: redis.Redis = Depends(get_redis)) -> RunView:
    """Story 3.6: stop every agent that hasn't finished."""
    return stop_run(redis_client, run_id)


@app.get("/api/settings/current", response_model=CurrentConfiguration)
def current_configuration(claude_dir: Path = Depends(get_claude_dir)) -> CurrentConfiguration:
    """FR-3: read-only summary of what's already configured in `.claude/`.

    Walks live on-disk state fresh on every request (no cached snapshot) and
    never writes anything.
    """
    return get_current_configuration(claude_dir)


@app.post("/api/settings/apply")
def apply_settings(
    action: SettingAction,
    claude_dir: Path = Depends(get_claude_dir),
) -> dict[str, str]:
    """FR-2: write, update, or revoke exactly the one approved change.

    Only called after the user presses Approve & Apply on the exact
    previewed action; a rejected proposal never reaches this endpoint.
    """
    apply_action(claude_dir, action)
    return {"status": "applied", "file_path": action.file_path, "action": action.action}


@app.get("/api/permission-grants", response_model=PermissionGrantsList)
def get_permission_grants(claude_dir: Path = Depends(get_claude_dir)) -> PermissionGrantsList:
    """FR-6: list every grant currently persisted, across both
    `.claude/settings.local.json` (personal) and `.claude/settings.json`
    (team) -- each tagged with which one it came from.

    No grants yet -- an empty list, friendly empty state (I/O matrix), never
    an error.
    """
    return list_grants(claude_dir)


@app.post("/api/permission-grants", response_model=PermissionGrant)
def create_permission_grant(
    payload: AddPermissionGrantRequest,
    claude_dir: Path = Depends(get_claude_dir),
) -> PermissionGrant:
    """FR-6: add a grant anytime, no run required, to whichever scope
    (`local`/`team`) the request selects.

    Idempotent for an already-granted `kind`+`target` pair within that same
    scope -- the existing grant is returned, not duplicated.
    """
    return add_grant(claude_dir, payload.kind, payload.target, payload.scope)


@app.patch("/api/permission-grants/{grant_id}", response_model=PermissionGrant)
def update_permission_grant(
    grant_id: str,
    payload: UpdatePermissionGrantRequest,
    claude_dir: Path = Depends(get_claude_dir),
) -> PermissionGrant:
    """Edit an existing grant's kind/target, and/or move it between `local`
    and `team` scope -- regardless of which file it currently lives in.
    Only the provided fields change."""
    return update_grant(claude_dir, grant_id, kind=payload.kind, target=payload.target, scope=payload.scope)


@app.delete("/api/permission-grants/{grant_id}")
def delete_permission_grant(
    grant_id: str,
    claude_dir: Path = Depends(get_claude_dir),
) -> dict[str, str]:
    """FR-6: revoke one grant by id, regardless of which file (`local` or
    `team`) it currently lives in."""
    revoke_grant(claude_dir, grant_id)
    return {"status": "revoked", "id": grant_id}
