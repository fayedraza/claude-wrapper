"""LangGraph dispatch graph for one run (Story 3.1b).

One graph node per agent, wired from `depends_on` only (`parent_id` is
hierarchy, never ordering): an agent with no dependencies starts from
START; an agent with dependencies gets one fan-in edge from all of them, so
it runs only after every dependency's node has finished. The graph is
compiled with a checkpointer and invoked with `durability="sync"`, so a
dependency's `completed` status is durably checkpointed before any
dependent's step begins; each agent then re-checks its dependencies'
statuses from that checkpointed state and is `cancelled` (never run) unless
every one is `completed`. Independent agents in the same step run in
parallel.

Only this module writes agent `status`, both into graph state and, on every
change, into the flat mirror (a stop, and a push on trouble, save theirs
through `stop`, compare-and-set).

Trouble (Story 3.7): an agent whose call ends in `AgentTrouble` is saved as
`trouble` with its reason, keeps the text it had written in the mirror
only (never in the checkpoint), and waits on its thread, with no time
limit, for a push or a cancel. Its dependents keep waiting with it. A push
makes another call that continues from that text; tokens add up across
calls, and the result is all of the text. Saving `trouble` opens a pause,
and the push's `executing` (or the agent's final status) closes it, in the
same mirror write (`Mirror.transitions`), so working time leaves the wait
out (`engine.timing`).

Questions (Story 3.8) take the same path: an agent whose call ends in
`AgentQuestion` is saved as `waiting_input` with its question, and waits
the same way for an answer or a stop. The answer continues it as a push
does.

Setup (Story 4.3a): before each call, an agent whose approved found MCP
server needs credentials not yet given for this run is saved as
`waiting_input` with a `setup` field (which credentials, never values) and
waits for them, or for "continue without", with no Claude call and no Turn.
If the server then fails to start with them, it asks again with the reason.

Sign-in (Story 4.3f): a company's own hosted server may instead need a
personal token, your app's client ID, or a sign-in in the browser. The
token and client ID are asked for the same way. For a sign-in, the agent
starts (or joins) the run's flow for that server (`dynamic_tools.oauth`)
and waits, paused with the sign-in link once it is known, until the flow
ends: signed in, it goes on; timed out, refused or stopped, it goes on
without the server, or asks again with why.

Tools (Story 4.1b): each agent keeps one `AgentSession` across its calls,
so its tool call limit counts every push and answer, and what it was
offered stays the same. Its tool calls and server problems are written to
the mirror as they happen and with every pause and final status. Its
servers live inside each call, so none run while it waits.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from time import monotonic
from typing import Annotated, Any, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from brain.claude_model import ResolvedModel
from brain.meta_planner.models import AgentSpec, DagBlueprint
from dynamic_tools import credentials, oauth, revoked
from dynamic_tools.models import ServerSummary
from dynamic_tools.runtime import SetupRejected, approved_servers

from .agent_call import (
    MAX_THINKING_CHARS,
    AgentCallError,
    AgentClientFactory,
    AgentPause,
    AgentQuestion,
    AgentSession,
    AgentStopped,
    AgentTrouble,
    Reply,
    Turn,
    call_agent,
    file_fingerprints,
    join_text,
    question_context,
)
from .mirror import Mirror, utc_now
from .models import MAX_ENTERED_NODES, TERMINAL_STATUSES, AgentSetup
from .stop import NUDGED, RunControl, overall_status

logger = logging.getLogger(__name__)

CANCELLED_MESSAGE = "Not run because a dependency did not complete."

# Least time (seconds) between two live token writes for one agent, so a
# fast stream writes at most twice a second (Story 3.5).
USAGE_WRITE_INTERVAL = 0.5

# Backoff (seconds) between attempts for the run's final mirror writes.
FINAL_WRITE_BACKOFF = (0.5, 1.0, 2.0)

# Backoff (seconds) between attempts to save that an agent is in trouble.
TROUBLE_WRITE_BACKOFF = (0.2, 0.5)

TROUBLE_NOT_SAVED_MESSAGE = "This agent needed a decision, but that couldn't be saved"

QUESTION_NOT_SAVED_MESSAGE = "This agent had a question for you, but it couldn't be saved"

SETUP_NOT_SAVED_MESSAGE = "This agent needed a key from you, but that couldn't be saved"


def setup_needed(run_id: str, agent: AgentSpec) -> ServerSummary | None:
    """The first approved found server of `agent` that needs credentials
    not yet given (or skipped) in this run (Story 4.3a), or (Story 4.3f) a
    token, a client ID or a sign-in not yet done. Story 4.4: a custom
    server's API key. Story 4.2: never one you revoked during the run."""
    for summary in approved_servers(agent):
        if summary.origin not in ("registry", "custom"):
            continue
        key = (summary.name, summary.scope)
        if credentials.skipped(run_id, key) or revoked.is_revoked(run_id, key):
            continue
        if oauth.kind_of(summary) is not None:
            if oauth.phase(run_id, summary) is None:
                continue
            return summary
        if not summary.setup_needs:
            continue
        given = credentials.get(run_id, key) or {}
        if all(given.get(need.name) for need in summary.setup_needs):
            continue
        return summary
    return None


