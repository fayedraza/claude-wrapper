---
title: 'Story 3.1a: Pre-Flight checklist — approve each agent''s file/MCP access'
type: 'feature'
created: '2026-12-14'
status: 'done'
review_loop_iteration: 0
context: ['{project-root}/_bmad-output/implementation-artifacts/epic-3-context.md']
baseline_commit: 'd7b186c749eef154c499d94ccb56fa9e947396ed'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** After the Meta-Planner proposes a plan, nothing lets the developer control which files and MCP servers each agent may access before a run. Execution (Story 3.1b, split out by the human) must not start without that decision.

**Approach:** The backend derives a per-agent checklist from the blueprint. Each item is a file or MCP resource on an agent's flight path. Items are flagged sensitive (reusing the secret-file patterns) and pre-approved when a saved Permission Manager grant matches. A centered overlay (per the mockup) shows one checkbox per item. "Approve & Run" sends the decisions to the backend, which returns the approved plan: rejected nodes are removed from their agents, and flight paths and estimates are recomputed.

## Boundaries & Constraints

**Always:**
- Checklist items come only from `required` nodes:
  - A file item is a `codebase_file` node, or a `local_docs` node with a non-null `source_ref`.
  - An MCP item is an `mcp` node, labelled `source_ref` or else `topic`.
  - `claude_context` nodes are never items.
- Item identity is `(agent node_id, node node_id)`. Node ids are only unique per agent.
- Decisions are checkboxes: checked means approved, unchecked means rejected, so every item always has a decision.
- An item starts checked when a saved grant of the same kind matches:
  - File: both paths normalized to the same project-relative path.
  - MCP: exact trimmed string.
  - Every other item starts unchecked.
- Decisions are per-run only. Never write grants.
- A rejected item's agent still runs without it, with no re-planning. Remove its node, then recompute `flight_path` and the estimates with the existing `select_flight_path` and sum the aggregates.
- Every item is a read (agents are read-only by human decision).
- Follow UX rules:
  - Monospace only for paths and MCP names, never agent names.
  - Sensitive items are flagged in `status-trouble` together with a text note (never colour alone).
  - The overlay is keyboard-operable: focus trap, Escape, backdrop close, visible focus.

**Ask First:** Persisting approvals or the approved plan server-side. That belongs to 3.1b and the Engine.

**Never:** Starting any execution, Claude call, or checkpoint write. Writing `.claude/` grants. Listing non-required nodes. Write/edit access badges.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Mixed items | Agent has required codebase_file, mcp, claude_context, and a non-required file | Only the file and mcp items are listed | N/A |
| Saved file grant | Grant `./backend/x.py`, node `backend/x.py` | Item pre-checked | N/A |
| Saved grant, other kind | MCP grant `x.py`, file node `x.py` | Not pre-checked | N/A |
| Sensitive file | `source_ref` `config/.env` | `sensitive=true`, flagged with a note | N/A |
| Reject one item | Uncheck the file on agent A, then Approve & Run | Approved plan has the node removed from A, with A's flight path and estimates recomputed. Other agents unchanged | N/A |
| Approve with stale keys | Decision references an unknown agent or node | — | 400 `preflight.invalid_decision` |
| Agent with no items | Only `claude_context` nodes | Agent group shows "No file or MCP access requested" | N/A |
| Reject all | Click "Reject all" | Every box unchecked. Approve & Run still allowed | N/A |

</frozen-after-approval>

## Code Map

- `backend/brain/meta_planner/models.py:30-210` -- `Node` (source :53, source_ref :61, required :77), `AgentSpec`, and `DagBlueprint`.
- `backend/brain/meta_planner/flight_path.py:156` -- `select_flight_path(agent, project_root)` is pure, so it can be reused after filtering nodes. `_resolve_under_project` is at :64.
- `backend/brain/meta_planner/decompose.py:53-67` -- `_SECRET_FILE_PATTERNS` / `_is_secret_file(name)` (filename fnmatch). Make it public and reuse it; pass `Path(source_ref).name`. The aggregate summing pattern is near the end of `decompose_task`.
- `backend/brain/settings_router/grants.py:148` -- `list_grants(claude_dir)`. Targets are opaque strings, and `_resolve_target_path` (:109) treats them as relative to `claude_dir.parent`.
- `backend/gateway/main.py` -- `get_claude_dir` Depends (:85), `project_root = claude_dir.parent` (:208). Request models are defined inline. Domain errors map through `@app.exception_handler` to `ErrorEnvelope` (`gateway/errors.py:13`).
- `frontend/app/page.tsx:142-152` -- the result renders `ProposedAgentList`. Add a "Review access" entry point and an approved-plan state here.
- `frontend/components/permission-manager/PermissionManagerDrawer.tsx:28,62-100,211-225` -- focus trap, Escape, focus restore, backdrop, and dialog markup to mirror (centered panel instead of right-docked).
- `frontend/lib/api-fetch.ts` -- use `apiFetch` (default 15 s timeout) for the new calls.
- `_bmad-output/planning-artifacts/ux-designs/ux-claude-wrapper-2026-08-30/mockups/key-preflight-checklist.html` -- copy and layout: H1 "Review access before this run starts", per-agent group with "x of y selected", rows (checkbox, mono target, `read`/`mcp server` badge, note), footer "N of M items approved across K agents", "Reject all", "Approve & Run".
- Tests: `backend/tests/brain/meta_planner/conftest.py` (`make_node`, `project_root`, `claude_dir`), `backend/tests/.../test_gateway_endpoints.py:14-31` (`api_client` with a `get_claude_dir` override), `tests/e2e/request-timeouts.spec.ts` (`page.route` mocks, `fakeBlueprint`, merged-fixtures).

