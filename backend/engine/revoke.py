"""Revoking an MCP server mid-run, with immediate cutoff (Story 4.2).

Two ways in: the run view's Revoke on a server in use (`revoke_server`),
and revoking a Permission Manager grant (`revoke_for_grant`), which cuts
the server off in every active run of the project that uses it, once no
grant names the server any more.

The cut-off, per run, holds the run's lock (`stop.run_lock`, made with the
run before it is visible), the same one every Stop holds, so of a revoke
and a Stop exactly one stops each agent and nothing is undone twice:

1. The server is marked revoked for the run first (`dynamic_tools.revoked`),
   before the run is read: from then on nothing in the run starts it, and
   every agent not stopped goes on without it ("You revoked <server>
   during the run.").
2. The run is read again, and every agent that holds or may hold the
   server is stopped through Stop's own path (`stop._stop`): one executing
   with it, waiting on a question with it approved, or waiting on that
   server's own setup or sign-in. Its call is cancelled, which stops its
   MCP processes, and its partial work is discarded. Its status reads
   "Stopped: you revoked <server>". Its dependents are cancelled as Stop
   cancels them. An agent in trouble, or waiting on another server's
   setup or sign-in, isn't stopped: no server of it runs while it waits,
   and it goes on without the revoked one (developer decision,
   2026-12-23). If the stop can't be saved (Redis), the agents are still
   signalled through the run's in-memory control, so their calls and
   processes end; a retry saves the stop.
3. Its pending sign-ins end and their tokens go (`oauth.cancel_server`),
   and what was given for it in the run goes (`credentials.revoke`).
4. The run's history records it (`Mirror.add_revocation`), retried; a
   line that couldn't be saved is saved with the next revoke of the run.

Revoking it again, or after the run ended, changes nothing and says so.

A grant maps to servers as Story 4.1 matches grants: by server name, for a
server from your user or local configuration only. Its target may also be
a Claude Code permission rule, `mcp__<server>`, `mcp__<server>__*` or
`mcp__<server>__<tool>`; a tool's rule names its whole server, since its
tools share a process.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable
from pathlib import Path

import redis

from brain.meta_planner.preflight import GRANT_SCOPES
from dynamic_tools import credentials, oauth, revoked

from .errors import RunNotFoundError, StoreUnavailableError
from .mirror import Mirror, utc_now
from .models import TERMINAL_STATUSES, RevokeResult, RevokeSource, RunAgentView, RunView, ServerRevocation
from .stop import RunControl, _dependents, _stop, active_runs, control_of, dependent_message, run_lock

logger = logging.getLogger(__name__)

ServerKey = tuple[str, str]

ENDED_MESSAGE = "This run has ended, so nothing was cut off."

# Backoff (seconds) between attempts to save a history line.
HISTORY_BACKOFF: tuple[float, ...] = (0.2, 0.5)


def stopped_message(server: str) -> str:
    return f"Stopped: you revoked {server}"


def already_message(server: str) -> str:
    return f"{server} was already revoked in this run."


def not_in_run_message(server: str) -> str:
    return f"No agent in this run was approved to use {server}."


def grant_server(target: str) -> str | None:
    """The server a grant's target names: a server's name, or a Claude Code
    rule `mcp__<server>` / `mcp__<server>__*` / `mcp__<server>__<tool>`.
    None if it names none."""
    target = target.strip()
    if target.startswith("mcp__"):
        name = target.removeprefix("mcp__").split("__", 1)[0].rstrip("*")
        return name or None
    return target or None


def _approved(agent: RunAgentView) -> set[ServerKey]:
    """The servers the agent was approved to use."""
    return {(n.mcp_server.name, n.mcp_server.scope) for n in agent.nodes if n.mcp_server is not None}


def _setup_on(agent: RunAgentView) -> ServerKey | None:
    """The server whose setup or sign-in it waits on, if any."""
    if agent.status == "waiting_input" and agent.setup is not None and not agent.question:
        return (agent.setup.server, agent.setup.scope)
    return None


def _using(agent: RunAgentView, key: ServerKey) -> bool:
    """Whether the agent holds, or may hold, the server now, and so is
    stopped: executing, or waiting on a question, with it approved and its
    current or last call not going on without it; or waiting on that
    server's own setup or sign-in. Never one in trouble, or waiting on
    another server's setup (it goes on without the revoked one)."""
    if key not in _approved(agent):
        return False
    setup = _setup_on(agent)
    if setup is not None:
        return setup == key
    if agent.status not in ("executing", "waiting_input"):
        return False
    return not any((u.server, u.scope) == key for u in agent.unavailable_servers)


