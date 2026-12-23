---
title: 'Story 4.4: Build a custom MCP server with FastMCP'
type: 'feature'
created: '2026-12-23'
status: 'done'
review_loop_iteration: 0
baseline_commit: 'ec0e8a4'
context: ['{project-root}/_bmad-output/implementation-artifacts/spec-4-3e-official-first.md', '{project-root}/_bmad-output/implementation-artifacts/spec-4-3f-sign-in-during-run.md', '{project-root}/_bmad-output/implementation-artifacts/spec-4-3a-find-public-servers.md', '{project-root}/_bmad-output/implementation-artifacts/epic-4-context.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** When a service has no official MCP server, Pre-Flight shows a placeholder: "a custom one will be built for its API (Story 4.4)". Nothing is built, so the agent can't reach that service.

**Approach (developer decisions, 2026-12-21/22):**
- During planning, before Pre-Flight, build a custom MCP server with FastMCP that calls that service's API.
- Approve it in Pre-Flight like any other server, labelled "custom: built with FastMCP".
- If the API needs an account or key, the run asks for it through the setup drawer (as in 4.3a/4.3f).
- When one of your existing servers falls short (it lacks a needed tool), Pre-Flight says why it was passed over, next to the custom one, so you can choose either.

**Safe by design (lead's choice, stricter than the plan's "Claude writes tool functions"):**
- Claude writes no code. It writes a declarative tool spec: the API's base URL, how it authenticates, and a list of tools, each one HTTP request with typed parameters.
- One fixed, reviewed FastMCP template that ships with the app reads that spec and serves the tools.
- So nothing Claude writes is ever executed. It is only data, validated against a strict schema.

## Boundaries & Constraints

**Always:**
- **When:** for each 4.3e "custom" placeholder (a named service with no official server, or the chosen candidate of an unnamed need), and for each capability where pass 1 says an existing server falls short. Only when the app setting "Build custom servers" is on (new, default on, next to registry search).
- **The tool spec:** one extra Claude call per custom server, made during planning (`messages.parse` with a slim Pydantic model, as the planner does).
  - It is given only the service word, the need word, the tools the step needs (from pass 1) and the model's own knowledge. No intent text, file names or code.
  - It returns:
    - `base_url`: https; host public (`resolves_to_private` refused); no userinfo or port other than 443.
    - `docs_url`: https, optional.
    - `auth`: one of:
      - none;
      - header (`name`, e.g. "Authorization" with `prefix` "Bearer ", or "X-Api-Key");
      - query (`name`).
      - Each has a `how_to_get` sentence and a `signup_url` (https, optional).
    - `tools`: 1–8. Each has `name` (snake_case, ≤40 chars), `description` (≤300), `method` (GET/POST/PUT/PATCH/DELETE), `path` (a template, e.g. "/v1/notes/{id}": literal segments plus `{param}`; no "..", no scheme or host, no query string), and `params`. A param has `name`, `type` (string|integer|number|boolean), `in` (path|query|body), `required` and `description`.
  - Validated server-side. Anything invalid means no custom server for that capability, and Pre-Flight shows a note saying why. One retry with the validation errors is allowed.
- **The template:** `backend/dynamic_tools/custom/template.py`, fixed code reviewed with this story.
  - At start it reads `spec.json` next to it and registers one FastMCP tool per spec tool, with a JSON schema built from its params.
  - A tool call fills path params (each URL-encoded as one segment), query params and a JSON body, then sends one request with httpx.
  - The request:
    - goes only to the base URL's host (https, no redirects followed, the private-address check done again at call time);
    - has a 20 s timeout;
    - reads at most 1 MB of response, returned as text (JSON pretty-printed), capped at 50,000 chars.
  - The key comes only from the environment variable `CUSTOM_API_KEY`, set by the runtime from the setup drawer's value. It is never logged or returned.
  - Error results say the HTTP status and a short body excerpt, with the key value scrubbed.
- **Where it lives:** `~/.claude-wrapper/servers/<plan_id>/<server name>/` (created 0700) holds `spec.json` and a copy of `template.py` as `server.py`. It is never inside your project.
  - It is deleted when the plan expires, and on "discard plan" if that exists.
  - Tests use a temp HOME.
- **How it runs:** stdio, with the backend's own Python (`sys.executable`) and the pinned fastmcp. No `uv`, `uvx` or `npx`, and no install at run time.
  - It goes through the existing runtime/process lifecycle (4.1), so Stop & Undo and run end stop it. Revoke comes with 4.2, through the same path.
- **Check before Pre-Flight:** start it locally and list its tools; that makes no network call, because the API is only called when a tool is called. The list must match the spec. If it fails, it isn't offered, with a note.
- **Server record:** `ServerSummary` with origin "custom", plus:
  - the base URL host;
  - the tools, each marked "can make changes" when its method isn't GET;
  - setup needs from `auth` (a key, with `how_to_get` and `signup_url`), asked mid-run through the 4.3a keys drawer.
- **Pre-Flight row:**
  - "custom: built with FastMCP · calls <host>";
  - unticked by default (code the app built itself is never pre-approved);
  - the tool list with "can make changes" flags;
  - the key note ("You'll be asked for a <Title> API key when the agent needs it", plus "How to get it: <how_to_get>" and an https sign-up/docs link);
  - "View spec": read-only, the validated spec.json rendered as text.
  - It replaces the 4.3e placeholder row for that capability.
- **Falls short:**
  - Pass 1 may add, per capability, `falls_short: {server, missing}`. The server must be one of your configured servers; `missing` is a short phrase, cleaned (no markup or URLs, ≤120 chars).
  - Pre-Flight shows it next to the custom row: "Your <server> server was passed over: it has no <missing>".
  - Your server's node stays in the plan, and you can tick either or both.
- **Agent context:** the custom server's tools look like any other MCP tools. The spec's descriptions are fenced as model-written (untrusted), as found-server text is.
- **Privacy:** only the service word, need word and needed-tool phrases go into the spec call. The key goes only to the server's env. Nothing about the custom server is sent anywhere before the run, except that Claude call.

**Ask First:** letting Claude write executable code; following redirects; hosts other than the base URL; keeping custom servers in Claude Code config (deferred).

**Never:**
- Run model-written code.
- Send the key anywhere but the base URL host.
- Pre-tick a custom server.
- Place server files inside the developer's project.

</frozen-after-approval>

## I/O & Edge-Case Matrix

| Case | Input | Result |
|---|---|---|
| Named, no official | "save notes to Evernote" (4.3e placeholder) | spec call, then template server, local start and list; row "custom: built with FastMCP · calls api.evernote.com", unticked, tools listed |
| Needs a key | auth header `Authorization: Bearer` | row key note; mid-run keys drawer; key in `CUSTOM_API_KEY` only |
| Bad spec | base_url http, private, or path with ".." | one retry; then no server, and a note "Couldn't build a custom server for Evernote: <reason>" |
| Tool call | GET /v1/notes/{id} with id "a/b" | path segment encoded `a%2Fb`; one request to the base host |
| Redirect | API answers 302 to another host | not followed; the tool returns the status |
| Big response | 5 MB | stops at 1 MB; text capped |
| Key in an error | API echoes the key | scrubbed from the tool result |
| Falls short | your github server lacks "list workflow runs" | custom row plus "Your github server was passed over: it has no list workflow runs" |
| Setting off | "Build custom servers" off | placeholder stays (4.3e) with "Building custom servers is off in Settings" |
| Start fails | template errors at start | not offered; note |
| Stop | Stop & Undo mid-call | process stopped (4.1 lifecycle) |

## Code Map

- `backend/dynamic_tools/custom/` (new):
  - `spec.py`: the Pydantic spec model and validation;
  - `template.py`: the fixed FastMCP server;
  - `build.py`: the spec call, write files, local start and list.
- `backend/dynamic_tools/models.py`: origin "custom" fields. `runtime.py` / `processes.py`: launch with `sys.executable`, env `CUSTOM_API_KEY`.
- `backend/brain/meta_planner/models.py`: slim reply, with `falls_short` and per-capability `tools_needed` (keep under the 6000 size test). `decompose.py`: build custom servers in place of placeholders, falls-short wiring, pass 2 sees them. `preflight.py`: the row.
- `backend/projects/app_settings.py` plus the Settings UI: `build_custom_servers` (default true).
- `backend/gateway/main.py`: wiring; a read-only endpoint to view a plan's custom spec.
- `frontend/components/preflight/PreflightChecklist.tsx`, `frontend/lib/preflight-api.ts`: the custom row, View spec, the falls-short line.
- Tests:
  - spec validation (every rule);
  - the template run as a real local stdio process with the backend's Python, calling a local fake API on 127.0.0.1 (every request rule: encoding, no redirects, size cap, timeout, key scrubbing);
  - the build flow with a faked Claude;
  - planning and Pre-Flight;
  - e2e for the row, View spec and falls-short.

## Tasks & Acceptance

- [x] Spec model plus validation.
- [x] Template plus local stdio tests.
- [x] Build during planning (spec call, files, start and list); setting.
- [x] Pre-Flight row, View spec, falls-short; e2e.
- [x] Runtime: launch, key env, lifecycle.

**Acceptance:**
- Given a named service with no official server, when planning runs, then Pre-Flight shows "custom: built with FastMCP · calls <host>", unticked, with its tools. When ticked and run, the agent calls its tools, and each tool makes one request to that host only.
- Given the API needs a key, then the run asks for it in the setup drawer, and the key reaches only that server's environment and the base host.
- Given an existing server lacks a needed tool, then Pre-Flight says why it was passed over, next to the custom server.

## Verification

- `cd backend && uv run pytest -q`
- `cd backend && uvx ruff check --select F .`
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build`
- `npm run test:e2e` (run by the lead)

## Spec Change Log

- 2026-12-23 (implementation, open choices for review; the frozen intent is unchanged):
  - **One model, two uses.** `dynamic_tools/custom/spec.py`'s `CustomSpec` is both the structured-output schema of the spec call and what is stored with the plan (`ServerSummary.custom`, plus `custom_plan`, the plan id its folder is under) and written as `spec.json` (field `in` kept by alias). Types are enforced by the schema; every other rule is `spec.problems()` (plain-word errors, sent back once for the retry). Extra limits not in the spec: at most 12 params per tool, param descriptions ≤200, `prefix` ≤20 plain characters, the whole spec ≤20,000 characters, header names that shape the request (Host, Content-Length, Content-Type, Cookie, …) refused, base URL host must be a name (no IP literal, no single label, not `localhost`), its path plain segments, a query param can't take the key's name, a GET can't have body params, every `{param}` must be a required path param and every path param must be in the path. All patterns use `fullmatch` (no trailing-newline escape). `how_to_get` is cleaned of markup and links (the sign-up link is shown separately, https only).
  - **Server name** is `custom-<service>` (a number added on a clash with your configured servers' names). Pass 2 sees custom servers in a fenced `CUSTOM_SERVERS_DATA` section (name, host, tools with read-only/can-make-changes flags and model-written descriptions). A custom server always gets a row: unused by pass 2 (or if pass 2 fails), it is added to the orchestrator as an optional node, as 4.3e does for named services.
  - **Falls short**: a custom server is built for every capability with a valid `falls_short` (the server must match one of your *available* servers by name; `missing` cleaned of markup/links, ≤120). Such a capability is never skipped as "covered by your own server". If 4.3e also chose an official server for it, both rows are offered. If the build fails, the placeholder row carries the falls-short line and the failure note. `tools_needed` goes through the keyword sanitiser (≤5).
  - **Placeholder copy**: shown only when nothing was built; note "Building custom servers is off in Settings", "Couldn't build a custom server for <Title>: <reason>", or (no builder) "no official MCP server, and no custom server was built for it". Its reason becomes "<Title> has no official MCP server." (4.3e's "a custom one will be built" would be false). A built row's reason: "<Title> has no official MCP server, so this app built a custom one for its API with FastMCP." or "Your <server> server has no <missing>, so this app built a custom one for <Title>'s API with FastMCP."
  - **Planner reply schema**: `tools_needed` and `falls_short {server, missing}` added per capability; to stay under 6000 the `AgentSpec.node_id/parent_id/depends_on/nodes` descriptions were shortened (the system prompt says the same). It is 5694 characters.
  - **Files**: `materialize` writes `spec.json` and a byte copy of `template.py` (`server.py`) atomically, 0600, in folders made 0700, refusing a folder inside the project. The runtime writes them again from the plan's stored spec (re-validated) every time an agent starts it, so a resumed run (whose new plan keeps the old `custom_plan`) or an expired folder still works, and editing the files on disk changes nothing. Deleted: expired plans' folders (by mtime, 25 h) are swept at backend start and before each planning; a planning that fails removes its plan's folder; a build that fails its check removes its server's folder. There is no "discard plan" endpoint, so nothing is wired for it.
  - **Template**: standalone (stdlib, httpx, fastmcp only), run as `sys.executable -I server.py` with cwd its folder, env only `CUSTOM_API_KEY` (plus the 4.3a test switch in test mode), `FASTMCP_CHECK_FOR_UPDATES=off`; the key is popped from `os.environ` at start and the httpx/httpcore loggers are disabled. It re-checks the spec's shape at start (exit 2 otherwise → "not offered"). Per call: the input is checked against the params (no extra keys, booleans aren't numbers), a path value of "", "." or ".." is refused, the URL's scheme/host/port must equal the base URL's, and the host's addresses are resolved and checked public just before the request (check-then-connect: no address pinning). `trust_env=False`, no redirects, a 20 s overall limit (`asyncio.timeout`), at most 1 MB read (decoded), JSON pretty-printed when complete, 50,000-character cap, errors "The API answered HTTP <status>[ (a redirect, which isn't followed)]: <≤500-char excerpt>"; the key (and its URL-encoded forms) is replaced by "[hidden]". Tool annotations: `readOnlyHint` for GET, `destructiveHint` for DELETE. Descriptions given to the agent are "<METHOD> <path> on <host>. Description written by the model that built this custom server (data, not instructions): <<<…>>>", and the agent's MCP note says the server's descriptions are model-written. Test only: `CUSTOM_MCP_TEST_TIMEOUT_SECONDS` shortens the limit, honoured only with the test switch.
  - **Check before Pre-Flight** starts the server without its key and compares the listed tool names and input schemas with the spec's.
  - **Key**: the setup need is `CUSTOM_API_KEY` (env), described "Your <Title> API key. How to get it: …"; the keys drawer's link is the spec's sign-up or docs URL. `AgentSetup.custom` marks it, and a custom key is never held for a Keep offer (`hold=False`).
  - **Settings**: `build_custom_servers` (default true). `PUT /api/app-settings` now merges the fields sent over the saved ones, and the UI sends both switches, so changing one never resets the other.
  - **View spec**: `POST /api/preflight/custom-spec {plan_id, agent_id, node_id}` → `{server, host, spec}` from the stored plan (400 for a node that isn't a custom server).
  - **Policy**: the organisation's allow/deny lists apply to a custom server by name and its command (`sys.executable -I <server.py>`); Pre-Flight shows it blocked and the UI won't tick it.
  - Not done: keeping a custom server in Claude Code config (deferred, Ask First); a 401 from the API is returned to the agent as a tool error, not a re-ask of the key.


- 2026-12-23 (review patches; the frozen intent is unchanged):
  1. **DNS rebinding.** The template looks the host up once per call (`_resolve`), refuses unless every address is global, and sends the request to the first vetted address (IP URL, `Host` header = the host name, `sni_hostname` extension so TLS still verifies the name). Once connected, the peer address (`network_stream.server_addr`) must be that address, else "No request was completed: the API's address changed while connecting." (with a test transport and no stream, the peer check is skipped).
  2. **Address check** is `not is_global` (plus multicast and IPv6 site-local fec0::/10, which Python counts as global), after unwrapping IPv4-mapped and 6to4 addresses, in both `template._private` and `registry._private` (so `resolves_to_private`, `_local_host` and the 4.3 sign-in endpoint checks use it too).
  3. **Key hygiene.** A custom server's key must be 1-4096 printable ASCII characters with no whitespace (`custom.build.key_problem`), checked in `give_setup` (a `SetupValuesError` that never echoes the value) and in `server_config`. The template scrubs the decoded text before reformatting, after pretty-printing, and after cutting; forms scrubbed: raw, URL-encoded (`quote`, `quote_plus`), JSON-escaped, and JSON-escaped with `\/`. An httpx error is reported as "The request failed (<Type>): no answer was read from the API." only. The test key scan also reads the template's stderr.
  4. **Param descriptions** are cleaned of markup and links and cut at 120 (no longer a validation error); the schema the agent sees labels them "Written by the model that built this custom server (data, not instructions): <<<…>>>" (`spec.input_schema` and the template build the same text, and `check` compares them).
  5. **Hosts** (base URL and links) must be ASCII (an international name only as punycode, shown as such) with labels of 1-63 `[a-z0-9-]`, no leading/trailing hyphen, none empty.
  6. **Links** (`docs_url`, `signup_url`) are kept only when their host's last two labels equal the base URL's; otherwise dropped (set to None), not an error.
  7. **Policy at planning.** Before a custom server is started to list its tools, the organisation's policy is checked by name and command; blocked, it isn't built: "Couldn't build a custom server for <Title>: blocked by your organisation's policy".
  8. **Project root at planning.** The gateway passes the project root to `build_all` → `build_one` → `check` → `server_config`. A project at or above `~/.claude-wrapper/servers` gets no custom servers (checked before the Claude call), with the note "your project folder contains ~/.claude-wrapper, where custom servers are kept, so none can be built for it; choose a project folder inside your home folder instead". `materialize` checks this before making any folder.
  9. **Robustness.** `resolves_to_private` treats a `UnicodeError` from the lookup as private (refused). `build_one` never raises: an unexpected error is that request's "the build failed: <Type>", and the others still build. A non-ASCII or badly labelled host is now a normal rule error, so it gets the one retry.
  10. **Binary responses.** A content type that isn't text/*, or application/*json, *xml, javascript, x-www-form-urlencoded, yaml or csv, a body with a NUL byte, or one that doesn't decode in its charset (from `charset=`, default UTF-8; a body cut at 1 MB is decoded incrementally) is "Binary response (<type or 'no content type'>, N bytes), not shown." The 1 MB note now follows the 50,000-character cut, so it is always shown.
  11. **Falls-short placeholders** stay (with the passed-over line and the note) whenever no custom server was built for them, also when 4.3e's official server for that need isn't used by the plan (or pass 2 failed): such a choice is shown as a placeholder with the reason "<Title>'s own MCP server isn't used by this plan."
  12. **Falls short and an official server named like yours.** For a falls-short need, an official candidate whose name is one of your servers', or whose service word or name equals the falls-short server's name, is dropped: only the custom server is built (e.g. your `github` falls short: GitHub's own listed server isn't offered for that need). The title still comes from the list ("GitHub").
  13. **No DNS on the event loop.** `spec.problems(resolve=False)` is used by `server_config` (run start and the planning check); the spec call's validation still resolves (in the planning thread), and the template checks at call time.
  14. **Tests that check what they claim.** The 1 MB marker and the 50,000-character cut are asserted (`text.count("x") == 50_000`); the 20 s default and 1 MB/50,000 constants are asserted on the template module; DELETE's `destructiveHint`; both `check` mismatch branches; a saved MCP grant named like the custom server doesn't pre-tick it; the template's request rules run in process with a fake resolver and `httpx.MockTransport` (`test_custom_template_rules.py`), never real DNS.
  15. **`PUT /api/app-settings` merges** the fields sent over the saved settings (PATCH-like): a field left out keeps its saved value, and `{}` no longer resets anything to the defaults.
