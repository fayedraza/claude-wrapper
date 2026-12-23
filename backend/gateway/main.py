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
Story 1.5a adds `/api/projects/*`: the developer chooses which project
folder every feature works on. It is resolved per request, never falls back
to the app's own repo, and a run keeps the project it started in.
"""

import asyncio
import json
import sys
import logging
import os
import re
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any

import anthropic
import anyio.to_thread
import redis
from fastapi import Depends, FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from langgraph.checkpoint.base import BaseCheckpointSaver
from pydantic import BaseModel, Field, field_validator

from brain.claude_model import (
    ResolvedModel,
    model_rejection_message,
    resolve_model_with_source,
)
from brain.meta_planner.decompose import (
    MetaPlannerLLMError,
    MetaPlannerValidationError,
    decompose_task,
)
from brain.meta_planner.preflight import (
    REGISTRY_OFF_NOTE,
    REGISTRY_PARTIAL_NOTE,
    REGISTRY_PASS_FAILED_NOTE,
    REGISTRY_UNREACHABLE_NOTE,
    REGISTRY_UNUSED_NOTE,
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
from dynamic_tools import credentials as mcp_credentials
from dynamic_tools.custom import build as custom_build
from dynamic_tools.custom import try_tool as custom_try
from dynamic_tools import keep as mcp_keep
from dynamic_tools import processes as mcp_processes
from dynamic_tools import oauth as mcp_oauth
from dynamic_tools import official_list
from dynamic_tools import registry as mcp_registry
from dynamic_tools.config import current_policy
from dynamic_tools.discovery import clean_text, discover_servers, known_servers
from dynamic_tools.models import ConfiguredServer, ServerTool
from dynamic_tools.scrub import scrub_known
from engine.agent_call import AgentClientFactory
from engine.errors import (
    AgentNotInTroubleError,
    AgentNotWaitingError,
    PlanNotFoundError,
    RunCorruptError,
    RunNotFoundError,
    RunNotResumableError,
    RunNotSaveableError,
    SaveFailedError,
    StoreUnavailableError,
)
from engine.git_state import current_branch
from engine.mirror import CHECKPOINT_TTL_SECONDS, Mirror
from engine.models import (
    TERMINAL_STATUSES,
    PlannedBlueprint,
    ResumePreview,
    ResumeRequest,
    RevokeResult,
    RunList,
    RunView,
    SavePreview,
    SaveRequest,
    SaveResponse,
    StartRunRequest,
    StartRunResponse,
)
from engine.plan_store import (
    load_plan,
    load_plan_project,
    load_registry_notes,
    load_resume_note,
    load_sign_in_needed,
    new_plan_id,
    save_found_tools,
    save_plan,
    save_sign_in_needed,
)
from engine.recovery import recover_interrupted_runs
from engine.resume import agents_to_run, plan_resume, preview_resume
from engine.runs import (
    Launcher,
    get_run,
    launch_in_thread,
    list_all_runs,
    list_runs,
    start_run,
)
from engine.revoke import grant_cut_offs, grant_server, revoke_for_grant, revoke_server
from engine.saved_runs import import_if_missing, preview_save, save_run
from engine.stop import (
    MAX_SETUP_BODY_BYTES,
    SetupValuesError,
    answer_agent,
    give_setup,
    push_agent,
    stop_agent,
    stop_run,
)
from engine.store import STORE_UNAVAILABLE_MESSAGE, redis_call
from engine.stream import RunSubscription, stream_run
from gateway.errors import ErrorEnvelope
from projects import app_settings, git_ops
from projects import store as project_store
from projects.app_settings import AppSettings, AppSettingsError
from projects.browse import (
    FolderListing,
    ProjectPathError,
    check_project,
    create_folder,
    list_folders,
    needs_confirm,
)
from projects.git_ops import BranchList, CloneView, GitError, GitUnavailableError
from projects.store import ProjectStoreError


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
    try:
        # Story 4.1b: MCP servers a previous process left running.
        swept = await anyio.to_thread.run_sync(mcp_processes.sweep)
        if swept:
            logger.warning("Stopped %d MCP server process group(s) left by a restart", swept)
    except Exception as exc:  # noqa: BLE001 -- startup must not depend on it
        logger.warning("Could not stop MCP servers left by a restart: %s", exc)
    try:
        cleaned = git_ops.clean_up_after_restart()
        if cleaned:
            logger.warning("Removed %d unfinished clone(s) left by a restart: %s", len(cleaned), ", ".join(cleaned))
    except Exception as exc:  # noqa: BLE001 -- startup must not depend on it
        logger.warning("Could not clean up unfinished clones at startup: %s", exc)
    try:
        # Story 4.4: custom servers of plans that have expired.
        removed = await anyio.to_thread.run_sync(custom_build.sweep)
        if removed:
            logger.info("Removed the custom MCP servers of %d expired plan(s)", removed)
    except Exception as exc:  # noqa: BLE001 -- startup must not depend on it
        logger.warning("Could not remove expired custom MCP servers: %s", type(exc).__name__)
    # Story 4.3e: the built-in list of official servers, checked now: an
    # invalid one is logged loudly and treated as empty.
    listed = official_list.servers()
    if not listed:
        logger.error("No built-in official MCP servers are loaded: check dynamic_tools/official_servers.json")
    if mcp_registry.local_urls_allowed():
        logger.warning(
            "Test mode: %s=1, so servers found online may be at a local http URL. Never set it outside tests.",
            mcp_registry.TEST_LOCAL_URLS_ENV,
        )
    if os.environ.get(mcp_registry.TEST_COMMAND_ENV):
        logger.warning(
            "Test mode: %s is set, so servers found online run a stand-in command. Never set it outside tests.",
            mcp_registry.TEST_COMMAND_ENV,
        )
    if git_ops.allow_file_urls():
        logger.warning(
            "Test mode: %s=1, so file:// clone URLs are allowed. Never set it outside tests.",
            git_ops.TEST_FILE_URLS_ENV,
        )
    # Story 4.3f: a sign-in callback's code and state never reach the
    # access log.
    mcp_oauth.install_log_filter()
    for level, note in mcp_oauth.startup_notes(sys.argv):
        logger.log(level, note)
    yield
    # Story 4.3b: credentials held for Keep offers go with the backend.
    mcp_credentials.clear_all()
    # Story 4.3f: and every sign-in, with its tokens.
    mcp_oauth.clear_all()
    close_checkpointer()


logger = logging.getLogger(__name__)

app = FastAPI(title="Claude Wrapper Gateway", version="0.1.0", lifespan=lifespan)

# Local dev only (AD notes: no staging/production distinction in v1) -- the
# frontend dev server runs on a different origin (Next.js default :3000)
# than the gateway (:8000).
CORS_ORIGINS = ("http://localhost:3000", "http://127.0.0.1:3000")
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(CORS_ORIGINS),
    allow_methods=["*"],
    allow_headers=["*"],
)

# Story 1.5a: the project is the one the developer chose in the app, kept
# in ~/.claude-wrapper/projects.json and resolved per request. There is no
# fallback to this app's own repo. CLAUDE_WRAPPER_CLAUDE_DIR (a `.claude/`
# directory) still overrides it, for E2E runs against a live server and as
# a manual override: when set, its parent is the project and the chooser is
# disabled. pytest's TestClient tests override get_claude_dir() instead.
CLAUDE_DIR_ENV = "CLAUDE_WRAPPER_CLAUDE_DIR"

NOT_CHOSEN_MESSAGE = "Choose a project first."
LOCKED_MESSAGE = f"The project is set by {CLAUDE_DIR_ENV}, so it can't be changed here."


class ProjectNotChosenError(Exception):
    pass


class ProjectLockedError(Exception):
    pass


class BroadFolderError(Exception):
    pass


class RunProjectUnknownError(Exception):
    pass


class RunExecutingError(Exception):
    """A branch change or `git init` while a run may be using the project:
    409 with a confirm. `code` is `project.run_executing`, or
    `project.run_unknown` when runs can't be checked."""

    def __init__(self, message: str, code: str = "project.run_executing") -> None:
        super().__init__(message)
        self.code = code


