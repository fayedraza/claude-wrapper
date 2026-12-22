"""Story 3.5: live expected-vs-actual tokens and time."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from langgraph.checkpoint.memory import InMemorySaver

from brain.claude_model import DEFAULT_MODEL, ResolvedModel
from brain.meta_planner.preflight import PreflightDecision, apply_decisions, build_checklist
from engine import dispatch
from engine.agent_call import AgentCallError, AgentStopped, call_agent
from engine.mirror import Mirror
from engine.plan_store import save_plan
from engine.runs import get_run, start_run
from engine.saved_runs import import_if_missing, save_run
from tests.conftest import FakeRedis

from .conftest import agent, agent_client_factory, blueprint, node


def _decisions(bp, project_root: Path, reject: set[str] = frozenset()) -> list[PreflightDecision]:
    return [
        PreflightDecision(agent_id=i.agent_id, node_id=i.node_id, approved=i.node_id not in reject)
        for g in build_checklist(bp, project_root / ".claude").agents
        for i in g.items
    ]


def _start(fake_redis, client, project_root: Path, bp, reject: set[str] = frozenset(), model: str = "m") -> str:
    return start_run(
        save_plan(fake_redis, bp),
        _decisions(bp, project_root, reject),
        redis_client=fake_redis,
        project_root=project_root,
        model=ResolvedModel(model, "test"),
        make_client=agent_client_factory(client),
        checkpointer=InMemorySaver(),
        launch=lambda task: task(),
    )


def _plan(project_root: Path):
    (project_root / "big.py").write_text("x = 1\n" * 2000, encoding="utf-8")
    files = [node("f", source="codebase_file", source_ref="big.py")]
    return blueprint(
        [agent("a", parent_id=None, nodes=files), agent("b", depends_on=["a"])],
        project_root,
    )


def _live_writes(monkeypatch) -> list[dict]:
    writes: list[dict] = []
    transition = Mirror.transition

    def record(self, run_id, agent_id, **fields):
        if "live_input_tokens" in fields:
            writes.append({"agent_id": agent_id, **fields})
        return transition(self, run_id, agent_id, **fields)

    monkeypatch.setattr(Mirror, "transition", record)
    return writes


def test_each_agent_keeps_its_approved_estimate(fake_redis, fake_agent_client, project_root) -> None:
    bp = _plan(project_root)
    approved = apply_decisions(bp, _decisions(bp, project_root, reject={"f"}), project_root, model="m")
    # Rejecting the file changes the estimate, so this proves which one is kept.
    assert approved.agents[0].estimated_tokens != bp.agents[0].estimated_tokens

    run = get_run(fake_redis, _start(fake_redis, fake_agent_client, project_root, bp, reject={"f"}))

    for view, spec in zip(run.agents, approved.agents, strict=True):
        assert view.estimated_tokens == spec.estimated_tokens
        assert view.estimated_duration_seconds == spec.estimated_duration_seconds
    # The run's expected total is the plan screen's.
    assert sum(a.estimated_tokens for a in run.agents) == approved.aggregate_estimated_tokens


def test_approving_the_plan_as_shown_runs_with_the_figures_shown(fake_redis, fake_agent_client, project_root) -> None:
    """What Pre-Flight shows is what the live telemetry compares against:
    tokens, time and, for the same model, cost."""
    bp = _plan(project_root)  # estimated for DEFAULT_MODEL
    approved = apply_decisions(bp, _decisions(bp, project_root), project_root, model=DEFAULT_MODEL)

    run = get_run(fake_redis, _start(fake_redis, fake_agent_client, project_root, bp, model=DEFAULT_MODEL))

    for view, spec, shown in zip(run.agents, approved.agents, bp.agents, strict=True):
        assert view.estimated_tokens == spec.estimated_tokens == shown.estimated_tokens
        assert view.estimated_duration_seconds == spec.estimated_duration_seconds == shown.estimated_duration_seconds
        assert spec.estimated_cost_usd == shown.estimated_cost_usd
    assert approved.aggregate_estimated_cost_usd == bp.aggregate_estimated_cost_usd
    # b depends on a, so the run's time is the chain, not a sum of parallels.
    assert bp.aggregate_estimated_duration_seconds == sum(a.estimated_duration_seconds for a in run.agents)


def test_runs_from_before_estimates_have_none(fake_redis, project_root) -> None:
    mirror = Mirror(fake_redis)
    mirror.provision_run("r", "p", blueprint([agent("a", parent_id=None)]), "m")
    agents = json.loads(fake_redis.hashes["run:r"]["agents"])
    for a in agents:
        del a["estimated_tokens"], a["estimated_duration_seconds"]
    fake_redis.hset("run:r", mapping={"agents": json.dumps(agents)})

    a = mirror.read_run("r").agents[0]
    assert (a.estimated_tokens, a.estimated_duration_seconds) == (None, None)


def test_a_burst_of_tokens_is_written_at_most_twice_a_second(
    fake_redis, fake_agent_client, project_root, monkeypatch
) -> None:
    writes = _live_writes(monkeypatch)
    clock = iter(i * 0.2 for i in range(1000))
    monkeypatch.setattr(dispatch, "monotonic", lambda: next(clock))
    fake_agent_client.behaviors["a"] = lambda _kw: ["abcd" * 10] * 12

    run_id = _start(fake_redis, fake_agent_client, project_root, blueprint([agent("a", parent_id=None)]))

    # 14 updates (start, 12 pieces, block end) 0.2 s apart: one write per 0.6 s.
    assert len(writes) == 5
    assert [w["live_input_tokens"] for w in writes] == [11] * 5
    outputs = [w["live_output_tokens"] for w in writes]
    assert outputs == sorted(outputs) and outputs[-1] > 7
    # The final count is always written, and is what's shown.
    a = get_run(fake_redis, run_id).agents[0]
    assert (a.input_tokens, a.output_tokens, a.tokens_estimated) == (11, 7, False)


def test_a_fast_stream_writes_once(fake_redis, fake_agent_client, project_root, monkeypatch) -> None:
    writes = _live_writes(monkeypatch)
    # Every update inside the same half second, however slow the machine.
    monkeypatch.setattr(dispatch, "monotonic", lambda: 100.0)
    fake_agent_client.behaviors["a"] = lambda _kw: ["piece "] * 200

    _start(fake_redis, fake_agent_client, project_root, blueprint([agent("a", parent_id=None)]))

    assert len(writes) == 1


def test_live_counts_show_while_streaming(fake_redis, project_root) -> None:
    mirror = Mirror(fake_redis)
    mirror.provision_run("r", "p", blueprint([agent("a", parent_id=None)]), "m")
    mirror.write_node("r", "a", status="executing", live_input_tokens=500, live_output_tokens=12)

    a = mirror.read_run("r").agents[0]
    assert (a.input_tokens, a.output_tokens, a.tokens_estimated) == (500, 12, True)

    # Failed partway with nothing better recorded: still at least that.
    mirror.write_node("r", "a", status="failed")
    a = mirror.read_run("r").agents[0]
    assert (a.input_tokens, a.output_tokens, a.tokens_estimated) == (500, 12, True)

    # Stopped: the aborted work is only ever cancelled tokens.
    mirror.write_node("r", "a", status="cancelled", cancelled_input_tokens=500, cancelled_output_tokens=12)
    a = mirror.read_run("r").agents[0]
    assert (a.input_tokens, a.output_tokens, a.tokens_estimated) == (None, None, False)
    assert (a.cancelled_input_tokens, a.cancelled_output_tokens) == (500, 12)


def test_nothing_live_is_written_after_a_stop(fake_redis, fake_agent_client, project_root, monkeypatch) -> None:
    writes = _live_writes(monkeypatch)
    clock = iter(float(i) for i in range(1000))
    monkeypatch.setattr(dispatch, "monotonic", lambda: next(clock))
    runs: list[str] = []
    original = Mirror.provision_run

    def remember(self, run_id, *args, **kwargs):
        runs.append(run_id)
        return original(self, run_id, *args, **kwargs)

    def call(*_args, stop, on_usage, **_kwargs):
        on_usage(500, 3)
        stop.stop()
        Mirror(fake_redis).transition(runs[0], "a", status="cancelled", error="Stopped by you")
        on_usage(500, 9)
        raise AgentStopped(500, 9)

    monkeypatch.setattr(Mirror, "provision_run", remember)
    monkeypatch.setattr(dispatch, "call_agent", call)
    run_id = _start(fake_redis, fake_agent_client, project_root, blueprint([agent("a", parent_id=None)]))

    assert [(w["live_input_tokens"], w["live_output_tokens"]) for w in writes] == [(500, 3)]
    a = get_run(fake_redis, run_id).agents[0]
    assert (a.status, a.input_tokens, a.output_tokens) == ("cancelled", None, None)
    assert (a.cancelled_input_tokens, a.cancelled_output_tokens) == (500, 9)


def test_estimates_are_saved_in_run_json_and_read_back(fake_redis, fake_agent_client, project_root) -> None:
    run_id = _start(fake_redis, fake_agent_client, project_root, _plan(project_root))
    original = get_run(fake_redis, run_id).agents

    folder = project_root / save_run(fake_redis, run_id, project_root)
    saved = json.loads((folder / "run.json").read_text())
    assert saved["version"] == 6
    assert [a["estimated_tokens"] for a in saved["agents"]] == [a.estimated_tokens for a in original]

    elsewhere = FakeRedis()
    import_if_missing(elsewhere, run_id, project_root)
    opened = Mirror(elsewhere).read_run(run_id).agents
    assert [(a.estimated_tokens, a.estimated_duration_seconds) for a in opened] == [
        (a.estimated_tokens, a.estimated_duration_seconds) for a in original
    ]


def test_files_from_before_estimates_still_open(fake_redis, fake_agent_client, project_root) -> None:
    run_id = _start(fake_redis, fake_agent_client, project_root, _plan(project_root))
    path = project_root / save_run(fake_redis, run_id, project_root) / "run.json"
    data = json.loads(path.read_text())
    data["version"] = 3
    for a in data["agents"]:
        del a["estimated_tokens"], a["estimated_duration_seconds"]
    path.write_text(json.dumps(data))

    elsewhere = FakeRedis()
    import_if_missing(elsewhere, run_id, project_root)
    a = Mirror(elsewhere).read_run(run_id).agents[0]
    assert (a.status, a.estimated_tokens, a.estimated_duration_seconds) == ("completed", None, None)
    assert a.input_tokens == 11


def _running(monkeypatch, fake_redis, call) -> list[str]:
    runs: list[str] = []
    original = Mirror.provision_run

    def remember(self, run_id, *args, **kwargs):
        runs.append(run_id)
        return original(self, run_id, *args, **kwargs)

    monkeypatch.setattr(Mirror, "provision_run", remember)
    monkeypatch.setattr(dispatch, "call_agent", call)
    return runs


def test_a_failed_agent_never_shows_less_than_it_did_live(fake_redis, fake_agent_client, project_root, monkeypatch) -> None:
    def call(*_args, on_usage, **_kwargs):
        on_usage(500, 120)
        # The partial count, from stripped text, is lower than the live one.
        raise AgentCallError("Claude's reply ended before it was complete.", 500, 80, estimated=True)

    _running(monkeypatch, fake_redis, call)
    run_id = _start(fake_redis, fake_agent_client, project_root, blueprint([agent("a", parent_id=None)]))

    a = get_run(fake_redis, run_id).agents[0]
    assert (a.status, a.input_tokens, a.output_tokens, a.tokens_estimated) == ("failed", 500, 120, True)


def test_an_unexpected_failure_keeps_the_live_count(fake_redis, fake_agent_client, project_root, monkeypatch) -> None:
    def call(*_args, on_usage, **_kwargs):
        on_usage(500, 30)
        raise RuntimeError("boom")

    _running(monkeypatch, fake_redis, call)
    run_id = _start(fake_redis, fake_agent_client, project_root, blueprint([agent("a", parent_id=None)]))

    a = get_run(fake_redis, run_id).agents[0]
    assert (a.status, a.input_tokens, a.output_tokens, a.tokens_estimated) == ("failed", 500, 30, True)


def test_a_failed_live_write_does_not_fail_the_agent(fake_redis, fake_agent_client, project_root, monkeypatch) -> None:
    transition = Mirror.transition

    def broken(self, run_id, agent_id, **fields):
        if "live_input_tokens" in fields:
            raise RuntimeError("Redis hiccup")
        return transition(self, run_id, agent_id, **fields)

    monkeypatch.setattr(Mirror, "transition", broken)
    run_id = _start(fake_redis, fake_agent_client, project_root, blueprint([agent("a", parent_id=None)]))

    a = get_run(fake_redis, run_id).agents[0]
    assert (a.status, a.result, a.input_tokens) == ("completed", "a done", 11)


class _ThinkingStream:
    """A reply that thinks at length, then reports its output, then answers."""

    def __init__(self) -> None:
        self.events = [
            SimpleNamespace(type="message_start", message=SimpleNamespace(usage=SimpleNamespace(input_tokens=50, output_tokens=1))),
            *[SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(type="thinking_delta", thinking="x" * 40))] * 3,
            SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(type="signature_delta", signature="s")),
            SimpleNamespace(type="content_block_stop"),
            SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(type="text_delta", text="done")),
            SimpleNamespace(type="message_delta", delta=SimpleNamespace(stop_reason="end_turn"), usage=SimpleNamespace(output_tokens=90)),
        ]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc): ...

    async def __aiter__(self):
        for event in self.events:
            yield event

    async def get_final_message(self):
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text="done")],
            usage=SimpleNamespace(input_tokens=50, output_tokens=90),
            stop_reason="end_turn",
        )


def test_thinking_and_reported_output_move_the_live_count(project_root) -> None:
    class Client:
        messages = SimpleNamespace(stream=lambda **_kw: _ThinkingStream())

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc): ...

    seen: list[tuple[int, int]] = []
    call_agent(
        Client,
        ResolvedModel("m", "test"),
        "intent",
        agent("a", parent_id=None),
        {},
        project_root,
        on_usage=lambda i, o: seen.append((i, o)),
    )

    # Start, three thinking pieces (10 tokens each), block end, text, then
    # Claude's own report.
    assert seen == [(50, 1), (50, 10), (50, 20), (50, 30), (50, 30), (50, 31), (50, 90)]
