---
title: 'Epic 2 follow-ups before Epic 3: safe dependency graph, token headroom, request timeouts'
type: 'bugfix'
created: '2026-12-14'
status: 'done'
review_loop_iteration: 0
context: []
baseline_commit: '6951e80d134955e59e2c75f3ebbc154ef123ff0b'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Four deferred Epic 2 gaps become real failures once Epic 3 runs agents in declared-dependency order. A circular or self-referencing agent graph is accepted as a valid plan, so a run would deadlock. Two agents sharing a raw `node_id` silently overwrite each other's mapping. `MAX_TOKENS = 8000` is shared with Opus 5's default-on thinking and is too tight for the per-agent `nodes` output, so it truncates into a 502. No frontend API call has a timeout or cancellation, so a hung backend leaves the UI loading forever, and a late Settings response repopulates a drawer that was closed.

**Approach:** Validate the agent graph server-side after remapping, and reject cycles as an LLM-contract error (502, the same as the existing root-count check). Keep only the first mapping for a duplicate raw agent id, mirroring `_resolve_agent_nodes`. Raise `MAX_TOKENS` to 16000, the safe ceiling for a non-streaming call. Route every frontend call through one shared fetch helper that applies a per-call timeout and accepts an optional caller `AbortSignal`. Wire cancellation where a stale response can land.

## Boundaries & Constraints

**Always:** The cycle check covers both edge types, each checked on its own: the `parent_id` tree must be acyclic (every agent reaches the single root), and the `depends_on` graph must be acyclic. A self `depends_on` entry is dropped silently, consistent with neighbor self-reference handling. A self `parent_id` is a cycle and raises an error. Cycle errors are `MetaPlannerLLMError` and name the agents involved. Timeouts: 300 s for LLM-backed calls (`decomposeTask`, `proposeSettingsChange`) and 15 s for everything else. A timeout produces a readable `Error` message. A caller abort is distinguishable from a failure (an exported `isAbortError`), and callers ignore it.

**Ask First:** Switching the Meta-Planner model or moving to streaming (16000 is the non-streaming ceiling; going higher needs streaming).

**Never:** Never abort an in-flight write (apply/add/revoke/update) on drawer close. Aborting does not undo a server-side write, so writes get only a timeout. No new dependencies. No retry logic. No change to the Settings Router's own `max_tokens`.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| depends_on cycle | A depends_on B, B depends_on A | Decompose rejected | `MetaPlannerLLMError` → 502 naming the agents in the cycle |
| parent cycle detached from root | root ok; X.parent=Y, Y.parent=X | Rejected | `MetaPlannerLLMError` → 502 |
| self parent | X.parent_id = X | Rejected | `MetaPlannerLLMError` → 502 |
| self depends_on | X depends_on [X, root] | X.depends_on == [root] | N/A |
| Valid DAG with diamond deps | C depends on A and B, both depend on root | Accepted unchanged | N/A |
| Duplicate raw agent id | Two agents `"worker"`, a third depends_on `"worker"` | The slugs are `worker` and `worker-2`, and the reference resolves to the first (`worker`) | N/A |
| Hung backend | No response within the timeout | Loading ends, and the error says the request timed out | Error state shown |
| Resubmit intent while loading | Second submit | First request aborted, only second result shown | Abort ignored |
| Close Settings drawer mid-propose | Close, then reopen | No stale cards or summary appear | Abort ignored |

</frozen-after-approval>

## Code Map

- `backend/brain/meta_planner/decompose.py:36` -- `MAX_TOKENS = 8000` → 16000. The call at :265 is non-streaming `messages.parse`, and the model is `claude-opus-5` (thinking on by default, counted in max_tokens).
- `backend/brain/meta_planner/decompose.py:290-296` -- agent-level Pass 1. `node_id_map[agent.node_id] = slug` overwrites unconditionally. Mirror the `if node.node_id not in node_id_map` guard at :215.
- `backend/brain/meta_planner/decompose.py:303-334` -- Pass 2 remap. Drop self-deps here (after remap, `dep_slug != agent slug`, dedupe preserving order).
- `backend/brain/meta_planner/decompose.py:336-343` -- existing root-count check. Add the cycle checks right after it (a new private `_check_acyclic(final_agents)` helper in the same module).
- `backend/gateway/main.py:153` -- `MetaPlannerLLMError` is already mapped to 502. Nothing to change.
- `backend/tests/brain/meta_planner/test_decompose.py` -- existing patterns (`make_fake_client`, `AgentSpec(...)` literals, e.g. :176-205 for the remap test). Add the new cases here.
- `frontend/lib/settings-api.ts`, `frontend/lib/permission-grants-api.ts`, `frontend/lib/meta-planner-api.ts` -- 8 bare `fetch` calls, none with a signal or timeout. `readErrorMessage` lives in settings-api.ts.
- `frontend/app/page.tsx:32-45` -- `handleSubmit` for decompose. No guard against resubmission or unmount.
- `frontend/components/settings/SettingsDrawer.tsx:123-180` -- `handleClose` resets state, but `handleSubmit`'s late `proposeSettingsChange` result still lands. `loadCurrentConfiguration` already guards with a request id.
- `frontend/components/permission-manager/PermissionManagerDrawer.tsx:114-130` -- `loadGrants` already guards stale results with a request id. Timeout only.

