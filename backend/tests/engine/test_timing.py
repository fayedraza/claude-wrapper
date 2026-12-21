"""Working time apart from time waited on the developer: the shared rule
(the same cases as the frontend's), and the engine recording each pause."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from engine import dispatch, mirror as mirror_module, stop as stop_module
from engine.errors import RunCorruptError
from engine.mirror import Mirror
from engine.recovery import INTERRUPTED_MESSAGE, recover_interrupted_runs
from engine.runs import get_run
from engine.saved_runs import import_if_missing, save_run
from engine.stop import answer_agent, push_agent, stop_agent
from engine.timing import AgentTimes, agent_timing, parse_time, run_timing
from tests.conftest import FakeRedis

from .conftest import agent, blueprint
from .test_stop import _signals, claude, start  # noqa: F401 -- fixtures
from .test_stop import _agents, _finished, _until

CASES = json.loads((Path(__file__).parent / "fixtures" / "timing_cases.json").read_text())
BASE = datetime.fromisoformat(CASES["base"].replace("Z", "+00:00"))


def _iso(offset: float | None) -> str | None:
    return None if offset is None else (BASE + timedelta(seconds=offset)).isoformat().replace("+00:00", "Z")


def _time(raw):
    """A fixture time: seconds after `base`, a string as written, or null."""
    return raw if raw is None or isinstance(raw, str) else _iso(raw)


def _times(raw: dict) -> AgentTimes:
    return AgentTimes(
        started_at=_time(raw["started_at"]),
        finished_at=_time(raw["finished_at"]),
        pauses=[[_time(x) for x in p] if isinstance(p, list) else p for p in raw.get("pauses", [])],
    )


def _seconds(offset: float) -> float:
    return parse_time(_iso(offset))


def _as_dict(timing) -> dict | None:
    if timing is None:
        return None
    return {"working": pytest.approx(timing.working), "waited": pytest.approx(timing.waited), "paused": timing.paused}


# --- the rule, on the cases shared with the frontend ---------------------------


@pytest.mark.parametrize("case", CASES["cases"], ids=[c["name"] for c in CASES["cases"]])
def test_shared_cases(case: dict) -> None:
    agents = [_times(a) for a in case["agents"]]
    now, end = _seconds(case["now"]), _seconds(case["end"])
    finished = case.get("run_finished", False)
    run_end = end if finished else None
    got_agents = [_as_dict(agent_timing(a.started_at, a.finished_at, a.pauses, now, run_end)) for a in agents]
    assert got_agents == case["expect_agents"]
    assert _as_dict(run_timing(agents, end, finished)) == case["expect_run"]


def test_a_pause_outside_the_agent_is_clipped() -> None:
    timing = agent_timing(_iso(10), _iso(40), [(_iso(0), _iso(20)), (_iso(35), _iso(90))], 0)
    assert (timing.working, timing.waited) == (15, 15)


def test_unreadable_pauses_never_raise() -> None:
    weird = AgentTimes(_iso(0), _iso(10), [None, 5, ["x"], [None], [_iso(1), 7], (_iso(2), _iso(4))])  # type: ignore[list-item]
    assert run_timing([weird, AgentTimes("bad", None, [])], _seconds(10)).waited == 2


# --- the engine records each pause --------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.at = BASE

    def __call__(self) -> str:
        return self.at.isoformat().replace("+00:00", "Z")

    def advance(self, seconds: float) -> None:
        self.at += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch) -> Clock:
    fake = Clock()
    for module in (mirror_module, dispatch, stop_module):
        monkeypatch.setattr(module, "utc_now", fake)
    return fake


@pytest.fixture
def troubled(fake_redis, claude, start, clock):  # noqa: F811
    """`a` reports trouble at once; `b` depends on it."""
    claude.held = {"a"}
    claude.partial = ["Looking.\n", "@@trouble: two auth libraries\n"]
    run_id = start(agent("a", parent_id=None), agent("b", depends_on=["a"]))
    _until(lambda: _agents(fake_redis, run_id)["a"].status == "trouble")
    claude.held = set()
    return run_id


def _working(view, now: datetime):
    return agent_timing(view.started_at, view.finished_at, view.pauses, now.timestamp())


def test_trouble_opens_a_pause_and_the_clock_stops(fake_redis, troubled, clock) -> None:
    a = _agents(fake_redis, troubled)["a"]
    assert a.pauses == [(clock(), None)]

    clock.advance(3 * 3600)
    timing = _working(_agents(fake_redis, troubled)["a"], clock.at)
    assert (timing.working, timing.waited, timing.paused) == (0, 3 * 3600, True)


def test_a_push_closes_the_pause_and_the_finish_leaves_it_out(fake_redis, claude, troubled, clock) -> None:  # noqa: F811
    clock.advance(3 * 3600)
    pushed_at = clock()
    push_agent(fake_redis, troubled, "a", "use bcrypt")
    _until(_finished(fake_redis, troubled))

    a = _agents(fake_redis, troubled)["a"]
    assert a.status == "completed"
    assert a.pauses == [(_iso(0), pushed_at)]
    timing = _working(a, clock.at)
    assert (timing.working, timing.waited) == (0, 3 * 3600)
    # b never paused, and the run's working time leaves the wait out.
    run = get_run(fake_redis, troubled)
    whole = run_timing([AgentTimes(x.started_at, x.finished_at, x.pauses) for x in run.agents], clock.at.timestamp())
    assert (whole.working, whole.waited) == (0, 3 * 3600)


@pytest.fixture
def asking(fake_redis, claude, start, clock):  # noqa: F811
    """`a` asks a question at once (Story 3.8); `b` depends on it."""
    claude.held = {"a"}
    claude.partial = ["Looking.\n", "@@question: cookie or header?\n"]
    run_id = start(agent("a", parent_id=None), agent("b", depends_on=["a"]))
    _until(lambda: _agents(fake_redis, run_id)["a"].status == "waiting_input")
    claude.held = set()
    return run_id


def test_waiting_for_an_answer_is_a_pause_and_the_answer_closes_it(fake_redis, claude, asking, clock) -> None:  # noqa: F811
    a = _agents(fake_redis, asking)["a"]
    assert a.pauses == [(clock(), None)]

    clock.advance(2 * 3600)
    answered_at = clock()
    answer_agent(fake_redis, asking, "a", "HttpOnly cookie")
    _until(_finished(fake_redis, asking))

    a = _agents(fake_redis, asking)["a"]
    assert a.status == "completed"
    assert a.pauses == [(_iso(0), answered_at)]
    timing = _working(a, clock.at)
    assert (timing.working, timing.waited) == (0, 2 * 3600)


def test_trouble_again_after_a_push_opens_a_second_pause(fake_redis, claude, troubled, clock) -> None:  # noqa: F811
    claude.script = {"a": ["Tried.\n@@trouble: still unsure\n"]}
    clock.advance(10)
    push_agent(fake_redis, troubled, "a", "go")
    _until(lambda: _agents(fake_redis, troubled)["a"].trouble_reason == "still unsure")
    clock.advance(50)
    claude.script = {"a": ["Done."]}
    push_agent(fake_redis, troubled, "a", "go on")
    _until(_finished(fake_redis, troubled))

    a = _agents(fake_redis, troubled)["a"]
    assert a.pauses == [(_iso(0), _iso(10)), (_iso(10), _iso(60))]
    assert _working(a, clock.at).waited == 60


def test_stopping_while_paused_closes_the_pause_at_the_finish(fake_redis, troubled, clock) -> None:
    clock.advance(3600)
    stop_agent(fake_redis, troubled, "a", only_in_trouble=True)
    _until(_finished(fake_redis, troubled))

    a = _agents(fake_redis, troubled)["a"]
    assert a.status == "cancelled"
    assert a.pauses == [(_iso(0), a.finished_at)] and a.finished_at == _iso(3600)
    assert _working(a, clock.at).waited == 3600


def test_a_restart_while_paused_closes_the_pause_at_the_settle_time(fake_redis, clock) -> None:
    mirror = Mirror(fake_redis)
    mirror.provision_run("r", "p", blueprint([agent("a", parent_id=None)]), "m")
    mirror.transition("r", "a", status="executing", started_at=clock())
    clock.advance(30)
    mirror.transition("r", "a", status="trouble", trouble_reason="unsure")
    clock.advance(570)

    assert recover_interrupted_runs(fake_redis) == ["r"]

    a = get_run(fake_redis, "r").agents[0]
    assert (a.status, a.error) == ("failed", INTERRUPTED_MESSAGE)
    assert a.pauses == [(_iso(30), _iso(600))]
    timing = _working(a, clock.at)
    assert (timing.working, timing.waited) == (30, 570)


def test_writes_that_keep_the_status_leave_pauses_alone(fake_redis, clock) -> None:
    mirror = Mirror(fake_redis)
    mirror.provision_run("r", "p", blueprint([agent("a", parent_id=None)]), "m")
    mirror.transition("r", "a", status="trouble")
    clock.advance(5)
    mirror.transition("r", "a", status="trouble", live_output_tokens=3)
    mirror.transition("r", "a", live_output_tokens=4)
    assert get_run(fake_redis, "r").agents[0].pauses == [(_iso(0), None)]


def test_pauses_are_saved_and_older_files_read_as_none(fake_redis, troubled, clock, project_root) -> None:
    clock.advance(120)
    push_agent(fake_redis, troubled, "a", "go")
    _until(_finished(fake_redis, troubled))
    folder = project_root / save_run(fake_redis, troubled, project_root)
    path = folder / "run.json"
    data = json.loads(path.read_text())
    assert data["version"] == 6
    assert data["agents"][0]["pauses"] == [[_iso(0), _iso(120)]]

    elsewhere = FakeRedis()
    import_if_missing(elsewhere, troubled, project_root)
    assert Mirror(elsewhere).read_run(troubled).agents[0].pauses == [(_iso(0), _iso(120))]

    data["version"] = 4
    for a in data["agents"]:
        del a["pauses"]
    path.write_text(json.dumps(data))
    older = FakeRedis()
    import_if_missing(older, troubled, project_root)
    assert [a.pauses for a in Mirror(older).read_run(troubled).agents] == [[], []]



def test_ending_through_dispatchs_own_stop_closes_the_pause_at_its_finish(fake_redis, troubled, clock) -> None:
    """Not `stop_agent`: the wait is woken with no decision, so dispatch's
    own `stopped` write ends it."""
    clock.advance(45)
    stop_module._control(troubled).signal("a").stop("Stopped by you")
    _until(_finished(fake_redis, troubled))

    agents = _agents(fake_redis, troubled)
    a = agents["a"]
    assert (a.status, a.finished_at) == ("cancelled", _iso(45))
    assert a.pauses == [(_iso(0), _iso(45))]
    # Its dependent was cancelled by dispatch, never started, never paused.
    assert (agents["b"].status, agents["b"].started_at, agents["b"].pauses) == ("cancelled", None, [])


def test_cancelling_a_dependent_while_its_upstream_is_paused(fake_redis, troubled, clock) -> None:
    clock.advance(20)
    stop_agent(fake_redis, troubled, "b")
    _until(lambda: _agents(fake_redis, troubled)["b"].status == "cancelled")
    clock.advance(10)

    agents = _agents(fake_redis, troubled)
    assert (agents["b"].started_at, agents["b"].pauses) == (None, [])
    # The upstream agent is still waiting on you; nothing closed its pause.
    assert (agents["a"].status, agents["a"].pauses) == ("trouble", [(_iso(0), None)])
    whole = run_timing([AgentTimes(x.started_at, x.finished_at, x.pauses) for x in agents.values()], clock.at.timestamp())
    assert (whole.working, whole.waited, whole.paused) == (0, 30, True)


def test_a_pause_shares_the_instant_of_its_write(fake_redis, clock, monkeypatch) -> None:
    """One timestamp per write: a second reading of the clock never moves
    the pause away from the status write's own time."""
    mirror = Mirror(fake_redis)
    mirror.provision_run("r", "p", blueprint([agent("a", parent_id=None)]), "m")
    mirror.transition("r", "a", status="executing", started_at=clock())
    ticks = iter(range(100, 200))

    def moving() -> str:
        return _iso(next(ticks))

    monkeypatch.setattr(mirror_module, "utc_now", moving)
    mirror.transition("r", "a", status="trouble")
    opened = get_run(fake_redis, "r").agents[0].pauses[0][0]
    mirror.settle_node("r", "a", "x")
    a = get_run(fake_redis, "r").agents[0]
    assert a.pauses == [(opened, a.finished_at)]


