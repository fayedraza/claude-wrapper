---
title: 'Story 1.5b: Clone a repo, choose a branch, create a repo (project chooser)'
type: 'feature'
created: '2026-12-20'
status: 'done'
review_loop_iteration: 0
baseline_commit: '7035b07d2f7bf41323e1594668ace08514fe234e'
context: ['{project-root}/_bmad-output/implementation-artifacts/spec-1-5-choose-project.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Story 1.5a lets the developer open or create a folder. They still have to clone a repo, pick its branch, or `git init` a new project in a terminal before the app can use it.

**Approach:** The chooser gains three git actions, each run only when the developer asks, with their own git setup:
- clone a repo into a folder;
- a branch step when the chosen project is a git repo: keep, switch, or create a branch;
- an option to create a repo for a new folder, or for an existing folder that isn't a git repo.

## Boundaries & Constraints

**Always:**
- **Your git setup:** git runs with the developer's own configuration: SSH keys, credential helper, `user.name`/`user.email`. `GIT_TERMINAL_PROMPT=0` (and `GIT_ASKPASS` unset) so git never waits on a prompt. Credentials are never asked for, stored, logged or shown.
- **Clone a repo:**
  - a URL plus a parent folder picked with the same browser or path field as 1.5a;
  - the name defaults from the repo and can be edited;
  - accepted URLs are `https://`, `ssh://` and `user@host:path` only;
  - the target must not exist, or be an empty folder;
  - the cloned folder (parent + name) goes through 1.5a's checks: not inside the app's repo, and a broad result needs a confirm. A broad *parent* such as home is fine (developer decision, 2026-12-20).
- **While cloning:**
  - progress is shown ("Cloning…" with git's progress line), and Cancel stops git and removes the partial folder;
  - it times out after 10 minutes (the partial folder is removed);
  - on failure, git's error message is shown in plain text and the partial folder is removed;
  - on success, the clone becomes the current project, then the branch step follows.
- **Branch step:** shown after opening or cloning a git repo, and from the header's branch label.
  - **Lists:** local branches, then remote branches not yet local (marked "remote"). The current one is preselected.
  - **Remote list:** the app never fetches, so above the remote branches it notes: "Remote branches as of your last fetch; they may be out of date. Run `git fetch` in your terminal to refresh."
  - **Keep:** the current branch.
  - **Switch:** to a local branch, or to a remote one, which creates the local tracking branch.
  - **Create:** a new branch from the current one, named by the developer and checked with `git check-ref-format --branch`; an existing name is refused.
  - **Uncommitted changes:** changes to tracked files (modified or staged) block switch and create; untracked files don't, and if git itself refuses because a switch would overwrite an untracked file, its reason is shown (developer decision, 2026-12-20). Blocked actions are refused with a plain explanation ("This folder has uncommitted changes. Commit or stash them in your terminal first."). Keep is still allowed. The app never stashes, discards or commits.
  - **Detached HEAD:** shown as "No branch (detached)"; switching to a branch is allowed when the folder is clean.
  - **During a run:** if a run is executing in this project, switch and create show a warning first and need a confirm: "A run is using this project. Agents that haven't started yet will read files from the new branch. Switch anyway?"
- **Create a repo:** offered for a new folder (a checkbox in the new-folder form, on by default, with the note "Creates a git repo in the new folder (no commit). Uncheck to skip.") and for an opened folder that isn't a git repo (a "Create a git repo here" button).
  - It runs `git init` with the developer's default branch setting. It makes no commit.
  - A folder already inside a git repo (a parent is a repo) doesn't get the offer; the chooser says which repo it belongs to.
- Every git command has a timeout (10 minutes for clone, 15 seconds for the others), is cancellable where long, and reports stderr on failure.
- The header updates to the new branch after a switch or create.
- **Test mode:** `CLAUDE_WRAPPER_TEST_ALLOW_FILE_URLS=1` also allows `file://` clone URLs, for tests only. When it's on, the backend logs a warning at startup and the chooser shows a banner: "Test mode: file:// clone URLs are allowed."

**Ask First:** A new dependency. Any git command beyond clone, branch list, switch, create and init (no fetch, pull, push, stash or commit).

**Never:**
- Storing, prompting for or logging credentials.
- Auto-committing, stashing, discarding or pushing.
- Running git in the background without the developer's action.
- Changing the branch of a project with a run executing without the developer confirming the warning.
- Deleting anything except a clone's own partial folder.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Clone | https URL + parent | progress → current project → branch step | N/A |
| Private repo, git set up | ssh URL, keys present | clones using the developer's keys | N/A |
| Auth fails | private https, no helper | git's error shown, folder removed | no prompt, no hang |
| Bad URL | `file:///x`, `ftp://…` | refused | "Only https, ssh or git@ URLs." |
| Target exists | non-empty folder | refused before cloning | plain message |
| Cancel | mid-clone | git stopped, folder removed | N/A |
| Timeout | over 10 min | stopped, folder removed | timeout message |
| Switch, clean | pick `dev` | checked out; header `dev` | N/A |
| Switch to remote | `origin/feature` | local tracking branch created and checked out | N/A |
| Switch, dirty | uncommitted changes | refused; current kept | plain reason |
| Create branch | `feature/x` | created from current, checked out | invalid or existing name → refused |
| Run executing | switch or create | warning, then confirm; switches only on confirm | N/A |
| Detached HEAD | — | "No branch (detached)"; switching allowed if clean | N/A |
| New folder + repo | checkbox on | folder created, `git init` | git missing → folder kept, error shown |
| Existing non-git folder | "Create a git repo here" | `git init` | N/A |
| Folder inside a repo | subfolder of a repo | no init offer; shows the parent repo | N/A |
| Git not installed | any git action | clear message: git isn't available | N/A |

</frozen-after-approval>

## Code Map

- `backend/engine/git_state.py`:
  - `_git` :9 swallows errors and has a 3 s timeout; keep it for reads only
  - `current_branch` :34 (header label; detached → "HEAD" today; show "No branch (detached)")
- New `backend/projects/git_ops.py`:
  - `run_git(root, *args, timeout)` returns stdout/stderr, with `GIT_TERMINAL_PROMPT=0` and `GIT_ASKPASS` removed
  - `is_repo`, `repo_root` (`rev-parse --show-toplevel`), `is_dirty` (`status --porcelain`)
  - `list_branches` (`for-each-ref refs/heads refs/remotes`)
  - `switch` (`switch` / `switch --track`), `create_branch` (`check-ref-format --branch`, `switch -c`), `init`
  - clone as a cancellable job: `Popen` with `--progress`, stderr read line by line, a job id, a 10-min timeout, and cleanup of the partial folder
- `backend/projects/browse.py`:
  - reuse `check_project` :90, `needs_confirm` :104 and `create_folder` :149 (add `init_repo`)
  - URL validation lives with clone
- `backend/gateway/main.py` project endpoints :969-1026; add:
  - `POST /api/projects/clone` → job id
  - `GET /api/projects/clone/{id}` → progress, state
  - `DELETE /api/projects/clone/{id}` → cancel
  - `GET /api/projects/branches`
  - `POST /api/projects/branch` (`{name, create}`)
  - `POST /api/projects/init`
  - `create` gains `init: bool`
  - warn and require `confirm_running` for branch changes while a run of this project is executing (`Mirror.list_runs` filtered by `project_root` and status)
- Frontend:
  - `frontend/components/project/ProjectChooser.tsx` :38 (add Clone and "Create a git repo here", plus the checkbox in the new-folder form)
  - `FolderBrowser.tsx` :24 (reuse for the clone parent)
  - new `BranchStep.tsx` and `CloneForm.tsx`
  - header branch label in `frontend/app/page.tsx` opens the branch step
  - `lib/projects-api.ts` :72-100 (add clone, branches, branch and init calls; poll the clone job)
- Tests:
  - backend `tests/api/test_projects.py` already builds real repos in temp folders (:194, :324)
  - clone from a local bare repo through a test-only URL allowance (`CLAUDE_WRAPPER_TEST_ALLOW_FILE_URLS=1`), never in production
  - e2e `tests/e2e/project-chooser.spec.ts` mocks `/api/projects/*`

## Tasks & Acceptance

**Execution:**
- [x] `backend/projects/git_ops.py` + `browse.py` -- git commands, clone jobs, URL check, init.
- [x] `backend/gateway/main.py` -- clone (start, progress, cancel), branches, branch switch and create, init, the run-executing warning and confirm, the test-mode banner flag.
- [x] `frontend` -- CloneForm, BranchStep, the init offers, the header branch label opening the branch step.
- [x] Tests -- every matrix row on the backend (real git in temp folders; clone from a local bare repo); e2e for clone progress and cancel, the branch step and init.

**Acceptance Criteria:**
- Given a repo URL, when I clone it into a folder, then it becomes the current project and I'm asked which branch to use.
- Given a git project with uncommitted changes, when I try to switch branch, then the app refuses and changes nothing.
- Given a new folder, when "Create a git repo" is checked, then the folder is a git repo with no commits.

## Design Notes

Clone runs as a background job the page polls, because it can take minutes and must be cancellable. Everything else is a quick synchronous call with a short timeout. A test-only setting allows `file://` URLs, so clone can be tested against a local bare repo without the network; it's off unless that environment variable is set.

## Verification

**Commands:**
- `cd backend && uv run pytest -q` -- all pass (Redis up)
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build` -- clean
- `npm run test:e2e` (repo root, nothing on 3000/8000) -- all pass
