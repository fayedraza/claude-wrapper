# Epic 3 Context: Approve & Run a Task

<!-- Compiled from planning artifacts. Edit freely. Regenerate with compile-epic-context if planning docs change. -->

## Goal

Turn a planned run (Epic 2's DAG blueprint, context graphs, flight paths, cost estimates) into a live, controllable execution. The user approves or rejects each file/MCP access item per agent, then the run starts immediately and stays visible and steerable: live task list, live DAG canvas, live flight-path tracking, live expected-vs-actual telemetry, and full intervention (stop & undo, push-or-cancel on trouble, answer blocking questions, watch live reasoning, revoke access mid-run). Approval and execution are deliberately one epic so approving never dead-ends. This epic also builds the Pre-Flight checklist UI and the FastMCP process-spawning/lifecycle capability that Epic 4 (Dynamic Tool Synthesis) depends on.

## Stories

- Story 3.1: Approve Pre-Flight permissions and start a run
- Story 3.2: View the live task list
- Story 3.3: View the live DAG canvas
- Story 3.4: Track flight path live within an agent
- Story 3.5: View live token/time telemetry
- Story 3.6: Stop and undo an agent
- Story 3.7: Get notified of trouble, push or cancel
- Story 3.8: Answer a blocking question / watch live reasoning
- Story 3.9: Revoke a permission mid-run with immediate cutoff

## Requirements & Constraints

- **Pre-Flight:** checklist grouped per agent (orchestrator + each subagent), each file/MCP item approved or rejected independently; execution cannot start until every item has a decision. An agent whose resource is rejected still runs without it — its flight path uses only granted context nodes; no re-planning, no hard block.
- **Sequencing:** a dependent subagent never starts until its dependency completes; applies uniformly to new and existing repos.
- **Live views:** status, telemetry, and flight-path updates reach the UI with sub-second perceived latency (push, not polling). Flight path marks the "current" context node and keeps traversed nodes visually distinct from upcoming ones. Per-agent and overall expected-vs-actual totals are visible simultaneously.
- **Cost:** visibility only — no hard cap and no warn-before-exceed threshold. Live telemetry plus Stop & Undo are the only guardrails.
- **Stop & Undo:** must be available on any non-terminal agent at any time. Aborts the in-flight stream, terminates all processes that agent spawned, rolls back to the pre-interrupt checkpoint. Tokens from aborted work are tracked separately as cancelled tokens, never folded into actual totals and never dropped.
- **Trouble:** user is notified; push continues from current state with guidance (no full rollback); cancel is terminal and never resumes.
- **Questions:** the question badge appears only on agents currently blocked on input; a free-text answer resumes the agent with no terminal round-trip. Live reasoning is viewable for any executing agent whether or not a question is open.
- **Revoke mid-run:** revoking a shared grant cuts off every agent currently using it immediately (same abort/cleanup path as Stop), not just future requests; future runs respect the change.
- **Durability:** checkpoints survive a backend crash/restart without losing rollback ability. No orphaned processes after cancel, push-past, run end, or crash/restart.
- **Security boundary:** the approve/revoke flow is the entire v1 trust boundary; spawned processes get no OS-level sandboxing.

## Technical Decisions

- **Orchestrator-worker:** the main orchestrator ("control tower") alone owns dispatch and sequencing; subagents are independently checkpointed workers with no peer-to-peer coordination.
- **Declared dependencies only:** ordering comes from the blueprint's explicit dependency edges. The Engine never infers dependencies from runtime behavior.
- **Blueprint handoff:** the Engine ingests the `DagBlueprint`, validates `node_id` slug uniqueness itself, and performs the initial provisioning write. The Meta-Planner never writes checkpoint state. The node graph is closed after planning, so nothing creates nodes at runtime.
- **Unified `Node`:** one entity carries context fields and execution fields (`status`, `telemetry`, `live_stream`, checkpoint ref). The per-agent "execution node" shown in the UI is a computed rollup (aggregate status, summed tokens) and is never stored.
- **Status enum:** `waiting_input | executing | trouble | completed | cancelled | failed`. `trouble` is non-terminal; `completed`/`cancelled`/`failed` are terminal. Only the Engine writes `status`. A worker signals trouble by raising an interrupt and the orchestrator writes `status=trouble`. Workers may write their own `telemetry` and `live_stream.thinking`.
- **Event channels:** `trouble` arrives as an ordinary status update on the telemetry stream. The error envelope `{error_code, message, node_id|null}` is reserved for `failed`/terminal-adjacent conditions and shares the same WS/SSE channel, never a separate one.
- **Dispatch signaling:** a subagent's completion is signaled only by its durable `status=completed` checkpoint write. The dispatch loop reacts to checkpoint state, never to in-process events, and never releases a dependent before that write is confirmed.
- **Redis model:** LangGraph's native Redis checkpointer is the sole source of truth for replay/undo. On every write, live node fields are also mirrored to flat keys (shape like `node:<run_id>:<node_id>`). The Gateway streams from the mirror only and never deserializes checkpoint blobs. Use AOF with `appendfsync everysec`.
- **Process ownership is in-memory by design:** this is the one sanctioned exception to "no in-memory-only state." A process is only accessed by the agent that spawned it. On restart, treat every prior process as dead and never re-adopt PIDs. Re-verify in-flight work against its last checkpoint and re-spawn from there if needed.
- **`live_stream` fields:** `thinking`, `latest_message`, `requires_user_input`, `interrupt_state`.
- **Conventions:** `snake_case` JSON/Python, `PascalCase` models/types, human-readable `node_id` slugs, ISO 8601 UTC timestamps.

## UX & Interaction Patterns

- **Flow:** Task List (planned) → Pre-Flight checklist → **approve-and-run** → Live Run. In the Live Run, Task List and DAG Canvas are peer views of the same run and freely switchable. Settings and Permission Manager are global entry points reachable from any state; they are not steps in this flow.
- **Pre-Flight checklist row:** grouped under agent headers, an 8px-radius checkbox per item with accent selection, sensitive files flagged in the trouble color. Synthesized bridges get their own label, separate from pre-provided servers. Shown in a panel overlay.
- **Task-list row (live):** agent name, one-line action summary, status pill, and actions for view-graph, stop, and question badge. Live cards are solid with a status-tinted left rail; planned cards are dashed with no shadow. Terminal agents show "Finished — nothing to stop" instead of Stop. view-graph jumps to the canvas focused on that agent, as a peer-view switch.
- **DAG Canvas:** shows agent-level boxes only. Connector lines show dependency/dispatch order. **Never wire them to context-node or flight-path data** (that appears only in Epic 5's Replay). Each node shows context gained, files used, and MCP servers, with synthesized and pre-provided servers labeled distinctly. Live route lines use an animated dashed pulse.
- **Node-inspector-family drawer:** one right-docked slide-over shell over a dimmed backdrop, with two framings. `trouble` has an orange accent and Push / "Cancel this agent". `waiting_input` has an amber accent, a question card, a free-text field, and Send, with no cancel action (only a neutral Stop). Both framings always show a telemetry stat row (time elapsed, tokens used) and the live thinking trace. Closing returns the user to wherever they were. Drawers stack only one level deep.
- **Status styling:** use only the six status colors. `waiting_input` is a normal pause styled amber, never trouble orange. Status is never conveyed by color alone; always pair it with a text label (e.g. "trouble — needs a decision", "waiting on your input").
- **Stop vs cancel:** Stop targets any in-flight agent generically and rolls back. Cancel is the explicit terminal decision for an agent in trouble.
- **Global:** follow the light/dark "Flight Tracker" theme. Use monospace only for literal paths and filenames, never for agent names. Every control must be keyboard-operable with visible `:focus-visible`. Keep copy plain and factual: no hype, no exclamation points. Motion should be understated; exact timing is undecided, so do not invent values. The mid-run revoke screen has no mock; reuse the checklist-row pattern.

## Cross-Story Dependencies

- 3.1 consumes Epic 2's blueprint, context graphs, flight paths, and estimates, and is the entry point for every later story in this epic.
- 3.2–3.5 all depend on the live status/telemetry stream (Redis mirror → Gateway WS/SSE) that 3.1's run start establishes. 3.4 is reached from 3.2's view-graph action or 3.3's canvas. 3.5's "expected" values come from Epic 2's cost estimate.
- 3.6's abort/cleanup/rollback path is reused by 3.7 (cancel) and 3.9 (revoke cutoff).
- 3.7 and 3.8 share the node-inspector drawer shell; build it once.
- 3.9 extends Epic 1's Story 1.4 (revoking a grant no agent is using) with live-agent cutoff.
- Epic 4 depends on this epic's Pre-Flight checklist (for synthesized-bridge approval) and on its FastMCP process-spawning/lifecycle code (for MCP Inspector debugging). Epic 5's cancelled-token accounting needs real data from 3.6.
