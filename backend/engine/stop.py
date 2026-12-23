"""Stopping agents and runs (Story 3.6).

A stop is saved in the mirror first (compare-and-set, so a finished agent is
never changed), then the agent's connection to Claude is closed. An agent's
partial reply never reaches the checkpoint: the run's saved state stays as
it was before that agent started.

Agents run on this process's threads, so the handles that close their
connections are in memory, like the threads themselves. A run with no
handles here (its process is gone) is settled in the mirror alone.

Trouble (Story 3.7): an agent in trouble waits, on its thread, for a
decision. Push saves `executing` (only if the agent is still in trouble, so
of a push and a cancel exactly one wins) and then wakes it with the
guidance; Cancel is a stop, which wakes it too.

Questions (Story 3.8): an agent waiting on a question (`waiting_input`)
waits the same way. An answer saves `executing` only if it is still
waiting, then wakes it with the answer; Stop wakes it too.

Setup (Story 4.3a): an agent waiting on a found server's credentials is
`waiting_input` with a `setup`. Giving them saves `executing` only if it is
still waiting on that server, keeps the values in this process's memory
only (`dynamic_tools.credentials`), then wakes it; "continue without"
does the same, marking the server skipped for the run. When the run ends or
is stopped its credentials can't be used again; they are held for its Keep
offer only, then cleared (Story 4.3b).

Sign-in (Story 4.3f): a personal token or your app's client ID (and
secret) is given the same way, never held for a Keep offer. An agent
waiting on a sign-in is nudged (`StopSignal.nudge`) whenever the sign-in
changes, and goes on by itself once signed in. "Continue without it" ends
the run's flow for that server; Stop, and the run ending, end every flow of
the run and drop its tokens.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

import redis

from dynamic_tools import credentials, oauth, revoked

from .errors import (
    AgentNotInTroubleError,
    AgentNotWaitingError,
    RunNotFoundError,
    StoreUnavailableError,
)
from .mirror import Mirror, utc_now
from .models import TERMINAL_STATUSES, RunAgentView, RunView

logger = logging.getLogger(__name__)

STOPPED_MESSAGE = "Stopped by you"

NOT_IN_TROUBLE_MESSAGE = "This agent isn't waiting for a decision any more."

NOT_RESUMABLE_MESSAGE = "This agent can no longer be resumed — cancel it instead."

NOT_WAITING_MESSAGE = "This agent isn't waiting for an answer any more."

NOT_ANSWERABLE_MESSAGE = "This agent can no longer be answered — stop it instead."

NOT_WAITING_SETUP_MESSAGE = "This agent isn't waiting for that server's key any more."

RESTARTED_SETUP_MESSAGE = "The run was restarted; resume it to enter the key again."

# The largest setup request read, in bytes.
MAX_SETUP_BODY_BYTES = 64 * 1024

WAITING_SETUP_MESSAGE = "This agent is waiting for a server's key, not an answer."


class _Nudged:
    """`StopSignal.await_decision`'s answer when only nudged."""

    def __repr__(self) -> str:
        return "NUDGED"


NUDGED = _Nudged()

SIGN_IN_ONLY_MESSAGE = "Sign in with the link, or continue without this server."


