"""Story 3.8: an agent that asks a question waits as `waiting_input` until the
developer answers it or stops it; any agent's live reasoning can be read.
Agents talk to the local HTTP server from the Stop tests through the real
Anthropic SDK, so a question marker really closes the connection and an
answer really sends the kept text back."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

from engine import agent_call, dispatch
from engine.agent_call import (
    DEFAULT_QUESTION,
    AgentPause,
    AgentQuestion,
    AgentTrouble,
    NodeMarkers,
    Reply,
    continuation_messages,
    reply_message,
    strip_markers,
)
from engine.errors import AgentNotInTroubleError, AgentNotWaitingError, StoreUnavailableError
from engine.mirror import Mirror
from engine.recovery import INTERRUPTED_MESSAGE, recover_interrupted_runs
from engine.runs import get_run
from engine.stop import (
    NOT_ANSWERABLE_MESSAGE,
    NOT_WAITING_MESSAGE,
    STOPPED_MESSAGE,
    answer_agent,
    dependent_message,
    push_agent,
    stop_agent,
    stop_run,
)
from gateway.main import app

from .conftest import agent, blueprint
from .test_stop import _signals, claude, start  # noqa: F401 -- fixtures
from .test_stop import _agents, _finished, _until
from .test_trouble import _call

THOUGHT = "Cookie or header is the developer's call; the code allows both."


def _waiting(fake_redis, run_id: str, agent_id: str = "a"):
    return lambda: _agents(fake_redis, run_id)[agent_id].status == "waiting_input"


def _status(fake_redis, run_id: str, agent_id: str, status: str):
    return lambda: _agents(fake_redis, run_id)[agent_id].status == status


@pytest.fixture
def asking(fake_redis, claude, start, project_root):  # noqa: F811
    """`a` asks a question after writing a line and thinking; `b` depends
    on it. Returns the run id once `a` is waiting."""
    claude.thinking = THOUGHT
    claude.held = {"a"}
    claude.partial = ["Reading the session code.\n", "@@question: cookie or header?\nnever kept"]
    run_id = start(agent("a", parent_id=None), agent("b", depends_on=["a"]))
    # Soon after the marker; generous, so a busy machine doesn't fail it.
    _until(_waiting(fake_redis, run_id), seconds=5)
    claude.held = set()
    return run_id


# --- the marker -------------------------------------------------------------


def test_a_question_line_is_reported_once_with_its_question() -> None:
    seen: list[str] = []
    markers = NodeMarkers(["n1"], lambda _n: None, on_question=seen.append)
    markers.feed("Working.\n@@question:  cookie ")
    assert seen == []  # the line isn't finished yet
    markers.feed("or header? \n@@question: again\n")
    assert seen == ["cookie or header?"]
    assert (markers.question, markers.trouble, markers.paused) == ("cookie or header?", None, True)


def test_a_question_line_inside_a_code_block_is_ignored() -> None:
    seen: list[str] = []
    markers = NodeMarkers([], lambda _n: None, on_question=seen.append)
    markers.feed("```\n@@question: not really\n```\nsee @@question: inline\n")
    markers.end_block()
    assert seen == [] and not markers.paused


def test_whichever_pause_marker_comes_first_wins() -> None:
    questions: list[str] = []
    troubles: list[str] = []
    first = NodeMarkers([], lambda _n: None, on_trouble=troubles.append, on_question=questions.append)
    first.feed("@@question: which?\n@@trouble: stuck\n")
    assert (first.question, first.trouble, questions, troubles) == ("which?", None, ["which?"], [])

    second = NodeMarkers([], lambda _n: None, on_trouble=troubles.append, on_question=questions.append)
    second.feed("@@trouble: stuck\n@@question: which?\n")
    assert (second.question, second.trouble, troubles) == (None, "stuck", ["stuck"])


def test_an_empty_question_gets_a_default_and_a_long_one_is_capped() -> None:
    markers = NodeMarkers([], lambda _n: None)
    markers.feed("@@question:   \n")
    assert markers.question == DEFAULT_QUESTION == "The agent needs your input."

    long = NodeMarkers([], lambda _n: None)
    long.feed("@@question: " + "x" * 2000 + "\n")
    assert long.question == "x" * agent_call.MAX_REASON_CHARS


def test_question_lines_are_stripped_and_text_is_cut_at_the_first_pause() -> None:
    text = "First.\n@@question: why\nAfter.\n```\n@@question: code\n```"
    assert strip_markers(text) == "First.\nAfter.\n```\n@@question: code\n```"
    assert strip_markers(text, upto_pause=True) == "First."
    assert strip_markers("A.\n@@trouble: x\nB.\n@@question: y\n", upto_pause=True) == "A."


def test_the_prompt_says_which_marker_to_use() -> None:
    prompt = " ".join(agent_call.SYSTEM_PROMPT.split())
    assert "`@@question: <your question>`" in prompt
    assert "only the developer knows" in prompt
    assert "`@@trouble: <short reason>`" in prompt
    # A choice only the developer can make is a question, not trouble.
    question_part = prompt[prompt.index("preference or a choice") : prompt.index("`@@question:")]
    assert "which of two workable approaches they want" in question_part
    trouble_part = prompt[prompt.index("stuck for another reason") : prompt.index("`@@trouble:")]
    assert "contradicts itself" in trouble_part and "access or context" in trouble_part
    assert "conflicting approaches the developer wants" not in prompt


def test_the_prompt_says_an_undecided_choice_in_the_intent_is_asked_about() -> None:
    prompt = " ".join(agent_call.SYSTEM_PROMPT.split())
    question_part = prompt[prompt.index("preference or a choice") : prompt.index("stuck for another reason")]
    assert "haven't decided something you need" in question_part
    assert "even if your responsibility says to decide or choose it" in question_part
    assert "rather than settling it with a recommendation" in question_part


ANSWER = (
    "The developer answered your question.\n\n"
    "Your question:\n```\ncookie or header?\n```\n\n"
    "Their answer:\n```\nHttpOnly cookie\n```\n\n"
    "Continue from where you stopped; don't repeat what you've written."
)


def test_an_answer_continues_from_the_kept_text() -> None:
    turns = [("kept so far", Reply("answer", "HttpOnly cookie", "cookie or header?"))]
    assert continuation_messages("task", turns) == [
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": "kept so far"},
        {"role": "user", "content": ANSWER},
    ]
    (only,) = continuation_messages("task", [("", Reply("answer", "HttpOnly cookie", "cookie or header?"))])
    assert only["content"] == f"task\n\n---\n\n{ANSWER}"


def test_quotes_and_line_breaks_in_a_question_or_answer_stay_in_their_blocks() -> None:
    text = reply_message(Reply("answer", 'say "yes"\n```\nthen go', 'is "x" ok?\nreally?'))
    assert 'Your question:\n```\nis "x" ok?\nreally?\n```' in text
    # A fence in the answer can't close its block.
    assert 'Their answer:\n````\nsay "yes"\n```\nthen go\n````' in text


def test_an_unknown_reply_kind_is_refused() -> None:
    with pytest.raises(ValueError):
        continuation_messages("task", [("x", Reply("other", "y"))])  # type: ignore[arg-type]


def test_every_turn_is_kept_in_order() -> None:
    messages = continuation_messages(
        "task",
        [
            ("First.", Reply("answer", "cookie", "where?")),
            ("", Reply("guidance", "retry")),  # a call that wrote nothing
            ("Second.", Reply("answer", "a day", "how long?")),
        ],
    )
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant", "user"]
    assert messages[1]["content"] == "First."
    assert "where?" in messages[2]["content"] and messages[2]["content"].endswith("Guidance from the developer: retry\n\n"
                                                                                  + agent_call.CONTINUE)
    assert messages[3]["content"] == "Second."
    assert "how long?" in messages[4]["content"]


def test_a_question_is_not_a_kind_of_trouble() -> None:
    assert issubclass(AgentQuestion, AgentPause) and issubclass(AgentTrouble, AgentPause)
    assert not issubclass(AgentQuestion, AgentTrouble)
    question = AgentQuestion("which?", "text")
    assert not hasattr(question, "reason") and not hasattr(question, "reported")


def test_a_question_ending_the_reply_with_no_newline_still_counts(project_root) -> None:
    with pytest.raises(AgentQuestion) as raised:
        _call(project_root, "Working.\n@@question: which one")
    assert (raised.value.question, raised.value.text) == ("which one", "Working.\n")


# --- over the real SDK ------------------------------------------------------


def test_a_question_closes_the_stream_and_waits(fake_redis, claude, asking) -> None:  # noqa: F811
    _until(lambda: claude.disconnected == ["a"], seconds=1)

    agents = _agents(fake_redis, asking)
    a = agents["a"]
    assert (a.status, a.question, a.result, a.error) == ("waiting_input", "cookie or header?", None, None)
    # The question framing never mixes with trouble's.
    assert (a.trouble_reason, a.trouble_kind) == (None, None)
    # What it wrote before asking comes with the question.
    assert a.question_context == "Reading the session code."
    assert a.thinking == THOUGHT and a.thinking_available is True
    # Live tokens show while it waits.
    assert a.input_tokens == 500 and a.tokens_estimated is True
    assert Mirror(fake_redis).read_node(asking, "a")["kept_text"] == "Reading the session code.\n"
    assert "kept_text" not in a.model_dump()
    # Dependents keep waiting; the run isn't over.
    assert agents["b"].status is None
    assert get_run(fake_redis, asking).status == "executing"
    assert claude.called == ["a"]


def test_the_question_never_reaches_the_checkpoint(fake_redis, claude, project_root) -> None:  # noqa: F811
    from brain.claude_model import ResolvedModel
    from engine.plan_store import save_plan
    from engine.runs import launch_in_thread, start_run

    saver = InMemorySaver()
    claude.held = {"a"}
    claude.partial = ["Secret draft.\n@@question: secret question?\n"]
    run_id = start_run(
        save_plan(fake_redis, blueprint([agent("a", parent_id=None)])),
        [],
        redis_client=fake_redis,
        project_root=project_root,
        model=ResolvedModel("m", "test"),
        make_client=claude.client,
        checkpointer=saver,
        launch=launch_in_thread,
    )
    _until(_waiting(fake_redis, run_id))

    stored = repr(list(saver.storage.items())) + repr(list(saver.writes.items()))
    assert "Secret draft" not in stored and "secret question" not in stored


def test_an_answer_continues_and_the_result_has_both_parts(fake_redis, claude, asking) -> None:  # noqa: F811
    claude.script = {"a": ["With an HttpOnly cookie, here is the plan."]}

    view = answer_agent(fake_redis, asking, "a", "HttpOnly cookie")
    a = {a.agent_id: a for a in view.agents}["a"]
    assert (a.status, a.question, a.question_context) == ("executing", None, None)
    assert Mirror(fake_redis).read_node(asking, "a").get("question_context", "") == ""
    _until(_finished(fake_redis, asking))

    agents = _agents(fake_redis, asking)
    done = agents["a"]
    assert (done.status, done.result) == (
        "completed",
        "Reading the session code.\n\nWith an HttpOnly cookie, here is the plan.",
    )
    assert done.question is None
    # Both calls' tokens, the first a lower bound.
    assert (done.input_tokens, done.tokens_estimated) == (1000, True)
    assert done.output_tokens >= 40
    assert agents["b"].status == "completed"
    second = claude.bodies[1]["messages"]
    assert [m["role"] for m in second] == ["user", "assistant", "user"]
    assert second[1]["content"] == "Reading the session code."
    assert second[2]["content"] == ANSWER
    assert "With an HttpOnly cookie" in str(claude.bodies[2]["messages"][0]["content"])


def test_asking_again_after_an_answer_waits_on_the_new_question(fake_redis, claude, asking) -> None:  # noqa: F811
    claude.script = {"a": ["Cookie it is.\n@@question: which expiry?\n"]}
    answer_agent(fake_redis, asking, "a", "cookie")
    _until(lambda: _agents(fake_redis, asking)["a"].question == "which expiry?")

    a = _agents(fake_redis, asking)["a"]
    # Tokens summed across both calls.
    assert (a.status, a.input_tokens) == ("waiting_input", 1000)
    assert Mirror(fake_redis).read_node(asking, "a")["kept_text"] == "Reading the session code.\n\nCookie it is.\n"

    answer_agent(fake_redis, asking, "a", "one day")
    _until(_finished(fake_redis, asking))
    done = _agents(fake_redis, asking)["a"]
    assert (done.result, done.input_tokens) == ("Reading the session code.\n\nCookie it is.\n\na done", 1500)
    # The second answer's call still holds the first question and answer.
    third = claude.bodies[2]["messages"]
    assert [m["role"] for m in third] == ["user", "assistant", "user", "assistant", "user"]
    assert third[1]["content"] == "Reading the session code."
    assert "cookie or header?" in third[2]["content"] and "\ncookie\n" in third[2]["content"]
    assert third[3]["content"] == "Cookie it is."
    assert "which expiry?" in third[4]["content"] and "\none day\n" in third[4]["content"]


def test_trouble_after_an_answer_shows_as_trouble(fake_redis, claude, asking) -> None:  # noqa: F811
    claude.script = {"a": ["Tried it.\n@@trouble: the cookie library is missing\n"]}
    answer_agent(fake_redis, asking, "a", "cookie")
    _until(_status(fake_redis, asking, "a", "trouble"))

    a = _agents(fake_redis, asking)["a"]
    assert (a.trouble_reason, a.trouble_kind, a.question) == ("the cookie library is missing", "reported", None)
    # An answer no longer applies; a push does.
    with pytest.raises(AgentNotWaitingError):
        answer_agent(fake_redis, asking, "a", "x")
    push_agent(fake_redis, asking, "a", "skip it")
    _until(_finished(fake_redis, asking))
    # The push's call still holds the question and its answer.
    third = claude.bodies[2]["messages"]
    assert [m["role"] for m in third] == ["user", "assistant", "user", "assistant", "user"]
    assert "cookie or header?" in third[2]["content"] and "\ncookie\n" in third[2]["content"]
    assert third[3]["content"] == "Tried it."
    assert third[4]["content"].startswith("Guidance from the developer: skip it")


def test_a_failed_call_after_an_answer_goes_to_trouble_keeping_the_work(fake_redis, claude, asking) -> None:  # noqa: F811
    claude.broken = {"a": "overloaded"}
    answer_agent(fake_redis, asking, "a", "cookie")
    _until(_status(fake_redis, asking, "a", "trouble"))

    a = _agents(fake_redis, asking)["a"]
    assert (a.status, a.trouble_kind, a.question) == ("trouble", "failure", None)
    assert a.trouble_reason == "Claude returned an error: Overloaded"
    node = Mirror(fake_redis).read_node(asking, "a")
    assert node["kept_text"] == "Reading the session code.\n" and node.get("question", "") == ""

    # A push, not an answer, resumes it.
    with pytest.raises(AgentNotWaitingError):
        answer_agent(fake_redis, asking, "a", "again")
    claude.broken = {}
    push_agent(fake_redis, asking, "a", "try again")
    _until(_finished(fake_redis, asking))
    last = claude.bodies[2]["messages"]
    # The failed call wrote nothing, so it has no turn: the guidance ends the
    # last message, after the answer it followed.
    assert last[-1]["role"] == "user"
    assert last[-1]["content"].endswith("---\n\nGuidance from the developer: try again\n\n" + agent_call.CONTINUE)
    assert "\ncookie\n" in last[-1]["content"]
    assert _agents(fake_redis, asking)["a"].result == "Reading the session code.\n\na done"


def test_a_question_after_trouble_shows_as_a_question(fake_redis, claude, start, project_root) -> None:  # noqa: F811
    claude.held = {"a"}
    claude.partial = ["Draft.\n@@trouble: unsure\n"]
    run_id = start(agent("a", parent_id=None))
    _until(_status(fake_redis, run_id, "a", "trouble"))
    claude.held = set()
    claude.script = {"a": ["More.\n@@question: which one?\n"]}

    push_agent(fake_redis, run_id, "a", "go")
    _until(_waiting(fake_redis, run_id))
    a = _agents(fake_redis, run_id)["a"]
    assert (a.question, a.trouble_reason, a.trouble_kind) == ("which one?", None, None)


def test_stop_ends_a_waiting_agent_and_cancels_dependents(fake_redis, claude, asking) -> None:  # noqa: F811
    stop_agent(fake_redis, asking, "a")
    _until(_finished(fake_redis, asking))

    agents = _agents(fake_redis, asking)
    assert (agents["a"].status, agents["a"].error, agents["a"].question) == ("cancelled", STOPPED_MESSAGE, None)
    assert (agents["b"].status, agents["b"].error) == ("cancelled", dependent_message("a"))
    assert agents["a"].input_tokens is None and agents["a"].cancelled_input_tokens == 500
    node = Mirror(fake_redis).read_node(asking, "a")
    assert (node["kept_text"], node["question"]) == ("", "")
    assert claude.called == ["a"]


def test_stop_on_a_question_then_answer_the_answer_loses(fake_redis, claude, asking) -> None:  # noqa: F811
    stop_agent(fake_redis, asking, "a", only_if_waiting=True)
    with pytest.raises(AgentNotWaitingError):
        answer_agent(fake_redis, asking, "a", "cookie")
    _until(_finished(fake_redis, asking))
    assert _agents(fake_redis, asking)["a"].status == "cancelled"


def test_answer_then_stop_on_the_question_the_stop_loses(fake_redis, claude, asking) -> None:  # noqa: F811
    claude.held = {"a"}
    answer_agent(fake_redis, asking, "a", "cookie")
    with pytest.raises(AgentNotWaitingError, match=NOT_WAITING_MESSAGE):
        stop_agent(fake_redis, asking, "a", only_if_waiting=True)
    assert _agents(fake_redis, asking)["a"].status == "executing"
    assert _agents(fake_redis, asking)["b"].status is None


def test_stop_then_answer_the_answer_loses(fake_redis, claude, asking) -> None:  # noqa: F811
    stop_agent(fake_redis, asking, "a")
    with pytest.raises(AgentNotWaitingError):
        answer_agent(fake_redis, asking, "a", "cookie")
    _until(_finished(fake_redis, asking))
    assert _agents(fake_redis, asking)["a"].status == "cancelled"
    assert claude.called == ["a"]


def test_answer_then_answer_again_the_second_loses(fake_redis, claude, asking) -> None:  # noqa: F811
    claude.held = {"a"}
    answer_agent(fake_redis, asking, "a", "cookie")
    with pytest.raises(AgentNotWaitingError):
        answer_agent(fake_redis, asking, "a", "header")
    assert _agents(fake_redis, asking)["a"].status == "executing"


def test_answer_and_push_only_fit_their_own_pause(fake_redis, claude, asking) -> None:  # noqa: F811
    # Waiting on a question: a push or a cancel-on-trouble doesn't apply.
    with pytest.raises(AgentNotInTroubleError):
        push_agent(fake_redis, asking, "a", "go")
    with pytest.raises(AgentNotInTroubleError):
        stop_agent(fake_redis, asking, "a", only_in_trouble=True)
    assert _agents(fake_redis, asking)["a"].status == "waiting_input"


def test_answering_an_agent_not_waiting_changes_nothing(fake_redis, claude, start, project_root) -> None:  # noqa: F811
    claude.held = {"a"}
    run_id = start(agent("a", parent_id=None), agent("c"))
    _until(_status(fake_redis, run_id, "c", "completed"))
    _until(lambda: "a" in claude.called)

    for agent_id in ("a", "c"):  # executing, finished
        before = _agents(fake_redis, run_id)[agent_id].status
        with pytest.raises(AgentNotWaitingError):
            answer_agent(fake_redis, run_id, agent_id, "go")
        assert _agents(fake_redis, run_id)[agent_id].status == before


def test_a_question_marker_in_a_code_block_is_just_text(fake_redis, claude, start, project_root) -> None:  # noqa: F811
    claude.script = {"a": ["Example:\n```\n@@question: not real\n```\nDone."]}
    run_id = start(agent("a", parent_id=None))
    _until(_finished(fake_redis, run_id))
    a = _agents(fake_redis, run_id)["a"]
    assert (a.status, a.result) == ("completed", "Example:\n```\n@@question: not real\n```\nDone.")


def test_both_markers_the_question_first_wins(fake_redis, claude, start, project_root) -> None:  # noqa: F811
    claude.held = {"a"}
    claude.partial = ["Draft.\n@@question: which?\n@@trouble: stuck\n"]
    run_id = start(agent("a", parent_id=None))
    _until(_waiting(fake_redis, run_id))
    a = _agents(fake_redis, run_id)["a"]
    assert (a.question, a.trouble_reason) == ("which?", None)


def test_reasoning_shows_live_for_an_executing_agent_and_not_for_one_not_started(
    fake_redis, claude, start, project_root, monkeypatch  # noqa: F811
) -> None:
    monkeypatch.setattr(dispatch, "USAGE_WRITE_INTERVAL", 0)
    claude.thinking = THOUGHT
    claude.held = {"a"}
    run_id = start(agent("a", parent_id=None), agent("b", depends_on=["a"]))
    _until(lambda: _agents(fake_redis, run_id)["a"].thinking == THOUGHT)
    agents = _agents(fake_redis, run_id)
    # Reading it changes nothing.
    assert (agents["a"].status, agents["a"].question) == ("executing", None)
    assert (agents["b"].status, agents["b"].thinking) == (None, None)


def test_a_restart_while_waiting_is_handled_as_interrupted(fake_redis, project_root) -> None:
    mirror = Mirror(fake_redis)
    mirror.provision_run("r", "p", blueprint([agent("a", parent_id=None)]), "m")
    mirror.write_node("r", "a", status="waiting_input", question="which?", kept_text="draft")

    assert recover_interrupted_runs(fake_redis) == ["r"]

    run = get_run(fake_redis, "r")
    assert (run.status, run.agents[0].status, run.agents[0].error) == ("failed", "failed", INTERRUPTED_MESSAGE)
    assert run.agents[0].question is None
    node = Mirror(fake_redis).read_node("r", "a")
    assert (node["kept_text"], node["question"]) == ("", "")


def test_a_waiting_agent_with_no_one_waiting_must_be_stopped(fake_redis, project_root) -> None:
    mirror = Mirror(fake_redis)
    mirror.provision_run("r", "p", blueprint([agent("a", parent_id=None)]), "m")
    mirror.write_node("r", "a", status="waiting_input", question="which?")

    with pytest.raises(AgentNotWaitingError, match="can no longer be answered"):
        answer_agent(fake_redis, "r", "a", "go")
    assert NOT_ANSWERABLE_MESSAGE.endswith("stop it instead.")
    stop_agent(fake_redis, "r", "a")
    assert get_run(fake_redis, "r").agents[0].status == "cancelled"


def test_a_question_that_cannot_be_saved_fails_the_agent(fake_redis, claude, start, project_root, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(dispatch, "TROUBLE_WRITE_BACKOFF", (0, 0))
    transition = Mirror.transition

    def no_waiting(self, run_id, agent_id, **fields):
        if fields.get("status") == "waiting_input":
            raise StoreUnavailableError("Run storage (Redis) is not reachable.")
        return transition(self, run_id, agent_id, **fields)

    monkeypatch.setattr(Mirror, "transition", no_waiting)
    claude.held = {"a"}
    claude.partial = ["Draft.\n@@question: which?\n"]
    run_id = start(agent("a", parent_id=None))
    _until(_finished(fake_redis, run_id))
    a = _agents(fake_redis, run_id)["a"]
    assert (a.status, a.error) == ("failed", f"{dispatch.QUESTION_NOT_SAVED_MESSAGE}: which?")
    assert "trouble" not in dispatch.QUESTION_NOT_SAVED_MESSAGE and "decision" not in dispatch.QUESTION_NOT_SAVED_MESSAGE


def test_stop_run_ends_a_waiting_agent(fake_redis, claude, asking) -> None:  # noqa: F811
    stop_run(fake_redis, asking)
    _until(_finished(fake_redis, asking))
    agents = _agents(fake_redis, asking)
    assert (agents["a"].status, agents["b"].status) == ("cancelled", "cancelled")
    assert get_run(fake_redis, asking).status == "cancelled"


def test_the_question_is_not_saved_in_run_files() -> None:
    from engine.saved_runs import SavedAgent

    assert "question" not in SavedAgent.model_fields
    assert "thinking" not in SavedAgent.model_fields


# --- the endpoint -----------------------------------------------------------


def test_redis_down_on_answer_leaves_the_agent_waiting(fake_redis, claude, asking, monkeypatch) -> None:  # noqa: F811
    def down(*_args, **_kwargs):
        raise StoreUnavailableError("Run storage (Redis) is not reachable.")

    monkeypatch.setattr(Mirror, "transitions", down)
    response = TestClient(app).post(f"/api/runs/{asking}/agents/a/answer", json={"answer": "cookie"})
    assert (response.status_code, response.json()["error_code"]) == (503, "runs.store_unavailable")
    monkeypatch.undo()

    assert _agents(fake_redis, asking)["a"].status == "waiting_input"
    assert claude.called == ["a"]
    answer_agent(fake_redis, asking, "a", "cookie")
    _until(_finished(fake_redis, asking))
    assert _agents(fake_redis, asking)["a"].status == "completed"


def test_endpoints(fake_redis, claude, asking) -> None:  # noqa: F811
    api = TestClient(app)
    for path in ("/api/runs/nope/agents/a/answer", f"/api/runs/{asking}/agents/nope/answer"):
        missing = api.post(path, json={"answer": "x"})
        assert (missing.status_code, missing.json()["error_code"]) == (404, "runs.not_found")

    for bad in ({}, {"answer": ""}, {"answer": "   \n "}, {"answer": "x" * 10_001}):
        rejected = api.post(f"/api/runs/{asking}/agents/a/answer", json=bad)
        assert rejected.status_code == 422, bad
    assert _agents(fake_redis, asking)["a"].status == "waiting_input"

    not_yet = api.post(f"/api/runs/{asking}/agents/b/answer", json={"answer": "x"})
    assert (not_yet.status_code, not_yet.json()["error_code"]) == (409, "runs.not_waiting_input")

    answered = api.post(f"/api/runs/{asking}/agents/a/answer", json={"answer": "x" * 10_000})
    assert answered.status_code == 200
    assert {a["agent_id"]: a for a in answered.json()["agents"]}["a"]["status"] == "executing"
    _until(_finished(fake_redis, asking))
    late = api.post(f"/api/runs/{asking}/agents/a/answer", json={"answer": "x"})
    assert (late.status_code, late.json()["error_code"]) == (409, "runs.not_waiting_input")


def test_the_stop_on_a_question_endpoint(fake_redis, claude, asking) -> None:  # noqa: F811
    api = TestClient(app)
    missing = api.post("/api/runs/nope/agents/a/stop-waiting")
    assert (missing.status_code, missing.json()["error_code"]) == (404, "runs.not_found")
    # Not waiting (it hasn't started): 409, nothing changes.
    not_waiting = api.post(f"/api/runs/{asking}/agents/b/stop-waiting")
    assert (not_waiting.status_code, not_waiting.json()["error_code"]) == (409, "runs.not_waiting_input")
    assert _agents(fake_redis, asking)["b"].status is None

    # Answered first (say, from another tab): the stale Stop gets 409.
    claude.held = {"a"}
    api.post(f"/api/runs/{asking}/agents/a/answer", json={"answer": "cookie"})
    stale = api.post(f"/api/runs/{asking}/agents/a/stop-waiting")
    assert (stale.status_code, stale.json()["error_code"]) == (409, "runs.not_waiting_input")
    assert _agents(fake_redis, asking)["a"].status == "executing"


def test_the_stop_on_a_question_endpoint_stops_a_waiting_agent(fake_redis, claude, asking) -> None:  # noqa: F811
    stopped = TestClient(app).post(f"/api/runs/{asking}/agents/a/stop-waiting")
    assert stopped.status_code == 200
    _until(_finished(fake_redis, asking))
    agents = _agents(fake_redis, asking)
    assert (agents["a"].status, agents["b"].status) == ("cancelled", "cancelled")


# --- context shown with the question -------------------------------------------


def test_the_context_is_the_last_paragraph_before_the_question() -> None:
    text = "Set up the routes.\n\n" + "Sessions can live in a cookie or a header. " * 10
    assert agent_call.question_context(text) == ("Sessions can live in a cookie or a header. " * 10).strip()


def test_a_short_last_paragraph_brings_the_one_before() -> None:
    assert agent_call.question_context("Working on auth for the shop.\n\nCookie or header?") == (
        "Working on auth for the shop.\n\nCookie or header?"
    )


def test_a_long_last_paragraph_keeps_its_end() -> None:
    context = agent_call.question_context("x" * 5_000 + " the choice is yours.")
    assert len(context) <= agent_call.MAX_CONTEXT_CHARS
    assert context.startswith("…") and context.endswith("the choice is yours.")


def test_no_text_means_no_context() -> None:
    assert agent_call.question_context("") == "" and agent_call.question_context("\n\n") == ""


def test_the_prompt_asks_for_context_before_the_question() -> None:
    prompt = " ".join(agent_call.SYSTEM_PROMPT.split())
    part = prompt[prompt.index("preference or a choice") : prompt.index("`@@question:")]
    assert "short paragraph of context" in part
    assert "the options with a one-line trade-off each" in part
    assert "your recommendation" in part
