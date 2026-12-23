# Deferred Work

Findings surfaced incidentally during review that are pre-existing or out of scope for the story that surfaced them. Collected here for later focused attention.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-1-initialize-project-structure.md`
  summary: No test tooling (unit/component test runner) is set up yet for either frontend or backend.
  evidence: Story 1.1 is scaffolding-only per its spec boundaries; `bmad-testarch-framework` is planned to run immediately after this story lands, which will address this.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-1-initialize-project-structure.md`
  summary: The FastAPI gateway has no CORS middleware configured.
  evidence: `backend/gateway/main.py` only defines `/health`; the frontend will need to call the backend cross-origin once real endpoints exist, and no CORS policy has been decided or applied yet.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-1-initialize-project-structure.md`
  summary: The Redis service in `docker-compose.yml` has no `maxmemory`/eviction policy set.
  evidence: AD-9 requires AOF persistence (now configured), but with no memory cap Redis can grow unbounded under sustained load; this needs a deliberate policy choice once real read/write volume from the Engine is known, not a guess made at scaffold time.

- source_spec: `_bmad-output/test-artifacts/framework-setup-progress.md` (bmad-testarch-framework)
  summary: Two transitive vulnerabilities in `@seontechnologies/playwright-utils`'s own dependencies — `adm-zip` (high, no fix published) and `uuid` via `exceljs` (moderate) — both from its unused `file-utils` capability (CSV/XLSX/PDF/ZIP reading), which this project does not use.
  evidence: `npm audit` in the repo root; `npm audit fix` could not resolve either (no compatible upstream version). Dev-only dependency, not shipped to production, so not blocking, but worth revisiting if `file-utils` is ever adopted or when playwright-utils publishes a fix.

- source_spec: `_bmad-output/test-artifacts/framework-setup-progress.md` (bmad-testarch-framework)
  summary: `tests/support/auth-fixture.ts` and `auth-provider.ts` are scaffolded but not wired into `tests/support/merged-fixtures.ts` — no real auth endpoint exists yet, and merging them would break every UI test unconditionally (verified by running the suite).
  evidence: `@seontechnologies/playwright-utils@4.4.0`'s `createAuthFixtures()` overrides the base `context`/`page` fixture and unconditionally calls `authProvider.manageAuthToken()`, which throws until `auth-provider.ts`'s TODOs are resolved. Also note: that same package version's `configureAuthSession()` ignores the `authStoragePath` option (verified — wrote to a stray `.auth/` at the repo root instead), so re-verify the storage path before trusting it when wiring auth back in.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-2-submit-settings-request-and-approve.md`
  summary: The "Reject" row of this story's I/O matrix (Settings drawer Reject button discards the card with no network call) has no automated test — only a one-off manual headless-browser check during implementation.
  evidence: No frontend component-test framework exists yet in this project (confirmed: `find frontend -iname "*.test.*" -o -iname "*.spec.*"` returns nothing); it's deliberately deferred to `bmad-testarch-automate` running after Epic 1 completes, per the human's decision this session. Every other row in this story's matrix is covered by a real, passing backend test — this is the one row that structurally can't be, without pulling in component-test tooling ahead of that plan.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-2-submit-settings-request-and-approve.md`
  summary: `apply_action()` doesn't re-validate on-disk state against `action.action` before writing — "create" silently overwrites a file that came to exist between propose and apply, "update"/"revoke" silently succeed even if the file never existed by then.
  evidence: `backend/brain/settings_router/apply.py`; a time-of-check-to-time-of-use gap between when a proposal is previewed and when the human approves it. Not a violation of the story's AC (the previewed content is still written correctly), but a real robustness gap under concurrent `.claude/` modification. Low urgency for a local single-developer tool.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-2-submit-settings-request-and-approve.md`
  summary: `apply_action()` writes via a direct `target.write_text(...)`, not an atomic write (temp file + rename) — a crash or interruption mid-write could leave a corrupted `.claude/` config file.
  evidence: `backend/brain/settings_router/apply.py`; this is the app's one deliberately safety-gated mutation path, which makes atomicity more valuable here than average, but the failure window is narrow and self-recoverable (re-submit the request).

