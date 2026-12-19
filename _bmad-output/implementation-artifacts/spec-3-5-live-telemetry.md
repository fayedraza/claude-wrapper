---
title: 'Story 3.5: Live expected-vs-actual tokens and time, per agent and for the run'
type: 'feature'
created: '2026-12-19'
status: 'done'
review_loop_iteration: 0
baseline_commit: '4a5d2a08d4247db14761c59d3ce499df2d6be6df'
context: ['{project-root}/_bmad-output/implementation-artifacts/epic-3-context.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** During a run you see an agent's tokens only after it finishes and its time only once it ends. Nothing shows the estimate you approved or a total for the run, so you can't spot runaway cost or time while there's still time to stop.

**Approach:** Keep each agent's approved estimate on the run. Show expected vs actual tokens and elapsed time for every agent and for the whole run. Push token counts while agents are still working, and tick elapsed time in the browser.

## Boundaries & Constraints

**Always:**
- Expected = the estimates after access decisions (the `approved` agents passed to `start_run`), stored per agent on the run. Run expected = the sum of those, matching the plan screen's total.
- Actual tokens = input + output, never cancelled tokens. Cancelled tokens keep their own line. If any part is a lower bound, prefix it with "at least".
- Expected tokens cover planned context (input) only. Label them "estimated", and show actual as a total with an in/out split, so a gap caused by output is understandable.
- Live: while an agent streams, its token counts reach the view in under 1 s, with Redis writes throttled to at most two per second per agent. Elapsed time ticks every second from `started_at` until `finished_at`. Run elapsed starts at the earliest `started_at` and ends at the run's `finished_at`.
- Shown together: the run header shows run totals, and each agent row and the View graph panel show that agent's figures. The canvas card shows actual against expected tokens.
- Figures are plain text in the existing style. Expected and actual are always labelled in words.
- Kept agents in a resumed run show "Reused — no new tokens" and are left out of both totals. Runs without stored estimates (before 3.5, and saved files older than v4) show "No estimate" for expected.
- Saved runs: `FORMAT_VERSION` 4 adds the per-agent estimates, with defaults so v1–3 files still load.

**Ask First:** A new dependency, or changing how Story 2.3 computes estimates.

**Never:** Caps, thresholds, warning colours or alerts for going over (NFR-5). Polling. Per-context-node tokens or times (Story 5.2). Dollar cost on the live view. Folding cancelled tokens into actual.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Agent streaming | reply in progress | tokens rise ("at least" on output), elapsed ticks, run totals follow | N/A |
| Agent completes | final usage | exact tokens; elapsed frozen at "done in" | N/A |
| Over estimate | actual > expected | numbers only, no colour or warning | N/A |
| Agent waiting | not started | expected shown; actual "—"; no timer | N/A |
| Stopped | Stop mid-stream | actual excludes aborted work; cancelled line; timer frozen | N/A |
| Failed | partial usage | "at least" tokens; timer frozen | N/A |
| Resumed run | kept agent | "Reused — no new tokens"; excluded from totals | N/A |
| Old run / old file | no estimates | "No estimate"; actual still shown | N/A |
| Burst of tokens | many stream events | at most two writes per second per agent; final count always written | N/A |
| Reload mid-run | SSE reconnect | same figures; timer resumes from `started_at` | N/A |

</frozen-after-approval>

## Code Map

- `backend/engine/mirror.py` -- `_RUN_AGENT_FIELDS` :95 and `provision_run` :143-163 (add `estimated_tokens` and `estimated_duration_seconds`); `read_run` :391-414 exposes them; `write_node`/`transition` :298-340 (each write publishes "changed", so throttle); `import_run` :209-249.
- `backend/engine/runs.py` `start_run` :60-130 -- passes `approved` (post-decision estimates) to provision.
- `backend/engine/resume.py` `agents_to_run` :108-121 -- re-summed estimates for the agents that run; kept agents carry `kept_from`.
- `backend/engine/models.py` -- `RunAgentView` :124-158 (has tokens, `tokens_estimated`, cancelled, `started_at`/`finished_at`; add the estimate fields, optional).
- `backend/engine/agent_call.py` -- `_stream_reply` :426-455 (stream loop :440-444) is where live usage is reported; `_tokens_spent` :467-476 (input known at start, output lower bound `CHARS_PER_TOKEN`); `call_agent` :354-423.
- `backend/engine/dispatch.py` `run_agent` -- `started_at` :147; the `on_node` callback :153-161 is the pattern for a throttled `on_usage` callback; completion/failure token writes :179-204; `stopped()` :121-136 must still win (cancelled fields only, and never write live tokens after a stop).
- `backend/engine/saved_runs.py` -- `FORMAT_VERSION` :46, `SavedAgent` :77-98 (`_Strict`), `version` Literal :102, `_snapshot` :291-314, `_to_view` :280-286.
- `frontend/lib/runs-api.ts` -- `RunAgentView` :26-58 and `RunView` :60-83 types; `followRun` SSE.
- `frontend/components/run/RunStatusList.tsx` -- `formatSeconds` :31-36, `agentMeta` :38-61 (current tokens/cancelled/duration line), `RunAgentRow` meta :266-272, run header :416-448 (add the run totals strip).
- `frontend/components/run/AgentGraphPanel.tsx` -- add the agent's stat row.
- `frontend/components/canvas/RunCanvas.tsx` `tokenSummary` :31-38.
- `frontend/components/task-list/ProposedAgentList.tsx` -- `formatTokens` :33, `formatDuration` :23 (no hours). Move both to a shared `frontend/lib/format.ts`, add hours to the duration format, and use it everywhere.
- Tests: `backend/tests/engine/conftest.py` `FakeAgentClient` :25-46; `test_stop.py` (cancelled :266, :357, :451); `test_saved_runs.py`; `test_resume.py`. E2E: `tests/support/live-run.ts` (`installFakeStream`, `LiveRun.send`, `view()`, `page.clock.install()` :183, plan estimates 500 tokens / 2 s); assertions in `run.spec.ts` :43, :140-145, `canvas.spec.ts` :100, `resume.spec.ts` :69.

## Tasks & Acceptance

**Execution:**
- [x] `backend/engine/mirror.py`, `models.py`, `runs.py` -- store per-agent estimates at provision; expose them on `RunAgentView`.
- [x] `backend/engine/agent_call.py`, `dispatch.py` -- throttled live usage callback while streaming; final counts always written; no live write after a stop.
- [x] `backend/engine/saved_runs.py` -- v4 with estimate fields, older versions still load.
- [x] Backend tests -- provisioned estimates, throttled live writes and final count, stop race, v3→v4 load, resumed kept agents.
- [x] `frontend/lib/format.ts` (new) + `runs-api.ts` types -- shared token and duration formats (with hours).
- [x] `frontend/components/run/` -- `useElapsed` 1 s ticker; run totals in the header; expected vs actual on rows and in the graph panel; canvas card.
- [x] E2E -- every matrix row, using `page.clock` for the ticking timer.

**Acceptance Criteria:**
- Given a running agent, when its reply streams, then its row and the run totals show rising tokens and ticking time against the approved estimate within a second, without any reload.
- Given any run state, when the view renders, then no figure is shown by colour alone and nothing warns, blocks or caps on overrun.

## Design Notes

Row line, for example: `Tokens 7.2k (in 5.1k · out at least 2.1k) · estimated 5k  ·  Time 0:42 · estimated 0:20`.

Throttle in `dispatch.py`: remember the last write time per agent and skip any update less than 0.5 s after it. Always write the final count on completion. A write is skipped once a stop has been requested, so `stopped()` stays the only writer of the cancelled fields.

## Verification

**Commands:**
- `cd backend && uv run pytest -q` -- all pass
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build` -- clean
- `npm run test:e2e` -- all pass

## Suggested Review Order

**Expected values kept on the run**

- Approved (post-decision) estimates stored per agent at provision; kept agents get none.
  [`mirror.py:185`](../../backend/engine/mirror.py#L185)

- Exposed as optional fields so older runs read back as "No estimate".
  [`models.py:161`](../../backend/engine/models.py#L161)

- Saved-run format v4; v1–3 files still load via defaults.
  [`saved_runs.py:48`](../../backend/engine/saved_runs.py#L48)

**Live tokens while streaming**

- Entry point: throttled, stop-aware, failure-swallowing live write per agent.
  [`dispatch.py:172`](../../backend/engine/dispatch.py#L172)

- Stream loop reports input, text and thinking as a running lower bound.
  [`agent_call.py:454`](../../backend/engine/agent_call.py#L454)

- Read side: final counts win; live only as "at least"; never for cancelled.
  [`mirror.py:116`](../../backend/engine/mirror.py#L116)

- Failed agent never shows less than it showed live.
  [`dispatch.py:210`](../../backend/engine/dispatch.py#L210)

**Figures in the UI**

- Per-agent expected vs actual, ticking time, reused and no-estimate cases.
  [`telemetry.ts:75`](../../frontend/components/run/telemetry.ts#L75)

- Whole-run totals from agents that ran here only.
  [`telemetry.ts:113`](../../frontend/components/run/telemetry.ts#L113)

- Plain-text line shared by rows, header and graph panel.
  [`RunStatusList.tsx:412`](../../frontend/components/run/RunStatusList.tsx#L412)

- Canvas card: actual vs estimate, cancelled on its own line.
  [`RunCanvas.tsx:34`](../../frontend/components/canvas/RunCanvas.tsx#L34)

- Shared formats with hours and millions.
  [`format.ts:9`](../../frontend/lib/format.ts#L9)

**Tests**

- Backend: estimates, throttle, stop race, failure floor, v4 files.
  [`test_telemetry.py:66`](../../backend/tests/engine/test_telemetry.py#L66)

- E2E: every matrix row, with a controlled page clock.
  [`telemetry.spec.ts:20`](../../tests/e2e/telemetry.spec.ts#L20)
