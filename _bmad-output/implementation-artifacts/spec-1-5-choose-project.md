---
title: 'Story 1.5a: Choose which project to work on (open, new, recent)'
type: 'feature'
created: '2026-12-20'
status: 'done'
review_loop_iteration: 0
baseline_commit: '76131d4f3bcf8bcef64b678570d30a652fbd0a0a'
context: ['{project-root}/_bmad-output/implementation-artifacts/epic-1-context.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** The app always works on the folder holding its own `.claude/`, fixed at startup, so plans, Settings, permissions and runs apply to the wrapper's repo, not the developer's project. Changing it needs an environment variable and a restart.

**Approach:** The developer chooses a project in the app:
- by opening an existing folder;
- by creating a new one;
- or from a list of recent projects.

The choice is remembered, shown in the header, and used by every feature. A run keeps the project it started in.

## Boundaries & Constraints

**Always:**
- **No project chosen:** a "Choose a project" screen replaces the task box. Every endpoint that needs a project returns 409 `project.not_chosen`. The app never falls back to its own repo. If it was launched from inside a folder that isn't its own repo, that folder may be offered as a suggestion.
- **The chooser offers:**
  - **Open a folder:** an existing folder.
  - **New folder:** a parent folder plus a name. The app creates it empty and refuses a name that already exists.
  - **Recent projects:** the last 10, most recent first. A recent project whose folder is gone is shown as missing and can't be opened.
- **Picking a folder:** wherever one is needed, a folder browser served by the backend (starts at home; folders only; hidden folders shown on request; at most 500 entries per folder) or a pasted absolute path.
- **Refused, with a clear message:** a missing or unreadable path, a file, or the app's own repo.
- **Broad folders:** choosing the home folder, `/`, or any folder above home first shows a warning ("Agents could request any file in it; Pre-Flight still asks for each one") and needs a confirm.
- **Remembered:** the current project and recent list are kept in `~/.claude-wrapper/projects.json`, written atomically, and survive restarts. They don't need Redis.
- **Header:** always shows the current project's name (full path on hover) and, read-only, its current git branch if any, with a "Change" button that opens the chooser.
- **Every feature uses the chosen project:** planning, Pre-Flight, Settings, permissions, saved runs, model resolution (its `.claude/`). The folder is resolved per request.
- **Runs:**
  - Each run stores the project it started in.
  - Resume, save, saved-run import and file-change checks use the run's own project, never the current one.
  - Switching projects never affects a run in progress.
  - The run list shows the current project's runs. Runs from before this change, which have no stored project, show in every project.
- `CLAUDE_WRAPPER_CLAUDE_DIR` still works as a test and override setting: when set, it is the project and the chooser is disabled.

**Ask First:** A new dependency. Any git command other than reading the current branch.

**Never:**
- Falling back to the app's own repo.
- Clone, branch switching or creation, and `git init`: these are Story 1.5b.
- Showing files in the browser.
- Moving or deleting the developer's folders.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| First launch | nothing remembered | chooser shown; Decompose unavailable | APIs 409 `project.not_chosen` |
| Open folder | existing readable folder | becomes current; added to recent; header shows it | N/A |
| Missing path | `/nope` | refused | "That folder doesn't exist." |
| App's own repo | wrapper repo path | refused | plain message |
| Broad folder | home directory | warning, then confirm | N/A |
| New folder | parent + "my-app" | created empty, opened | exists → refused |
| Restart | app restarted | same project shown | N/A |
| Switch mid-run | run executing in A, switch to B | run finishes in A; resume and save use A | N/A |
| Recent gone | folder deleted | shown as missing, not openable | N/A |
| Env override | `CLAUDE_WRAPPER_CLAUDE_DIR` set | that project; chooser disabled | N/A |

</frozen-after-approval>

## Code Map

- `backend/gateway/main.py`:
  - `DEFAULT_CLAUDE_DIR` :139-140 (import-time fallback to the app repo; remove)
  - `get_claude_dir` :143-145 (Depends; make it read the chosen project per request, raising 409 when none)
  - `get_model` :164
  - project-using endpoints: settings :420, :657, :667; grants :681-726; decompose :442 (`project_root` :458); preflight :473; start run :486 (:503); `open_run` :511 (`import_if_missing`); list runs :521; save :529-547; resume :550-573
  - CORS :121
  - add `/api/projects/*`: current, set, recent, browse, create
- New `backend/projects/` module:
  - `store.py` (`~/.claude-wrapper/projects.json`, atomic write)
  - `browse.py` (validation: absolute, `resolve()`, `is_dir`, readable, not the app repo `Path(__file__).parents[2]`, broad-folder check, 500-entry cap)
- Current branch for the header: reuse `backend/engine/git_state.py` `_git` :9-20 (`rev-parse --abbrev-ref HEAD`).
- `backend/engine/runs.py` `start_run` :60-171 (already captures `project_root` in `execute()` :139); `mirror.provision_run` :208-258 (store `project_root`); `import_run` :297-306; `Mirror.list_runs` :353-364 (filter by project).
- `backend/engine/resume.py` :53-55, :80-109 and `saved_runs.py` :45, :166, :360-398: use the run's stored project.
- Frontend:
  - `frontend/app/page.tsx` header :142-180 (brand :143-146; add project and branch with Change), `HomeContent` :44 (show the chooser when none), Decompose :208-215
  - new `components/project/ProjectChooser.tsx`, `FolderBrowser.tsx`, `BranchStep.tsx` (drawer pattern from `components/settings/SettingsDrawer.tsx` :39-139)
  - new `lib/projects-api.ts` (`apiFetch`, `API_BASE_URL` like `settings-api.ts:61`)
  - Next 16.3: check `frontend/node_modules/next/dist/docs/01-app` before any routing or layout change
- Tests:
  - `tests/api/test_claude_dir_config.py` (the fallback test becomes "no project → 409"; the env override still works)
  - backend tests already override `get_claude_dir` via `dependency_overrides`
  - `tests/conftest.py:208` sets HOME to a temp dir, so it isolates `projects.json`
  - e2e: Playwright sets `CLAUDE_WRAPPER_CLAUDE_DIR` (`tests/playwright.config.ts`, `tests/support/e2e-claude-dir.ts`), so existing specs keep a project. New chooser e2e specs need the override off, e.g. a second backend or a test-only reset endpoint, or mocking `/api/projects/*` with `page.route` as most specs already do.

## Tasks & Acceptance

**Execution:**
- [x] `backend/projects/` (store, browse) + `gateway/main.py` -- project endpoints; `get_claude_dir` per request with 409; no fallback.
- [x] `engine/runs.py`, `mirror.py`, `resume.py`, `saved_runs.py` -- store each run's project; resume, save and import use it; run list filtered by project.
- [x] `frontend` -- chooser (open, new, recent), folder browser, path field, broad-folder confirm, header project (and branch, read-only) and Change, Decompose gated.
- [x] Tests -- backend tests for every matrix row; e2e for the chooser, browser and header; existing suites still pass.

**Acceptance Criteria:**
- Given no remembered project, when the app opens, then the chooser appears and nothing can be planned until a project is chosen.
- Given a chosen project, when I plan, change Settings or manage permissions, then each uses that project's files and `.claude/`.
- Given a run started in project A, when I switch to B, then the run completes in A and its resume and save still use A.

## Design Notes

Store the project in a small file, not Redis: the app must start, and show the chooser, without Redis. A run stores its own project so resume and save stay correct across switches. Git actions (clone, branch step, create a repo) come in Story 1.5b, built right after this one.

## Verification

**Commands:**
- `cd backend && uv run pytest -q` -- all pass (Redis up for the integration tests)
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build` -- clean
- `npm run test:e2e` (repo root, nothing on 3000/8000) -- all pass
