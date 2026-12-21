---
title: 'Story 4.1a: Real MCP servers in planning and Pre-Flight'
type: 'feature'
created: '2026-12-20'
status: 'done'
review_loop_iteration: 0
baseline_commit: 'd97a71912fe7ec03c68a1d4715f4bb184a85663b'
context: ['{project-root}/_bmad-output/implementation-artifacts/epic-4-context.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** The planner invents "hypothetical" MCP servers, so Pre-Flight asks the developer to approve servers that don't exist. The project snapshot sent to Claude also includes `.mcp.json`, which can carry tokens.

**Approach:**
- Read the MCP servers the developer has configured for Claude Code for the chosen project.
- List each server's tools, starting only servers Claude Code itself would start.
- Give the planner the server names and tools, and drop any MCP item it proposes that isn't configured.
- In Pre-Flight, show each server as "existing: your server" with its tools, flag the ones that can make changes, and add a note when it uses credentials.

Agents still can't call tools; that is Story 4.1b.

## Boundaries & Constraints

**Always:**
- **Sources,** all read per request for the chosen project:
  - **project:** `<project>/.mcp.json` → `mcpServers`;
  - **user:** `~/.claude.json` → `mcpServers`;
  - **local:** `~/.claude.json` → `projects["<abs project path>"].mcpServers`.
  - If the system `managed-mcp.json` exists (macOS `/Library/Application Support/ClaudeCode/managed-mcp.json`, Linux `/etc/claude-code/managed-mcp.json`), only its servers are used.
- **Same name in several scopes:** local beats project beats user, and the winning entry is used whole.
- **Entry shapes:** stdio (`command`, `args`, `env`; `type` absent or `stdio`) and remote (`type` `http`/`streamable-http`/`sse`, with `url` and `headers`). Any other type is listed as "not supported yet".
- **Env expansion:** `${VAR}` and `${VAR:-default}` in `command`, `args`, `env`, `url` and `headers`, as Claude Code does. An unset variable with no default stays literal.
- **Which servers may start:** user and local-scope servers. Project servers only if approved in Claude Code: listed in `enabledMcpjsonServers`, or `enableAllProjectMcpServers` is true, in the project's `~/.claude.json` entry or the project's `.claude/settings*.json`.
  - A project server listed in `disabledMcpjsonServers` is left out entirely.
  - Any other project server is shown as "not approved in Claude Code yet", with no tool list, and is never started.
- **Listing tools:**
  - Start or connect each allowed server once, all in parallel, with a 15-second timeout each. Read the name, description and annotations of each tool.
  - Cache the result per project and server config for 10 minutes.
  - A server that fails is still listed, with "Couldn't start: <reason>" and no tools. The reason is scrubbed of credentials.
  - Started processes are always stopped afterwards, timeouts included.
- **"Can make changes":** every tool whose `annotations.readOnlyHint` isn't `true`.
- **Credentials:**
  - `env`, `headers`, `args` and expanded values are never sent to Claude, logged, stored with the plan, returned by the API, or shown.
  - `.mcp.json` is never part of the project snapshot.
  - The planner receives, per server: the name, `local` or `remote`, its status, and tool names with descriptions only.
- **Planner:**
  - The prompt says MCP nodes must name a listed server that's available, as `source_ref`.
  - After planning, an MCP node whose `source_ref` isn't an available configured server is dropped, along with references to it.
  - With no configured servers, the planner is told there are none.
- **Pre-Flight MCP row:**
  - the server name;
  - the label "existing: your server" and its scope (project, local or user);
  - an expandable tool list, each tool with "can make changes" when flagged;
  - "This server uses credentials from your configuration; they're never sent to Claude or shown." when it has `env` or `headers`;
  - "Agents can't call tools yet." until 4.1b.

  Status is always text, not colour alone. A saved grant pre-approves only user- or local-scope servers; a project (`.mcp.json`) server with the same name stays unticked, with "Matches a saved permission's name, but it comes from this project's .mcp.json." (developer decision, 2026-12-20).
- **Organisation policy:** managed `allowedMcpServers`/`deniedMcpServers` are honoured (developer decision, 2026-12-20). The deny list wins. An unset allow list means no restriction, `[]` means none allowed. Entries match by `serverName`, `serverUrl` (`*` wildcards) or `serverCommand`. A blocked server is never started and shows "Blocked by your organisation's policy".
- **The plan stores** each MCP node's server name, scope and tool list (names, descriptions, flags), never config.

**Ask First:** A new dependency (`mcp` is already installed through fastmcp; pinning it directly is fine).

**Never:**
- Agents calling tools (4.1b).
- Starting an unapproved or rejected `.mcp.json` server.
- Registry search (4.3) or custom servers (4.4).
- Writing to `~/.claude.json` or `.mcp.json`.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| No servers | nothing configured | planner told none; no MCP items | N/A |
| Local server | `projects[path].mcpServers.github` (stdio) | started, tools listed; usable in plan | N/A |
| Same name twice | local and project `github` | local entry used | N/A |
| Approved project server | `.mcp.json` + `enabledMcpjsonServers: ["db"]` | started, tools listed | N/A |
| Unapproved project server | `.mcp.json` only | shown "not approved in Claude Code yet"; not started | N/A |
| Rejected project server | in `disabledMcpjsonServers` | absent | N/A |
| Managed file | `managed-mcp.json` present | only its servers | N/A |
| Invented server | planner proposes `weather_api` | node dropped | N/A |
| Server fails | bad command / timeout | listed "Couldn't start: …", no tools; process stopped | reason scrubbed |
| Read-only tool | `readOnlyHint: true` | no flag | N/A |
| Unannotated tool | no annotations | "can make changes" | N/A |
| Env expansion | `${TOKEN}` set / `${X:-d}` unset | expanded for starting only, never shown | N/A |
| Secrets in `.mcp.json` | `env: {TOKEN: "abc"}` | not in the snapshot, the planner message, the API, or the logs | N/A |
| Remote server | `type: http`, `url`, `headers` | connected, tools listed | auth failure → "Couldn't start" |
| Unsupported type | `type: ws` | "not supported yet" | N/A |
| Cache | plan twice within 10 min | servers not restarted | config change → refreshed |

</frozen-after-approval>

## Code Map

- New `backend/dynamic_tools/`:
  - `config.py`: read and merge the sources, expand env, decide approval. Read `Path.home()` on every call, so the tests' HOME isolation works (`tests/conftest.py:209`). Reuse `brain/json_files.read_json_object`.
  - `discovery.py`: list tools with the `mcp` client (stdio, sse and streamable_http transports in `mcp/client/`), plus the timeout, cleanup, cache and scrubbing.
  - `models.py`: `ConfiguredServer` (name, scope, transport, status, tools) and `ServerTool` (name, description, can_make_changes). Keep secrets in a separate internal type that is never serialized.
- `backend/brain/meta_planner/decompose.py`:
  - `SYSTEM_PROMPT` :113-115 (the mcp wording);
  - the user message :329 (add a "Your MCP servers" section);
  - `_read_project_context` :145-185 and the skip list :48 (add `.mcp.json`);
  - `decompose_task` :313 (new `mcp_servers` parameter);
  - drop unknown MCP nodes in or after `_resolve_agent_nodes` :202-251, using the neighbour-cleanup pattern at `preflight.py:215`.
- `backend/brain/meta_planner/models.py`: `Node.source` description :57-58 is sent to Claude, so update it. Add optional `mcp_server: ServerSummary | None` on MCP nodes, server-filled.
- `backend/brain/meta_planner/preflight.py`: `PreflightItem` :46-62 gains `source_label`, `scope`, `status`, `tools` and `uses_credentials`; `_item_kind_and_target` :105; `build_checklist` :148.
- `backend/gateway/main.py`: decompose :641-668 discovers servers for `project_root` and passes them in; checklist :680-691.
- `backend/engine/agent_call.py` :569-572: keep "not available in this version" (4.1b changes it).
- Frontend:
  - `frontend/components/preflight/PreflightChecklist.tsx` `itemNote` :39-45 and the kind chip :335-343: label, scope, status, tool list (disclosure), flags and the credentials note;
  - `lib/preflight-api.ts` :13-48 and `lib/meta-planner-api.ts` :24 types;
  - `task-list/AgentContextGraph.tsx` :115 and `context-graph/ContextGraph.tsx` :39: "MCP server, named by the plan" becomes "your MCP server".
- Tests:
  - backend: new `tests/dynamic_tools/` with real stdio servers built with fastmcp in temp folders, plus a fake failing command;
  - `tests/brain/meta_planner/test_preflight.py`, `test_decompose.py` (the fake client records `parse` kwargs; assert no secrets), `test_task_types.py`, `test_estimate.py`;
  - e2e `tests/e2e/preflight.spec.ts`, `context-graph.spec.ts`.

## Tasks & Acceptance

**Execution:**
- [x] `backend/dynamic_tools/` -- config, approval, discovery, cache, scrubbing.
- [x] `decompose.py` + `models.py` + `main.py` -- servers given to the planner; `.mcp.json` out of the snapshot; invented nodes dropped; server summary on nodes.
- [x] `preflight.py` + frontend -- the MCP row: label, scope, status, tools, flags, credentials note.
- [x] Tests -- every matrix row; a secrets-never-leave test that greps the planner request, API responses and logs for a sentinel token.

**Acceptance Criteria:**
- Given a project with a configured server, when I plan, then Pre-Flight shows that server as "existing: your server" with its real tools, and flags tools not declared read-only.
- Given the planner proposes a server I don't have, when the plan is shown, then it isn't there.
- Given a server whose config holds a token, when I plan and review Pre-Flight, then the token never appears in what is sent to Claude, the API's responses, or the logs.

## Design Notes

The planner and Pre-Flight see one shared record per server. Approval follows Claude Code's own rules, so planning never runs code that Claude Code wouldn't. 4.1b will reuse `config.py` and the transport code to run tools.

## Verification

**Commands:**
- `cd backend && uv run pytest -q` -- all pass (Redis up)
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build` -- clean
- `npm run test:e2e` (repo root, nothing on 3000/8000) -- all pass
