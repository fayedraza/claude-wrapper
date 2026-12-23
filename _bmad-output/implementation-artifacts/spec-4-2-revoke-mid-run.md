---
title: 'Story 4.2: Revoke a permission mid-run with immediate cutoff'
type: 'feature'
created: '2026-12-23'
status: 'done'
review_loop_iteration: 0
baseline_commit: '7aeb59e'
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

- [x] Cut-off path (per run, locked, through Stop & Undo).
- [x] Run view revoke plus endpoint.
- [x] Permission Manager revoke triggers the cut-off.
- [x] Mirror, UI and history.

**Acceptance:** given a run where agents hold live MCP access, when I revoke a grant or server they use, then every agent using it is cut off immediately through the Stop & Undo path, its MCP processes stop, and no agent in that run can use it again.

## Verification

- `cd backend && uv run pytest -q`; `uvx ruff check --select F .`
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build`
- `npm run test:e2e` (lead)

## Spec Change Log

- 2026-12-23 (implementation; developer decision: revoking stops the agents using the server through the Stop & Undo path, not "continue without it"):
  - **Cut-off** lives in `backend/engine/revoke.py`. It holds a new per-run lock (`stop.run_lock`), which `stop_agent` and `stop_run` now hold too, and stops agents through `stop._stop` (Stop's own compare-and-set path), so a revoke racing a Stop has exactly one winner per agent and nothing is undone twice. "Undone per 3.6 rules" is what Stop does today: the partial reply is discarded and the checkpoint is left as it was. The server is marked revoked **first** (`dynamic_tools/revoked.py`, memory only, cleared by `stop.unregister`), so an agent starting at that moment can never start it.
  - **Which agents are "using" it:** started (`executing`, `trouble` or `waiting_input`), unfinished, approved for the server, and not already going on without it in their current call (`unavailable_servers`), or waiting on that server's own setup or sign-in. Agents not started yet are not stopped; `ToolBox._resolve` leaves the server out for every later call, recorded as unavailable with the new reason kind `revoked` and the problem "You revoked <server> during the run." `dispatch.setup_needed` never pauses on a revoked server.
  - **Processes:** the stop cancels the agent's call, and the 4.1 `ToolBox` exit stops its servers; the endpoint doesn't wait for the processes to exit. Tests assert every pid and process group is gone and the process registry is empty.
  - **Credentials:** `oauth.cancel_server` and the new `credentials.revoke` (drops the values, held or not, and the "started" mark, so no Keep offer; `keep._candidates` also skips revoked servers). The values stay registered with log scrubbing only until the run's agents end, so a late log line still hides them.
  - **Run view endpoint:** `POST /api/runs/{run_id}/servers/{server}/revoke` (optional body `{scope}`; without it every scope of that name in the run) returns a `RevokeResult` (`revoked`, `message`, `stopped`, `cancelled`, `run`). No-ops: already revoked, run ended or not running in this process, or no agent approved for it; 404 for an unknown run.
  - **Grant mapping:** as 4.1 matches grants: an `mcp` grant's target names a server, and only user- or local-scope servers count (`GRANT_SCOPES`). A target may also be a Claude Code rule `mcp__<server>` / `mcp__<server>__<tool>` / `mcp__<server>__*`; a tool's rule cuts off its whole server. Only active runs of the current project are cut off (other projects: Ask First). Pre-Flight's own grant matching is unchanged (exact name).
  - **Permission Manager:** `DELETE /api/permission-grants/{id}` removes the rule first, then cuts off (`cut_off` in the response; `cut_off_error` if Redis is down, the grant still revoked). New `GET /api/permission-grants/cut-offs` gives each MCP grant's count of unfinished agents (started or not) of running runs; the row shows "Also cut off N agents in the running run." and, after revoking, what was stopped. No extra confirmation there.
  - **Mirror and history:** the run hash keeps `revocations` (JSON: server, scope, at, stopped agent ids, source `run`/`grant`), added in a WATCH transaction; `RunView.revocations`. Saved runs keep it too (format 6, unreleased without it), and `revoked` is a valid saved unavailable reason. The run view shows "<server> revoked at <time>; stopped: <ids>" ("(permission revoked)" for a grant).
  - **UI:** a run-level "MCP servers in use" list (each server once, with the unfinished agents using it) with Revoke and an inline confirmation ("Cut off every agent using <server> in this run?"); the task-list row and the canvas card cross a revoked server out (`<s>`) and say "revoked" in text. The stopped reason shows as each agent's summary line ("Stopped: you revoked <server>").


- 2026-12-23 (review patches):
  1. **A stop that can't be saved** (Redis) still ends the agents: each is signalled through the run's in-memory `RunControl`, so its call and processes end, and the error is reported (503). The server stays revoked. A retry with the server revoked but agents still using it stops them again (not "already revoked"); a history line that couldn't be saved is retried (`HISTORY_BACKOFF`), then saved with the next revoke (`history_error` says so meanwhile).
  2. **Mark first, then read:** the run's servers come from memory (`RunControl.servers`, filled by `start_run`); they are marked revoked before the run is read and users computed.
  3. **Grants:** a grant's revoke cuts off only once no grant in either file, in any form (`x`, `mcp__x`, `mcp__x__*`, `mcp__x__tool`), still names the server (`still_granted` otherwise). A `PATCH` whose target or kind change leaves the old server with no grant cuts it off too (the response is the grant plus `cut_off`).
  4. **Scope:** the UI keys servers by (name, scope), sends `{scope}` to the revoke endpoint, and shows the scope only beside a same-named server; a project-scope server with a revoked user/local one's name stays live and revocable. A grant never cuts off a project (`.mcp.json`) server.
  5. **Grant DELETE never 500s once the rule is removed:** each run is cut off on its own; failures go to `cut_off_error`. With Redis down the server is still marked revoked in every active run of the project (found from memory), and its agents inside a call are signalled.
  6. **Only this app's page:** one dependency, `from_this_app` (the 4.6 custom-try rules: JSON Content-Type, Origin allow-list, local Host), on revoke, both stops, cancel, stop-waiting, setup, answer, push, keep preview/keep/dismiss, and grant POST/PATCH/DELETE. The frontend sends `Content-Type: application/json` (an empty `{}` body where there is none). Tests: a root `conftest` fixture makes a `TestClient` without a `base_url` talk to `localhost:8000` and mark its writes JSON, as the page does; the guard's own tests pass their own.
  7. **Permission Manager counts** only agents that would be stopped (`_using`), with "M more will run without it." apart; Revoke re-checks the counts and, if any agent would be stopped, asks "Cut off N agents in the running run?".
  8. **Developer-facing choice:** an agent in `trouble`, or waiting on another server's setup or sign-in, is **not** stopped (no server of it runs while it waits); it goes on without the revoked server. Stopped: one executing or waiting on a question with it approved (and its call not going on without it), or waiting on that server's own setup or sign-in.
  9. **Locks:** a run's lock is made at `register`, which `start_run` now calls before the run is provisioned (visible); runs not running here share one lock, never a throwaway one. `unregister` holds the run's lock, so a revoke and the run ending never interleave, and the revoked set always goes with the run.
  10. **History:** retried like other mirror writes; with several scopes, each line lists only that scope's stopped agents. With none stopped: "No agent is using it right now; none will start it."
  11. **Gap tests:** `setup_needed` skips a revoked server; `keep._candidates` skips revoked; `credentials.revoke` clears "started"; the race asserts one cancelled write; the sign-in revoke drops credentials and OAuth state; a found (official) registry stdio server is cut off. New file `backend/tests/engine/test_revoke_more.py`.
