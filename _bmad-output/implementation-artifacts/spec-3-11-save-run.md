---
title: 'Story 3.11: Save a run as files you can find and share'
type: 'feature'
created: '2026-12-15'
status: 'done'
review_loop_iteration: 0
context: ['{project-root}/_bmad-output/implementation-artifacts/epic-3-context.md']
baseline_commit: 'af95b8dbf9dd343c40e50d30379c450fd479719a'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Runs live only in one machine's Redis. They can't be read outside the app, kept in the project, or given to a teammate.

**Approach:** "Save run" writes a finished run to a visible project folder as Markdown for people and one JSON file for the app. Saved runs found in the project appear in the Runs list, where they can be opened and resumed like any other, even with nothing in Redis.

## Boundaries & Constraints

**Always:**
- Layout, at the project root:
  - `claude-wrapper-output/index.md` lists every saved run, newest first, with links
  - `claude-wrapper-output/runs/<date>-<task>/` holds `run.md`, `agents/<agent>.md` and `run.json`
- `run.md` and the agent files read well on their own, in an editor or on GitHub.
- Before writing, the user sees the folder, the files and their sizes, and every likely secret found, with the agent it is in. Likely secrets are replaced with a marker unless the user unticks that.
- Saving again updates the same run's folder. A different run never overwrites it.
- The app never commits, pushes, or changes `.gitignore`. It says the files are ready to commit.
- The Git commit is recorded when a run starts, with whether there were uncommitted changes. Older runs say it is unknown.
- `run.json` is untrusted: size-limited, checked against a strict versioned schema, shown only as text. It holds no approvals and no engine checkpoints. Nothing outside `claude-wrapper-output/` is read or written, including through links or agent names.
- If a run is both saved and in Redis, the Redis copy is used.
- Resuming a saved run asks for access again and uses this user's configured model.
- Saved runs are left out of what the planner reads about the project.

**Ask First:** Adding a dependency. Saving automatically.

**Never:** Saving an active run, deleting saved runs, any Git command that changes something, uploading anywhere.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Save | finished run | folder written, index updated, path shown | N/A |
| Save again | same run | same folder updated, removed agents' files cleaned up | N/A |
| Same date and task | another run has that folder | new folder ending in `-2` | N/A |
| Likely secret | a result contains a key or password | flagged, replaced by default; original run unchanged | N/A |
| Active run | still executing | no Save button | 409 `runs.not_saveable` |
| Folder not writable, disk full | save | nothing half-written replaces a good copy | clear message |
| Opened elsewhere | saved run, nothing in Redis | listed as "saved", opens in full | N/A |
| Resumed elsewhere | unfinished saved run | kept results used; new run in this Redis | N/A |
| Changed files | teammate's code differs | listed as changed, as in 3.10 | N/A |
| Broken or tampered file | bad JSON, wrong types, unsafe names, too large | listed as unreadable with the reason | others unaffected |
| Newer format | higher version | "saved by a newer version" | others unaffected |
| Redis down | open the list | saved runs listed, with a note that others can't be loaded | N/A |

</frozen-after-approval>

## Code Map

- `backend/engine/mirror.py` -- `read_run`, `list_runs`, `_provision_resumed` (links the source in Redis; a file-only source must be added there first).
- `backend/engine/resume.py` -- reads the source run through `Mirror`; needs one way to load a run from Redis or files.
- `backend/engine/runs.py` `start_run` -- where the Git commit is recorded.
- `backend/gateway/main.py` -- `claude_dir.parent` is the project root; run endpoints.
- `backend/brain/meta_planner/decompose.py:48` `_SKIP_DIR_NAMES` -- exclude the output folder.
- `backend/brain/meta_planner/secret_files.py` -- matches file names only; content patterns are new.
- `backend/brain/settings_router/router.py:96` `sanitize_slug` -- folder names.
- `frontend/components/run/{RunStatusList,RunsDrawer,ResumePanel}.tsx` -- Save panel beside Resume; "saved" label.

## Tasks & Acceptance

**Execution:**
- [x] `backend/engine/saved_runs.py` (new) -- schema, preview, secret scan, safe atomic write, Markdown, index, reading and validation.
- [x] `mirror.py`, `models.py`, `runs.py`, `resume.py` -- Git commit; load from Redis or files; add a file-only run to Redis when it is opened or resumed.
- [x] `decompose.py` -- leave out the output folder.
- [x] `gateway/main.py` -- `GET` and `POST /api/runs/{run_id}/save`; saved runs in the list, the run view and its live updates.
- [x] Frontend -- Save panel with preview; "saved" label and reasons in the list.
- [x] Tests -- every matrix row; a round trip into an empty Redis; unsafe names and links; browser tests with keyboard use.

**Acceptance Criteria:**
- Given a saved run copied to another project with an empty Redis, when it is opened and resumed, then only its unfinished agents call Claude.
- Given any saved folder, when it is read on GitHub, then the task, outcome and every agent's result are understandable without the app.

## Verification

- `cd backend && uv run pytest -q` with Redis running -- all pass
- `cd frontend && npx tsc --noEmit && npm run lint` -- clean
- `npm run test:e2e` with the dev app stopped -- all pass

## Suggested Review Order

**Saving (backend)**

- Entry point: snapshot, hide secrets, then create or update the run's folder.
  [`saved_runs.py:350`](../../backend/engine/saved_runs.py#L350)

- A new folder is built out of sight, so a failure leaves nothing behind.
  [`saved_runs.py:369`](../../backend/engine/saved_runs.py#L369)

- What counts as a secret. Every pattern is bounded, so odd text can't stall the backend.
  [`secret_scan.py:16`](../../backend/engine/secret_scan.py#L16)

**Opening files from someone else**

- The strict format every `run.json` must match.
  [`saved_runs.py:86`](../../backend/engine/saved_runs.py#L86)

- Reading one safely: no links, limited size, no secrets in the log.
  [`saved_runs.py:145`](../../backend/engine/saved_runs.py#L145)

- A run only saved as files is added to Redis when opened; an existing one is never touched.
  [`mirror.py:190`](../../backend/engine/mirror.py#L190)

- The one place every run page loads a saved run.
  [`main.py:496`](../../backend/gateway/main.py#L496)

**Page**

- Preview, possible secrets, and where it was saved.
  [`SavePanel.tsx:18`](../../frontend/components/run/SavePanel.tsx#L18)

**Tests**

- Round trip into an empty Redis, tampered files, links, and failed saves.
  [`test_saved_runs.py:353`](../../backend/tests/engine/test_saved_runs.py#L353)
