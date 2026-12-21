"""Story 3.10: list, reopen and resume runs."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

from brain.claude_model import ResolvedModel
from brain.meta_planner.estimate import (
    CHARS_PER_TOKEN,
    DEFAULT_OUTPUT_TOKENS,
    OUTPUT_TOKENS,
    estimate_plan,
    prices_for,
)
from brain.meta_planner.preflight import PreflightDecision, build_checklist
from engine.agent_call import fingerprint
from engine.errors import StoreUnavailableError
from engine.mirror import Mirror
from engine.models import ResumeNote
from engine.plan_store import PLAN_TTL_SECONDS, save_plan
from engine.recovery import recover_interrupted_runs
from engine.resume import agents_to_run, plan_resume, preview_resume
from engine.runs import get_run, list_runs, start_run
from gateway.main import (
    app,
    get_agent_client,
    get_checkpointer,
    get_claude_dir,
    get_run_launcher,
)

from .conftest import agent, agent_client_factory, blueprint, node


def _fail(_kwargs) -> str:
    raise TypeError("no credentials")


@pytest.fixture
def api(claude_dir, fake_agent_client):
    app.dependency_overrides[get_claude_dir] = lambda: claude_dir
    app.dependency_overrides[get_checkpointer] = lambda: InMemorySaver()
    app.dependency_overrides[get_run_launcher] = lambda: lambda task: task()
    app.dependency_overrides[get_agent_client] = lambda: agent_client_factory(fake_agent_client)
    try:
        yield TestClient(app)
    finally:
        for dep in (get_claude_dir, get_checkpointer, get_run_launcher, get_agent_client):
            app.dependency_overrides.pop(dep, None)


@pytest.fixture
def start(fake_redis, fake_agent_client, project_root):
    def _start(plan_id: str, **options) -> str:
        from engine.plan_store import load_plan, load_resume_note
        from engine.resume import agents_to_run

        to_run = agents_to_run(load_plan(fake_redis, plan_id), load_resume_note(fake_redis, plan_id))
        decisions = [
            PreflightDecision(agent_id=i.agent_id, node_id=i.node_id, approved=True)
            for group in build_checklist(to_run, project_root / ".claude").agents
            for i in group.items
        ]
        return start_run(
            plan_id,
            decisions,
            redis_client=fake_redis,
            project_root=project_root,
            model=ResolvedModel(options.get("model", "m1"), "test"),
            make_client=agent_client_factory(fake_agent_client),
            checkpointer=InMemorySaver(),
            launch=options.get("launch", lambda task: task()),
        )

    return _start


@pytest.fixture
def unfinished(fake_redis, fake_agent_client, project_root, start) -> str:
    """a completed (it read a.py and gone.py); b failed; c needs b; d needs a
    and completed."""
    (project_root / "a.py").write_text("one", encoding="utf-8")
    fake_agent_client.behaviors["b"] = _fail
    files = [
        node("f", source="codebase_file", source_ref="a.py"),
        node("g", source="codebase_file", source_ref="gone.py"),
    ]
    plan = blueprint(
        [
            agent("a", parent_id=None, nodes=files),
            agent("b", depends_on=["a"]),
            agent("c", depends_on=["b"]),
            agent("d", depends_on=["a"]),
        ]
    )
    run_id = start(save_plan(fake_redis, plan))
    fake_agent_client.behaviors.clear()
    fake_agent_client.calls.clear()
    return run_id


def _by_id(agents) -> dict:
    return {a.agent_id: a for a in agents}


def _called(client) -> set[str]:
    from .conftest import agent_id_of

    return {agent_id_of(c) for c in client.calls}


def test_resume_keeps_finished_agents_and_runs_the_rest(
    fake_redis, fake_agent_client, project_root, start, unfinished
) -> None:
    before = get_run(fake_redis, unfinished)
    assert (before.status, before.can_resume) == ("failed", True)

    plan = plan_resume(fake_redis, unfinished, set(), project_root, "m1")
    assert [a.node_id for a in plan.agents] == ["b", "c"]
    new_id = start(plan.plan_id, model="m2")

    new = get_run(fake_redis, new_id)
    agents = _by_id(new.agents)
    assert (new.status, new.model, new.resumed_from) == ("completed", "m2", unfinished)
    assert [a.agent_id for a in new.agents] == ["a", "b", "c", "d"]
    assert _called(fake_agent_client) == {"b", "c"}
    assert "a done" in fake_agent_client.calls_for("b")[0]["messages"][0]["content"]
    assert (agents["a"].result, agents["a"].kept_from, agents["a"].input_tokens) == ("a done", unfinished, None)
    assert [n.source_ref for n in agents["a"].nodes] == ["a.py", "gone.py"]
    assert agents["b"].kept_from is None
    # Story 3.5: only agents that run carry an estimate.
    assert agents["a"].estimated_tokens is agents["d"].estimated_tokens is None
    assert agents["a"].estimated_duration_seconds is None
    running = {a.node_id: a for a in plan.agents}
    assert agents["b"].estimated_tokens == running["b"].estimated_tokens
    assert agents["c"].estimated_duration_seconds == running["c"].estimated_duration_seconds
    # The old run only gains a link.
    after = get_run(fake_redis, unfinished)
    assert after.same_as(before.model_copy(update={"resumed_by": new_id, "can_resume": False}))


def test_a_resumed_run_can_itself_be_resumed(fake_redis, project_root, fake_agent_client, start, unfinished) -> None:
    fake_agent_client.behaviors["c"] = _fail
    second = start(plan_resume(fake_redis, unfinished, set(), project_root, "m1").plan_id)
    fake_agent_client.behaviors.clear()
    fake_agent_client.calls.clear()

    third = get_run(fake_redis, start(plan_resume(fake_redis, second, set(), project_root, "m1").plan_id))

    assert third.status == "completed"
    assert _called(fake_agent_client) == {"c"}
    kept = {a.agent_id: a.kept_from for a in third.agents}
    # Each result names the run that really produced it.
    assert kept == {"a": unfinished, "b": second, "c": None, "d": unfinished}


def test_changed_files_are_listed_and_running_again_includes_dependents(
    fake_redis, fake_agent_client, project_root, start, unfinished
) -> None:
    unchanged = _by_id(preview_resume(fake_redis, unfinished, set(), project_root).agents)
    assert unchanged["a"].changed_files == []
    assert (unchanged["a"].runs, unchanged["a"].changes_unknown) == (False, False)

    (project_root / "a.py").write_text("two", encoding="utf-8")
    (project_root / "gone.py").write_text("back", encoding="utf-8")
    changed = _by_id(preview_resume(fake_redis, unfinished, set(), project_root).agents)
    assert changed["a"].changed_files == ["a.py", "gone.py"]
    assert changed["a"].runs is False
    assert {i: a.reason for i, a in changed.items()} == {
        "a": None, "b": "It failed", "c": "It was stopped or not run", "d": None,
    }

    chosen = _by_id(preview_resume(fake_redis, unfinished, {"a"}, project_root).agents)
    assert chosen["a"].reason == "You chose to run it again"
    assert chosen["d"].reason == "It depends on a, which runs again"
    start(plan_resume(fake_redis, unfinished, {"a"}, project_root, "m1").plan_id)
    assert _called(fake_agent_client) == {"a", "b", "c", "d"}


def test_a_run_without_fingerprints_says_so(fake_redis, project_root, unfinished) -> None:
    del fake_redis.hashes[f"node:{unfinished}:a"]["file_fingerprints"]

    assert _by_id(preview_resume(fake_redis, unfinished, set(), project_root).agents)["a"].changes_unknown is True


def test_runs_that_cannot_be_resumed(api, fake_redis, fake_agent_client, project_root, start, unfinished) -> None:
    complete = start(save_plan(fake_redis, blueprint([agent("a", parent_id=None)])))
    mirror = Mirror(fake_redis)
    mirror.provision_run("active", "p", blueprint([agent("a", parent_id=None)]), "m", project_root=str(project_root))
    # From before this story, with its plan since expired.
    del fake_redis.hashes[f"run:{unfinished}"]["plan"]
    fake_redis.delete(f"plan:{get_run(fake_redis, unfinished).plan_id}")

    assert "no longer stored" in get_run(fake_redis, unfinished).resume_note
    assert get_run(fake_redis, complete).resume_note is None
    for run_id in (complete, "active", unfinished):
        assert get_run(fake_redis, run_id).can_resume is False
        for response in (api.get(f"/api/runs/{run_id}/resume"), api.post(f"/api/runs/{run_id}/resume", json={})):
            assert (response.status_code, response.json()["error_code"]) == (409, "runs.not_resumable")
    assert api.post("/api/runs/nope/resume", json={}).status_code == 404


def test_an_older_run_resumes_while_its_plan_is_still_stored(fake_redis, project_root, start, unfinished) -> None:
    del fake_redis.hashes[f"run:{unfinished}"]["plan"]

    assert get_run(fake_redis, unfinished).can_resume is True
    assert get_run(fake_redis, start(plan_resume(fake_redis, unfinished, set(), project_root, "m1").plan_id)).status == "completed"


def test_resuming_twice_starts_one_run(fake_redis, project_root, fake_agent_client, start, unfinished) -> None:
    plans = [plan_resume(fake_redis, unfinished, set(), project_root, "m1").plan_id for _ in range(2)]

    first, second = (start(p) for p in plans)

    assert first == second
    assert len(fake_agent_client.calls) == 2
    assert len(list_runs(fake_redis)) == 2


def test_losing_the_race_to_resume_leaves_nothing_behind(fake_redis, project_root, start, unfinished, monkeypatch) -> None:
    plan_id = plan_resume(fake_redis, unfinished, set(), project_root, "m1").plan_id
    provision = Mirror.provision_run

    def someone_else_first(self, *args, **kwargs):
        fake_redis.hset(f"run:{unfinished}", {"resumed_by": "winner"})
        return provision(self, *args, **kwargs)

    monkeypatch.setattr(Mirror, "provision_run", someone_else_first)
    launched: list = []

    assert start(plan_id, launch=launched.append) == "winner"
    assert launched == []
    assert [k for k in fake_redis.hashes if k.startswith("run:")] == [f"run:{unfinished}"]
    assert fake_redis.strings[f"plan:{plan_id}:run"] == "winner"


def test_redis_failing_during_setup_leaves_no_second_run(fake_redis, project_root, start, unfinished, monkeypatch) -> None:
    """Otherwise it could be resumed too, and pay for a and d again."""
    plan_id = plan_resume(fake_redis, unfinished, set(), project_root, "m1").plan_id

    def fail_before_applying(*_args):
        raise StoreUnavailableError("down")

    with monkeypatch.context() as patch:
        patch.setattr(Mirror, "_provision_resumed", fail_before_applying)
        with pytest.raises(StoreUnavailableError):
            start(plan_id)

    assert [r.run_id for r in list_runs(fake_redis)] == [unfinished]
    assert get_run(fake_redis, unfinished).can_resume is True
    # The same plan can still be started.
    assert get_run(fake_redis, start(plan_id)).status == "completed"


def test_a_lost_redis_reply_during_setup_still_starts_the_run(fake_redis, project_root, fake_agent_client, start, unfinished) -> None:
    plan_id = plan_resume(fake_redis, unfinished, set(), project_root, "m1").plan_id
    fake_redis.lost_replies = 1

    run = get_run(fake_redis, start(plan_id))

    assert run.status == "completed"
    assert get_run(fake_redis, unfinished).resumed_by == run.run_id
    assert len(fake_agent_client.calls) == 2


def test_resuming_an_older_run_keeps_all_of_it_for_good(fake_redis, project_root, start, unfinished) -> None:
    keys = [f"run:{unfinished}", *(f"node:{unfinished}:{a}" for a in "abcd")]
    fake_redis.ttls.update(dict.fromkeys(keys, 100))

    start(plan_resume(fake_redis, unfinished, set(), project_root, "m1").plan_id)

    assert not set(keys) & set(fake_redis.ttls)


def test_recovering_an_older_run_keeps_all_of_it_for_good(fake_redis, project_root) -> None:
    mirror = Mirror(fake_redis)
    mirror.provision_run("r", "p", blueprint([agent("a", parent_id=None), agent("b")]), "m")
    mirror.write_node("r", "a", status="completed", result="x")
    fake_redis.ttls.update({"run:r": 100, "node:r:a": 100})

    recover_interrupted_runs(fake_redis)

    assert fake_redis.ttls == {}


def test_a_deleted_file_counts_as_changed(fake_redis, project_root, unfinished) -> None:
    (project_root / "a.py").unlink()

    preview = preview_resume(fake_redis, unfinished, set(), project_root)
    assert _by_id(preview.agents)["a"].changed_files == ["a.py"]


def test_an_unreadable_path_affects_only_its_own_agent(fake_redis, project_root, start) -> None:
    too_long = node("f", source="local_docs", source_ref="x" * 300)
    plan = blueprint([agent("a", parent_id=None, nodes=[too_long]), agent("b")])

    run = get_run(fake_redis, start(save_plan(fake_redis, plan)))

    assert run.error is None
    assert _by_id(run.agents)["b"].status == "completed"
    assert fingerprint(project_root, "x" * 300) is None


def test_plan_lifetimes(fake_redis, project_root, unfinished) -> None:
    plan_id = plan_resume(fake_redis, unfinished, set(), project_root, "m1").plan_id

    assert fake_redis.ttls[f"plan:{plan_id}"] == PLAN_TTL_SECONDS
    assert fake_redis.ttls[f"plan:{plan_id}:resume"] > PLAN_TTL_SECONDS


def test_runs_list(api, fake_redis, project_root, start, unfinished) -> None:
    newer = start(plan_resume(fake_redis, unfinished, set(), project_root, "m1").plan_id)
    fake_redis.hset("run:broken", {"intent": "x", "agents": "{not json"})

    runs = api.get("/api/runs").json()["runs"]

    assert [r["run_id"] for r in runs] == [newer, unfinished, "broken"]
    assert [(r["status"], r["completed_count"], r["agent_count"]) for r in runs[:2]] == [("completed", 4, 4), ("failed", 2, 4)]
    assert (runs[0]["resumed_from"], runs[1]["resumed_by"]) == (unfinished, newer)
    assert [r["readable"] for r in runs] == [True, True, False]


def test_empty_list_and_redis_down(api, fake_redis) -> None:
    assert api.get("/api/runs").json() == {"runs": [], "store_error": None}
    fake_redis.down = True
    listed = api.get("/api/runs").json()
    assert listed["runs"] == []
    assert "not reachable" in listed["store_error"]
    for response in (api.get("/api/runs/x/resume"), api.post("/api/runs/x/resume", json={})):
        assert (response.status_code, response.json()["error_code"]) == (503, "runs.store_unavailable")


def test_preflight_asks_only_about_agents_that_will_run(api, fake_redis, unfinished, project_root) -> None:
    plan = api.post(f"/api/runs/{unfinished}/resume", json={}).json()
    checklist = api.post("/api/preflight/checklist", json={"plan_id": plan["plan_id"]}).json()
    assert [g["agent_id"] for g in checklist["agents"]] == ["b", "c"]

    again = api.post(f"/api/runs/{unfinished}/resume", json={"rerun": ["a"]}).json()
    items = api.post("/api/preflight/checklist", json={"plan_id": again["plan_id"]}).json()["agents"][0]["items"]
    assert [i["target"] for i in items] == ["a.py", "gone.py"]

    started = api.post("/api/runs", json={"plan_id": plan["plan_id"], "decisions": []})
    assert started.status_code == 200
    assert api.get(f"/api/runs/{started.json()['run_id']}").json()["resumed_from"] == unfinished


def test_task_types_survive_a_resume(fake_redis, fake_agent_client, project_root, start) -> None:
    fake_agent_client.behaviors["b"] = _fail
    agents = [agent("a", parent_id=None), agent("b", depends_on=["a"])]
    for spec, kind in zip(agents, ("plan", "test"), strict=True):
        spec.task_type = kind
    run_id = start(save_plan(fake_redis, blueprint(agents)))
    fake_agent_client.behaviors.clear()

    plan = plan_resume(fake_redis, run_id, set(), project_root, "m1")

    assert [a.task_type for a in plan.agents] == ["test"]
    assert [a.task_type for a in get_run(fake_redis, start(plan.plan_id)).agents] == ["plan", "test"]


def test_a_kept_result_counts_at_its_real_length(fake_redis, fake_agent_client, project_root, start) -> None:
    """b depends on kept a: the resume plan and the run it starts count a's
    real result, not a's estimated output."""
    long_result = "r" * 30_000
    fake_agent_client.behaviors["a"] = lambda _kw: long_result
    fake_agent_client.behaviors["b"] = _fail
    plan = blueprint([agent("a", parent_id=None), agent("b", depends_on=["a"])])
    unfinished = start(save_plan(fake_redis, plan))
    fake_agent_client.behaviors.clear()

    resumed = plan_resume(fake_redis, unfinished, set(), project_root, "m1")
    without_kept = estimate_plan(agents_to_run(plan, ResumeNote(run_id=unfinished, kept=["a"])), project_root, "m1")
    b = next(a for a in resumed.agents if a.node_id == "b")
    b_without = next(a for a in without_kept.agents if a.node_id == "b")
    assert get_run(fake_redis, unfinished).agents[0].result == long_result
    assert b.estimated_tokens - b_without.estimated_tokens == pytest.approx(len(long_result) / CHARS_PER_TOKEN, abs=1)

    run = get_run(fake_redis, start(resumed.plan_id))
    assert _by_id(run.agents)["b"].estimated_tokens == b.estimated_tokens


