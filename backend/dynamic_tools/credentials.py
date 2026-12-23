"""Credentials given for a found MCP server during one run (Story 4.3a).

Kept in this process's memory only, per run and per server, and shared by
every agent of the run that uses the server: never written to Redis, the
mirror, logs, responses, plans, saved runs, or sent to Claude. Every value
is registered with scrubbing as it is given, so it is hidden from every log
record and tool result. A run must be open (`open_run`, while its agents
run here) to be given anything; everything is cleared when the run ends or
is stopped, and a resumed run asks again. A server the developer chose to
go on without, or whose keys were rejected too often, is remembered too.

Story 4.3b, the hold: when a run ends (finished, failed or stopped) its
values are not cleared at once but held, in memory only, for its "Keep
this server" offer: at most `HOLD_SECONDS` after the run ends, then they
are cleared by a timer. Keeping or dismissing a server releases its values
at once, and the backend stopping clears every hold (`clear_all`). Held
values are never used to start a server (`get` serves only open runs), and
a run opened again starts with nothing, so a resumed run asks again. The
found servers that started in a run are remembered too (names only).

Story 4.3f: a company's own hosted server's personal token, or your app's
client ID and secret, are given with `hold=False`: they are never held for
a Keep offer (keeping such a server saves only its URL), so they go as soon
as the run ends or is stopped. Its sign-in's tokens live in `oauth.py`.
"""

from __future__ import annotations

import threading
import time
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
    # Story 4.3b: when the hold ends (monotonic seconds), once the run ended.
    held_until: float | None = None
    timer: threading.Timer | None = None
    # Its agents have stopped (the run's thread ended): values given and
    # rejected need no scrubbing any more, only the held ones.
    final: bool = False
    # Story 4.3f: servers whose values are dropped when the run ends,
    # never held.
    unheld: set[ServerKey] = field(default_factory=set)


_runs: dict[str, _RunCredentials] = {}
_active: set[str] = set()
_lock = threading.Lock()

# Story 4.3b: how long a finished run's credentials are held for its Keep
# offer.
HOLD_SECONDS = 30 * 60
# The found servers that started at least once, per run: names only, kept
# a week in memory (never a value).
STARTED_SECONDS = 7 * 24 * 60 * 60
_started: dict[str, tuple[float, set[ServerKey]]] = {}

SKIPPED_BY_YOU = "you chose to continue without it"


def _owner(run_id: str) -> str:
    return f"credentials:{run_id}"


def _register(run_id: str, entry: _RunCredentials) -> None:
    entry.seen.update(v for given in entry.values.values() for v in given.values())
    scrub.register(_owner(run_id), scrub.secret_parts(env=sorted(entry.seen)))


def open_run(run_id: str) -> None:
    """The run's agents are running in this process. Anything still held
    for it is dropped: a run opened again asks again."""
    with _lock:
        entry = _runs.get(run_id)
        if entry is not None and entry.held_until is not None:
            _drop(run_id)
        _active.add(run_id)


def is_open(run_id: str) -> bool:
    with _lock:
        return run_id in _active


def _entry(run_id: str) -> _RunCredentials:
    if run_id not in _active:
        raise RunNotOpenError(run_id)
    return _runs.setdefault(run_id, _RunCredentials())


def give(run_id: str, key: ServerKey, values: Mapping[str, str], *, hold: bool = True) -> None:
    """Keep `values` (credential name -> value) for one server of one run.
    Raises `RunNotOpenError` once the run has ended. `hold=False` (Story
    4.3f): never held for a Keep offer once the run ends."""
    with _lock:
        entry = _entry(run_id)
        entry.values[key] = dict(values)
        entry.skipped.pop(key, None)
        if hold:
            entry.unheld.discard(key)
        else:
            entry.unheld.add(key)
        _register(run_id, entry)


def skip(run_id: str, key: ServerKey, why: str = SKIPPED_BY_YOU) -> None:
    """The run goes on without this server."""
    with _lock:
        entry = _entry(run_id)
        entry.values.pop(key, None)
        entry.skipped[key] = why


def get(run_id: str | None, key: ServerKey) -> dict[str, str] | None:
    """What was given for a server of an open run (never a held one)."""
    if run_id is None:
        return None
    with _lock:
        entry = _runs.get(run_id) if run_id in _active else None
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


