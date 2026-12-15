---
title: 'Story 3.6: Stop an agent, or the whole run'
type: 'feature'
created: '2026-12-15'
status: 'done'
review_loop_iteration: 0
context: ['{project-root}/_bmad-output/implementation-artifacts/epic-3-context.md']
baseline_commit: 'ffa97f7078368afb7a7cc0786fea7e775883aadc'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Once a run starts it cannot be stopped. A wrong or wasteful agent keeps spending tokens until it finishes.

**Approach:** Agents receive Claude's reply as a stream on a connection that can be cancelled. Stop closes that connection at once, discards the partial reply, records the tokens spent as cancelled, and marks the agent `cancelled`. Anything depending on it does not run. "Stop run" does this for every unfinished agent.

## Boundaries & Constraints

**Always:**
- Stop is available on every unfinished agent, including one that has not started.
- Stopping closes the connection to Claude; it does not just hide the agent.
- The partial reply is never shown, passed to another agent, or saved in the checkpoint. The run's saved state stays as it was before that agent started.
- Every direct and indirect dependent is cancelled at the same moment, with a reason naming the stopped agent. Unrelated agents continue.
- Cancelled tokens are stored and shown apart from completed tokens. Input is the exact count from Claude. Output can only be estimated from the text received, so it is shown as "at least".
- A finished agent is never changed by a stop. Whichever happens first wins.
- The stop is saved before the response is sent, so it survives a backend restart.
- A run with stopped agents and no failed ones ends as `cancelled`.

**Ask First:** Adding a dependency. Changing the model, token limit or effort.

**Never:** Restarting a stopped agent, showing partial replies or live reasoning (3.8), push-or-cancel (3.7), cutting off agents when a grant is revoked (3.9). No tool processes exist yet, so ending them belongs to Epic 4.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Stop a working agent | reply arriving | connection closed and row `cancelled` within 1 s; "Stopped by you" | N/A |
| Stop before any text | Claude still thinking | same, without waiting for text | N/A |
| Stop an agent not started | planned | `cancelled`; Claude is never called | N/A |
| Others depend on it | B needs A, C needs B | B and C `cancelled`, naming A | N/A |
| Unrelated agent | D is independent | D finishes normally | N/A |
| Finishes as Stop is pressed | race | one consistent final state; a completed result is kept | no error |
| Stop twice, or already finished | terminal agent | no change | success |
| Stop run | several active | all unfinished agents `cancelled`, run `cancelled` | N/A |
| Unknown run or agent | bad id | none | 404 `runs.not_found` |
| Redis down | stop pressed | agent left running, error shown in the row | 503 `runs.store_unavailable` |
| Backend restarted after a stop | stop was saved | agent stays `cancelled` | N/A |

</frozen-after-approval>

## Code Map

- `backend/engine/agent_call.py:160` -- `call_agent`, one blocking `messages.create`. Becomes a cancellable stream; keeps the same error messages.
- `backend/engine/dispatch.py` -- `run_agent` (status writes), `execute_run` (overall status), `_reconcile_mirror` (must not overwrite a stop).
- `backend/engine/mirror.py` -- `settle_node` is the compare-and-set to build on. Agent completion needs the same protection.
- `backend/engine/runs.py` -- one process, background threads; the place for a registry of active agents.
- `backend/gateway/main.py` -- `get_anthropic_client` is synchronous; agents need an async client, created per call because each runs in its own event loop.
- `backend/tests/engine/conftest.py`, `tests/integration/test_engine_redis.py` -- fake clients implement `create` only.
- `frontend/components/run/RunStatusList.tsx` -- row actions and run header. `frontend/lib/runs-api.ts` -- add the stop calls.

## Tasks & Acceptance

**Execution:**
- [x] `agent_call.py` -- stream the reply; cancel on request; report tokens spent so far.
- [x] `engine/stop.py` (new), `dispatch.py`, `runs.py`, `mirror.py` -- registry of active agents, stop one or all, dependents, race safety, cancelled run status.
- [x] `models.py`, `gateway/main.py` -- cancelled-token fields; `POST /api/runs/{run_id}/stop` and `POST /api/runs/{run_id}/agents/{agent_id}/stop`.
- [x] Frontend -- Stop on unfinished rows, "Stop run" in the header, "Stopping…" state, errors beside the button, cancelled tokens; "Finished, nothing to stop" on finished rows.
- [x] Tests -- every matrix row, including one against a local HTTP server proving the connection really closes, and browser tests with keyboard use.
- [x] `deferred-work.md` -- Epic 4 must end an agent's tool processes on stop.

**Acceptance Criteria:**
- Given a working agent, when Stop is pressed, then the connection to Claude is closed and the row shows `cancelled` within a second.
- Given any stopped run, when totals are read, then no cancelled token is included in an agent's completed tokens.

## Verification

- `cd backend && uv run pytest -q` with Redis running -- all pass
- `cd frontend && npx tsc --noEmit && npm run lint` -- clean
- `npm run test:e2e` with the dev app stopped -- new and run specs pass

## Suggested Review Order

**Stopping (backend)**

- Entry point: save the stop and its dependents in one transaction, then close the calls.
  [`stop.py:119`](../../backend/engine/stop.py#L119)

- The reply is streamed, so cancelling this task really closes the connection.
  [`agent_call.py:231`](../../backend/engine/agent_call.py#L231)

- Compare-and-set that recognises its own write after a lost Redis reply.
  [`mirror.py:124`](../../backend/engine/mirror.py#L124)

- An agent's outcome: completed, failed, or stopped with its tokens kept apart.
  [`dispatch.py:109`](../../backend/engine/dispatch.py#L109)

- The two endpoints.
  [`main.py:478`](../../backend/gateway/main.py#L478)

**Buttons (frontend)**

- Stop state: stays "Stopping…" until the live update arrives.
  [`RunStatusList.tsx:136`](../../frontend/components/run/RunStatusList.tsx#L136)

- Hands keyboard focus on when the button disappears.
  [`RunStatusList.tsx:163`](../../frontend/components/run/RunStatusList.tsx#L163)

**Tests**

- The real SDK against a local server, proving the connection closes.
  [`test_stop.py:215`](../../backend/tests/engine/test_stop.py#L215)
