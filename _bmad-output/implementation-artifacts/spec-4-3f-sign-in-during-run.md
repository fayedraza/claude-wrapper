---
title: 'Story 4.3f: Sign in, give a client ID, or paste a token during the run'
type: 'feature'
created: '2026-12-23'
status: 'done'
review_loop_iteration: 0
baseline_commit: 'f5185e3'
context: ['{project-root}/_bmad-output/implementation-artifacts/spec-4-3e-official-first.md', '{project-root}/_bmad-output/implementation-artifacts/spec-4-3d-official-servers.md', '{project-root}/_bmad-output/implementation-artifacts/spec-4-3a-find-public-servers.md', '{project-root}/_bmad-output/implementation-artifacts/spec-4-3b-keep-found-server.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Companies' own hosted MCP servers (Slack, Notion, Linear, GitHub…) need a browser sign-in, an app's client ID, or a personal token. Pre-Flight shows them but can't let you tick them, because the app can't do any of that yet.

**Approach (developer decision, 2026-12-22):** "warn the user during pre flight and when the time comes ask the user to create an account and give the info if needed for sign in."
- **Pre-Flight:** these servers become tickable, with a warning saying what will be needed and a sign-up link.
- **During the run:** when an agent first needs one of these servers, the agent pauses in the existing setup drawer (Story 4.3a's question-style drawer). The drawer says what to do:
  - **oauth** (the server lets apps register themselves): "Sign in to <Title>". A link opens the company's sign-in page in a new tab. After you approve, the run continues by itself.
  - **oauth-client** (the server needs your own app): "Create a <Title> app (no account? sign up at <signup_url>), add this redirect URL to it: <redirect URI>, then paste its client ID (and client secret, if it has one)". Password fields. Then the same sign-in link as oauth.
  - **token:** "Create a <Title> token (where: <docs/signup link>) and paste it". A password field. It is sent as `Authorization: Bearer <token>`.
- What you give or get (tokens, client secret) stays in memory for that run only. It never reaches Claude, Redis, logs, API responses, saved runs, `.mcp.json` or the screen.

## Boundaries & Constraints

**Always:**
- **Pre-Flight:**
  - List servers with auth oauth, oauth-client or token are tickable. They are ticked by default when chosen, as for auth "none" (4.3e rule: list servers only).
  - The row shows a warning, built from auth:
    - "You'll be asked to sign in to <Title> when the agent needs it."
    - "You'll be asked for a <Title> app's client ID and to sign in when the agent needs it."
    - "You'll be asked for a <Title> token when the agent needs it."
  - Plus the sign-up link (4.3e).
  - Their tools are not listed before the run, so no call goes to the company before the run starts.
  - Remove the 4.3d/4.3e "can't do yet" block and refusal for list servers. A registry-only official server that turns out to need a sign-in during its tools listing keeps its 4.3d note but becomes tickable too, with the oauth warning.
- **Redirect URI:** `http://localhost:<backend port>/api/oauth/callback`, built from configuration (default 8000), never from request headers. It is shown in the oauth-client drawer with a copy button.
- **Flow (backend):**
  - Use the `mcp` SDK's `OAuthClientProvider` (mcp 1.29.1, `mcp.client.auth`) as the httpx auth for that server's remote transport.
  - Use an in-memory `TokenStorage` per (run, server, scope).
    - oauth: dynamic client registration (or the SDK's client metadata URL support, if it fits).
    - oauth-client: `set_client_info` with your client ID and secret.
  - `redirect_handler(url)`:
    - Checks the URL is https and that its host is the authorization server the SDK discovered.
    - Then puts the sign-in URL on the agent's setup pause (mirror field `sign_in_url`). It is shown as a button that opens it in a new tab with `rel="noopener noreferrer"`.
  - `callback_handler()` waits on a per-flow future keyed by the OAuth `state`.
  - `GET /api/oauth/callback?code=&state=`:
    - Resolves the future only for a known, pending state; anything else answers 400.
    - Answers with a tiny HTML page: "Signed in. You can close this tab."
    - Never echoes `code` or `state`, never logs them, and never redirects anywhere.
  - The wait for the sign-in has a 10-minute limit. On timeout, cancel, Stop or the run ending, the flow ends and the agent goes on without the server (same as "continue without it").
- **Token kind:** the pasted token goes into that server's remote headers as `Authorization: Bearer …`, kept like 4.3a credentials (memory only, shared by the run's agents).
- **Retries:** a rejected token or client ID (401/403 after sign-in) re-asks with an error, at most 3 times (as 4.3a). The SDK's refresh is used when a token expires mid-run.
- **Sharing:** every agent of the run waiting on the same (server, scope) is woken by one sign-in, as 4.3a does for keys.
- **Stop & Undo, revoke and run end:** pending flows are cancelled. Tokens, client info and futures for the run are dropped.
- **Keep offer (4.3b):** keeping a list server saves only its URL and transport to the Claude Code config (Claude Code does its own sign-in). Tokens and client secrets are never saved. The keep preview says "Claude Code will ask you to sign in."
- **Agent context:** Claude sees only that the server is available or that you went on without it. Never a URL with a code, never a token.

**Ask First:**
- Saving tokens anywhere beyond memory (keychain etc.).
- Using a port or host other than localhost for the callback.
- Contacting a company before the run starts.

**Never:**
- Put a token, client secret, authorization code or `state` in Redis, logs, API responses, the mirror, saved runs, Claude's context or `.mcp.json`.
- Follow or show a sign-in URL that isn't https on the discovered authorization server.
- Accept a callback for an unknown or finished state.

</frozen-after-approval>

## I/O & Edge-Case Matrix

| Case | Input | Result |
|---|---|---|
| oauth, signs in | agent connects; server 401s; DCR works; user opens link, approves | callback resolves; tokens in memory; agent continues with the server |
| oauth-client | Slack-like (no DCR) | drawer asks for client ID (+ optional secret) and shows the redirect URI; then the sign-in link; continue as above |
| token | GitHub-like | drawer asks for the token; Bearer header; agent continues |
| Wrong token | 401 after giving it | re-ask with "That token was rejected"; after 3 tries, go on without it |
| User skips | "Continue without it" | agent goes on without the server; others waiting on it too |
| Timeout | no callback in 10 minutes | flow ends; agent goes on without it; drawer says why |
| Bad callback | unknown state, or a repeated or old one | 400, no effect |
| Sign-in URL off-host | redirect_handler gets http or a host other than the authorization server | refused; agent goes on without it with an error |
| Two agents, one server | both wait | one sign-in wakes both |
| Stop mid-sign-in | Stop & Undo | flow cancelled; nothing kept |
| Keep after run | keep a list server | `.mcp.json` / local entry with the URL only; no token |
| Pre-Flight | Slack chosen | ticked, warning "You'll be asked for a Slack app's client ID and to sign in when the agent needs it." |

## Code Map

- `backend/dynamic_tools/oauth.py` (new): in-memory TokenStorage, flow registry keyed by state (per run), redirect/callback handlers, building the `OAuthClientProvider`, cleanup per run.
- `backend/dynamic_tools/runtime.py` / `discovery.py` (remote transports): pass the auth for list servers needing oauth, plus Bearer headers for token.
- `backend/dynamic_tools/credentials.py`: client info and tokens per run (memory), cleanup.
- `backend/engine/dispatch.py` (`setup_needed`), `engine/models.py` (`AgentSetup`: kind, sign_in_url, redirect_uri, signup_url, docs), `engine/mirror.py`, `engine/stop.py` (`give_setup` for client ID/secret/token; cancel flows on stop).
- `backend/gateway/main.py`: `GET /api/oauth/callback`, wiring the callback URL from config.
- `backend/brain/meta_planner/preflight.py`, `official_list.py`: tickable with warnings; remove the blocks/refusals.
- `backend/dynamic_tools/keep.py`: URL-only keep for list servers.
- `frontend` setup drawer component (find where 4.3a's setup drawer lives) and `PreflightChecklist.tsx`: the three kinds, the sign-in button, copyable redirect URI, password fields, warnings.
- Tests: a local fake OAuth authorization server plus an MCP server requiring Bearer (starlette on a local port, as other local test servers), DCR and pre-registered paths, the token path, the callback endpoint, timeouts (fake clock or short configurable limit), cleanup; e2e for the drawer kinds with the backend faked (tests/support/live-run.ts patterns).

## Tasks & Acceptance

- [x] Pre-Flight tickable with warnings; blocks removed.
- [x] OAuth flow (DCR and client ID) with the callback endpoint, limits and cleanup.
- [x] Token kind.
- [x] Setup drawer UI for the three kinds; e2e.
- [x] Keep offer for list servers is URL-only.

**Acceptance:**
- Given Slack is approved in Pre-Flight, when the agent first needs it, then the drawer asks for a Slack app's client ID (showing the redirect URI to add), then offers a sign-in link. After signing in, the agent continues using Slack's tools, and no token appears anywhere but memory.
- Given a GitHub-like token server, when you paste a token, then the agent uses it as a Bearer header, and a rejected token re-asks.
- Given you don't finish signing in within 10 minutes, then the agent goes on without that server and says so.

## Verification

- `cd backend && uv run pytest -q`
- `cd backend && uvx ruff check --select F .`
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build`
- `npm run test:e2e` (run by the lead)

## Spec Change Log

- 2026-12-23 (implementation, open choices for review):
  - **Sign-in link in the mirror is this app's own link, not the company's URL.** The company's authorization URL carries the OAuth `state`, which the Never list forbids in the mirror and API responses. So `sign_in_url` is `http://localhost:<port>/api/oauth/sign-in/<random flow id>`; that endpoint answers 302 to the (checked, in-memory) authorization URL only while the flow waits, and 404 otherwise. The state therefore reaches only the browser, in that one redirect, as OAuth requires. The callback endpoint itself never redirects.
  - **Registry-only official server that asked for a sign-in:** "keeps its 4.3d note" is read as the note without "which this app can't do yet" (`sign_in_note`: "Needs an example.com sign-in"), plus the oauth warning (`sign_in_warning`). It is approved with `auth="oauth"` (set server-side in `apply_decisions` from the plan's stored sign-in set) and offers every tool it lists after the sign-in. It still never starts ticked (4.3e: only list servers do).
  - **Pre-Flight API shape:** `needs_sign_in` now means "signs you in during the run" (tickable); new `sign_in_warning`. `found-tools` still answers `needs_sign_in` (with the warning as `reason`) and the UI keeps the row ticked; a list server that signs you in is never sent to `found-tools` at all.
  - **Which failures retry and which go on without the server:** timeout, an off-host sign-in URL, a failure before the sign-in page (discovery, registration refused, connect), and a policy/install-spec block go on without the server at once. A refusal after the sign-in page (callback `error=`, token exchange refused, 401/403 right after) is a rejection: counted with 4.3a's `MAX_REJECTIONS` (3), and re-asked with the error; for oauth-client it re-asks for the client ID (the typed values are forgotten), for oauth it offers a new sign-in.
  - **Allowed sign-in hosts:** the hosts of the authorization server named in the protected resource metadata and of the metadata's `issuer`; the MCP server's own host only when no metadata was found. https only (test mode: http on 127.0.0.1 with the existing `CLAUDE_WRAPPER_TEST_REGISTRY_LOCAL_URLS=1` switch).
  - **Port configuration:** `CLAUDE_WRAPPER_BACKEND_PORT` (default 8000) for the redirect URI and sign-in link; never from request headers.
  - **Token storage across agents:** one in-memory state per (run, server, scope); each connection uses a provider subclass that reloads the shared tokens on every request and never starts a sign-in during an agent's call (a 401 there raises `SignInNeeded`, re-asked as a rejection). The SDK's refresh is used when a token has expired.
  - **Tokens/client details never held for Keep:** given with `hold=False`, dropped when the run ends (4.3b holds only 4.3a keys). Keep preview adds `sign_in_note` "Claude Code will ask you to sign in."; the entry is `type`/`url` only.
  - **Logs:** codes, states, tokens and client secrets are registered with scrubbing as they appear; a filter on `uvicorn.access` also hides any `/api/oauth/...?` query (covers a callback with an unknown state).
  - **Timeout message:** "you didn't finish signing in within 10 minutes" (shown in the agent's server problems; the drawer closes as the agent goes on).
  - Not done: a registry-only official server that was never listed in Pre-Flight but answers 401 at run time still follows 4.3a (a server problem), not a sign-in.


- 2026-12-23 (review patches):
  1. **Login CSRF.** `/api/oauth/sign-in/<id>` is single use and sets a random per-flow nonce cookie (`cw_sign_in_<flow id>`, HttpOnly, SameSite=Lax, Path=/api/oauth, lasting the sign-in limit). The callback resolves only with the matching cookie (constant-time compare); otherwise it answers 400 and the sign-in keeps waiting for the real browser. The 302 from `/api/oauth/sign-in/<id>` necessarily carries the OAuth `state` to the browser: OAuth needs it there, and it is the only place `state` leaves memory. The access-log filter also hides sign-in link ids. Choice: once the link is opened it can't be reopened. A tab closed by mistake means waiting for the limit or choosing "continue without it".
  2. **Allowed hosts.** The host the metadata was fetched from is allowed: the protected resource metadata's authorization server, else the MCP server's own host. A self-declared `issuer` on another host is ignored (RFC 8414 §3.3). The hosts of the authorization, token and registration endpoints are allowed only when the metadata's issuer is on the host it came from. The off-host test now fails for the host reason: an https page whose metadata isn't validated.
  3. **Endpoints.** Every request the SDK makes for a sign-in, other than the MCP request itself, must be https (test switch: http on 127.0.0.1), have no userinfo and resolve to a public address (`registry.resolves_to_private`). Any request that isn't a GET may only go to the allowed hosts. Those requests carry the code and verifier, the refresh token, the client secret or the registration. Otherwise the request is never sent and the flow fails: the agent goes on without the server, with the reason. `sign_in_url_ok` has the same private-address check.
  4. **After the run.** `_Storage.set_tokens` / `set_client_info` store nothing for a sign-in that is no longer tracked. A provider whose sign-in ended sends nothing but the MCP request, so it can't re-register.
  5. **Client ID kept.** Only a refused client forgets the client ID (and, for a registered app, its registration). That covers `invalid_client` / `unauthorized_client` from the authorization page, and a 401 or `invalid_client` from the token endpoint. A denied consent, a 401 right after the exchange, an expired token or a failed refresh keep the client and ask for a new sign-in. The dispatch `SetupRejected` loop does the same. Messages: "<Title> didn't accept that client ID …: check it and give it again" (asked: the client ID); "<Title> didn't complete the sign-in (…): sign in again" (asked: a sign-in).
  6. **Auth method.** Chosen once the metadata is known (at the sign-in page): `client_secret_post` if listed or if nothing is listed, else `client_secret_basic` if listed; `none` without a secret.
  7. **Refresh token.** A refresh response without a refresh token keeps the old one.
  8. **One refresh at a time.** A per-sign-in lock is held around refresh and store. The shared tokens are re-read inside it, so the second agent reuses the first one's refresh. Tested with rotating refresh tokens and two agents.
  9. **Second sign-in in one flow** (a 403 `insufficient_scope` step-up): the flow fails cleanly with "<Title> asked for more access during the sign-in than this app can ask for", and the agent goes on without the server.
  10. **Sign-in lost during a call.** When a server asks for a sign-in during an agent's call, the sign-in is forgotten. A tool call waiting on it ends at once (also for SSE, which would otherwise wait until the tool timeout), with the error "The <Title> sign-in expired; you'll be asked to sign in again." The next start asks for a new sign-in.
  11. **Keep.** oauth: URL only, with "Claude Code will ask you to sign in." token: `headers: {"Authorization": "Bearer ${<SERVICE>_TOKEN}"}` in both places, with a note naming the variable (e.g. `SLACK_TOKEN`). oauth-client: URL only, with "Claude Code will need your <Title> app's client ID when you sign in." No values are ever saved.
  12. **Port.** The redirect URI is logged at start. There is a warning when uvicorn's `--port` (read from the command line, the only place it can be detected) differs from `CLAUDE_WRAPPER_BACKEND_PORT`. Documented in the README.
  13. **Callback page.** Now says "Finishing the sign-in — go back to the app."; the drawer shows the outcome.
  14. **Token pause.** "Where to create it" uses a new optional list field `token_url`. It is left unset for GitHub: no token page is cited in the code base. So only the sign-up line shows, once.
  15. **Revoke (Story 4.2).** There is no mid-run server revoke yet. `oauth.cancel_server(run_id, key)` ends that server's sign-in flow, drops its tokens and client details, and wakes its waiting agents. Story 4.2 must call it, as `oauth.end_run` does for a whole run.
  16. **Tests.** The 600 s default and the "10 minutes" wording are asserted. `oauth.warning` is removed; the test uses `official_list.sign_in_warning_for`. New scans: secrets after Stop and in Redis during the flow (state, nonce, secret); the runs list and the events stream; `.mcp.json` and `~/.claude.json` for token and oauth-client keeps. Also tested: the app's lifespan installs the log filter, and "continue without it" wakes every agent waiting on the server.
