"""MCP servers revoked during a run (Story 4.2).

Memory only, per run, keyed by (name, scope) like every server here. Once a
server is revoked in a run nothing in that run starts it again: each
agent's call leaves it out before starting its servers (`runtime.ToolBox`),
and no agent waits on its setup or sign-in (`engine.dispatch`). Cleared
when the run's thread ends (`engine.stop.unregister`); a resumed run is a
new run, approved afresh.
"""

from __future__ import annotations

import threading

ServerKey = tuple[str, str]  # (name, scope)

_lock = threading.Lock()
_runs: dict[str, set[ServerKey]] = {}
# The revoked servers whose history line is saved in the run.
_recorded: dict[str, set[ServerKey]] = {}


def problem(server: str) -> str:
    """The server problem shown on each agent that went on without it."""
    return f"You revoked {server} during the run."


def revoke(run_id: str, key: ServerKey) -> bool:
    """Mark the server revoked for the run. False if it was already."""
    with _lock:
        keys = _runs.setdefault(run_id, set())
        if key in keys:
            return False
        keys.add(key)
        return True


def is_revoked(run_id: str | None, key: ServerKey) -> bool:
    if run_id is None:
        return False
    with _lock:
        return key in _runs.get(run_id, ())


def revoked(run_id: str) -> set[ServerKey]:
    with _lock:
        return set(_runs.get(run_id, ()))


def recorded(run_id: str, key: ServerKey) -> bool:
    """Whether its line is in the run's history yet."""
    with _lock:
        return key in _recorded.get(run_id, ())


def mark_recorded(run_id: str, key: ServerKey) -> None:
    with _lock:
        if key in _runs.get(run_id, ()):
            _recorded.setdefault(run_id, set()).add(key)


def end_run(run_id: str) -> None:
    with _lock:
        _runs.pop(run_id, None)
        _recorded.pop(run_id, None)


def clear_all() -> None:
    with _lock:
        _runs.clear()
        _recorded.clear()