## Tasks & Acceptance

**Execution:**
- [x] `backend/brain/meta_planner/decompose.py` -- set MAX_TOKENS to 16000 with a comment explaining why. Add the first-wins guard for duplicate agent ids. Drop self `depends_on` entries. Add `_check_acyclic` (parent chain walk plus a DFS/Kahn over depends_on), raising `MetaPlannerLLMError` -- closes 3 deferred items.
- [x] `backend/tests/brain/meta_planner/test_decompose.py` -- one test per backend row of the I/O matrix.
- [x] `frontend/lib/api-fetch.ts` (new) -- `apiFetch(url, init, { timeoutMs, signal })` combining a timeout and the caller signal, converting a timeout into `Error("… timed out after N s …")`; export `isAbortError`, `LLM_TIMEOUT_MS`, and `DEFAULT_TIMEOUT_MS`.
- [x] `frontend/lib/{settings,permission-grants,meta-planner}-api.ts` -- route every call through `apiFetch`. Add an optional `signal` param to `decomposeTask`, `proposeSettingsChange`, `getCurrentConfiguration`, and `listPermissionGrants`.
- [x] `frontend/app/page.tsx` -- keep an AbortController ref. Abort the previous request on resubmit and on unmount, and ignore abort errors.
- [x] `frontend/components/settings/SettingsDrawer.tsx` -- abort the in-flight propose request in `handleClose` and on resubmit, and ignore abort errors.
- [x] `_bmad-output/implementation-artifacts/deferred-work.md` -- mark the 4 entries resolved, pointing to this spec.

**Acceptance Criteria:**
- Given any decompose response, when it is returned to the client, then its parent and depends_on graphs are both acyclic.
- Given a backend that never responds, when any UI action calls it, then the UI leaves its loading state within that call's timeout and shows a timeout message.

## Verification

**Commands:**
- `cd backend && uv run pytest -q` -- expected: all pass, including the new cycle/dup/self-dep tests
- `cd frontend && npx tsc --noEmit && npm run lint` -- expected: no errors
- `npm run test:e2e` (repo root, app running) -- expected: existing suite still passes

## Suggested Review Order

**Dependency graph safety (backend)**

- Entry point: rejects plans whose parent or depends_on graph loops, before Epic 3 runs them.
  [`decompose.py:423`](../../backend/brain/meta_planner/decompose.py#L423)

- Parent-chain walk, then a three-color DFS over depends_on; errors name the cycle.
  [`decompose.py:250`](../../backend/brain/meta_planner/decompose.py#L250)

- First mapping wins for duplicate raw agent ids, mirroring node-level handling.
  [`decompose.py:362`](../../backend/brain/meta_planner/decompose.py#L362)

- Self depends_on dropped and duplicates removed, preserving order.
  [`decompose.py:392`](../../backend/brain/meta_planner/decompose.py#L392)

- Headroom for Opus 5's default thinking; the non-streaming ceiling.
  [`decompose.py:40`](../../backend/brain/meta_planner/decompose.py#L40)

**Request timeouts and cancellation (frontend)**

- One wrapper for every call: timeout plus caller abort, covering the body read too.
  [`api-fetch.ts:54`](../../frontend/lib/api-fetch.ts#L54)

- Writes that time out warn the change may have applied, instead of "try again".
  [`api-fetch.ts:41`](../../frontend/lib/api-fetch.ts#L41)

- LLM calls get 300 s and keep the "try again" wording (they write nothing).
  [`meta-planner-api.ts:80`](../../frontend/lib/meta-planner-api.ts#L80)

- Same-intent repeat clicks are ignored; a changed intent aborts and restarts.
  [`page.tsx:46`](../../frontend/app/page.tsx#L46)

- Any close aborts the in-flight propose, so stale cards never reappear.
  [`SettingsDrawer.tsx:77`](../../frontend/components/settings/SettingsDrawer.tsx#L77)

- A failed or timed-out add refetches the grants list to reconcile.
  [`PermissionManagerDrawer.tsx:141`](../../frontend/components/permission-manager/PermissionManagerDrawer.tsx#L141)

**Tests**

- E2E: hung backend, resubmit, close/Escape mid-propose, 15 s reads, write timeouts.
  [`request-timeouts.spec.ts:43`](../../tests/e2e/request-timeouts.spec.ts#L43)

- Backend: cycles (2- and 3-agent, detached parent, self parent), self-deps, duplicate ids.
  [`test_decompose.py:720`](../../backend/tests/brain/meta_planner/test_decompose.py#L720)