RUN_EXECUTING_WARNINGS = {
    "switch": "A run is using this project. Agents that haven't started yet will read files from the new branch. "
    "Switch anyway?",
    "create": "A run is using this project. Agents that haven't started yet will read files from the new branch. "
    "Create the branch anyway?",
    "init": "A run is using this project. Agents that haven't started yet will see the new git repo. "
    "Create it anyway?",
}
RUN_UNKNOWN_WARNINGS = {
    "switch": "Can't check for running runs. Switch anyway?",
    "create": "Can't check for running runs. Create the branch anyway?",
    "init": "Can't check for running runs. Create the git repo anyway?",
}


RUN_PROJECT_UNKNOWN_MESSAGE = "This run is from before projects were recorded, so it can't be resumed or saved."


def _env_locked() -> bool:
    return bool(os.environ.get(CLAUDE_DIR_ENV))


def current_project_root() -> Path:
    """The project folder, checked now (resolved, existing, readable, not
    the app's own repo). ProjectNotChosenError when there is none, or its
    folder can no longer be used. With CLAUDE_WRAPPER_CLAUDE_DIR set, its
    parent is the project, under the same checks."""
    value = os.environ.get(CLAUDE_DIR_ENV)
    if value:
        folder = str(Path(value).expanduser().absolute().parent)
        try:
            return check_project(folder)
        except ProjectPathError as exc:
            raise ProjectNotChosenError(f"The project set by {CLAUDE_DIR_ENV} ({folder}) can't be used: {exc}") from exc
    current = project_store.load().current
    if current is None:
        raise ProjectNotChosenError(NOT_CHOSEN_MESSAGE)
    try:
        return check_project(current)
    except ProjectPathError as exc:
        raise ProjectNotChosenError(f"The project folder {current} can't be used: {exc} Choose a project.") from exc


def current_project_or_none() -> Path | None:
    """The current project, or None when there is none to use."""
    try:
        return current_project_root()
    except ProjectNotChosenError:
        return None


def stored_project(path: str | Path, owner: str) -> Path:
    """A plan's or run's own project folder, checked again now; 400
    `project.invalid_folder` when it is gone or can't be used."""
    try:
        return check_project(str(path))
    except ProjectPathError as exc:
        raise ProjectPathError(f"The {owner}'s project folder is gone or can't be used ({path}): {exc}") from exc


def get_claude_dir() -> Path:
    """FastAPI dependency for the current project's `.claude/` directory,
    resolved per request; 409 `project.not_chosen` when there is none.
    Overridden in tests."""
    return current_project_root() / ".claude"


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


RegistrySearch = Callable[[list[str]], mcp_registry.SearchResult]


def get_registry_search() -> RegistrySearch:
    """Story 4.3a: how planning searches the MCP Registry. Tests override
    it, so they never reach the real registry. Story 4.3e: only service
    words are searched, and only official servers are kept."""
    return mcp_registry.search_sync


CustomBuilder = Callable[..., list[custom_build.CustomOutcome]]


def get_custom_builder() -> CustomBuilder:
    """Story 4.4: how planning builds custom MCP servers (a spec call to
    Claude per server, then a local start to list its tools). Tests may
    override it."""
    return custom_build.build_all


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


@app.exception_handler(ProjectNotChosenError)
async def handle_project_not_chosen(request: Request, exc: ProjectNotChosenError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content=ErrorEnvelope(error_code="project.not_chosen", message=str(exc)).model_dump(),
    )


@app.exception_handler(ProjectLockedError)
async def handle_project_locked(request: Request, exc: ProjectLockedError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content=ErrorEnvelope(error_code="project.locked", message=str(exc)).model_dump(),
    )


@app.exception_handler(BroadFolderError)
async def handle_broad_folder(request: Request, exc: BroadFolderError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content=ErrorEnvelope(error_code="project.needs_confirm", message=str(exc)).model_dump(),
    )


@app.exception_handler(ProjectStoreError)
async def handle_project_store_error(request: Request, exc: ProjectStoreError) -> JSONResponse:
    return JSONResponse(
        status_code=500,
        content=ErrorEnvelope(error_code="project.save_failed", message=str(exc)).model_dump(),
    )


@app.exception_handler(RunProjectUnknownError)
async def handle_run_project_unknown(request: Request, exc: RunProjectUnknownError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content=ErrorEnvelope(error_code="runs.project_unknown", message=str(exc)).model_dump(),
    )


@app.exception_handler(RunExecutingError)
async def handle_run_executing(request: Request, exc: RunExecutingError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content=ErrorEnvelope(error_code=exc.code, message=str(exc)).model_dump(),
    )


@app.exception_handler(GitError)
async def handle_git_error(request: Request, exc: GitError) -> JSONResponse:
    code = "project.git_unavailable" if isinstance(exc, GitUnavailableError) else "project.git_failed"
    return JSONResponse(status_code=400, content=ErrorEnvelope(error_code=code, message=str(exc)).model_dump())


@app.exception_handler(ProjectPathError)
async def handle_project_path_error(request: Request, exc: ProjectPathError) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content=ErrorEnvelope(error_code="project.invalid_folder", message=str(exc)).model_dump(),
    )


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


@app.exception_handler(SetupValuesError)
async def handle_setup_values(request: Request, exc: SetupValuesError) -> JSONResponse:
    # Story 4.3a: never echoes a value.
    return JSONResponse(
        status_code=422,
        content=ErrorEnvelope(error_code="runs.invalid_setup", message=str(exc)).model_dump(),
    )


@app.exception_handler(mcp_keep.KeepError)
async def handle_keep_error(request: Request, exc: mcp_keep.KeepError) -> JSONResponse:
    # Story 4.3b: never echoes a value.
    return JSONResponse(
        status_code=exc.status,
        content=ErrorEnvelope(error_code=exc.code, message=str(exc)).model_dump(),
    )