class SetupValuesError(ValueError):
    """The credentials given don't match what the server needs. The
    message never includes a value."""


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
        # A decision on trouble (Story 3.7): set by a push or a stop.
        self._decided = threading.Event()
        self._waiting = False
        self._guidance = ""
        # Story 4.3f: woken by a sign-in changing, not by a decision.
        self._nudged = False

    @property
    def stopped(self) -> bool:
        return self._stopped

    @property
    def waiting(self) -> bool:
        """True while the agent waits for a decision on its trouble, or for
        an answer to its question."""
        return self._waiting

    def stop(self, reason: str = STOPPED_MESSAGE) -> None:
        with self._lock:
            if self._stopped:
                return
            self.reason = reason
            self._stopped = True
            self._cancel_call()
            self._decided.set()

    def expect_decision(self) -> None:
        """Called before the agent shows as in trouble, so a push that
        follows the status always finds it waiting."""
        with self._lock:
            self._decided.clear()
            self._guidance = ""
            self._nudged = False
            self._waiting = True
            if self._stopped:
                self._decided.set()

    def drop_decision(self) -> None:
        """The agent won't wait after all (its trouble wasn't saved)."""
        with self._lock:
            self._waiting = False

    def await_decision(self) -> str | _Nudged | None:
        """Wait, with no time limit, for a push or a stop. The guidance
        pushed, or None if the agent was stopped. Story 4.3f: `NUDGED` if
        only nudged; the agent then still waits (a push may follow)."""
        self._decided.wait()
        with self._lock:
            if self._stopped:
                self._waiting = False
                return None
            if self._nudged:
                self._nudged = False
                self._decided.clear()
                return NUDGED
            self._waiting = False
            return self._guidance

    def push(self, guidance: str) -> bool:
        """Wake the waiting agent with `guidance` (or an answer). False if it
        isn't waiting."""
        with self._lock:
            if not self._waiting or self._stopped or (self._decided.is_set() and not self._nudged):
                return False
            self._nudged = False
            self._guidance = guidance
            self._decided.set()
            return True

    def nudge(self) -> bool:
        """Story 4.3f: wake the waiting agent to look again (its sign-in
        changed), without deciding anything. False if it isn't waiting."""
        with self._lock:
            if not self._waiting or self._stopped or self._decided.is_set():
                return False
            self._nudged = True
            self._decided.set()
            return True

    def attach(self) -> None:
        """Called inside the agent's call: from now on a stop cancels it."""
        with self._lock:
            self._call = (asyncio.get_running_loop(), asyncio.current_task())
            if self._stopped:
                self._cancel_call()

    def detach(self) -> None:
        with self._lock:
            self._call = None

    @property
    def in_call(self) -> bool:
        """Story 4.2: inside a Claude call now, so its MCP servers may be
        running."""
        with self._lock:
            return self._call is not None

    def _cancel_call(self) -> None:
        if self._call is not None:
            loop, task = self._call
            loop.call_soon_threadsafe(task.cancel)


class RunControl:
    """The stop signals of every agent in one run. Story 4.2: also, in
    memory, the run's project and each agent's approved servers, so a
    revoke can still cut agents off while Redis is down."""

    def __init__(
        self,
        agent_ids: Iterable[str],
        *,
        project_root: Path | None = None,
        servers: Mapping[str, set[tuple[str, str]]] | None = None,
    ) -> None:
        self._signals = {agent_id: StopSignal() for agent_id in agent_ids}
        self.project_root = project_root
        self.servers = {agent_id: set(keys) for agent_id, keys in (servers or {}).items()}

    @property
    def agent_ids(self) -> list[str]:
        return list(self._signals)

    def signal(self, agent_id: str) -> StopSignal:
        return self._signals[agent_id]

    def has(self, agent_id: str) -> bool:
        return agent_id in self._signals


_controls: dict[str, RunControl] = {}
_controls_lock = threading.Lock()
# Story 4.2: one lock per run, held by every stop and revoke of it, so a
# revoke is atomic with respect to the run's other stops.
_run_locks: dict[str, threading.Lock] = {}
# Runs no thread here works on (ended, or from before a restart) share one
# lock: never a throwaway one, so their stops still never interleave.
_unregistered_lock = threading.Lock()


def run_lock(run_id: str) -> threading.Lock:
    """The run's lock, made with it at `register` (before the run is
    visible), or the lock shared by runs not running here."""
    with _controls_lock:
        return _run_locks.get(run_id, _unregistered_lock)


def control_of(run_id: str) -> RunControl | None:
    return _control(run_id)


def active_runs() -> list[str]:
    """The runs whose agents run on this process's threads now."""
    with _controls_lock:
        return list(_controls)


def is_active(run_id: str) -> bool:
    return _control(run_id) is not None


