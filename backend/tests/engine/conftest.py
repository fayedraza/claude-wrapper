"""Fixtures for Engine tests: a fake Anthropic client whose `messages.create`
behaves per agent, and blueprint builders. Redis is the shared `fake_redis`
(tests/conftest.py); the checkpointer is LangGraph's in-memory saver."""

from __future__ import annotations

import copy
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest

from brain.claude_model import DEFAULT_MODEL
from brain.meta_planner.estimate import estimate_plan
from brain.meta_planner.flight_path import select_flight_path
from brain.meta_planner.models import AgentSpec, DagBlueprint, Node

_AGENT_ID = re.compile(r"Your agent id: (\S+)")


def agent_id_of(kwargs: dict) -> str:
    return _AGENT_ID.search(kwargs["messages"][0]["content"]).group(1)


@dataclass
class ToolReply:
    """A behavior's reply that uses tools (Story 4.1b): `uses` are
    `(id, name, input)`; it may also write `text` first."""

    uses: list[tuple[str, str, dict]] = field(default_factory=list)
    text: str = ""
    stop_reason: str = "tool_use"


class FakeAgentClient:
    """`messages.create(**kwargs)` records kwargs, then runs the behavior
    registered for the calling agent: return a string (the reply text), a
    list of strings (the reply streamed in those pieces), or raise. A push
    (Story 3.7) is another call, with more messages.
    Unregistered agents reply "<id> done"."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.behaviors: dict[str, Callable[[dict], str]] = {}
        self._lock = threading.Lock()
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        # The agent appends to its messages across tool rounds (Story 4.1b):
        # record each call's own copy.
        kwargs = {**kwargs, "messages": copy.deepcopy(kwargs["messages"])}
        with self._lock:
            self.calls.append(kwargs)
        agent_id = agent_id_of(kwargs)
        behavior = self.behaviors.get(agent_id, lambda _kw: f"{agent_id} done")
        reply = behavior(kwargs)
        if isinstance(reply, ToolReply):
            pieces = [reply.text] if reply.text else []
            content = [SimpleNamespace(type="text", text=reply.text)] if reply.text else []
            content += [SimpleNamespace(type="tool_use", id=i, name=n, input=v) for i, n, v in reply.uses]
            return SimpleNamespace(
                content=content,
                usage=SimpleNamespace(input_tokens=11, output_tokens=7),
                stop_reason=reply.stop_reason,
                pieces=pieces,
            )
        pieces = [reply] if isinstance(reply, str) else list(reply)
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text="".join(pieces))],
            usage=SimpleNamespace(input_tokens=11, output_tokens=7),
            stop_reason="end_turn",
            pieces=pieces,
        )

    def calls_for(self, agent_id: str) -> list[dict]:
        return [c for c in self.calls if agent_id_of(c) == agent_id]


class _FakeStream:
    """The parts of the SDK's async message stream the Engine uses, backed
    by a fake's blocking `messages.create`."""

    def __init__(self, create: Callable, kwargs: dict) -> None:
        self._create, self._kwargs = create, kwargs
        self._message = None
        self._sent: list[str] = []

    @property
    def current_message_snapshot(self):
        """The reply so far, as when a stream is left early."""
        message = self._final()
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text="".join(self._sent))], usage=message.usage, stop_reason=None
        )

    async def __aenter__(self) -> "_FakeStream":
        return self

    async def __aexit__(self, *exc) -> None: ...

    def _final(self):
        if self._message is None:
            self._message = self._create(**self._kwargs)
        return self._message

    async def __aiter__(self):
        message = self._final()
        yield SimpleNamespace(type="message_start", message=SimpleNamespace(usage=message.usage))
        pieces = getattr(message, "pieces", None)
        if pieces is None:
            pieces = [block.text for block in message.content]
        for piece in pieces:
            self._sent.append(piece)
            yield SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(type="text_delta", text=piece))
        yield SimpleNamespace(type="content_block_stop")

    async def get_final_message(self):
        return self._final()


class _AsyncFake:
    def __init__(self, client) -> None:
        self.messages = SimpleNamespace(stream=lambda **kwargs: _FakeStream(client.messages.create, kwargs))

    async def __aenter__(self) -> "_AsyncFake":
        return self

    async def __aexit__(self, *exc) -> None: ...


def agent_client_factory(client) -> Callable:
    """A fake client in the form agents use: a factory of async clients."""
    return lambda: _AsyncFake(client)


def wait_until(condition: Callable[[], bool], seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting")
        time.sleep(0.01)


@pytest.fixture(autouse=True)
def _wake_waiting_agents():
    """An agent left in trouble (Story 3.7) waits for good: stop every run
    still registered, so no thread outlives its test."""
    yield
    from engine import stop as stop_module
    from engine.runs import _run_threads

    with stop_module._controls_lock:
        controls = list(stop_module._controls.values())
    for control in controls:
        for signal in control._signals.values():
            signal.stop()
    for thread in list(_run_threads):
        thread.join(5)


@pytest.fixture
def fake_agent_client() -> FakeAgentClient:
    return FakeAgentClient()


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / ".claude").mkdir(parents=True)
    return root


@pytest.fixture
def claude_dir(project_root: Path) -> Path:
    # Gateway tests override get_claude_dir with this; paths resolved
    # lazily (a plan's or a saved run's project) read the chosen project.
    from tests.conftest import choose_project

    choose_project(project_root)
    return project_root / ".claude"


def node(node_id: str, **overrides) -> Node:
    fields = {"node_id": node_id, "topic": node_id, "source": "claude_context", "required": True}
    fields.update(overrides)
    return Node(**fields)


def agent(node_id: str, *, depends_on=(), nodes=(), parent_id: str | None = "main") -> AgentSpec:
    """An agent with its flight path; `blueprint` estimates it."""
    return select_flight_path(
        AgentSpec(
            node_id=node_id,
            parent_id=parent_id,
            responsibility=f"{node_id} work",
            depends_on=list(depends_on),
            nodes=list(nodes),
        )
    )


def blueprint(agents: list[AgentSpec], project_root: Path | None = None) -> DagBlueprint:
    """A plan estimated like `decompose_task` estimates one."""
    return estimate_plan(
        DagBlueprint(intent="add OAuth2 login", agents=agents), project_root or Path("/nonexistent"), DEFAULT_MODEL
    )
