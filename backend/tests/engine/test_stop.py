"""Story 3.6: stopping an agent or a run. Agents talk to a local HTTP server
through the real Anthropic SDK, so these prove the connection really closes."""

from __future__ import annotations

import json
import re
import select
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import anthropic
import pytest
from anthropic.lib.streaming import _messages as sdk_stream
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

from brain.claude_model import ResolvedModel
from engine import agent_call, dispatch
from engine import stop as stop_module
from engine.errors import StoreUnavailableError
from engine.mirror import Mirror
from engine.plan_store import save_plan
from engine.recovery import recover_interrupted_runs
from engine.runs import _run_threads, get_run, launch_in_thread, start_run
from engine.stop import stop_agent, stop_run
from gateway.main import app

from .conftest import agent, blueprint, node

# Notified whenever anything a test might wait for happens: the server is
# called or hung up on, the SDK takes in a piece of a reply, or run state is
# announced.
_changes = threading.Condition()


def _changed() -> None:
    with _changes:
        _changes.notify_all()


def _until(condition: Callable[[], bool], seconds: float = 5) -> None:
    with _changes:
        assert _changes.wait_for(condition, timeout=seconds), "timed out waiting"


PARTIAL = "This half-written reply must never be kept. "


class FakeClaude:
    """Answers agents over HTTP. `held` agents get `partial` and then nothing
    until released or disconnected; the rest finish at once."""

    def __init__(self) -> None:
        self.held: set[str] = set()
        self.partial = PARTIAL
        # Sends nothing at all, not even headers, to these agents.
        self.silent: set[str] = set()
        # How each of these agents' replies goes wrong partway.
        self.broken: dict[str, str] = {}
        # The model's own maximum, if lower than what is asked for.
        self.token_limit: int | None = None
        self.max_tokens: list[int] = []
        # Story 3.7: each call's request body; the replies each agent gives,
        # one per call, in order; thinking streamed before the text; and
        # whether the model refuses the thinking setting.
        self.bodies: list[dict] = []
        self.script: dict[str, list[str]] = {}
        self.thinking = ""
        self.no_thinking = False
        self.called: list[str] = []
        self.disconnected: list[str] = []
        self.release = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None: ...

            def _event(self, name: str, **data) -> None:
                self.wfile.write(f"event: {name}\ndata: {json.dumps({'type': name, **data})}\n\n".encode())
                self.wfile.flush()

            def _hung_up(self, agent_id: str) -> None:
                outer.disconnected.append(agent_id)
                _changed()

            def _hold(self, agent_id: str) -> bool:
                """True if the client hung up before the release."""
                while not outer.release.is_set():
                    if select.select([self.connection], [], [], 0.01)[0]:
                        self._hung_up(agent_id)
                        return True
                return False

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["content-length"])).decode()
                agent_id = re.search(r"Your agent id: ([\w-]+)", body).group(1)
                outer.called.append(agent_id)
                outer.bodies.append(json.loads(body))
                _changed()
                try:
                    self._reply(agent_id, body)
                except ConnectionError:
                    # Hung up while the server was still writing.
                    self._hung_up(agent_id)

            def _refuse(self, message: str) -> None:
                refusal = json.dumps(
                    {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
                ).encode()
                self.send_response(400)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(refusal)))
                self.end_headers()
                self.wfile.write(refusal)

            def _reply(self, agent_id: str, body: str) -> None:
                wanted = json.loads(body)["max_tokens"]
                outer.max_tokens.append(wanted)
                if outer.no_thinking and "thinking" in json.loads(body):
                    return self._refuse("thinking.type: adaptive thinking is not supported on this model")
                if outer.token_limit is not None and wanted > outer.token_limit:
                    message = (
                        f"max_tokens: {wanted} > {outer.token_limit}, which is the maximum allowed number of "
                        "output tokens for m"
                    )
                    refusal = json.dumps(
                        {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
                    ).encode()
                    self.send_response(400)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(refusal)))
                    self.end_headers()
                    self.wfile.write(refusal)
                    return
                if agent_id in outer.silent and self._hold(agent_id):
                    return
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                broken = outer.broken.get(agent_id)
                if broken == "dropped":
                    self.send_header("content-length", "100000")
                self.end_headers()
                if broken == "empty":
                    return
                message = {"id": "m", "type": "message", "role": "assistant", "model": "m", "content": [],
                           "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 500, "output_tokens": 1}}
                self._event("message_start", message=message)
                index = 0
                if outer.thinking:
                    self._event("content_block_start", index=0, content_block={"type": "thinking", "thinking": "", "signature": ""})
                    self._event("content_block_delta", index=0, delta={"type": "thinking_delta", "thinking": outer.thinking})
                    self._event("content_block_delta", index=0, delta={"type": "signature_delta", "signature": "s"})
                    self._event("content_block_stop", index=0)
                    index = 1
                self._event("content_block_start", index=index, content_block={"type": "text", "text": ""})

                def text(value: str) -> None:
                    self._event("content_block_delta", index=index, delta={"type": "text_delta", "text": value})

                script = outer.script.get(agent_id)
                if script:
                    step = script.pop(0)
                    # Story 4.1b: a dict is a reply that uses tools,
                    # {"text": ..., "tool_uses": [(id, name, input), ...]}.
                    uses = step.get("tool_uses", []) if isinstance(step, dict) else []
                    text(step.get("text", "") if isinstance(step, dict) else step)
                    self._event("content_block_stop", index=index)
                    for n, (use_id, name, value) in enumerate(uses, start=index + 1):
                        block = {"type": "tool_use", "id": use_id, "name": name, "input": {}}
                        self._event("content_block_start", index=n, content_block=block)
                        delta = {"type": "input_json_delta", "partial_json": json.dumps(value)}
                        self._event("content_block_delta", index=n, delta=delta)
                        self._event("content_block_stop", index=n)
                    reason = "tool_use" if uses else "end_turn"
                    self._event("message_delta", delta={"stop_reason": reason}, usage={"output_tokens": 40})
                    self._event("message_stop")
                    return

                if broken:
                    text("half an ans")
                    if broken == "overloaded":
                        self._event("error", error={"type": "overloaded_error", "message": "Overloaded"})
                    if broken == "cut off":
                        self._event("message_delta", delta={"stop_reason": "max_tokens"}, usage={"output_tokens": 900})
                        self._event("message_stop")
                    return
                if agent_id in outer.held:
                    # A list is sent as that many separate deltas.
                    for piece in [outer.partial] if isinstance(outer.partial, str) else outer.partial:
                        if piece:
                            text(piece)
                    if self._hold(agent_id):
                        return
                text(f"{agent_id} done")
                self._event("content_block_stop", index=index)
                self._event("message_delta", delta={"stop_reason": "end_turn"}, usage={"output_tokens": 40})
                self._event("message_stop")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def client(self) -> anthropic.AsyncAnthropic:
        return anthropic.AsyncAnthropic(
            api_key="test", base_url=f"http://127.0.0.1:{self._server.server_port}", max_retries=0
        )

    def close(self) -> None:
        self.release.set()
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def claude():
    fake = FakeClaude()
    try:
        yield fake
    finally:
        fake.close()


@pytest.fixture(autouse=True)
def _signals(fake_redis, monkeypatch):
    publish = fake_redis.publish

    def publish_and_notify(*args):
        result = publish(*args)
        _changed()
        return result

    monkeypatch.setattr(fake_redis, "publish", publish_and_notify)


@pytest.fixture
def start(fake_redis, claude, project_root):
    def _start(*agents, saver=None) -> str:
        return start_run(
            save_plan(fake_redis, blueprint(list(agents))),
            [],
            redis_client=fake_redis,
            project_root=project_root,
            model=ResolvedModel("m", "test"),
            make_client=claude.client,
            checkpointer=saver or InMemorySaver(),
            launch=launch_in_thread,
        )

    return _start


def _agents(fake_redis, run_id: str) -> dict:
    return {a.agent_id: a for a in get_run(fake_redis, run_id).agents}


def _finished(fake_redis, run_id: str) -> Callable[[], bool]:
    return lambda: get_run(fake_redis, run_id).finished_at is not None


@pytest.fixture
def received(monkeypatch) -> list[str]:
    """The kinds of reply event the SDK has taken in so far."""
    events: list[str] = []
    accumulate = sdk_stream.accumulate_event

    def accumulate_and_notify(*, event, **kwargs):
        snapshot = accumulate(event=event, **kwargs)
        events.append(event.type)
        _changed()
        return snapshot

    monkeypatch.setattr(sdk_stream, "accumulate_event", accumulate_and_notify)
    return events


def _join_run_threads() -> None:
    for thread in list(_run_threads):
        thread.join(5)
        assert not thread.is_alive()


def test_stopping_closes_the_connection_and_discards_the_reply(fake_redis, claude, start, project_root, received) -> None:
    claude.held = {"a"}
    saver = InMemorySaver()
    run_id = start(
        agent("a", parent_id=None),
        agent("b", depends_on=["a"]),
        agent("c", depends_on=["b"]),
        agent("d"),
        saver=saver,
    )
    # d's whole reply, then a's partial one.
    _until(lambda: received.count("content_block_delta") == 2)
    # Story 3.5: what it has used so far shows while it streams.
    _until(lambda: _agents(fake_redis, run_id)["a"].input_tokens == 500)
    live = _agents(fake_redis, run_id)["a"]
    assert (live.status, live.tokens_estimated) == ("executing", True)

    pressed = time.monotonic()
    view = stop_agent(fake_redis, run_id, "a")
    _until(lambda: claude.disconnected == ["a"])
    assert time.monotonic() - pressed < 1
    assert {a.agent_id: a.status for a in view.agents if a.agent_id != "d"} == dict.fromkeys("abc", "cancelled")

    _until(_finished(fake_redis, run_id))
    agents = _agents(fake_redis, run_id)
    assert agents["a"].error == "Stopped by you"
    assert agents["b"].error == agents["c"].error == "Not run because you stopped a."
    assert (agents["d"].status, agents["d"].result) == ("completed", "d done")
    assert sorted(claude.called) == ["a", "d"]
    assert get_run(fake_redis, run_id).status == "cancelled"
    # Cancelled tokens: kept, and kept apart.
    assert agents["a"].cancelled_input_tokens == 500
    assert agents["a"].cancelled_output_tokens == len(PARTIAL.strip()) // 4
    assert (agents["a"].input_tokens, agents["a"].output_tokens) == (None, None)
    assert agents["d"].cancelled_input_tokens is None
    # The partial reply is nowhere.
    assert "half-written" not in repr(fake_redis.hashes)
    for checkpoint in saver.list({"configurable": {"thread_id": run_id}}):
        assert "half-written" not in repr(checkpoint)
        assert "a" not in checkpoint.checkpoint["channel_values"].get("results", {})


@pytest.mark.parametrize("before", ["headers", "text"])
def test_stopping_before_any_text(fake_redis, claude, start, project_root, received, before) -> None:
    claude.partial = ""
    (claude.silent if before == "headers" else claude.held).add("a")
    run_id = start(agent("a", parent_id=None))
    _until(lambda: "a" in claude.called if before == "headers" else "content_block_start" in received)

    stop_agent(fake_redis, run_id, "a")

    _until(lambda: claude.disconnected == ["a"], seconds=1)
    _until(_finished(fake_redis, run_id))
    assert _agents(fake_redis, run_id)["a"].status == "cancelled"


def test_stopping_an_agent_that_has_not_started(fake_redis, claude, start, project_root) -> None:
    claude.held = {"a"}
    run_id = start(agent("a", parent_id=None), agent("b", depends_on=["a"]))
    _until(lambda: claude.called == ["a"])

    assert stop_agent(fake_redis, run_id, "b").agents[1].status == "cancelled"
    claude.release.set()
    _until(_finished(fake_redis, run_id))

    agents = _agents(fake_redis, run_id)
    assert (agents["a"].status, agents["b"].status) == ("completed", "cancelled")
    assert agents["b"].error == "Stopped by you"
    assert claude.called == ["a"]


def test_stop_run_stops_everything(fake_redis, claude, start, project_root) -> None:
    claude.held = {"a", "b"}
    run_id = start(
        agent("a", parent_id=None), agent("b"), agent("c", depends_on=["a"])
    )
    _until(lambda: len(claude.called) == 2)

    stop_run(fake_redis, run_id)

    _until(lambda: sorted(claude.disconnected) == ["a", "b"], seconds=1)
    _until(_finished(fake_redis, run_id))
    run = get_run(fake_redis, run_id)
    assert run.status == "cancelled"
    assert {a.error for a in run.agents} == {"Stopped by you"}
    _join_run_threads()
    assert run_id not in stop_module._controls


def test_stopping_a_finished_agent_changes_nothing(fake_redis, claude, start, project_root) -> None:
    claude.held = {"b"}
    run_id = start(agent("a", parent_id=None), agent("b", depends_on=["a"]))
    _until(lambda: "b" in claude.called)

    stop_agent(fake_redis, run_id, "a")
    assert _agents(fake_redis, run_id)["b"].status == "executing"
    claude.release.set()
    _until(_finished(fake_redis, run_id))

    before = get_run(fake_redis, run_id)
    assert before.status == "completed"
    after_agent, after_run = stop_agent(fake_redis, run_id, "b"), stop_run(fake_redis, run_id)
    assert after_agent.same_as(before) and after_run.same_as(before)


def test_a_stop_saved_as_the_reply_arrives_wins_consistently(fake_redis, claude, start, project_root, monkeypatch) -> None:
    """The stop is saved after the reply has fully arrived but before the
    agent records it: the result is dropped everywhere, its tokens kept."""
    transition = Mirror.transition
    stopped: list[str] = []

    def stop_first(self, run_id, agent_id, **fields):
        if fields.get("status") == "completed" and agent_id == "a" and not stopped:
            stopped.append(agent_id)
            stop_agent(fake_redis, run_id, "a")
        return transition(self, run_id, agent_id, **fields)

    monkeypatch.setattr(Mirror, "transition", stop_first)
    run_id = start(agent("a", parent_id=None), agent("b", depends_on=["a"]))
    _until(_finished(fake_redis, run_id))

    agents = _agents(fake_redis, run_id)
    assert (agents["a"].status, agents["a"].result) == ("cancelled", None)
    assert (agents["a"].cancelled_input_tokens, agents["a"].cancelled_output_tokens) == (500, 40)
    assert agents["b"].status == "cancelled"
    assert claude.called == ["a"]


def test_redis_down_leaves_the_agent_running(fake_redis, claude, start, project_root) -> None:
    claude.held = {"a"}
    run_id = start(agent("a", parent_id=None))
    _until(lambda: "a" in claude.called)
    fake_redis.down = True

    for path in (f"/api/runs/{run_id}/agents/a/stop", f"/api/runs/{run_id}/stop"):
        response = TestClient(app).post(path)
        assert response.status_code == 503
        assert response.json()["error_code"] == "runs.store_unavailable"

    fake_redis.down = False
    claude.release.set()
    _until(_finished(fake_redis, run_id))
    assert _agents(fake_redis, run_id)["a"].status == "completed"
    assert claude.disconnected == []


def test_endpoints(fake_redis, claude, start, project_root) -> None:
    claude.held = {"a", "b"}
    run_id = start(agent("a", parent_id=None), agent("b"))
    _until(lambda: len(claude.called) == 2)
    api = TestClient(app)

    one = api.post(f"/api/runs/{run_id}/agents/a/stop")
    assert (one.status_code, [a["status"] for a in one.json()["agents"]]) == (200, ["cancelled", "executing"])
    everything = api.post(f"/api/runs/{run_id}/stop")
    assert (everything.status_code, {a["status"] for a in everything.json()["agents"]}) == (200, {"cancelled"})
    for path in ("/api/runs/nope/stop", "/api/runs/nope/agents/a/stop", f"/api/runs/{run_id}/agents/nope/stop"):
        missing = api.post(path)
        assert (missing.status_code, missing.json()["error_code"]) == (404, "runs.not_found")


def test_a_saved_stop_survives_a_restart(fake_redis, project_root) -> None:
    mirror = Mirror(fake_redis)
    mirror.provision_run("r", "p", blueprint([agent("a", parent_id=None), agent("b")]), "m")
    mirror.write_node("r", "a", status="executing")
    mirror.write_node("r", "b", status="executing")

    # No thread here is running it, as after a crash.
    assert stop_agent(fake_redis, "r", "a").status == "executing"
    recover_interrupted_runs(fake_redis)

    agents = _agents(fake_redis, "r")
    assert (agents["a"].status, agents["a"].error) == ("cancelled", "Stopped by you")
    assert agents["b"].status == "failed"


def test_stopping_an_abandoned_run_ends_it(fake_redis, project_root) -> None:
    mirror = Mirror(fake_redis)
    mirror.provision_run("r", "p", blueprint([agent("a", parent_id=None)]), "m")
    mirror.write_node("r", "a", status="executing")

    run = stop_run(fake_redis, "r")

    assert run.status == "cancelled"
    assert run.finished_at is not None


# --- review follow-ups ------------------------------------------------------


def test_a_stop_whose_redis_reply_is_lost_still_stops_the_agent(fake_redis, claude, start, project_root) -> None:
    claude.held = {"a"}
    run_id = start(agent("a", parent_id=None), agent("b", depends_on=["a"]))
    _until(lambda: "a" in claude.called)

    fake_redis.lost_replies = 1
    stop_agent(fake_redis, run_id, "a")

    _until(lambda: claude.disconnected == ["a"], seconds=1)
    _until(_finished(fake_redis, run_id))
    assert _agents(fake_redis, run_id)["b"].error == "Not run because you stopped a."


def test_a_finish_whose_redis_reply_is_lost_keeps_the_result(fake_redis, claude, start, project_root, monkeypatch) -> None:
    transition = Mirror.transition

    def lose_reply(self, run_id, agent_id, **fields):
        if fields.get("status") == "completed" and agent_id == "a":
            fake_redis.lost_replies = 1
        return transition(self, run_id, agent_id, **fields)

    monkeypatch.setattr(Mirror, "transition", lose_reply)
    run_id = start(agent("a", parent_id=None), agent("b", depends_on=["a"]))
    _until(_finished(fake_redis, run_id))

    agents = _agents(fake_redis, run_id)
    assert (agents["a"].status, agents["b"].status) == ("completed", "completed")
    assert (agents["a"].input_tokens, agents["a"].cancelled_input_tokens) == (500, None)
    assert get_run(fake_redis, run_id).status == "completed"


def test_stopping_again_closes_a_call_left_open(fake_redis, claude, start, project_root) -> None:
    claude.held = {"a"}
    run_id = start(agent("a", parent_id=None))
    _until(lambda: "a" in claude.called)
    # Saved as stopped, but the backend never got to close the call.
    Mirror(fake_redis).transition(run_id, "a", status="cancelled", error="Stopped by you")

    stop_agent(fake_redis, run_id, "a")

    _until(lambda: claude.disconnected == ["a"], seconds=1)


def test_redis_failing_only_on_the_save_leaves_the_agent_running(
    fake_redis, claude, start, project_root, monkeypatch
) -> None:
    claude.held = {"a"}
    run_id = start(agent("a", parent_id=None))
    _until(lambda: "a" in claude.called)

    def fail(*args, **kwargs):
        raise StoreUnavailableError("down")

    with monkeypatch.context() as patch:
        patch.setattr(Mirror, "transitions", fail)
        for stop in (lambda: stop_agent(fake_redis, run_id, "a"), lambda: stop_run(fake_redis, run_id)):
            with pytest.raises(StoreUnavailableError):
                stop()

    claude.release.set()
    _until(_finished(fake_redis, run_id))
    assert _agents(fake_redis, run_id)["a"].status == "completed"


def test_redis_failing_after_the_save_is_still_a_success(fake_redis, claude, start, project_root, monkeypatch) -> None:
    claude.held = {"a"}
    run_id = start(agent("a", parent_id=None))
    _until(lambda: "a" in claude.called)
    reads: list[str] = []
    read_run = Mirror.read_run

    def fail_second_read(self, run_id):
        reads.append(run_id)
        if len(reads) == 2:
            raise StoreUnavailableError("down")
        return read_run(self, run_id)

    with monkeypatch.context() as patch:
        patch.setattr(Mirror, "read_run", fail_second_read)
        view = stop_agent(fake_redis, run_id, "a")

    assert view.agents[0].status == "cancelled"
    _until(lambda: claude.disconnected == ["a"], seconds=1)


def test_a_stop_just_before_the_call_prevents_it(fake_redis, claude, start, project_root, monkeypatch) -> None:
    call = dispatch.call_agent

    def stop_then_call(*args, **kwargs):
        run_id = next(k for k in fake_redis.hashes if k.startswith("run:")).removeprefix("run:")
        stop_agent(fake_redis, run_id, "a")
        return call(*args, **kwargs)

    monkeypatch.setattr(dispatch, "call_agent", stop_then_call)
    run_id = start(agent("a", parent_id=None))
    _until(_finished(fake_redis, run_id))

    assert _agents(fake_redis, run_id)["a"].status == "cancelled"
    assert claude.called == []


def test_an_agent_saved_as_stopped_never_starts(fake_redis, claude, start, project_root) -> None:
    claude.held = {"a"}
    run_id = start(agent("a", parent_id=None), agent("b", depends_on=["a"]))
    _until(lambda: "a" in claude.called)
    # Saved, with b's thread not told yet.
    Mirror(fake_redis).transition(run_id, "b", status="cancelled", error="Stopped by you")
    claude.release.set()
    _until(_finished(fake_redis, run_id))

    assert claude.called == ["a"]


def test_a_failure_that_loses_to_a_stop_stays_cancelled(fake_redis, claude, start, project_root, monkeypatch) -> None:
    claude.broken = {"a": "overloaded"}
    transition = Mirror.transition

    def stop_first(self, run_id, agent_id, **fields):
        if fields.get("status") == "failed":
            stop_agent(fake_redis, run_id, agent_id)
        return transition(self, run_id, agent_id, **fields)

    monkeypatch.setattr(Mirror, "transition", stop_first)
    run_id = start(agent("a", parent_id=None))
    _until(_finished(fake_redis, run_id))

    assert _agents(fake_redis, run_id)["a"].error == "Stopped by you"
    assert get_run(fake_redis, run_id).status == "cancelled"


def test_reconciling_never_overwrites_a_stop_and_the_run_agrees(fake_redis, project_root) -> None:
    """a finished, its save failed, and then the user stopped it."""
    bp = blueprint([agent("a", parent_id=None)])
    mirror = Mirror(fake_redis)
    mirror.provision_run("r", "p", bp, "m")
    mirror.write_node("r", "a", status="cancelled", error="Stopped by you")

    dispatch._reconcile_mirror("r", bp, mirror, {"a": "completed"}, {"a": "text"})

    assert _agents(fake_redis, "r")["a"].status == "cancelled"
    assert dispatch._final_statuses("r", bp, mirror, {"a": "completed"}) == ["cancelled"]


def _in_trouble(fake_redis, run_id: str, agent_id: str = "a") -> Callable[[], bool]:
    return lambda: _agents(fake_redis, run_id)[agent_id].status == "trouble"


@pytest.mark.parametrize(
    ("how", "message"),
    [
        ("ended", "Claude's reply ended before it was complete."),
        ("empty", "Claude's reply ended before it was complete."),
        ("dropped", "Connection to Claude dropped before the reply finished."),
    ],
)
def test_a_recoverable_failure_puts_the_agent_in_trouble(fake_redis, claude, start, project_root, how, message) -> None:
    """Story 3.7: the agent waits for a decision; its dependent waits too."""
    claude.broken = {"a": how}
    run_id = start(agent("a", parent_id=None), agent("b", depends_on=["a"]))
    _until(_in_trouble(fake_redis, run_id))

    agents = _agents(fake_redis, run_id)
    assert (agents["a"].trouble_reason, agents["a"].result, agents["a"].error) == (message, None, None)
    assert agents["b"].status is None
    assert get_run(fake_redis, run_id).status == "executing"
    assert claude.called == ["a"]


def test_an_error_from_claude_still_fails_the_agent(fake_redis, claude, start, project_root) -> None:
    claude.broken = {"a": "overloaded"}
    run_id = start(agent("a", parent_id=None), agent("b", depends_on=["a"]))
    _until(_finished(fake_redis, run_id))

    agents = _agents(fake_redis, run_id)
    assert (agents["a"].status, agents["a"].error, agents["a"].result) == ("failed", "Claude returned an error: Overloaded", None)
    assert agents["b"].status == "cancelled"


def test_a_call_that_takes_too_long_puts_the_agent_in_trouble(fake_redis, claude, start, project_root, monkeypatch) -> None:
    monkeypatch.setattr(agent_call, "REQUEST_TIMEOUT_SECONDS", 0.2)
    claude.held = {"a"}
    run_id = start(agent("a", parent_id=None))
    _until(_in_trouble(fake_redis, run_id))

    view = _agents(fake_redis, run_id)["a"]
    assert view.trouble_reason.startswith("Claude did not finish one reply within")
    assert view.input_tokens == 500
    assert view.output_tokens >= len(PARTIAL.strip()) // 4
    assert view.tokens_estimated is True
    _until(lambda: claude.disconnected == ["a"], seconds=1)


def test_a_restart_before_the_final_write_keeps_a_stopped_run_cancelled(fake_redis, project_root) -> None:
    mirror = Mirror(fake_redis)
    mirror.provision_run("r", "p", blueprint([agent("a", parent_id=None)]), "m")
    mirror.write_node("r", "a", status="cancelled", error="Stopped by you")

    recover_interrupted_runs(fake_redis)

    run = get_run(fake_redis, "r")
    assert (run.status, run.error) == ("cancelled", None)
    assert run.finished_at is not None


def test_a_reply_cut_off_at_the_limit_is_trouble_with_its_tokens(fake_redis, claude, start, project_root) -> None:
    claude.broken = {"a": "cut off"}
    run_id = start(agent("a", parent_id=None))
    _until(_in_trouble(fake_redis, run_id))

    view = _agents(fake_redis, run_id)["a"]
    assert view.result is None
    assert view.trouble_reason == f"The reply was cut off at the token limit ({agent_call.MAX_TOKENS} tokens)."
    assert (view.input_tokens, view.output_tokens, view.tokens_estimated) == (500, 900, False)


@pytest.mark.parametrize(("how", "status"), [("dropped", "trouble"), ("overloaded", "failed"), ("ended", "trouble")])
def test_a_broken_reply_shows_the_tokens_known_so_far(fake_redis, claude, start, project_root, how, status) -> None:
    claude.broken = {"a": how}
    run_id = start(agent("a", parent_id=None))
    _until(lambda: _agents(fake_redis, run_id)["a"].status == status)

    view = _agents(fake_redis, run_id)["a"]
    assert (view.input_tokens, view.tokens_estimated) == (500, True)


def test_a_model_with_a_lower_limit_uses_its_own(fake_redis, claude, start, project_root) -> None:
    claude.token_limit = 32000
    run_id = start(agent("a", parent_id=None))
    _until(_finished(fake_redis, run_id))

    assert _agents(fake_redis, run_id)["a"].status == "completed"
    assert claude.max_tokens == [agent_call.MAX_TOKENS, 32000]


def _path_agent(agent_id: str, project_root, **options):
    nodes = [node("n1", neighbors=["n2"]), node("n2", neighbors=["n1", "n3"]), node("n3", neighbors=["n2"])]
    return agent(agent_id, nodes=nodes, **options)


def test_reported_nodes_reach_the_mirror_while_the_reply_streams(fake_redis, claude, start, project_root) -> None:
    """Story 3.4, over real SSE deltas: a marker split across deltas is
    recorded once, before the reply ends, and never kept in the result."""
    claude.held = {"a"}
    claude.partial = ["@@node: n1\nRead it.\n@@no", "de: n2\n"]
    run_id = start(_path_agent("a", project_root, parent_id=None))

    _until(lambda: _agents(fake_redis, run_id)["a"].current_node == "n2", seconds=1)
    live = _agents(fake_redis, run_id)["a"]
    assert (live.status, [e.node_id for e in live.entered_nodes]) == ("executing", ["n1", "n2"])

    claude.release.set()
    _until(_finished(fake_redis, run_id))
    done = _agents(fake_redis, run_id)["a"]
    assert (done.status, done.result, done.current_node) == ("completed", "Read it.\na done", None)
    assert [e.node_id for e in done.entered_nodes] == ["n1", "n2"]


def test_a_stopped_agent_keeps_where_it_stopped(fake_redis, claude, start, project_root) -> None:
    claude.held = {"a"}
    claude.partial = ["@@node: n1\n", "@@node: n3\nhalf"]
    run_id = start(_path_agent("a", project_root, parent_id=None))
    _until(lambda: _agents(fake_redis, run_id)["a"].current_node == "n3")

    stop_agent(fake_redis, run_id, "a")
    _until(_finished(fake_redis, run_id))

    a = _agents(fake_redis, run_id)["a"]
    assert (a.status, a.current_node, [e.node_id for e in a.entered_nodes]) == ("cancelled", "n3", ["n1", "n3"])
    assert a.result is None