def test_the_resume_endpoint_estimates_for_the_project_and_configured_model(
    api, fake_redis, fake_agent_client, project_root, claude_dir, start, monkeypatch
) -> None:
    """`POST /api/runs/{id}/resume` estimates with the real project files and
    the configured model, and the run it starts carries the same figures."""
    for name in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_MODEL"):
        monkeypatch.delenv(name, raising=False)
    (claude_dir / "settings.json").write_text(json.dumps({"model": "sonnet"}), encoding="utf-8")
    (project_root / "big.py").write_text("x" * 3_000, encoding="utf-8")
    files = [node("f", source="codebase_file", source_ref="big.py")]
    plan = blueprint([agent("a", parent_id=None, nodes=files), agent("b")], project_root)
    fake_agent_client.behaviors["b"] = _fail
    unfinished = start(save_plan(fake_redis, plan))
    fake_agent_client.behaviors.clear()

    response = api.post(f"/api/runs/{unfinished}/resume", json={"rerun": ["a"]})

    assert response.status_code == 200
    a = response.json()["agents"][0]
    assert a["node_id"] == "a"
    without_file = estimate_plan(plan, project_root / "elsewhere", "claude-sonnet-5-5").agents[0]
    note = "### big.py\n(not readable: missing or outside the project, so not included)"
    assert a["estimated_tokens"] - without_file.estimated_tokens == pytest.approx(
        (3_000 - len(note)) / CHARS_PER_TOKEN, abs=1
    )
    output = OUTPUT_TOKENS.get(a["task_type"], DEFAULT_OUTPUT_TOKENS)
    sonnet_in, sonnet_out = prices_for("claude-sonnet-5-5")
    assert (sonnet_in, sonnet_out) == (2.0, 10.0)
    assert a["estimated_cost_usd"] == pytest.approx(
        ((a["estimated_tokens"] - output) * sonnet_in + output * sonnet_out) / 1_000_000
    )

    items = api.post("/api/preflight/checklist", json={"plan_id": response.json()["plan_id"]}).json()["agents"]
    decisions = [{"agent_id": g["agent_id"], "node_id": i["node_id"], "approved": True} for g in items for i in g["items"]]
    started = api.post("/api/runs", json={"plan_id": response.json()["plan_id"], "decisions": decisions})
    run = api.get(f"/api/runs/{started.json()['run_id']}").json()
    assert run["model"] == "claude-sonnet-5-5"
    ran = run["agents"][0]
    assert ran["agent_id"] == "a"
    assert (ran["estimated_tokens"], ran["estimated_duration_seconds"]) == (
        a["estimated_tokens"],
        a["estimated_duration_seconds"],
    )
