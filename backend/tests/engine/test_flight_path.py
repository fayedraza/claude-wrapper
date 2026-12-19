"""Story 3.4: the live flight path within an agent. Agents report the context
node they start working from with a `@@node: <id>` line; the engine records
the sequence on the agent and keeps the lines out of every result."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from brain.claude_model import ResolvedModel
from brain.meta_planner.preflight import PreflightDecision, build_checklist
from engine.agent_call import NodeMarkers, build_user_message, strip_markers
from engine import saved_runs
from engine.mirror import Mirror
from engine.models import MAX_ENTERED_NODES
from engine.plan_store import save_plan
from engine.resume import plan_resume
from engine.runs import get_run, launch_in_thread, start_run
from engine.saved_runs import import_if_missing, save_run
from engine.stop import stop_agent
from tests.conftest import FakeRedis

from .conftest import agent, agent_client_factory, blueprint, node, wait_until

# --- the marker parser ------------------------------------------------------


def _reported(pieces: list[str], known=("n1", "n2", "n3")) -> list[str]:
    seen: list[str] = []
    markers = NodeMarkers(known, seen.append)
    for piece in pieces:
        markers.feed(piece)
    markers.end_block()
    return seen


def test_markers_following_the_plan() -> None:
    assert _reported(["@@node: n1\nreading\n@@node: n2\nmore\n@@node: n3\ndone"]) == ["n1", "n2", "n3"]


def test_a_marker_split_across_pieces_is_recognised_once() -> None:
    assert _reported(["intro\n@@no", "de: n", "1", "\nwork\n"]) == ["n1"]


def test_an_unfinished_line_is_never_acted_on_until_complete() -> None:
    seen: list[str] = []
    markers = NodeMarkers(["n1"], seen.append)
    markers.feed("@@node: n1")
    assert seen == []
    markers.feed("\n")
    assert seen == ["n1"]


def test_the_last_line_of_a_block_counts() -> None:
    assert _reported(["text\n@@node: n2"]) == ["n2"]


def test_off_plan_and_out_of_order_nodes_are_recorded_as_they_happen() -> None:
    assert _reported(["@@node: n3\n@@node: n1\n@@node: n3\n"]) == ["n3", "n1", "n3"]


def test_repeating_the_current_node_changes_nothing() -> None:
    assert _reported(["@@node: n1\n@@node: n1\n@@node:n1  \n"]) == ["n1"]


def test_unknown_ids_are_ignored() -> None:
    assert _reported(["@@node: nope\n@@node: n1\n"]) == ["n1"]


def test_an_unknown_id_is_logged_with_the_agent_and_its_known_nodes(caplog) -> None:
    markers = NodeMarkers(["n1", "n2"], lambda _node_id: None, "researcher")
    with caplog.at_level(logging.WARNING, logger="engine.agent_call"):
        markers.feed("@@node: n_1\n@@node: n1\n")
    assert [r.getMessage() for r in caplog.records] == [
        "agent researcher reported unknown context node 'n_1'; known: ['n1', 'n2']"
    ]


@pytest.mark.parametrize(
    "text",
    [
        "see @@node: n1\n",
        " @@node: n1\n",
        "@@node: n1 and more\n",
        "```diff\n@@node: n1\n```\n",
        "~~~~\n@@node: n1\n~~~\n~~~~\n",
    ],
)
def test_lines_that_are_not_markers(text: str) -> None:
    assert _reported([text]) == []


def test_a_marker_after_a_closed_code_block_counts() -> None:
    assert _reported(["```\n@@node: n1\n```\n@@node: n2\n"]) == ["n2"]


def test_stripping_removes_every_marker_line_but_keeps_code() -> None:
    text = "@@node: n1\nFirst.\n@@node: nope\r\nSecond.\n```\n@@node: n2\n```\nsee @@node: n3"
    assert strip_markers(text) == "First.\nSecond.\n```\n@@node: n2\n```\nsee @@node: n3"


# --- the prompt -------------------------------------------------------------


def test_the_agent_is_told_its_nodes_in_planned_order(project_root: Path) -> None:
    spec = agent(
        "a",
        project_root,
        parent_id=None,
        nodes=[node("n1", neighbors=["n2"]), node("n2", topic="Second\ntopic", neighbors=["n1"]), node("x", required=False)],
    )
    spec.flight_path = ["n2", "n1"]

    message = build_user_message("intent", spec, {}, project_root)

    assert "1. n2: Second topic\n2. n1: n1" in message
    assert "`@@node: <node_id>`" in message
    assert "x:" not in message


def test_an_agent_without_context_gets_no_node_list(project_root: Path) -> None:
    assert "@@node" not in build_user_message("intent", agent("a", project_root, parent_id=None), {}, project_root)


# --- the engine ---------------------------------------------------------------


def _start(fake_redis, client, project_root: Path, agents, launch=lambda task: task()) -> str:
    bp = blueprint(agents)
    decisions = [
        PreflightDecision(agent_id=i.agent_id, node_id=i.node_id, approved=True)
        for g in build_checklist(bp, project_root / ".claude").agents
        for i in g.items
    ]
    return start_run(
        save_plan(fake_redis, bp),
        decisions,
        redis_client=fake_redis,
        project_root=project_root,
        model=ResolvedModel("m", "test"),
        make_client=agent_client_factory(client),
        checkpointer=InMemorySaver(),
        launch=launch,
    )


def _path_agent(agent_id: str, project_root: Path, **options):
    nodes = [node("n1", neighbors=["n2"]), node("n2", neighbors=["n1", "n3"]), node("n3", neighbors=["n2"])]
    return agent(agent_id, project_root, nodes=nodes, **options)


def _agents(fake_redis, run_id: str) -> dict:
    return {a.agent_id: a for a in get_run(fake_redis, run_id).agents}


def test_a_run_records_the_entered_nodes_and_keeps_markers_out_of_results(
    fake_redis, fake_agent_client, project_root, monkeypatch
) -> None:
    seen_live: list[tuple[str | None, list[str]]] = []

    def reply(_kwargs):
        return ["@@node: n1\nLooked at n1.\n@@no", "de: n2\nThen n2.\n@@node: nope\n@@node: n3\n", "All done."]

    fake_agent_client.behaviors["a"] = reply
    original = Mirror.transitions

    def watch(self, run_id, changes, **kwargs):
        written = original(self, run_id, changes, **kwargs)
        fields = changes.get("a", {})
        if "entered_nodes" in fields:
            node_view = _agents(fake_redis, run_id)["a"]
            seen_live.append((node_view.current_node, [e.node_id for e in node_view.entered_nodes]))
        return written

    monkeypatch.setattr(Mirror, "transitions", watch)
    run_id = _start(
        fake_redis,
        fake_agent_client,
        project_root,
        [_path_agent("a", project_root, parent_id=None), agent("b", project_root, depends_on=["a"])],
    )
    monkeypatch.undo()

    agents = _agents(fake_redis, run_id)
    assert seen_live == [("n1", ["n1"]), ("n2", ["n1", "n2"]), ("n3", ["n1", "n2", "n3"])]
    a = agents["a"]
    assert a.status == "completed"
    assert a.flight_path == ["n1", "n2", "n3"]
    assert [e.node_id for e in a.entered_nodes] == ["n1", "n2", "n3"]
    assert all(e.at.endswith("Z") for e in a.entered_nodes)
    assert a.current_node is None
    assert a.result == "Looked at n1.\nThen n2.\nAll done."
    assert "@@node" not in fake_agent_client.calls_for("b")[0]["messages"][0]["content"]
    assert "Looked at n1.\nThen n2.\nAll done." in fake_agent_client.calls_for("b")[0]["messages"][0]["content"]
    # An agent that never reports shows only its plan.
    assert (agents["b"].entered_nodes, agents["b"].current_node, agents["b"].flight_path) == ([], None, [])


def test_no_markers_means_no_record(fake_redis, fake_agent_client, project_root) -> None:
    run_id = _start(fake_redis, fake_agent_client, project_root, [_path_agent("a", project_root, parent_id=None)])

    a = _agents(fake_redis, run_id)["a"]
    assert (a.flight_path, a.entered_nodes, a.current_node) == (["n1", "n2", "n3"], [], None)


def test_an_agent_in_trouble_keeps_where_it_was(fake_redis, fake_agent_client, project_root) -> None:
    fake_agent_client.behaviors["a"] = lambda _kw: "@@node: n1\n@@node: n2\n"  # nothing but markers: no text

    run_id = _start(
        fake_redis, fake_agent_client, project_root, [_path_agent("a", project_root, parent_id=None)], launch=launch_in_thread
    )
    wait_until(lambda: _agents(fake_redis, run_id)["a"].status == "trouble")

    a = _agents(fake_redis, run_id)["a"]
    assert (a.current_node, [e.node_id for e in a.entered_nodes]) == ("n2", ["n1", "n2"])


def test_a_marker_after_a_stop_is_not_written(fake_redis, fake_agent_client, project_root, monkeypatch) -> None:
    run_ids: list[str] = []

    def stopped_meanwhile(_kwargs):
        # The agent was stopped before these pieces arrive.
        Mirror(fake_redis).transition(run_ids[0], "a", status="cancelled", error="Stopped by you")
        return ["@@node: n1\n", "late\n"]

    fake_agent_client.behaviors["a"] = stopped_meanwhile
    original = Mirror.provision_run

    def remember(self, run_id, *args, **kwargs):
        run_ids.append(run_id)
        return original(self, run_id, *args, **kwargs)

    monkeypatch.setattr(Mirror, "provision_run", remember)
    run_id = _start(fake_redis, fake_agent_client, project_root, [_path_agent("a", project_root, parent_id=None)])

    a = _agents(fake_redis, run_id)["a"]
    assert a.status == "cancelled"
    assert (a.entered_nodes, a.current_node) == ([], None)


# --- resume and saved files ---------------------------------------------------


def test_a_kept_agent_carries_its_record_into_a_resumed_run(fake_redis, fake_agent_client, project_root) -> None:
    fake_agent_client.behaviors["a"] = lambda _kw: "@@node: n2\nDone."

    def fail(_kwargs):
        raise TypeError("no credentials")

    fake_agent_client.behaviors["b"] = fail
    run_id = _start(
        fake_redis,
        fake_agent_client,
        project_root,
        [_path_agent("a", project_root, parent_id=None), agent("b", project_root, depends_on=["a"])],
    )
    fake_agent_client.behaviors.clear()
    before = _agents(fake_redis, run_id)["a"]

    plan = plan_resume(fake_redis, run_id, set())
    decisions = [
        PreflightDecision(agent_id=i.agent_id, node_id=i.node_id, approved=True)
        for g in build_checklist(plan, project_root / ".claude").agents
        for i in g.items
    ]
    new_id = start_run(
        plan.plan_id,
        decisions,
        redis_client=fake_redis,
        project_root=project_root,
        model=ResolvedModel("m", "test"),
        make_client=agent_client_factory(fake_agent_client),
        checkpointer=InMemorySaver(),
        launch=lambda task: task(),
    )

    kept = _agents(fake_redis, new_id)["a"]
    assert kept.kept_from == run_id
    assert kept.entered_nodes == before.entered_nodes
    assert [e.node_id for e in kept.entered_nodes] == ["n2"]
    assert kept.flight_path == ["n1", "n2", "n3"]


def test_the_record_is_saved_in_run_json_and_read_back(fake_redis, fake_agent_client, project_root) -> None:
    fake_agent_client.behaviors["a"] = lambda _kw: "@@node: n1\n@@node: n3\nDone."
    fake_agent_client.behaviors["b"] = lambda _kw: "@@node: n2\n"  # no text, so trouble; then cancelled
    run_id = _start(
        fake_redis,
        fake_agent_client,
        project_root,
        [_path_agent("a", project_root, parent_id=None), _path_agent("b", project_root, depends_on=["a"])],
        launch=launch_in_thread,
    )
    wait_until(lambda: _agents(fake_redis, run_id)["b"].status == "trouble")
    stop_agent(fake_redis, run_id, "b")
    wait_until(lambda: get_run(fake_redis, run_id).finished_at is not None)
    original = _agents(fake_redis, run_id)

    folder = project_root / save_run(fake_redis, run_id, project_root)
    saved = json.loads((folder / "run.json").read_text())
    assert saved["version"] == saved_runs.FORMAT_VERSION
    by_id = {a["agent_id"]: a for a in saved["agents"]}
    assert [e["node_id"] for e in by_id["a"]["entered_nodes"]] == ["n1", "n3"]
    assert by_id["a"]["flight_path"] == ["n1", "n2", "n3"]
    assert (by_id["b"]["status"], by_id["b"]["current_node"]) == ("cancelled", "n2")
    assert "@@node" not in (folder / "agents/a.md").read_text()
    assert "**Context nodes entered:** n1 → n3" in (folder / "agents/a.md").read_text()

    elsewhere = FakeRedis()
    import_if_missing(elsewhere, run_id, project_root)
    opened = {a.agent_id: a for a in Mirror(elsewhere).read_run(run_id).agents}
    for agent_id in ("a", "b"):
        assert opened[agent_id].entered_nodes == original[agent_id].entered_nodes
        assert opened[agent_id].flight_path == original[agent_id].flight_path
        assert opened[agent_id].current_node == original[agent_id].current_node


def test_files_from_before_the_record_still_open(fake_redis, fake_agent_client, project_root) -> None:
    run_id = _start(fake_redis, fake_agent_client, project_root, [_path_agent("a", project_root, parent_id=None)])
    folder = project_root / save_run(fake_redis, run_id, project_root)
    path = folder / "run.json"
    data = json.loads(path.read_text())
    data["version"] = 2
    for a in data["agents"]:
        for field in ("flight_path", "current_node", "entered_nodes"):
            del a[field]
    path.write_text(json.dumps(data))

    elsewhere = FakeRedis()
    import_if_missing(elsewhere, run_id, project_root)
    a = Mirror(elsewhere).read_run(run_id).agents[0]
    assert (a.status, a.flight_path, a.entered_nodes, a.current_node) == ("completed", [], [], None)


def test_past_the_cap_the_record_stops_but_the_current_node_follows(
    fake_redis, fake_agent_client, project_root
) -> None:
    markers = "".join(f"@@node: {'n1' if i % 2 == 0 else 'n2'}\n" for i in range(MAX_ENTERED_NODES + 3))
    fake_agent_client.behaviors["a"] = lambda _kw: markers + "@@node: n3\nDone."
    states: list[str | None] = []
    original = Mirror.transitions

    def watch(self, run_id, changes, **kwargs):
        written = original(self, run_id, changes, **kwargs)
        if "current_node" in changes.get("a", {}) and changes["a"].get("status") is None:
            states.append(Mirror(fake_redis).read_node(run_id, "a").get("current_node"))
        return written

    Mirror.transitions = watch
    try:
        run_id = _start(fake_redis, fake_agent_client, project_root, [_path_agent("a", project_root, parent_id=None)])
    finally:
        Mirror.transitions = original

    a = _agents(fake_redis, run_id)["a"]
    assert a.status == "completed"
    assert len(a.entered_nodes) == MAX_ENTERED_NODES
    assert states[-1] == "n3"  # still followed after the record was full
    assert len(states) == MAX_ENTERED_NODES + 4

    save_run(fake_redis, run_id, project_root)
    elsewhere = FakeRedis()
    import_if_missing(elsewhere, run_id, project_root)
    assert len(Mirror(elsewhere).read_run(run_id).agents[0].entered_nodes) == MAX_ENTERED_NODES


@pytest.mark.parametrize(
    "change",
    [
        lambda a: a.update(current_node="x" * 501),
        lambda a: a.update(flight_path=["x" * 501]),
        lambda a: a.update(entered_nodes=[{"node_id": "x" * 501, "at": "2026-12-18T10:00:00Z"}]),
    ],
)
def test_oversized_node_ids_in_a_saved_file_are_refused(fake_redis, fake_agent_client, project_root, change) -> None:
    run_id = _start(fake_redis, fake_agent_client, project_root, [_path_agent("a", project_root, parent_id=None)])
    folder = project_root / save_run(fake_redis, run_id, project_root)
    path = folder / "run.json"
    data = json.loads(path.read_text())
    change(data["agents"][0])
    path.write_text(json.dumps(data))

    assert saved_runs._read_entry(folder).problem == "run.json is damaged or was changed by hand."
    elsewhere = FakeRedis()
    import_if_missing(elsewhere, run_id, project_root)
    assert not Mirror(elsewhere).run_exists(run_id)
