"""Unit tests for `brain.meta_planner.flight_path` (Story 2.3): path
selection only. Estimates are covered in `test_estimate.py`."""

from pathlib import Path

from brain.meta_planner.flight_path import resolve_under_project, select_flight_path
from brain.meta_planner.models import AgentSpec


def _agent(nodes: list) -> AgentSpec:
    return AgentSpec(
        node_id="worker",
        parent_id="main-orchestrator",
        responsibility="x",
        depends_on=[],
        nodes=nodes,
    )


# ---- I/O matrix row 1: mixed required/optional nodes -----------------------


def test_flight_path_includes_only_required_nodes_ordered_by_neighbors(make_node) -> None:
    nodes = [
        make_node("a", required=True, neighbors=["b"]),
        make_node("b", required=True),
        make_node("c", required=False),
    ]
    agent = _agent(nodes)

    result = select_flight_path(agent)

    assert result.flight_path == ["a", "b"]


def test_flight_path_orders_disconnected_required_nodes_by_original_position(make_node) -> None:
    """Two required nodes with no neighbor edge between them still both
    appear, in their original nodes-list order."""
    nodes = [
        make_node("first", required=True),
        make_node("second", required=True),
    ]
    agent = _agent(nodes)

    result = select_flight_path(agent)

    assert result.flight_path == ["first", "second"]


def test_flight_path_does_not_follow_neighbor_into_optional_node(make_node) -> None:
    """A required node's neighbor that is itself not required is never
    pulled into the flight path."""
    nodes = [
        make_node("a", required=True, neighbors=["optional"]),
        make_node("optional", required=False),
    ]
    agent = _agent(nodes)

    result = select_flight_path(agent)

    assert result.flight_path == ["a"]


# ---- no required nodes --------------------------------------------------------


def test_flight_path_no_required_nodes_yields_empty_path(make_node) -> None:
    agent = _agent([make_node("optional_a", required=False), make_node("optional_b", required=False)])

    assert select_flight_path(agent).flight_path == []
    assert select_flight_path(_agent([])).flight_path == []


# ---- source_ref resolution ----------------------------------------------------


def test_resolve_under_project_rejects_missing_malformed_and_outside_paths(tmp_path: Path) -> None:
    """A hallucinated, malformed (null byte) or escaping source_ref is
    treated as missing -- never followed, never raises."""
    (tmp_path / "app.py").write_text("x", encoding="utf-8")
    outside = tmp_path.parent / "outside_secret.txt"
    outside.write_text("secret", encoding="utf-8")
    try:
        assert resolve_under_project(tmp_path, "app.py") == (tmp_path / "app.py").resolve()
        assert resolve_under_project(tmp_path, "does_not_exist.py") is None
        assert resolve_under_project(tmp_path, "foo\x00bar") is None
        assert resolve_under_project(tmp_path, "../outside_secret.txt") is None
    finally:
        outside.unlink(missing_ok=True)


# ---- never drops a required node regardless of cost -------------------------


def test_flight_path_covers_every_required_node_regardless_of_cost(make_node) -> None:
    """Design Notes: no budget enforcement -- every required node is always
    included, however large the resulting cost."""
    nodes = [make_node(f"n{i}", required=True) for i in range(25)]
    agent = _agent(nodes)

    result = select_flight_path(agent)

    assert set(result.flight_path) == {f"n{i}" for i in range(25)}
    assert len(result.flight_path) == 25
