"""Unit tests for `brain.meta_planner.estimate`: the plan-wide pre-run
token, time and cost estimate (I/O matrix of spec-estimate-accuracy)."""

import json
import statistics
from pathlib import Path

import pytest

from brain.meta_planner.estimate import (
    CHARS_PER_TOKEN,
    FLAT_NODE_TOKENS,
    INPUT_TOKENS_PER_SECOND,
    MCP_ROUND_TRIP_SECONDS,
    OUTPUT_TOKENS,
    OUTPUT_TOKENS_PER_SECOND,
    OVERHEAD_TOKENS,
    estimate_plan,
    prices_for,
    scaled_output,
)
from brain.meta_planner.models import AgentSpec, DagBlueprint, Node
from brain.meta_planner.preflight import PreflightDecision, apply_decisions
from brain.meta_planner.prompt_limits import MAX_EMBEDDED_CHARS, MAX_FILE_CHARS
from engine.timing import agent_timing

FIXTURE = Path(__file__).parent / "fixtures" / "recorded_runs.json"
NOWHERE = Path("/nonexistent")
MODEL = "claude-opus-5-5"


def _agent(node_id: str, depends_on=(), task_type="plan", nodes=(), responsibility="x") -> AgentSpec:
    return AgentSpec(
        node_id=node_id,
        parent_id=None if node_id == "main" else "main",
        responsibility=responsibility,
        task_type=task_type,
        depends_on=list(depends_on),
        nodes=list(nodes),
    )


def _plan(*agents: AgentSpec, intent: str = "i") -> DagBlueprint:
    return DagBlueprint(intent=intent, agents=list(agents))


def _by_id(plan: DagBlueprint) -> dict[str, AgentSpec]:
    return {a.node_id: a for a in plan.agents}