@app.exception_handler(AppSettingsError)
async def handle_app_settings_error(request: Request, exc: AppSettingsError) -> JSONResponse:
    return JSONResponse(
        status_code=500,
        content=ErrorEnvelope(error_code="app_settings.save_failed", message=str(exc)).model_dump(),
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


def _servers_for_planning(project_root: Path) -> list[ConfiguredServer]:
    """The project's MCP servers for the planner. Any failure to read or
    start them means planning without servers, with a scrubbed warning,
    never a 500."""
    try:
        return discover_servers(project_root)
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as exc:  # noqa: BLE001 -- planning must not depend on MCP servers
        detail = scrub_known(clean_text(str(exc)))[:200]
        logger.warning("Planning without MCP servers: couldn't list them (%s: %s)", type(exc).__name__, detail)
        return []


@app.post("/api/meta-planner/decompose", response_model=PlannedBlueprint)
def decompose(
    payload: DecomposeRequest,
    claude_dir: Path = Depends(get_claude_dir),
    client: anthropic.Anthropic = Depends(get_anthropic_client),
    model: ResolvedModel = Depends(get_model),
    redis_client: redis.Redis = Depends(get_redis),
    registry_search: RegistrySearch = Depends(get_registry_search),
    build_servers: CustomBuilder = Depends(get_custom_builder),
) -> PlannedBlueprint:
    """Story 2.1: decompose a submitted intent into a `DagBlueprint` preview
    (main orchestrator + subagents). Story 3.1b: the blueprint is stored
    server-side (24 h) and returned with its `plan_id`.

    No `.claude/` write and no agent runs. The project root is
    `claude_dir`'s parent -- the same repo root `get_claude_dir()` resolves
    relative to.

    Story 4.1a: planning does start the project's approved configured MCP
    servers (only those Claude Code would start, and the policy allows)
    just to list their tools, then stops them, and gives the planner their
    names and tools -- never their configuration. If that fails, planning
    goes on without servers.

    Story 4.3a: when the planner names capabilities none of them provides
    and registry search is on (Settings), the MCP Registry is searched for
    those words only, between the planner's two passes. If it can't be
    reached, Pre-Flight says so. Story 4.3e: services the built-in list of
    official servers knows are never searched (the list is used even with
    registry search off), and only official servers are offered.

    Story 4.4: with "Build custom servers" on (Settings), a capability with
    no official server, or one your server falls short of, gets a custom
    FastMCP server: one more Claude call per server writes its tool spec
    (from the sanitised words only), and it is started locally to list its
    tools (no call to the service). Its files are kept under
    `~/.claude-wrapper/servers/<plan_id>/` and removed when the plan
    expires.
    """
    project_root = claude_dir.parent.resolve()
    # Check the plan store first, so a down Redis costs no Claude call.
    with redis_call():
        redis_client.ping()
    # A blank intent is rejected before any server is started.
    if not payload.intent.strip():
        raise MetaPlannerValidationError("intent must not be blank")
    mcp_servers = _servers_for_planning(project_root)
    settings = app_settings.load()
    searching = settings.registry_search
    plan_id = new_plan_id()
    try:
        custom_build.sweep()
    except OSError as exc:
        logger.warning("Could not remove expired custom MCP servers: %s", type(exc).__name__)

    def build_custom(requests: list[custom_build.CustomRequest]) -> list[custom_build.CustomOutcome]:
        taken = [server.name for server in mcp_servers]
        return build_servers(client, model.model, plan_id, requests, taken, project_root)
    outcome: dict = {"searched": False, "off": False, "unreachable": False, "partial": False}
    report: dict = {}

    def find_servers(words: list[str]) -> mcp_registry.SearchResult:
        # Story 4.3e: `answered` says which words were really checked; the
        # others' placeholders say so.
        if not words:
            return mcp_registry.SearchResult()
        if not searching:
            outcome["off"] = True
            return mcp_registry.SearchResult()
        outcome["searched"] = True
        try:
            result = registry_search(words)
        except (KeyboardInterrupt, SystemExit):
            raise
        except BaseException as exc:  # noqa: BLE001 -- planning must not depend on the registry
            logger.warning("Couldn't search the MCP Registry: %s", type(exc).__name__)
            outcome["unreachable"] = True
            return mcp_registry.SearchResult(unreachable=True)
        outcome["unreachable"] = result.unreachable
        outcome["partial"] = result.partial
        return result

    try:
        blueprint = decompose_task(
            payload.intent,
            project_root,
            client,
            model=model.model,
            mcp_servers=mcp_servers,
            find_servers=find_servers,
            report=report,
            build_custom=build_custom,
            custom_off=not settings.build_custom_servers,
        )
    except MetaPlannerLLMError as exc:
        custom_build.remove_plan(plan_id)
        message = model_rejection_message(exc.__cause__, model) if exc.__cause__ else None
        if message is None:
            raise
        raise MetaPlannerLLMError(message) from exc
    except BaseException:
        custom_build.remove_plan(plan_id)
        raise
    try:
        save_plan(
            redis_client,
            blueprint,
            project_root=project_root,
            registry_notes=_registry_notes(outcome, report),
            plan_id=plan_id,
        )
    except BaseException:
        custom_build.remove_plan(plan_id)
        raise
    return PlannedBlueprint(**blueprint.model_dump(), plan_id=plan_id)


def _registry_notes(outcome: dict, report: dict) -> list[str]:
    """What Pre-Flight says about how planning looked for official servers.
    Story 4.3e: the built-in list is used whatever the registry did; a
    capability with no official server gets a placeholder row instead of a
    note."""
    notes: list[str] = []
    if outcome["off"]:
        notes.append(REGISTRY_OFF_NOTE)
    elif outcome["searched"] and outcome["unreachable"]:
        notes.append(REGISTRY_UNREACHABLE_NOTE)
    elif outcome["searched"] and outcome["partial"]:
        notes.append(REGISTRY_PARTIAL_NOTE)
    if report.get("found"):
        if report.get("second_pass") == "failed":
            notes.append(REGISTRY_PASS_FAILED_NOTE)
        elif not report.get("used_found"):
            notes.append(REGISTRY_UNUSED_NOTE)
    return notes


def _plan_project(redis_client: redis.Redis, plan_id: str) -> Path:
    """The project a plan was made in, checked again now. Plans from before
    Story 1.5a don't know it: they use the current project."""
    stored = load_plan_project(redis_client, plan_id)
    if stored is not None:
        return stored_project(stored, "plan")
    return current_project_root()


@app.post("/api/preflight/checklist", response_model=PreflightChecklist)
def preflight_checklist(
    payload: PreflightChecklistRequest,
    redis_client: redis.Redis = Depends(get_redis),
) -> PreflightChecklist:
    """Story 3.1a/3.1b: derive the per-agent file/MCP checklist for a stored
    plan. Saved grants are read only to pre-check matching items; nothing
    is written. Story 1.5a: from the plan's own project's grants, whatever
    project is current now."""
    plan = load_plan(redis_client, payload.plan_id)
    project_root = _plan_project(redis_client, payload.plan_id)
    # Story 4.1a: servers from config and the discovery cache only --
    # building the checklist never starts one.
    checklist = build_checklist(
        agents_to_run(plan, load_resume_note(redis_client, payload.plan_id)),
        project_root / ".claude",
        known_servers(project_root),
        # Story 4.3d: an official server that asked for a sign-in when it
        # was listed for this plan can't be ticked (kept with the plan, so
        # this holds after a restart too).
        _signed_out(redis_client, payload.plan_id),
    )
    checklist.registry_notes = load_registry_notes(redis_client, payload.plan_id)
    return checklist


def _signed_out(redis_client: redis.Redis, plan_id: str) -> set[str]:
    """Story 4.3d: a plan's found servers that asked for a sign-in."""
    remembered = {name for name, listing in mcp_registry.listings_for(plan_id).items() if listing.needs_sign_in}
    return remembered | load_sign_in_needed(redis_client, plan_id)


class FoundToolsRequest(BaseModel):
    plan_id: str
    agent_id: str
    node_id: str


class FoundTools(BaseModel):
    # listed: started, listed and stopped. needs_setup: it needs a key, so
    # it isn't started before the run. blocked: the policy denies it.
    # failed: it couldn't start or list (`reason`, scrubbed).
    # needs_sign_in (Story 4.3d): an official server asked for a sign-in
    # (OAuth), or signs you in (Story 4.3e). Story 4.3f: it stays ticked;
    # `reason` says what you'll be asked for during the run.
    status: str
    tools: list[ServerTool] = []
    tools_truncated: bool = False
    reason: str | None = None


@app.post("/api/preflight/found-tools", response_model=FoundTools)
async def preflight_found_tools(
    payload: FoundToolsRequest, request: Request, redis_client: redis.Redis = Depends(get_redis)
) -> FoundTools:
    """Story 4.3a: a found server was ticked in Pre-Flight, which approves
    running its code: start a keyless one from the plan's stored install
    spec only (never anything the client sends), list its tools, and stop
    it. Cached per plan and server. If the client goes away (it was
    unticked), the listing is cancelled and the server stopped."""
    plan = await anyio.to_thread.run_sync(lambda: load_plan(redis_client, payload.plan_id))
    project_root = await anyio.to_thread.run_sync(lambda: _plan_project(redis_client, payload.plan_id))
    node = next(
        (
            n
            for a in plan.agents
            if a.node_id == payload.agent_id
            for n in a.nodes
            if n.node_id == payload.node_id
        ),
        None,
    )
    server = node.mcp_server if node is not None else None
    if server is None or server.origin != "registry":
        raise PreflightValidationError(f"Agent {payload.agent_id!r} has no found server {payload.node_id!r}")
    if server.setup_needs:
        return FoundTools(status="needs_setup")
    # Story 4.3d: one that asked for a sign-in isn't asked again.
    if server.official and server.name in await anyio.to_thread.run_sync(
        lambda: load_sign_in_needed(redis_client, payload.plan_id)
    ):
        return FoundTools(status="needs_sign_in", reason=official_list.sign_in_warning(server, signed_out=True))
    policy = current_policy()
    listing_task = asyncio.ensure_future(
        mcp_registry.list_found_tools(payload.plan_id, server, project_root, policy.blocks)
    )
    try:
        while not listing_task.done():
            await asyncio.wait({listing_task}, timeout=0.25)
            if not listing_task.done() and await request.is_disconnected():
                listing_task.cancel()
                break
        listing = await listing_task
    except asyncio.CancelledError:
        listing_task.cancel()
        raise
    if listing.blocked:
        return FoundTools(status="blocked", reason=listing.reason)
    if listing.needs_sign_in:
        await anyio.to_thread.run_sync(lambda: save_sign_in_needed(redis_client, payload.plan_id, server.name))
        warning = official_list.sign_in_warning(server, signed_out=True)
        return FoundTools(status="needs_sign_in", reason=warning or listing.reason)
    if listing.reason is not None:
        return FoundTools(status="failed", reason=listing.reason)
    # Kept with the plan, so the ticked tools survive a backend restart.
    await anyio.to_thread.run_sync(
        lambda: save_found_tools(redis_client, payload.plan_id, server.name, listing.tools)
    )
    return FoundTools(status="listed", tools=listing.tools, tools_truncated=listing.truncated)


class CustomSpecRequest(BaseModel):
    plan_id: str
    agent_id: str
    node_id: str


class CustomSpecView(BaseModel):
    server: str
    host: str
    # The validated spec.json, as text.
    spec: str


@app.post("/api/preflight/custom-spec", response_model=CustomSpecView)
def preflight_custom_spec(payload: CustomSpecRequest, redis_client: redis.Redis = Depends(get_redis)) -> CustomSpecView:
    """Story 4.4: "View spec" -- a custom server's validated tool spec,
    read only, from the stored plan (never from the client). It holds no
    key: the key is asked for during the run."""
    plan = load_plan(redis_client, payload.plan_id)
    node = next(
        (n for a in plan.agents if a.node_id == payload.agent_id for n in a.nodes if n.node_id == payload.node_id),
        None,
    )
    server = node.mcp_server if node is not None else None
    if server is None or server.origin != "custom" or server.custom is None:
        raise PreflightValidationError(f"Agent {payload.agent_id!r} has no custom server {payload.node_id!r}")
    return CustomSpecView(server=server.name, host=server.custom.host, spec=server.custom.as_json())


# ---- Story 4.6: trying a custom server's tool before approving it ------------

MAX_TRY_BODY_BYTES = 64 * 1024
TRY_BODY_MESSAGE = "Send the plan, the custom server, its tool, the tool's arguments, and its key if it needs one."


class CustomTryResult(BaseModel):
    ok: bool
    # The tool's result as plain text (scrubbed and capped by the template).
    text: str


_LOCAL_HOST = re.compile(r"^(?:localhost|127\.0\.0\.1|\[::1\])(?::\d{1,5})?$")


def _try_request_problem(request: Request) -> JSONResponse | None:
    """Story 4.6 review: only this app's page may make a try. 415 unless
    the body is JSON (a cross-site form can't send it without a CORS
    preflight); 403 for an Origin that isn't the app's, or a Host that
    isn't this machine (DNS rebinding)."""
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        return _try_error(415, "preflight.try_not_json", "Send the try as application/json.")
    origin = request.headers.get("origin")
    if origin is not None and origin not in CORS_ORIGINS:
        return _try_error(403, "preflight.try_forbidden", "Only this app can try a tool.")
    if not _LOCAL_HOST.fullmatch(request.headers.get("host", "").lower()):
        return _try_error(403, "preflight.try_forbidden", "Only this app can try a tool.")
    return None


class RequestRefusedError(Exception):
    """A state-changing request that didn't come from this app's page."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


def from_this_app(request: Request) -> None:
    """Story 4.2 review: the custom-try protections (Story 4.6) for every
    state-changing run and permission endpoint, as one dependency. 415
    unless the request says JSON (a cross-site form can't, without a CORS
    preflight); 403 for an Origin that isn't the app's, or a Host that
    isn't this machine (DNS rebinding)."""
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise RequestRefusedError(415, "Send the request as application/json.")
    origin = request.headers.get("origin")
    if origin is not None and origin not in CORS_ORIGINS:
        raise RequestRefusedError(403, "Only this app can do that.")
    if not _LOCAL_HOST.fullmatch(request.headers.get("host", "").lower()):
        raise RequestRefusedError(403, "Only this app can do that.")


@app.exception_handler(RequestRefusedError)
async def handle_request_refused(request: Request, exc: RequestRefusedError) -> JSONResponse:
    code = "request.not_json" if exc.status_code == 415 else "request.forbidden"
    return JSONResponse(status_code=exc.status_code, content=ErrorEnvelope(error_code=code, message=str(exc)).model_dump())


def _try_error(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=ErrorEnvelope(error_code=code, message=message).model_dump())


async def _try_body(request: Request) -> dict | None:
    """The body, read here (never through FastAPI's validation, whose 422
    would echo the key). None when it isn't a small JSON object."""
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > MAX_TRY_BODY_BYTES):
        return None
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_TRY_BODY_BYTES:
            return None
    try:
        body = json.loads(bytes(raw) or b"null")
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


