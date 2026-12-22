"""Credentials given for a found MCP server during one run (Story 4.3a).

Kept in this process's memory only, per run and per server, and shared by
every agent of the run that uses the server: never written to Redis, the
mirror, logs, responses, plans, saved runs, or sent to Claude. Every value
is registered with scrubbing as it is given, so it is hidden from every log
record and tool result. A run must be open (`open_run`, while its agents
run here) to be given anything; everything is cleared when the run ends or
is stopped, and a resumed run asks again. A server the developer chose to
go on without, or whose keys were rejected too often, is remembered too.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass, field

from . import scrub

ServerKey = tuple[str, str]  # (name, scope)

# Keys rejected this many times for one server: the run goes on without it.
MAX_REJECTIONS = 3


class RunNotOpenError(Exception):
    """The run isn't running in this process (it ended or the backend
    restarted), so nothing can be given for it."""


@dataclass
class _RunCredentials:
    values: dict[ServerKey, dict[str, str]] = field(default_factory=dict)
    # Skipped servers, with why.
    skipped: dict[ServerKey, str] = field(default_factory=dict)
    rejections: dict[ServerKey, int] = field(default_factory=dict)
    # Every value given in this run, rejected ones included, for scrubbing.
    seen: set[str] = field(default_factory=set)


_runs: dict[str, _RunCredentials] = {}
_active: set[str] = set()
_lock = threading.Lock()

SKIPPED_BY_YOU = "you chose to continue without it"


def _owner(run_id: str) -> str:
    return f"credentials:{run_id}"


def _register(run_id: str, entry: _RunCredentials) -> None:
    entry.seen.update(v for given in entry.values.values() for v in given.values())
    scrub.register(_owner(run_id), scrub.secret_parts(env=sorted(entry.seen)))


def open_run(run_id: str) -> None:
    """The run's agents are running in this process."""
    with _lock:
        _active.add(run_id)


def is_open(run_id: str) -> bool:
    with _lock:
        return run_id in _active


def _entry(run_id: str) -> _RunCredentials:
    if run_id not in _active:
        raise RunNotOpenError(run_id)
    return _runs.setdefault(run_id, _RunCredentials())


def give(run_id: str, key: ServerKey, values: Mapping[str, str]) -> None:
    """Keep `values` (credential name -> value) for one server of one run.
    Raises `RunNotOpenError` once the run has ended."""
    with _lock:
        entry = _entry(run_id)
        entry.values[key] = dict(values)
        entry.skipped.pop(key, None)
        _register(run_id, entry)


def skip(run_id: str, key: ServerKey, why: str = SKIPPED_BY_YOU) -> None:
    """The run goes on without this server."""
    with _lock:
        entry = _entry(run_id)
        entry.values.pop(key, None)
        entry.skipped[key] = why


def get(run_id: str | None, key: ServerKey) -> dict[str, str] | None:
    if run_id is None:
        return None
    with _lock:
        entry = _runs.get(run_id)
        given = entry.values.get(key) if entry is not None else None
        return dict(given) if given is not None else None


def skipped(run_id: str | None, key: ServerKey) -> bool:
    return skip_reason(run_id, key) is not None


def skip_reason(run_id: str | None, key: ServerKey) -> str | None:
    if run_id is None:
        return None
    with _lock:
        entry = _runs.get(run_id)
        return entry.skipped.get(key) if entry is not None else None


def reject(run_id: str, key: ServerKey, used: Mapping[str, str] | None) -> int:
    """The server didn't start with `used`: forget them, unless someone has
    given others since, and return how many times its keys were rejected.
    The values stay registered with scrubbing until the run ends."""
    with _lock:
        entry = _runs.get(run_id)
        if entry is None:
            return 0
        if used is not None and entry.values.get(key) == dict(used):
            entry.values.pop(key, None)
        entry.rejections[key] = entry.rejections.get(key, 0) + 1
        return entry.rejections[key]


def clear(run_id: str) -> None:
    """Forget everything given for a run that ended or was stopped."""
    with _lock:
        _runs.pop(run_id, None)
        _active.discard(run_id)
        scrub.register(_owner(run_id), ())
