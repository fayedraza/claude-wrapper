---
title: 'Fix: measure working time apart from time spent waiting on the developer'
type: 'bugfix'
created: '2026-12-20'
status: 'done'
review_loop_iteration: 0
baseline_commit: '5664a0dea33edeab892bb5579b499134a629eace'
context: ['{project-root}/_bmad-output/implementation-artifacts/spec-estimate-accuracy.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** An agent's time runs from its start to its finish, including every minute it waits in trouble for the developer's decision. An agent that works 2 minutes and then waits 3 hours shows about 3 hours against a 2-minute estimate. That makes the expected-vs-actual comparison meaningless for paused agents and would skew calibration from recorded runs. Timing is also barely tested: only the presence of the timestamps is checked.

**Approach:** Record each pause as an interval. Show and compare **working time**, meaning time minus pauses, for each agent and for the run. Show the time spent waiting separately. Add timing tests with a controlled clock.

## Boundaries & Constraints

**Always:**
- Each agent keeps `pauses`, a list of `[start, end]` ISO times.
  - The engine opens one when it saves a pause (trouble now, and any later pause such as 3.8's question, through the same path).
  - It closes the open one when the agent resumes, or at the finish time if the agent ends while paused (stop, cancel, failure, restart recovery).
  - An open pause has `end` null.
- Working time of an agent = (finish, or now if running) − start − the sum of its pauses (an open pause counts up to now, or up to the finish).
- Run working time = wall time − the time when the run was blocked only on the developer: at least one pause open and no agent working. The same rule applies live and finished.
- One function per side computes these: a Python helper in the engine, and `telemetry.ts` in the frontend. Both are tested on the same cases.
- UI:
  - Expected-vs-actual time uses working time.
  - While an agent is paused, its clock stops and reads "paused".
  - An agent or run that waited shows "waited <duration> for you" next to its time, in plain words.
- Saved runs store `pauses` (format version bumped). Older files read as no pauses.
- The calibration fixture and tests use working time.
- Live tokens are unchanged.

**Ask First:** Anything that changes how tokens are counted. Excluding non-developer waits (retries, waiting on dependencies) from working time.

**Never:**
- Counting time waiting for dependencies before an agent starts. It isn't started yet, as today.
- Changing the estimate formula.
- Storing the pauses in the LangGraph checkpoint.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| No pause | starts t=0, finishes t=90 s | working 90 s; no "waited" | N/A |
| Paused then pushed | works 60 s, trouble 3 h, works 30 s | working 90 s; waited 3 h | N/A |
| Live, paused now | started 60 s ago, paused for the last 20 s | working 40 s and frozen; "paused" | N/A |
| Two pauses | 10 s + 50 s pauses | paused total 60 s; working excludes both | N/A |
| Stopped while paused | stop 1 h into a pause | pause closed at finish; working excludes it | N/A |
| Restart while paused | recovery settles it | pause closed at the settle time | N/A |
| Run, one agent paused, another working | overlap | run working time keeps the overlap | N/A |
| Run, only paused agents | nothing working for 2 h | run working time excludes the 2 h | N/A |
| Saved run v4 | no `pauses` | opens; working = finish − start | N/A |
| Recorded fixture | no pauses | speed fit and ranges unchanged | N/A |

</frozen-after-approval>

## Code Map

- `backend/engine/dispatch.py`:
  - trouble save and wait :340-371 (open the pause in the same write as `status: trouble`; after `await_decision` returns guidance, close it in the `executing` write)
  - terminal writes :150, :171, :332, :377 (close an open pause at `finished_at`)
- `backend/engine/mirror.py`:
  - `settle_node` :401-430 (recovery: close an open pause)
  - `transitions` :344 (stop path writes `finished_at`)
  - `read_run` :470 (expose `pauses`)
  - store `pauses` as a JSON string in the node hash
- `backend/engine/stop.py`: `push_agent` :247 writes `executing` on push. Either close the pause there atomically, or leave it to dispatch; one writer only.
- `backend/engine/models.py`: `RunAgentView` :166 gets `pauses: list[tuple[str, str | None]]`, defaulting to empty. Add a working-time helper (agent and run) here or in a small `engine/timing.py`.
- `backend/engine/saved_runs.py`: `FORMAT_VERSION` :48, strict `SavedAgent` :78-104 (add `pauses`; read old versions as `[]`).
- `frontend/components/run/telemetry.ts`:
  - `isTiming` :67
  - agent line :83-97
  - `agentStats` :105-111
  - `runTelemetry` :151 (working time, "paused", "waited … for you")
- `frontend/lib/runs-api.ts`: the `pauses` type.
- Tests:
  - `backend/tests/engine/test_telemetry.py`, `test_trouble.py` (the FakeClaude `held`/`partial` fixtures give a real pause)
  - new `backend/tests/engine/test_timing.py`, with a controlled clock for the helper and `utc_now` patched for the engine
  - `tests/brain/meta_planner/test_estimate.py` `_seconds` becomes working time
  - e2e `telemetry.spec.ts` and `trouble.spec.ts`: "paused" and "waited … for you"

## Tasks & Acceptance

**Execution:**
- [x] `engine/timing.py` (new) + `models.py` -- pause intervals, agent and run working time -- one tested rule.
- [x] `dispatch.py`, `mirror.py`, `stop.py`, `recovery` path -- open, close and close-on-end of pauses.
- [x] `saved_runs.py` -- store `pauses`, bump the version, read old files.
- [x] `telemetry.ts`, `runs-api.ts` -- working time, "paused", "waited … for you", the same rule.
- [x] Tests -- `test_timing.py` covers every matrix row; an engine test of a real trouble pause; the fixture uses working time; e2e copy.

**Acceptance Criteria:**
- Given an agent that worked 90 s and waited 3 h in trouble, when it finishes, then its time reads 90 s with "waited 3h for you", and its expected-vs-actual compares 90 s with the estimate.
- Given the same pause intervals, when the backend helper and `telemetry.ts` compute working time, then they agree.

## Design Notes

Intervals, not a running total, because the run's working time needs to know when pauses overlapped with other agents working. Closing an open pause at the finish time keeps every interval bounded, so stop, cancel and recovery need no special handling.

## Verification

**Commands:**
- `cd backend && uv run pytest -q` -- all pass (Redis on localhost:6379 for the integration tests)
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build` -- clean
- `npm run test:e2e` (repo root, no dev app on 3000/8000) -- all pass

## Suggested Review Order

**Recording pauses**

- Entry point: a pause opens and closes in the same write as the status change, so no path can skip it.
  [`mirror.py:133`](../../backend/engine/mirror.py#L133)

- Which statuses are a wait on the developer (3.8's question status joins this on merge).
  [`models.py:20`](../../backend/engine/models.py#L20)

- Saved runs keep their pauses; an open one closes at the finish, or at its own start.
  [`saved_runs.py:305`](../../backend/engine/saved_runs.py#L305)

**Working time**

- One agent: start to finish minus its pauses, capped at the run's end.
  [`timing.py:101`](../../backend/engine/timing.py#L101)

- The run: wall time minus the stretches blocked only on the developer.
  [`timing.py:134`](../../backend/engine/timing.py#L134)

- The same rule in the frontend, checked against the same cases.
  [`timing.ts:95`](../../frontend/lib/timing.ts#L95)

**What you see**

- "Waited … for you", and a finished run's end, for the live rows.
  [`telemetry.ts:47`](../../frontend/components/run/telemetry.ts#L47)

**Tests**

- Shared cases run by both sides, then real trouble pauses with a controlled clock.
  [`test_timing.py:61`](../../backend/tests/engine/test_timing.py#L61)
