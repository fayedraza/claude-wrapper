---
title: 'Story 3.4: Live flight path within an agent'
type: 'feature'
created: '2026-12-18'
status: 'done'
review_loop_iteration: 0
baseline_commit: '13b1f263ed102f58d2c9c67c8f616fb85192e400'
context: ['{project-root}/_bmad-output/implementation-artifacts/epic-3-context.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** While an agent runs, its context graph shows only the planned flight path, so the user can't see which context node the agent is working from or which it has already passed. Each agent is one Claude call with its files in the prompt, so the engine never steps through nodes itself.

**Approach:** The agent reports, as it works, each context node it starts working from, by writing a marker line in its reply. The engine reads these markers from the live stream, records the nodes entered (in order, with times) on the agent, removes the markers from the result, and the agent's graph in the run view shows the current node and the nodes passed, live.

## Boundaries & Constraints

**Always:**
- The agent is told its context nodes (id and topic, in planned order) and the marker format: a line of its own, `@@node: <node_id>`.
- Only markers in reply text count, never thinking. A marker naming a node not given to that agent is ignored. Repeating the current node changes nothing; going back to an earlier node is recorded again, as it happened.
- Marker lines never appear in the result, the dependency results passed on, or saved files.
- Each accepted marker reaches the open view in under 1 s. A write never overwrites an agent that is already stopped, failed or finished.
- The record is the actual sequence, which may differ from the plan. It is kept with the run, carried by resume for kept agents, and saved in `run.json`, for Epic 5's replay.
- The graph shows: the planned order (Story 2.3's numbers), the current node, nodes passed, and nodes entered off the planned path. Each state is in words as well as style. The current node is announced politely to screen readers. Movement is off under reduced motion.
- Runs, saved files and agents without a record still work and show only the plan.

**Ask First:** Any new dependency. Changing the marker format after approval.

**Never:** Showing progress estimated from tokens or time. Flight-path data on the DAG canvas's arrows or cards (still details only). Re-planning or changing the path at run time. Live token counts (3.5).

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Agent follows plan | markers for n1, n2, n3 | n1, n2 passed, n3 current; then all passed when done | N/A |
| Off the plan | marker for a node given but not on the path, or out of order | recorded and shown as entered, in order | N/A |
| Unknown id | `@@node: nope` | ignored; line still removed | N/A |
| Marker split across stream chunks | `@@no` + `de: n1\n` | recognised once | N/A |
| Marker not at line start or in a code block | `see @@node: n1` mid-line | treated as text, not a marker | N/A |
| No markers | agent never reports | plan shown; nodes "not reported", none marked passed | N/A |
| Agent stopped or failed | mid-path | entered nodes kept; last one shown as where it stopped | late marker not written |
| Refresh mid-run | `?run=…` | same current and passed nodes | N/A |
| Resume | kept agent | its record carried over | N/A |
| Saved file | this version | record in `run.json`, read back | older files load without it; newer → "saved by a newer version" |

</frozen-after-approval>

## Code Map

- `backend/engine/agent_call.py` -- `SYSTEM_PROMPT`, `build_user_message` (list nodes + marker rule); `_stream_reply` uses `get_final_message()` at :308 -- iterate text deltas, line-buffer, call an `on_node` callback; strip markers in `_text_of` (:342) and in `_tokens_spent`'s partial text.
- `backend/engine/dispatch.py` -- `run_agent` :110 runs each agent on its own thread; `call_agent` at :154. Pass `on_node` that writes via the `write()` closure (:111) → `mirror.transition` (compare-and-set, refuses terminal).
- `backend/engine/mirror.py` -- add `flight_path` to the run hash `agents` JSON (`provision_run` :126); node fields `current_node`, `entered_nodes` (JSON, like `file_fingerprints`); read in `read_run` :373-391; carry in `_kept_fields` :68 and `import_run` :191/:222.
- `backend/engine/models.py` `RunAgentView` :113 -- `flight_path`, `current_node`, `entered_nodes: list[{node_id, at}]`.
- `backend/engine/saved_runs.py` -- `FORMAT_VERSION` 3 (:47), `SavedRun.version` :89, `SavedAgent` :67 (strict, forbid extra → defaults).
- `frontend/lib/runs-api.ts` :19 -- mirror fields.
- `frontend/components/task-list/AgentContextGraph.tsx` :47 -- add current/passed/off-path/not-reported states; `RunStatusList.tsx` :276-293 passes them (list details and canvas details). Reuse `globals.css:64` reduced-motion, aria-live pattern at `RunStatusList.tsx:409`.
- Tests: `backend/tests/engine/conftest.py` `_FakeStream` :52 needs text-delta iteration; `test_stop.py` `FakeClaude` :52 for real SSE deltas; e2e `tests/support/live-run.ts` `view(..., extra)` :38, `LiveRun.send`.

## Tasks & Acceptance

**Execution:**
- [x] `backend/engine/agent_call.py` -- prompt the node list and marker rule; parse markers from deltas; strip from all text -- live signal from the agent.
- [x] `backend/engine/dispatch.py`, `mirror.py`, `models.py` -- record and expose planned path, current node, entered sequence; carry through resume and import.
- [x] `backend/engine/saved_runs.py` -- format 3 with the record; 1–2 still read.
- [x] `frontend/lib/runs-api.ts`, `components/task-list/AgentContextGraph.tsx`, `components/run/RunStatusList.tsx` -- live path states in agent details.
- [x] Tests -- every matrix row: parser unit tests, delta-level stream test, mirror/resume/saved round-trips, e2e graph states and refresh.

**Acceptance Criteria:**
- Given a live run with an agent's details open, when the agent writes a marker, then that node shows as current and the previous one as passed in under a second, without the view jumping.
- Given a real Claude call on a planned task, when an agent with several path nodes runs, then it reports its nodes and its result contains no marker lines. (Confirmed by one real run.)

## Design Notes

Parser: keep the unfinished last line between deltas; a complete line matching `^@@node:\s*(\S+)\s*$` is a marker. Text inside a fenced code block is never a marker, so an agent quoting the format in a diff isn't misread. On stop, the buffered partial line is dropped from the result.

`entered_nodes` example: `[{"node_id": "auth-flow", "at": "2026-12-18T10:02:03Z"}, ...]`; `current_node` is the last entry while executing, cleared on completion.

## Verification

**Commands:**
- `cd backend && uv run pytest -q` with Redis running -- all pass
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build` -- clean
- `npm run test:e2e` with the dev app stopped -- all pass

## Suggested Review Order

**Live signal from the agent**

- What the agent is told: report each node as a line of its own.
  [`agent_call.py:75`](../../backend/engine/agent_call.py#L75)

- Line-buffered parser: split markers, fences, unknown ids, repeats.
  [`agent_call.py:129`](../../backend/engine/agent_call.py#L129)

- Reply text is read piece by piece; thinking never reaches the parser.
  [`agent_call.py:428`](../../backend/engine/agent_call.py#L428)

- Markers never reach results, dependents or saved files.
  [`agent_call.py:119`](../../backend/engine/agent_call.py#L119)

- The node list given to the agent: approved nodes, planned path first.
  [`agent_call.py:278`](../../backend/engine/agent_call.py#L278)

**Recording the actual path**

- Each accepted marker: append with time, compare-and-set so stops win; capped.
  [`dispatch.py:153`](../../backend/engine/dispatch.py#L153)

- Planned path stored with the run; record read back, no current node once completed.
  [`mirror.py:70`](../../backend/engine/mirror.py#L70)

- Resume carries a kept agent's record.
  [`mirror.py:80`](../../backend/engine/mirror.py#L80)

- Saved-file format 3, bounded ids for untrusted `run.json`.
  [`saved_runs.py:47`](../../backend/engine/saved_runs.py#L47)

**Showing it**

- One function decides each node's state: current, passed, stopped, not reported, or plan only.
  [`AgentContextGraph.tsx:70`](../../frontend/components/task-list/AgentContextGraph.tsx#L70)

- Polite screen-reader announcement of the current node.
  [`AgentContextGraph.tsx:175`](../../frontend/components/task-list/AgentContextGraph.tsx#L175)

- The details panel (list and canvas) passes path, record and start time.
  [`RunStatusList.tsx:293`](../../frontend/components/run/RunStatusList.tsx#L293)

**Tests**

- Real server-sent events: a split marker reaches the mirror within a second.
  [`test_stop.py:650`](../../backend/tests/engine/test_stop.py#L650)

- Parser, engine, cap, resume and saved-file rules.
  [`test_flight_path.py:18`](../../backend/tests/engine/test_flight_path.py#L18)

- What the user sees in every state, refresh and reduced motion.
  [`flight-path.spec.ts:44`](../../tests/e2e/flight-path.spec.ts#L44)