## Tasks & Acceptance

**Execution:**
- [x] `backend/brain/meta_planner/preflight.py` (new) -- models `PreflightItem{agent_id, node_id, kind, target, sensitive, pre_approved}`, `PreflightChecklist{agents:[{agent_id, items}]}`, and `PreflightDecision{agent_id, node_id, approved}`. Functions `build_checklist(blueprint, claude_dir)` and `apply_decisions(blueprint, decisions, project_root) -> DagBlueprint`. Raise `PreflightValidationError` on unknown keys.
- [x] `backend/gateway/main.py` -- `POST /api/preflight/checklist` (body: blueprint) and `POST /api/preflight/approve` (body: blueprint plus decisions). Map the error to 400 `preflight.invalid_decision`.
- [x] `backend/tests/brain/meta_planner/test_preflight.py` and gateway tests -- every backend matrix row.
- [x] `frontend/lib/preflight-api.ts` (new) -- types mirroring the models, plus `getPreflightChecklist` and `approvePreflight` via `apiFetch`.
- [x] `frontend/components/preflight/PreflightChecklist.tsx` (new) -- the overlay per the mockup and the rules above.
- [x] `frontend/app/page.tsx` -- a "Review access" button under the proposed plan opens the overlay. On approve, show the approved plan (`ProposedAgentList` with recomputed estimates) and a plain note that starting the run comes next. Resubmitting an intent clears it.
- [x] `tests/e2e/preflight.spec.ts` (new) -- mocked routes: pre-checked grant, sensitive flag, uncheck then approve sends the right decisions, Reject all, and keyboard Escape.

**Acceptance Criteria:**
- Given an approved plan, when it is shown, then every agent's flight path contains only approved nodes and the aggregates equal the sum of the per-agent estimates.
- Given the overlay is open, when the user tabs and presses Escape, then focus stays inside the overlay and returns to "Review access" on close.

## Verification

**Commands:**
- `cd backend && uv run pytest -q` -- expected: all pass
- `cd frontend && npx tsc --noEmit && npm run lint` -- expected: clean
- `npm run test:e2e` (repo root) -- expected: new preflight spec passes

## Spec Change Log

- **2026-12-15, human decision after manual testing (PR #16).** Trigger: a plan whose only file/MCP nodes were optional showed an empty checklist with just "Approve & Run". This overrides the frozen rules "items come only from `required` nodes" and "every other item starts unchecked":
  - Optional file/MCP nodes are listed too, labelled "optional", and start unchecked. Approving one gives it to the agent (its node becomes required, and the flight path and estimates are recomputed).
  - Required items start checked, except sensitive, outside-project and unnamed-MCP items, which start unchecked. A saved grant still checks its item.
  - A plan with no items at all shows a "nothing to approve" message.
  - KEEP: one decision per item, identity `(agent, node)`, and per-run decisions that never write grants.

## Suggested Review Order

**Checklist derivation (backend)**

- Entry point: per-agent items from required file/MCP nodes, with sensitive flags and saved-grant pre-checks.
  [`preflight.py:128`](../../backend/brain/meta_planner/preflight.py#L128)

- Outside-project and secret-path detection drive the sensitive flag.
  [`preflight.py:154`](../../backend/brain/meta_planner/preflight.py#L154)

- Shared secret patterns: case-insensitive, plus `.ssh`/`.aws`/`.gnupg` folders.
  [`secret_files.py:37`](../../backend/brain/meta_planner/secret_files.py#L37)

**Applying decisions**

- Removes rejected nodes per agent and recomputes only the affected flight paths, then re-sums.
  [`preflight.py:200`](../../backend/brain/meta_planner/preflight.py#L200)

- Endpoints; validation errors map to 400 `invalid_decision` / `invalid_blueprint`.
  [`main.py:253`](../../backend/gateway/main.py#L253)

**Overlay UI**

- Centered checklist overlay: checkbox per item, focus trap, Escape and backdrop close.
  [`PreflightChecklist.tsx:63`](../../frontend/components/preflight/PreflightChecklist.tsx#L63)

- Approve with a double-submit guard; errors keep the dialog open.
  [`PreflightChecklist.tsx:168`](../../frontend/components/preflight/PreflightChecklist.tsx#L168)

- Page wiring: Review access, the approved-plan state, focus handoff, Review access again.
  [`page.tsx:218`](../../frontend/app/page.tsx#L218)

**Tests**

- Backend: matrix rows, a node id shared by two agents, path safety, duplicate ids, gateway 400s.
  [`test_preflight.py:305`](../../backend/tests/brain/meta_planner/test_preflight.py#L305)

- E2E: pre-checks, sensitive notes, decisions sent, errors, retry, focus, revising decisions.
  [`preflight.spec.ts:138`](../../tests/e2e/preflight.spec.ts#L138)