@app.post("/api/preflight/custom-try", response_model=CustomTryResult)
async def preflight_custom_try(request: Request, redis_client: redis.Redis = Depends(get_redis)) -> Response:
    """Story 4.6: "Try a tool" on a custom server of a stored plan, before
    it is approved (`{plan_id, server, tool, arguments, key?}`). The server
    is started from the plan's stored spec (never anything the client
    sends but the tool's arguments), that one tool is called, and the
    server is stopped: 30 s at most, one call at a time per server, the
    organisation's policy applies. The key is used for this call only:
    never stored, logged or returned. 400 names the field that's wrong."""
    refused = _try_request_problem(request)
    if refused is not None:
        return refused
    body = await _try_body(request)
    if body is None:
        return _try_error(400, "preflight.invalid_try", TRY_BODY_MESSAGE)
    plan_id, name, tool, arguments = body.get("plan_id"), body.get("server"), body.get("tool"), body.get("arguments", {})
    key = body.get("key") or None
    for field_name, value in (("plan_id", plan_id), ("server", name), ("tool", tool)):
        if not isinstance(value, str) or not value or len(value) > 300:
            return _try_error(400, "preflight.invalid_try", f"{field_name}: required")
    if key is not None and not isinstance(key, str):
        return _try_error(400, "preflight.invalid_try", "key: must be text")
    plan = await anyio.to_thread.run_sync(lambda: load_plan(redis_client, plan_id))
    project_root = await anyio.to_thread.run_sync(lambda: _plan_project(redis_client, plan_id))
    server = custom_try.find_server(plan, name)
    if server is None:
        return _try_error(400, "preflight.not_custom", custom_try.NOT_CUSTOM)
    try:
        result = await custom_try.try_tool(
            server, tool, arguments, key, blocks=current_policy().blocks, project_root=project_root
        )
    except custom_try.TryRefused as exc:
        return _try_error(400, "preflight.invalid_try", str(exc))
    except custom_try.TryBusy as exc:
        return _try_error(409, "preflight.try_busy", str(exc))
    except custom_build.InsideProject as exc:
        return _try_error(400, "preflight.invalid_try", str(exc))
    return JSONResponse(CustomTryResult(ok=result.ok, text=result.text).model_dump(), headers={"Cache-Control": "no-store"})


@app.post("/api/runs", response_model=StartRunResponse)
def create_run(
    payload: StartRunRequest,
    make_client: AgentClientFactory = Depends(get_agent_client),
    redis_client: redis.Redis = Depends(get_redis),
    checkpointer: BaseCheckpointSaver = Depends(get_checkpointer),
    launch: Launcher = Depends(get_run_launcher),
) -> StartRunResponse:
    """Story 3.1b: apply the Pre-Flight decisions to the stored plan, have
    the Engine provision the run, and dispatch its agents in the
    background. Agents never write project files; they may call the tools
    of the MCP servers approved for them (Story 4.1b).

    Story 1.5a: the run works in the project its plan was made in, with
    that project's configured model, whatever project is current now."""
    load_plan(redis_client, payload.plan_id)  # an unknown plan is a 404 first
    project_root = _plan_project(redis_client, payload.plan_id)
    run_id = start_run(
        payload.plan_id,
        payload.decisions,
        redis_client=redis_client,
        project_root=project_root,
        model=resolve_model_with_source(project_root / ".claude"),
        make_client=make_client,
        checkpointer=checkpointer,
        launch=launch,
    )
    return StartRunResponse(run_id=run_id)


def open_run(run_id: str, redis_client: redis.Redis = Depends(get_redis)) -> str:
    """Dependency for pages about one past run: a run that is only saved in
    the current project (Story 3.11) is loaded first, then works like any
    other. A run already stored opens whatever project is current, or none."""
    if Mirror(redis_client).run_exists(run_id):
        return run_id
    # Looked up only now, so viewing a stored run never needs a project.
    project_root = current_project_or_none()
    if project_root is not None:
        import_if_missing(redis_client, run_id, project_root)
    return run_id  # else nowhere to look: it is simply not found