def register(run_id: str, control: RunControl) -> None:
    with _controls_lock:
        _controls[run_id] = control
        _run_locks[run_id] = threading.Lock()
    credentials.open_run(run_id)


def unregister(run_id: str) -> None:
    """The run ended: its credentials can't be used any more (Story 4.3a)
    and are held for its Keep offer only, then cleared (Story 4.3b). Its
    sign-ins end, and their tokens go (Story 4.3f)."""
    # Story 4.2: never in the middle of a revoke or a stop of it.
    with run_lock(run_id):
        with _controls_lock:
            _controls.pop(run_id, None)
            _run_locks.pop(run_id, None)
        # Its revoked servers are forgotten with it.
        revoked.end_run(run_id)
    credentials.end_run(run_id)
    oauth.end_run(run_id)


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


def _stop(
    mirror: Mirror,
    run: RunView,
    messages: dict[str, str],
    *,
    only_if_open: str | None = None,
    only_if_status: str | None = None,
) -> RunView:
    """Save the stop of every unfinished agent in `messages` in one
    transaction, then close their calls. Raises only if nothing was saved.
    With `only_if_status`, raises `AgentNotInTroubleError` (or, for
    `waiting_input`, `AgentNotWaitingError`) unless the `only_if_open` agent
    had that status (a cancel or stop that lost to a push or answer)."""
    now = utc_now()
    changes = {
        a: {"status": "cancelled", "error": m, "finished_at": now, "kept_text": "", "question": "", "question_context": ""}
        for a, m in messages.items()
    }
    written = mirror.transitions(run.run_id, changes, only_if_open=only_if_open, only_if_status=only_if_status)
    if only_if_status is not None and only_if_open not in written:
        if only_if_status == "waiting_input":
            raise AgentNotWaitingError(NOT_WAITING_MESSAGE)
        raise AgentNotInTroubleError(NOT_IN_TROUBLE_MESSAGE)
    try:
        latest = mirror.read_run(run.run_id)
    except StoreUnavailableError:
        # The stop is saved, so don't report it as failed.
        latest = run.model_copy(
            update={"agents": [a.model_copy(update={k: v for k, v in changes[a.agent_id].items() if k not in ("kept_text", "question", "question_context")}) if a.agent_id in written else a for a in run.agents]}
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
    with a stopped agent was cancelled. Only for a run whose agents have all
    finished: an agent still in trouble is waiting for a decision, and its
    run isn't over (callers check that first)."""
    found = set(statuses)
    if found <= {"completed"}:
        return "completed"
    return "cancelled" if found <= {"completed", "cancelled"} else "failed"


def stop_agent(
    client: redis.Redis,
    run_id: str,
    agent_id: str,
    *,
    only_in_trouble: bool = False,
    only_if_waiting: bool = False,
) -> RunView:
    """Stop one agent, and cancel everything that depends on it. If it
    finished first nothing changes: its dependents carry on with its result.
    `only_in_trouble` is Cancel on trouble (Story 3.7): it raises
    `AgentNotInTroubleError`, changing nothing, unless the agent is in
    trouble. `only_if_waiting` is Stop on a question (Story 3.8): it raises
    `AgentNotWaitingError`, changing nothing, unless the agent is still
    waiting on an answer, so of an answer and a stop exactly one wins."""
    with run_lock(run_id):
        mirror = Mirror(client)
        run = mirror.read_run(run_id)
        if all(a.agent_id != agent_id for a in run.agents):
            raise RunNotFoundError(f"Run {run_id!r} has no agent {agent_id!r}.")
        messages = {agent_id: STOPPED_MESSAGE, **dict.fromkeys(_dependents(run, agent_id), dependent_message(agent_id))}
        status = "trouble" if only_in_trouble else "waiting_input" if only_if_waiting else None
        return _stop(mirror, run, messages, only_if_open=agent_id, only_if_status=status)


def _resume(
    client: redis.Redis,
    run_id: str,
    agent_id: str,
    reply: str,
    *,
    status: str,
    field: str,
    error: type[Exception],
    messages: tuple[str, str],
    check: Callable[[RunAgentView], None] | None = None,
    before_wake: Callable[[], None] | None = None,
) -> RunView:
    """Wake an agent paused with `status` with `reply`: save `executing`
    (clearing `field`) only if it still has that status, then wake it.
    Raises `error`, changing nothing, if it doesn't or nothing here is
    waiting on it. `messages`: not paused any more, and paused with
    nothing here to resume it."""
    mirror = Mirror(client)
    run = mirror.read_run(run_id)
    if all(a.agent_id != agent_id for a in run.agents):
        raise RunNotFoundError(f"Run {run_id!r} has no agent {agent_id!r}.")
    not_paused, gone = messages
    if check is not None:
        check(next(a for a in run.agents if a.agent_id == agent_id))
    control = _control(run_id)
    signal = control.signal(agent_id) if control is not None and control.has(agent_id) else None
    if signal is None or not signal.waiting:
        current = next(a.status for a in run.agents if a.agent_id == agent_id)
        # Paused with nothing here to resume it (its process is gone).
        raise error(gone if current == status else not_paused)
    written = mirror.transitions(
        run_id,
        {agent_id: {"status": "executing", field: "", **({"question_context": ""} if field == "question" else {})}},
        only_if_open=agent_id,
        only_if_status=status,
    )
    if agent_id not in written:
        raise error(not_paused)
    if before_wake is not None:
        before_wake()
    if not signal.push(reply):
        # Stopped in between: the stop decides, and it is saved already.
        logger.warning("resuming %s/%s found it no longer waiting", run_id, agent_id)
    try:
        return mirror.read_run(run_id)
    except StoreUnavailableError:
        return run


def push_agent(client: redis.Redis, run_id: str, agent_id: str, guidance: str) -> RunView:
    """Push an agent in trouble on with `guidance` (Story 3.7). Saves
    `executing` only if it is still in trouble, then wakes it. Raises
    `AgentNotInTroubleError` if it isn't in trouble or nothing here is
    waiting on it, changing nothing."""
    return _resume(
        client,
        run_id,
        agent_id,
        guidance,
        status="trouble",
        field="trouble_reason",
        error=AgentNotInTroubleError,
        messages=(NOT_IN_TROUBLE_MESSAGE, NOT_RESUMABLE_MESSAGE),
    )


def answer_agent(client: redis.Redis, run_id: str, agent_id: str, answer: str) -> RunView:
    """Answer the question an agent is waiting on (Story 3.8). Saves
    `executing` only if it is still waiting, then wakes it with the answer.
    Raises `AgentNotWaitingError` if it isn't waiting or nothing here is
    waiting on it, changing nothing. Of an answer and a stop, exactly one
    wins."""

    def not_setup(agent: RunAgentView) -> None:
        if agent.status == "waiting_input" and agent.setup is not None:
            raise AgentNotWaitingError(WAITING_SETUP_MESSAGE)

    return _resume(
        client,
        run_id,
        agent_id,
        answer,
        status="waiting_input",
        field="question",
        error=AgentNotWaitingError,
        messages=(NOT_WAITING_MESSAGE, NOT_ANSWERABLE_MESSAGE),
        check=not_setup,
    )


def give_setup(
    client: redis.Redis,
    run_id: str,
    agent_id: str,
    server: str,
    scope: str,
    values: Mapping[str, str] | None,
) -> RunView:
    """Give the credentials a found server needs (Story 4.3a), or with
    `values` None go on without it. Only while the agent waits on that
    server: else `AgentNotWaitingError`, changing nothing. Values are kept
    in memory only, shared by the run's agents, and never returned;
    `SetupValuesError` if they don't match the server's needs. Every other
    agent of the run waiting on the same server is woken too."""

    def matches(agent: RunAgentView) -> None:
        setup = agent.setup if agent.status == "waiting_input" else None
        if setup is None or setup.server != server or setup.scope != scope:
            raise AgentNotWaitingError(NOT_WAITING_SETUP_MESSAGE)
        if values is None:
            return
        if setup.kind in ("oauth", "oauth-client") and not setup.needs:
            # Story 4.3f: a sign-in is done in the browser, never here.
            raise SetupValuesError(SIGN_IN_ONLY_MESSAGE)
        names = {need.name for need in setup.needs}
        required = {need.name for need in setup.needs if not need.optional}
        if not set(values) <= names or not required <= set(values):
            raise SetupValuesError("Fill in every field, or continue without this server.")
        if any(not isinstance(v, str) for v in values.values()) or any(not values[n].strip() for n in required):
            raise SetupValuesError("Fill in every field, or continue without this server.")
        if setup.custom:
            # Story 4.4 review: a key goes into an HTTP header or query.
            from dynamic_tools.custom.build import key_problem

            problem = next((p for p in (key_problem(v.strip()) for v in values.values()) if p), None)
            if problem:
                raise SetupValuesError(problem)
        kinds[0] = "custom" if setup.custom else setup.kind

    # Story 4.3f: the pause's kind, once checked (Story 4.4: "custom" for a
    # custom server's key, which is never held either).
    kinds: list[str] = ["keys"]

    def keep() -> None:
        key = (server, scope)
        try:
            if values is None:
                credentials.skip(run_id, key)
                # Story 4.3f: its sign-in, if one is running, ends.
                oauth.cancel(run_id, key)
            else:
                given = {name: value.strip() for name, value in values.items() if value.strip()}
                # Story 4.3f: a token or client details are never held for
                # a Keep offer.
                credentials.give(run_id, key, given, hold=kinds[0] == "keys")
        except credentials.RunNotOpenError:
            raise AgentNotWaitingError(RESTARTED_SETUP_MESSAGE) from None

    if not credentials.is_open(run_id):
        current = Mirror(client).read_run(run_id)
        agent = next((a for a in current.agents if a.agent_id == agent_id), None)
        if agent is None:
            raise RunNotFoundError(f"Run {run_id!r} has no agent {agent_id!r}.")
        raise AgentNotWaitingError(RESTARTED_SETUP_MESSAGE if agent.setup is not None else NOT_WAITING_SETUP_MESSAGE)
    view = _resume(
        client,
        run_id,
        agent_id,
        "",
        status="waiting_input",
        field="setup",
        error=AgentNotWaitingError,
        messages=(NOT_WAITING_SETUP_MESSAGE, RESTARTED_SETUP_MESSAGE),
        check=matches,
        before_wake=keep,
    )
    # The same server, the same keys: every other agent waiting on it goes on.
    for other in view.agents:
        if other.agent_id == agent_id or other.setup is None:
            continue
        if (other.setup.server, other.setup.scope) != (server, scope):
            continue
        try:
            view = _resume(
                client,
                run_id,
                other.agent_id,
                "",
                status="waiting_input",
                field="setup",
                error=AgentNotWaitingError,
                messages=(NOT_WAITING_SETUP_MESSAGE, RESTARTED_SETUP_MESSAGE),
                check=lambda a: None if a.setup is not None and a.setup.server == server else _not_waiting(),
            )
        except AgentNotWaitingError:
            continue
    return view


def _not_waiting() -> None:
    raise AgentNotWaitingError(NOT_WAITING_SETUP_MESSAGE)


def stop_run(client: redis.Redis, run_id: str) -> RunView:
    """Stop every agent that hasn't finished. The run's credentials for
    found servers can't be used any more (Story 4.3a); they are held for
    its Keep offer only (Story 4.3b)."""
    with run_lock(run_id):
        mirror = Mirror(client)
        run = mirror.read_run(run_id)
        try:
            return _stop(mirror, run, {a.agent_id: STOPPED_MESSAGE for a in run.agents})
        finally:
            # Its agents may still be stopping: every value given stays
            # registered with scrubbing until the run's thread ends.
            credentials.end_run(run_id, final=False)
            # Story 4.3f: its sign-ins end now, and their tokens go.
            oauth.end_run(run_id, final=False)