def _matching(keys: Iterable[ServerKey], server: str, scopes: frozenset[str] | None) -> list[ServerKey]:
    return sorted({k for k in keys if k[0] == server and (scopes is None or k[1] in scopes)})


def _control_keys(control: RunControl, server: str, scopes: frozenset[str] | None) -> list[ServerKey]:
    return _matching((k for keys in control.servers.values() for k in keys), server, scopes)


def _no_change(run_id: str, server: str, message: str, run: RunView | None = None) -> RevokeResult:
    return RevokeResult(run_id=run_id, server=server, revoked=False, message=message, run=run)


def _signal_in_memory(control: RunControl, keys: set[ServerKey], message: str) -> list[str]:
    """Redis is down: stop, through the run's own signals, every agent
    inside a call with one of `keys` approved (only one in a call can have
    its process running). Returns them."""
    signalled = []
    for agent_id, approved in control.servers.items():
        if approved & keys and control.has(agent_id) and control.signal(agent_id).in_call:
            control.signal(agent_id).stop(message)
            signalled.append(agent_id)
    return signalled


def _save_history(mirror: Mirror, run_id: str, revocation: ServerRevocation) -> bool:
    for attempt in range(len(HISTORY_BACKOFF) + 1):
        try:
            mirror.add_revocation(run_id, revocation)
            return True
        except StoreUnavailableError:
            if attempt == len(HISTORY_BACKOFF):
                logger.exception("could not record revoking %s in run %s", revocation.server, run_id)
                return False
            time.sleep(HISTORY_BACKOFF[attempt])
    return False


def revoke_server(
    client: redis.Redis,
    run_id: str,
    server: str,
    scope: str | None = None,
    *,
    source: RevokeSource = "run",
    scopes: frozenset[str] | None = None,
) -> RevokeResult:
    """Cut `server` off in one run: in `scope`, else in every scope it was
    approved in (only `scopes`, if given). Raises `RunNotFoundError` for
    an unknown run, and `StoreUnavailableError` if the stop couldn't be
    saved (the server stays revoked and its agents are signalled; a retry
    saves the stop)."""
    if scope is not None:
        scopes = frozenset({scope}) if scopes is None or scope in scopes else frozenset()
    mirror = Mirror(client)
    with run_lock(run_id):
        control = control_of(run_id)
        if control is None:
            # Nothing here works on it: an unknown run is a 404.
            run = mirror.read_run(run_id)
            approved = (k for a in run.agents for k in _approved(a))
            message = ENDED_MESSAGE if _matching(approved, server, scopes) else not_in_run_message(server)
            return _no_change(run_id, server, message, run)
        keys = _control_keys(control, server, scopes)
        if not keys:
            return _no_change(run_id, server, not_in_run_message(server))
        # Marked before the run is read: an agent starting from now on
        # never starts it.
        new = [key for key in keys if revoked.revoke(run_id, key)]
        message = stopped_message(server)
        try:
            run = mirror.read_run(run_id)
        except StoreUnavailableError:
            _signal_in_memory(control, set(keys), message)
            raise
        finally:
            for key in new:
                oauth.cancel_server(run_id, key)
                credentials.revoke(run_id, key)
        if run.status in TERMINAL_STATUSES:
            return _no_change(run_id, server, ENDED_MESSAGE, run)

        users = [a.agent_id for a in run.agents if any(_using(a, k) for k in keys)]
        unrecorded = [key for key in keys if not revoked.recorded(run_id, key)]
        if not new and not users and not unrecorded:
            return _no_change(run_id, server, already_message(server), run)
        messages: dict[str, str] = {}
        for user in users:
            for dependent in _dependents(run, user):
                messages.setdefault(dependent, dependent_message(user))
        for user in users:
            messages[user] = message
        latest = run
        if messages:
            try:
                latest = _stop(mirror, run, messages)
            except StoreUnavailableError:
                # Not saved: still end their calls and processes now.
                for agent_id, why in messages.items():
                    if control.has(agent_id):
                        control.signal(agent_id).stop(why)
                raise
        by_id = {a.agent_id: a for a in latest.agents}
        stopped = [u for u in users if by_id[u].status == "cancelled" and by_id[u].error == messages[u]]
        cancelled = [
            a for a, m in messages.items() if a not in users and by_id[a].status == "cancelled" and by_id[a].error == m
        ]
        before = {a.agent_id: a for a in run.agents}
        at = utc_now()
        history_error = None
        for key in unrecorded:
            mine = [u for u in stopped if _using(before[u], key)]
            line = ServerRevocation(server=key[0], scope=key[1], at=at, stopped=mine, source=source)
            if _save_history(mirror, run_id, line):
                revoked.mark_recorded(run_id, key)
            else:
                history_error = "The run's history couldn't be saved; it will be with the next revoke."
        try:
            latest = mirror.read_run(run_id)
        except StoreUnavailableError:
            pass
        if stopped:
            noun = "agent" if len(stopped) == 1 else "agents"
            text = f"Revoked {server}. Stopped {len(stopped)} {noun}: {', '.join(stopped)}."
        else:
            text = f"Revoked {server}. No agent is using it right now; none will start it."
        return RevokeResult(
            run_id=run_id,
            server=server,
            revoked=True,
            message=text,
            stopped=stopped,
            cancelled=cancelled,
            history_error=history_error,
            run=latest,
        )