def run_project(redis_client: redis.Redis, run_id: str) -> Path:
    """The project a run ran in (Story 1.5a), checked again now; never the
    current one. 409 `runs.project_unknown` for runs from before that."""
    mirror = Mirror(redis_client)
    if not mirror.run_exists(run_id):
        raise RunNotFoundError(f"Run {run_id!r} was not found.")
    stored = mirror.read_project(run_id)
    if stored is None:
        raise RunProjectUnknownError(RUN_PROJECT_UNKNOWN_MESSAGE)
    return stored_project(stored, "run")


@app.get("/api/runs", response_model=RunList)
def read_runs(
    claude_dir: Path = Depends(get_claude_dir), redis_client: redis.Redis = Depends(get_redis)
) -> RunList:
    """Stories 3.10 and 3.11: every stored or saved run, newest first.
    Story 1.5a: the current project's runs, and older runs that don't know
    their project."""
    return list_all_runs(redis_client, claude_dir.parent)


@app.get("/api/runs/{run_id}/save", response_model=SavePreview)
def read_save(run_id: str = Depends(open_run), redis_client: redis.Redis = Depends(get_redis)) -> SavePreview:
    """Story 3.11: what saving would write, and likely secrets in it."""
    return preview_save(redis_client, run_id, run_project(redis_client, run_id))


@app.post("/api/runs/{run_id}/save", response_model=SaveResponse)
def create_save(
    payload: SaveRequest,
    run_id: str = Depends(open_run),
    redis_client: redis.Redis = Depends(get_redis),
) -> SaveResponse:
    """Story 3.11: write the run to its own project as files. Never commits."""
    project_root = run_project(redis_client, run_id)
    return SaveResponse(folder=save_run(redis_client, run_id, project_root, hide_secrets=payload.hide_secrets))


@app.get("/api/runs/{run_id}/resume", response_model=ResumePreview)
def read_resume(
    run_id: str = Depends(open_run),
    rerun: list[str] = Query(default=[]),
    redis_client: redis.Redis = Depends(get_redis),
) -> ResumePreview:
    """Story 3.10: which agents resuming would keep and run, and which kept
    ones read files that have changed. Starts nothing."""
    return preview_resume(redis_client, run_id, set(rerun), run_project(redis_client, run_id))


@app.post("/api/runs/{run_id}/resume", response_model=PlannedBlueprint)
def create_resume_plan(
    payload: ResumeRequest,
    run_id: str = Depends(open_run),
    redis_client: redis.Redis = Depends(get_redis),
) -> PlannedBlueprint:
    """Story 3.10: a plan that continues this run, for Pre-Flight to
    approve, estimated for the configured model. Starts nothing; no Claude
    call. Story 1.5a: planned in the run's own project, with its model."""
    project_root = run_project(redis_client, run_id)
    model = resolve_model_with_source(project_root / ".claude")
    return plan_resume(redis_client, run_id, set(payload.rerun), project_root, model.model)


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


@app.post("/api/runs/{run_id}/agents/{agent_id}/stop", response_model=RunView, dependencies=[Depends(from_this_app)])
def stop_run_agent(run_id: str, agent_id: str, redis_client: redis.Redis = Depends(get_redis)) -> RunView:
    """Story 3.6: stop one agent now and cancel everything that depends on
    it. Does nothing to an agent that already finished."""
    return stop_agent(redis_client, run_id, agent_id)


class PushRequest(BaseModel):
    # Empty means "continue".
    guidance: str = Field(default="", max_length=10_000)


@app.post("/api/runs/{run_id}/agents/{agent_id}/push", response_model=RunView, dependencies=[Depends(from_this_app)])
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


@app.post("/api/runs/{run_id}/agents/{agent_id}/answer", response_model=RunView, dependencies=[Depends(from_this_app)])
def answer_run_agent(
    run_id: str, agent_id: str, payload: AnswerRequest, redis_client: redis.Redis = Depends(get_redis)
) -> RunView:
    """Story 3.8: answer the question an agent is waiting on. It continues
    from the text it had written. 409 if it isn't waiting on a question."""
    return answer_agent(redis_client, run_id, agent_id, payload.answer)


SETUP_BODY_MESSAGE = "Send the server, its scope, and either a value for each field or skip."
MAX_SETUP_VALUE_CHARS = 10_000


def _setup_payload(body: object) -> tuple[str, str, dict[str, str] | None]:
    """The setup request's server, scope and values (None: skip). Checked
    here, not by FastAPI, so a rejected request never echoes a value."""
    if not isinstance(body, dict):
        raise SetupValuesError(SETUP_BODY_MESSAGE)
    server, scope, values, skip = body.get("server"), body.get("scope"), body.get("values"), body.get("skip")
    if not isinstance(server, str) or not isinstance(scope, str) or len(server) > 300 or len(scope) > 20:
        raise SetupValuesError(SETUP_BODY_MESSAGE)
    if skip is True:
        return server, scope, None
    if not isinstance(values, dict) or len(values) > 20:
        raise SetupValuesError(SETUP_BODY_MESSAGE)
    for name, value in values.items():
        if not isinstance(value, str) or len(name) > 200 or len(value) > MAX_SETUP_VALUE_CHARS:
            raise SetupValuesError(SETUP_BODY_MESSAGE)
    return server, scope, dict(values)


@app.post("/api/runs/{run_id}/agents/{agent_id}/setup", response_model=RunView, dependencies=[Depends(from_this_app)])
async def setup_run_agent(
    run_id: str, agent_id: str, request: Request, redis_client: redis.Redis = Depends(get_redis)
) -> RunView:
    """Story 4.3a: give the credentials a found MCP server needs, or skip
    it (`{server, scope, values | skip}`). Values are kept in this
    process's memory for the run only; never stored, logged or echoed.
    409 if the agent isn't waiting on that server."""
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > MAX_SETUP_BODY_BYTES):
        raise SetupValuesError(SETUP_BODY_MESSAGE)
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_SETUP_BODY_BYTES:
            raise SetupValuesError(SETUP_BODY_MESSAGE)
    try:
        body = json.loads(bytes(raw) or b"null")
    except ValueError:
        body = None
    server, scope, values = _setup_payload(body)
    return await anyio.to_thread.run_sync(lambda: give_setup(redis_client, run_id, agent_id, server, scope, values))


# ---- Story 4.3f: signing in to a company's hosted server ----------------------

_NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"}


def _sign_in_page(message: str, status_code: int) -> HTMLResponse:
    """A tiny page for the browser tab: never a code, a state or a link."""
    body = (
        "<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>Sign-in</title></head>"
        f"<body><p>{message}</p></body></html>"
    )
    return HTMLResponse(body, status_code=status_code, headers=_NO_STORE)


# Not "signed in" yet: the code is exchanged after this; the drawer says how
# it went.
SIGNED_IN_PAGE = "Finishing the sign-in — go back to the app."
NOT_COMPLETED_PAGE = "The sign-in wasn't completed. You can close this tab."
UNKNOWN_SIGN_IN_PAGE = "This sign-in isn't waiting any more. You can close this tab."


@app.get(mcp_oauth.SIGN_IN_PATH + "/{flow_id}")
def open_sign_in(flow_id: str) -> Response:
    """Send the browser on to the company's sign-in page of a sign-in that
    waits on it (checked: https, on the authorization server discovered).
    The page's URL is never stored or shown; this link carries only the
    flow's id."""
    opened = mcp_oauth.open_sign_in(flow_id)
    if opened is None:
        return _sign_in_page(UNKNOWN_SIGN_IN_PAGE, 404)
    url, cookie, nonce = opened
    # Single use. The redirect necessarily carries the sign-in's `state` to
    # the browser (OAuth needs it there); the nonce cookie ties the callback
    # to this browser (login CSRF).
    response = RedirectResponse(url, status_code=302, headers=_NO_STORE)
    response.set_cookie(
        cookie,
        nonce,
        max_age=int(mcp_oauth.SIGN_IN_TIMEOUT_SECONDS) + 60,
        path="/api/oauth",
        httponly=True,
        samesite="lax",
    )
    return response


