"""Working time, apart from time spent waiting on the developer.

An agent records each pause (trouble, or any later pause that waits on the
developer) as a `[start, end]` interval; `end` is None while it is open.

- An agent's working time is its end (finish, or now while it runs) minus
  its start minus its pauses. An open pause counts up to that end.
- A run's working time is its wall time (first agent start to the run's end)
  minus the time it was blocked only on the developer: at least one pause
  open and no agent working.
- A gap when no agent is active at all (between one agent finishing and
  the next starting) has no pause open, so it counts as working time.
- A backend restart while an agent is paused: the downtime counts as
  waiting on the developer, since the pause stays open until recovery
  settles the agent and closes it at the settle time.
- Once the run has finished, an agent with no finish of its own measures to
  the run's end, and neither it nor the run is "paused" any more.

Malformed data is read the same way on both sides: an entry with a
missing or null end is open; an entry whose start or end can't be read as an
ISO time is ignored; an agent whose `started_at` can't be read has no time
and is left out of the run (an unreadable `finished_at` reads as none).

`frontend/lib/timing.ts` applies the same rule; both are tested on the
cases in `tests/engine/fixtures/timing_cases.json`.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

# The ISO form both sides accept: date, time, up to 6 fraction digits, and
# Z or an offset. Anything else is unreadable (JS's Date.parse is looser).
_ISO = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)$")


def read_time(value: Any) -> float | None:
    """An ISO time as POSIX seconds, or None if it can't be read."""
    if not isinstance(value, str) or not _ISO.match(value):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def parse_time(value: str) -> float:
    """An ISO time as POSIX seconds; raises ValueError if unreadable."""
    seconds = read_time(value)
    if seconds is None:
        raise ValueError(f"not an ISO time: {value!r}")
    return seconds


def _merged(intervals: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    merged: list[tuple[float, float]] = []
    for start, end in sorted(i for i in intervals if i[1] > i[0]):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _readable(pauses: Any) -> list[tuple[float, float | None]]:
    """Each readable pause as (start, end); end None while it is open."""
    out: list[tuple[float, float | None]] = []
    for pause in pauses if isinstance(pauses, list | tuple) else ():
        if not isinstance(pause, list | tuple) or not pause:
            continue
        opened = read_time(pause[0])
        raw_end = pause[1] if len(pause) > 1 else None
        closed = None if raw_end is None else read_time(raw_end)
        if opened is None or (raw_end is not None and closed is None):
            continue
        out.append((opened, closed))
    return out


def _clipped(pauses: list[tuple[float, float | None]], start: float, end: float) -> list[tuple[float, float]]:
    """Pauses clipped to [start, end]; an open pause runs to `end`."""
    return _merged((max(a, start), min(end if b is None else b, end)) for a, b in pauses)


def _is_open(pauses: list[tuple[float, float | None]]) -> bool:
    return any(b is None for _, b in pauses)


@dataclass(frozen=True)
class Timing:
    working: float
    waited: float
    # A pause is open at the end measured to.
    paused: bool = False


def agent_timing(
    started_at: str | None,
    finished_at: str | None,
    pauses: Iterable[Sequence[str | None]],
    now: float,
    run_end: float | None = None,
) -> Timing | None:
    """None if the agent never started (or its start can't be read).
    `run_end` is the run's end, once the run has finished."""
    start = read_time(started_at)
    if start is None:
        return None
    readable = _readable(list(pauses))
    finish = read_time(finished_at)
    if finish is not None:
        end = finish
    elif run_end is not None:
        end = run_end
    else:
        end = now
    end = max(start, end)
    waited = sum(b - a for a, b in _clipped(readable, start, end))
    paused = finish is None and run_end is None and _is_open(readable)
    return Timing(working=max(0.0, end - start - waited), waited=waited, paused=paused)


@dataclass(frozen=True)
class AgentTimes:
    started_at: str | None
    finished_at: str | None
    pauses: Sequence[Sequence[str | None]] = ()


def run_timing(agents: Iterable[AgentTimes], end: float, finished: bool = False) -> Timing | None:
    """The run's working and waited time up to `end`, over the agents
    counted in it. None if none of them started. `finished`: the run has
    ended, so it is never "paused"."""
    starts = [(read_time(a.started_at), a) for a in agents]
    starts = [(s, a) for s, a in starts if s is not None]
    if not starts:
        return None
    first = min(s for s, _ in starts)
    end = max(first, end)
    spans: list[tuple[float, float, list[tuple[float, float]], bool]] = []
    for start, agent in starts:
        finish = read_time(agent.finished_at)
        stop = max(start, end if finish is None else min(end, finish))
        readable = _readable(list(agent.pauses))
        spans.append((start, stop, _clipped(readable, start, stop), finish is None and _is_open(readable)))
    open_pause = not finished and any(is_open for *_, is_open in spans)
    cuts = sorted({first, end, *(t for s, e, ps, _ in spans for t in (s, e, *(x for p in ps for x in p)))})
    if len(cuts) < 2:
        # No time has passed: paused if a pause is open right now.
        return Timing(working=0.0, waited=0.0, paused=open_pause)
    waited = 0.0
    paused_at_end = False
    for a, b in zip(cuts, cuts[1:], strict=False):
        if not first <= a < b <= end:
            continue
        mid = (a + b) / 2
        active = [ps for s, e, ps, _ in spans if s <= mid < e]
        paused = [any(p0 <= mid < p1 for p0, p1 in ps) for ps in active]
        blocked = any(paused) and all(paused)
        if blocked:
            waited += b - a
        if b == end:
            paused_at_end = blocked
    return Timing(working=max(0.0, end - first - waited), waited=waited, paused=paused_at_end and open_pause)