def _resolved(path: str | Path) -> Path:
    try:
        return Path(path).resolve()
    except (OSError, RuntimeError):
        return Path(path)


def _project_controls(project_root: Path) -> list[tuple[str, RunControl]]:
    """The active runs of this project (never another project's), from
    memory: no Redis needed."""
    here = _resolved(project_root)
    found = []
    for run_id in active_runs():
        control = control_of(run_id)
        if control is not None and control.project_root is not None and _resolved(control.project_root) == here:
            found.append((run_id, control))
    return found


def grant_cut_offs(client: redis.Redis, project_root: Path, target: str) -> dict[str, tuple[list[str], list[str]]]:
    """What revoking a grant would do now: run id -> (the agents it would
    stop, the unfinished ones that would run without it). Changes
    nothing; no Redis call when no run of the project is active here."""
    server = grant_server(target)
    if server is None:
        return {}
    found: dict[str, tuple[list[str], list[str]]] = {}
    for run_id, control in _project_controls(project_root):
        keys = [k for k in _control_keys(control, server, GRANT_SCOPES) if not revoked.is_revoked(run_id, k)]
        if not keys:
            continue
        try:
            run = Mirror(client).read_run(run_id)
        except RunNotFoundError:
            continue
        stop = [a.agent_id for a in run.agents if any(_using(a, k) for k in keys)]
        without = [
            a.agent_id
            for a in run.agents
            if a.agent_id not in stop
            and (a.status is None or a.status not in TERMINAL_STATUSES)
            and any(k in _approved(a) for k in keys)
        ]
        if stop or without:
            found[run_id] = (stop, without)
    return found


def revoke_for_grant(client: redis.Redis, project_root: Path, target: str) -> tuple[list[RevokeResult], list[str]]:
    """A grant's server is no longer granted: cut it off in every active
    run of the project approved to use it. Each run on its own: one that
    fails is reported (the server is still revoked in it, and its agents
    signalled) and the others go on. Returns the results and the errors."""
    server = grant_server(target)
    if server is None:
        return [], []
    results: list[RevokeResult] = []
    errors: list[str] = []
    for run_id, control in _project_controls(project_root):
        if not _control_keys(control, server, GRANT_SCOPES):
            continue
        try:
            result = revoke_server(client, run_id, server, source="grant", scopes=GRANT_SCOPES)
        except RunNotFoundError:
            continue
        except Exception as exc:  # noqa: BLE001 -- one run's failure never stops the others
            logger.exception("cutting %s off in run %s failed", server, run_id)
            errors.append(f"Run {run_id}: {exc}")
            continue
        if result.revoked:
            results.append(result.model_copy(update={"run": None}))
    return results, errors
