---
title: 'Story 3.8: Answer a blocking question / watch live reasoning'
type: 'feature'
created: '2026-12-20'
status: 'done'
review_loop_iteration: 0
baseline_commit: '2f6d1014f791eb093e8ef48b8481344be7ab515a'
context: ['{project-root}/_bmad-output/implementation-artifacts/epic-3-context.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** When an agent needs a decision only you can make, it has no way to ask, so it guesses or reports trouble. You also can't see what an agent is thinking unless it is in trouble.

**Approach:** Claude writes `@@question: <question>`. The agent pauses as `waiting_input`, and the drawer opens in its question framing. Your answer continues the reply the way Push does in 3.7. Every agent row gets a Reasoning button, which opens the same drawer to show that agent's live reasoning and figures at any time.

## Boundaries & Constraints

**Always:**
- Marker: a line `@@question: <question>` outside code fences, parsed like `@@trouble:`. Whichever marker comes first ends the stream. The question is capped like the trouble reason. An empty question becomes "The agent needs your input." The system prompt tells Claude to ask only when it would otherwise have to guess at something only the developer knows.
- On a question:
  - Do what 3.7 does on trouble: keep the text written so far in the mirror (markers stripped), write status `waiting_input` and the `question`, and wait with no timeout.
  - Dependents keep waiting.
  - Live tokens show and the clock keeps running, as in trouble.
- Answer:
  - Required, non-empty, at most 10,000 characters.
  - Calls Claude again with [task, kept text, "The developer answered your question "<question>": <answer>. Continue from where you stopped; don't repeat what you've written."].
  - Result, tokens and time carry over across calls as in Push. The agent can ask again or hit trouble later.
  - Only one of answer and Stop wins.
- Stop on a waiting agent uses the existing Stop path. The question framing has no Cancel.
- Drawer: one right-docked drawer whose framing follows the agent's current status:
  - **trouble:** unchanged from 3.7.
  - **question** (mock `key-question-response.html`): amber accent, the reasoning, the stat row, a question card ("Blocked until you answer"), the answer field with its hint, Send, and "Not ready to answer? You can stop the agent instead." with a neutral Stop.
  - **reasoning** (any other status): the reasoning and the stat row only.
- The framing switches live if the status changes while the drawer is open. Close or Escape returns you to where you were.
- Auto-open and indicators:
  - A newly waiting agent opens the drawer only when no other panel is open, same rules as trouble.
  - The row gets an amber ring and the summary "Blocked on a decision: <question>".
  - The existing "? Question" pill becomes a button that opens the drawer.
- Reasoning button:
  - on every row, any status
  - empty state: "No reasoning yet."
  - models that refuse thinking show the 3.7 message
- Status is shown in words as well as colour. The copy is plain.

**Ask First:** A new dependency. Changing the model, the token limit or effort. Changing 3.7's trouble behaviour.

**Never:**
- A tool-use loop.
- Saving the question, the thinking or the kept text in run files.
- Showing the kept text as a result.
- A timeout on waiting.
- Revoking access (3.9).
- Rolling back on answer.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Claude asks | `@@question: cookie or header?` | `waiting_input` + question in <1 s; drawer opens; stream closed | N/A |
| Answer | "HttpOnly cookie" | `executing`; next call holds kept text + answer; result = both | N/A |
| Empty answer | "" / spaces | no change | 422 |
| Answer, not waiting | executing / trouble / finished | no change | 409 `runs.not_waiting_input` |
| Answer vs Stop race | both sent | one wins; the other gets 409 | 409 |
| Asks again after answer | second marker | back to `waiting_input`, new question, drawer resets; tokens summed | N/A |
| Trouble after answer | `@@trouble:` | trouble framing | N/A |
| Marker in code fence | ```` ``` ```` block | ignored | N/A |
| Both markers | question line first | question wins | N/A |
| Reasoning, executing agent | Reasoning clicked | live thinking + stats, no actions | N/A |
| Reasoning, not started | waiting dependency | "No reasoning yet." | N/A |
| Other panel open | View graph open | no auto-open; ring + pill | N/A |
| Restart while waiting | — | settled like any interrupted agent | N/A |
| Redis down on answer | — | agent unchanged; error under Send | 503 `runs.store_unavailable` |

</frozen-after-approval>

## Code Map

- `backend/engine/agent_call.py`:
  - prompt :86-111 (add the question paragraph after trouble :106)
  - `TROUBLE_MARKER` :124, `trouble_of` :159, `strip_markers` :177 (strip question lines too; cut at the first pause marker)
  - `NodeMarkers` :196-255 (add `question`, checked with trouble in `_line` :235)
  - `AgentTrouble` :267 (add `AgentQuestion` alongside it)
  - `continuation_messages` :467 (add answer wording)
  - `call_agent` :493 (raise at :595-607)
  - early stream end :681
- `backend/engine/dispatch.py` `run_agent` :137-383: generalize the trouble write and wait :340-371 to pick status, field and continuation kind; `except AgentTrouble` :290.
- `backend/engine/stop.py`:
  - generalize `push_agent` :247-276 (hard-coded `"trouble"` at :261/:264/:266) for `answer_agent`
  - new `AgentNotWaitingError`
  - the decision event :53-106 is reusable as is
- `backend/engine/models.py`: `RunAgentView` :124 gets `question`. Not in `SavedAgent` (saved_runs.py:78).
- `backend/engine/mirror.py`: `_tokens` :122 (waiting_input uses live totals, like trouble); `read_run` :459 (gate `question` on waiting_input).
- `backend/gateway/main.py`: error mapping :355; add `POST /api/runs/{id}/agents/{aid}/answer` next to push :594.
- `frontend/components/run/TroubleDrawer.tsx`:
  - split into an `AgentDrawer` shell: modal/inert :77-124, header :159, stats :186, reasoning :206
  - three framings; keep the `trouble-*` test ids
  - reset key :68 must include the question
- `frontend/components/run/RunStatusList.tsx`:
  - `summaryLine` :61
  - ring :138 (amber `rgba(245,166,35,.32)`)
  - "? Question" pill :183
  - row buttons :224
  - drawer state and auto-open :352-383, mount :629
- `lib/runs-api.ts`: `question` type, `answerAgent` (copy `pushAgent` :249-272). `StatusChip` and the tailwind `status-waiting-input` colour already exist.
- Mocks: `ux-designs/ux-claude-wrapper-2026-08-30/mockups/key-question-response.html` :180-382; `key-task-list.html` :247, :365, :635.
- Tests:
  - `conftest.py` `_wake_waiting_agents` :119
  - `test_stop.py` `FakeClaude` (`partial`, `held`, `script`)
  - copy the structure of `test_trouble.py`
  - `tests/e2e/trouble.spec.ts`, `tests/support/live-run.ts`

## Tasks & Acceptance

**Execution:**
- [x] `agent_call.py` -- question marker, `AgentQuestion`, answer continuation, prompt line.
- [x] `dispatch.py`, `stop.py`, `models.py`, `mirror.py` -- write `waiting_input` and the question, a shared wait, `answer_agent`, token totals.
- [x] `gateway/main.py` + `runs-api.ts` -- answer endpoint and client.
- [x] `AgentDrawer.tsx` (from `TroubleDrawer.tsx`) + `RunStatusList.tsx` -- question and reasoning framings, Reasoning button, pill, ring, auto-open.
- [x] Tests -- `backend/tests/engine/test_question.py` covers every matrix row; `tests/e2e/question.spec.ts` covers the drawer, keyboard, auto-open, answer, Stop, Reasoning and 409; the 3.7 tests still pass.

**Acceptance Criteria:**
- Given an agent that writes a question, when the update arrives, then within a second the row reads "waiting on your input" with the question, and the drawer shows the question, the answer field, Send, Stop, reasoning, tokens and time.
- Given a waiting agent, when you send an answer, then it resumes without losing its earlier text and its result includes both parts.
- Given any agent, when you press Reasoning, then its live reasoning and figures show without changing the agent.

## Design Notes

The question pause reuses trouble's machinery: one pause path, with the status and field chosen per marker. `continuation` carries a kind (`guidance` or `answer`) so `continuation_messages` picks the wording. Store the question in its own field rather than reusing `trouble_reason`, so the trouble and question framings never mix.

## Verification

**Commands:**
- `cd backend && uv run pytest -q` -- all pass
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build` -- clean
- `npm run test:e2e` (repo root, dev app stopped) -- all pass

## Suggested Review Order

**Pausing on a question**

- Entry point: a question is saved as `waiting_input` through the same pause path as trouble.
  [`dispatch.py:325`](../../backend/engine/dispatch.py#L325)

- The marker is parsed like `@@trouble:`, outside code blocks.
  [`agent_call.py:143`](../../backend/engine/agent_call.py#L143)

- Trouble and questions are siblings, so catching one never catches the other.
  [`agent_call.py:316`](../../backend/engine/agent_call.py#L316)

- Prompt: preferences go to `@@question`; trouble is for being stuck (user-approved change).
  [`agent_call.py:94`](../../backend/engine/agent_call.py#L94)

**Answering, and keeping every reply**

- Every call carries the whole exchange, so earlier answers and guidance aren't lost.
  [`agent_call.py:587`](../../backend/engine/agent_call.py#L587)

- Typed replies: guidance or an answer to a named question.
  [`agent_call.py:558`](../../backend/engine/agent_call.py#L558)

- Shared token and text bookkeeping across every way a call ends.
  [`dispatch.py:287`](../../backend/engine/dispatch.py#L287)

- An answer is saved only while the agent is still waiting; one of answer and Stop wins.
  [`stop.py:332`](../../backend/engine/stop.py#L332)

- Stop from the question drawer only stops an agent that is still waiting.
  [`stop.py:267`](../../backend/engine/stop.py#L267)

- Answer and guarded-stop endpoints.
  [`main.py:622`](../../backend/gateway/main.py#L622)

- The question shows only while waiting, and is cleared from Redis wherever kept text is.
  [`mirror.py:464`](../../backend/engine/mirror.py#L464)

**The drawer**

- One drawer, three framings chosen from the agent's live status.
  [`AgentDrawer.tsx:35`](../../frontend/components/run/AgentDrawer.tsx#L35)

- A reply to an earlier pause is ignored once the pause has changed.
  [`AgentDrawer.tsx:215`](../../frontend/components/run/AgentDrawer.tsx#L215)

- The question framing: question card, answer, Send, guarded Stop.
  [`AgentDrawer.tsx:384`](../../frontend/components/run/AgentDrawer.tsx#L384)

- Auto-open keyed on the question too, and announced as a question.
  [`RunStatusList.tsx:405`](../../frontend/components/run/RunStatusList.tsx#L405)

- The Reasoning button on every row.
  [`RunStatusList.tsx:217`](../../frontend/components/run/RunStatusList.tsx#L217)

**Tests**

- Backend: markers, answering, the whole exchange, races, failures after an answer, restart, endpoints.
  [`test_question.py:241`](../../backend/tests/engine/test_question.py#L241)

- Browser: drawer, keyboard, auto-open, answer, guarded Stop, 409, Reasoning.
  [`question.spec.ts:34`](../../tests/e2e/question.spec.ts#L34)
