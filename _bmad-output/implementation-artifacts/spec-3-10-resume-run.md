---
title: 'Story 3.10: Reopen and resume a run'
type: 'feature'
created: '2026-12-15'
status: 'done'
review_loop_iteration: 0
context: ['{project-root}/_bmad-output/implementation-artifacts/epic-3-context.md']
baseline_commit: 'be7a6aa27974b53985afec4d202dc64069c395b4'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Refreshing the page loses the run on screen, past runs cannot be opened, and a stopped, failed or interrupted run cannot continue even though its finished agents are paid for.

**Approach:** The open run is in the page address, and a Runs list opens any past run. Runs no longer expire. Resume turns an unfinished run into a new plan that keeps finished agents' results. That plan goes through Pre-Flight and starts as an ordinary new run, linked to the old one.

## Boundaries & Constraints

**Always:**
- A kept agent's result is reused: no Claude call, no new tokens. Its row says it came from the earlier run.
- Every agent that did not complete runs again from the start, including ones the user stopped.
- Before anything runs, the user sees which agents are kept and which will run, then approves access in Pre-Flight for the agents that will run only.
- Each agent records a fingerprint of every file it read. On resume, kept agents whose files changed or are gone are listed with those files, and can be ticked to run again (unticked by default). Running one again also runs every agent that depends on it.
- The original run is never changed, apart from a link to the run that continued it. A run can be continued once; after that it offers the newer run.
- The resumed run uses the model configured now.
- An agent's reply may use up to 64,000 tokens and 20 minutes (was 16,000 and 10; approved 2026-12-15 after a real agent hit the limit). A model with a lower maximum uses its own.
- A failed agent's row shows the tokens it used.
- The list and the reopened view read only the Redis mirror.
- Runs, their results and their plans are kept for good. Plans never started still expire after 24 hours, and engine checkpoints after 7 days. Runs saved before this story keep their old limit until resumed.

**Ask First:** Adding a dependency.

**Never:** Files or sharing (3.11), resuming automatically after a restart, deleting or renaming runs, continuing a half-finished reply.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Refresh | run open, active or finished | same run shown again, live if active | N/A |
| Open a missing run | address of a run no longer stored | clear message and a way back to a new task | no retry loop |
| Runs list | several runs | newest first: task, time, status, finished count | empty list says so |
| One unreadable run | bad data in one run | listed as unreadable; others unaffected | N/A |
| Resume a partly finished run | A completed; B stopped; C needs B | A kept; B and C run; B receives A's result | N/A |
| A's file changed | kept agent, file edited | A listed with the file; unticked, A is kept | N/A |
| Run A again | A ticked, B completed and depends on A | A and B both run | N/A |
| Run from before this story | no fingerprints recorded | kept; says changes cannot be checked | N/A |
| Nothing to resume | run active, or every agent completed | no Resume button | 409 `runs.not_resumable` |
| Plan no longer stored | original plan expired | no Resume; explains why | 409 `runs.not_resumable` |
| Resumed twice at once | two tabs press Approve & Run | one new run; both tabs open it | N/A |
| Redis down | list, reopen or resume | message with Try again | 503 `runs.store_unavailable` |

</frozen-after-approval>

## Code Map

- `backend/engine/plan_store.py` -- plans expire after 24 h; a started plan must last as long as its run. A resume plan also carries the source run and kept agents.
- `backend/engine/runs.py` `start_run` -- one run per plan (SET NX). Resume needs the same claim per source run.
- `backend/engine/dispatch.py` `execute_run` -- starts with empty `statuses`/`results`; pre-fill kept agents here and skip their calls.
- `backend/engine/agent_call.py` `build_user_message`, `_read_file` -- where files are read; record fingerprints.
- `backend/engine/mirror.py`, `models.py` -- run and agent records; `recovery.py` has the SCAN pattern for listing.
- `backend/brain/meta_planner/preflight.py` -- checklist and decisions; limit both to agents that will run.
- `frontend/app/page.tsx` -- plan and run state, header buttons, one overlay at a time.
- `frontend/components/run/RunStatusList.tsx` -- run view. `components/permission-manager/PermissionManagerDrawer.tsx` -- drawer pattern to reuse.

## Tasks & Acceptance

**Execution:**
- [x] `agent_call.py`, `dispatch.py`, `mirror.py`, `models.py` -- fingerprints; kept agents; link between runs.
- [x] `backend/engine/resume.py` (new), `plan_store.py`, `runs.py`, `preflight.py` -- what is kept, what runs, what changed; build and start the resume plan.
- [x] `gateway/main.py` -- `GET /api/runs`, `GET /api/runs/{run_id}/resume` (preview), `POST /api/runs/{run_id}/resume` (returns a plan).
- [x] Frontend -- run in the address; Runs drawer; Resume panel leading to Pre-Flight; "kept from earlier run" rows; links between runs.
- [x] Tests -- every matrix row, including a real-Redis check that two simultaneous resumes start one run, and browser tests with refresh and keyboard use.

**Acceptance Criteria:**
- Given a run with finished agents, when it is resumed, then Claude is called only for the agents listed as "will run".
- Given any stored run, when its address is opened in a new tab, then it is shown as it stands.

## Verification

- `cd backend && uv run pytest -q` with Redis running -- all pass
- `cd frontend && npx tsc --noEmit && npm run lint` -- clean
- `npm run test:e2e` with the dev app stopped -- all pass

## Suggested Review Order

**Resuming (backend)**

- Entry point: a resume is an ordinary plan plus a note of which agents are kept.
  [`resume.py:99`](../../backend/engine/resume.py#L99)

- Why each agent runs: not completed, chosen by the user, or depends on one that runs.
  [`resume.py:57`](../../backend/engine/resume.py#L57)

- New run, kept results and the link from the old run, saved all or nothing.
  [`mirror.py:152`](../../backend/engine/mirror.py#L152)

- Access is decided only for agents that will run; kept ones are added back after.
  [`runs.py:78`](../../backend/engine/runs.py#L78)

- Kept agents start out completed and make no Claude call.
  [`dispatch.py:140`](../../backend/engine/dispatch.py#L140)

- File fingerprints, for spotting changes since an agent read them.
  [`agent_call.py:170`](../../backend/engine/agent_call.py#L170)

**Pages**

- The open run lives in the page address.
  [`page.tsx:45`](../../frontend/app/page.tsx#L45)

- What is kept, what runs, and what changed.
  [`ResumePanel.tsx:26`](../../frontend/components/run/ResumePanel.tsx#L26)

- The list of past runs.
  [`RunsDrawer.tsx:32`](../../frontend/components/run/RunsDrawer.tsx#L32)

**Tests**

- Resume rules, races, failures partway, and older runs.
  [`test_resume.py:100`](../../backend/tests/engine/test_resume.py#L100)
