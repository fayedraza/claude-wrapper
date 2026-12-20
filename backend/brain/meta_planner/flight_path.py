"""Flight path (Story 2.3): a pure-Python, deterministic pass over one
agent's already-resolved context graph -- no second LLM call (AD-7).

`select_flight_path` never trusts the LLM for `flight_path`, even though the
field exists on the same `AgentSpec` schema Claude fills in -- it is always
overwritten here (mirrors `node_id`'s "hint, always overwritten" precedent).

Flight path = exactly the `required=true` nodes on that agent, ordered by a
DFS over their own `neighbors` -- local relations only, no global lookahead
across the whole graph. Nothing here ever drops a required node.

Token, time and cost estimates are computed for the whole plan at once, in
`estimate.py`, because an agent's input includes what its dependencies
write.
"""

from __future__ import annotations

from pathlib import Path

from .models import AgentSpec, Node


def resolve_under_project(project_root: Path, source_ref: str) -> Path | None:
    """Resolve `source_ref` against `project_root` and return it only if it
    is a real file *and* actually lives under `project_root` -- never trust
    an LLM-proposed `source_ref` as a safe, in-bounds path (mirrors
    `sanitize_slug`'s treatment of LLM-proposed path hints elsewhere in this
    package). Returns `None` on any missing/hallucinated/out-of-bounds path,
    never raises.
    """
    try:
        resolved = (project_root / source_ref).resolve()
        root_resolved = project_root.resolve()
    except (OSError, ValueError, RuntimeError):
        # OSError: e.g. a component too long / invalid on this platform.
        # ValueError: e.g. an embedded null byte in the path string.
        # RuntimeError: `Path.resolve()` raises this on a symlink loop.
        # Any of these means the LLM-proposed source_ref is malformed --
        # treat it exactly like a missing file, never propagate.
        return None
    if not resolved.is_file():
        return None
    try:
        resolved.relative_to(root_resolved)
    except ValueError:
        # Resolves to a real file, but outside project_root (e.g. a
        # "../../etc/passwd"-style source_ref) -- treat exactly like a
        # missing file, not a security exception.
        return None
    return resolved


def _order_required_nodes(required_nodes: list[Node]) -> list[str]:
    """DFS pre-order traversal over `neighbors`, restricted to this agent's
    own required nodes (AD-7: local relations only, no global lookahead).
    Traversal starts from each required node in its original `nodes`-list
    order (so the result is deterministic even when the graph has more than
    one connected component), and a neighbor pointing at a non-required (or
    dangling) node_id is simply not followed -- it was already dropped/kept
    out of `by_id` upstream.

    Implemented as an explicit-stack iterative DFS (rather than recursive)
    so an arbitrarily long chain of required nodes can never overflow
    Python's call stack with a `RecursionError`.
    """
    by_id = {node.node_id: node for node in required_nodes}
    visited: set[str] = set()
    order: list[str] = []

    for node in required_nodes:
        if node.node_id in visited:
            continue
        stack = [node.node_id]
        while stack:
            node_id = stack.pop()
            if node_id in visited:
                continue
            visited.add(node_id)
            order.append(node_id)
            # Push neighbors in reverse so they pop off the stack (and thus
            # get visited) in the same left-to-right order the old
            # recursive pre-order DFS visited them in.
            neighbors = [n for n in by_id[node_id].neighbors if n in by_id]
            stack.extend(reversed(neighbors))
    return order


def select_flight_path(agent: AgentSpec) -> AgentSpec:
    """Return `agent` with its server-computed `flight_path`, overwriting
    whatever the LLM proposed. No required nodes -> `[]`."""
    required_nodes = [node for node in agent.nodes if node.required]
    return agent.model_copy(update={"flight_path": _order_required_nodes(required_nodes)})
