---
title: 'Story 4.2: Revoke a permission mid-run with immediate cutoff'
type: 'feature'
created: '2026-12-23'
status: 'draft'
review_loop_iteration: 0
baseline_commit: 'set when 4.5/4.6 land'
context: ['{project-root}/_bmad-output/implementation-artifacts/spec-4-1a-real-mcp-servers.md', '{project-root}/_bmad-output/implementation-artifacts/spec-4-1b-agents-call-tools.md', '{project-root}/_bmad-output/implementation-artifacts/spec-4-3f-sign-in-during-run.md', '{project-root}/_bmad-output/implementation-artifacts/epic-4-context.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

Revoking access during a live run must cut off **every** agent using that resource right away, not just stop future use (epics Story 4.2, moved from 3.9). It uses the same abort and cleanup path as Stop & Undo (Story 3.6), including stopping the agents' MCP server processes (4.1). Revoking an approved public, official or custom server works the same way (epic-4-context).

## Boundaries & Constraints

**Always:**
- **Two ways to revoke during a run:**
  1. **Permission Manager (Story 1.4):** revoking a grant that matches a server or tool an active run's agents are using. That is a Claude Code permission rule naming `mcp__<server>` or `mcp__<server>__<tool>`; map rules to servers the same way 4.1 does. Story 1.4's revoke still removes the rule from the file. Then the cut-off below runs for every active run that uses it.
  2. **Live run view (4.1c servers in use):** a "Revoke" button on each server an agent is using (any origin: your server, found, official, custom). It asks for confirmation ("Cut off every agent using <server> in this run?"), then runs the cut-off for this run.
- **Cut-off, per run** (atomic with respect to that run's other actions; reuse Stop & Undo's lock and path):
  - Every agent of the run that uses the server and is running, waiting on input or waiting on that server's setup or sign-in is stopped through the Stop & Undo path. Its changes are undone per 3.6 rules, its MCP processes are stopped, and its status shows "Stopped: you revoked <server>".
  - Agents that depend on them are handled as Stop & Undo already handles dependents.
  - The server is marked revoked for the run. An agent that hasn't started yet and was approved to use it gets it removed from its tools before it starts, and it runs without it. Its server problems say "You revoked <server> during the run." Nothing starts that server again in this run.
  - Pending sign-ins for it are cancelled (`oauth.cancel_server`), and its credentials and tokens for the run are dropped (credentials and the OAuth store).
  - Revoking a server no agent is using yet only does the last three steps.
- **Shared grants:** one revoke covers every agent of every active run using it, not one instance.
- **Idempotent:** revoking twice, or after the run ended, is a no-op with a clear message. A concurrent Stop or a finishing agent doesn't break it (same lock).
- **Mirror and UI:** the run view shows the revoked server crossed out with "revoked", and the reason on each stopped agent. The canvas updates the same way.
- **Audit:** the run's history records "<server> revoked at <time>; stopped: <agent ids>".

**Ask First:** revoking servers in other projects' Claude Code config; undoing beyond Stop & Undo's rules.

**Never:**
- Leave a revoked server's process running.
- Let a revoked server be started again in that run.
- Keep its credentials after revoke.

</frozen-after-approval>

## I/O & Edge-Case Matrix

| Case | Input | Result |
|---|---|---|
| One agent using it | revoke from run view | agent stopped through Stop & Undo, process gone, "Stopped: you revoked X" |
| Two agents share it | revoke once | both stopped |
| Not yet started agent | approved for X, pending | starts without X; note |
| Grant revoke | Permission Manager revokes `mcp__slack__*` while a run uses slack | rule removed; cut-off in every active run using slack |
| Tool-level rule | `mcp__github__create_issue` | only agents using that tool's server are cut off (whole server, since tools share a process) |
| Waiting on sign-in | agent in the sign-in drawer | sign-in cancelled; agent stopped |
| Custom server | revoke custom-evernote | same |
| After run end | revoke | no-op message |
| Race with Stop | revoke and Stop at once | one wins cleanly; no double undo |

## Code Map

- `backend/engine/stop.py` (Stop & Undo path, lock), `engine/dispatch.py` / `runtime.py` (revoked set per run, removing tools before start), `dynamic_tools/processes.py` (stop processes), `oauth.cancel_server`, `credentials`.
- `backend/gateway/main.py`: `POST /api/runs/{run_id}/servers/{server}/revoke`; the Story 1.4 grant revoke calls the cut-off for active runs.
- `backend/engine/mirror.py`, models: revoked servers, reason on agents, history line.
- Frontend: the run view's servers-in-use Revoke button and confirmation, the crossed-out state, stopped reasons; the Permission Manager revoke shows "Also cut off N agents in the running run".
- Tests:
  - backend: every matrix row with fake servers and processes, asserting no process is left;
  - e2e: the run view revoke and the Permission Manager revoke during a run.

## Tasks & Acceptance

- [ ] Cut-off path (per run, locked, through Stop & Undo).
- [ ] Run view revoke plus endpoint.
- [ ] Permission Manager revoke triggers the cut-off.
- [ ] Mirror, UI and history.

**Acceptance:** given a run where agents hold live MCP access, when I revoke a grant or server they use, then every agent using it is cut off immediately through the Stop & Undo path, its MCP processes stop, and no agent in that run can use it again.

## Verification

- `cd backend && uv run pytest -q`; `uvx ruff check --select F .`
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build`
- `npm run test:e2e` (lead)

## Spec Change Log