- source_spec: `_bmad-output/implementation-artifacts/spec-1-2-submit-settings-request-and-approve.md`
  summary: `_read_claude_dir_context()`'s directory walk isn't guarded against `.claude/` being removed between its `exists()` check and the `rglob()` walk (TOCTOU) — would raise an unhandled `FileNotFoundError` mid-scan.
  evidence: `backend/brain/settings_router/router.py`; requires something else concurrently deleting `.claude/` mid-request, implausible for a local single-developer tool. Cheap to guard (`try/except FileNotFoundError`) if ever revisited alongside other robustness work.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-2-submit-settings-request-and-approve.md`
  summary: `SettingAction`/`SettingsRouterOutput`/`TargetCategory` are hand-duplicated between `backend/brain/settings_router/models.py` and `frontend/lib/settings-api.ts` with nothing (codegen, schema export, contract test) enforcing they stay in sync as the app evolves.
  evidence: Both sides currently match (verified in this review), but every future change to the schema requires manually updating both files with no test catching drift. Worth an OpenAPI-schema-driven codegen step once the API surface stabilizes past this first endpoint.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-2-submit-settings-request-and-approve.md`
  summary: No upper bound on `SettingsRouterOutput.updates` length or per-action `content` size on the write side, unlike the read side (`_MAX_CHARS_PER_FILE`/`_MAX_CONTEXT_CHARS` bound what's fed to the classifier).
  evidence: `backend/brain/settings_router/router.py`/`models.py`; low risk at current scale (a single developer's plain-language request), but worth a bound before this becomes a shared/multi-user surface.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-2-submit-settings-request-and-approve.md`
  summary: No audit trail (who/when/which path/old vs. new content) around `apply_action`'s writes, despite it being the sole approval-gated mutation point in the app.
  evidence: `backend/brain/settings_router/apply.py`; the product's core pitch is safe, reviewable config changes, which an audit log would reinforce. Not required by this story's AC.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-2-submit-settings-request-and-approve.md`
  summary: Closing the Settings drawer (Escape, backdrop click, or the × button) discards any pending/undecided proposed-change cards with no confirmation.
  evidence: `frontend/components/settings/SettingsDrawer.tsx`; an accidental close loses a reviewed-but-not-yet-approved proposal, forcing a re-submit and re-wait on the LLM call. UX polish, not a correctness or safety issue (no file was written).

- source_spec: `_bmad-output/implementation-artifacts/spec-1-2-submit-settings-request-and-approve.md`
  summary: `ProposedChangeCard`'s content preview has no truncation/max-height/collapse control, and "update" actions show only the new full content with no diff against the existing file.
  evidence: `frontend/components/settings/ProposedChangeCard.tsx`; a large generated file would blow out the card, and for updates there's no way to see exactly what's changing versus what already exists — both reduce how well the approval step actually conveys the change, though neither violates this story's AC.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-3-view-current-configuration.md`
  summary: Permission grants have no defined on-disk schema anywhere in the docs (PRD FR-4/5/6 and ARCHITECTURE-SPINE.md AD-6 describe only behavior, no field names) — Story 1.3 deliberately shows an empty grants list rather than inventing one. Story 1.4 must define the real schema.
  evidence: Confirmed by direct investigation across PRD/architecture/UX docs during Story 1.3 planning — nothing concrete exists. Story 1.3 only checks for a `permissionGrants` key in `settings.json`/`settings.local.json` (chosen specifically to not collide with Claude Code's own reserved `permissions` key, since this repo's `.claude/settings.json` is the same file real Claude Code reads and already has a `hooks` block it enforces) and shows nothing when absent. **Story 1.4 should write real grant data under that same `permissionGrants` key** so Story 1.3's reader picks it up automatically — verify that assumption holds once 1.4 is implemented, don't take it on faith. Specific open design question for 1.4: should a grant be a flat per-file toggle, or per-action like real Claude Code's own permission rules (`Read(pattern)`, `Edit(pattern)`, `Bash(pattern)`, etc.)? Raised by the human during Story 1.3 planning — FR-4's "itemized checklist of every file and MCP server" doesn't settle it either way. **Raised again via PR #4 review comment:** `ConfigKind` (`backend/brain/settings_router/models.py`) is currently only `rule`/`agent`/`mcp`, and `_permission_grant_items()` renders every `permissionGrants` entry as `kind="mcp"` regardless of whether it's a file grant or an MCP server grant. Story 1.4's own AC treats files and MCP servers as two distinct grant types — once its schema lands, add a separate `file` `ConfigKind` rather than continuing to lump both under `mcp`.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-3-view-current-configuration.md`
  summary: `_permission_grant_items()` concatenates grants from `settings.json` and `settings.local.json` with no de-duplication or precedence handling — the same grant appearing in both would render as two indistinguishable rows instead of reflecting a local-overrides-team precedence.
  evidence: `backend/brain/settings_router/summary.py`; can't be meaningfully fixed without knowing what "the same grant" means (identity/equality semantics), which isn't defined anywhere since no grant schema exists yet (see the entry above) — Story 1.4's territory once the real schema lands.
  RESOLVED (post-Story-1.4, PR #7): moot as of this fix — `_permission_grant_items()` no longer reads `settings.json` at all; `permissionGrants` is scoped to `settings.local.json` only, matching `grants.py`'s `list_grants()` exactly, so there is only ever one file to reconcile. Prompted by the human asking what happens if someone hand-edits a `permissionGrants` array directly into `settings.json` — confirmed it's a real, reachable case (not just unreachable dead code), so rather than defining precedence semantics for two locations, the second location was removed. A hand-edited `settings.json` entry is now invisible everywhere in the app, not merely unmanaged.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-3-view-current-configuration.md`
  summary: No pagination/size bound on the `GET /api/settings/current` response — a large `rules/`/`agents/` directory or many permission grants returns everything unbounded, with no truncation or "show more" in the drawer.
  evidence: `backend/brain/settings_router/summary.py`, `frontend/components/settings/SettingsDrawer.tsx`; low risk at current scale (a single developer's local `.claude/`), same category as the existing deferred "no upper bound on SettingsRouterOutput.updates" item from Story 1.2.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-3-view-current-configuration.md`
  summary: None of `frontend/lib/settings-api.ts`'s three client functions (`proposeSettingsChange`, `applySettingsChange`, `getCurrentConfiguration`) set a fetch timeout — a hung backend leaves the caller waiting indefinitely with no way to recover.
  evidence: Systemic, not unique to this story's new `getCurrentConfiguration()` — applies equally to the two functions Story 1.2 already shipped. Worth fixing once, consistently, across all three rather than patching one in isolation.
  RESOLVED (`_bmad-output/implementation-artifacts/spec-epic-2-followups-pre-epic-3.md`): covered by the shared `apiFetch` timeout helper (see the Story 2.1 timeout entry below).

- source_spec: `_bmad-output/implementation-artifacts/spec-1-3-view-current-configuration.md`
  summary: The new "Currently configured" fetch-on-open and refresh-after-apply logic in `SettingsDrawer.tsx` has no automated test coverage.
  evidence: Same root cause as the already-logged Story 1.2 "Reject row" gap — no frontend component-test framework exists yet in this project, deliberately deferred to `bmad-testarch-automate` running after Epic 1 completes.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-3-view-current-configuration.md`
  summary: `_grant_text()`'s fallback silently degrades any permission-grant entry shaped differently than expected to the generic string `"Permission grant"`, with no logging to notice when real Story 1.4 data starts falling into that bucket unexpectedly.
  evidence: `backend/brain/settings_router/summary.py`; adding logging now would be inventing infrastructure — no logging convention exists anywhere else in this backend yet. Revisit alongside Story 1.4, once real grant data exists to actually fall into this fallback.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-3-view-current-configuration.md`
  summary: Pre-existing bug (not part of this story's diff, confirmed out of scope by the reviewer that found it): `_read_claude_dir_context()` in `backend/brain/settings_router/router.py` (Story 1.2, used by `/api/settings/propose`) walks `.claude/` via `claude_dir.rglob("*")`, which silently swallows `PermissionError` while scanning a directory — the exact same class of bug this story's review found and fixed in `summary.py` (there, fixed by switching to `iterdir()`). A permission-denied subdirectory under `.claude/` would be silently omitted from the LLM's classification context instead of surfacing an error.
  evidence: Verified directly: `Path.rglob("*")` over a `chmod 000` subdirectory returns without raising, simply omitting its contents. Worth fixing the same way (`iterdir()`-based traversal) when `router.py` is next touched.

- source_spec: none
  summary: Not adopting `bmad-loop` (the autonomous multi-session dev/review orchestrator) for now — staying with the interactive `bmad-build` flow used for Stories 1.1–1.3.
  evidence: Investigated what setup would actually involve: a separate `uv tool install` from GitHub, `bmad-loop init`/`validate`, and a hard prerequisite this project doesn't have yet (`sprint-status.yaml`, which needs `bmad-sprint-planning` to have run). More importantly, spawned dev/review sessions run under a "never-ask" automation rule — the kind of live judgment calls made interactively this session (model choice, permission-grant schema handling, etc.) would either need to be pre-decided in the spec/policy or would trigger a CRITICAL escalation pausing the whole run for a separate `/bmad-loop-resolve` session. The human explicitly declined the tradeoff (less steering per story in exchange for unattended throughput) after this was explained. Revisit once specs/policy are stable enough that escalations would be rare, or if throughput becomes the binding constraint instead of judgment calls.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-4-permission-manager.md`
  summary: `grants.py`'s read-modify-write of `settings.local.json` (`add_grant`/`revoke_grant`) has no file locking or atomic write (temp-file-plus-rename) — two concurrent writers (or a race with Claude Code itself writing the file) can clobber each other's changes.
  evidence: Confirmed by review: `_write_settings_local()` does a plain `write_text()` after a plain `read_text()`, no lock acquired in between. Matches the existing pattern in `apply.py`'s `apply_action()` (also no locking), so this isn't a regression specific to this story, and the app is designed for a single local user — but worth a real fix (e.g. `filelock`) if concurrent access ever becomes plausible.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-4-permission-manager.md`
  summary: Grant deduplication in `add_grant()` compares `target` via raw string equality after only trimming whitespace — no path normalization, so `src/a.json` and `./src/a.json` (or different path separators) are treated as distinct grants for the same real resource.
  evidence: `backend/brain/settings_router/grants.py`'s `add_grant()` loop: `existing.target == trimmed`. Targets are documented as opaque identifiers (Design Notes) so this may be intentional, but it means a user can end up with duplicate-looking grants that "mean" the same file if they type the path differently each time.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-4-permission-manager.md`
  summary: `_parse_grants()` silently drops any `permissionGrants` entry that fails to validate against the real `PermissionGrant` schema, and the next `add_grant`/`revoke_grant` call re-serializes only the surviving entries — so a legacy/hand-authored freeform grant (the kind Story 1.3's summary reader still displays via its text/description/name fallback) is permanently deleted the next time the new UI adds or revokes anything.
  evidence: `backend/brain/settings_router/grants.py`: `_parse_grants()` skips non-conforming dicts via `try/except ValueError: continue`, and both `add_grant`/`revoke_grant` write back `[g.model_dump() for g in grants]` — only ever the parsed survivors. Confirmed by reading the code path; not reproduced against real data since no legacy freeform grants exist in this repo today.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-4-permission-manager.md`
  summary: `revoke_grant()` treats an unknown or already-revoked id as an error (404), while `add_grant()` for the same kind+target is explicitly idempotent (200, no error) — a client that retries a `DELETE` after a dropped response (the first request actually succeeded server-side) gets an unexpected 404 instead of a no-op success.
  evidence: `backend/brain/settings_router/grants.py`: `revoke_grant()` raises `PermissionGrantNotFoundError` whenever the id isn't found, with no distinction between "never existed" and "already revoked by a previous, unacknowledged call." Surfaced by review; no test exercises the retry-after-timeout scenario specifically. Worth a deliberate decision (make revoke idempotent too, or document the asymmetry) rather than inheriting it by default.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-4-permission-manager.md`
  summary: `PermissionGrant.target` (the Pydantic model used on the *read* path, via `model_validate` in `_parse_grants()`) has no length or emptiness constraint, unlike `add_grant()`'s own trim/length validation on the *write* path — a hand-edited `settings.local.json` with an empty-string or oversized target would be parsed and returned as-is by `list_grants()`/`GET`.
  evidence: `backend/brain/settings_router/models.py`: `PermissionGrant.target: str = Field(description=...)` carries no `min_length`/`max_length`. `add_grant()`'s own checks (`grants.py`) only run on the write path, so they don't protect reads of externally-edited data.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-4-permission-manager.md`
  summary: No upper bound exists on how many grants a single `settings.local.json` can accumulate — `add_grant()` has no total-count cap.
  evidence: Surfaced by review; low real risk for a single-local-user tool, but nothing currently prevents unbounded growth of the `permissionGrants` list from a buggy or looping client.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-4-permission-manager.md`
  summary: The new Permission Manager frontend (`PermissionManagerDrawer.tsx`, `PermissionGrantRow.tsx`, `permission-grants-api.ts`) ships with zero automated tests, same as `SettingsDrawer.tsx` before it.
  evidence: Confirmed via the verification-gap reviewer: no test runner, config, or `*.test.*`/`*.spec.*` file exists anywhere under `frontend/` (matches the pre-existing gap already logged against Story 1.2's Reject-button row). Not a regression this story introduced, but this story doubles the untested UI surface area — worth prioritizing once `bmad-testarch-automate` runs after Epic 1, per the existing plan.

- source_spec: `_bmad-output/implementation-artifacts/spec-1-4-permission-manager.md`
  summary: Architectural clarification for whoever builds `backend/engine/` (not yet built — empty stub): Story 1.4's `permissionGrants` records are inert as far as Claude Code's own permission engine is concerned, and that's correct, not a gap to close later by "integrating" with it — this app's agents are not literal `claude` CLI subprocesses.
  evidence: Investigated after the human asked whether grants should also be written into Claude Code's real, documented `permissions.allow`/`ask`/`deny` (`Read(pattern)`/`Edit(pattern)`/`Bash(pattern)`) and `allowedMcpServers`/`enabledMcpjsonServers` keys — confirmed those genuinely array-merge across `settings.json`/`settings.local.json` per Claude Code's own docs (code.claude.com/docs/en/settings, /permissions, /mcp). But a second investigation of this project's own docs/code found: the only implemented execution code (`backend/brain/settings_router/router.py`) calls the raw Anthropic SDK directly (`anthropic.Anthropic()`, `.messages.parse()`), no `claude-agent-sdk` dependency exists anywhere in `pyproject.toml`, and the planned main agent loop (`backend/engine/`, currently an empty stub) is described in the architecture docs as an "Anthropic token stream" orchestrated by LangGraph — never as a spawned `claude` CLI process. "Spawned FastMCP processes" (AD-6) are the MCP tool-*servers* an agent calls out to, not the agent-loop process itself. ARCHITECTURE-SPINE.md AD-6 states directly: "The Permission Manager's approve/revoke flow (FR-4/5/6) is the entire v1 trust boundary" — i.e. this app's own backend (the not-yet-built Engine) is expected to check grants itself before letting an agent touch a resource; delegating to Claude Code's settings.json permission system is a non-sequitur here since Claude Code's own engine never runs these agents. Whoever builds the Engine's tool-execution/permission-check layer should read `grants.py`'s `permissionGrants` records directly (or whatever schema they evolve into) rather than looking for a Claude-Code-native enforcement path that doesn't apply to this app's architecture.

- source_spec: `_bmad-output/implementation-artifacts/spec-2-1-decompose-task-into-agents.md`
  summary: `DagBlueprint`'s `parent_id`/`depends_on` edges have no cycle detection — a self-referencing or circular agent graph sanitizes cleanly and is returned as a "valid" blueprint.
  evidence: Surfaced by the edge-case-hunter review. Not exercised by any Story 2.1 acceptance criterion (nothing executes on this epic's output yet), but the Engine (Epic 3) will dispatch agents by following these declared dependency edges (AD-3) — a cycle there would need to be rejected before real execution, not after.
  RESOLVED (`_bmad-output/implementation-artifacts/spec-epic-2-followups-pre-epic-3.md`): `decompose.py` now runs `_check_acyclic` after remapping. Both the `parent_id` tree (every chain must reach the single root; a self `parent_id` counts as a cycle) and the `depends_on` graph (DFS) must be acyclic, and a cycle raises `MetaPlannerLLMError` (502) naming the agents in it. A self `depends_on` entry is dropped silently.

- source_spec: `_bmad-output/implementation-artifacts/spec-2-1-decompose-task-into-agents.md`
  summary: `_read_project_context`'s plain alphabetical `sorted(project_root.rglob("*"))` walk can let a large, early-sorting non-source directory (e.g. this repo's own `_bmad-output/`) consume the whole `_MAX_CONTEXT_CHARS` budget before real source under `backend/`/`frontend/` is ever read, degrading decomposition quality on this repo and any similarly-shaped one.
  evidence: Surfaced and demonstrated by the verification-gap review (`_bmad-output/` sorts before `backend/`/`frontend/` and isn't in `_SKIP_DIR_NAMES`). Not a correctness bug against this story's AC (agent-list shape is unaffected), just a quality/relevance issue; Story 2.2's context-graph construction will need real source-relevance selection anyway, which is the natural place to fix this instead of patching the ordering heuristic twice.

- source_spec: `_bmad-output/implementation-artifacts/spec-2-1-decompose-task-into-agents.md`
  summary: Neither the new `decomposeTask()` fetch nor any existing frontend API call (`settings-api.ts`, `permission-grants-api.ts`) has a request timeout or `AbortController` — a hung backend call leaves the UI stuck in its loading state indefinitely, with no cancellation if the user navigates away or resubmits.
  evidence: Surfaced by the blind-hunter review against this story's new `page.tsx` submit flow, but confirmed the same gap already exists in Epic 1's Settings/Permission Manager fetch calls — a cross-cutting gap, not unique to Meta-Planner.
  RESOLVED (`_bmad-output/implementation-artifacts/spec-epic-2-followups-pre-epic-3.md`): every frontend call now goes through `frontend/lib/api-fetch.ts` `apiFetch` (300 s timeout for decompose/propose, 15 s for everything else, plus an optional caller `AbortSignal`). `page.tsx` aborts the previous decompose on resubmit and unmount, and `SettingsDrawer.tsx` aborts an in-flight propose on close and resubmit. Writes are never aborted; they only time out.

- source_spec: `_bmad-output/implementation-artifacts/spec-2-2-view-agent-context-graph.md`
  summary: Story 2.2's context graph renders as plain cards/tags instead of a real drawn node/edge graph (no connecting lines) — a deliberate, human-approved stopgap, not an oversight.
  evidence: `EXPERIENCE.md` names `@xyflow/react` (React Flow) as the stack pin for graph rendering, but it isn't installed anywhere in `frontend/package.json`, and no UX mock exists for this specific planning-time, source-labeled context-graph screen (confirmed: `mockups/key-dag-canvas.html`/`key-node-inspector.html` both cover live-execution screens only, zero matches for "source"/"topic"/"subtopic" in either file). The human chose the card-list UI for v1 rather than adding the dependency and inventing untested visual treatment. The backend `Node` model (source, neighbors, etc.) is unaffected either way — swapping in a real drawn graph later is a frontend-only change once a UX mock exists.

- source_spec: `_bmad-output/implementation-artifacts/spec-2-1-decompose-task-into-agents.md`
  summary: `decompose_task`'s pre-existing agent-level `node_id_map[agent.node_id] = slug` construction (Story 2.1) silently overwrites an earlier mapping if two agents share the exact same raw (pre-sanitization) `node_id` string — the same class of bug fixed at the node level in Story 2.2.
  evidence: Surfaced incidentally by Story 2.2's review while fixing the analogous bug in `_resolve_agent_nodes`. Never exercised by any Story 2.1 test (only near-duplicate raw ids like `"Worker!!!"` vs `"worker"` are tested, never two agents with the identical raw string). Low probability in practice (the system prompt asks for descriptive per-agent ids), but the fix is the same one-line guard already applied at the node level — worth mirroring here.
  RESOLVED (`_bmad-output/implementation-artifacts/spec-epic-2-followups-pre-epic-3.md`): added the first-wins `if agent.node_id not in node_id_map` guard that mirrors `_resolve_agent_nodes`.

- source_spec: `_bmad-output/implementation-artifacts/spec-2-2-view-agent-context-graph.md`
  summary: No frontend test exists for the new click-to-expand context-graph UI (`ProposedAgentList`'s toggle, `AgentContextGraph`'s source labels/neighbor tags) — extends the existing, already-logged repo-wide "no frontend test framework" gap (Stories 1.2, 2.1).
  evidence: Confirmed by the verification-gap review: no `*.test.*`/`*.spec.*` file anywhere under `frontend/`, no test runner in `package.json`, and the one e2e spec that loads the real home page (`tests/e2e/home-page.spec.ts`) never submits an intent or reaches the `ProposedAgentList` render path.

- source_spec: `_bmad-output/implementation-artifacts/spec-2-2-view-agent-context-graph.md`
  summary: `MAX_TOKENS` (8000) wasn't re-tuned even though every agent's structured output now also carries a `nodes` list with 9 fields per node (4 of which are always-null padding for Engine-owned fields) — truncation now surfaces as a full 502 (`parsed_output is None`) rather than a degraded result.
  evidence: Surfaced by the blind-hunter review. No real API call was made this session to measure actual token usage against the larger schema; worth revisiting with real usage data once this ships.
  RESOLVED (`_bmad-output/implementation-artifacts/spec-epic-2-followups-pre-epic-3.md`): raised to 16000, the safe ceiling for a non-streaming `messages.parse` call with Opus 5 default-on thinking. Going higher needs streaming.

- source_spec: `_bmad-output/implementation-artifacts/spec-2-2-view-agent-context-graph.md`
  summary: `Node.telemetry`/`live_stream` are bare untyped `dict | None` in the schema sent to the LLM (an open/unconstrained object type) purely so the Engine can use them later — a cleaner split (an LLM-facing planning-time Node shape vs. a fuller Node type layered with engine fields post-parse) would avoid shipping an unconstrained field to a structured-output schema.
  evidence: Surfaced by the blind-hunter review. Deliberately deferred per the spec's own Design Notes: "the pinned `TelemetryEvent`/status-enum contracts are introduced by the Engine stories that actually write them" — revisit once those contracts exist.

- source_spec: `_bmad-output/implementation-artifacts/spec-2-2-view-agent-context-graph.md`
  summary: `source_ref`'s "must be a real path shown in the project snapshot, never invented" rule is prompt-only and unenforced server-side beyond non-emptiness — nothing checks a `codebase_file` node's `source_ref` against the actual set of paths read into context.
  evidence: Surfaced by the blind-hunter/edge-case-hunter reviews. Verifying this would require `decompose_task` to thread the read file-path set (or the raw snapshot) into a post-parse validation step; deferred since this is read-only preview data with no execution/security consequence if wrong (unlike Settings Router's `file_path`, which gates an actual write).

- source_spec: `_bmad-output/implementation-artifacts/spec-2-2-view-agent-context-graph.md`
  summary: `frontend/components/task-list/ProposedAgentList.tsx` renders `agent.node_id` in `font-mono` — a UX-DR2 violation ("agent/node names are plain system font, never monospace") pre-existing from Story 2.1, not introduced by Story 2.2.
  evidence: Surfaced incidentally by the blind-hunter review while reading this file's diff context (the span itself is unchanged by Story 2.2, only reindented). UX-DR2's exact wording lives in `_bmad-output/planning-artifacts/epics.md`'s UX-DR Coverage Map; DESIGN.md restates the rule without the label.

- source_spec: `_bmad-output/implementation-artifacts/spec-2-3-flight-path-cost-estimate.md`
  summary: `DagBlueprint.aggregate_estimated_duration_seconds` is a flat sum of every agent's own duration estimate, which overstates real wall-clock time for any agents that could run in parallel (they're only linked by declared `parent_id`/`depends_on` edges, not forced to run sequentially).
  evidence: Surfaced by the blind-hunter review. No execution/concurrency model exists yet (nothing runs — Epic 3 owns real dispatch/parallelism), so a critical-path-aware duration estimate can't be built correctly until that model is decided; a flat sum is the only thing computable today and matches FR-10's own acknowledged "known source of estimate error" framing.
  status: resolved by `spec-estimate-accuracy.md` -- the run's duration is now the longest path through `depends_on`, in the backend (`estimate.longest_path_seconds`) and in the run's live telemetry.

- source_spec: `_bmad-output/implementation-artifacts/spec-2-3-flight-path-cost-estimate.md`
  summary: `_node_token_cost` reads a required `codebase_file` node's full content via `errors="replace"` even if the file is binary, counting replacement characters as if they were real text content instead of falling back to the flat constant.
  evidence: Surfaced by the blind-hunter review. Low practical impact (replacement chars are still roughly 1:1 with the file's real byte count, so the resulting estimate isn't wildly off) and low probability (an LLM-declared `codebase_file` node is expected to name real source files, which are text) — worth a proper binary-sniff guard if this ever proves to matter with real usage.
  status: resolved by `spec-estimate-accuracy.md` -- `_node_token_cost` is gone; `estimate.py` reads a file the way the engine does and counts a binary file as a one-line note.

- source_spec: `_bmad-output/implementation-artifacts/spec-2-3-flight-path-cost-estimate.md`
  summary: `formatDuration` in `ProposedAgentList.tsx` has no hours component, so a large aggregate estimate across many agents would render as an awkward value like "182m 3s" instead of "3h 2m 3s".
  evidence: Surfaced by the blind-hunter review. Low probability for typical single-task use; worth revisiting if real usage shows aggregate durations regularly exceeding ~60 minutes.

- source_spec: `_bmad-output/implementation-artifacts/spec-2-3-flight-path-cost-estimate.md`
  summary: Story 2.3's flight-path estimate surfaces raw token counts only (`DagBlueprint.aggregate_estimated_token_cost`, rendered as-is in `ProposedAgentList.tsx`) — no dollar-cost conversion is shown pre-flight alongside it, even though a bare number like "11,799 tokens" reads as alarming/meaningless to a non-technical user without a price anchor.
  evidence: Raised by the human directly, prompted by an assistant-computed example conversion (Sonnet 5 input rate $2/1M -> ~$0.024 for 11,799 tokens) during this session. Initially misfiled as Group A (attached to Epic 3/Story 3.5) on the assumption that a dollar estimate needs a real per-agent pinned model, which doesn't exist yet (`AgentSpec` has no `model` field). Corrected after re-reading `backend/brain/meta_planner/flight_path.py`: the existing duration estimate already uses the same kind of reproducible placeholder constant (`_TOKENS_PER_SECOND = 250.0`) rather than a real pinned model, so a dollar-cost estimate can follow the identical pattern — one placeholder price-per-token constant, no per-agent model assignment required. Reclassified to Group B, attached to Story 2.3 (Epic 2, already shipped).
  RESOLVED (same session, same PR): implemented directly rather than left deferred, since it turned out actionable now. Added `_USD_PER_TOKEN` (Claude Sonnet 5 input rate, $2/1M tokens, same "reproducible placeholder constant" treatment as `_TOKENS_PER_SECOND`/`_MCP_ROUND_TRIP_SECONDS`) to `flight_path.py`; `select_flight_path` now also returns `estimated_cost_usd` per agent, and `decompose_task` sums it into `DagBlueprint.aggregate_estimated_cost_usd`, mirroring the existing tokens/duration plumbing exactly. `ProposedAgentList.tsx` renders it (via a new `formatCost` helper, switching to 4 decimal places below one cent so a small estimate doesn't silently round to "$0.00") alongside the existing token/duration line, both per-agent and in the aggregate — pre-flight, before any agent runs, per the human's explicit expectation. Backend: 63/63 tests pass (`test_flight_path.py`/`test_decompose.py`/`test_gateway_endpoints.py` extended with cost assertions). Frontend: `tsc --noEmit` clean.

- source_spec: `_bmad-output/implementation-artifacts/spec-epic-2-followups-pre-epic-3.md`
  summary: Cancelling a decompose or Settings propose request in the browser (resubmit, drawer close, timeout) doesn't stop the backend's Claude call, so the tokens are still spent and the result is discarded.
  evidence: `backend/gateway/main.py:196` (`decompose`) and the Settings propose endpoint are sync `def` handlers using the sync `anthropic.Anthropic` client, so a client disconnect is never observed. Saving tokens needs async endpoints with `AsyncAnthropic`, watching `request.is_disconnected()` and cancelling the in-flight call. The human asked to log this rather than expand the current spec (they want cancellation specifically to save tokens).

- **RESOLVED (2026-12-14, human decision during Story 3.1 planning):** only `depends_on` edges order execution; `parent_id` is hierarchy only (who dispatches whom), so a mixed parent/depends_on loop cannot deadlock and the separate checks are sufficient.
- source_spec: `_bmad-output/implementation-artifacts/spec-epic-2-followups-pre-epic-3.md`
  summary: `_check_acyclic` checks the `parent_id` tree and the `depends_on` graph separately, so a mixed cycle (e.g. a parent that `depends_on` one of its own descendants) is accepted.
  evidence: Raised by the blind-hunter review. Whether a mixed cycle actually deadlocks depends on how the Epic 3 Engine dispatches children relative to their parent (not yet designed). Revisit in Story 3.1 when the dispatch order is defined, and extend the check to the combined graph if parents wait on children's dependencies.

- source_spec: `_bmad-output/implementation-artifacts/spec-epic-2-followups-pre-epic-3.md`
  summary: The frontend's 300 s LLM timeout is shorter than the backend Anthropic client's (SDK default 10 min, with 2 retries), so the UI can report a timeout while the backend is still running, and billing, the Claude call.
  evidence: Raised by the blind-hunter review. The timeouts were never aligned. Fix alongside the backend-cancellation follow-up above: set an explicit backend client timeout below the frontend's, or cancel the backend call on client disconnect.

- source_spec: none
  summary: Story 3.1b: start the run after Pre-Flight approval. The Engine ingests the approved blueprint, dispatches agents in `depends_on` order (parent_id is hierarchy only), and runs each agent as one real, read-only Claude call limited to its approved context. Includes the Redis checkpointer, durable status writes, and the flat-key mirror.
  evidence: Split from Story 3.1 by the human (2026-12-14) so the Pre-Flight checklist (3.1a) ships and is reviewed first. Decisions already made: agents do a real Claude call with read-only access to approved files only (no file writes); only depends_on edges order execution.
  RESOLVED (`_bmad-output/implementation-artifacts/spec-3-1b-start-run.md`): `backend/engine/` stores the plan, provisions the run, dispatches agents in a LangGraph graph built from `depends_on` (checkpointed by `langgraph-checkpoint-redis`, `durability="sync"`), makes one read-only `messages.create` call per agent, and mirrors status to `node:<run_id>:<agent_id>` / `run:<run_id>`. The page polls `GET /api/runs/{run_id}` every 2 s.

- source_spec: `_bmad-output/implementation-artifacts/spec-3-1a-preflight-checklist.md`
  summary: `POST /api/preflight/approve` trusts the whole blueprint the browser sends back. Only the rejected agents' estimates and the aggregates are recomputed, and nothing ties the approved plan to the checklist the user saw. Story 3.1b must not run a client-supplied plan as-is.
  evidence: Raised by the blind-hunter review. A client could, for example, flip a sensitive node to `required: false` so it never appears as a checklist item yet stays in the plan. Storing the plan server-side was deliberately left to 3.1b ("Ask First" in the 3.1a spec). 3.1b should persist the decomposed blueprint server-side (e.g. keyed by a plan id), build the checklist and apply decisions against that stored copy, and have the Engine ingest only that copy.
  RESOLVED (`_bmad-output/implementation-artifacts/spec-3-1b-start-run.md`): decompose stores the blueprint in Redis under a `plan_id` (24 h TTL). `POST /api/preflight/checklist` and `POST /api/runs` take only `plan_id` (+ decisions) and work from the stored copy; `/api/preflight/approve` is removed.

- source_spec: `_bmad-output/implementation-artifacts/spec-3-1b-start-run.md`
  summary: A backend restart (or `--reload`) kills in-flight runs, which run on daemon threads, and their mirror records stay `executing`. Nothing marks them interrupted, so the run view keeps polling.
  evidence: Raised by the blind-hunter and edge-case reviews. The 3.1b spec puts "restart and recovery of in-flight runs" under Ask First, so it was not built. The smallest fix: on startup, mark runs still `executing` as failed ("interrupted by a backend restart"). The full fix is AD-6's re-verify-from-last-checkpoint path.
  RESOLVED (smallest fix, mark-as-interrupted): `backend/engine/recovery.py` `recover_interrupted_runs` runs in the gateway lifespan before serving. It SCANs `run:*` and, for each run still `executing`, sets the run to `failed` with "Interrupted by a backend restart", in-flight agents to `failed`, unstarted agents to `cancelled`, and leaves terminal agents untouched (`Mirror.settle_node` compare-and-set). An unreachable Redis logs a warning and startup continues. Nothing is re-run; AD-6's resume-from-checkpoint path is still future work.

- source_spec: `_bmad-output/implementation-artifacts/spec-3-1b-start-run.md`
  summary: The model resolver covers only `ANTHROPIC_MODEL` and the `model` key in three settings files. It ignores a settings file's `env.ANTHROPIC_MODEL` block, managed/enterprise settings, and the Bedrock/Vertex provider switches (`CLAUDE_CODE_USE_BEDROCK` / `CLAUDE_CODE_USE_VERTEX`).
  evidence: Raised by the blind-hunter review. A Bedrock or Vertex model id is currently sent through the first-party `anthropic.Anthropic()` client and will fail. `opusplan` maps to Opus throughout, and `default` ignores the account tier. All outside the frozen resolution rules agreed for 3.1b.
  PARTLY RESOLVED: `brain/claude_model.py` now reads each settings file's `env` block and Claude Code's file-based managed settings (`managed-settings.json` plus `managed-settings.d/*.json` drop-ins in the OS system directory), honours `CLAUDE_CONFIG_DIR` for the user settings file and `ANTHROPIC_DEFAULT_MODEL`, and adds the `best` alias. The order follows Claude Code's docs: settings `env.ANTHROPIC_MODEL` (managed > project local > project > user), then the process `ANTHROPIC_MODEL`, then `model` (same file order), then `ANTHROPIC_DEFAULT_MODEL`, then the default. The source names the managed file or env block when used. Still open (deferred by the human): Bedrock/Vertex provider switches, server-managed/MDM managed sources, `opusplan` mapping to Opus throughout, and `default` ignoring the account tier.

- source_spec: `_bmad-output/implementation-artifacts/spec-3-6-stop-agent.md`
  summary: Stopping an agent must also end the tool processes it started, once agents can use MCP servers (Epic 4).
  evidence: FR-16 and NFR-3 require no orphaned processes after a stop. Agents start none today, so Story 3.6 only closes the Claude connection. When MCP servers run per agent, tie their lifetime to the agent's `StopSignal` in `backend/engine/stop.py`, and clean up after a backend restart.

- source_spec: `_bmad-output/implementation-artifacts/spec-3-4b-drawn-context-graph.md`
  summary: `npm run test:e2e` silently reuses an already-running dev backend (`reuseExistingServer: !process.env.CI`), which lacks `CLAUDE_WRAPPER_CLAUDE_DIR`, so the settings/permission specs write `e2e-*` agents, rules and grants into the repo's real `.claude/` (and `settings.local.json`).
  evidence: Happened on 2026-12-18 while `scripts/dev.sh` was running: `.claude/settings.json` changed, `.claude/agents/` and `.claude/rules/` appeared with `e2e-*` files, and `settings.local.json` gained e2e grants (cleaned up by hand). The isolation only applies when Playwright starts the backend itself.

- source_spec: `_bmad-output/implementation-artifacts/spec-3-4b-drawn-context-graph.md`
  summary: `tests/e2e/permission-manager.spec.ts` is flaky under parallel workers (intermittent `toBeVisible` timeouts and "Network errors detected"), most likely because its tests share one E2E `.claude/` directory.
  evidence: On the Story 3.4b baseline (`421f24a`, no 3.4b changes) it failed in 2 of 5 runs (1–3 tests each); same pattern with 3.4b applied.
- source_spec: `_bmad-output/implementation-artifacts/spec-3-5-live-telemetry.md`
  summary: Live elapsed timers compute browser `Date.now()` minus the server's `started_at`, so a skewed client clock shows wrong times (negative values are clamped to "0s"); a server-time offset from the SSE stream would correct it.
  evidence: Raised in Story 3.5 review; `frontend/components/run/telemetry.ts` `useNow` + `started_at` subtraction has no offset. The same pattern existed for "done in" durations before, but 3.5 makes it a live, always-visible figure.
- source_spec: `_bmad-output/implementation-artifacts/spec-3-7-trouble-push-cancel.md`
  summary: Overloaded (529) and other transient 5xx errors that arrive mid-reply still mark an agent failed for good, losing its partial text; they are the most retryable failures and could become trouble like a dropped connection.
  evidence: Story 3.7 review; the spec's recoverable list is transport drop, timeout, max_tokens and empty reply only, and test_stop.py asserts ("overloaded", "failed").
- source_spec: `_bmad-output/implementation-artifacts/spec-3-7-trouble-push-cancel.md`
  summary: Repeated pushes after a max_tokens cut-off resend an ever-growing kept text and can exceed the context window; the resulting 400 fails the agent and discards all kept work, and a failure after any push likewise discards it.
  evidence: Story 3.7 review; no size guard before the continuation call in agent_call.py, and the failed path doesn't preserve earlier text.
- source_spec: `_bmad-output/implementation-artifacts/spec-3-7-trouble-push-cancel.md`
  summary: Time spent waiting in trouble for the developer counts toward the agent's and run's elapsed time, skewing Story 3.5's expected-vs-actual comparison; consider pausing or showing waiting time separately.
  evidence: Story 3.7 review; telemetry.ts isTiming keeps ticking for trouble from started_at.
- source_spec: `_bmad-output/implementation-artifacts/spec-3-7-trouble-push-cancel.md`
  summary: The "model refuses thinking" retry matches any 400 whose message mentions "thinking"; it is tested only against a fake server, not a real Claude 4.5 model, and could misfire on unrelated thinking errors.
  evidence: Story 3.7 review of agent_call._about_thinking.
- source_spec: `_bmad-output/implementation-artifacts/spec-3-7-trouble-push-cancel.md`
  summary: An agent in trouble waits forever with no "waiting since" indicator and no notification outside the page (title, browser notification), so a user on another tab isn't told.
  evidence: Story 3.7 review; await_decision has no limit and notification is in-page only.

- source_spec: `_bmad-output/implementation-artifacts/spec-estimate-accuracy.md`
  summary: Dependents count an upstream agent's whole expected output, reasoning included, as their input, though only its result text is passed on.
  evidence: OUTPUT_TOKENS includes thinking (it is counted as output tokens), while build_user_message embeds only the result. Errs high, the safe direction; needs result-length vs output-token data from recorded runs to set a result share.
- source_spec: `_bmad-output/implementation-artifacts/spec-estimate-accuracy.md`
  summary: Writing speed (120 tok/s) and output allowances are the same for every model, though they were measured on Opus 5.5 only.
  evidence: Only prices vary with the model. Sonnet and Haiku likely write faster, so their time estimates will run high; needs recorded runs on those models.
- source_spec: `_bmad-output/implementation-artifacts/spec-estimate-accuracy.md`
  summary: Extra calls after a Push (3.7) or an answered question (3.8) are not estimated; each resends the task and the text written so far.
  evidence: The pre-run estimate covers one call per agent; how often agents pause is not known before the run.
- source_spec: `_bmad-output/implementation-artifacts/spec-1-5-choose-project.md`
  summary: Story 1.5b, git actions in the project chooser: clone a repo into a chosen folder, a branch step for git repos (keep, switch to, or create a branch), and an option to create a repo (`git init`) for a new folder or an existing folder without git.
  evidence: Split from Story 1.5 by the developer (2026-12-20) to keep git process handling in its own review. Decisions already made: clone uses the developer's own git setup (SSH keys, credential helper) with `GIT_TERMINAL_PROMPT=0`, credentials are never asked for, stored, logged or shown; only https, ssh and user@host:path URLs; cancellable, 10-minute timeout, partial folder removed on cancel or failure, git's error shown; the branch step lists local and remote branches with the current one preselected, and switching or creating is refused while the folder has uncommitted changes (never stash, discard or commit); `git init` uses the developer's own git identity. Build right after 1.5a.
- source_spec: `_bmad-output/implementation-artifacts/epic-4-context.md`
  summary: Story 4.1b, agents call the tools of their approved MCP servers: a client-side tool-use loop in the agent call, each approved server started with its agent and stopped when it finishes, fails, is cancelled or pushed past (none left after a restart, NFR-3), a cap of 50 tool calls per agent, a server that fails to start reported while the agent continues without it, credentials never sent to Claude, logged or shown, and tool calls recorded with the run.
  evidence: Split from Story 4.1 by the developer (2026-12-20) into 4.1a (real servers in planning and Pre-Flight), 4.1b and 4.1c. Decisions already made: any tool of an approved server may be called; cap 50 per agent, after which the agent is told to finish with what it has. From the Claude API reference: the API's MCP connector only reaches remote URL servers, so connect client-side through one MCP client (AD-10); use a manual tool loop (the agent call already streams markers, thinking, live tokens and stop), append each response's full content (thinking blocks included) across tool turns, `tool_choice` auto only (forced tool use is a 400 on Opus 5.5), validate each tool input before running it; Story 3.8's push and answer history must carry full content blocks, not only text. Build right after 4.1a. Tool lists in a plan are a snapshot from planning time; 4.1b must re-list the server's tools when the agent starts and reconcile with what was approved.
- source_spec: `_bmad-output/implementation-artifacts/epic-4-context.md`
  summary: Story 4.1c, live tool activity: tool calls appear live on the agent in the task list, and the DAG canvas shows the MCP servers each agent is actually using, labeled existing or custom (FR-13's "servers in use", moved from Story 3.3).
  evidence: Split from Story 4.1 by the developer (2026-12-20). Depends on 4.1b recording tool calls. Build after 4.1b.

- source_spec: `_bmad-output/implementation-artifacts/spec-4-1a-real-mcp-servers.md`
  summary: `tests/engine/test_question.py::test_the_stop_on_a_question_endpoint` fails now and then in a full backend run and passes alone and on rerun.
  evidence: Failed in 2 of 5 full runs on 2026-12-20 while Story 4.1a's tests start real MCP server processes (more load); passed 3/3 alone. Likely a timing-dependent wait; probably also the unidentified one-off seen on the combined Story 3.8 branch.
- source_spec: `_bmad-output/implementation-artifacts/spec-4-1a-real-mcp-servers.md`
  summary: e2e `permission-manager.spec.ts` "[P0] revoking a grant removes it from the list" fails now and then (the revoked row stays visible for 15 s).
  evidence: Failed once in the Story 1.5b build and once in the Story 4.1a run (2026-12-20), passing on other full runs; 4.1a doesn't touch the Permission Manager, grant storage or its endpoints. It runs against the real backend, so likely a timing or list-refresh race.
- source_spec: `_bmad-output/implementation-artifacts/spec-4-1b-agents-call-tools.md`
  summary: The pre-run estimate doesn't account for tool rounds: each round resends the whole conversation (input grows), plus tool definitions and results.
  evidence: Left out of Story 4.1b by design (developer approved, 2026-12-20). estimate.py still charges 500 tokens and 1.5 s per required MCP node; tool-heavy agents will run over their estimate. Calibrate from recorded runs with tool calls once there are some.
- source_spec: `_bmad-output/implementation-artifacts/spec-4-3a-find-public-servers.md`
  summary: Story 4.3b, "Keep this server": after a run that used an approved found server, offer to save it to the project's Claude Code config (`.mcp.json` project scope, with `${VAR}` references and an `enabledMcpjsonServers` entry, or local scope in `~/.claude.json` with the given credentials), so future plans see it as "your server".
  evidence: Split from Story 4.3 by the developer (2026-12-21); same PR as 4.3a. Writes the developer's Claude Code config, so it gets its own review: read-modify-write only the one server entry atomically, preserve every other key, back up first, never write a secret into `.mcp.json`.
- source_spec: `_bmad-output/implementation-artifacts/spec-4-3a-find-public-servers.md`
  summary: Planning docs to update after Story 4.3: registry search is on by default (epics.md and the change proposal say off/opt-in), and missing credentials are asked for mid-run with a Pre-Flight warning (the AC said they block approval).
  evidence: Developer decisions of 2026-12-21; PR #29 holds the epics text.

## Story 4.3a (find public MCP servers) — deferred

- Agent-initiated discovery is not covered by 4.3a or 4.3b: a running agent can't propose a new server mid-run. Only planning (pass 1's missing capabilities) searches the MCP Registry.
- The second planning pass's cost (a second Claude call when found servers are offered) isn't included in the plan's estimate or shown in the UI.

- **Sign-in (OAuth) for hosted MCP servers (new story, after 4.4)** — from Story 4.3d, 2026-12-22. Official hosted servers that need a browser sign-in are shown in Pre-Flight with "Needs a <domain> sign-in, which this app can't do yet" and can't be approved. Build the MCP OAuth flow (authorization-server discovery from `WWW-Authenticate`, PKCE, tokens kept in memory or the OS keychain, never in Redis, logs or Claude's context) so they can be used in a run.
