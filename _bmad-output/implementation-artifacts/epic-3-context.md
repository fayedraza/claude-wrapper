# Epic 3 Context: Approve & Run a Task

<!-- Compiled from planning artifacts. Edit freely. Regenerate with compile-epic-context if planning docs change. -->

## Goal

Turn a planned run (Epic 2's DAG blueprint, context graphs, flight paths and cost estimates) into a live run the user can control. The user approves or rejects each file/MCP access item per agent, and the run starts right away. While it runs, the user sees a live task list, a live DAG canvas, live flight-path tracking and live expected-vs-actual telemetry, and can step in at any point: stop and undo, push or cancel on trouble, answer blocking questions, watch live reasoning, or revoke access mid-run. Approval and execution are one epic so approving never dead-ends. Runs also outlive the tab, the process and the machine: past runs can be reopened and resumed, and saved as readable files in the project to share through Git. This epic also builds the Pre-Flight checklist UI and the FastMCP process-spawning/lifecycle code that Epic 4 (Dynamic Tool Synthesis) depends on.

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
- Story 3.10: Reopen and resume a run
- Story 3.11: Save a run as files I can find and share

## Requirements & Constraints

- **Pre-Flight:** the checklist is grouped per agent (orchestrator plus each subagent), and each file/MCP item is approved or rejected on its own. Execution cannot start until every item has a decision. An agent with a rejected resource still runs without it, using only its granted context nodes. There is no re-planning and no hard block.
- **Sequencing:** a dependent subagent never starts until its dependency completes. This applies the same way to new and existing repos.
- **Live views:** status, telemetry and flight-path updates are pushed to the UI (no polling) with sub-second perceived latency. The flight path marks the current context node and keeps traversed nodes visually distinct from upcoming ones. Per-agent and overall expected-vs-actual totals are visible at the same time.
- **Cost:** visibility only. There is no hard cap and no warn-before-exceed threshold. Live telemetry and Stop & Undo are the only guardrails.
- **Stop & Undo:** available on any non-terminal agent at any time. It aborts the in-flight stream, terminates every process that agent spawned, and rolls back to the pre-interrupt checkpoint. Tokens from aborted work are tracked separately as cancelled tokens. They are never folded into actual totals and never dropped.
- **Trouble:** the user is notified. Push continues from the current state with guidance (no full rollback). Cancel is terminal, and a cancelled agent never resumes.
- **Questions:** the question badge appears only on agents currently blocked on input. A free-text answer resumes the agent with no terminal round-trip. Live reasoning can be viewed for any executing agent, whether or not it has an open question.
- **Revoke mid-run:** revoking a shared grant immediately cuts off every agent currently using it, through the same abort/cleanup path as Stop. It does not only block future requests. Future runs also respect the change.
- **Durability:** checkpoints survive a backend crash or restart without losing rollback ability. No process is left orphaned after cancel, push-past, run end or crash/restart.
- **Security boundary:** the approve/revoke flow is the entire v1 trust boundary. Spawned processes get no OS-level sandboxing.
- **Reopen & resume:** runs are kept for good and listed newest first with task, date, status and finished-agent count. Reopening shows the same task list, including after a refresh. Resuming reuses finished agents' results with no new Claude call. Every other agent runs in dependency order, and an agent cut off partway starts over. File/MCP access is approved again through Pre-Flight before any Claude call is made. Results based on project files that have changed since are flagged, and the user can choose to rerun those agents. Concurrent resumes, or resuming a run still in progress, never run an agent twice.
- **Saved runs:** saving writes to `claude-wrapper-output/` at the project root: an `index.md`, plus a date-and-task-named run folder containing `run.md`, one Markdown file per agent, and a versioned `run.json`. The Markdown files are readable without the app. Saving again updates the same folder, and same-name/same-date runs never overwrite each other. The user previews what will be written before saving, and likely secrets are flagged. The app never commits or pushes. Saved runs appear in the run list whether or not Redis has a copy.
- **Untrusted saved runs:** `run.json` is validated against a schema and never executed. It contains no LangGraph checkpoint data and carries no approvals. Resuming someone else's run uses the current user's own Pre-Flight approval and configured model. An invalid or newer-version file is refused with a clear message and does not hide the other runs.

## Technical Decisions

- **Orchestrator-worker:** the main orchestrator ("control tower") alone owns dispatch and sequencing. Subagents are independently checkpointed workers and never coordinate with each other directly.
- **Declared dependencies only:** ordering comes from the blueprint's explicit dependency edges. Dependencies are never inferred from runtime behavior.
- **Blueprint handoff:** the Engine ingests the `DagBlueprint`, validates `node_id` slug uniqueness itself, and does the initial provisioning write. The Meta-Planner never writes checkpoint state. The node graph is closed after planning, so nothing creates nodes at runtime.
- **Unified `Node`:** a single entity carries both context fields and execution fields (`status`, `telemetry`, `live_stream`, checkpoint ref). The per-agent "execution node" is a computed rollup (aggregate status, summed tokens) and is never stored.
- **Status enum:** `waiting_input | executing | trouble | completed | cancelled | failed`. `trouble` is non-terminal, and `completed`/`cancelled`/`failed` are terminal. Only the Engine writes `status`. A worker signals trouble by raising an interrupt, and the orchestrator then writes `status=trouble`. Workers may write their own `telemetry` and `live_stream.thinking`.
- **Event channels:** `trouble` arrives as an ordinary status update on the telemetry stream. The error envelope `{error_code, message, node_id|null}` is reserved for `failed`/terminal-adjacent conditions and travels on the same WS/SSE channel.
- **Dispatch signaling:** a subagent's completion is signaled only by its durable `status=completed` checkpoint write. Dispatch reacts to checkpoint state, never to in-process events.
- **Redis model:** LangGraph's native Redis checkpointer is the sole source of truth for replay/undo. Live node fields are also mirrored on every write to flat keys (shape like `node:<run_id>:<node_id>`). The Gateway streams from the mirror only and never deserializes checkpoint blobs. Redis runs with AOF and `appendfsync everysec`.
- **Saved runs are snapshots, not a second store:** while a run is active, Redis is the only place its state is read or written. A saved run is exported from the mirror in this app's own versioned schema, never as LangGraph checkpoint data. Resuming always provisions a new run in Redis with finished agents' results pre-filled, after a fresh Pre-Flight approval.
- **Process ownership is in-memory by design:** this is the one sanctioned exception to "no in-memory-only state." On restart, every prior process is treated as dead and PIDs are never re-adopted. In-flight work is re-verified against its last checkpoint and re-spawned from there.
- **`live_stream` fields:** `thinking`, `latest_message`, `requires_user_input`, `interrupt_state`.
- **Conventions:** `snake_case` JSON/Python, `PascalCase` models/types, human-readable `node_id` slugs, ISO 8601 UTC timestamps.

## UX & Interaction Patterns

- **Flow:** Task List (planned) → Pre-Flight checklist → approve-and-run → Live Run, where Task List and DAG Canvas are peer views of the same run and can be switched freely. Settings and Permission Manager are global entry points, not steps in this flow.
- **Pre-Flight checklist row:** items sit under agent headers, each with an 8px-radius checkbox in the accent color. Sensitive files are flagged in the trouble color, and synthesized bridges are labeled separately from pre-provided servers. The checklist appears as a panel overlay.
- **Task-list row (live):** shows agent name, a one-line action summary, a status pill, and view-graph / stop / question-badge actions. Live cards are solid with a status-tinted left rail. Planned cards are dashed with no shadow. Terminal agents show "Finished — nothing to stop" in place of Stop.
- **DAG Canvas:** shows agent-level boxes only. Connector lines show dependency/dispatch order and are **never wired to context-node or flight-path data** (that data appears only in Epic 5's Replay). Each box shows context gained, files used and MCP servers, with synthesized servers labeled. Live route lines use an animated dashed pulse.
- **Node-inspector-family drawer:** a single right-docked slide-over over a dimmed backdrop, with two framings. The `trouble` framing has an orange accent with Push and "Cancel this agent". The `waiting_input` framing has an amber accent, a question card, a free-text field and Send, with no cancel action (only a neutral Stop). Both always show a telemetry stat row (time elapsed, tokens used) and the live thinking trace. Closing returns the user to where they were. Drawers stack only one level deep.
- **Status styling:** only the six status colors are used. `waiting_input` is amber, never trouble orange. Status always has a text label as well as a color.
- **Stop vs cancel:** Stop targets any in-flight agent and rolls it back. Cancel is the explicit terminal decision for an agent in trouble.
- **Global:** the light/dark "Flight Tracker" theme applies. Monospace is only for literal paths and filenames, never agent names. All controls are keyboard-operable with visible `:focus-visible`. Copy is plain and factual, with no hype and no exclamation points. Motion is understated, but exact timing is undecided, so do not invent values. There are no mocks for the mid-run revoke screen, the run list, resume or save. Reuse the existing checklist-row, task-list-row and drawer patterns for them.

## Cross-Story Dependencies

- 3.1 consumes Epic 2's blueprint, context graphs, flight paths and estimates, and every later story here starts from it.
- 3.2–3.5 depend on the live status/telemetry stream (Redis mirror → Gateway WS/SSE) that starts with the run in 3.1. 3.4 is reached from 3.2's view-graph action or from 3.3's canvas. 3.5's "expected" values come from Epic 2's cost estimate.
- 3.6's abort/cleanup/rollback path is reused by 3.7 (cancel) and 3.9 (revoke cutoff).
- 3.7 and 3.8 share the node-inspector drawer shell. Build it once.
- 3.9 extends Epic 1's Story 1.4 (revoking a grant no agent is using) with live-agent cutoff.
- 3.10 needs only 3.1, 3.2 and 3.6. It reuses 3.1's Pre-Flight for resume approval and 3.2's task list for reopened runs. 3.11 builds on 3.10: saved runs open and resume through the same path.
- Epic 4 depends on this epic's Pre-Flight checklist (for synthesized-bridge approval) and on its FastMCP process-spawning/lifecycle code (for MCP Inspector debugging). Epic 5's cancelled-token accounting needs real data from 3.6.
