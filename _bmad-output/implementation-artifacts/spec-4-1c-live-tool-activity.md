---
title: 'Story 4.1c: Live tool activity in the task list and canvas'
type: 'feature'
created: '2026-12-21'
status: 'done'
review_loop_iteration: 0
baseline_commit: '06ae4faf25e5fea18dd094019f675a46e276c01d'
context: ['{project-root}/_bmad-output/implementation-artifacts/epic-4-context.md', '{project-root}/_bmad-output/implementation-artifacts/spec-4-1b-agents-call-tools.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Agents now call MCP tools (4.1b), but the developer only sees them after opening an agent's details, and only once each call has finished. The canvas doesn't show which servers an agent is using (FR-13's "servers in use", moved here from Story 3.3).

**Approach:**
- Record calls in progress as well as finished ones.
- On each task-list row, show what the agent is calling right now and how many calls it has made.
- On each canvas card, show the MCP servers the agent is using, labelled existing or custom in text.

The details view keeps the full list from 4.1b.

## Boundaries & Constraints

**Always:**
- **Calls in progress:** each agent gets `active_tool_calls` (server, tool, can_make_changes, started_at). A call is added when it starts and removed when it ends, whether it ran, was refused, cancelled or timed out. The list is written to the mirror as it changes, so the live stream carries it. It is cleared when the agent pauses, ends or is stopped, and never saved in run files.
- **Servers in use:** for each agent, its approved servers (nodes with `mcp_server`) that started for its current or last call, i.e. not in `server_problems` as unable to start. Each is labelled with its origin in text: "existing" today ("custom" arrives with Story 4.4).
- **Task-list row** (visible without opening details), with the status in text, not colour alone:
  - while a call runs: "Calling <server> › <tool>…" with its elapsed time, plus "can make changes" when flagged; if several calls run, the first one and "+N more";
  - once any calls exist: a count, "3 tool calls" (refused calls are counted separately as "1 refused");
  - when it has server problems: "1 server problem" (details hold the full text).
- **Canvas card:** one line, truncated with a title tooltip: "MCP: github (existing), db (existing)". While a call runs, "calling github" is added in text. The card's size doesn't change.
- **Accessibility:** none of these are announced on every change; the row's existing live region announces nothing extra. The text is readable by screen readers on the row and card.
- **Finished runs:** no "Calling…" line. Counts and servers in use stay.

**Ask First:** Changing the card size or the canvas layout. Announcing tool calls to screen readers.

**Never:**
- Showing tool inputs or results on the row or card (details only).
- Saving `active_tool_calls`.
- Animations beyond the existing ones.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Call running | `github__search_issues` in progress | row "Calling github › search_issues… 3s"; card "calling github" | N/A |
| Two calls running | 2 in progress | row first one plus "+1 more" | N/A |
| Change-making tool | `create_issue` running | row adds "can make changes" | N/A |
| Call ends | ran | "Calling…" gone; count +1 | N/A |
| Refused call | unknown tool | no "Calling…"; "1 refused" | N/A |
| Stop mid-call | Stop | active list cleared; cancelled call counted | N/A |
| Paused | question asked | no "Calling…"; counts stay | N/A |
| Server failed to start | problem recorded | not in "MCP:" list; row "1 server problem" | N/A |
| No servers | plain agent | no MCP line, no counts | N/A |
| Finished run reopened | completed | counts and "MCP:" shown, no "Calling…" | N/A |
| Saved run | format 6 | no `active_tool_calls` in files | N/A |

</frozen-after-approval>

## Code Map

- `backend/dynamic_tools/runtime.py`: `ToolBox._one` / `ToolActivity` add and remove the active calls; `_changed` fires `on_change`.
- `backend/engine/dispatch.py` :177-179 (`tool_fields`): also write `active_tool_calls`; clear it in pause, end and stop writes.
- `backend/engine/models.py` `RunAgentView` (after `ToolCallRecord` :139): `active_tool_calls: list[ActiveToolCall]`.
- `backend/engine/mirror.py`: read and write it as JSON like `tool_calls`; not in `_kept_fields` or `import_run`.
- `backend/engine/saved_runs.py`: `SavedAgent` must not gain it.
- Frontend:
  - `lib/runs-api.ts` types;
  - `components/run/RunStatusList.tsx`: `RunAgentRow` :190 (summary area, next to the status chip), reusing `useNow` from `telemetry.ts` for elapsed time;
  - `components/canvas/RunCanvas.tsx` `AgentCard` :49-97 (one truncated line above the status row); servers in use from `agent.nodes` (`mcp_server`) minus `server_problems`.
- Tests:
  - backend: active calls appear during a slow tool and clear on end, Stop and pause, using the `slow` tool from `tests/engine/tool_servers.py`;
  - e2e: `tests/e2e/run.spec.ts` (row lines), `canvas.spec.ts` (MCP line), stub views in `tests/support/live-run.ts`.

## Tasks & Acceptance

**Execution:**
- [x] Backend -- `active_tool_calls` recorded, streamed, cleared and never saved.
- [x] `RunStatusList.tsx` -- the live "Calling…" line, counts and the problem count.
- [x] `RunCanvas.tsx` -- the "MCP: …" line and "calling …".
- [x] Tests -- every matrix row (backend and e2e).

**Acceptance Criteria:**
- Given an agent calling a tool, when I look at the task list, then its row says which server and tool it's calling, live, without opening details.
- Given an agent with approved servers, when I look at the canvas, then its card lists the servers it's using, each labelled existing.

## Verification

**Commands:**
- `cd backend && uv run pytest -q` -- all pass (Redis up)
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build` -- clean
- `npm run test:e2e` (repo root, nothing on 3000/8000) -- all pass
