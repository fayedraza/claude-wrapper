---
title: 'Story 3.4b: Drawn context graph per agent, with a plane on its flight path'
type: 'feature'
created: '2026-12-18'
status: 'done'
review_loop_iteration: 0
baseline_commit: '421f24ac26ee34434213cf37359c544d7ddddc2b'
context: ['{project-root}/_bmad-output/implementation-artifacts/epic-3-context.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** An agent's context graph is a list of cards, so you can't see how its MCP servers, Claude context, files and docs connect or the route it takes through them. "View graph" opens the whole-run canvas instead of the agent's own graph, and leaving the canvas is easy to miss.

**Approach:** Draw each agent's context graph: its nodes, their links, and its flight path as a numbered route, with a small plane on the node it's working from that flies to the next one as the agent reports it. "View graph" opens that agent's graph in a panel that's easy to close. The list stays home base; every graph view has an obvious way back.

## Boundaries & Constraints

**Always:**
- One drawn graph per agent (orchestrator included), wherever its context graph is shown: plan screen, run details, and the View graph panel.
- Each node shows its topic and source in words (MCP server, Claude context, codebase file, local docs). Lines between neighbours are plain; the flight path is a numbered route on top.
- Live (from Story 3.4): passed route segments solid, the rest of the planned route dashed; current, passed, stopped, not reported and off-plan shown in words on the node, never by colour or the plane alone.
- The plane: on the current node; flies along the route to the next reported node; lands on the last node when the agent completes; stays where it was, "Stopped here", if stopped or failed. No plane on the plan screen, for agents that never started, or for runs from before Story 3.4.
- Reduced motion: no flying or pulsing; the plane moves straight to its node.
- View graph opens a panel with that agent's graph and a visible Close button; Escape also closes it. Closing returns to the list where you were, with focus on that agent's View graph button. The run's List / Canvas setting is unchanged by it.
- The run canvas gets a visible "Back to list" control beside it.
- The card list stays available as the full keyboard and screen-reader alternative to every drawn graph.
- The run canvas (Story 3.3) still shows only agents, never context nodes.
- Style from the replay mock (`key-flight-path-full.html`) so Story 5.2 can reuse the graph.

**Ask First:** Any new dependency (`@xyflow/react` is already in).

**Never:** Editing the graph or flight path; dragging nodes to keep a layout; per-node tokens or times (3.5, 5.2); putting the panel in the page address.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Plan screen | planned agent | its nodes, links and numbered route; no plane | N/A |
| Agent reports next node | live run, graph open | plane flies there; segment turns solid; under 1 s; view doesn't jump | N/A |
| Off-plan or out of order | node not next on plan | plane flies there; node marked off-plan | N/A |
| Completed | all reported | plane landed on last node; route solid | N/A |
| Stopped or failed | mid-path | plane stays; "Stopped here" | N/A |
| Never reported / never started / pre-3.4 run | no record | graph with planned route only; no plane | N/A |
| No context nodes | empty | "No context nodes for this agent." | N/A |
| Many nodes | 20 nodes, several off-path | no overlapping nodes; zoom and move | N/A |
| View graph, then close | list mode | panel opens on that agent; Close or Escape returns to the list, focus on its button | N/A |
| Run canvas | canvas mode | "Back to list" returns to the list | N/A |
| Reduced motion | system setting | no animation; plane placed directly | N/A |
| Narrow window | phone width | graph and panel usable; Close reachable | N/A |

</frozen-after-approval>

## Code Map

- `frontend/components/task-list/AgentContextGraph.tsx` -- today cards only. `traversal()` :70-95 (states, current, sequence) stays the single source of node states; keep the cards and their testids (`context-node`, `data-node-id`, `node-state`, `node-off-path`, `flight-progress`, `flight-announcement`, `aria-current`) as the list alternative.
- `frontend/components/canvas/RunCanvas.tsx` -- xyflow patterns to reuse: custom node with hidden `Handle`s, `NODE_TYPES`/`EDGE_TYPES` module constants, a11y (`ariaLabel`, `ariaLabelConfig`, null key codes, not draggable), `FIT`, ResizeObserver refit, touch pan, `<Background gap={22}>`. `layout.ts` `routePath` reusable; `layoutAgents` is for agent DAGs, not undirected neighbours -- new pure layout for context graphs (route in order, off-path nodes beside their first neighbour, deduped neighbour edges).
- `frontend/components/run/RunStatusList.tsx` -- `next/dynamic` lazy import at :25 (do the same so xyflow stays out of the main bundle); `RunAgentRow` :154, View graph :224-233 and its handler :506 (open the panel instead of switching to canvas); canvas mode :517-530 (add Back to list; selected agent details).
- `frontend/components/task-list/ProposedAgentList.tsx:160` -- plan screen usage (`nodes`, `flightPath`).
- `frontend/app/globals.css` -- `.run-canvas` vars :27-62 and reduced-motion :64; add a scoped class for the context graph. Colours in `tailwind.config.ts:23-44` with `dark:` variants. No icon library: the plane is an inline SVG, `aria-hidden`.
- Replay mock tokens: node 192px, radius 14, border #EFE7DA; sequence badge 20px dark circle top-left; route solid accent 2.5-3px; off-route/upcoming #9B9BAA dashed `6 6`.
- Tests: `tests/e2e/canvas.spec.ts` counts `.react-flow__edge`/`.react-flow__node`/`.react-flow` page-wide (:90-105, :163, :202, :214) -- scope them to the run canvas group. `flight-path.spec.ts` uses unscoped `getByText` (e.g. :114) and the first `aria-hidden` in a card (:186) -- keep those meaningful. Never give drawn nodes `data-node-id`.

## Tasks & Acceptance

**Execution:**
- [x] `frontend/components/context-graph/` (new) -- layout, drawn graph, node, route edges, plane -- the graph itself, lazy-loaded.
- [x] `frontend/components/task-list/AgentContextGraph.tsx` -- drawn graph first, cards as the list alternative.
- [x] `frontend/components/run/RunStatusList.tsx` -- View graph opens the agent's graph panel; Back to list on the run canvas.
- [x] `frontend/app/globals.css` -- context-graph styles and reduced motion.
- [x] Tests -- every matrix row; layout without overlaps; panel focus and Escape; scope existing canvas tests.

**Acceptance Criteria:**
- Given a live run with an agent's graph open, when the agent reports a node, then the plane is on that node and the route behind it solid within a second, without the view jumping.
- Given any graph view, when the user wants the list back, then one visible control (or Escape in the panel) returns them to it.

## Design Notes

Layout: flight-path nodes in planned order along one line (left to right, wrapping on narrow widths); off-path nodes in a row beside their first neighbour on the path, or at the end if none. Off-plan entries draw a dashed detour from the previous entered node.

The plane follows the route segment from the previous node to the new one (SVG `animateMotion` or CSS `offset-path` on the edge's path); once it arrives, it's placed on the node. Only the latest move animates: a burst of reports never queues flights.

## Verification

**Commands:**
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build` -- clean
- `npm run test:e2e` -- all pass
- `cd backend && uv run pytest -q` -- unchanged, all pass

## Suggested Review Order

**Drawing one agent's context**

- Pure layout: planned route in order, off-path nodes under their first neighbour, no overlaps.
  [`layout.ts:45`](../../frontend/components/context-graph/layout.ts#L45)

- The drawn graph: nodes in words, route solid behind and dashed ahead, viewport kept once moved.
  [`ContextGraph.tsx:187`](../../frontend/components/context-graph/ContextGraph.tsx#L187)

- Node states still come from one place; out-of-order worked out here and passed to the drawing.
  [`AgentContextGraph.tsx:156`](../../frontend/components/task-list/AgentContextGraph.tsx#L156)

**The plane**

- Inline SVG, hidden from screen readers; words on the node carry the meaning.
  [`ContextGraph.tsx:74`](../../frontend/components/context-graph/ContextGraph.tsx#L74)

- Flight along the route, reduced motion, inline touch scrolling.
  [`globals.css:73`](../../frontend/app/globals.css#L73)

**Easy in, easy out**

- View graph panel: portalled, background inert and unscrollable, Close / Escape / backdrop.
  [`AgentGraphPanel.tsx:29`](../../frontend/components/run/AgentGraphPanel.tsx#L29)

- Panel wiring and focus return; Back to list on the run canvas.
  [`RunStatusList.tsx:351`](../../frontend/components/run/RunStatusList.tsx#L351)

**Tests**

- Layout rules, live flight, panel, touch.
  [`context-graph.spec.ts:72`](../../tests/e2e/context-graph.spec.ts#L72)
