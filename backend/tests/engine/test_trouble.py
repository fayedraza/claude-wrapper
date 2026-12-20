"""Story 3.7: an agent in trouble waits for a decision, then is pushed on with
guidance or cancelled. Agents talk to the local HTTP server from the Stop
tests through the real Anthropic SDK, so a trouble marker really closes the
connection and a push really sends the kept text back."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

from types import SimpleNamespace

import anthropic

from brain.claude_model import ResolvedModel
from engine import agent_call, dispatch
from engine.agent_call import (
    DEFAULT_TROUBLE_REASON,
    AgentTrouble,
    NodeMarkers,
    Reply,
    call_agent,
    continuation_messages,
    join_text,
    strip_markers,
)
from engine.errors import AgentNotInTroubleError, StoreUnavailableError
from engine.mirror import Mirror
from engine.recovery import INTERRUPTED_MESSAGE, recover_interrupted_runs
from engine.runs import get_run
from engine.stop import NOT_RESUMABLE_MESSAGE, STOPPED_MESSAGE, dependent_message, push_agent, stop_agent, stop_run
from gateway.main import app

from .conftest import agent, agent_client_factory, blueprint, node
from .test_stop import _signals, claude, start  # noqa: F401 -- fixtures
from .test_stop import _agents, _finished, _until

THOUGHT = "Two auth libraries are pinned; picking one would be a guess."


def _in_trouble(fake_redis, run_id: str, agent_id: str = "a"):
    return lambda: _agents(fake_redis, run_id)[agent_id].status == "trouble"


def _status(fake_redis, run_id: str, agent_id: str, status: str):
    return lambda: _agents(fake_redis, run_id)[agent_id].status == status


@pytest.fixture
def troubled(fake_redis, claude, start, project_root):  # noqa: F811
    """`a` reports trouble after writing a line and thinking; `b` depends
    on it. Returns the run id once `a` is in trouble."""
    claude.thinking = THOUGHT
    claude.held = {"a"}
    claude.partial = ["Looking at the auth code.\n", "@@trouble: two auth libraries\nnever kept"]
    run_id = start(agent("a", project_root, parent_id=None), agent("b", project_root, depends_on=["a"]))
    _until(_in_trouble(fake_redis, run_id))
    claude.held = set()
    return run_id


# --- the marker -------------------------------------------------------------


def test_a_trouble_line_is_reported_once_with_its_reason() -> None:
    seen: list[str] = []
    markers = NodeMarkers(["n1"], lambda _n: None, on_trouble=seen.append)
    markers.feed("Working.\n@@trouble:  which ")
    assert seen == []  # the line isn't complete yet
    markers.feed("library? \n@@trouble: again\n")
    assert seen == ["which library?"]
    assert markers.trouble == "which library?"


def test_a_trouble_line_inside_a_code_block_is_ignored() -> None:
    seen: list[str] = []
    markers = NodeMarkers([], lambda _n: None, on_trouble=seen.append)
    markers.feed("```\n@@trouble: not really\n```\nsee @@trouble: inline\n")
    markers.end_block()
    assert seen == [] and markers.trouble is None


def test_trouble_lines_are_stripped_and_text_after_one_can_be_cut() -> None:
    text = "First.\n@@trouble: why\nAfter.\n```\n@@trouble: code\n```"
    assert strip_markers(text) == "First.\nAfter.\n```\n@@trouble: code\n```"
    assert strip_markers(text, upto_pause=True) == "First."


def test_the_prompt_says_when_to_report_trouble() -> None:
    assert "`@@trouble: <short reason>`" in agent_call.SYSTEM_PROMPT


def test_a_push_continues_from_the_kept_text() -> None:
    assert continuation_messages("task", [("kept so far", Reply("guidance", "use bcrypt"))]) == [
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": "kept so far"},
        {
            "role": "user",
            "content": "Guidance from the developer: use bcrypt\n\n"
            "Continue from where you stopped; don't repeat what you've written.",
        },
    ]
    # Nothing written yet: no empty assistant turn.
    (only,) = continuation_messages("task", [("", Reply("guidance", ""))])
    assert only["role"] == "user" and only["content"].startswith("task\n\n---\n\nGuidance from the developer: Continue.")


# --- trouble over the real SDK ----------------------------------------------


def test_reported_trouble_closes_the_stream_and_waits(fake_redis, claude, troubled) -> None:  # noqa: F811
    _until(lambda: claude.disconnected == ["a"], seconds=1)

    agents = _agents(fake_redis, troubled)
    a = agents["a"]
    assert (a.status, a.trouble_reason, a.result, a.error) == ("trouble", "two auth libraries", None, None)
    assert a.trouble_kind == "reported"
    assert a.thinking == THOUGHT and a.thinking_available is True
    assert a.input_tokens == 500 and a.tokens_estimated is True
    # The text so far is kept in the mirror only, markers stripped and cut at
    # the trouble line, and never shown as a result.
    assert Mirror(fake_redis).read_node(troubled, "a")["kept_text"] == "Looking at the auth code.\n"
    assert "kept_text" not in a.model_dump()
    assert agents["b"].status is None
    assert get_run(fake_redis, troubled).status == "executing"
    assert claude.called == ["a"]
    assert claude.bodies[0]["thinking"] == {"type": "adaptive", "display": "summarized"}


def test_the_kept_text_never_reaches_the_checkpoint(fake_redis, claude, project_root) -> None:  # noqa: F811
    from engine.plan_store import save_plan
    from engine.runs import launch_in_thread, start_run
    from brain.claude_model import ResolvedModel

    saver = InMemorySaver()
    claude.held = {"a"}
    claude.partial = ["Secret draft.\n@@trouble: unsure\n"]
    run_id = start_run(
        save_plan(fake_redis, blueprint([agent("a", project_root, parent_id=None)])),
        [],
        redis_client=fake_redis,
        project_root=project_root,
        model=ResolvedModel("m", "test"),
        make_client=claude.client,
        checkpointer=saver,
        launch=launch_in_thread,
    )
    _until(_in_trouble(fake_redis, run_id))

    stored = repr(list(saver.storage.items())) + repr(list(saver.writes.items()))
    assert "Secret draft" not in stored


def test_push_with_guidance_continues_and_the_result_has_both_parts(fake_redis, claude, troubled) -> None:  # noqa: F811
    claude.script = {"a": ["Using bcrypt, here is the plan."]}

    view = push_agent(fake_redis, troubled, "a", "use bcrypt")
    assert {a.agent_id: a.status for a in view.agents}["a"] == "executing"
    _until(_finished(fake_redis, troubled))

    agents = _agents(fake_redis, troubled)
    a = agents["a"]
    assert (a.status, a.result) == ("completed", "Looking at the auth code.\n\nUsing bcrypt, here is the plan.")
    assert a.trouble_reason is None
    # Both calls' tokens, the first a lower bound.
    assert (a.input_tokens, a.tokens_estimated) == (1000, True)
    assert a.output_tokens >= 40
    assert agents["b"].status == "completed"
    second = claude.bodies[1]["messages"]
    assert [m["role"] for m in second] == ["user", "assistant", "user"]
    assert second[1]["content"] == "Looking at the auth code."
    assert second[2]["content"].startswith("Guidance from the developer: use bcrypt")
    # A fresh turn: no thinking blocks are passed back.
    assert all(isinstance(m["content"], str) for m in second)
    # b built on the whole result.
    assert "Using bcrypt" in str(claude.bodies[2]["messages"][0]["content"])


def test_push_with_no_guidance_says_continue(fake_redis, claude, troubled) -> None:  # noqa: F811
    push_agent(fake_redis, troubled, "a", "")
    _until(_finished(fake_redis, troubled))

    assert claude.bodies[1]["messages"][2]["content"].startswith("Guidance from the developer: Continue.")
    assert _agents(fake_redis, troubled)["a"].result == "Looking at the auth code.\n\na done"


def test_trouble_again_after_a_push_sums_the_tokens(fake_redis, claude, troubled) -> None:  # noqa: F811
    claude.script = {"a": ["Tried bcrypt.\n@@trouble: bcrypt is pinned too old\n"]}
    push_agent(fake_redis, troubled, "a", "use bcrypt")
    _until(lambda: _agents(fake_redis, troubled)["a"].trouble_reason == "bcrypt is pinned too old")

    a = _agents(fake_redis, troubled)["a"]
    assert (a.status, a.input_tokens) == ("trouble", 1000)
    assert Mirror(fake_redis).read_node(troubled, "a")["kept_text"] == "Looking at the auth code.\n\nTried bcrypt.\n"

    claude.script = {"a": ["Done."]}
    push_agent(fake_redis, troubled, "a", "bump it")
    _until(_finished(fake_redis, troubled))
    # The whole exchange, each push after the text it answered.
    third = claude.bodies[2]["messages"]
    assert [m["role"] for m in third] == ["user", "assistant", "user", "assistant", "user"]
    assert third[1]["content"] == "Looking at the auth code."
    assert third[2]["content"].startswith("Guidance from the developer: use bcrypt")
    assert third[3]["content"] == "Tried bcrypt."
    assert third[4]["content"].startswith("Guidance from the developer: bump it")
    done = _agents(fake_redis, troubled)["a"]
    assert (done.result, done.input_tokens) == ("Looking at the auth code.\n\nTried bcrypt.\n\nDone.", 1500)


def test_cancel_ends_it_like_stop_and_cancels_dependents(fake_redis, claude, troubled) -> None:  # noqa: F811
    stop_agent(fake_redis, troubled, "a", only_in_trouble=True)
    _until(_finished(fake_redis, troubled))

    agents = _agents(fake_redis, troubled)
    assert (agents["a"].status, agents["a"].error, agents["a"].result) == ("cancelled", STOPPED_MESSAGE, None)
    assert (agents["a"].cancelled_input_tokens or 0) >= 500
    assert (agents["b"].status, agents["b"].error) == ("cancelled", dependent_message("a"))
    assert get_run(fake_redis, troubled).status == "cancelled"
    assert claude.called == ["a"]
    assert Mirror(fake_redis).read_node(troubled, "a")["kept_text"] == ""


def test_plain_stop_also_ends_an_agent_in_trouble(fake_redis, claude, troubled) -> None:  # noqa: F811
    stop_agent(fake_redis, troubled, "a")
    _until(_finished(fake_redis, troubled))
    assert _agents(fake_redis, troubled)["a"].status == "cancelled"


def test_push_then_cancel_the_cancel_loses(fake_redis, claude, troubled) -> None:  # noqa: F811
    claude.held = {"a"}
    push_agent(fake_redis, troubled, "a", "go")
    with pytest.raises(AgentNotInTroubleError):
        stop_agent(fake_redis, troubled, "a", only_in_trouble=True)
    assert _agents(fake_redis, troubled)["a"].status == "executing"


def test_cancel_then_push_the_push_loses(fake_redis, claude, troubled) -> None:  # noqa: F811
    stop_agent(fake_redis, troubled, "a", only_in_trouble=True)
    with pytest.raises(AgentNotInTroubleError):
        push_agent(fake_redis, troubled, "a", "go")
    _until(_finished(fake_redis, troubled))
    assert _agents(fake_redis, troubled)["a"].status == "cancelled"
    assert claude.called == ["a"]


def test_pushing_an_agent_not_in_trouble_changes_nothing(fake_redis, claude, start, project_root) -> None:  # noqa: F811
    claude.held = {"a"}
    run_id = start(agent("a", project_root, parent_id=None), agent("c", project_root))
    _until(_status(fake_redis, run_id, "c", "completed"))
    _until(lambda: "a" in claude.called)

    for agent_id in ("a", "c"):
        before = _agents(fake_redis, run_id)[agent_id].status
        with pytest.raises(AgentNotInTroubleError):
            push_agent(fake_redis, run_id, agent_id, "go")
        with pytest.raises(AgentNotInTroubleError):
            stop_agent(fake_redis, run_id, agent_id, only_in_trouble=True)
        assert _agents(fake_redis, run_id)[agent_id].status == before


def test_a_trouble_marker_in_a_code_block_is_just_text(fake_redis, claude, start, project_root) -> None:  # noqa: F811
    claude.script = {"a": ["Example:\n```\n@@trouble: not real\n```\nDone."]}
    run_id = start(agent("a", project_root, parent_id=None))
    _until(_finished(fake_redis, run_id))

    a = _agents(fake_redis, run_id)["a"]
    assert (a.status, a.result) == ("completed", "Example:\n```\n@@trouble: not real\n```\nDone.")


def test_a_model_that_refuses_thinking_is_asked_again_without_it(fake_redis, claude, start, project_root) -> None:  # noqa: F811
    claude.no_thinking = True
    claude.held = {"a"}
    claude.partial = ["Half.\n@@trouble: unsure\n"]
    run_id = start(agent("a", project_root, parent_id=None))
    _until(_in_trouble(fake_redis, run_id))

    a = _agents(fake_redis, run_id)["a"]
    assert (a.thinking_available, a.thinking) == (False, None)
    assert ["thinking" in body for body in claude.bodies] == [True, False]

    claude.held = set()
    push_agent(fake_redis, run_id, "a", "")
    _until(_finished(fake_redis, run_id))
    # Not asked for again on the push.
    assert ["thinking" in body for body in claude.bodies] == [True, False, False]
    assert _agents(fake_redis, run_id)["a"].thinking_available is False


def test_a_model_that_refuses_thinking_still_completes(fake_redis, claude, start, project_root) -> None:  # noqa: F811
    claude.no_thinking = True
    run_id = start(agent("a", project_root, parent_id=None))
    _until(_finished(fake_redis, run_id))

    a = _agents(fake_redis, run_id)["a"]
    assert (a.status, a.result, a.thinking_available) == ("completed", "a done", False)


def test_a_restart_while_in_trouble_is_handled_as_interrupted(fake_redis, project_root) -> None:
    mirror = Mirror(fake_redis)
    mirror.provision_run("r", "p", blueprint([agent("a", project_root, parent_id=None)]), "m")
    mirror.write_node("r", "a", status="trouble", trouble_reason="unsure", kept_text="draft")

    assert recover_interrupted_runs(fake_redis) == ["r"]

    run = get_run(fake_redis, "r")
    assert (run.status, run.agents[0].status, run.agents[0].error) == ("failed", "failed", INTERRUPTED_MESSAGE)
    assert run.agents[0].trouble_reason is None
    assert Mirror(fake_redis).read_node("r", "a")["kept_text"] == ""


def test_redis_down_on_push_leaves_the_agent_in_trouble(fake_redis, claude, troubled, monkeypatch) -> None:  # noqa: F811
    def down(*_args, **_kwargs):
        raise StoreUnavailableError("Run storage (Redis) is not reachable.")

    monkeypatch.setattr(Mirror, "transitions", down)
    response = TestClient(app).post(f"/api/runs/{troubled}/agents/a/push", json={"guidance": "go"})
    assert (response.status_code, response.json()["error_code"]) == (503, "runs.store_unavailable")
    monkeypatch.undo()

    assert _agents(fake_redis, troubled)["a"].status == "trouble"
    assert claude.called == ["a"]
    # Still waiting: a later push works.
    push_agent(fake_redis, troubled, "a", "go")
    _until(_finished(fake_redis, troubled))
    assert _agents(fake_redis, troubled)["a"].status == "completed"


def test_endpoints(fake_redis, claude, troubled) -> None:  # noqa: F811
    api = TestClient(app)
    for path in (
        "/api/runs/nope/agents/a/push",
        f"/api/runs/{troubled}/agents/nope/push",
        "/api/runs/nope/agents/a/cancel",
    ):
        missing = api.post(path, json={})
        assert (missing.status_code, missing.json()["error_code"]) == (404, "runs.not_found")

    not_yet = api.post(f"/api/runs/{troubled}/agents/b/push", json={"guidance": "go"})
    assert (not_yet.status_code, not_yet.json()["error_code"]) == (409, "runs.not_in_trouble")

    pushed = api.post(f"/api/runs/{troubled}/agents/a/push", json={})
    assert pushed.status_code == 200
    assert {a["agent_id"]: a["status"] for a in pushed.json()["agents"]}["a"] == "executing"
    _until(_finished(fake_redis, troubled))
    late = api.post(f"/api/runs/{troubled}/agents/a/cancel")
    assert (late.status_code, late.json()["error_code"]) == (409, "runs.not_in_trouble")


# --- review follow-ups ------------------------------------------------------


def test_a_trouble_line_with_no_reason_gets_a_default_and_is_stripped() -> None:
    seen: list[str] = []
    markers = NodeMarkers([], lambda _n: None, on_trouble=seen.append)
    markers.feed("Hm.\n@@trouble:   \n")
    assert seen == [DEFAULT_TROUBLE_REASON]
    assert strip_markers("Hm.\n@@trouble:\nmore") == "Hm.\nmore"


class _Client:
    """A client whose stream sends `events`, then a final message of `text`."""

    def __init__(self, events, text: str, seen: list | None = None) -> None:
        def stream(**kwargs):
            if seen is not None:
                seen.append(kwargs)
            return _Stream(events, text)

        self.messages = SimpleNamespace(stream=stream)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc): ...


class _Stream:
    def __init__(self, events, text: str) -> None:
        self.events, self.text = events, text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc): ...

    async def __aiter__(self):
        for event in self.events:
            yield event

    def _message(self, stop_reason):
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=self.text)],
            usage=SimpleNamespace(input_tokens=5, output_tokens=3),
            stop_reason=stop_reason,
        )

    @property
    def current_message_snapshot(self):
        return self._message(None)

    async def get_final_message(self):
        return self._message("end_turn")


def _text_events(text: str):
    return [
        SimpleNamespace(type="message_start", message=SimpleNamespace(usage=SimpleNamespace(input_tokens=5, output_tokens=1))),
        SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(type="text_delta", text=text)),
        SimpleNamespace(type="message_delta", delta=SimpleNamespace(stop_reason="end_turn"), usage=SimpleNamespace(output_tokens=3)),
    ]


def _call(project_root, text: str, **kwargs):
    seen: list = []
    nodes: list[str] = []
    a = agent("a", project_root, parent_id=None, nodes=[node("n1")])
    outcome = call_agent(
        lambda: _Client(_text_events(text), text, seen),
        ResolvedModel("m", "test"),
        "intent",
        a,
        {},
        project_root,
        on_node=nodes.append,
        **kwargs,
    )
    return outcome, nodes, seen


def test_a_trouble_line_ending_the_reply_with_no_newline_still_counts(project_root) -> None:
    """No newline and no block end: the end of the reply finishes the line."""
    with pytest.raises(AgentTrouble) as raised:
        _call(project_root, "Working.\n@@trouble: unsure")
    assert (raised.value.reason, raised.value.text, raised.value.reported) == ("unsure", "Working.\n", True)


def test_a_push_continues_inside_a_code_block_left_open(project_root) -> None:
    """Markers inside the continued code are neither acted on nor stripped."""
    reply = "@@node: n1\n@@trouble: not real\n```\nDone."
    outcome, nodes, seen = _call(project_root, reply, continuation=[("Code:\n```\nx = 1\n", Reply("guidance", "go"))])
    assert nodes == []
    assert outcome.text == reply
    assert join_text("Code:\n```\nx = 1\n", outcome.text) == "Code:\n```\nx = 1\n\n" + reply
    assert seen[0]["messages"][1] == {"role": "assistant", "content": "Code:\n```\nx = 1"}


def test_the_reply_to_a_push_starts_on_a_fresh_line() -> None:
    assert join_text("half an ans", "Here is the rest") == "half an ans\nHere is the rest"
    assert join_text("A line.\n", "Next.") == "A line.\n\nNext."
    assert join_text("", "Only.") == "Only."


def test_after_a_mid_line_cut_a_first_line_marker_still_counts(project_root) -> None:
    outcome, nodes, _ = _call(project_root, "@@node: n1\nMore.", continuation=[("half an ans", Reply("guidance", ""))])
    assert (nodes, outcome.text) == (["n1"], "More.")
    with pytest.raises(AgentTrouble) as raised:
        _call(project_root, "@@trouble: x\nnever kept", continuation=[("half an ans", Reply("guidance", ""))])
    assert (raised.value.reason, raised.value.text) == ("x", "")


def test_a_push_after_a_mid_line_cut_joins_with_a_line_break(fake_redis, claude, start, project_root) -> None:  # noqa: F811
    claude.broken = {"a": "dropped"}  # sends "half an ans", then the connection drops
    run_id = start(agent("a", project_root, parent_id=None))
    _until(_in_trouble(fake_redis, run_id))
    assert Mirror(fake_redis).read_node(run_id, "a")["kept_text"] == "half an ans"

    claude.broken = {}
    claude.script = {"a": ["Here is the rest."]}
    push_agent(fake_redis, run_id, "a", "")
    _until(_finished(fake_redis, run_id))
    assert _agents(fake_redis, run_id)["a"].result == "half an ans\nHere is the rest."


def test_no_connection_at_all_says_claude_could_not_be_reached(fake_redis, project_root) -> None:
    from engine.plan_store import save_plan
    from engine.runs import launch_in_thread, start_run
    from .conftest import FakeAgentClient, wait_until

    client = FakeAgentClient()

    def unreachable(_kwargs):
        raise anthropic.APIConnectionError(request=None)  # type: ignore[arg-type]

    client.behaviors["a"] = unreachable
    run_id = start_run(
        save_plan(fake_redis, blueprint([agent("a", project_root, parent_id=None)])),
        [],
        redis_client=fake_redis,
        project_root=project_root,
        model=ResolvedModel("m", "test"),
        make_client=agent_client_factory(client),
        checkpointer=InMemorySaver(),
        launch=launch_in_thread,
    )
    wait_until(_in_trouble(fake_redis, run_id))
    a = _agents(fake_redis, run_id)["a"]
    assert (a.trouble_reason, a.trouble_kind) == ("Couldn't reach Claude.", "failure")


def test_stopping_a_pushed_call_counts_both_calls_as_cancelled(fake_redis, claude, troubled, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(dispatch, "USAGE_WRITE_INTERVAL", 0)
    claude.held = {"a"}
    push_agent(fake_redis, troubled, "a", "go")
    # The second call has started: its input is counted on top of the first.
    _until(lambda: _agents(fake_redis, troubled)["a"].input_tokens == 1000)

    stop_agent(fake_redis, troubled, "a")
    _until(_finished(fake_redis, troubled))
    a = _agents(fake_redis, troubled)["a"]
    assert (a.status, a.cancelled_input_tokens) == ("cancelled", 1000)


def test_a_pushed_call_that_fails_goes_back_to_trouble_keeping_the_work(fake_redis, claude, troubled) -> None:  # noqa: F811
    claude.broken = {"a": "overloaded"}
    push_agent(fake_redis, troubled, "a", "go")
    _until(lambda: _agents(fake_redis, troubled)["a"].trouble_reason == "Claude returned an error: Overloaded")

    a = _agents(fake_redis, troubled)["a"]
    assert (a.status, a.trouble_kind, a.input_tokens, a.tokens_estimated) == ("trouble", "failure", 1000, True)
    assert Mirror(fake_redis).read_node(troubled, "a")["kept_text"] == "Looking at the auth code.\n"

    # And it can be pushed again.
    claude.broken = {}
    push_agent(fake_redis, troubled, "a", "try again")
    _until(_finished(fake_redis, troubled))
    done = _agents(fake_redis, troubled)["a"]
    assert (done.status, done.result, done.input_tokens) == ("completed", "Looking at the auth code.\n\na done", 1500)
    assert claude.bodies[2]["messages"][1]["content"] == "Looking at the auth code."


def test_a_trouble_that_cannot_be_saved_fails_the_agent(fake_redis, claude, start, project_root, monkeypatch) -> None:  # noqa: F811
    """Waiting while the mirror says executing would hang for good."""
    monkeypatch.setattr(dispatch, "TROUBLE_WRITE_BACKOFF", (0, 0))
    transition = Mirror.transition
    attempts: list[str] = []

    def no_trouble(self, run_id, agent_id, **fields):
        if fields.get("status") == "trouble":
            attempts.append(agent_id)
            raise StoreUnavailableError("Run storage (Redis) is not reachable.")
        return transition(self, run_id, agent_id, **fields)

    monkeypatch.setattr(Mirror, "transition", no_trouble)
    claude.held = {"a"}
    claude.partial = ["Draft.\n@@trouble: unsure\n"]
    run_id = start(agent("a", project_root, parent_id=None), agent("b", project_root, depends_on=["a"]))
    _until(_finished(fake_redis, run_id))

    agents = _agents(fake_redis, run_id)
    assert agents["a"].status == "failed"
    assert agents["a"].error == f"{dispatch.TROUBLE_NOT_SAVED_MESSAGE}: unsure"
    assert agents["b"].status == "cancelled"
    assert attempts == ["a", "a", "a"]
    assert Mirror(fake_redis).read_node(run_id, "a").get("kept_text", "") == ""
    with pytest.raises(AgentNotInTroubleError):
        push_agent(fake_redis, run_id, "a", "go")


def test_thinking_shows_live_while_executing(fake_redis, claude, start, project_root, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(dispatch, "USAGE_WRITE_INTERVAL", 0)
    claude.thinking = THOUGHT
    claude.held = {"a"}
    run_id = start(agent("a", project_root, parent_id=None))
    _until(lambda: _agents(fake_redis, run_id)["a"].thinking == THOUGHT)
    assert _agents(fake_redis, run_id)["a"].status == "executing"


def test_each_call_shows_its_own_thinking_and_a_cut_is_marked(fake_redis, claude, troubled) -> None:  # noqa: F811
    claude.thinking = "x" * 5000
    claude.script = {"a": ["More.\n@@trouble: again\n"]}
    push_agent(fake_redis, troubled, "a", "go")
    _until(lambda: _agents(fake_redis, troubled)["a"].trouble_reason == "again")

    thinking = _agents(fake_redis, troubled)["a"].thinking
    assert thinking == "…" + "x" * agent_call.MAX_THINKING_CHARS
    assert THOUGHT not in thinking


def test_stop_run_ends_an_agent_in_trouble(fake_redis, claude, troubled) -> None:  # noqa: F811
    stop_run(fake_redis, troubled)
    _until(_finished(fake_redis, troubled))
    agents = _agents(fake_redis, troubled)
    assert (agents["a"].status, agents["b"].status) == ("cancelled", "cancelled")
    assert get_run(fake_redis, troubled).status == "cancelled"


def test_two_agents_in_trouble_are_pushed_independently(fake_redis, claude, start, project_root) -> None:  # noqa: F811
    claude.held = {"a", "c"}
    claude.partial = ["Draft.\n@@trouble: unsure\n"]
    run_id = start(agent("a", project_root, parent_id=None), agent("c", project_root, parent_id=None))
    _until(lambda: _in_trouble(fake_redis, run_id, "a")() and _in_trouble(fake_redis, run_id, "c")())
    claude.held = set()

    push_agent(fake_redis, run_id, "a", "go")
    _until(_status(fake_redis, run_id, "a", "completed"))
    assert _agents(fake_redis, run_id)["c"].status == "trouble"

    push_agent(fake_redis, run_id, "c", "go")
    _until(_finished(fake_redis, run_id))
    agents = _agents(fake_redis, run_id)
    assert (agents["a"].result, agents["c"].result) == ("Draft.\n\na done", "Draft.\n\nc done")


def test_a_reply_cut_off_at_the_limit_keeps_its_dependent_waiting(fake_redis, claude, start, project_root) -> None:  # noqa: F811
    claude.broken = {"a": "cut off"}
    run_id = start(agent("a", project_root, parent_id=None), agent("b", project_root, depends_on=["a"]))
    _until(_in_trouble(fake_redis, run_id))

    agents = _agents(fake_redis, run_id)
    assert agents["a"].trouble_kind == "failure"
    assert agents["b"].status is None
    assert claude.called == ["a"]


def test_an_agent_in_trouble_with_no_one_waiting_must_be_cancelled(fake_redis, project_root) -> None:
    mirror = Mirror(fake_redis)
    mirror.provision_run("r", "p", blueprint([agent("a", project_root, parent_id=None)]), "m")
    mirror.write_node("r", "a", status="trouble", trouble_reason="unsure")

    with pytest.raises(AgentNotInTroubleError, match="can no longer be resumed"):
        push_agent(fake_redis, "r", "a", "go")
    assert NOT_RESUMABLE_MESSAGE.endswith("cancel it instead.")
    stop_agent(fake_redis, "r", "a", only_in_trouble=True)
    assert get_run(fake_redis, "r").agents[0].status == "cancelled"


def test_a_status_condition_needs_its_agent(fake_redis) -> None:
    with pytest.raises(ValueError):
        Mirror(fake_redis).transitions("r", {"a": {"status": "executing"}}, only_if_status="trouble")