def revoke(run_id: str, key: ServerKey) -> None:
    """Story 4.2: the server was revoked during the run. What was given
    for it goes now, held or not, and it is no longer counted as started
    (so it is never offered to keep). The values stay registered with
    scrubbing only, until the run's agents have stopped, so a late log
    line still hides them."""
    with _lock:
        entry = _runs.get(run_id)
        if entry is not None:
            entry.values.pop(key, None)
            entry.unheld.discard(key)
            entry.rejections.pop(key, None)
            if entry.final and entry.held_until is not None and not entry.values:
                _drop(run_id)
            elif entry.final:
                _rescrub(run_id, entry)
        started_keys = _started.get(run_id)
        if started_keys is not None:
            started_keys[1].discard(key)


def _drop(run_id: str) -> None:
    """Forget a run's values (`_lock` held)."""
    entry = _runs.pop(run_id, None)
    if entry is not None and entry.timer is not None:
        entry.timer.cancel()
    scrub.register(_owner(run_id), ())


def clear(run_id: str) -> None:
    """Forget everything given for a run, held values included."""
    with _lock:
        _drop(run_id)
        _active.discard(run_id)


def _expire(run_id: str) -> None:
    with _lock:
        entry = _runs.get(run_id)
        if entry is not None and entry.held_until is not None and entry.held_until <= time.monotonic():
            _drop(run_id)


def _rescrub(run_id: str, entry: _RunCredentials) -> None:
    """Once the agents have stopped, only held values stay registered."""
    if entry.final:
        entry.seen = {v for given in entry.values.values() for v in given.values()}
    scrub.register(_owner(run_id), scrub.secret_parts(env=sorted(entry.seen)))


def end_run(run_id: str, hold_seconds: float | None = None, *, final: bool = True) -> None:
    """The run ended or was stopped: nothing more can be given, and what was
    given is held for its Keep offer for at most `HOLD_SECONDS` (Story
    4.3b), then cleared. Ending a run again never extends its hold.

    `final=False` (Stop, while its agents may still be stopping): rejected
    values stay registered with scrubbing too, until `final` (the run's
    thread ended) or the hold ends."""
    seconds = HOLD_SECONDS if hold_seconds is None else hold_seconds
    with _lock:
        _active.discard(run_id)
        entry = _runs.get(run_id)
        if entry is None:
            if final:
                scrub.register(_owner(run_id), ())
            return
        entry.final = entry.final or final
        for key in entry.unheld:
            # Story 4.3f: tokens and client details are never held.
            entry.values.pop(key, None)
        if entry.held_until is None:
            entry.skipped.clear()
            entry.rejections.clear()
            entry.held_until = time.monotonic() + seconds
            timer = threading.Timer(seconds, _expire, (run_id,))
            timer.daemon = True
            entry.timer = timer
            timer.start()
        if entry.final and not entry.values:
            _drop(run_id)
            return
        _rescrub(run_id, entry)


def held(run_id: str, key: ServerKey) -> dict[str, str] | None:
    """The values held for one server of a run that ended, while its hold
    lasts (Story 4.3b)."""
    with _lock:
        entry = _runs.get(run_id)
        if entry is None or entry.held_until is None:
            return None
        if entry.held_until <= time.monotonic():
            _drop(run_id)
            return None
        given = entry.values.get(key)
        return dict(given) if given is not None else None


def release(run_id: str, key: ServerKey) -> None:
    """Kept or dismissed: forget what is held for that server now."""
    with _lock:
        entry = _runs.get(run_id)
        if entry is None or entry.held_until is None:
            return
        entry.values.pop(key, None)
        if entry.final and not entry.values:
            _drop(run_id)
            return
        _rescrub(run_id, entry)


def clear_all() -> None:
    """The backend is stopping: forget every run's values and holds."""
    with _lock:
        for run_id in list(_runs):
            _drop(run_id)
        _active.clear()


def mark_started(run_id: str | None, key: ServerKey) -> None:
    """A found server of this run started (Story 4.3b). Names only."""
    if run_id is None:
        return
    now = time.monotonic()
    with _lock:
        for old in [r for r, (at, _) in _started.items() if at + STARTED_SECONDS <= now]:
            del _started[old]
        _, keys = _started.get(run_id, (now, set()))
        keys.add(key)
        _started[run_id] = (now, keys)


def started(run_id: str) -> set[ServerKey]:
    """The found servers that started at least once in a run, as far as
    this process knows."""
    with _lock:
        entry = _started.get(run_id)
        if entry is None or entry[0] + STARTED_SECONDS <= time.monotonic():
            return set()
        return set(entry[1])
