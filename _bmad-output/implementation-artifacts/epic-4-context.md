# Epic 4 Context: MCP Tools: Use, Find, Build

<!-- Compiled from planning artifacts. Edit freely. Regenerate with compile-epic-context if planning docs change. -->

## Goal

Let agents actually call MCP tools during a run. Today each agent is a read-only Claude call with no tools, and planning invents "hypothetical" MCP items. This epic changes that. Planning uses servers that already exist: first the developer's own Claude Code servers, then, if the developer turns it on, the public MCP Registry. When no existing server supports what a step needs, it builds a custom one with FastMCP. Every server, existing or custom, goes through the same Pre-Flight approval and is labeled as one or the other. Agents call the tools of the servers approved for them, and revoking access mid-run cuts off every agent using it. Trust comes from transparency: no server, including one the system built itself, gets a lighter approval path.

## Stories

- Story 4.1: Agents use the MCP servers I approve
- Story 4.2: Revoke a permission mid-run with immediate cutoff
- Story 4.3: Find a public MCP server for a missing capability
- Story 4.4: Build a custom MCP server with FastMCP
- Story 4.5: Approve a synthesized bridge through Pre-Flight
- Story 4.6: Debug a synthesized bridge before it runs

## Requirements & Constraints

- **No invented servers:** the Meta-Planner gets the real list of configured servers (the project's `.mcp.json` plus the user's user and local Claude Code configuration) and proposes only servers on it.
- **Tool use:** an agent can call any tool of a server approved for it in Pre-Flight. Only that agent can call it, and a rejected server is never reachable. Each tool call is shown live and recorded with its outcome. The number of tool calls per agent is limited.
- **"Can make changes":** agents are no longer strictly read-only (decided 2026-12-20). Tools not declared read-only are flagged "can make changes" in Pre-Flight before approval.
- **Credentials:** credentials from the user's configuration are never sent to Claude, logged, or shown in the UI.
- **Server failure:** a server that fails to start is reported on its agent, and that agent continues without it.
- **Mid-run revoke:** revoking a grant immediately cuts off every agent using it, not just one instance of the grant. It uses the same abort and cleanup path as Stop & Undo, including stopping the agents' server processes. Revoking an approved public or custom server works the same way.
- **Registry search:** off by default and turned on in Settings. Only short capability keywords are sent, never intent text, file names or code. The latest version of each match is offered. An approved match is connected or installed at the exact version shown, for this run only. Keeping it is a separate action that adds it to the user's configuration. A server with missing credentials can't be approved until the user provides them. If the registry is unreachable, planning continues without it and says so.
- **Custom servers:** built with FastMCP during planning, before Pre-Flight is shown, when no existing server supports what a step needs. That includes when a server exists but is missing a needed tool or behavior. When an existing server falls short, Pre-Flight says why it was passed over, next to the custom one, so the user can choose either. To the agent, a custom server works exactly like an existing one.
- **Debugging:** any synthesized bridge can be tested with the MCP Inspector (`uv run mcp dev server.py` / `fastmcp dev server.py`) before its first use and before it is offered for approval.
- **Rejected items:** the agent proceeds without that server. There is no re-planning and no hard block.
- **Process cleanup (owned by this epic):** server processes start with their agent and are terminated when it finishes, fails, is cancelled, or is pushed past. None are left after the run ends or after a backend crash and restart.
- **Security boundary:** approving a server runs its code with the user's own permissions and no OS-level sandbox. Pre-Flight approve/revoke is the entire trust boundary.

## Technical Decisions

- **One source order and one client:** servers come from the user's configuration, then the registry (if enabled), then FastMCP. All three produce the same server record with `origin: existing | custom`. All servers are called through one client in `backend/dynamic_tools/`, so Pre-Flight, the live canvas, Stop & Undo and revoke handle every kind the same way. Story 4.1 builds this client and the process lifecycle, and 4.2–4.6 reuse them.
- **Process lifetime and environment:** a server runs only between its agent's start and its end. Its environment contains only what that server is configured with, never the backend's own environment or another server's credentials. Process-to-agent ownership is tracked in memory only, by design. On restart every earlier process is treated as dead and nothing is re-adopted. In-flight work is re-checked against its last durable checkpoint and re-spawned from there if still needed.
- **Process isolation:** a process is used only by the agent that spawned it. No sandboxing beyond that.
- **Closed node graph:** nothing creates a Node at runtime. A server, including a synthesized bridge, attaches to an existing node's tool list.
- **Engine is the sole `status` writer:** workers signal trouble or questions through interrupts. Tool activity must follow the same single-writer rule and reach the UI over the existing telemetry stream, which reads from the Redis mirror.
- **Tool loop:** the agent call becomes a tool-use loop inside the existing agent execution. This lifts the "no tools / no MCP calls" rules from the Story 3.1b, 3.7 and 3.8 specs. Pre-Flight, the engine, Stop & Undo, trouble and questions are reused as they are.
- **Stack:** FastMCP (Python) 3.4.x, `>=3.4.5`. It is already pinned but not imported yet. `backend/dynamic_tools/` is empty today.
- **Conventions:** `snake_case` JSON and Python names, `PascalCase` models and types, ISO 8601 UTC timestamps. Errors use the single `{error_code, message, node_id}` envelope on the telemetry channel.

## UX & Interaction Patterns

- **Pre-Flight MCP row:** grouped per agent and checkable on its own. The source is shown as text, not color alone: "existing: your server", "existing: found online, not installed" or "custom: built with FastMCP". The row also has an expandable tool list, a "can make changes" flag and a credentials note. Registry matches always start unticked and show publisher, source repository, how they run (hosted or installed locally) and required credentials.
- **Live tool activity:** the task list and the DAG canvas show an agent's tool calls live, plus the servers each agent is actually using, labeled existing or custom. The canvas's agent-to-agent lines still show dependency order only.
- **Settings:** one registry-search switch, off by default.
- **Mid-run revoke screen:** a persistent global entry point, not a step in the main flow. No mock exists, so reuse the Permission Manager / Pre-Flight row pattern.
- **Copy and style:** plain, factual copy with no hype. The global theme, font and monospace rules (monospace only for paths and raw values) and accessibility rules apply.

## Cross-Story Dependencies

- Every story depends on Epic 3's Pre-Flight checklist UI, where each server is just another item. Planning depends on Epic 2's Meta-Planner. Story 1.5's project choice decides which `.mcp.json` is read.
- Build order: 4.1, then 4.2, then 4.3, then 4.4–4.6. Each step is more work and less proven than the one before.
- 4.1 builds the one client and the process lifecycle that every later story reuses. 4.2's cutoff covers servers added in 4.3–4.6 because they all go through that client.
- 4.2 extends Story 1.4's revoke of an unused grant and reuses Story 3.6's Stop & Undo abort path.
- 4.5 and 4.6 need a bridge from 4.4. 4.6's debugging happens before 4.5's approval.
- Epic 5's replay and changelog will gain tool calls to show.
