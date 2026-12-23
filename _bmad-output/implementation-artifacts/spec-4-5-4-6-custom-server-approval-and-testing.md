---
title: 'Stories 4.5 and 4.6: Approve a custom server like any other, and test it before approving'
type: 'feature'
created: '2026-12-23'
status: 'done'
review_loop_iteration: 0
baseline_commit: 'f4643e6'
context: ['{project-root}/_bmad-output/implementation-artifacts/spec-4-4-custom-servers.md', '{project-root}/_bmad-output/implementation-artifacts/spec-4-3e-official-first.md', '{project-root}/_bmad-output/implementation-artifacts/epic-4-context.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Story 4.5:** a custom server (Story 4.4) goes through exactly the same Pre-Flight approval as any other MCP server. It is its own item, labelled "custom: built with FastMCP", next to "existing: your server" and the found or official servers, and approved or rejected the same way, with no special treatment.

**Story 4.6:** you can test a custom server before any agent uses it and before approving it. That means inspecting it and calling its tools directly in the MCP Inspector (`mcp dev server.py`), and, more simply, trying a tool right in Pre-Flight.

## Boundaries & Constraints

**Always (4.5):**
- **Source labels:** every MCP row in Pre-Flight shows its source as text, one of:
  - "existing: your server";
  - "existing: found online, not installed" (registry);
  - "official: <Title>'s own server" (built-in list);
  - "custom: built with FastMCP".
  - Audit the current labels and make them consistent across all kinds. Keep the extra lines from 4.3d/e/4.4 (hosted by, needs, calls <host>).
- **Same gate:** approve, reject, policy blocking, saved grants, `apply_decisions` validation, the run refusing unapproved servers, and Stop & Undo all treat a custom server exactly like the others.
  - The only difference allowed is the default tick: custom starts unticked, official list servers start ticked (developer decisions).
  - A test runs every row kind through one parametrized approve/reject path and asserts identical handling.
- **The run (4.1c):** the live task list and canvas label each server an agent uses, existing or custom. Check that custom servers show "custom" there.

**Always (4.6):**
- **"Test it" panel** on each custom row in Pre-Flight, collapsed by default:
  - **Try a tool:** pick one of its tools, fill its params (a form built from the tool's input schema), and press "Run it".
    - The backend starts the server (as the runtime would, with the plan's stored spec), calls that one tool and stops the server. It shows the result text.
    - The result is already scrubbed and capped by the template; show it as plain text, never HTML.
    - If the server needs a key, the panel has a password field for it. The key is used for that call only, kept in memory for the plan's lifetime at most, and never stored, logged or returned.
    - A note says this makes a real request to <host>. Tools marked "can make changes" need a second confirm click.
  - **Open in MCP Inspector:** a copyable command, run in your own terminal: `cd <server folder> && <backend python dir>/mcp dev server.py`, plus a note that the Inspector needs Node.js (npx), and, if the server needs a key, to set `CUSTOM_API_KEY` in that shell first.
    - The backend never launches the Inspector or npx itself.
- **New endpoint** `POST /api/preflight/custom-try`: `{plan_id, server, tool, arguments, key?}`.
  - Validates that the plan, the server (custom, in this plan) and the tool exist, and checks the arguments against the tool's schema.
  - Limits: 30 s overall, one call at a time per server. The policy block applies.
  - Returns `{ok, text}` or an error envelope.
  - No request is made until you press Run.
- **Before approval:** the server's files exist from planning (4.4), so both ways work before you approve.

**Ask First:** launching the Inspector or npx from the backend; keeping the test key for the run.

**Never:**
- Pre-tick a custom server.
- Send a test request without an explicit click.
- Log, store or return the key.
- Render a tool result as HTML.

</frozen-after-approval>

## I/O & Edge-Case Matrix

| Case | Input | Result |
|---|---|---|
| Labels | plan with your server, found, official and custom | each row's source text as listed |
| Same gate | approve or reject each kind | identical validation and run handling (parametrized test) |
| Try a GET tool | fill params, Run | result text shown; one request to <host> |
| Try a changing tool | POST tool | second confirm before the call |
| Needs a key | Run with no key | the panel asks for it; the call uses it; never echoed |
| Bad args | wrong type or missing required | 400 with which field |
| Not custom | try on a found or your server | 400 |
| Policy blocked | custom server blocked | 400 "blocked by your organisation's policy" |
| Timeout | tool hangs | stopped at 30 s with a message |
| Inspector | copy command | path to the server folder and the backend's `mcp`; Node note; key note |

## Code Map

- `backend/brain/meta_planner/preflight.py` and the frontend labels: the source text per kind.
- `backend/dynamic_tools/custom/build.py` (or `try_tool.py`, new): start, call one tool and stop, reusing runtime/stdio; the key only in the child env.
- `backend/gateway/main.py`: `POST /api/preflight/custom-try`, and the Inspector command data (server folder path and the `mcp` path) on the custom row.
- `frontend/components/preflight/PreflightChecklist.tsx` (or a new `CustomServerTest.tsx`): the Test it panel.
- Tests:
  - backend: the parametrized same-gate test; the try endpoint against the real template with a local fake API on 127.0.0.1, for every matrix row; key scans of logs, responses and Redis;
  - e2e: labels, the panel, the confirm for changing tools, copy command.

## Tasks & Acceptance

- [x] 4.5 labels and the same-gate test.
- [x] 4.6 try endpoint, panel, Inspector command.

**Acceptance:**
- Given a custom server, when Pre-Flight renders, then it is its own item labelled "custom: built with FastMCP", next to the other kinds, and approving or rejecting it works like any other.
- Given a custom server before approval, when I open "Test it", then I can call a tool and see the result, or copy a command that opens it in the MCP Inspector.

## Verification

- `cd backend && uv run pytest -q`; `uvx ruff check --select F .`
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build`
- `npm run test:e2e` (lead)

## Spec Change Log

1. **The Inspector command is not `mcp dev server.py` (needs the lead's/developer's OK; its exact form is in item 10).** `mcp dev` (the `mcp` package's CLI) only accepts a module-level object named `mcp`/`server`/`app` that is an instance of the official SDK's own `mcp.server.fastmcp.FastMCP`, and then runs it through `uv run --with mcp mcp run server.py`: in a fresh uv environment without `fastmcp` or our Python. The 4.4 template uses the `fastmcp` 3.x package and builds its server in `main()`, so `mcp dev server.py` fails ("No server object found"), and `fastmcp dev` has the same uv dependency. The copyable command is instead `cd <server folder> && npx @modelcontextprotocol/inspector <backend python> -I server.py`: the Inspector spawns the same server over stdio, exactly as the runtime does (the backend's own `sys.executable -I server.py`, no uv). It is still only copied and run in your own terminal; the backend never runs the Inspector or npx. The row carries `inspector: {folder, python, command, notes}`; the notes say the Inspector needs Node.js (npx), and, for a server that needs a key, to set `CUSTOM_API_KEY` in that shell first (`read -s CUSTOM_API_KEY && export CUSTOM_API_KEY`) or add it under the Inspector's Environment Variables.
2. **Labels: `source_label` plus `source_detail`.** `source_label` is now exactly one of the four texts; what follows it on the line moved to a new `source_detail` ("calls <host>" for a custom server), so the visible text is unchanged ("custom: built with FastMCP · calls api.evernote.com"). A server from the built-in list (`listed` and `official`) is now labelled "official: <Title>'s own server" (it was "existing: found online, not installed"); a registry-only official server keeps "existing: found online, not installed" and its "official · hosted by <domain> — not on the reviewed list" line. The 4.3d/e `official_line`, the 4.3e "needs" line and the 4.4 "calls <host>" are kept. The frontend renders every kind's label in one place (`data-testid="mcp-source-label"`; the 4.4 `custom-server-label` test id is gone).
3. **The run's task list now names the servers too.** The 4.1c canvas card already said "MCP: <name> (existing|custom)"; the task-list row had only the call line. It now has the same "MCP: github (existing), custom-evernote (custom)" line (`agent-servers`), from one shared `serversText`.
4. **Same gate, tested at two levels.** `test_same_gate.py` runs your server, a found one, an official one from the list and a custom one through one parametrized path: labels, default tick (the only difference), approve keeps the node and its server, reject drops it, missing/doubled/non-item decisions refused alike, policy-blocked never ticked, a saved grant by name never pre-ticks a server the app brought (found, official or custom). `test_same_gate_run.py` runs each kind rejected through a real run: no tools offered, nothing started. No code change was needed in `apply_decisions` or the run: they already had no custom-specific branch.
5. **The try endpoint reads its own body.** `POST /api/preflight/custom-try` parses the JSON itself (64 KiB cap), as the 4.3a setup endpoint does, because FastAPI's default 422 would echo the body, key included. Errors are the usual envelope: 400 `preflight.invalid_try` naming the field ("note_id: required", "limit: must be an integer", "other: not an input of get_note", "<server> has no tool 'x'."), 400 `preflight.not_custom` for a found server, your server or an unknown name, 400 with "blocked by your organisation's policy", 400 asking for the key when one is needed and none was sent, 404 for an unknown plan, 409 `preflight.try_busy` when that server is already being tried (one call at a time per plan and server). A hang is stopped at 30 s (`TRY_TIMEOUT_SECONDS`) and returns `{ok: false, text: "Stopped after 30 s: the tool didn't finish in time."}`; a tool error result is `{ok: false, text}`; a failed start is `{ok: false, text: "It didn't run: <scrubbed reason>"}`. Responses are `Cache-Control: no-store`.
6. **Where the key lives.** It goes only into the child's `CUSTOM_API_KEY` (via `build.server_config`, so the template sends it only to the base host) and, while the call runs, into the log scrubber's registry (removed after); it is never stored, logged or returned. The panel keeps it in React state only (its memory, gone when Pre-Flight closes), never in storage; "kept for the run" stays Ask First, so the run still asks for it in the keys drawer. Tests scan responses, logs, Redis and every file under `~/.claude-wrapper` for the test key.
7. **The form and the confirm are in the browser; the backend checks again.** The panel builds a field per param (text, number with step 1 for integers, true/false/leave-out for booleans), leaves empty optional fields out, and catches a missing required field or a bad number before sending. A tool that isn't GET ("can make changes") shows "<tool> can make changes on <host>. Run it anyway?" with "Yes, run it" and "Cancel" before any request. The result is shown in a `<pre>` as text (React escapes it), never HTML. The row now carries `try_tools` (each tool's method, "can make changes", and params) for the form.
8. **Before approval.** The server's files are written at planning (4.4) and again from the plan's stored spec on each try (`server_config` re-materializes them), so trying and the Inspector both work unticked; trying never ticks or approves it.
9. **Review: only this app's page may try (patch 1).** `POST /api/preflight/custom-try` returns 415 `preflight.try_not_json` unless `Content-Type` is `application/json` (a cross-site form can't send that without a CORS preflight), and 403 `preflight.try_forbidden` when an `Origin` is sent that isn't one of the CORS origins (`CORS_ORIGINS`, now one constant shared with the middleware), or when the `Host` isn't `localhost`, `127.0.0.1` or `[::1]` with an optional port (DNS rebinding). No Origin is allowed (curl, or a same-origin request). Tests use `http://127.0.0.1:8000` as the client's base URL.
10. **Review: the Inspector command form (patch 2).** `cd <folder> && npx @modelcontextprotocol/inspector -- <python> -I server.py`, and for a server that needs a key `npx @modelcontextprotocol/inspector -e CUSTOM_API_KEY="$CUSTOM_API_KEY" -- <python> -I server.py`: the Inspector's documented `-e key=value -- command args` usage. The key is never in the command: your shell expands it. The key note now says "export CUSTOM_API_KEY in that shell first (e.g. read -s CUSTOM_API_KEY && export CUSTOM_API_KEY); the command passes it to the server with -e."
11. **Review: limits and messages (patches 3-6).** The start may take at most `TRY_START_SECONDS` (15 s) of the 30 s; a start that times out says "The server didn't start in time." (a timeout before the session is up, also inside an exception group), a call that times out "Stopped after 30 s: …". The timeout test runs with a 6 s limit (room to start), records the child's pid and process group as it is started, and asserts both are gone (and the process registry empty) before the fake API is released. `command_of`'s `ValueError` (a stored name or plan id the app doesn't make) is a 400 `TryRefused`, never a 500. At most 3 tries run at once across every server (`MAX_RUNNING`): a fourth is 409 "Too many tests running; try again in a moment".
12. **Review: the same gate through a run (patch 7).** `test_same_gate_run.py` now runs every kind as a real local stdio process (your server configured in the temp HOME's `~/.claude.json`; the found and official ones through the registry's test command stand-in for their package; the custom one the real template against the fake API): rejected (never offered or started), approved (started, its tools offered with its prefix), approved but denied by the managed policy (never started; listed as unavailable), and Stop & Undo mid-call (each kind's recorded process is stopped). An official server from the built-in list is normally hosted (no local process); the test gives it a package so every kind has a process to stop.
13. **Review: run view labels (patch 8).** The task list and the canvas say "existing" for your servers, "official" for a registry-origin server from the built-in list (`listed` and `official`, as Pre-Flight's "official: <Title>'s own server"), "found" for any other registry-origin server (as Pre-Flight's "found online"), and "custom". The frontend `ServerSummary` type now carries `official` and `listed` (the backend already sent them).
14. **Review: older and thinner records (patches 9, 11).** An MCP row of a plan from before Story 4.1a (no server record, but a name) is labelled "existing: your server" (it still isn't a `configured_server` row). A list server with no title is "official: <domain>'s own server"; an old plan's community server keeps "existing: found online, not installed" and its "No longer offered" note. Tests cover both.
15. **Review: number inputs (patch 10).** Number and integer fields are `type="text"` with `inputMode` "decimal"/"numeric", so what was typed reaches `toArguments` as is and a bad value is named ("limit: must be an integer"); the backend also refuses NaN and ±Infinity (`max: must be a number`). Further tests: a key sent in the query reaches only the query and is hidden from the result in every encoded form, the logs, Redis and files; a try after the plan's folder was swept writes `server.py` and `spec.json` again and works.

