"""Story 4.1a: the decompose endpoint and MCP discovery -- a blank intent
starts nothing, and a discovery failure means planning without servers."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import gateway.main as gateway
from brain.meta_planner.models import AgentSpec, DagBlueprint
from dynamic_tools.scrub import register
from gateway.main import app, get_anthropic_client, get_claude_dir
from tests.brain.meta_planner.conftest import FakeAnthropicClient
from tests.conftest import choose_project

SENTINEL = "sentinel-gw-31f0aa"


@pytest.fixture
def api(project: Path):
    choose_project(project)
    client = FakeAnthropicClient(
        output=DagBlueprint(
            intent="x",
            agents=[AgentSpec(node_id="main", parent_id=None, responsibility="x", task_type="research")],
        )
    )
    app.dependency_overrides[get_claude_dir] = lambda: project / ".claude"
    app.dependency_overrides[get_anthropic_client] = lambda: client
    try:
        yield TestClient(app), client
    finally:
        app.dependency_overrides.pop(get_claude_dir, None)
        app.dependency_overrides.pop(get_anthropic_client, None)


def test_a_blank_intent_starts_no_server(api, monkeypatch) -> None:
    started: list[Path] = []
    monkeypatch.setattr(gateway, "discover_servers", lambda root: started.append(root) or [])
    test_client, client = api

    response = test_client.post("/api/meta-planner/decompose", json={"intent": "   "})

    assert response.status_code == 400
    assert started == []
    assert client.messages.calls == []


@pytest.mark.parametrize("error", [RuntimeError, lambda m: BaseExceptionGroup("g", [ValueError(m)])])
def test_a_discovery_failure_plans_without_servers(api, monkeypatch, caplog, error) -> None:
    register("test-gateway", [SENTINEL])

    def _broken(root):
        raise error(f"exploded with {SENTINEL}")

    monkeypatch.setattr(gateway, "discover_servers", _broken)
    caplog.set_level(logging.WARNING)
    test_client, client = api

    response = test_client.post("/api/meta-planner/decompose", json={"intent": "x"})

    assert response.status_code == 200, response.text
    assert "propose no mcp nodes" in client.messages.calls[0]["messages"][0]["content"]
    assert "Planning without MCP servers" in caplog.text
    assert SENTINEL not in caplog.text
