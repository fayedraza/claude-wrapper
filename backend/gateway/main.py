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
Story 3.1a adds the Pre-Flight surface: `POST /api/preflight/checklist`
derives per-agent file/MCP access items from a blueprint, and
`POST /api/preflight/approve` returns the approved plan for per-run
decisions -- neither persists anything nor starts a run.
WebSocket/SSE handlers and Redis-mirror reads (AD-9) are built in later
stories -- see
`_bmad-output/planning-artifacts/architecture/architecture-claude-wrapper-2026-08-30/ARCHITECTURE-SPINE.md`.
"""

import os
from pathlib import Path

import anthropic
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from brain.meta_planner.decompose import (
    MetaPlannerLLMError,
    MetaPlannerValidationError,
    decompose_task,
)
from brain.meta_planner.models import DagBlueprint
from brain.meta_planner.preflight import (
    PreflightBlueprintError,
    PreflightChecklist,
    PreflightDecision,
    PreflightValidationError,
    apply_decisions,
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
from gateway.errors import ErrorEnvelope

app = FastAPI(title="Claude Wrapper Gateway", version="0.1.0")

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


class ProposeRequest(BaseModel):
    request: str


class DecomposeRequest(BaseModel):
    intent: str


class PreflightApproveRequest(BaseModel):
    blueprint: DagBlueprint
    decisions: list[PreflightDecision]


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
) -> SettingsRouterOutput:
    """FR-1: classify a natural-language request into proposed changes.

    Reads live on-disk `.claude/` state as context and never writes
    anything -- writing only happens via `/api/settings/apply` after
    explicit approval.
    """
    return classify_request(payload.request, claude_dir, client)


@app.post("/api/meta-planner/decompose", response_model=DagBlueprint)
def decompose(
    payload: DecomposeRequest,
    claude_dir: Path = Depends(get_claude_dir),
    client: anthropic.Anthropic = Depends(get_anthropic_client),
) -> DagBlueprint:
    """Story 2.1: decompose a submitted intent into a `DagBlueprint` preview
    (main orchestrator + subagents).

    Read-only: no `.claude/` write, no checkpoint store, nothing executes.
    The project root is `claude_dir`'s parent -- the same repo root
    `get_claude_dir()` resolves relative to.
    """
    project_root = claude_dir.parent
    return decompose_task(payload.intent, project_root, client)


@app.post("/api/preflight/checklist", response_model=PreflightChecklist)
def preflight_checklist(
    blueprint: DagBlueprint,
    claude_dir: Path = Depends(get_claude_dir),
) -> PreflightChecklist:
    """Story 3.1a: derive the per-agent file/MCP checklist for a blueprint.
    Saved grants are read only to pre-check matching items; nothing is
    written."""
    return build_checklist(blueprint, claude_dir)


@app.post("/api/preflight/approve", response_model=DagBlueprint)
def preflight_approve(
    payload: PreflightApproveRequest,
    claude_dir: Path = Depends(get_claude_dir),
) -> DagBlueprint:
    """Story 3.1a: apply per-run decisions and return the approved plan
    (rejected nodes removed, flight paths and estimates recomputed). Starts
    nothing and persists nothing -- no grant, checkpoint, or run."""
    return apply_decisions(payload.blueprint, payload.decisions, claude_dir.parent)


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
