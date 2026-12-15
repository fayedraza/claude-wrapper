---
title: 'Story 3.1b: Approve & Run starts the run — Engine dispatch, read-only agents, your configured Claude model'
type: 'feature'
created: '2026-12-15'
status: 'done'
review_loop_iteration: 0
context: ['{project-root}/_bmad-output/implementation-artifacts/epic-3-context.md', '{project-root}/_bmad-output/implementation-artifacts/spec-3-1a-preflight-checklist.md']
baseline_commit: '8e3c2b5ba3081fa78300c57ff08488e0e8f1c8d7'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Approve & Run (3.1a) stops at an approved plan. Nothing runs, the approve step trusts a plan sent back by the browser, and every Claude call is hardcoded to `claude-opus-5` rather than the model the user already uses in Claude.

**Approach:**
- One shared model resolver drives every Claude call in the app (the human's goal: the wrapper builds on the user's existing Claude configuration).
- Decompose stores the blueprint server-side under a `plan_id`. The checklist and run start work only from that stored copy.
- Approve & Run calls `POST /api/runs`, which applies the decisions, has the Engine provision the run, and dispatches agents in a LangGraph graph built from `depends_on` edges, checkpointed by `langgraph-checkpoint-redis`.
- Each agent makes one read-only Claude call. Its status and result are mirrored to flat Redis keys.
- The page polls a simple status list.

## Boundaries & Constraints

**Always:**
- **Model resolution order:**
  1. `ANTHROPIC_MODEL` env
  2. `model` in the project's `.claude/settings.local.json`
  3. `model` in `.claude/settings.json`
  4. `model` in `~/.claude/settings.json`
  5. default `claude-opus-5-5`

  Strip any `[...]` suffix. Map aliases: `opus` / `opusplan` / `default` → `claude-opus-5-5`, `sonnet` → `claude-sonnet-5-5`, `haiku` → `claude-haiku-5-5`. Any other string is used as-is. Malformed or missing files are skipped.
- **Model use:** the model is resolved per request and used by the Meta-Planner, the Settings Router and the agents. It is shown in the run view.
- **Execution order:** only `depends_on` orders execution (`parent_id` is hierarchy only). An agent starts only after every dependency has `completed` durably in the checkpoint. Independent agents may run in parallel.
- **Status:** status uses the architecture enum, and only the Engine writes it. A not-yet-started agent has no status, and the UI shows it as "planned". An agent error sets `failed` with a message. Its transitive dependents are set to `cancelled` and never run. Unrelated agents continue.
- **What an agent is given:**
  - the intent and its responsibility
  - the results of its completed dependencies
  - the content of its approved file nodes, read only through the existing under-project resolver and capped per file

  Approved MCP items are listed to the agent as "not available in this version". The agent never gets tools and never writes files.
- **Mirror:** `node:<run_id>:<agent_id>` holds status, result, error, token usage and timestamps. `run:<run_id>` holds the model, the agent order and the overall status. The Gateway reads only the mirror.

**Ask First:**
- Giving agents tools or write access.
- Changing `max_tokens` or the thinking/effort settings beyond the defaults.
- Restart and recovery of in-flight runs.

**Never:** Stop / Undo, streaming or live sub-second updates (3.2+), cost caps, re-planning, MCP calls, and in-memory-only run state (except the background task handle).

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Model from env | `ANTHROPIC_MODEL=sonnet` | `claude-sonnet-5-5` used | N/A |
| Model from project local | `.claude/settings.local.json` `{"model":"opus[1m]"}`, no env | `claude-opus-5-5` | N/A |
| Full id | `{"model":"claude-opus-5"}` | used as-is | N/A |
| Nothing set / malformed JSON | none, or a broken file | `claude-opus-5-5` | file skipped |
| Dependency order | B depends_on A | B starts only after A is `completed` | N/A |
| Parallel | A and C independent | both may run concurrently | N/A |
| Agent fails | A raises an LLM error | A `failed` with a message, B (depends on A) `cancelled`, C still completes | run status `failed` |
| Rejected file | file rejected in Pre-Flight | its content is never sent to Claude | N/A |
| Unknown or expired plan | bad `plan_id` | — | 404 `preflight.plan_not_found` |
| Redis down | approve, or decompose storing the plan | — | 503 `runs.store_unavailable` with a readable message |
| Unknown run | `GET /api/runs/nope` | — | 404 `runs.not_found` |

</frozen-after-approval>

## Code Map

- `backend/brain/settings_router/router.py:20,178,195` and `backend/brain/meta_planner/decompose.py:35,289,309` -- the hardcoded `MODEL`. Add a keyword `model` param (tests call these positionally without it).
- `backend/brain/settings_router/grants.py:55` `_read_settings` -- the tolerant JSON reader to promote into a shared helper for the resolver.
- `backend/gateway/main.py:93-102` -- `get_claude_dir` / `get_anthropic_client` Depends. Add `get_model` and `get_redis` (env `REDIS_URL`, default `redis://localhost:6379/0`). `PreflightApproveRequest` is at :116. The checklist and approve endpoints are at :253-272 and get replaced by plan_id versions plus `POST /api/runs`.
- `backend/brain/meta_planner/preflight.py:200` `apply_decisions` (pure, reuse). `flight_path.py:64` `_resolve_under_project` (safe file reads).
- `backend/engine/` (empty) -- new: plan store, run provisioning, the LangGraph dispatch graph (fan-in edges from `depends_on`), the agent call, and the mirror writer.
- `docker-compose.yml` -- `redis:8-alpine` already includes the JSON and search modules (verified). `scripts/dev.sh` starts it.
- `backend/tests/**/conftest.py` -- `make_fake_client` records kwargs. Use LangGraph's in-memory saver plus a fake mirror for unit tests, and one `@pytest.mark.integration` test against real Redis. CI has no Redis service, so integration tests are skipped there.
- `frontend/app/page.tsx:16,176-227` -- the approved-plan state is replaced by the run view. `lib/preflight-api.ts:74` -- switch to `plan_id` and `startRun`. `lib/api-fetch.ts` -- use the default timeout and AbortController for polling.
- `_bmad-output/.../mockups/key-task-list.html` -- row layout (left status bar, name, role, lowercase status chip, meta) and chip colours. Tailwind tokens are `status-*` (`status-waiting-input`, not `waiting`).
- `tests/e2e/preflight.spec.ts:8-111` -- factories and the `openChecklist` route mocking to extend.

