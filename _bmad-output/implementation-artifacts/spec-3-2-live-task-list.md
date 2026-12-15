---
title: 'Story 3.2: Live task list, pushed updates for every agent in a run'
type: 'feature'
created: '2026-12-15'
status: 'done'
review_loop_iteration: 0
context: ['{project-root}/_bmad-output/implementation-artifacts/epic-3-context.md']
baseline_commit: '3c24b6e486f2b9ffbad8a3bcb64c608d5110ca3e'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** The run view re-reads the run every 2 seconds, which misses the sub-second target (NFR-1), and its rows lack the one-line summary and actions of the task-list design (UX-DR7).

**Approach:** The Engine announces every mirror write on a Redis channel. The Gateway streams the run to the browser over SSE, reading only the mirror. The run view uses that stream instead of polling, and its rows become the live task-list rows.

## Boundaries & Constraints

**Always:**
- Every stream message is a full run snapshot, so a missed or repeated announcement can never leave the list wrong. A snapshot is sent on connect.
- The stream ends after the snapshot of a finished run, and the browser does not reconnect after that.
- A failed announcement never fails the mirror write or the run.
- Each row shows the agent's name, a one-line summary of what it is doing or did, and a status badge with text. The full result opens on demand.
- "View graph" expands the agent's approved files, MCP servers and topics in the row.
- A question badge shows only while an agent is `waiting_input`.
- All row controls work by keyboard with visible focus.

**Ask First:** Adding a dependency. Changing the run status values.

**Never:** A Stop button (3.6), answering questions (3.8), the DAG canvas (3.3), live token counts or ticking timers (3.5), partial text while an agent is working.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Connect mid-run | run is executing | current snapshot sent at once | N/A |
| Agent changes status | Engine writes the mirror | new snapshot arrives in under 1 s | N/A |
| Announcement lost | write succeeds, publish does not | list is corrected within 5 s | N/A |
| Run already finished | connect | one snapshot, then the stream closes | N/A |
| Unknown run | connect | no stream | 404 `runs.not_found` |
| Redis down on connect | connect | no stream | 503 `runs.store_unavailable` |
| Redis fails mid-stream | stream open | error event with the standard envelope, then close | browser retries |
| Connection drops | backend stops briefly | list kept, "Reconnecting", retries after 2, 4 and 8 s | then the message and "Try again" |
| Agent waiting for input | status `waiting_input` | question badge on that row only | N/A |
| New intent or page closed | stream open | stream closed on both ends | N/A |

</frozen-after-approval>

## Code Map

- `backend/engine/mirror.py` -- `_write` and `settle_node` are the only write paths; `provision_run` stores the agent list; `read_run` builds `RunView`.
- `backend/engine/models.py` -- `RunAgentView`, `RunView`, `TERMINAL_STATUSES`.
- `backend/gateway/main.py` -- `GET /api/runs/{run_id}`; `get_redis` (5 s socket timeout); error handlers and `ErrorEnvelope`.
- `backend/tests/conftest.py` -- `FakeRedis` has no pub/sub yet.
- `frontend/components/run/RunStatusList.tsx` -- polling effect, retry delays, row component.
- `frontend/lib/runs-api.ts` -- `getRun`, `isRunFinished`, `RunAgentView`.
- `frontend/components/task-list/AgentContextGraph.tsx` -- reuse for "View graph".
- `scripts/dev.sh:117`, `tests/playwright.config.ts:53` -- uvicorn commands. An open stream blocks uvicorn's shutdown and reload unless a graceful-shutdown timeout is set.
- `tests/e2e/run.spec.ts` -- eight tests built on mocked polling.

## Tasks & Acceptance

**Execution:**
- [x] `backend/engine/mirror.py`, `models.py` -- announce each write; store each agent's approved nodes with the run and return them; older runs without nodes still load.
- [x] `backend/engine/stream.py` (new), `gateway/main.py` -- `GET /api/runs/{run_id}/events`: subscribe, then snapshot, then follow announcements, with a periodic re-read and heartbeat.
- [x] `scripts/dev.sh`, `tests/playwright.config.ts` -- graceful-shutdown timeout.
- [x] Backend tests -- every backend matrix row, plus a real-Redis test of announcement to snapshot in under 1 s.
- [x] `frontend/lib/runs-api.ts`, `RunStatusList.tsx` -- use the stream; new row layout.
- [x] `tests/e2e/run.spec.ts` -- move to the stream; cover the summary, result toggle, view graph, question badge, reconnect and keyboard use.

**Acceptance Criteria:**
- Given a run in progress, when any agent changes status, then its row changes in under a second without a page refresh.
- Given a finished run, when its last snapshot has arrived, then the page makes no further requests for it.

## Verification

- `cd backend && uv run pytest -q` with Redis running -- all pass
- `cd frontend && npx tsc --noEmit && npm run lint` -- clean
- `npm run test:e2e` with the dev app stopped -- all pass

## Suggested Review Order

**Pushing updates (backend)**

- Entry point: subscribe, snapshot, then re-read on every announcement until the run ends.
  [`stream.py:92`](../../backend/engine/stream.py#L92)

- Subscribes before the first read, so a change made while connecting isn't missed.
  [`stream.py:49`](../../backend/engine/stream.py#L49)

- Every mirror write is announced; a failed announcement never fails the write.
  [`mirror.py:75`](../../backend/engine/mirror.py#L75)

- Unknown run or Redis down fails before streaming starts, with the usual error.
  [`main.py:456`](../../backend/gateway/main.py#L456)

**Following the run (frontend)**

- Reads the stream with fetch, so the backend's own error messages survive.
  [`runs-api.ts:89`](../../frontend/lib/runs-api.ts#L89)

- Reconnect with backoff; only the run's own final status ends it.
  [`RunStatusList.tsx:255`](../../frontend/components/run/RunStatusList.tsx#L255)

- Hidden tabs give up their connection and catch up when shown.
  [`RunStatusList.tsx:299`](../../frontend/components/run/RunStatusList.tsx#L299)

**Task-list rows**

- One-line summary for each status.
  [`RunStatusList.tsx:100`](../../frontend/components/run/RunStatusList.tsx#L100)

- Row layout, question badge, result and graph toggles.
  [`RunStatusList.tsx:124`](../../frontend/components/run/RunStatusList.tsx#L124)

**Tests**

- Browser tests drive a fake live stream they can push to, drop and fail.
  [`run.spec.ts:80`](../../tests/e2e/run.spec.ts#L80)
