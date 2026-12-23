"""Story 4.5: the run treats a custom server exactly as it treats any other
MCP server, through one parametrized path for every row kind -- your
server, one found online, an official one from the built-in list, and a
custom one built with FastMCP:

- rejected: the agent is offered none of its tools and nothing starts;
- approved: its tools are offered and it starts as a local process;
- approved but blocked by the organisation's policy: it never starts;
- Stop & Undo mid-call: its process is stopped.

Every server is a local stdio process (the found and official ones are a
local FastMCP stand-in for their package; the custom one is the real
template calling a fake API on 127.0.0.1). No network, no npx."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from dynamic_tools import processes, registry, runtime
from dynamic_tools.custom import build
from dynamic_tools.models import InstallSpec, ServerSummary, ServerTool
from engine.stop import stop_run
from tests.brain.meta_planner.test_same_gate import KINDS, server_of

from ..dynamic_tools.test_custom_template import FakeApi, spec_for
from .conftest import ToolReply, agent, blueprint, node, wait_until
from .test_found_servers import launch, scripted, view
from .tool_servers import ALL_TOOLS, DemoServer

PLAN = "abcdef0123456789"


@pytest.mark.parametrize("kind", KINDS)
def test_a_rejected_server_is_never_offered_or_started(kind, fake_redis, fake_agent_client, project_root) -> None:
    server = server_of(kind)
    scripted(fake_agent_client, ["Done without it."])
    plan = blueprint([agent("a", parent_id=None, nodes=[node("srv", source="mcp", source_ref=server.name, mcp_server=server)])])

    run_id = launch(fake_redis, fake_agent_client, project_root, plan, approve=False)

    wait_until(lambda: view(fake_redis, run_id).status == "completed", 15)
    a = view(fake_redis, run_id)
    assert a.result == "Done without it."
    assert all("tools" not in call for call in fake_agent_client.calls)
    assert a.setup is None and a.unavailable_servers == [] and a.tool_calls == []
    assert processes._read() == []


# --- approved: a real local process for every kind -------------------------------------


class Kind:
    """One row kind, runnable: its server record, and how to make it hang."""

    def __init__(self, kind: str, tmp_path: Path, project_root: Path, monkeypatch, api: FakeApi) -> None:
        self.kind = kind
        self.demo = DemoServer(tmp_path / "demo")
        self.api = api
        if kind == "existing":
            self.demo.configure(project_root)
            self.server = ServerSummary(
                name="demo", scope="local", tools=[ServerTool(name=t) for t in ALL_TOOLS], uses_credentials=True
            )
        elif kind in ("found", "official"):
            # The package's command is replaced by the local stand-in.
            monkeypatch.setenv(
                registry.TEST_COMMAND_ENV, json.dumps([sys.executable, str(self.demo.script), str(self.demo.log)])
            )
            name = "com.example/mcp"
            install = InstallSpec(
                registry_name=name, version="1.0.0", package_type="npm", identifier="example-mcp", package_version="1.0.0"
            )
            fields = {"listed": True, "auth": "none", "service_title": "Example"} if kind == "official" else {}
            self.server = ServerSummary(
                name=name, scope="run", origin="registry", install=install, official="example.com", recommended=True, **fields
            )
        else:
            request = build.CustomRequest("evernote", "Evernote", "notes")
            self.server = build.summary_of(request, spec_for(api, {"kind": "none"}), PLAN, "custom-evernote")
        self.prefix = runtime.tool_prefix(self.server.name)

    def slow_call(self) -> tuple[str, dict]:
        return (f"{self.prefix}slow", {} if self.kind == "custom" else {"seconds": 60})

    def calling_slow(self) -> bool:
        if self.kind == "custom":
            return any(r["target"] == "/v1/slow" for r in self.api.requests)
        return "slow 60.0" in self.demo.calls()

    def plan(self):
        return blueprint(
            [agent("a", parent_id=None, nodes=[node("srv", source="mcp", source_ref=self.server.name, mcp_server=self.server)])]
        )


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv(registry.TEST_LOCAL_URLS_ENV, "1")
    fake = FakeApi()
    try:
        yield fake
    finally:
        fake.close()


@pytest.fixture
def make_kind(tmp_path, project_root, monkeypatch, api):
    return lambda kind: Kind(kind, tmp_path, project_root, monkeypatch, api)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@pytest.mark.parametrize("kind", KINDS)
def test_an_approved_server_is_started_and_its_tools_offered(kind, fake_redis, fake_agent_client, project_root, make_kind) -> None:
    k = make_kind(kind)
    scripted(fake_agent_client, ["Done with it."])

    run_id = launch(fake_redis, fake_agent_client, project_root, k.plan())

    wait_until(lambda: view(fake_redis, run_id).status == "completed", 30)
    offered = [t["name"] for t in fake_agent_client.calls[0].get("tools", [])]
    assert f"{k.prefix}slow" in offered
    assert all(name.startswith(k.prefix) for name in offered)
    assert view(fake_redis, run_id).unavailable_servers == []
    wait_until(lambda: processes._read() == [], 15)


@pytest.mark.parametrize("kind", KINDS)
def test_an_approved_server_the_policy_blocks_never_starts(kind, fake_redis, fake_agent_client, project_root, make_kind) -> None:
    import brain.claude_model as claude_model

    k = make_kind(kind)
    (claude_model.default_managed_dir() / "managed-settings.json").write_text(
        json.dumps({"deniedMcpServers": [{"serverName": k.server.name}]})
    )
    scripted(fake_agent_client, ["Done without it."])

    run_id = launch(fake_redis, fake_agent_client, project_root, k.plan())

    wait_until(lambda: view(fake_redis, run_id).status == "completed", 30)
    a = view(fake_redis, run_id)
    assert all("tools" not in call for call in fake_agent_client.calls)
    assert [u.server for u in a.unavailable_servers] == [k.server.name]
    assert k.demo.pids() == [] and k.api.requests == [] and processes._read() == []


@pytest.mark.parametrize("kind", KINDS)
def test_stop_and_undo_mid_call_stops_its_process(kind, fake_redis, fake_agent_client, project_root, make_kind) -> None:
    k = make_kind(kind)
    scripted(fake_agent_client, [ToolReply([("t1", *k.slow_call())]), "Never."])
    run_id = launch(fake_redis, fake_agent_client, project_root, k.plan())

    wait_until(k.calling_slow, 30)
    wait_until(lambda: bool(processes._read()), 10)
    pids = [entry["pid"] for entry in processes._read()]

    stop_run(fake_redis, run_id)

    wait_until(lambda: processes._read() == [], 20)
    wait_until(lambda: not any(alive(pid) for pid in pids), 10)
    assert view(fake_redis, run_id).status == "cancelled"
