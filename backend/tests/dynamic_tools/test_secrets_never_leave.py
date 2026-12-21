"""Story 4.1a acceptance: a configured server with a real stdio process and
a token in its config is planned with and shown in Pre-Flight, and the token
never reaches Claude, the API's responses, the stored plan, or the logs."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from brain.meta_planner.models import AgentSpec, DagBlueprint, Node
from gateway.main import app, get_anthropic_client, get_claude_dir
from tests.brain.meta_planner.conftest import FakeAnthropicClient
from tests.conftest import choose_project
from tests.dynamic_tools.conftest import write_json

SENTINEL = "sentinel-secret-4c1b8e2d"


def _node(node_id: str, **fields) -> Node:
    return Node(node_id=node_id, topic=node_id, required=True, **{"source": "claude_context", **fields})


@pytest.fixture
def planned(project: Path, home: Path, stdio_entry, monkeypatch, caplog):
    monkeypatch.setenv("WRAPPER_TEST_TOKEN", SENTINEL)
    write_json(
        project / ".mcp.json",
        {"mcpServers": {"github": stdio_entry(env={"DEMO_TOKEN": "${WRAPPER_TEST_TOKEN}", "RAW": SENTINEL})}},
    )
    write_json(project / ".claude" / "settings.json", {"enabledMcpjsonServers": ["github"]})
    # A local server that fails, with the token in its command and headers.
    write_json(
        home / ".claude.json",
        {
            "projects": {
                str(project): {
                    "mcpServers": {
                        "broken": {"command": f"/nonexistent/{SENTINEL}/bin", "env": {"AUTH": f"Bearer {SENTINEL}"}}
                    }
                }
            }
        },
    )
    (project / "app.py").write_text("print(1)", encoding="utf-8")
    choose_project(project)
    client = FakeAnthropicClient(
        output=DagBlueprint(
            intent="triage issues",
            agents=[
                AgentSpec(
                    node_id="main",
                    parent_id=None,
                    responsibility="Triage the issues",
                    task_type="research",
                    nodes=[
                        _node("ctx", neighbors=["gh", "weather"]),
                        _node("gh", source="mcp", source_ref="github"),
                        _node("weather", source="mcp", source_ref="weather_api"),
                    ],
                )
            ],
        )
    )
    app.dependency_overrides[get_claude_dir] = lambda: project / ".claude"
    app.dependency_overrides[get_anthropic_client] = lambda: client
    caplog.set_level(logging.DEBUG)
    try:
        api = TestClient(app)
        plan = api.post("/api/meta-planner/decompose", json={"intent": "triage issues"})
        checklist = api.post("/api/preflight/checklist", json={"plan_id": plan.json()["plan_id"]})
        yield client, plan, checklist
    finally:
        app.dependency_overrides.pop(get_claude_dir, None)
        app.dependency_overrides.pop(get_anthropic_client, None)


def test_planning_uses_the_real_server_and_drops_the_invented_one(planned) -> None:
    _, plan, checklist = planned

    assert plan.status_code == 200, plan.text
    nodes = {n["node_id"]: n for n in plan.json()["agents"][0]["nodes"]}
    assert set(nodes) == {"ctx", "gh"}
    assert nodes["ctx"]["neighbors"] == ["gh"]
    assert nodes["gh"]["mcp_server"]["name"] == "github"
    assert nodes["gh"]["mcp_server"]["scope"] == "project"

    assert checklist.status_code == 200, checklist.text
    [item] = checklist.json()["agents"][0]["items"]
    assert item["target"] == "github"
    assert item["source_label"] == "existing: your server"
    assert item["scope"] == "project"
    assert item["uses_credentials"] is True
    flags = {t["name"]: t["can_make_changes"] for t in item["tools"]}
    assert flags == {"search_issues": False, "create_issue": True}
    [other] = checklist.json()["other_servers"]
    assert (other["name"], other["scope"], other["status"]) == ("broken", "local", "failed")
    assert other["reason"].startswith("Couldn't start: ")


def test_the_token_never_leaves(planned, fake_redis, caplog, pid_file: Path) -> None:
    client, plan, checklist = planned

    # The server really got the token...
    assert pid_file.read_text().split()[1] == SENTINEL
    # ...but nothing else did.
    assert SENTINEL not in repr(client.messages.calls)
    assert SENTINEL not in plan.text
    assert SENTINEL not in checklist.text
    stored = repr(fake_redis.strings) + repr(fake_redis.hashes)
    assert "github" in stored
    assert SENTINEL not in stored
    assert SENTINEL not in caplog.text
