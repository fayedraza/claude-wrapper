---
title: 'Fix: pre-run token, time and cost estimates that match real runs'
type: 'bugfix'
created: '2026-12-20'
status: 'done'
review_loop_iteration: 0
baseline_commit: '2f6d1014f791eb093e8ef48b8481344be7ab515a'
context: ['{project-root}/_bmad-output/implementation-artifacts/spec-2-3-flight-path-cost-estimate.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** On a real run, the pre-run estimate was 2–44x too low on tokens and 10–60x on time. The total cost was also wrong, because it priced every token at Sonnet's input rate. The estimate only adds up the size of an agent's context topics. It leaves out everything else an agent is sent, everything it writes (reasoning included), and that agents run in parallel.

**Approach:** Replace Story 2.3's estimate with a deterministic formula that copies how the engine builds each call. Input is the fixed overhead, plus the context, plus the estimated output of the agents it depends on. Output is a fixed allowance per agent type, set from recorded runs. Time is derived from input and output. Cost uses the configured model's own input and output prices. Run-level time follows the longest dependency chain, not the sum.

## Boundaries & Constraints

**Always:**
- Deterministic: the same plan, project and model always give the same estimate. There is no LLM call and no learning from history (human decision).
- Tokens: count `ceil(chars / 3)`, because newer models' tokenizer gives about 30% more tokens than chars/4.
- Per-agent input:
  - System prompt and message framing: one fixed figure.
  - The intent, and the agent's id, type and responsibility.
  - For each required `codebase_file` node, and each `local_docs` node whose `source_ref` resolves to a file: the file, capped at the engine's 20,000 chars. A binary or missing file counts as a one-line note. Every other node costs a flat 500.
  - For each direct dependency: its estimated output.
  - Dependency results and files together are capped at the engine's 120,000 chars.
  - The engine's caps are imported, not copied.
- Output allowance per task_type:
  - research 4,000
  - plan 8,000
  - build 28,000 (human decision after the recorded-run test, was 35,000)
  - test 35,000
  - review 16,000
  - coordinate 6,000
  - document 8,000
  - missing type (older plans) 8,000
- Expected output scales with the context the agent keeps (human decision): allowance × (0.5 + 0.5 × kept ÷ planned).
  - "kept" and "planned" are the token costs of the agent's required nodes, after and before Pre-Flight decisions.
  - An agent with no required nodes, or with nothing rejected, gets the full allowance, so plan-time estimates are unchanged.
  - Dependents count this scaled output.
- Time: input / 2,000 tok/s + output / 130 tok/s (human decision: fitted over all recorded runs, was 120) + 1.5 s per required `mcp` node.
- Cost: input × the model's input price + output × its output price, from a price table:
  - Opus 5.5: $4 / $20
  - Opus 5 and 4.5–4.8: $5 / $25
  - Sonnet 5.5 and 5: $2 / $10
  - Sonnet 4.6 / 4.5: $3 / $15
  - Haiku 5.5: $0.10 / $0.50
  - Haiku 4.5: $1 / $5
  - An unknown model uses Opus 5.5's prices.
  - The model is the one the run would use (the same resolution as the gateway's).
- Aggregates:
  - Tokens and cost are sums.
  - Duration is the longest path through `depends_on`, in the backend and in the frontend's run telemetry alike.
- Recompute every agent, in dependency order, wherever estimates are computed today: plan, Pre-Flight decisions and resume. In resume, a kept agent counts as a dependency with its real result's length.
- Stale "input-only" or "placeholder rate" comments and copy are corrected.

**Ask First:** Changing the allowances or rates beyond what the recorded-run test needs. Showing a warning or cap when a run goes over its estimate.

**Never:**
- An LLM call or Anthropic token-counting API call to estimate.
- New `SavedAgent` fields, or a saved-run format bump.
- Changing what the engine sends.
- Dropping required nodes.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Recorded runs | fixture `recorded_runs.json` (every recorded run) re-estimated | every completed agent within 0.33x–3x of its actual tokens and time; median ratio 0.8–1.25x; each completed run's total within 0.5x–2x; speeds within 15% of a least-squares fit over the runs | N/A |
| No required nodes | agent with no nodes | overhead + output allowance, not 0 | N/A |
| Fan-in | C depends on A and B | C's input includes A's and B's output estimates | N/A |
| Huge file | 2 MB required file | counted at the 20,000-char cap | N/A |
| Many deps | results exceed 120,000 chars | input capped there | N/A |
| Parallel agents | A, B independent, C after both | run duration = max(A,B) + C, not A+B+C | N/A |
| Node rejected in Pre-Flight | A loses half its context tokens; B depends on A | A's output = 0.75 × allowance; B's input drops by 0.25 × A's allowance; run totals drop | N/A |
| Every node rejected | A keeps none of its required nodes | A's output = 0.5 × allowance | N/A |
| Model | Sonnet 5.5 configured | cost at $2 / $10 | N/A |
| Unknown model | `claude-foo` | Opus 5.5 prices | N/A |
| Resume | kept agent with a 40K-char result | dependent counts ~13.3K tokens for it | N/A |

</frozen-after-approval>

## Code Map

- `backend/brain/meta_planner/flight_path.py`:
  - constants :41-61
  - `_node_token_cost` :94 (reads the whole file and ignores `local_docs`; fix)
  - `select_flight_path` :156 sees only one agent: keep path selection there, and move estimating into a plan-wide pass (new `estimate.py`)
  - `resolve_under_project` :64 is reused
- `decompose.py`:
  - `decompose_task(..., model)` :310
  - per-agent call :412
  - after `_check_acyclic` :427, run the plan-wide estimate
  - aggregate sum :431-441
  - prompt line telling Claude to ignore estimates :125
- `preflight.py`: `_apply_to_agent` :228 and `apply_decisions` :233 have no model. Add a `model` parameter and pass it from `runs.py:78` (`start_run` has `ResolvedModel`) and from the preflight endpoint. Aggregate sum :290.
- `engine/resume.py` `agents_to_run` :110-122: kept agents are dropped from the list, so pass their result lengths.
- Model resolution: `brain/claude_model.py` `resolve_model_with_source` :159; `DEFAULT_MODEL` :50; aliases :52.
- Engine caps: `engine/agent_call.py` `MAX_FILE_CHARS` :60, `MAX_EMBEDDED_CHARS` :63, `build_user_message` :425 (the shape to copy).
- Models: `meta_planner/models.py` estimate fields :165-220, `TaskType` :107 (Optional :132). No new LLM-visible fields.
- Frontend:
  - `lib/telemetry.ts` header :1-8 (stale) and run sum :138, :165, which becomes the longest path
  - `lib/meta-planner-api.ts` :53-71 comments
  - `ProposedAgentList.tsx` :79-90, :134
  - `engine/models.py` :168 comment
- Tests:
  - `tests/brain/meta_planner/test_flight_path.py` (14 tests pin old constants; rewrite the estimate parts)
  - `test_decompose.py` :639-648, :682-687 (the 0 case)
  - `test_preflight.py` :201-246
  - `test_gateway_endpoints.py` :356
  - `engine/test_telemetry.py` :70-90, :179-201
  - `test_resume.py` :120
  - e2e `telemetry.spec.ts` run-level duration, which changes with the longest path
  - fixture: `tests/brain/meta_planner/fixtures/recorded_runs.json` (all 9 recorded runs; check only completed, non-reused agents)
- `_bmad-output/implementation-artifacts/deferred-work.md` :171 (flat-sum duration): mark it resolved.

## Tasks & Acceptance

**Execution:**
- [x] `backend/brain/meta_planner/estimate.py` (new) + `flight_path.py` -- the plan-wide estimate (input, output, time, cost, price table, longest path) -- one place for the formula.
- [x] `decompose.py`, `preflight.py`, `engine/runs.py`, `engine/resume.py`, gateway call sites -- call it with the model and kept results; remove the three copied aggregate sums.
- [x] `frontend/lib/telemetry.ts` + comments/copy -- run duration by longest path; correct the stale text.
- [x] Tests -- `test_estimate.py` covers every matrix row (including the recorded run); update the pinned tests listed above.

**Acceptance Criteria:**
- Given the recorded run's plan, when it is estimated, then the run's total estimated tokens are within 2x of the 364K actually used (previously 18K).
- Given any plan, when Pre-Flight shows it and the run starts, then the per-agent and run estimates shown are the same figures the live telemetry compares against.

## Design Notes

Output allowances are medians from 22 completed Opus 5.5 agents, rounded up because underestimating is the riskier direction. The input rate is high because reading input is fast, so time is almost entirely writing; recorded writing speeds were 106–133 tok/s.

## Verification

**Commands:**
- `cd backend && uv run pytest -q` -- all pass
- `cd frontend && npx tsc --noEmit && npm run lint && npm run build` -- clean
- `npm run test:e2e` (repo root, dev app stopped) -- all pass

## Suggested Review Order

**The formula**

- Entry point: one plan-wide pass in dependency order — input, output, time, cost, run totals.
  [`estimate.py:261`](../../backend/brain/meta_planner/estimate.py#L261)

- What one agent is sent: overhead, framing, files and notes, dependencies' output, engine caps.
  [`estimate.py:185`](../../backend/brain/meta_planner/estimate.py#L185)

- Output allowances per agent type, set from recorded runs.
  [`estimate.py:50`](../../backend/brain/meta_planner/estimate.py#L50)

- Reading and writing speeds, fitted over every recorded run.
  [`estimate.py:67`](../../backend/brain/meta_planner/estimate.py#L67)

- Rejected context lowers expected output by up to half; dependents count the smaller figure.
  [`estimate.py:176`](../../backend/brain/meta_planner/estimate.py#L176)

- Prices per model; unknown models use Opus 5.5's.
  [`estimate.py:71`](../../backend/brain/meta_planner/estimate.py#L71)

- Run time is the longest dependency chain, since independent agents run in parallel.
  [`estimate.py:236`](../../backend/brain/meta_planner/estimate.py#L236)

**Where estimates are computed**

- Plan: estimated after the dependency check, with the configured model.
  [`decompose.py:427`](../../backend/brain/meta_planner/decompose.py#L427)

- Pre-Flight: every agent re-estimated against the original plan.
  [`preflight.py:301`](../../backend/brain/meta_planner/preflight.py#L301)

- Resume: reused agents count at their real result length.
  [`resume.py:109`](../../backend/engine/resume.py#L109)

- Starting a run passes the original plan as the baseline.
  [`runs.py:86`](../../backend/engine/runs.py#L86)

- Engine caps shared by the engine and the estimate.
  [`prompt_limits.py:6`](../../backend/brain/meta_planner/prompt_limits.py#L6)

**Live view**

- Run telemetry's expected time follows the same longest chain.
  [`telemetry.ts:124`](../../frontend/components/run/telemetry.ts#L124)

**Tests**

- Speeds checked against a least-squares fit over all recorded runs.
  [`test_estimate.py:104`](../../backend/tests/brain/meta_planner/test_estimate.py#L104)

- Every recorded agent within range; no overall bias; completed runs within 2x.
  [`test_estimate.py:120`](../../backend/tests/brain/meta_planner/test_estimate.py#L120)

- Pre-Flight rejections shrink the agent and its dependents.
  [`test_estimate.py:390`](../../backend/tests/brain/meta_planner/test_estimate.py#L390)