## Tasks & Acceptance

**Execution:**
- [x] `backend/brain/claude_model.py` (new) plus tests -- `resolve_model(claude_dir, home=None, env=None)` per the rules above.
- [x] `router.py`, `decompose.py`, `gateway/main.py` -- pass the resolved model into every Claude call.
- [x] `backend/pyproject.toml` -- add `langgraph-checkpoint-redis` (a version compatible with `langgraph-checkpoint` 4.x and redis 8.x) and lock it.
- [x] `backend/engine/` -- plan store (24 h TTL), `start_run(plan_id, decisions)`, the dispatch graph, the agent call (`messages.create`, `max_tokens=16000`, read-only system prompt), the mirror writer, and `get_run(run_id)`.
- [x] `gateway/main.py` -- decompose returns `plan_id`. Add `POST /api/preflight/checklist {plan_id}`, `POST /api/runs {plan_id, decisions}` → `{run_id}`, and `GET /api/runs/{run_id}`. Remove `/api/preflight/approve`. Map the new errors.
- [x] Backend tests -- every matrix row: unit tests with the in-memory saver, fake client and fake mirror, plus one Redis integration test.
- [x] `frontend/lib/{meta-planner,preflight,runs}-api.ts` and `components/run/RunStatusList.tsx` (new) -- polls every 2 s until every agent is terminal, stops on unmount or new intent, and shows the model, the rows per the mock, and each agent's result text.
- [x] `frontend/app/page.tsx` -- Approve & Run starts the run and shows the run view. Remove the approved-plan state and "Review access again".
- [x] `tests/e2e/run.spec.ts` (new) plus updates to the preflight spec -- mocked progression from planned to executing to completed, a failed agent with a cancelled dependent, and polling that stops when all agents are terminal.
- [x] `deferred-work.md` -- mark the 3.1b entry and the trusted-blueprint entry resolved.

**Acceptance Criteria:**
- Given an approved run, when it executes, then no agent's Claude request contains content from a rejected or outside-project file.
- Given the user's Claude settings name a model, when they plan, configure settings, or run, then every Claude call uses that model.

## Verification

**Commands:**
- `cd backend && uv run pytest -q` -- expected: all pass (integration tests skipped without Redis)
- `docker compose up -d redis && cd backend && uv run pytest -q -m integration` -- expected: pass
- `cd frontend && npx tsc --noEmit && npm run lint` -- expected: clean
- `npm run test:e2e` (repo root) -- expected: pass

## Suggested Review Order

**Starting a run**

- Entry point: Approve & Run applies decisions to the stored plan, claims one run per plan, and launches it.
  [`main.py:409`](../../backend/gateway/main.py#L409)

- Provisions the run, launches it on a background thread, and settles everything if the launch fails.
  [`runs.py:50`](../../backend/engine/runs.py#L50)

- LangGraph dispatch with fan-in edges from depends_on; `durability="sync"` before dependents start.
  [`dispatch.py:156`](../../backend/engine/dispatch.py#L156)

**The agent's Claude call**

- One read-only call per agent; a reply cut off at max_tokens fails the agent.
  [`agent_call.py:160`](../../backend/engine/agent_call.py#L160)

- Prompt built only from approved files: capped, fenced, binary files skipped.
  [`agent_call.py:123`](../../backend/engine/agent_call.py#L123)

**Your configured Claude model**

- Env, then project-local, project, and user settings; aliases resolved; the source returned for error messages.
  [`claude_model.py:79`](../../backend/brain/claude_model.py#L79)

**State and robustness**

- Compare-and-set settle never overwrites a terminal status.
  [`mirror.py:94`](../../backend/engine/mirror.py#L94)

- Pipelined, validated reads for the run view.
  [`mirror.py:120`](../../backend/engine/mirror.py#L120)

- Lock-guarded RedisSaver setup; a failure isn't cached and maps to 503.
  [`main.py:152`](../../backend/gateway/main.py#L152)

**Run view (frontend)**

- Polls every 2 s with backoff retries and stops when the run is finished.
  [`RunStatusList.tsx:157`](../../frontend/components/run/RunStatusList.tsx#L157)

- The finished check also honours the run's own terminal status.
  [`runs-api.ts:84`](../../frontend/lib/runs-api.ts#L84)

- Page wiring: the run view replaces the approved-plan state.
  [`page.tsx:183`](../../frontend/app/page.tsx#L183)

**Tests and CI**

- E2E run progression, failure and cancellation, retries, and blocked close while starting.
  [`run.spec.ts:116`](../../tests/e2e/run.spec.ts#L116)

- CI now runs the Redis integration tests against a real `redis:8-alpine` service.
  [`test.yml:87`](../../.github/workflows/test.yml#L87)