def test_unreadable_stored_pauses_never_fail_a_status_write(fake_redis, clock) -> None:
    mirror = Mirror(fake_redis)
    mirror.provision_run("r", "p", blueprint([agent("a", parent_id=None), agent("b")]), "m")
    for agent_id, bad in (("a", "not json"), ("b", json.dumps([["only one"]]))):
        mirror.write_node("r", agent_id, status="executing", started_at=clock(), pauses=bad)
    clock.advance(5)

    assert mirror.transition("r", "a", status="trouble")
    assert json.loads(mirror.read_node("r", "a")["pauses"]) == [[_iso(5), None]]
    assert mirror.settle_node("r", "b", "x") == "failed"
    assert mirror.read_node("r", "b")["pauses"] == json.dumps([["only one"]])  # nothing to close


@pytest.mark.parametrize("bad", ["not json", json.dumps({"a": 1}), json.dumps([["x"]]), json.dumps([[1, None]])])
def test_unreadable_stored_pauses_make_the_run_unreadable(fake_redis, bad) -> None:
    mirror = Mirror(fake_redis)
    mirror.provision_run("r", "p", blueprint([agent("a", parent_id=None)]), "m")
    mirror.write_node("r", "a", status="executing", pauses=bad)
    with pytest.raises(RunCorruptError):
        mirror.read_run("r")


def test_saving_closes_a_pause_with_no_known_end_at_its_own_start(fake_redis, project_root) -> None:
    mirror = Mirror(fake_redis)
    mirror.provision_run("c" * 32, "p", blueprint([agent("a", parent_id=None)]), "m")
    run_id = "c" * 32
    mirror.write_node(run_id, "a", status="cancelled", started_at=_iso(0), pauses=json.dumps([[_iso(5), None]]))
    mirror.write_run(run_id, status="cancelled")
    assert get_run(fake_redis, run_id).finished_at is None

    folder = project_root / save_run(fake_redis, run_id, project_root)
    saved = json.loads((folder / "run.json").read_text())
    assert saved["agents"][0]["pauses"] == [[_iso(5), _iso(5)]]