def _framing_tokens(agent: AgentSpec, intent: str = "i") -> int:
    chars = len(intent) + len(agent.node_id) + len(agent.task_type or "") + len(agent.responsibility)
    return -(-chars // CHARS_PER_TOKEN)


# ---- recorded runs -------------------------------------------------------------
# Every run recorded on the developer's machine (9 runs, Opus 5.5): plan shape
# plus real tokens and times, results and reasoning removed. The formula's
# speeds and allowances are checked against all of them, not one run.


def _seconds(agent: dict) -> float:
    """Working time: time waited on the developer is not the agent's work.
    Agents recorded before pauses were kept had none recorded."""
    assert agent["started_at"] and agent["finished_at"], f"{agent['agent_id']} has no start or finish recorded"
    timing = agent_timing(agent["started_at"], agent["finished_at"], agent.get("pauses", []), now=0)
    assert timing is not None, f"{agent['agent_id']} has an unreadable start"
    return timing.working


def _recorded_runs() -> list[tuple[dict, DagBlueprint]]:
    runs = []
    for run in json.loads(FIXTURE.read_text(encoding="utf-8"))["runs"]:
        recorded = run["agents"]
        root = next((a["agent_id"] for a in recorded if "main" in a["agent_id"]), recorded[0]["agent_id"])
        agents = [
            AgentSpec(
                node_id=a["agent_id"],
                parent_id=None if a["agent_id"] == root else root,
                responsibility=a["responsibility"],
                task_type=a["task_type"],
                depends_on=a["depends_on"],
                nodes=[Node(**n) for n in a["nodes"]],
            )
            for a in recorded
        ]
        runs.append((run, DagBlueprint(intent=run["intent"], agents=agents)))
    return runs


def _finished(run: dict) -> list[dict]:
    """Agents that ran to completion in this run (not reused from an earlier one)."""
    return [a for a in run["agents"] if a["status"] == "completed" and not a["kept_from"] and a["started_at"]]


def _compared() -> list[tuple[dict, AgentSpec]]:
    pairs = []
    for run, plan in _recorded_runs():
        estimated = _by_id(estimate_plan(plan, NOWHERE, run["model"]))
        pairs += [(a, estimated[a["agent_id"]]) for a in _finished(run)]
    return pairs


def test_the_recorded_runs_cover_enough_agents() -> None:
    assert len(_compared()) >= 20


def test_the_speeds_match_a_fit_over_the_recorded_runs() -> None:
    # Least squares, no intercept: seconds = input * a + output * b.
    rows = [(a["input_tokens"], a["output_tokens"], _seconds(a)) for a, _ in _compared()]
    s_ii = sum(i * i for i, _, _ in rows)
    s_oo = sum(o * o for _, o, _ in rows)
    s_io = sum(i * o for i, o, _ in rows)
    s_it = sum(i * t for i, _, t in rows)
    s_ot = sum(o * t for _, o, t in rows)
    det = s_ii * s_oo - s_io**2
    per_input = (s_it * s_oo - s_ot * s_io) / det
    per_output = (s_ii * s_ot - s_io * s_it) / det

    assert 1 / per_input == pytest.approx(INPUT_TOKENS_PER_SECOND, rel=0.15)
    assert 1 / per_output == pytest.approx(OUTPUT_TOKENS_PER_SECOND, rel=0.15)


def test_every_recorded_agent_is_estimated_within_range() -> None:
    for recorded, agent in _compared():
        actual = recorded["input_tokens"] + recorded["output_tokens"]
        assert 0.33 <= agent.estimated_tokens / actual <= 3, recorded["agent_id"]
        assert 0.33 <= agent.estimated_duration_seconds / _seconds(recorded) <= 3, recorded["agent_id"]


def test_the_recorded_agents_are_estimated_without_bias() -> None:
    pairs = _compared()
    tokens = statistics.median(e.estimated_tokens / (a["input_tokens"] + a["output_tokens"]) for a, e in pairs)
    seconds = statistics.median(e.estimated_duration_seconds / _seconds(a) for a, e in pairs)
    assert 0.8 <= tokens <= 1.25
    assert 0.8 <= seconds <= 1.25


def test_every_completed_recorded_run_is_estimated_within_2x() -> None:
    completed = [(run, plan) for run, plan in _recorded_runs() if run["status"] == "completed"]
    assert completed
    for run, plan in completed:
        estimated = _by_id(estimate_plan(plan, NOWHERE, run["model"]))
        fresh = [a for a in run["agents"] if not a["kept_from"]]
        actual = sum(a["input_tokens"] + a["output_tokens"] for a in fresh)
        total = sum(estimated[a["agent_id"]].estimated_tokens for a in fresh)
        assert 0.5 <= total / actual <= 2, run["run_id"]


# ---- per-agent input and output -------------------------------------------------


def test_agent_with_no_required_nodes_costs_overhead_and_output() -> None:
    agent = _agent("main", task_type="research")

    result = estimate_plan(_plan(agent), NOWHERE, MODEL).agents[0]

    input_tokens = OVERHEAD_TOKENS + _framing_tokens(agent)
    output = OUTPUT_TOKENS["research"]
    assert result.flight_path == []
    assert result.estimated_tokens == input_tokens + output
    assert result.estimated_duration_seconds == pytest.approx(
        input_tokens / INPUT_TOKENS_PER_SECOND + output / OUTPUT_TOKENS_PER_SECOND
    )
    assert result.estimated_tokens > 0


def test_missing_task_type_uses_default_allowance() -> None:
    agent = _agent("main", task_type=None)

    result = estimate_plan(_plan(agent), NOWHERE, MODEL).agents[0]

    assert result.estimated_tokens == OVERHEAD_TOKENS + _framing_tokens(agent) + 8_000


def test_non_file_nodes_cost_flat_and_mcp_adds_round_trips(make_node) -> None:
    nodes = [
        make_node("ctx", required=True),
        make_node("tool", required=True, source="mcp"),
        make_node("unused", required=False, source="mcp"),
        make_node("docs", required=True, source="local_docs", source_ref=None),
    ]
    bare = _agent("main", task_type="review")
    with_nodes = bare.model_copy(update={"nodes": nodes})

    before, after = (estimate_plan(_plan(a), NOWHERE, MODEL).agents[0] for a in (bare, with_nodes))

    assert after.estimated_tokens - before.estimated_tokens == 3 * FLAT_NODE_TOKENS
    assert after.estimated_duration_seconds - before.estimated_duration_seconds == pytest.approx(
        3 * FLAT_NODE_TOKENS / INPUT_TOKENS_PER_SECOND + MCP_ROUND_TRIP_SECONDS
    )
    assert after.flight_path == ["ctx", "tool", "docs"]


def test_a_server_summary_on_an_mcp_node_costs_the_same_and_is_kept(make_node) -> None:
    """Story 4.1a: the stored server summary doesn't change the estimate."""
    from dynamic_tools.models import ServerSummary, ServerTool

    summary = ServerSummary(name="github", scope="local", tools=[ServerTool(name="t", description="d" * 2000)])
    plain = _agent("main", task_type="review").model_copy(
        update={"nodes": [make_node("tool", required=True, source="mcp", source_ref="github")]}
    )
    with_summary = plain.model_copy(
        update={"nodes": [plain.nodes[0].model_copy(update={"mcp_server": summary})]}
    )

    before, after = (estimate_plan(_plan(a), NOWHERE, MODEL).agents[0] for a in (plain, with_summary))

    assert after.estimated_tokens == before.estimated_tokens
    assert after.nodes[0].mcp_server == summary


def test_codebase_file_and_resolving_local_docs_count_their_characters(tmp_path: Path, make_node) -> None:
    (tmp_path / "app.py").write_text("x" * 3000, encoding="utf-8")
    (tmp_path / "README.md").write_text("y" * 300, encoding="utf-8")
    nodes = [
        make_node("code", required=True, source="codebase_file", source_ref="app.py"),
        make_node("docs", required=True, source="local_docs", source_ref="README.md"),
    ]
    bare = _agent("main")
    with_files = bare.model_copy(update={"nodes": nodes})

    before, after = (estimate_plan(_plan(a), tmp_path, MODEL).agents[0] for a in (bare, with_files))

    assert after.estimated_tokens - before.estimated_tokens == pytest.approx(3300 / CHARS_PER_TOKEN, abs=1)


def test_huge_file_counts_at_the_engine_cap(tmp_path: Path, make_node) -> None:
    (tmp_path / "huge.py").write_text("x" * 2_000_000, encoding="utf-8")
    (tmp_path / "capped.py").write_text("x" * MAX_FILE_CHARS, encoding="utf-8")

    def estimate(ref: str) -> int:
        node = make_node("f", required=True, source="codebase_file", source_ref=ref)
        return estimate_plan(_plan(_agent("main", nodes=[node])), tmp_path, MODEL).agents[0].estimated_tokens

    assert estimate("huge.py") == estimate("capped.py")


@pytest.mark.parametrize("source", ["codebase_file", "local_docs"])
@pytest.mark.parametrize("ref", ["missing.py", "../outside.py", "foo\x00bar", "x" * 300, "binary.bin"])
def test_binary_or_missing_file_counts_as_a_one_line_note(tmp_path: Path, make_node, ref: str, source: str) -> None:
    (tmp_path / "binary.bin").write_bytes(b"\x00" * 50_000)
    node = make_node("f", required=True, source=source, source_ref=ref)
    bare = _agent("main")

    before = estimate_plan(_plan(bare), tmp_path, MODEL).agents[0].estimated_tokens
    after = estimate_plan(_plan(bare.model_copy(update={"nodes": [node]})), tmp_path, MODEL).agents[0].estimated_tokens

    note = f"### {ref}\n(not readable: missing or outside the project, so not included)"
    assert after - before == pytest.approx(len(note) / CHARS_PER_TOKEN, abs=1)


def test_unrequired_file_is_not_counted(tmp_path: Path, make_node) -> None:
    (tmp_path / "app.py").write_text("x" * 30_000, encoding="utf-8")
    node = make_node("f", required=False, source="codebase_file", source_ref="app.py")
    bare = _agent("main")

    before, after = (
        estimate_plan(_plan(a), tmp_path, MODEL).agents[0].estimated_tokens
        for a in (bare, bare.model_copy(update={"nodes": [node]}))
    )

    assert after == before


# ---- dependencies -------------------------------------------------------------


def test_fan_in_counts_each_dependency_estimated_output() -> None:
    a = _agent("a", task_type="research")
    b = _agent("b", task_type="build")
    c = _agent("c", depends_on=["a", "b"])
    alone = _agent("c")

    with_deps = _by_id(estimate_plan(_plan(_agent("main"), a, b, c), NOWHERE, MODEL))["c"]
    without = _by_id(estimate_plan(_plan(_agent("main"), alone), NOWHERE, MODEL))["c"]

    assert with_deps.estimated_tokens - without.estimated_tokens == OUTPUT_TOKENS["research"] + OUTPUT_TOKENS["build"]


def test_dependency_order_does_not_depend_on_list_order() -> None:
    forward = _plan(_agent("main"), _agent("a", task_type="build"), _agent("c", depends_on=["a"]))
    backward = _plan(_agent("main"), _agent("c", depends_on=["a"]), _agent("a", task_type="build"))

    assert _by_id(estimate_plan(forward, NOWHERE, MODEL)) == _by_id(estimate_plan(backward, NOWHERE, MODEL))


def test_many_dependencies_are_capped_at_the_engine_limit() -> None:
    deps = [_agent(f"d{i}", task_type="build") for i in range(6)]  # 6 x 28k x 3 chars, well over the cap
    c = _agent("c", depends_on=[d.node_id for d in deps])
    alone = _agent("c")

    with_deps = _by_id(estimate_plan(_plan(_agent("main"), *deps, c), NOWHERE, MODEL))["c"]
    without = _by_id(estimate_plan(_plan(_agent("main"), alone), NOWHERE, MODEL))["c"]

    assert with_deps.estimated_tokens - without.estimated_tokens == MAX_EMBEDDED_CHARS // CHARS_PER_TOKEN


def test_files_and_dependencies_share_the_cap(tmp_path: Path, make_node) -> None:
    (tmp_path / "app.py").write_text("x" * MAX_FILE_CHARS, encoding="utf-8")
    deps = [_agent(f"d{i}", task_type="build") for i in range(2)]  # 168k chars, already over
    node = make_node("f", required=True, source="codebase_file", source_ref="app.py")
    c = _agent("c", depends_on=["d0", "d1"])

    plain = _by_id(estimate_plan(_plan(_agent("main"), *deps, c), tmp_path, MODEL))["c"]
    with_file = _by_id(
        estimate_plan(_plan(_agent("main"), *deps, c.model_copy(update={"nodes": [node]})), tmp_path, MODEL)
    )["c"]

    assert with_file.estimated_tokens == plain.estimated_tokens


def test_resume_counts_a_kept_dependency_at_its_real_length() -> None:
    c = _agent("c", depends_on=["kept"])
    alone = _agent("c")

    resumed = estimate_plan(_plan(c), NOWHERE, MODEL, kept_results={"kept": "r" * 40_000}).agents[0]
    without = estimate_plan(_plan(alone), NOWHERE, MODEL).agents[0]

    assert resumed.estimated_tokens - without.estimated_tokens == pytest.approx(40_000 / CHARS_PER_TOKEN, abs=1)  # ~13.3k


@pytest.mark.parametrize("kept_results", [{"kept": None}, {}])
def test_a_kept_dependency_without_a_result_counts_its_allowance(kept_results) -> None:
    """A kept agent whose result is missing counts as its planned output,
    not as nothing."""
    original = _plan(_agent("kept", task_type="build"), _agent("c", depends_on=["kept"]))
    to_run = _plan(_agent("c", depends_on=["kept"]))

    resumed = estimate_plan(to_run, NOWHERE, MODEL, kept_results=kept_results, planned=original).agents[0]
    as_planned = _by_id(estimate_plan(original, NOWHERE, MODEL))["c"]

    assert resumed.estimated_tokens == as_planned.estimated_tokens


def test_a_repeated_dependency_counts_once() -> None:
    once = _plan(_agent("main"), _agent("a", task_type="build"), _agent("c", depends_on=["a"]))
    twice = _plan(_agent("main"), _agent("a", task_type="build"), _agent("c", depends_on=["a", "a"]))

    assert _by_id(estimate_plan(twice, NOWHERE, MODEL))["c"].estimated_tokens == (
        _by_id(estimate_plan(once, NOWHERE, MODEL))["c"].estimated_tokens
    )


def test_each_file_is_read_once_per_estimate(tmp_path: Path, make_node, monkeypatch) -> None:
    import brain.meta_planner.estimate as estimate

    (tmp_path / "shared.py").write_text("x" * 900, encoding="utf-8")
    shared = make_node("f", required=True, source="codebase_file", source_ref="shared.py")
    plan = _plan(_agent("main", nodes=[shared]), _agent("a", nodes=[shared]), _agent("b", nodes=[shared]))
    reads: list[Path] = []
    real = estimate._read_chars
    monkeypatch.setattr(estimate, "_read_chars", lambda path: reads.append(path) or real(path))

    estimate_plan(plan, tmp_path, MODEL, planned=plan)

    assert len(reads) == 1


# ---- aggregates -------------------------------------------------------------------


def test_run_duration_is_the_longest_path_and_tokens_and_cost_are_sums() -> None:
    plan = estimate_plan(
        _plan(
            _agent("main", depends_on=["a", "b"]),
            _agent("a", task_type="build"),
            _agent("b", task_type="research"),
        ),
        NOWHERE,
        MODEL,
    )
    agents = _by_id(plan)

    longest = max(agents["a"].estimated_duration_seconds, agents["b"].estimated_duration_seconds)
    assert plan.aggregate_estimated_duration_seconds == pytest.approx(longest + agents["main"].estimated_duration_seconds)
    assert plan.aggregate_estimated_duration_seconds < sum(a.estimated_duration_seconds for a in plan.agents)
    assert plan.aggregate_estimated_tokens == sum(a.estimated_tokens for a in plan.agents)
    assert plan.aggregate_estimated_cost_usd == pytest.approx(sum(a.estimated_cost_usd for a in plan.agents))


def _two_tool_plan(make_node) -> DagBlueprint:
    """A (plan, two tools of 500 tokens each) and B, which depends on A."""
    tools = [
        make_node("t1", required=True, source="mcp", source_ref="one"),
        make_node("t2", required=True, source="mcp", source_ref="two"),
    ]
    return estimate_plan(
        _plan(_agent("main", depends_on=["a"]), _agent("a", task_type="plan", nodes=tools)), NOWHERE, MODEL
    )


def _decide(plan: DagBlueprint, rejected: set[str]) -> DagBlueprint:
    decisions = [
        PreflightDecision(agent_id="a", node_id=node_id, approved=node_id not in rejected) for node_id in ("t1", "t2")
    ]
    return apply_decisions(plan, decisions, NOWHERE, model=MODEL)


def _output(agent: AgentSpec) -> float:
    """An agent's output, from its estimate: total minus input."""
    in_price, out_price = prices_for(MODEL)
    return (agent.estimated_cost_usd * 1_000_000 - agent.estimated_tokens * in_price) / (out_price - in_price)


def test_approving_everything_keeps_the_plan_estimates(make_node) -> None:
    plan = _two_tool_plan(make_node)

    assert _decide(plan, set()) == plan


def test_rejecting_half_the_context_shrinks_output_and_dependents(make_node) -> None:
    plan = _two_tool_plan(make_node)

    approved = _decide(plan, {"t1"})

    allowance = OUTPUT_TOKENS["plan"]
    before, after = _by_id(plan), _by_id(approved)
    assert _output(after["a"]) == pytest.approx(0.75 * allowance)
    # B's input drops by the quarter of A's allowance A no longer writes.
    assert before["main"].estimated_tokens - after["main"].estimated_tokens == pytest.approx(0.25 * allowance, abs=1)
    assert approved.aggregate_estimated_tokens < plan.aggregate_estimated_tokens
    assert approved.aggregate_estimated_duration_seconds < plan.aggregate_estimated_duration_seconds
    assert approved.aggregate_estimated_cost_usd < plan.aggregate_estimated_cost_usd


def test_rejecting_every_node_halves_the_output(make_node) -> None:
    approved = _decide(_two_tool_plan(make_node), {"t1", "t2"})

    assert _output(_by_id(approved)["a"]) == pytest.approx(0.5 * OUTPUT_TOKENS["plan"])


def test_decisions_are_measured_against_the_original_plan(make_node) -> None:
    """The baseline is the original plan. Measured against an
    already-approved (filtered) plan, the lost context would not show."""
    plan = _two_tool_plan(make_node)
    approved = _decide(plan, {"t1"})
    again = [PreflightDecision(agent_id="a", node_id="t2", approved=True)]

    assert _decide(plan, {"t1"}) == approved
    assert _output(_by_id(approved)["a"]) == pytest.approx(0.75 * OUTPUT_TOKENS["plan"])
    # Against the filtered plan, nothing looks rejected.
    filtered = apply_decisions(approved, again, NOWHERE, model=MODEL)
    assert _output(_by_id(filtered)["a"]) == pytest.approx(OUTPUT_TOKENS["plan"])
    assert filtered != approved
    # Naming the original plan as the baseline gives the original's result.
    assert apply_decisions(approved, again, NOWHERE, model=MODEL, planned=plan) == approved


def test_scaled_output_bounds() -> None:
    assert scaled_output(8_000, 0, 0) == 8_000  # no required nodes
    assert scaled_output(8_000, 1_000, 1_000) == 8_000  # nothing rejected
    assert scaled_output(8_000, 2_000, 1_000) == 8_000  # an optional node opted in
    assert scaled_output(8_000, 500, 1_000) == 6_000
    assert scaled_output(8_000, 0, 1_000) == 4_000


# ---- cost -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "prices"),
    [
        ("claude-opus-5-5", (4.0, 20.0)),
        ("claude-opus-5", (5.0, 25.0)),
        ("claude-opus-4-7", (5.0, 25.0)),
        ("claude-sonnet-5-5", (2.0, 10.0)),
        ("claude-sonnet-5", (2.0, 10.0)),
        ("claude-sonnet-4-5-20250929", (3.0, 15.0)),
        ("us.anthropic.claude-sonnet-4-6-v1:0", (3.0, 15.0)),
        ("claude-haiku-5-5", (0.10, 0.50)),
        ("claude-haiku-4-5@20251001", (1.0, 5.0)),
        ("claude-foo", (4.0, 20.0)),
    ],
)
def test_prices_by_model(model: str, prices: tuple[float, float]) -> None:
    assert prices_for(model) == prices


def test_cost_uses_the_model_input_and_output_prices() -> None:
    agent = _agent("main", task_type="research")

    sonnet = estimate_plan(_plan(agent), NOWHERE, "claude-sonnet-5-5").agents[0]
    unknown = estimate_plan(_plan(agent), NOWHERE, "claude-foo").agents[0]

    input_tokens = OVERHEAD_TOKENS + _framing_tokens(agent)
    output = OUTPUT_TOKENS["research"]
    assert sonnet.estimated_cost_usd == pytest.approx((input_tokens * 2 + output * 10) / 1_000_000)
    assert unknown.estimated_cost_usd == pytest.approx((input_tokens * 4 + output * 20) / 1_000_000)
    assert sonnet.estimated_tokens == unknown.estimated_tokens


def test_estimate_is_deterministic(tmp_path: Path) -> None:
    for _, plan in _recorded_runs():
        assert estimate_plan(plan, tmp_path, MODEL) == estimate_plan(plan, tmp_path, MODEL)