@app.get(mcp_oauth.CALLBACK_PATH)
def oauth_callback(request: Request) -> HTMLResponse:
    """Where the company sends the browser after you approve. Resolves the
    sign-in only for a known, pending `state`; anything else is a 400.
    Never echoes, logs or redirects with the code or the state."""
    query = request.query_params
    state, code, error = query.get("state"), query.get("code"), query.get("error")
    if not mcp_oauth.complete(state, code, error, dict(request.cookies)):
        return _sign_in_page(UNKNOWN_SIGN_IN_PAGE, 400)
    page = _sign_in_page(NOT_COMPLETED_PAGE if error or not code else SIGNED_IN_PAGE, 200)
    for name in request.cookies:
        if name.startswith("cw_sign_in_"):
            page.delete_cookie(name, path="/api/oauth")
    return page


# ---- Story 4.3b: keep a found server --------------------------------------

KEEP_BODY_MESSAGE = "Send where to keep it, the preview's hash, and any values asked for."


async def _read_small_json(request: Request, message: str) -> object:
    """A small JSON body, read here so a rejected one is never echoed."""
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > MAX_SETUP_BODY_BYTES):
        raise mcp_keep.KeepValuesError(message)
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_SETUP_BODY_BYTES:
            raise mcp_keep.KeepValuesError(message)
    try:
        return json.loads(bytes(raw) or b"null")
    except ValueError:
        return None


class _KeepBody:
    """A keep request's fields, checked here, not by FastAPI, so a rejected
    request never echoes a value."""

    def __init__(self, body: object, *, needs_hash: bool) -> None:
        if not isinstance(body, dict):
            raise mcp_keep.KeepValuesError(KEEP_BODY_MESSAGE)
        place, scope, name = body.get("place"), body.get("scope", "run"), body.get("name")
        expected, values = body.get("expected_hash"), body.get("values")
        if place not in mcp_keep.PLACES or not isinstance(scope, str) or len(scope) > 20:
            raise mcp_keep.KeepValuesError(KEEP_BODY_MESSAGE)
        if name is not None and (not isinstance(name, str) or len(name) > 200):
            raise mcp_keep.KeepValuesError(KEEP_BODY_MESSAGE)
        if needs_hash and (not isinstance(expected, str) or len(expected) > 200):
            raise mcp_keep.KeepValuesError(KEEP_BODY_MESSAGE)
        if values is not None:
            if not needs_hash or not isinstance(values, dict) or len(values) > 20:
                raise mcp_keep.KeepValuesError(KEEP_BODY_MESSAGE)
            for key, value in values.items():
                if not isinstance(value, str) or len(key) > 200 or len(value) > MAX_SETUP_VALUE_CHARS:
                    raise mcp_keep.KeepValuesError(KEEP_BODY_MESSAGE)
        self.place: mcp_keep.Place = place
        self.scope: str = scope
        self.name: str | None = name
        self.expected: str = expected if isinstance(expected, str) else ""
        self.values: dict[str, str] | None = dict(values) if isinstance(values, dict) else None


def _keep_run(redis_client: redis.Redis, run_id: str) -> tuple[RunView, Path]:
    return get_run(redis_client, run_id), run_project(redis_client, run_id)


@app.get("/api/runs/{run_id}/keep-offers", response_model=mcp_keep.KeepOffers)
def read_keep_offers(
    run_id: str = Depends(open_run), redis_client: redis.Redis = Depends(get_redis)
) -> mcp_keep.KeepOffers:
    """Story 4.3b: once the run has finished, the found servers it used
    that can be kept in the developer's Claude Code config."""
    run, project_root = _keep_run(redis_client, run_id)
    return mcp_keep.offers(redis_client, run, project_root)


@app.post("/api/runs/{run_id}/keep-offers/{server:path}/preview", response_model=mcp_keep.KeepPreview, dependencies=[Depends(from_this_app)])
async def preview_keep(
    server: str, request: Request, run_id: str = Depends(open_run), redis_client: redis.Redis = Depends(get_redis)
) -> mcp_keep.KeepPreview:
    """Story 4.3b: exactly what keeping would write (`{place, scope?,
    name?}`), masked. Writes nothing."""
    body = _KeepBody(await _read_small_json(request, KEEP_BODY_MESSAGE), needs_hash=False)

    def work() -> mcp_keep.KeepPreview:
        run, project_root = _keep_run(redis_client, run_id)
        return mcp_keep.preview(redis_client, run, project_root, server, body.place, body.scope, body.name)

    return await anyio.to_thread.run_sync(work)


@app.post("/api/runs/{run_id}/keep-offers/{server:path}/keep", response_model=mcp_keep.KeepOffer, dependencies=[Depends(from_this_app)])
async def keep_server(
    server: str, request: Request, run_id: str = Depends(open_run), redis_client: redis.Redis = Depends(get_redis)
) -> mcp_keep.KeepOffer:
    """Story 4.3b: write the server to `.mcp.json` (project) or
    `~/.claude.json` (local), `{place, expected_hash, scope?, name?,
    values?}`. Values are never echoed, logged or stored anywhere else.
    409 when the config changed since the preview or can't be read."""
    body = _KeepBody(await _read_small_json(request, KEEP_BODY_MESSAGE), needs_hash=True)

    def work() -> mcp_keep.KeepOffer:
        run, project_root = _keep_run(redis_client, run_id)
        return mcp_keep.keep(
            redis_client, run, project_root, server, body.place, body.values, body.expected, body.scope, body.name
        )

    return await anyio.to_thread.run_sync(work)


@app.post("/api/runs/{run_id}/keep-offers/{server:path}/dismiss", response_model=mcp_keep.KeepOffers, dependencies=[Depends(from_this_app)])
def dismiss_keep(
    server: str,
    scope: str = Query(default="run", max_length=20),
    run_id: str = Depends(open_run),
    redis_client: redis.Redis = Depends(get_redis),
) -> mcp_keep.KeepOffers:
    """Story 4.3b: "Not now" -- the offer is gone for this run, and the
    credentials held for it are cleared. 409 unless the offer is open."""
    run, project_root = _keep_run(redis_client, run_id)
    return mcp_keep.dismiss(redis_client, run, project_root, server, scope)


@app.post("/api/runs/{run_id}/agents/{agent_id}/stop-waiting", response_model=RunView, dependencies=[Depends(from_this_app)])
def stop_waiting_run_agent(run_id: str, agent_id: str, redis_client: redis.Redis = Depends(get_redis)) -> RunView:
    """Story 3.8: Stop on an agent's question, as Stop does, cancelling what
    depends on it. 409 if it isn't waiting on an answer any more (an answer
    got there first), so a resumed agent is never stopped by a stale drawer."""
    return stop_agent(redis_client, run_id, agent_id, only_if_waiting=True)


@app.post("/api/runs/{run_id}/agents/{agent_id}/cancel", response_model=RunView, dependencies=[Depends(from_this_app)])
def cancel_run_agent(run_id: str, agent_id: str, redis_client: redis.Redis = Depends(get_redis)) -> RunView:
    """Story 3.7: cancel an agent in trouble, as Stop does, cancelling what
    depends on it. 409 if it isn't in trouble (a push got there first)."""
    return stop_agent(redis_client, run_id, agent_id, only_in_trouble=True)


@app.post("/api/runs/{run_id}/stop", response_model=RunView, dependencies=[Depends(from_this_app)])
def stop_whole_run(run_id: str, redis_client: redis.Redis = Depends(get_redis)) -> RunView:
    """Story 3.6: stop every agent that hasn't finished."""
    return stop_run(redis_client, run_id)


class RevokeServerRequest(BaseModel):
    # None: every scope the server was approved in for this run.
    scope: str | None = Field(default=None, max_length=50)


@app.post("/api/runs/{run_id}/servers/{server:path}/revoke", response_model=RevokeResult, dependencies=[Depends(from_this_app)])
def revoke_run_server(
    run_id: str,
    server: str,
    payload: RevokeServerRequest | None = None,
    redis_client: redis.Redis = Depends(get_redis),
) -> RevokeResult:
    """Story 4.2: cut `server` off in this run now. Every agent using it is
    stopped through Stop's path, its processes stop, and nothing in the
    run starts it again. Revoking twice, or after the run ended, changes
    nothing (`revoked` false, with a message)."""
    return revoke_server(redis_client, run_id, server, payload.scope if payload else None)


