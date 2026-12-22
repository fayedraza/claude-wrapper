---
title: 'Story 4.3a: Find a public MCP server for a missing capability'
type: 'feature'
created: '2026-12-21'
status: 'done'
review_loop_iteration: 0
baseline_commit: 'ba5bdc8386180f0ebc313cb76cf8ff200d34cfef'
context: ['{project-root}/_bmad-output/implementation-artifacts/epic-4-context.md', '{project-root}/_bmad-output/implementation-artifacts/spec-4-1a-real-mcp-servers.md', '{project-root}/_bmad-output/implementation-artifacts/spec-4-1b-agents-call-tools.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** When none of the developer's own MCP servers fits a task (e.g. Pokémon card prices), the plan simply goes without, though public servers exist for it.

**Approach:**
- The planner names the capabilities it's missing as short keywords. The app searches the official MCP Registry for them and re-plans with the matches.
- Pre-Flight shows each found server, unticked, with who publishes it, how it runs, and a warning when it needs an API key or account.
- If approved, the server is installed or connected at the exact version shown, for that run only.
- When a server needs a key, the agent pauses in the amber drawer and asks for it in a password field that never reaches Claude.

"Keep this server" is Story 4.3b.

## Boundaries & Constraints

**Always:**
- **Setting:** "Search the MCP Registry" is **on by default** (developer decision, 2026-12-21). It's switched in Settings and stored in `~/.claude-wrapper/settings.json`, written atomically.
- **Search:**
  - **Pass 1:** the planner (with the developer's servers, as in 4.1a) also returns `missing_capabilities`, at most 5 keywords. Each is sanitised to `[a-z0-9 -]` and at most 40 characters.
  - **Searching:** only when the setting is on and there are keywords. Each keyword is searched at `https://registry.modelcontextprotocol.io/v0/servers?search=<keyword>`, in parallel, with 5 s per request and 10 s overall.
  - **What's sent:** only the keywords; never the intent, file names or code.
  - **Matches kept:** latest versions only, runnable ones only (an npm, pypi or oci package with stdio transport, or a streamable-http or sse remote). At most 5 per keyword and 10 overall.
  - **Pass 2:** a second planner call lists them in a separate fenced, untrusted-data section, "Servers found online (not installed)": name, description, how it runs, and whether it needs setup. The planner may propose them; each proposed found server's MCP node carries a short `reason` from the planner (at most 200 characters, cleaned): which missing capability it covers and what the agent will use it for. A proposed server matching neither list is dropped, as in 4.1a.
  - **No change:** with no keywords, no matches, or the registry unreachable, only pass 1 is used. Pre-Flight notes "Couldn't search the MCP Registry" when it was unreachable.
- **The plan carries, server-side and never from the client:**
  - for each found server: origin `registry`, scope `run`;
  - an install spec: registry name, exact version, and either the package (type, identifier, version) or the remote URL and type;
  - the names and descriptions of the env vars and headers it requires;
  - its publisher and repository URL;
  - no tools.
- **Pre-Flight row:**
  - the label "existing: found online, not installed", always unticked;
  - no saved-grant match;
  - **why it's needed** (developer decision, 2026-12-21): "Needed for: <missing capability> — <agent>: <the planner's reason>";
  - **what it says it does:** the registry description (cleaned and capped), labelled "From the MCP Registry:";
  - publisher, repository link, version, and "Runs on your machine (npm/pypi/docker)" or "Hosted at <host>";
  - "Its tools are listed when it starts. Approving lets the agent use any of them.";
  - for local packages: "Runs third-party code on your machine with your permissions.";
  - when setup is required: "⚠ Needs <VAR> — <description>. You'll be asked for it during the run." Each credential is listed by name, never a value.
- **Ticking lists its tools** (developer decision, 2026-12-21): ticking a found server in Pre-Flight is the approval to run its code.
  - A keyless found server is then started or connected straight away from the fixed templates (15 s timeout, own process group, stopped after listing). Its real tools appear in the row with "can make changes" flags, and the developer can untick individual tools before Approve & Run.
  - Only the ticked tools are offered at run time, as for the developer's own servers. A tool that later shows up under a new name isn't offered.
  - A found server that needs a key can't be started in Pre-Flight. Its row keeps "Its tools are listed when it starts. Approving lets the agent use any of them." It lists and offers all its tools after the mid-run key prompt.
  - Unticking a server before listing finishes cancels the listing and stops the process.
- **Nothing runs unticked:** a found server is never installed, started or contacted until the developer ticks it.
- **Running a found server:**
  - The `ServerConfig` is built server-side from fixed templates only:
    - npm: `npx -y <pkg>@<ver>`
    - pypi: `uvx <pkg>==<ver>`
    - oci: `docker run -i --rm -e VAR… <image>:<ver>`
    - remote: the URL, with type http or sse
  - Identifier and version are checked against strict patterns, and the spec is re-validated against the stored plan.
  - The organisation's policy lists apply.
  - All tools listed at start are offered, flagged "can make changes" from their annotations.
  - Process groups, the leftover-process record, scrubbing and the call cap all work as in 4.1b.
- **Mid-run setup pause:**
  - **When:** before an agent's call starts, if one of its approved found servers needs credentials not yet given for this run.
  - **The pause:** the agent is set to `waiting_input` with a `setup` field: server, `needs` (name and description per credential) and links (repository, website). No Claude call is made for it.
  - **The drawer's setup framing** (amber) says what to create and where, with one password field per credential. Its actions are "Continue" and "Continue without this server", plus Stop.
  - **Where values go:**
    - only into the run's in-memory credential store and that server's env or headers;
    - never into Redis, the mirror, logs, responses, plans, saved runs, or Claude;
    - registered with scrubbing;
    - cleared when the run ends or is stopped. A resumed run asks again.
  - **Continuing without the server:** marks it unavailable for the run (`unavailable_servers`, `server_problems`), and the agent continues.
  - **Key rejected:** if the server fails to start with the given credentials, the agent pauses again with "<server> didn't start with that key: <scrubbed reason>".

**Ask First:** A new dependency (httpx is already used through mcp; pinning it directly is fine). Saving any found server or credential to disk (that's 4.3b).

**Never:**
- Starting or contacting a found server before the developer ticks it.
- Sending the intent or any project content to the registry.
- Taking a command from Claude or the client.
- Writing to Claude Code config (4.3b).
- Credentials in any store but memory.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Missing capability found | planner names "pokemon cards"; registry has `pokemon-tcg-mcp` | pass 2 proposes it; Pre-Flight row unticked, labelled, with why it's needed, the registry description, publisher and repo | N/A |
| No reason given | planner omits `reason` | row shows the missing capability and agent, with "No further reason given" | N/A |
| Setting off | switch off | no registry call; pass 1 only | N/A |
| Registry down | timeout or 5xx | plan from pass 1; "Couldn't search the MCP Registry" | N/A |
| Keywords only | intent "build Pokémon trade app for Bob" | the registry request contains only sanitised keywords | N/A |
| Needs key | `PTCG_API_KEY` required | Pre-Flight warning; mid-run setup pause; the key reaches only the server's env | N/A |
| Continue without | at the setup pause | server unavailable; agent continues | N/A |
| Bad key | server fails to start | setup pause again with the scrubbed reason | N/A |
| No setup needed | keyless npm package | starts on approval; all its tools offered | N/A |
| Hosted server | remote URL | connected at run time | auth failure → setup pause if it declared credentials, else a server problem |
| Not approved | left unticked | never installed or started | N/A |
| Ticked, keyless | ticked in Pre-Flight | started, tools listed with flags; untick a tool → not offered at run time | start failure → "Couldn't start: …" on the row, can untick |
| Bad package spec | identifier or version fails the patterns | never offered (dropped at search) | N/A |
| Policy blocks it | denied by managed list | not started; problem recorded | N/A |
| Secret never leaves | sentinel key | absent from Claude requests, Redis, the API, logs and saved runs | N/A |
| Resume | resumed run | asks for the key again | N/A |

</frozen-after-approval>

## Code Map

- `backend/brain/meta_planner/decompose.py`:
  - `decompose_task` :431 (pass 1 and the conditional pass 2);
  - `_mcp_servers_section` :228 (add a found-servers section with its own fence), with `_data_text` :220 and caps :211;
  - `_match_server` :277 and `_attach_mcp_servers` :289 (a second `found` dict);
  - prompt mcp rule :119-123.
- `backend/brain/meta_planner/models.py`: `PlannerOutput` :237 gains `missing_capabilities`; `Node` gains an optional planner-written `reason` (MCP nodes only, cleaned and capped server-side); `Node.mcp_server` :93.
- `backend/dynamic_tools/models.py`:
  - `ServerScope` :16 gains `run`;
  - `ServerSummary` :45 gains `origin`, `install`, `setup_needs`, `publisher`, `repo_url`;
  - `ServerConfig` :82.
- New `backend/dynamic_tools/registry.py`: search (httpx, injectable client), filtering, spec validation, templates to `ServerConfig`.
- New `backend/dynamic_tools/credentials.py`: the per-run in-memory store; clear on run end and stop; scrub registration.
- `backend/dynamic_tools/runtime.py`:
  - `ToolBox._resolve` :388: a registry-origin branch builds from the install spec plus the stored credentials; policy check;
  - `_choose_tools` :512: all tools for registry origin.
- `backend/engine/dispatch.py`: the setup check before `call_agent`; the `waiting_input` write with `setup` (mirror field like `question` :582); `await_decision` without appending a Turn; re-loop; failed-start-with-credentials re-pause.
- `backend/engine/stop.py` `_resume` :271 is reused by a new credentials action. `backend/gateway/main.py`:
  - `POST /api/runs/{run_id}/agents/{agent_id}/setup` with `{server, scope, values | skip}`, never echoing values;
  - `GET`/`PUT /api/app-settings`;
  - decompose :666 runs the search between passes, with errors caught like `_servers_for_planning` :652.
- `backend/engine/models.py` `RunAgentView` gains `setup`. `backend/brain/meta_planner/preflight.py`: `PreflightItem` :63 gains the found-server fields; label constant :51; skip the re-check and grants for registry origin; never pre-approved.
- New `backend/projects/app_settings.py`, modelled on `projects/store.py` (flock, atomic write, `.bad`).
- Frontend:
  - `PreflightChecklist.tsx` :42, :438, :463 (row and warnings);
  - `components/run/AgentDrawer.tsx` `framingOf` :36 (setup framing, password inputs, Continue / Continue without);
  - `components/settings/SettingsDrawer.tsx` (a switch with `role="switch"`);
  - `lib/preflight-api.ts`, `runs-api.ts`, new `lib/app-settings-api.ts`.
- Tests:
  - registry via `httpx.MockTransport`;
  - real FastMCP servers from `tests/dynamic_tools/conftest.py`, with a local "package" stand-in through a test-only template override (`CLAUDE_WRAPPER_TEST_REGISTRY_COMMAND`), never real npx in tests;
  - a sentinel test like `test_secrets_never_leave.py`;
  - `test_decompose_mcp.py`, `test_preflight_mcp.py`;
  - e2e `preflight.spec.ts`, `question.spec.ts`-style setup drawer, Settings switch.

## Tasks & Acceptance

**Execution:**
- [x] `registry.py`, `credentials.py`, `app_settings.py` + models -- search, specs, templates, the memory store, the setting.
- [x] `decompose.py` + `main.py` -- `missing_capabilities`, conditional pass 2, unreachable handling, settings endpoints.
- [x] `preflight.py` + `PreflightChecklist.tsx` -- found-server rows and warnings.
- [x] `runtime.py`, `dispatch.py`, `stop.py`, `mirror.py`, `models.py` + `AgentDrawer.tsx` -- run found servers, setup pause and endpoint, re-pause on a bad key, skip.
- [x] Tests -- every matrix row; keywords-only request; secret-never-leaves; the setting persists.

**Acceptance Criteria:**
- Given a task needing Pokémon card data and no matching server of my own, when I plan, then Pre-Flight offers a public Pokémon server, unticked, with why it's needed, what it says it does, its publisher, how it runs, and any key it needs.
- Given I approve a server that needs a key, when its agent starts, then the run pauses and asks me for the key, and the agent uses the server once I give it, without the key ever reaching Claude.

## Design Notes

Two planner passes run only when something is missing, so ordinary plans cost the same as before. Found servers live in the plan, which is safe because the plan never holds a command or a secret; the command is rebuilt from fixed templates at run time.

## Verification

**Commands:**
- `cd backend && uv run pytest -q` -- all pass (Redis up)
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build` -- clean
- `npm run test:e2e` (repo root, nothing on 3000/8000) -- all pass

## Spec Change Log

- 2026-12-21, after review: the developer clarified that ticking a found server in Pre-Flight should start it and list its tools (the earlier answer "start it after approval in pre-flight"). Amended "Ticking lists its tools" in the frozen section. KEEP: registry search, the second pass, the setup pause and credential store, the fixed templates, and every warning already built.