def setup_for(run_id: str, summary: ServerSummary, error: str | None) -> AgentSetup:
    """What the pause shows for `summary` now (never a value)."""
    base = {
        "server": summary.name,
        "scope": summary.scope,
        "repo_url": summary.repo_url,
        "website_url": summary.website_url,
        "error": error,
    }
    kind = oauth.kind_of(summary)
    if summary.origin == "custom":
        # Story 4.4: the API key, asked for in the keys drawer; the link is
        # the spec's https sign-up or docs page.
        return AgentSetup(**base, needs=summary.setup_needs, title=summary.service_title, custom=True)
    if kind is None:
        return AgentSetup(**base, needs=summary.setup_needs)
    title = oauth.title_of(summary)
    # Where to create a token: only a page the list names for it.
    extra = {"title": title, "signup_url": summary.signup_url, "docs_url": summary.token_url}
    if kind == "token":
        return AgentSetup(**base, needs=[oauth.TOKEN_NEED], kind="token", **extra)
    step = oauth.phase(run_id, summary)
    if kind == "oauth-client" and step == "client":
        return AgentSetup(
            **base,
            needs=[oauth.CLIENT_ID_NEED, oauth.CLIENT_SECRET_NEED],
            kind="oauth-client",
            redirect_uri=oauth.redirect_uri(),
            **extra,
        )
    return AgentSetup(
        **base,
        needs=[],
        kind=kind,
        redirect_uri=oauth.redirect_uri() if kind == "oauth-client" else None,
        **extra,
    )


def _guarded(description: str, write: Callable[[], object]) -> None:
    """One agent's mirror write must never abort the graph: the checkpointed
    state update is the source of truth, the mirror is best effort here."""
    try:
        write()
    except Exception:  # noqa: BLE001
        logger.exception("mirror write failed: %s", description)


def _with_retry(description: str, write: Callable[[], object], backoff: tuple[float, ...] | None = None) -> bool:
    backoff = FINAL_WRITE_BACKOFF if backoff is None else backoff
    for attempt in range(len(backoff) + 1):
        try:
            write()
            return True
        except Exception:  # noqa: BLE001
            if attempt == len(backoff):
                logger.exception("mirror write failed after %d attempts: %s", attempt + 1, description)
                return False
            time.sleep(backoff[attempt])
    return False


