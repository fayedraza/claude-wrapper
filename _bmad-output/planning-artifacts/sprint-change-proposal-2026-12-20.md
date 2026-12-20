# Sprint Change Proposal: agents use MCP tools; Story 3.9 moves to Epic 4

- **Date:** 2026-12-20
- **Status:** Approved by the developer, 2026-12-20
- **Mode:** Batch
- **Scope:** Moderate (new and moved stories; no finished work is undone)
- **Supersedes:** the unapproved draft of 2026-12-15 (branch `docs/epic-4-mcp-change-proposal`, commit `265e88d`). Its Epic 4 content is carried over here, updated for what has since been built.

## 1. Issue Summary

During manual testing of Story 3.8 (PR #28), the developer saw that Pre-Flight MCP items are planned as "hypothetical". Investigation confirmed three gaps.

1. **Agents cannot use MCP servers.** Each agent is one read-only Claude call with no tools (`backend/engine/agent_call.py:88-95`). Approved MCP items are listed to the agent as "not available in this version" (`agent_call.py:546`). This was a deliberate scope decision in Story 3.1b ("Never: … MCP calls", `spec-3-1b-start-run.md:51`). But no story ever picked MCP calls up. Epic 4's stories only generate, approve and debug new bridges, and assume agents can already call them.
2. **Nothing looks for existing servers.** The Meta-Planner is told to invent "hypothetical" MCP items (`backend/brain/meta_planner/decompose.py:113`).
3. **Epic 3 promised MCP work it can't deliver without tools.** It was meant to build the FastMCP process spawning and lifecycle that Epic 4 depends on, to own NFR-3 (no orphaned processes), and to show "MCP servers in use" on the canvas (FR-13). It was also to cut off agents on a mid-run revoke (Story 3.9). With no tools, none of these has anything to act on. `fastmcp` is pinned but never imported, and `backend/dynamic_tools/` is empty.

Every other Epic 3 story (3.1–3.8, 3.10, 3.11) is built: 3.8 is in PR #28, the rest are merged.

## 2. Impact Analysis

| Area | Impact |
| --- | --- |
| Epic 1 | Add Story 1.5 (choose the project), from the 2026-12-15 draft. Story 1.4's forward reference to "Epic 3's FR-5 story" now points to Epic 4. |
| Epic 3 | Story 3.9 moves to Epic 4. MCP process spawning and lifecycle, NFR-3 and "MCP servers in use" (FR-13) move to Epic 4. Story 3.6 keeps Stop & Undo; its process-termination AC moves to the new 4.1. **Epic 3 is complete once PR #28 merges.** |
| Epic 4 | Renamed "MCP Tools: Use, Find, Build". Grows from 3 to 6 stories: 4.1 use servers, 4.2 revoke mid-run (was 3.9), 4.3 find public servers, 4.4–4.6 the old 4.1–4.3. |
| Epic 5 | No change. Replay and the changelog gain tool calls to show. |
| PRD | Add FR-27–FR-30. Reword FR-23. FR-5's mid-run part, FR-13's "in use" part and NFR-3 move to Epic 4 in the coverage map. Extend §4.8 and Security. |
| Architecture | Add AD-10. Extend AD-6: processes live only while their agent runs. Capability map: Dynamic Tools covers FR-23–FR-25 and FR-27–FR-29. |
| UX | Pre-Flight rows show where each server comes from (existing or custom), its tools, a "can make changes" flag and a credentials note. Header: a project picker. The mid-run revoke screen (no mock yet) moves with 4.2. |
| Code | `agent_call.py` becomes a tool-use loop, lifting the "no tools" rules in specs 3.1b, 3.7 and 3.8. New `backend/dynamic_tools/`. Planning gets a real server list. |

## 3. Recommended Approach

**Direct adjustment:** move and add stories within the existing epics.

- **Rollback:** not needed. Pre-Flight, the engine, Stop & Undo, trouble and questions are all reused. Tool calls run inside the existing agent loop.
- **MVP reduction:** not needed. v1 grows by three stories (4.1, 4.3, 1.5), and 3.9 moves.
- **Effort and risk:**
  - 4.1: high effort, medium-high risk. MCP servers run third-party code.
  - 4.2: medium effort, medium risk.
  - 4.3: medium effort, medium risk.
  - 1.5: medium effort, low risk.
- **Revoke right after 4.1:** from 4.1 on, agents can call tools that make changes, so the mid-run cutoff comes next. Every server goes through one client (AD-10), so servers added in 4.3–4.6 are covered too; their stories say so.
- **Order within Epic 4:**
  1. use the servers you have;
  2. revoke mid-run, now meaningful;
  3. find public servers;
  4. build custom ones.

  Each step is more work and less proven than the one before.

## 4. Detailed Change Proposals

### 4.1 Epics (`epics.md`)

**Epic 4 title and goal** (list entry :163-167, section :484-487)

OLD: "Dynamic Tool Synthesis. When a task needs an external API with no existing MCP server, the system generates a new bridge on the fly during planning…"

NEW: "**MCP Tools: Use, Find, Build.** Agents call the MCP servers the developer approves in Pre-Flight. Planning uses servers that already exist (the developer's own Claude Code servers, then, if enabled, the public MCP Registry). When an API has no server, or the existing ones don't support what the task needs, it builds a custom one with FastMCP. Every server, existing or custom, goes through the same Pre-Flight approval and is labelled as one or the other. Revoking access mid-run cuts off agents using it."

- FRs covered: FR-5 (mid-run), FR-13 (MCP servers in use), FR-23, FR-24, FR-25, FR-27, FR-28, FR-29.
- NFRs owned: NFR-3 (process cleanup), NFR-6 (jointly).

**Story 4.1 (new): Agents use the MCP servers I approve**

As a developer, I want agents to call the tools of the MCP servers I approve in Pre-Flight, so that my existing tools work in a run.

- **Given** servers in the project's `.mcp.json` or my user or local Claude Code configuration, **when** a plan is made, **then** the Meta-Planner is given that list and proposes only servers on it, never invented ones.
- **And** Pre-Flight labels each one "existing: your server" and lists its tools. Tools not declared read-only are flagged "can make changes".
- **Given** I approve a server, **when** its agent runs, **then** the agent can call any tool of that server (approved in Pre-Flight), and only that agent can.
- **And** each tool call is shown live on the agent and recorded with its outcome. The number of calls per agent is limited.
- **And** server processes start with their agent and are stopped when it finishes, fails, is cancelled, or is pushed past. None are left after a backend restart (NFR-3, moved from Epic 3 / Story 3.6).
- **And** the live canvas shows the MCP servers each agent is actually using, labelled existing or custom (FR-13, moved from Story 3.3).
- **And** a server that fails to start is reported on that agent, which continues without it.
- **And** credentials from my configuration are never sent to Claude, logged, or shown in the UI.

**Story 4.2 (moved from 3.9): Revoke a permission mid-run with immediate cutoff**

Text unchanged from Story 3.9 (`epics.md:403-415`), except:
- "Given Story 1.4's standing grant view, now with a run active" gains "and agents holding live MCP tool access (4.1)".
- "same abort/cleanup path as Stop & Undo (Story 3.6)" gains "including stopping the agent's MCP server processes (4.1)".

**Story 4.3 (new): Find a public MCP server for a missing capability**

As a developer, I want the system to look for a public MCP server when I have none that fits, so that I can use an existing one instead of building it.

- **Given** a plan needs a capability none of my servers has, **when** I have turned on registry search, **then** the official MCP Registry is searched and the latest version of each match is offered.
- **And** registry search is off until I turn it on. Only short capability keywords are sent, never my intent text, file names or code.
- **And** matches appear in Pre-Flight labelled "existing: found online, not installed", always unticked. Each shows its publisher, source repository, how it runs (hosted or installed locally) and the credentials it needs.
- **Given** I approve one, **when** the run starts, **then** it is connected or installed at the exact version shown, for this run only. Keeping it requires a separate action that adds it to my configuration.
- **And** a server with missing credentials cannot be approved until I provide them.
- **And** if the registry is unreachable, planning continues without it and says so.
- **And** revoking an approved public server mid-run cuts off every agent using it, the same way as Story 4.2.

**Story 4.4 (was 4.1): Build a custom MCP server with FastMCP**

- OLD: "**Given** the Meta-Planner identifies a task step needing external API access with no matching MCP server"
- NEW: "**Given** a task step needs external API access, and neither my configured servers (4.1) nor the registry, if enabled (4.3), has a server that supports what the step needs (no server at all, or one missing the needed tools or behaviour) that I accept"
- Add: "**And** when an existing server falls short, Pre-Flight says why it was passed over (e.g. 'your github server has no tool to list workflow runs') next to the custom one, so I can choose either"
- Add: "**And** revoking a custom server mid-run cuts off every agent using it, the same way as Story 4.2"
- "a compliant MCP bridge is generated" becomes "a custom MCP server is built with FastMCP".

**Story 4.5 (was 4.2):** unchanged, except the Pre-Flight label is "custom: built with FastMCP", next to "existing: your server" and "existing: found online".

**Story 4.6 (was 4.3):** unchanged.

**Story 1.5 (new, Epic 1): Choose which project to work on** (from the 2026-12-15 draft)

As a developer, I want to pick the project folder in the app, so that plans and permissions apply to my project and not to the wrapper itself.

- **Given** the app is open, **when** I choose a folder, **then** planning, Settings, permissions and runs all use that folder and its `.claude/`.
- **And** the current project is always visible in the header, and my choice is remembered after a restart.
- **And** a folder that does not exist or cannot be read is refused with a clear message.
- **And** switching projects does not affect a run already in progress.

**Epic 3 edits**
- **Story 3.9 (:403-415):** remove it, and add a line: "Moved to Epic 4 as Story 4.2 (2026-12-20)".
- **Epic list entry and section intro (:158-161, :289-290):**
  - drop "revoke access mid-run" and FR-5;
  - drop NFR-3 ownership;
  - drop "Also builds the shared FastMCP process-spawning/lifecycle capability…";
  - FR-13 covers the live DAG of agents; "MCP servers in use" moves to 4.1.
- **Story 3.3 AC (:332):** "MCP servers in use, with synthesized … labeled" becomes "the MCP servers the plan named (servers in use, labelled existing or custom, arrive with Story 4.1)".
- **Story 3.6 ACs (:371, :373):** process termination becomes "once agents run MCP servers (Story 4.1), those processes are terminated the same way".
- **Epic 3 summary (:482):** "10 stories (3.9 moved to Epic 4), complete".

**Coverage map and dependency notes**
- :110 FR-5 becomes "Epic 1 (no agent using it) + Epic 4 (mid-run cutoff)".
- :113 FR-13 becomes "Epic 3 (live DAG) + Epic 4 (MCP servers in use)".
- :145 the swap note: Epic 4 follows Epic 3 because of the Pre-Flight checklist. The process-spawning reason is removed, since 4.1 now owns it.
- :149-150 and :178, :237, :239 (Epic 1 and Story 1.4): "Epic 3's FR-5 story" becomes "Epic 4's Story 4.2".
- :166 and :527 (the Epic 4 dependency note and summary): FastMCP process spawning is now Story 4.1's, not Epic 3's.
- :49: FR-27 to FR-30 are no longer "reserved". They are defined (see 4.2 below).

**`epic-3-context.md`** (:7, :19, :32-34, :50, :69, :71, :73): the same moves. Regenerate after the epics change.

**`deferred-work.md`:**
- :223-225 (stop must end tool processes): link it to Story 4.1.
- Add an entry: the Epic 3 canvas card doesn't show "context gained so far" (Story 3.3 AC). It's shown on the per-agent graph (3.4). This is a minor gap, deferred.

### 4.2 PRD (`prd.md`)

- **FR-23**, OLD: "…that no existing MCP server provides". NEW: "…that neither the user's configured MCP servers nor, if enabled, the public registry provides, or that they don't support well enough for the task (for example, a missing tool). The system builds a custom server with FastMCP."
- **FR-27 (new): MCP tool use.** An agent can call any tool of the MCP servers approved for it in Pre-Flight during a run. Each server is labelled existing or custom.
- **FR-28 (new): Configured server discovery.** Planning uses the MCP servers in the user's Claude Code configuration and never invents servers.
- **FR-29 (new): Public server discovery.** With the user's opt-in, planning searches the official MCP Registry.
- **FR-30 (new): Project selection.** The user chooses the project the app works on.
- **Security (:412):** approving a server runs its code with the user's own permissions and no sandbox. Tools that can make changes are allowed only when approved, and the checklist flags them before approval.
- **No wording change needed:** :54, :67, :85, :231-234 and :399 describe MCP process cleanup as v1 behaviour. They stay true; it is delivered in Epic 4 instead of Epic 3.

### 4.3 Architecture (`ARCHITECTURE-SPINE.md`)

- **AD-10 (new): One MCP source order and one client.**
  - Servers come from the user's configuration, then the registry, then FastMCP (custom). A custom server is built when no existing one supports what the step needs, including when one exists but falls short.
  - All three produce the same server record, with `origin: existing | custom`.
  - All are called through one client in `backend/dynamic_tools/`.
- **AD-6, add:**
  - servers run only between an agent's start and its end;
  - their environment contains only what that server is configured with;
  - process ownership is in memory, and nothing is re-adopted after a restart (unchanged).
- **Capability map:** Dynamic Tools covers FR-23–FR-25 and FR-27–FR-29.

### 4.4 UX (`EXPERIENCE.md`)

- **Pre-Flight row:** shows the source as text, not colour alone ("existing: your server", "existing: found online, not installed", "custom: built with FastMCP"). Also an expandable tool list, a "can make changes" flag, and a credentials note.
- **Live canvas and task list:** the tool calls an agent is making, and the servers in use.
- **Settings:** a switch for registry search, off by default.
- **Header:** the current project, and a way to change it. Needs a mock.
- **Mid-run revoke screen (:179-188):** belongs to Story 4.2. Still no mock; reuse the Permission Manager row pattern.

## 5. Implementation Handoff

**Scope: Moderate.** Backlog reorganization by the developer, with no architect replan.

1. After PR #28 (Story 3.8) merges, **mark Epic 3 done**.
2. On approval, apply the edits in section 4 to `epics.md`, `prd.md`, `ARCHITECTURE-SPINE.md`, `EXPERIENCE.md`, `epic-3-context.md` and `deferred-work.md`, on a docs branch with its own PR.
3. Build Epic 4 in order:
   1. 4.1;
   2. 4.2;
   3. 4.3;
   4. 4.4–4.6.

   Story 1.5 is independent and can go at any point.

**Done when:**
- an agent completes a run using a server from the developer's own Claude Code configuration;
- no plan proposes a server that doesn't exist;
- stopping or revoking cuts off its server processes, with none left behind.

### Decision recorded: agent permissions

Story 3.1 made agents strictly read-only. **Decision (developer, 2026-12-20):** agents may call any tool of a server approved in Pre-Flight, whether it is existing (configured or found online) or custom (built with FastMCP). Pre-Flight shows which. Tools not declared read-only are flagged "can make changes" before approval.

## Checklist Status

| Section | Status |
| --- | --- |
| 1. Trigger and context | Done (found while manually testing Story 3.8) |
| 2. Epic impact | Done (Epic 3 complete after #28; Epic 4 grows; Epic 1 +1.5) |
| 3. Artifact impact | Done (PRD, architecture, UX, epic-3-context, deferred-work) |
| 4. Path forward | Done: direct adjustment |
| 5. Proposal components | Done |
| 6.3 User approval | Done (2026-12-20) |
| 6.4 `sprint-status.yaml` | N/A: the file does not exist |
