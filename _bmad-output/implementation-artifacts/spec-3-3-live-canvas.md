---
title: 'Story 3.3: Live canvas, and a task type for every agent'
type: 'feature'
created: '2026-12-15'
status: 'done'
review_loop_iteration: 0
context: ['{project-root}/_bmad-output/implementation-artifacts/epic-3-context.md']
baseline_commit: 'e24eace705a93478b3c268b0405dab6c1e25f26d'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** The list doesn't show how agents feed into each other or where a run is held up. Agents have no stated kind of work, and the planner isn't told that an agent only receives results from the agents it depends on, so some guess at work they never saw.

**Approach:** A List / Canvas switch on the run. The canvas draws each agent as a card, joined by arrows in dispatch order, updating live from the same stream as the list. The planner gives every agent a task type and links it to every agent whose result it needs.

## Boundaries & Constraints

**Always:**
- Arrows show only `depends_on`: who must finish before whom. Never context or flight-path data.
- List and canvas show the same run from one connection. Switching keeps the run, and the choice survives a refresh.
- Each card shows the agent's name, task type, status in words, and tokens. Selecting one opens its details: task, files used, MCP servers, result, and Stop while it is unfinished.
- MCP servers are labelled as ones the plan named; generated ones get their own label once they exist (Epic 4).
- The arrow into a working agent is animated, unless the user prefers reduced motion. Colour is never the only sign of status.
- "View graph" in the list opens the canvas on that agent.
- Everything on the canvas can be reached and used by keyboard, and the list remains the full alternative for screen readers.
- Task types: coordinate, research, plan, build, test, review, document. An agent's type is shown in the plan, the list and the canvas, and given to the agent itself.
- Runs, plans and saved files without types still work and show none.

**Ask First:** Any other dependency than `@xyflow/react` 12.11.x (approved 2026-12-15).

**Never:** Editing the plan on the canvas, moving cards permanently, progress inside an agent (3.4), live token counts (3.5), changing a plan's links in code.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Open the canvas | any run | all agents fit on screen, each after the ones it depends on | N/A |
| Agent changes status | live run | card and arrows change in under 1 s; view doesn't jump | N/A |
| One agent | no links | a single card | N/A |
| Many agents | 20 agents, several levels | no overlapping cards; can zoom and move | N/A |
| No dependencies | several independent agents | side by side, no arrows | N/A |
| Refresh on the canvas | `?run=…&view=canvas` | canvas again, same run | unknown view shows the list |
| View graph from the list | one agent | canvas, that agent selected and in view | N/A |
| Narrow window | phone width | canvas usable; details below it | N/A |
| Reduced motion | system setting | no animation | N/A |
| Connection drops | live run | same notice as the list; last state stays | N/A |
| Planner gives no valid type | unknown type | plan refused, as for other invalid plans | 502, existing message |
| Older run or saved file | no type | shown without one; opens and resumes | N/A |
| Saved by this version | opened in an older app | "saved by a newer version" | N/A |

</frozen-after-approval>

## Code Map

- `backend/brain/meta_planner/models.py` `AgentSpec`, `decompose.py` `SYSTEM_PROMPT` -- task type; the rule that results arrive only through `depends_on`.
- `backend/engine/agent_call.py` `build_user_message` -- tell the agent its type.
- `backend/engine/mirror.py`, `models.py` -- type in the stored agent list and `RunAgentView`.
- `backend/engine/saved_runs.py` -- `FORMAT_VERSION` 2; keep reading 1.
- `frontend/components/run/RunStatusList.tsx` -- owns the stream; split the connection from the list so both views share it. `StatusChip.tsx` has the colours.
- `frontend/app/page.tsx` -- `?run=`; the page is narrow, and the canvas needs the full width.
- `frontend/components/task-list/{ProposedAgentList,AgentContextGraph}.tsx` -- type in the plan; context details to reuse.
- `mockups/key-dag-canvas.html` -- card look, dotted background, legend, dashed active route.

## Tasks & Acceptance

**Execution:**
- [x] Backend -- task type through plan, run, saved files and agent prompt; planner instructions.
- [x] `frontend/package.json` -- add `@xyflow/react` 12.11.x.
- [x] `frontend/components/canvas/` (new) -- layout by dependency level, cards, arrows, legend, details.
- [x] `frontend/components/run/`, `app/page.tsx` -- shared run connection, List / Canvas switch, address, width.
- [x] Tests -- every matrix row; layout without overlaps; keyboard use; older runs and saved files.

**Acceptance Criteria:**
- Given a live run, when an agent starts or finishes, then its card and arrows change in under a second in the open canvas.
- Given the same task planned again, when the plan has an agent that tests or reviews work, then it depends on every agent whose work it covers. (Confirmed by a real planning call.)

## Verification

- `cd backend && uv run pytest -q` with Redis running -- all pass
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build` -- clean
- `npm run test:e2e` with the dev app stopped -- all pass

## Suggested Review Order

**Planning**

- What the planner is told about task types and how results are passed on.
  [`decompose.py:71`](../../backend/brain/meta_planner/decompose.py#L71)

- New plans must give every agent a type; older ones may lack it.
  [`models.py:223`](../../backend/brain/meta_planner/models.py#L223)

**Canvas**

- Rows by dependency, with a lane for every arrow that skips a row.
  [`layout.ts:64`](../../frontend/components/canvas/layout.ts#L64)

- Cards, arrows, selection, and fitting the view.
  [`RunCanvas.tsx:126`](../../frontend/components/canvas/RunCanvas.tsx#L126)

**Run page**

- One live connection, shared by the list and the canvas.
  [`useRun.ts:13`](../../frontend/components/run/useRun.ts#L13)

- The List / Canvas switch and the details of a selected agent.
  [`RunStatusList.tsx:319`](../../frontend/components/run/RunStatusList.tsx#L319)

**Tests**

- The rules every layout must keep, on large and tangled runs.
  [`canvas.spec.ts:23`](../../tests/e2e/canvas.spec.ts#L23)