@app.get("/api/settings/current", response_model=CurrentConfiguration)
def current_configuration(claude_dir: Path = Depends(get_claude_dir)) -> CurrentConfiguration:
    """FR-3: read-only summary of what's already configured in `.claude/`.

    Walks live on-disk state fresh on every request (no cached snapshot) and
    never writes anything.
    """
    return get_current_configuration(claude_dir)


@app.get("/api/app-settings", response_model=AppSettings)
def read_app_settings() -> AppSettings:
    """Story 4.3a: the app's own settings (registry search on or off)."""
    return app_settings.load()


@app.put("/api/app-settings", response_model=AppSettings)
def write_app_settings(payload: AppSettings) -> AppSettings:
    """Story 4.3a: save the app's own settings to
    `~/.claude-wrapper/settings.json`, atomically. Story 4.4: a setting
    left out keeps its saved value."""
    return app_settings.update(payload.model_dump(include=payload.model_fields_set))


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


@app.post("/api/permission-grants", response_model=PermissionGrant, dependencies=[Depends(from_this_app)])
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


def _granted_server(grant: PermissionGrant | None) -> str | None:
    """The server an MCP grant names, or None."""
    return grant_server(grant.target) if grant is not None and grant.kind == "mcp" else None


def _still_granted(claude_dir: Path, server: str) -> bool:
    """Story 4.2: whether any grant, in either file and in any form
    (`x`, `mcp__x`, `mcp__x__*`, `mcp__x__tool`), still names the server."""
    return any(_granted_server(g) == server for g in list_grants(claude_dir).grants)


def _cut_off_ungranted(redis_client: redis.Redis, claude_dir: Path, server: str | None) -> dict[str, Any]:
    """Story 4.2: once no grant names `server`, cut it off in this
    project's running runs. Never raises: each run's failure is reported
    in `cut_off_error`, after the rule change is already saved."""
    if server is None:
        return {}
    if _still_granted(claude_dir, server):
        return {"cut_off": [], "still_granted": True}
    results, errors = revoke_for_grant(redis_client, claude_dir.parent, server)
    body: dict[str, Any] = {"cut_off": [r.model_dump(mode="json") for r in results]}
    if errors:
        body["cut_off_error"] = "; ".join(errors)
    return body


@app.patch("/api/permission-grants/{grant_id}", dependencies=[Depends(from_this_app)])
def update_permission_grant(
    grant_id: str,
    payload: UpdatePermissionGrantRequest,
    claude_dir: Path = Depends(get_claude_dir),
    redis_client: redis.Redis = Depends(get_redis),
) -> dict[str, Any]:
    """Edit an existing grant's kind/target, and/or move it between `local`
    and `team` scope -- regardless of which file it currently lives in.
    Only the provided fields change. Story 4.2: if the change leaves the
    old server with no grant, it is cut off in running runs as a revoke
    would (`cut_off`, alongside the grant's own fields)."""
    before = next((g for g in list_grants(claude_dir).grants if g.id == grant_id), None)
    updated = update_grant(claude_dir, grant_id, kind=payload.kind, target=payload.target, scope=payload.scope)
    body: dict[str, Any] = updated.model_dump(mode="json")
    old = _granted_server(before)
    if old is not None and old != _granted_server(updated):
        body.update(_cut_off_ungranted(redis_client, claude_dir, old))
    return body


@app.get("/api/permission-grants/cut-offs")
def permission_grant_cut_offs(
    claude_dir: Path = Depends(get_claude_dir),
    redis_client: redis.Redis = Depends(get_redis),
) -> dict[str, dict[str, int]]:
    """Story 4.2: for each MCP grant whose revoke would cut its server off
    (no other grant names it), how many agents of this project's running
    runs it would stop (`agents`), and how many more would run without it
    (`without`). Only grants with any. Changes nothing."""
    grants = list_grants(claude_dir).grants
    named: dict[str, int] = {}
    for grant in grants:
        server = _granted_server(grant)
        if server is not None:
            named[server] = named.get(server, 0) + 1
    stopped: dict[str, int] = {}
    without: dict[str, int] = {}
    for grant in grants:
        server = _granted_server(grant)
        if server is None or named[server] > 1:
            continue
        found = grant_cut_offs(redis_client, claude_dir.parent, grant.target)
        stop = sum(len(s) for s, _ in found.values())
        rest = sum(len(w) for _, w in found.values())
        if stop:
            stopped[grant.id] = stop
        if rest:
            without[grant.id] = rest
    return {"agents": stopped, "without": without}


@app.delete("/api/permission-grants/{grant_id}", dependencies=[Depends(from_this_app)])
def delete_permission_grant(
    grant_id: str,
    claude_dir: Path = Depends(get_claude_dir),
    redis_client: redis.Redis = Depends(get_redis),
) -> dict[str, Any]:
    """FR-6: revoke one grant by id, regardless of which file (`local` or
    `team`) it currently lives in. Story 4.2: the rule is removed from
    its file first; then, for an MCP grant whose server no other grant
    names, the server is cut off in every running run of this project
    that uses it (`cut_off`). A run that can't be cut off (Redis down) is
    reported in `cut_off_error`; the server is still revoked in it and its
    agents signalled. Never a 500 once the rule is removed."""
    server = _granted_server(next((g for g in list_grants(claude_dir).grants if g.id == grant_id), None))
    revoke_grant(claude_dir, grant_id)
    body: dict[str, Any] = {"status": "revoked", "id": grant_id}
    try:
        body.update(_cut_off_ungranted(redis_client, claude_dir, server))
    except Exception as exc:  # noqa: BLE001 -- the rule is removed already
        logger.exception("cutting off the revoked grant's server failed")
        body["cut_off_error"] = str(exc) or type(exc).__name__
    return body


# --- Story 1.5a: choosing the project -------------------------------------


class ProjectInfo(BaseModel):
    path: str
    name: str
    # The current Git branch, read-only; None when it isn't a Git repository.
    branch: str | None = None
    # Story 1.5b: the top of the git repo it is in (a parent's when it is a
    # subfolder); None when it isn't in one.
    repo_root: str | None = None


class CurrentProject(BaseModel):
    project: ProjectInfo | None
    # True when CLAUDE_WRAPPER_CLAUDE_DIR sets the project: the chooser is off.
    locked: bool = False
    # Why the remembered project can't be used, if it can't.
    problem: str | None = None
    # The folder the app was started from, offered when it could be the project.
    suggestion: str | None = None
    # Story 1.5b test mode: file:// clone URLs are allowed (a banner says so).
    allow_file_urls: bool = False
    # Story 1.5b: a new folder was made and opened, but `git init` failed.
    git_error: str | None = None
    # Story 1.5b: something to tell about a new folder, e.g. no new repo
    # because it is already in one.
    notice: str | None = None
    # Story 1.5b: whether git can be run at all.
    git_available: bool = True


class RecentProject(BaseModel):
    path: str
    name: str
    opened_at: str
    # Its folder is gone or can't be used; it can't be opened.
    missing: bool = False


class RecentProjects(BaseModel):
    projects: list[RecentProject]


class ChooseProjectRequest(BaseModel):
    path: str = Field(max_length=4096)
    # Needed for the home folder, `/`, a folder above home or one holding the app.
    confirm_broad: bool = False


class CreateProjectRequest(BaseModel):
    parent: str = Field(max_length=4096)
    name: str = Field(max_length=255)
    # Story 1.5b: also `git init` the new folder (no commit).
    init: bool = False


class CloneRequest(BaseModel):
    url: str = Field(max_length=4096)
    parent: str = Field(max_length=4096)
    name: str = Field(max_length=255)
    # Needed when the cloned folder itself is broad (home, `/`, above home
    # or holding the app); a broad parent such as home is fine.
    confirm_broad: bool = False


class InitRequest(BaseModel):
    # Needed while a run of this project may be executing.
    confirm_running: bool = False


class BranchRequest(BaseModel):
    name: str = Field(max_length=255)
    # True: a new branch from the current one; False: switch to `name`.
    create: bool = False
    # Needed while a run of this project is executing.
    confirm_running: bool = False


class BranchChange(BaseModel):
    current: CurrentProject
    branches: BranchList


def _project_info(root: Path) -> ProjectInfo:
    top = git_ops.repo_root(root)
    return ProjectInfo(
        path=str(root),
        name=root.name or str(root),
        branch=current_branch(root),
        repo_root=None if top is None else str(top),
    )