def _merge(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    return {**left, **right}


class RunState(TypedDict):
    statuses: Annotated[dict[str, str], _merge]
    results: Annotated[dict[str, str], _merge]


def graph_node_name(agent_id: str) -> str:
    # Prefixed so an agent id can never collide with a state channel name.
    return f"agent_{agent_id}"


def _dependencies(agent: AgentSpec, known: set[str]) -> list[str]:
    seen: list[str] = []
    for dep in agent.depends_on:
        if dep in known and dep != agent.node_id and dep not in seen:
            seen.append(dep)
    return seen


def build_graph(
    run_id: str,
    blueprint: DagBlueprint,
    *,
    model: ResolvedModel,
    project_root: Path,
    make_client: AgentClientFactory,
    mirror: Mirror,
    control: RunControl,
) -> StateGraph:
    known = {a.node_id for a in blueprint.agents}
    deps_by_agent = {a.node_id: _dependencies(a, known) for a in blueprint.agents}
    has_dependents = {dep for deps in deps_by_agent.values() for dep in deps}

    def make_node(agent: AgentSpec) -> Callable[[RunState], dict[str, Any]]:
        agent_id = agent.node_id
        deps = deps_by_agent[agent_id]
        stop = control.signal(agent_id)

        def run_agent(state: RunState) -> dict[str, Any]:
            def write(description: str, **fields: Any) -> bool:
                """False only when the agent already has a final status,
                which means the user stopped it. The mirror is best effort
                here: a failed write never aborts the graph."""
                try:
                    return mirror.transition(run_id, agent_id, **fields)
                except Exception:  # noqa: BLE001
                    logger.exception("mirror write failed: %s/%s %s", run_id, agent_id, description)
                    return not stop.stopped

            # Story 4.1b: the same across every call of this agent.
            session = AgentSession(run_id=run_id)
            activity = session.activity

            def tool_fields() -> dict[str, str]:
                """The tool record: calls made, server problems, and the
                servers the current or last call couldn't use. No side
                effects."""
                fields: dict[str, str] = {}
                if activity.calls:
                    fields["tool_calls"] = json.dumps(activity.calls)
                if activity.problems:
                    fields["server_problems"] = json.dumps(activity.problems)
                    # Every unavailable server is also a problem, so once
                    # any was written this keeps it current, even when empty.
                    fields["unavailable_servers"] = json.dumps(activity.unavailable)
                return fields

            def active_field() -> dict[str, str]:
                """The calls running now (Story 4.1c)."""
                return {"active_tool_calls": json.dumps(activity.active)}

            def clear_active() -> dict[str, str]:
                """No call shown as running: written as the agent starts,
                pauses or ends. Only the written field is cleared; the
                agent's own list empties as its calls end."""
                return {"active_tool_calls": "[]"}

            def on_tools(what: str) -> None:
                """Write a tool call starting (only the running list) or
                ending, or a server problem (the record, the running list
                and the problems). Never after a final status
                (compare-and-set)."""
                if what == "active":
                    write("tool call started", **active_field())
                else:
                    write("tool activity", **tool_fields(), **active_field())

            activity.on_change = on_tools

            def stopped(input_tokens: int = 0, output_tokens: int = 0) -> dict[str, Any]:
                """Discard the work: nothing but the status is saved."""
                fields = {**tool_fields(), **clear_active()}
                write(
                    "stopped",
                    status="cancelled",
                    error=stop.reason,
                    finished_at=utc_now(),
                    kept_text="",
                    question="",
                    **clear_active(),
                )

                def record_tokens() -> None:
                    if mirror.read_node(run_id, agent_id).get("status") == "cancelled":
                        mirror.write_node(
                            run_id,
                            agent_id,
                            cancelled_input_tokens=input_tokens,
                            cancelled_output_tokens=output_tokens,
                        )

                if input_tokens or output_tokens:
                    _guarded(f"{run_id}/{agent_id} cancelled tokens", record_tokens)

                def record_tools() -> None:
                    # Tool calls ran, or may have, even though the work is
                    # discarded: the record of them stays (Story 4.1b), and
                    # none is shown as running (4.1c).
                    if mirror.read_node(run_id, agent_id).get("status") == "cancelled":
                        mirror.write_node(run_id, agent_id, **fields)

                _guarded(f"{run_id}/{agent_id} tool calls", record_tools)
                return {"statuses": {agent_id: "cancelled"}}

            statuses = state.get("statuses", {})
            if statuses.get(agent_id) == "completed":
                return {}  # its result was kept from an earlier run
            if stop.stopped:
                return stopped()
            if any(statuses.get(dep) != "completed" for dep in deps):
                write("cancelled", status="cancelled", error=CANCELLED_MESSAGE, finished_at=utc_now())
                return {"statuses": {agent_id: "cancelled"}}

            # A call left running by a crash never shows as live (4.1c).
            if not write("executing", status="executing", started_at=utc_now(), **clear_active()):
                return stopped()
            results = state.get("results", {})
            # The context nodes it reports entering, in order (Story 3.4).
            entered: list[dict[str, str]] = []

            def on_node(node_id: str) -> None:
                """Record a reported node. Never overwrites a final status,
                so a marker that arrives after a stop is not written."""
                if len(entered) >= MAX_ENTERED_NODES:
                    # The record is full; the current node still follows.
                    write("entered node", current_node=node_id)
                    return
                entered.append({"node_id": node_id, "at": utc_now()})
                write("entered node", current_node=node_id, entered_nodes=json.dumps(entered))

            last_usage_write: float | None = None
            # The highest counts shown live, so a failure never shows less.
            live: dict[str, int] = {}
            # Tokens of earlier calls, before a push (Story 3.7).
            base = {"input_tokens": 0, "output_tokens": 0}
            # The newest thinking, and whether it changed since last written.
            # Each call starts afresh, so the drawer shows this call's reasoning.
            thinking: dict[str, Any] = {"text": "", "cut": False, "dirty": False}

            def on_thinking(piece: str) -> None:
                text = thinking["text"] + piece
                if len(text) > MAX_THINKING_CHARS:
                    text, thinking["cut"] = text[-MAX_THINKING_CHARS:], True
                thinking["text"] = text
                thinking["dirty"] = True

            def shown_thinking() -> str:
                return ("…" if thinking["cut"] else "") + thinking["text"]

            def thinking_fields() -> dict[str, str]:
                if not thinking["dirty"]:
                    return {}
                thinking["dirty"] = False
                return {"thinking": shown_thinking()}

            def on_usage(input_tokens: int, output_tokens: int) -> None:
                """Record the tokens used so far, with any new thinking, at
                most twice a second. Never after a stop, so the stop alone
                records cancelled tokens; the final count is written on
                completion."""
                nonlocal last_usage_write
                now = monotonic()
                if stop.stopped or (last_usage_write is not None and now - last_usage_write < USAGE_WRITE_INTERVAL):
                    return
                last_usage_write = now
                input_tokens += base["input_tokens"]
                output_tokens += base["output_tokens"]
                live["input_tokens"] = max(live.get("input_tokens", 0), input_tokens)
                live["output_tokens"] = max(live.get("output_tokens", 0), output_tokens)
                try:
                    # Straight to the mirror: telemetry must never fail the agent.
                    mirror.transition(
                        run_id,
                        agent_id,
                        live_input_tokens=input_tokens,
                        live_output_tokens=output_tokens,
                        **thinking_fields(),
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("live token write failed: %s/%s", run_id, agent_id)

            def totals(input_tokens: int, output_tokens: int) -> dict[str, int]:
                """This call's tokens added to earlier calls', never less
                than was shown live."""
                return {
                    "input_tokens": max(base["input_tokens"] + input_tokens, live.get("input_tokens", 0)),
                    "output_tokens": max(base["output_tokens"] + output_tokens, live.get("output_tokens", 0)),
                }


            spent: dict[str, int] = {}
            estimated = False
            # Every pause so far: the text written in that call and the
            # developer's reply (Stories 3.7 and 3.8). The next call is sent
            # the whole exchange; the result is all the text, joined.
            turns: list[Turn] = []
            # All the text written so far.
            kept = ""
            # The text written in the call that just paused, until replied to,
            # its tool rounds, and the text of the message it paused in.
            written = ""
            rounds: tuple = ()
            last: str | None = None
            use_thinking = True
            fingerprints = None
            # The question it is waiting on an answer to (Story 3.8), else None.
            question: str | None = None
            # Story 4.3a: why a found server's credentials were rejected.
            setup_errors: dict[tuple[str, str], str] = {}

            def give_up(rejection, count: int) -> None:
                """Keys refused too often: the run goes on without it."""
                why = f"its keys were refused {count} times ({rejection.reason})"
                try:
                    credentials.skip(run_id, rejection.key, why)
                except credentials.RunNotOpenError:
                    pass
                activity.add_problem(f"{rejection.server} wasn't used: {why}")

            def save_trouble(fields: dict[str, Any]) -> bool | None:
                """Save the pause: True once saved, False if the agent was
                stopped meanwhile, None if Redis kept failing."""
                for attempt in range(len(TROUBLE_WRITE_BACKOFF) + 1):
                    try:
                        return mirror.transition(run_id, agent_id, **fields)
                    except Exception:  # noqa: BLE001
                        logger.exception("pause write failed: %s/%s", run_id, agent_id)
                        if attempt < len(TROUBLE_WRITE_BACKOFF):
                            time.sleep(TROUBLE_WRITE_BACKOFF[attempt])
                return None

            def absorb(input_tokens: int, output_tokens: int, exc_estimated: bool) -> dict[str, int]:
                """Totals with an unfinished call's tokens added, noting
                whether they are only a lower bound."""
                nonlocal estimated
                sums = totals(input_tokens, output_tokens)
                estimated = estimated or exc_estimated or sums["output_tokens"] > base["output_tokens"] + output_tokens
                return sums

            def wait_for_setup(
                needed: ServerSummary, key: tuple[str, str], error: str | None, sums: dict[str, int], signing_in: bool
            ) -> str:
                """Pause on a server's setup until it is given, skipped, or
                (a sign-in) the run's flow for it ends. "stopped", "unsaved"
                (Redis kept failing) or "again" (check what it needs now)."""
                first = True
                while True:
                    shown_error = error
                    if signing_in:
                        status = oauth.ensure(run_id, needed)
                        if status.state != "pending":
                            # Signed in, going on without it, or the client
                            # ID is asked for again: leave the pause.
                            stop.drop_decision()
                            if not first:
                                _guarded(
                                    "leave sign-in pause",
                                    lambda: mirror.transitions(
                                        run_id,
                                        {agent_id: {"status": "executing", "setup": ""}},
                                        only_if_open=agent_id,
                                        only_if_status="waiting_input",
                                    ),
                                )
                            return "again"
                        shown_error = status.error or error
                        setup = setup_for(run_id, needed, shown_error).model_copy(
                            update={"sign_in_url": status.sign_in_url}
                        )
                    else:
                        setup = setup_for(run_id, needed, shown_error or oauth.last_error(run_id, key))
                    if first:
                        saved = save_trouble(
                            {
                                "status": "waiting_input",
                                "setup": setup.model_dump_json(),
                                "question": "",
                                "question_context": "",
                                "trouble_reason": "",
                                "trouble_kind": "",
                                "kept_text": kept,
                                **(
                                    {"live_input_tokens": sums["input_tokens"], "live_output_tokens": sums["output_tokens"]}
                                    if sums["input_tokens"] or sums["output_tokens"]
                                    else {}
                                ),
                                **tool_fields(),
                                **clear_active(),
                            }
                        )
                        if saved is False:
                            stop.drop_decision()
                            return "stopped"
                        if saved is None:
                            stop.drop_decision()
                            return "unsaved"
                        first = False
                    else:
                        # Only while it still waits: a give or a skip may
                        # have moved it on already.
                        _guarded(
                            "update sign-in pause",
                            lambda: mirror.transitions(
                                run_id,
                                {agent_id: {"setup": setup.model_dump_json()}},
                                only_if_open=agent_id,
                                only_if_status="waiting_input",
                            ),
                        )
                    decision = stop.await_decision()
                    if decision is None:
                        return "stopped"
                    if decision is NUDGED:
                        # The sign-in changed: show it, or go on.
                        continue
                    return "again"

            def paused(exc: AgentPause) -> dict[str, int]:
                """Take in a pause: its tokens, its text, and whether the
                model can show thinking."""
                nonlocal kept, written, rounds, last, use_thinking
                written, rounds, last = exc.text, exc.rounds, exc.last
                kept = join_text(kept, exc.text)
                use_thinking = use_thinking and exc.thinking_available
                return absorb(exc.input_tokens, exc.output_tokens, exc.estimated)

            while True:
                needed = setup_needed(run_id, agent)
                if needed is not None:
                    # Ask for a found server's credentials before the call
                    # (Story 4.3a), or (4.3f) a token, a client ID or a
                    # sign-in: no Claude call, no Turn.
                    key = (needed.name, needed.scope)
                    sums = totals(0, 0)
                    error = setup_errors.pop(key, None)
                    signing_in = oauth.kind_of(needed) in ("oauth", "oauth-client") and oauth.phase(
                        run_id, needed
                    ) == "sign_in"
                    stop.expect_decision()
                    undo = oauth.listen(run_id, key, stop.nudge) if signing_in else None
                    try:
                        outcome = wait_for_setup(needed, key, error, sums, signing_in)
                    finally:
                        if undo is not None:
                            undo()
                    if outcome == "stopped":
                        return stopped(**sums)
                    if outcome == "unsaved":
                        message = f"{SETUP_NOT_SAVED_MESSAGE}: {needed.name}"
                        spent = dict(sums) if sums["input_tokens"] or sums["output_tokens"] else {}
                        break
                    # Given, skipped or signed in (`stop.give_setup`, or
                    # the sign-in flow): check again.
                    continue
                thinking.update(text="", cut=False, dirty=bool(turns))
                try:
                    if fingerprints is None:
                        fingerprints = file_fingerprints(agent, project_root)
                    outcome = call_agent(
                        make_client,
                        model,
                        blueprint.intent,
                        agent,
                        {dep: results.get(dep, "") for dep in deps},
                        project_root,
                        stop=stop,
                        on_node=on_node,
                        on_usage=on_usage,
                        on_thinking=on_thinking,
                        continuation=turns or None,
                        thinking=use_thinking,
                        session=session,
                    )
                except AgentStopped as exc:
                    return stopped(**totals(exc.input_tokens, exc.output_tokens))
                except SetupRejected as exc:
                    # Before any Claude call, every server already stopped:
                    # ask again for each refused key, up to the limit.
                    for rejection in exc.rejections:
                        used = rejection.used
                        if rejection.kind in ("oauth", "oauth-client"):
                            # Story 4.3f: its tokens were refused: sign in
                            # again, keeping your client ID.
                            oauth.forget_sign_in(run_id, rejection.key)
                            used = None
                        count = credentials.reject(run_id, rejection.key, used)
                        if count >= credentials.MAX_REJECTIONS:
                            give_up(rejection, count)
                        else:
                            setup_errors[rejection.key] = rejection.message
                    continue
                except AgentQuestion as exc:
                    question = exc.question
                    context = question_context(exc.text)
                    sums = paused(exc)
                except AgentTrouble as exc:
                    question = None
                    trouble = (exc.reason, "reported" if exc.reported else "failure")
                    sums = paused(exc)
                except AgentCallError as exc:
                    if not turns:
                        message = str(exc)
                        if exc.input_tokens or exc.output_tokens or live:
                            spent = absorb(exc.input_tokens, exc.output_tokens, exc.estimated)
                        break
                    # After a push or an answer, a failure must not throw
                    # away the work so far: back to trouble, so the developer
                    # can push again. This call wrote nothing that is kept.
                    question = None
                    written, rounds, last = "", (), None
                    trouble = (str(exc), "failure")
                    sums = absorb(exc.input_tokens, exc.output_tokens, exc.estimated)
                except Exception as exc:  # noqa: BLE001 -- any agent error fails only this agent
                    logger.exception("agent %s in run %s failed", agent_id, run_id)
                    message = f"Unexpected error: {exc}"
                    if live:
                        spent, estimated = totals(0, 0), True
                    break
                else:
                    text = join_text(kept, outcome.text).strip()
                    sums = {
                        "input_tokens": base["input_tokens"] + outcome.input_tokens,
                        "output_tokens": base["output_tokens"] + outcome.output_tokens,
                    }
                    if write(
                        "completed",
                        status="completed",
                        result=text,
                        **sums,
                        # Exact only if every call reported its own output.
                        tokens_estimated=estimated or None,
                        file_fingerprints=json.dumps(fingerprints),
                        # Done: no node is current any more; the record stays.
                        current_node="",
                        finished_at=utc_now(),
                        **({"thinking_available": False} if not outcome.thinking_available else {}),
                        **tool_fields(),
                        **clear_active(),
                        # The kept text is part of the result now.
                        **({"kept_text": "", "question": "", "question_context": ""} if kept else {}),
                    ):
                        return {"statuses": {agent_id: "completed"}, "results": {agent_id: text}}
                    return stopped(**sums)

                # In trouble or asking: save it, then wait for a push (or an
                # answer) or a stop.
                base.update(sums)
                live.update(sums)
                stop.expect_decision()
                pause: dict[str, Any] = (
                    {"status": "waiting_input", "question": question, "question_context": context, "setup": "", "trouble_reason": "", "trouble_kind": ""}
                    if question is not None
                    else {"status": "trouble", "trouble_reason": trouble[0], "trouble_kind": trouble[1], "question": "", "question_context": "", "setup": ""}
                )
                fields = {
                    **pause,
                    "kept_text": kept,
                    "live_input_tokens": sums["input_tokens"],
                    "live_output_tokens": sums["output_tokens"],
                    "tokens_estimated": estimated,
                    "thinking": shown_thinking(),
                    "thinking_available": use_thinking,
                    **tool_fields(),
                    **clear_active(),
                }
                saved = save_trouble(fields)
                if saved is False:
                    stop.drop_decision()
                    return stopped(**sums)
                if saved is None:
                    # Waiting while the mirror says executing would hang for
                    # good, with nothing able to push it: fail it instead.
                    stop.drop_decision()
                    message = (
                        f"{QUESTION_NOT_SAVED_MESSAGE}: {question}"
                        if question is not None
                        else f"{TROUBLE_NOT_SAVED_MESSAGE}: {trouble[0]}"
                    )
                    spent = dict(sums)
                    break
                thinking["dirty"] = False
                reply = stop.await_decision()
                if reply is None:
                    return stopped(**sums)
                # The push (or answer) saved `executing`; carry on from the
                # whole exchange so far.
                turns.append(
                    Turn(
                        written,
                        Reply("guidance", reply) if question is None else Reply("answer", reply, question),
                        rounds,
                        last,
                    )
                )

            if write(
                "failed",
                status="failed",
                error=message,
                finished_at=utc_now(),
                tokens_estimated=estimated or None,
                **({"kept_text": "", "question": "", "question_context": ""} if kept else {}),
                **spent,
                **tool_fields(),
                **clear_active(),
            ):
                return {"statuses": {agent_id: "failed"}}
            return stopped(**spent)

        return run_agent

    graph = StateGraph(RunState)
    for agent in blueprint.agents:
        graph.add_node(graph_node_name(agent.node_id), make_node(agent))
    for agent in blueprint.agents:
        name = graph_node_name(agent.node_id)
        deps = deps_by_agent[agent.node_id]
        if not deps:
            graph.add_edge(START, name)
        else:
            graph.add_edge([graph_node_name(d) for d in deps], name)
        if agent.node_id not in has_dependents:
            graph.add_edge(name, END)
    return graph


def execute_run(
    run_id: str,
    blueprint: DagBlueprint,
    *,
    model: ResolvedModel,
    project_root: Path,
    make_client: AgentClientFactory,
    mirror: Mirror,
    checkpointer: BaseCheckpointSaver,
    control: RunControl,
    kept_results: dict[str, str] | None = None,
) -> str:
    """Run every agent to a terminal status and record the overall run
    status in the mirror. Returns that status. Agents in `kept_results`
    start out completed with that result and make no Claude call."""
    kept = kept_results or {}
    statuses: dict[str, str] = {}
    try:
        graph = build_graph(
            run_id,
            blueprint,
            model=model,
            project_root=project_root,
            make_client=make_client,
            mirror=mirror,
            control=control,
        ).compile(checkpointer=checkpointer)
        final = graph.invoke(
            {"statuses": dict.fromkeys(kept, "completed"), "results": dict(kept)},
            {"configurable": {"thread_id": run_id}, "recursion_limit": len(blueprint.agents) + 10},
            durability="sync",
        )
        statuses = dict(final.get("statuses", {}))
        _reconcile_mirror(run_id, blueprint, mirror, statuses, dict(final.get("results", {})))
        overall = overall_status(_final_statuses(run_id, blueprint, mirror, statuses))
    except Exception as exc:  # noqa: BLE001 -- the run must always reach a terminal status
        logger.exception("run %s stopped unexpectedly", run_id)
        overall = "failed"
        settle_unfinished(run_id, blueprint, mirror, f"The run stopped unexpectedly: {exc}")
    _with_retry(f"final status of run {run_id}", lambda: mirror.write_run(run_id, status=overall, finished_at=utc_now()))
    return overall


def _final_statuses(
    run_id: str, blueprint: DagBlueprint, mirror: Mirror, statuses: dict[str, str]
) -> list[str | None]:
    """Each agent's final status as the user sees it. The mirror and the
    checkpoint differ only if an agent was stopped after its finish could
    not be saved; the run's status must agree with the rows shown."""
    try:
        shown = [mirror.read_node(run_id, a.node_id).get("status") for a in blueprint.agents]
    except Exception:  # noqa: BLE001
        shown = []
    if shown and all(status in TERMINAL_STATUSES for status in shown):
        return shown
    return [statuses.get(a.node_id) for a in blueprint.agents]


def settle_unfinished(run_id: str, blueprint: DagBlueprint, mirror: Mirror, message: str) -> None:
    """After an engine-level failure, give every non-terminal agent a
    terminal status: in-flight agents fail, unstarted ones are cancelled.
    Terminal statuses are never overwritten (compare-and-set)."""
    for agent in blueprint.agents:
        _with_retry(
            f"settle {run_id}/{agent.node_id}", lambda agent_id=agent.node_id: mirror.settle_node(run_id, agent_id, message)
        )


def _reconcile_mirror(
    run_id: str, blueprint: DagBlueprint, mirror: Mirror, statuses: dict[str, str], results: dict[str, str]
) -> None:
    """Re-write any agent whose mirrored status missed a (guarded, failed)
    write, from the checkpointed final state."""
    for agent in blueprint.agents:
        status = statuses.get(agent.node_id)
        if status is None:
            continue
        try:
            current = mirror.read_node(run_id, agent.node_id).get("status")
        except Exception:  # noqa: BLE001
            current = None
        if current == status:
            continue
        fields = {"status": status, "result": results.get(agent.node_id), "finished_at": utc_now()}
        _with_retry(
            f"reconcile {run_id}/{agent.node_id}",
            lambda agent_id=agent.node_id, fields=fields: mirror.transition(run_id, agent_id, **fields),
        )
