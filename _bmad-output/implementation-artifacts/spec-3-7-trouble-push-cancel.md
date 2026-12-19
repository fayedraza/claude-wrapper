---
title: 'Story 3.7: Trouble — get notified, then push or cancel the agent'
type: 'feature'
created: '2026-12-19'
status: 'done'
review_loop_iteration: 0
baseline_commit: 'bede5ba2475a0f96aa033ce11e3ec12088e9cd39'
context: ['{project-root}/_bmad-output/implementation-artifacts/epic-3-context.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** When an agent gets stuck, it either guesses or fails for good. A dropped connection, a timeout or a reply cut off at the token limit throws away the work done so far, and you can't step in to redirect it.

**Approach:** An agent in difficulty pauses as `trouble` instead of guessing or failing. It pauses either because Claude reports it with a reason, or because a recoverable failure happened. A right-hand drawer opens showing why, its tokens and time, and Claude's live reasoning. **Push** sends your guidance, and the agent continues from the text it had already written. **Cancel** ends it, the same way Stop does.

## Boundaries & Constraints

**Always:**
- Triggers:
  - (a) Claude writes a line `@@trouble: <reason>` (outside code fences, parsed like `@@node:` markers) when it would otherwise guess on something that matters. The system prompt says so.
  - (b) A recoverable failure: transport drop, timeout, `max_tokens` cut-off, or empty reply.
  - Everything else (missing credentials, model rejected, bad request) stays `failed`.
- On trouble:
  - The stream ends.
  - The reply text so far, with markers stripped, is kept in the agent's mirror record (never in the LangGraph checkpoint).
  - The status `trouble` and a plain-language reason are written as an ordinary status update.
  - The agent waits with no timeout. Its dependents keep waiting; they are not cancelled.
- Push:
  - Guidance is optional (empty means "continue").
  - It calls Claude again with the original task, the kept text as the assistant turn, and the guidance as a new user turn.
  - The agent's result is the kept text plus the continuation.
  - Tokens and time accumulate across calls.
  - It can be in trouble again later.
- Cancel: the existing Stop path (`stop_agent`), with its message, dependents cascade and cancelled tokens.
- Thinking:
  - Agents send `thinking: {type: "adaptive", display: "summarized"}`.
  - The newest ~4,000 characters of thinking are kept on the agent and pushed live, throttled with the usage writes.
  - If the API rejects the thinking setting (Claude 4.5 and older), the agent retries once without it, and the drawer shows "Reasoning isn't available for this model."
- Drawer (UX-DR8, `key-node-inspector.html`):
  - right-docked, dimmed backdrop, orange accent
  - shows: the agent name, its reason, the stat row (tokens used, time elapsed, from Story 3.5), the reasoning trace, a guidance field, "Push forward with this guidance", and "Cancel this agent"
  - Close or Escape leaves the agent in trouble
- Opening the drawer:
  - It opens by itself when an agent enters trouble and no other panel is open.
  - Otherwise, and after closing it, the row has an orange ring, the reason, and a "Decide" button that opens it.
  - Several agents in trouble: one drawer at a time.
- Status is shown in words as well as colour. The copy is plain.

**Ask First:** A new dependency. Changing the model, the token limit or effort.

**Never:**
- Answering questions or `waiting_input`, or opening reasoning for agents not in trouble (3.8).
- Revoking access (3.9).
- Rolling back on push.
- Saving thinking or kept text in run files.
- Showing kept text as a result before the agent completes.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Claude reports trouble | `@@trouble: two auth libraries` | `trouble` + reason in <1 s; drawer opens; stream closed | N/A |
| Recoverable failure | connection drops mid-reply | `trouble`, "Connection to Claude dropped"; kept text intact | N/A |
| Push with guidance | "use bcrypt" | `executing`; next call holds kept text + guidance; result = both | N/A |
| Push, empty guidance | "" | continues with "Continue." | N/A |
| Push then trouble again | second marker | back to `trouble`; tokens summed | N/A |
| Cancel | in trouble | `cancelled`; dependents cancelled naming it | N/A |
| Push vs cancel race | both sent | one wins; the other gets 409 | 409 `runs.not_in_trouble` |
| Push a non-trouble agent | executing/finished | no change | 409 `runs.not_in_trouble` |
| Marker inside a code fence | ```` ``` ```` block | ignored | N/A |
| Other drawer open | View graph open | no auto-open; row ring + Decide | N/A |
| Model rejects thinking | 400 on thinking param | one retry without it; "Reasoning isn't available…" | N/A |
| Backend restart while in trouble | — | existing restart recovery handles it like an interrupted agent | N/A |
| Redis down on push | — | agent unchanged; error under the button | 503 `runs.store_unavailable` |

</frozen-after-approval>

## Code Map

- `backend/engine/agent_call.py`:
  - `call_agent` :354-428, request :372-378 (add thinking, and messages for push), retries :394-401.
  - Failure mapping :402-424: transport, timeout, `max_tokens`, empty. These become a trouble outcome carrying the kept text.
  - `SYSTEM_PROMPT` :64-82.
  - `MARKER`/`NodeMarkers` :92-173 (add the trouble marker and callback; fences are already handled), `strip_markers` :124.
  - `_stream_reply` :431-483: `thinking_delta` is counted at :461-464, so capture it here.
  - `StopSignal`-style cancel to end the stream on a marker.
- `backend/engine/dispatch.py`:
  - `run_agent` :115-236, the only status writer.
  - Throttled `on_usage` :172-187: write thinking alongside it.
  - Failure path :206-236.
  - The agent thread must wait for push or cancel, not return.
- `backend/engine/stop.py`:
  - `RunControl` registry: add a per-agent decision event that Stop also wakes.
  - `stop_agent` :164 reused for Cancel.
  - `overall_status` :155-161 must not read a leftover `trouble` as failed while undecided.
- `backend/engine/models.py`:
  - `AgentStatus` :16 (trouble is already non-terminal).
  - `RunAgentView` :124-162: add `trouble_reason`, `thinking`, `thinking_available`.
  - Expose these in `mirror.read_run` :414-460.
- `backend/gateway/main.py`:
  - Stop endpoints :574/:581.
  - Add `POST /api/runs/{run_id}/agents/{agent_id}/push` `{guidance}`, with 404, 409 and 503 like Stop.
- `backend/engine/recovery.py`: check that an agent in trouble at restart takes the interrupted path.
- `frontend/components/run/AgentGraphPanel.tsx`: drawer template (portal, inert, Escape, focus return).
- `frontend/components/run/RunStatusList.tsx`:
  - The open-panel pattern :330-345: auto-open on entering trouble, and track which agent trouble was already shown for.
  - Row actions ~:173-233.
  - `summaryLine` :62.
- `StatusChip.tsx` :33-38, `telemetry.ts`/`TelemetryLine.tsx` (stat row), `lib/runs-api.ts` (types, `pushAgent`), `tailwind.config.ts` `status-trouble`.
- Mock: `_bmad-output/planning-artifacts/ux-designs/ux-claude-wrapper-2026-08-30/mockups/key-node-inspector.html` (440px drawer, reasoning block with orange left rail, stat cards, guidance textarea, "or" divider). The Workspace files section does not apply (agents are read-only). Trouble ring: `key-task-list.html` :243-246.
- Tests:
  - `backend/tests/engine/conftest.py` `FakeAgentClient`.
  - `test_telemetry.py` `_ThinkingStream` :258.
  - `test_stop.py` `FakeClaude` HTTP server (`broken`, `token_limit`).
  - `tests/support/live-run.ts`: add `'trouble'` to `Status` :36.
  - `backend/tests/engine/test_engine.py:243` asserts there is no thinking param; update it.

## Tasks & Acceptance

**Execution:**
- [x] `agent_call.py` -- trouble marker and recoverable failures produce a trouble outcome with the kept text; thinking capture and the no-thinking retry; continuation call for push; prompt line.
- [x] `dispatch.py`, `stop.py`, `mirror.py`, `models.py`, `recovery.py` -- write `trouble` and its reason, wait for a decision, push loop, cancel via stop, totals across calls, thinking field.
- [x] `gateway/main.py` + `runs-api.ts` -- push endpoint and client.
- [x] `frontend/components/run/TroubleDrawer.tsx` (new) + `RunStatusList.tsx` -- drawer, auto-open rules, row ring, reason and Decide.
- [x] Tests -- every matrix row: backend (fakes and the HTTP server), and e2e (drawer, keyboard, auto-open, push, cancel).

**Acceptance Criteria:**
- Given an agent that hits trouble, when the update arrives, then within a second its status reads trouble with a reason and the drawer shows tokens, time and reasoning.
- Given an agent in trouble, when you push with guidance, then it resumes without losing the text it had written, and its final result includes both parts.

## Design Notes

Push messages: `[user: task], [assistant: kept text], [user: "Guidance from the developer: <guidance>. Continue from where you stopped; don't repeat what you've written."]`. Thinking blocks from the earlier call are not passed back; this is a fresh turn.

## Verification

**Commands:**
- `cd backend && uv run pytest -q` -- all pass
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build` -- clean
- `npm run test:e2e` (repo root, dev app stopped) -- all pass

## Suggested Review Order

**Pausing instead of failing**

- Entry point: the agent's call loop — trouble, wait for a decision, push or cancel.
  [`dispatch.py:272`](../../backend/engine/dispatch.py#L272)

- What trouble carries: the kept text, the reason, and reported vs failure.
  [`agent_call.py:278`](../../backend/engine/agent_call.py#L278)

- Claude's own pause line, parsed like flight-path markers, outside code blocks.
  [`agent_call.py:124`](../../backend/engine/agent_call.py#L124)

- The agent thread waits here; Stop and Cancel wake it too.
  [`stop.py:86`](../../backend/engine/stop.py#L86)

**Push and cancel**

- Push only while still in trouble; one of push and cancel wins.
  [`stop.py:242`](../../backend/engine/stop.py#L242)

- Continuation turn: task, kept text, then your guidance.
  [`agent_call.py:478`](../../backend/engine/agent_call.py#L478)

- Tokens summed across calls on every ending.
  [`dispatch.py:236`](../../backend/engine/dispatch.py#L236)

- Push and cancel endpoints.
  [`main.py:594`](../../backend/gateway/main.py#L594)

**Reasoning**

- Summarized thinking, with one retry without it for models that refuse.
  [`agent_call.py:495`](../../backend/engine/agent_call.py#L495)

**The drawer**

- Reason, figures, reasoning, guidance, Push and Cancel; copy by trouble kind.
  [`TroubleDrawer.tsx:51`](../../frontend/components/run/TroubleDrawer.tsx#L51)

- Auto-open only on newly entering trouble, with nothing else open.
  [`RunStatusList.tsx:363`](../../frontend/components/run/RunStatusList.tsx#L363)

**Tests**

- Backend: markers, push, races, tokens across calls, thinking, recovery.
  [`test_trouble.py:65`](../../backend/tests/engine/test_trouble.py#L65)

- Browser: drawer, keyboard, auto-open rules, push, cancel, 409.
  [`trouble.spec.ts:31`](../../tests/e2e/trouble.spec.ts#L31)