def _suggestion() -> str | None:
    try:
        cwd = check_project(os.getcwd())
    except (ProjectPathError, OSError):
        return None
    return None if needs_confirm(cwd) else str(cwd)


def _check_unlocked() -> None:
    if _env_locked():
        raise ProjectLockedError(LOCKED_MESSAGE)


def _current_view() -> CurrentProject:
    locked = _env_locked()
    try:
        root = current_project_root()
    except ProjectNotChosenError as exc:
        remembered = locked or project_store.load().current is not None
        return CurrentProject(
            project=None,
            locked=locked,
            problem=str(exc) if remembered else None,
            suggestion=None if locked else _suggestion(),
            allow_file_urls=git_ops.allow_file_urls(),
            git_available=git_ops.git_available(),
        )
    return CurrentProject(
        project=_project_info(root),
        locked=locked,
        allow_file_urls=git_ops.allow_file_urls(),
        git_available=git_ops.git_available(),
    )


@app.get("/api/projects/current", response_model=CurrentProject)
def read_current_project() -> CurrentProject:
    """Story 1.5a: the project every feature works on, if one is chosen."""
    return _current_view()


@app.put("/api/projects/current", response_model=CurrentProject)
def choose_project(payload: ChooseProjectRequest) -> CurrentProject:
    """Story 1.5a: make an existing folder the project. Refuses a missing or
    unreadable path, a file, and the app's own repo. A broad folder (home,
    `/`, above home, or one holding the app) needs `confirm_broad`. Runs
    already going keep their own project."""
    _check_unlocked()
    root = check_project(payload.path)
    warning = needs_confirm(root)
    if warning is not None and not payload.confirm_broad:
        raise BroadFolderError(warning)
    project_store.set_current(root)
    return _current_view()


@app.post("/api/projects/create", response_model=CurrentProject)
def create_project(payload: CreateProjectRequest) -> CurrentProject:
    """Story 1.5a: make a new, empty folder and open it as the project.
    Refuses a name that already exists there. If the choice can't be saved,
    the new folder is removed again. Story 1.5b: with `init`, also `git init`
    it (no commit) unless it is inside a repo already; when that fails the
    folder is kept and opened, and `git_error` says why."""
    _check_unlocked()
    created = create_folder(payload.parent, payload.name)
    try:
        project_store.set_current(check_project(str(created)))
    except BaseException:
        try:
            created.rmdir()  # only ever the empty folder just made
        except OSError:
            pass
        raise
    git_error = notice = None
    if payload.init:
        top = git_ops.repo_root(created)
        if top is not None:
            notice = f"No new repo: this folder is already in the git repo at {top}."
        else:
            try:
                git_ops.init_repo(created)
            except GitError as exc:
                git_error = f"The folder was created, but no git repo was made: {exc}"
    view = _current_view()
    view.git_error, view.notice = git_error, notice
    return view


@app.get("/api/projects/recent", response_model=RecentProjects)
def read_recent_projects() -> RecentProjects:
    """Story 1.5a: the last 10 projects, most recent first. One whose folder
    is gone is marked missing."""
    projects = []
    for entry in project_store.load().recent:
        try:
            check_project(entry.path)
            missing = False
        except ProjectPathError:
            missing = True
        path = Path(entry.path)
        projects.append(
            RecentProject(path=entry.path, name=path.name or entry.path, opened_at=entry.opened_at, missing=missing)
        )
    return RecentProjects(projects=projects)


@app.get("/api/projects/browse", response_model=FolderListing)
def browse_folders(path: str | None = Query(default=None, max_length=4096), show_hidden: bool = False) -> FolderListing:
    """Story 1.5a: the folders in a folder (home when none is given), at
    most 500, for picking a project. Never lists files."""
    return list_folders(path, show_hidden)


# --- Story 1.5b: git actions ----------------------------------------------


@app.post("/api/projects/clone", response_model=CloneView)
def start_clone(payload: CloneRequest) -> CloneView:
    """Story 1.5b: clone a repo into `parent/name` with the developer's own
    git setup, in the background; poll its progress. https, ssh and
    `user@host:path` URLs only. The target must not exist or be empty. The
    cloned folder gets 1.5a's checks: not in the app's repo, and a broad
    result needs `confirm_broad`. It never becomes the project by itself:
    on success the chooser opens it."""
    _check_unlocked()
    git_ops.check_clone_url(payload.url)
    target = git_ops.clone_target(payload.parent, payload.name)
    warning = needs_confirm(target)
    if warning is not None and not payload.confirm_broad:
        raise BroadFolderError(warning)
    return git_ops.start_clone(payload.url, target).view()


class CloneNotFoundError(Exception):
    pass


@app.exception_handler(CloneNotFoundError)
async def handle_clone_not_found(request: Request, exc: CloneNotFoundError) -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content=ErrorEnvelope(
            error_code="project.clone_not_found",
            message="The clone was lost; check the folder and try again.",
        ).model_dump(),
    )


@app.get("/api/projects/clone/{job_id}", response_model=CloneView)
def read_clone(job_id: str) -> CloneView:
    """Story 1.5b: a clone's state and git's latest progress line."""
    job = git_ops.get_clone(job_id)
    if job is None:
        raise CloneNotFoundError()
    return job.view()


@app.delete("/api/projects/clone/{job_id}", response_model=CloneView)
def cancel_clone(job_id: str) -> CloneView:
    """Story 1.5b: stop a clone; its partial folder is removed. `cancelling`
    while the clean-up is still going."""
    job = git_ops.cancel_clone(job_id)
    if job is None:
        raise CloneNotFoundError()
    return job.view()


@app.get("/api/projects/branches", response_model=BranchList)
def read_branches() -> BranchList:
    """Story 1.5b: the current project's local branches, then remote ones
    not yet local, as of the last fetch (the app never fetches)."""
    return git_ops.list_branches(current_project_root())


def _resolved_or_none(path: str) -> Path | None:
    try:
        return Path(path).resolve()
    except (OSError, RuntimeError):
        return None


def _check_no_run(root: Path, redis_client: redis.Redis, action: str) -> None:
    """RunExecutingError when a run may be using this project's repo: one
    not finished (or of unknown status) whose folder is in the same repo
    (not a nested one). When runs can't be read, a confirm too."""
    top = git_ops.repo_root(root) or root
    try:
        runs = list_runs(redis_client)
    except StoreUnavailableError:
        raise RunExecutingError(RUN_UNKNOWN_WARNINGS[action], "project.run_unknown") from None
    for run in runs:
        if not run.project_root or run.status in TERMINAL_STATUSES:
            continue
        path = _resolved_or_none(run.project_root)
        if path is None or not (path == top or top in path.parents):
            continue
        if path != top and path.exists() and (git_ops.repo_root(path) or path) != top:
            continue  # a nested repo of its own
        raise RunExecutingError(RUN_EXECUTING_WARNINGS[action])


@app.post("/api/projects/branch", response_model=BranchChange)
def change_branch(payload: BranchRequest, redis_client: redis.Redis = Depends(get_redis)) -> BranchChange:
    """Story 1.5b: switch to a branch (a remote one gets a local tracking
    branch) or create one from the current branch. Refused with changes to
    tracked files; the app never stashes, discards or commits. While a run
    of this project may be executing, needs `confirm_running`."""
    _check_unlocked()
    root = current_project_root()
    if not payload.confirm_running:
        _check_no_run(root, redis_client, "create" if payload.create else "switch")
    if payload.create:
        git_ops.create_branch(root, payload.name)
    else:
        git_ops.switch_branch(root, payload.name)
    return BranchChange(current=_current_view(), branches=git_ops.list_branches(root))


@app.post("/api/projects/init", response_model=CurrentProject)
def init_project_repo(
    payload: InitRequest | None = None, redis_client: redis.Redis = Depends(get_redis)
) -> CurrentProject:
    """Story 1.5b: `git init` the current project (the developer's default
    branch, no commit). Refused when it is already in a repo. While a run
    of this project may be executing, needs `confirm_running`."""
    _check_unlocked()
    root = current_project_root()
    if not (payload and payload.confirm_running):
        _check_no_run(root, redis_client, "init")
    git_ops.init_repo(root)
    return _current_view()
