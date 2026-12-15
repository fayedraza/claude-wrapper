"""Stopping agents and runs (Story 3.6).

A stop is saved in the mirror first (compare-and-set, so a finished agent is
never changed), then the agent's connection to Claude is closed. An agent's
partial reply never reaches the checkpoint: the run's saved state stays as
it was before that agent started.

Agents run on this process's threads, so the handles that close their
connections are in memory, like the threads themselves. A run with no
handles here (its process is gone) is settled in the mirror alone.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Iterable

import redis

from .errors import RunNotFoundError, StoreUnavailableError
from .mirror import Mirror, utc_now
from .models import TERMINAL_STATUSES, RunView

logger = logging.getLogger(__name__)

STOPPED_MESSAGE = "Stopped by you"


def dependent_message(agent_id: str) -> str:
    return f"Not run because you stopped {agent_id}."


class StopSignal:
    """Cancels one agent's Claude call from another thread, whether the stop
    comes before, during or after the call."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stopped = False
        self.reason = STOPPED_MESSAGE
        self._call: tuple[asyncio.AbstractEventLoop, asyncio.Task] | None = None

    @property
    def stopped(self) -> bool:
        return self._stopped

    def stop(self, reason: str = STOPPED_MESSAGE) -> None:
        with self._lock:
            if self._stopped:
                return
            self.reason = reason
            self._stopped = True
            self._cancel_call()

    def attach(self) -> None:
        """Called inside the agent's call: from now on a stop cancels it."""
        with self._lock:
            self._call = (asyncio.get_running_loop(), asyncio.current_task())
            if self._stopped:
                self._cancel_call()

    def detach(self) -> None:
        with self._lock:
            self._call = None

    def _cancel_call(self) -> None:
        if self._call is not None:
            loop, task = self._call
            loop.call_soon_threadsafe(task.cancel)


class RunControl:
    """The stop signals of every agent in one run."""

    def __init__(self, agent_ids: Iterable[str]) -> None:
        self._signals = {agent_id: StopSignal() for agent_id in agent_ids}

    def signal(self, agent_id: str) -> StopSignal:
        return self._signals[agent_id]


_controls: dict[str, RunControl] = {}
_controls_lock = threading.Lock()


def register(run_id: str, control: RunControl) -> None:
    with _controls_lock:
        _controls[run_id] = control


def unregister(run_id: str) -> None:
    with _controls_lock:
        _controls.pop(run_id, None)


def _control(run_id: str) -> RunControl | None:
    with _controls_lock:
        return _controls.get(run_id)


def _dependents(run: RunView, agent_id: str) -> list[str]:
    """Every agent that directly or indirectly depends on `agent_id`."""
    found: list[str] = []
    waiting_on = {agent_id}
    while True:
        new = [
            a.agent_id
            for a in run.agents
            if a.agent_id != agent_id and a.agent_id not in found and waiting_on.intersection(a.depends_on)
        ]
        if not new:
            return found
        found += new
        waiting_on = set(new)


def _stop(mirror: Mirror, run: RunView, messages: dict[str, str], *, only_if_open: str | None = None) -> RunView:
    """Save the stop of every unfinished agent in `messages` in one
    transaction, then close their calls. Raises only if nothing was saved."""
    now = utc_now()
    changes = {a: {"status": "cancelled", "error": m, "finished_at": now} for a, m in messages.items()}
    written = mirror.transitions(run.run_id, changes, only_if_open=only_if_open)
    try:
        latest = mirror.read_run(run.run_id)
    except StoreUnavailableError:
        # The stop is saved, so don't report it as failed.
        latest = run.model_copy(
            update={"agents": [a.model_copy(update=changes[a.agent_id]) if a.agent_id in written else a for a in run.agents]}
        )
    # Includes agents that were cancelled already: pressing Stop again must
    # still close a call that an earlier, interrupted stop left open.
    control = _control(run.run_id)
    if control is not None:
        for agent in latest.agents:
            if agent.agent_id in messages and agent.status == "cancelled":
                control.signal(agent.agent_id).stop(messages[agent.agent_id])
        return latest
    try:
        return _end_abandoned_run(mirror, latest)
    except StoreUnavailableError:
        logger.exception("could not record the end of run %s", run.run_id)
        return latest


def _end_abandoned_run(mirror: Mirror, run: RunView) -> RunView:
    """End a run no thread here is working on, once all its agents have."""
    if run.status in TERMINAL_STATUSES or any(a.status not in TERMINAL_STATUSES for a in run.agents):
        return run
    mirror.write_run(run.run_id, status=overall_status(a.status for a in run.agents), finished_at=utc_now())
    return mirror.read_run(run.run_id)


def overall_status(statuses: Iterable[str | None]) -> str:
    """A run with a failed (or unaccounted for) agent failed; otherwise one
    with a stopped agent was cancelled."""
    found = set(statuses)
    if found <= {"completed"}:
        return "completed"
    return "cancelled" if found <= {"completed", "cancelled"} else "failed"


def stop_agent(client: redis.Redis, run_id: str, agent_id: str) -> RunView:
    """Stop one agent, and cancel everything that depends on it. If it
    finished first nothing changes: its dependents carry on with its result."""
    mirror = Mirror(client)
    run = mirror.read_run(run_id)
    if all(a.agent_id != agent_id for a in run.agents):
        raise RunNotFoundError(f"Run {run_id!r} has no agent {agent_id!r}.")
    messages = {agent_id: STOPPED_MESSAGE, **dict.fromkeys(_dependents(run, agent_id), dependent_message(agent_id))}
    return _stop(mirror, run, messages, only_if_open=agent_id)


def stop_run(client: redis.Redis, run_id: str) -> RunView:
    """Stop every agent that hasn't finished."""
    mirror = Mirror(client)
    run = mirror.read_run(run_id)
    return _stop(mirror, run, {a.agent_id: STOPPED_MESSAGE for a in run.agents})
