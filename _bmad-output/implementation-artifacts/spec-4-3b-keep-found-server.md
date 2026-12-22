---
title: 'Story 4.3b: Keep a found MCP server in your Claude Code config'
type: 'feature'
created: '2026-12-22'
status: 'done'
review_loop_iteration: 0
baseline_commit: '94c0cf5b98133c4000b64320029f4d87b4e97a34'
context: ['{project-root}/_bmad-output/implementation-artifacts/epic-4-context.md', '{project-root}/_bmad-output/implementation-artifacts/spec-4-3a-find-public-servers.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** A server found online (4.3a) is used for one run only, so the next plan has to find it again, list its tools again and ask for its key again.

**Approach:** After a run that used an approved found server, offer "Keep this server". It saves the server to the project's Claude Code config, either shared (`.mcp.json`) or just for the developer (local scope in `~/.claude.json`), so future plans list it as "existing: your server".

## Boundaries & Constraints

**Always:**
- **The offer:**
  - Shown when the run has finished (completed, failed or cancelled) and an agent used an approved found server that started at least once.
  - Shown once per server per run, on the run view, next to that server's name in the agent's details and in the run's summary area: "Keep pokemon-tcg in your Claude Code config".
  - Dismissable ("Not now"); dismissing it is remembered for that run.
  - Not offered when the same name already exists in the project's config (any scope); instead it says "<name> is already in your config".
- **The Keep dialog:**
  - **Choosing where:**
    - **"This project, shared (.mcp.json)":** the note says "Committed with the project; anyone who opens it can start this server."
    - **"Just me (local)":** the note says "Saved in ~/.claude.json for this project only."
  - It shows exactly what will be written, as a JSON preview, with credentials shown only as `${VAR}` or `••••`. Nothing is written until "Save".
- **What's written:**
  - The server's entry is built from the plan's install spec with the same fixed templates as at run time:
    - stdio: `command`/`args`;
    - remote: `type`/`url`.
  - The registry's fixed or default values are included. No secrets are taken from anywhere other than the developer.
  - **Project (`.mcp.json`):**
    - every credential is a `${VAR}` reference, never a value;
    - the server's name is added to `enabledMcpjsonServers` in `.claude/settings.local.json`, so Claude Code and this app start it;
    - if the name is in `disabledMcpjsonServers`, it's removed from there (developer decision, 2026-12-22); the preview shows this change before Save;
    - after saving, "Set PTCG_API_KEY in your environment before using it" is shown for each credential.
  - **Local (`~/.claude.json` → `projects["<abs project path>"].mcpServers`):**
    - **written by Claude Code itself** (developer decision, 2026-12-22): when the `claude` CLI is on PATH, run `claude mcp add-json --scope local <name> -` from the project folder with the JSON on stdin, so a running Claude Code can't undo it and the key never appears in the process list. If `claude` isn't installed, fall back to the locked, backed-up direct write, and the dialog says "Close open Claude Code sessions first, or they may undo this."
    - credential values are written as Claude Code does with `claude mcp add -e`;
    - values come from the run's credential store if still held (see next), otherwise from password fields in the dialog.
- **Credential hold:** a finished run's credentials stay in memory only for its Keep offer, at most 30 minutes after the run ends, then they're cleared. Dismissing, keeping, or the backend stopping clears them at once. A resumed run still asks again, as in 4.3a.
- **Safe writes:**
  - read-modify-write only the one server entry (and the one `enabledMcpjsonServers` entry), preserving every other key and the file's formatting style (indent);
  - the write is atomic (temp file plus rename) under a file lock, with a backup first: `.mcp.json.bak`, or `~/.claude-wrapper/backups/claude.json.<timestamp>`, keeping the last 5;
  - if the file changed since the dialog opened (mtime and hash), nothing is written and "Your config changed; review again" is shown;
  - a malformed target file is never overwritten: "Couldn't read <file>; fix it or save to the other place".
- **After saving:**
  - planning's server discovery cache is cleared, so the next plan sees it as "existing: your server" with its real tools;
  - the offer reads "Kept in <place>".
- **Credentials:** never logged, never returned by the API, never in Redis, saved runs, or Claude requests. The preview masks them.

**Ask First:** Writing any other file. Changing how 4.1a reads config.

**Never:**
- Writing a secret value into `.mcp.json`.
- Writing without the developer pressing Save.
- Removing or reordering other servers or keys.
- Keeping credentials beyond the 30-minute hold.
- Committing or pushing (the developer commits `.mcp.json` themselves).

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Keep, local, key held | finished within 30 min | entry with the key in `~/.claude.json`; next plan lists it as your server | N/A |
| Keep, local, key expired | after 30 min | dialog asks for the key | N/A |
| Keep, project | `.mcp.json` | `${PTCG_API_KEY}` reference; `enabledMcpjsonServers` updated; "Set PTCG_API_KEY…" | N/A |
| Keyless server | no credentials | written with no key fields | N/A |
| Name exists | already configured | no offer; "already in your config" | N/A |
| File changed meanwhile | mtime/hash differ | nothing written | "Your config changed; review again" |
| Malformed file | invalid JSON | nothing written | "Couldn't read …" |
| Other keys | rich `~/.claude.json` | all other keys unchanged; backup made | N/A |
| Not now | dismiss | offer gone for the run; credentials cleared | N/A |
| Server never started | skipped or failed at start | no offer | N/A |
| Secret never leaks | sentinel key | not in logs, API responses, Redis, saved runs, `.mcp.json`, or the preview | N/A |

</frozen-after-approval>

## Code Map

- `backend/dynamic_tools/credentials.py` (4.3a): add the post-run hold (30 min), clear on dismiss, keep or shutdown.
- `backend/dynamic_tools/registry.py`: the fixed templates. Reuse them to build the config entry; one function produces both the runtime `ServerConfig` and the saved entry.
- `backend/dynamic_tools/config.py`: how 4.1a reads `.mcp.json` and `~/.claude.json`, and the approval keys (`enabledMcpjsonServers` :335). The writer must produce what the reader accepts. Discovery cache: `discovery.clear_cache`.
- New `backend/dynamic_tools/keep.py`: offers (from the run view's agents, found servers that started), preview, write (lock, backup, atomic, mtime/hash check), name-exists check. Model the atomic and lock code on `projects/store.py` and `processes.py`.
- `backend/brain/settings_router/grants.py` `_write_settings` :63: how `.claude/settings.local.json` is written today; reuse it, or make it atomic for `enabledMcpjsonServers`.
- `backend/gateway/main.py`:
  - `GET /api/runs/{id}/keep-offers`;
  - `POST /api/runs/{id}/keep-offers/{server}/preview` with `{place}`;
  - `POST .../keep` with `{place, values?, expected_hash}`;
  - `POST .../dismiss`;
  - values are never echoed.
- `backend/engine/models.py`: no saved-run change (offers are derived).
- Frontend: `components/run/RunStatusList.tsx` (offer in the agent details and the run summary), new `components/run/KeepServerDialog.tsx` (drawer pattern), `lib/runs-api.ts`.
- Tests:
  - temp HOME and project; real `~/.claude.json`-shaped fixtures with many other keys;
  - the 4.1a config reader reads back what was written;
  - discovery lists the kept server as "your server" (using the test-registry command override from 4.3a);
  - a sentinel secret;
  - e2e: offer, dialog, preview masking, conflict and malformed messages.

## Tasks & Acceptance

**Execution:**
- [x] `keep.py` + `credentials.py` + `registry.py` -- offers, the credential hold, preview, safe write.
- [x] `gateway/main.py` -- endpoints.
- [x] Frontend -- offer, Keep dialog, preview, results.
- [x] Tests -- every matrix row; reader round trip; secret never leaks.

**Acceptance Criteria:**
- Given a finished run that used a found server, when I choose Keep → Just me, then my next plan lists that server as "existing: your server" with its tools, and I'm not asked for its key again.
- Given I choose Keep → This project, then `.mcp.json` holds the server with `${VAR}` references only, and Claude Code treats it as approved.

## Verification

**Commands:**
- `cd backend && uv run pytest -q` -- all pass (Redis up)
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build` -- clean
- `npm run test:e2e` (repo root, nothing on 3000/8000) -- all pass

## Spec Change Log

- 2026-12-22, after review: the local place is written through `claude mcp add-json` when available (a running Claude Code rewrites `~/.claude.json` and could drop a direct edit), and a shared keep re-enables a name found in `disabledMcpjsonServers`. KEEP: the offer flow, preview, safe project writes, the credential hold, and the sentinel tests.
- 2026-12-22, verification: `claude mcp add-json` accepts `-` to read the JSON from stdin, so the key is passed that way and never shows in the process list. The trade-off noted earlier no longer applies.
