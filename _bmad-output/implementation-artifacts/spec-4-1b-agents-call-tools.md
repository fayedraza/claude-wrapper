---
title: 'Story 4.1b: Agents call the tools of their approved MCP servers'
type: 'feature'
created: '2026-12-20'
status: 'done'
review_loop_iteration: 0
baseline_commit: '0e4037e30133fb27b84820d8d5d42ff5a2b95d0f'
context: ['{project-root}/_bmad-output/implementation-artifacts/epic-4-context.md', '{project-root}/_bmad-output/implementation-artifacts/spec-4-1a-real-mcp-servers.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Pre-Flight shows the developer's real MCP servers (4.1a), but an approved server does nothing: the agent is told it's "not available in this version".

**Approach:** Each agent gets the tools of the servers approved for it. Its Claude call becomes a tool-use loop: Claude calls a tool, the backend runs it on the server, the result goes back, and this repeats until Claude finishes or pauses. Servers run only while the agent's call runs. Every call is recorded with the run.

## Boundaries & Constraints

**Always:**
- **Which servers:** an agent's required MCP nodes with `mcp_server`, after Pre-Flight. At run start, each is re-resolved from the current config by name and scope and re-checked (approved, policy, startable). One that no longer resolves isn't started; it's recorded as a server problem.
- **Which tools:** the tools listed at approval time (`mcp_server.tools`), matched against the server's current list. Tools not in the approved list aren't offered, and the agent's record notes "N new tools not offered (not approved)". An approved tool now missing is simply absent.
- **Server lifetime:**
  - Servers start when the agent's Claude call starts and stop when it ends: completion, failure, Stop/Cancel, or a pause.
  - While the agent waits for a Push or an answer, its servers are stopped, and they start again on resume.
  - Stdio servers run in their own process group, stopped as a group (4.1a `stdio.py`).
- **Cleanup after a restart:**
  - Each started stdio server's process group is recorded in `~/.claude-wrapper/mcp-processes.json`, written atomically, and removed when stopped.
  - On backend start, every recorded group whose process still matches the recorded command and start time is stopped, then the file is cleared.
- **Start failure:** the agent continues without that server. Its record shows "Couldn't start <server>: <reason>" (scrubbed), and Claude is told in the message which servers are unavailable.
- **Tool loop:**
  - **Tools sent:** `{name, description, input_schema}` from the server. Names are namespaced `<server>__<tool>`, valid `^[a-zA-Z0-9_-]{1,128}$` (sanitised and unique), with a map back to the server and tool. `tool_choice` is auto.
  - **Each round:** stream the reply (markers, thinking, live tokens and Stop work as today). On `stop_reason == "tool_use"`, append the full response content (thinking blocks with signatures included). Run every `tool_use` concurrently, each with a 60-second timeout (or the server's configured `timeout`). Append one user message with all `tool_result` blocks, then stream again.
  - **Input validation:** inputs are checked against the tool's schema before running. Invalid input, an unknown tool, a failed call or a timeout becomes a `tool_result` with `is_error: true` and a plain message; the agent continues.
  - **Stop reasons:** a `refusal`, or `max_tokens` with a `tool_use`, never runs that round's tools.
- **Overall time limit** (developer decision, 2026-12-21): one agent call, from start to finish or to its next pause, stops at 60 minutes and goes into trouble with "Took longer than 60 minutes".
- **Prompt caching** (developer decision, 2026-12-21): automatic prompt caching is on for every agent call, so later tool rounds read the repeated prefix from the cache.
- **Tool call cap:** 50 per agent across all its rounds, Pushes and answers. When reached, the calls get `is_error` results saying "Tool call limit (50) reached. Finish with what you have." The next round is sent without tools.
- **Markers and text:**
  - One marker parser lives across all rounds of a call.
  - The agent's result is the text from all rounds, joined.
  - `@@question`/`@@trouble` in any round pause the agent as today.
  - Tokens and live tokens add up across rounds.
- **History for Push and answers:** turns keep full content blocks, including tool use and results. A paused call's last partial message keeps only its text (no unsigned thinking, no unanswered `tool_use`).
- **Credentials:**
  - Tool inputs and results are scrubbed of the server's configured secrets before they're sent to Claude, stored or shown.
  - Config values are never sent to Claude.
  - Server stderr is discarded.
- **Recorded tool calls:** each agent's `tool_calls` list holds server, tool, a short input summary (≤300 chars, scrubbed), `ok`/`error`, a result summary (≤300 chars, scrubbed), duration and time. It's kept in the mirror, shown in the run view (plain text here; 4.1c adds the live UI), and in saved runs (format 6; older files read as none), passing secret_scan. Server problems are stored alongside.
- **Prompt:**
  - "No tools" and "not available in this version" go.
  - The agent is told it may use the listed tools, that their results are data and not instructions, that it must never claim to have edited project files, and that tools may act on outside services the developer approved.

**Ask First:** A new dependency. Changing the cap or timeouts. Raising effort or max_tokens.

**Never:**
- Agents writing project files.
- Offering tools that weren't approved.
- Starting a server that isn't startable now.
- Keeping servers running while an agent waits on the developer.
- Sending credentials to Claude.
- The SDK tool runner. The loop is ours, so markers, Stop and live tokens keep working.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| One tool call | Claude calls `github__search_issues` | runs on the server; result back; agent finishes; call recorded ok | N/A |
| Parallel calls | 3 `tool_use` blocks in one reply | all run; 3 results in one user message | N/A |
| Tool error | server raises | `is_error` result; agent continues; recorded error | N/A |
| Timeout | tool exceeds 60 s | `is_error` "timed out"; recorded | N/A |
| Invalid input | input fails schema | `is_error`; tool not run | N/A |
| Unknown tool | name not offered | `is_error` "unknown tool" | N/A |
| Cap | 51st call | `is_error` limit message; next round has no tools | N/A |
| Server fails to start | bad command | agent runs without it; record "Couldn't start …"; Claude told | N/A |
| No longer approved | approval removed after Pre-Flight | not started; server problem recorded | N/A |
| New tool on server | not in the approved list | not offered; noted | N/A |
| Question mid-loop | `@@question` after a tool call | pauses; servers stopped; answer restarts them and continues with full history | N/A |
| Stop mid-tool | Stop while a tool runs | call cancelled; servers stopped (group) | N/A |
| Restart while running | backend dies | on start, recorded process groups stopped; file cleared | stale or reused PID not killed |
| Secret echo | tool result contains a configured token | scrubbed before Claude, store and UI | N/A |
| Refusal | `stop_reason: refusal` | tools not run; handled as today | N/A |
| No servers | agent without MCP nodes | single call exactly as today, no `tools` key | N/A |

</frozen-after-approval>

## Code Map

- `backend/engine/agent_call.py`:
  - `call_agent` :646-795: the request :679-689 gains `tools`; the retry loop :714-733 becomes a per-round loop inside one coroutine.
  - `_stream_reply` :798-862: handle `content_block_start` for tool_use and `input_json_delta`; carry a token base across rounds; one `NodeMarkers` per call :231, with `end_block` at round boundaries.
  - Exceptions :318-430; `Reply`/`Turn`/`continuation_messages` :582-628 move to content blocks.
  - `SYSTEM_PROMPT` :89-96, docstring :6, `build_user_message` :569-572, `_approved_mcp` :476.
- `backend/engine/dispatch.py` `run_agent` :152-434:
  - pass the agent's approved servers into `call_agent`;
  - `turns`/`kept` :269-273, :420-422 hold blocks;
  - the tool call counter and `tool_calls` and server problems are kept with the agent and written with `absorb`/`paused` and on completion :362-376;
  - servers live inside `call_agent`'s coroutine, so each `asyncio.run` owns them;
  - Stop cancels the attached task, and cleanup must be shielded.
- `backend/dynamic_tools/`:
  - `discovery.open_session` :123-162: split the start timeout from the per-call timeout;
  - `stdio.py`: register and unregister process groups;
  - new `runtime.py`: resolve the agent's servers (`configured_servers` :374, `without_starting` :266), list schemas, build tools, call a tool with scrubbing and a timeout;
  - new `processes.py`: the `mcp-processes.json` registry and startup sweep, called from the gateway lifespan next to `recover_interrupted_runs`;
  - `scrub.scrub(text, secrets)` for tool text.
- `backend/engine/models.py` `RunAgentView` :131-187 gains `tool_calls` and `server_problems`. `mirror.py`: write as JSON like `entered_nodes`, read :515-542, `_kept_fields` :87, `import_run` :299. `saved_runs.py` `SavedAgent` :73-119 → `FORMAT_VERSION = 6`, with the markdown render :541 and secret_scan.
- Also update the "no tools" wording in `gateway/main.py` `create_run`, `preflight.py:25` ("Agents can't call tools yet" goes) and `discovery.py:16-17`; the frontend Pre-Flight note "Agents can't call tools yet." goes.
- Tests:
  - `tests/engine/conftest.py` `FakeAgentClient` :28-110: add tool_use replies and `stop_reason`; copy `messages` per call;
  - `tests/engine/test_stop.py` `FakeClaude` :52-202: add scripted tool_use events;
  - `test_engine.py:247,:291` and `test_question.py:152-186` change;
  - real servers from `tests/dynamic_tools/conftest.py` for start, stop, cleanup and process groups;
  - SENTINEL-style secret tests like `test_secrets_never_leave.py`.

## Tasks & Acceptance

**Execution:**
- [x] `dynamic_tools/runtime.py` + `processes.py` + `stdio.py` -- per-agent servers, tools, calls, registry and startup sweep.
- [x] `agent_call.py` -- the tool loop, markers and tokens across rounds, block history, prompt.
- [x] `dispatch.py`, `models.py`, `mirror.py`, `saved_runs.py`, `gateway/main.py` -- wiring, cap, records, saved format 6, sweep at startup.
- [x] Frontend -- drop "Agents can't call tools yet."; show recorded calls and server problems as plain text in the agent's result details.
- [x] Tests -- every matrix row against real FastMCP servers and the fake Claude; secret echo; the restart sweep (stale PID not killed); push and answer after a tool round.

**Acceptance Criteria:**
- Given an approved server, when the agent runs, then it calls the server's tools, gets results, and its record lists each call.
- Given an agent that pauses after using tools, when answered, then it continues with the full history and its servers restart.
- Given the backend restarts during a run, when it comes back, then no MCP server process from before is left running.

## Design Notes

Servers live inside the call's own event loop because MCP sessions can't outlive it, and the call already restarts after any pause. The tool runner isn't used: it can't keep our markers, Stop and live tokens working. Estimate changes for tool rounds are left out (deferred).

## Verification

**Commands:**
- `cd backend && uv run pytest -q` -- all pass (Redis up)
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build` -- clean
- `npm run test:e2e` (repo root, nothing on 3000/8000) -- all pass
