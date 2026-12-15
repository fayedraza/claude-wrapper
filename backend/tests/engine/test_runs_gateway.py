"""Story 3.1b: gateway surface for plans and runs -- decompose returns a
stored `plan_id`, `POST /api/runs`, `GET /api/runs/{run_id}`, error mapping,
and the configured model reaching every Claude call."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

from brain.meta_planner.models import AgentSpec, DagBlueprint
from engine.plan_store import load_plan, save_plan
from gateway.main import app, get_agent_client, get_anthropic_client, get_checkpointer, get_claude_dir, get_run_launcher

from .conftest import agent, agent_client_factory, blueprint


class _ParseAndCreateClient:
    """Fake client for both `messages.parse` (planner, settings router) and
    `messages.create` (agents), recording every call's kwargs."""

    def __init__(self, fake_agent_client, parsed) -> None:
        self.calls: list[dict] = []
        outer = self

        class _Messages:
            def parse(self, **kwargs):
                outer.calls.append(kwargs)
                return type("R", (), {"parsed_output": parsed(kwargs)})()

            def create(self, **kwargs):
                outer.calls.append(kwargs)
                return fake_agent_client.messages.create(**kwargs)

        self.messages = _Messages()


@pytest.fixture
def api(claude_dir: Path):
    app.dependency_overrides[get_claude_dir] = lambda: claude_dir
    app.dependency_overrides[get_checkpointer] = lambda: InMemorySaver()
    app.dependency_overrides[get_run_launcher] = lambda: (lambda task: task())
    try:
        yield TestClient(app)
    finally:
        for dep in (get_claude_dir, get_checkpointer, get_run_launcher, get_anthropic_client, get_agent_client):
            app.dependency_overrides.pop(dep, None)


def _use_client(client) -> None:
    app.dependency_overrides[get_anthropic_client] = lambda: client
    app.dependency_overrides[get_agent_client] = lambda: agent_client_factory(client)


def _planner_output(kwargs) -> DagBlueprint:
    return DagBlueprint(
        intent="add OAuth2 login",
        agents=[
            AgentSpec(node_id="main", parent_id=None, responsibility="Coordinate"),
            AgentSpec(node_id="worker", parent_id="main", responsibility="Do it", depends_on=["main"]),
        ],
    )


def test_decompose_stores_plan_and_returns_plan_id(api, fake_redis, fake_agent_client) -> None:
    _use_client(_ParseAndCreateClient(fake_agent_client, _planner_output))

    response = api.post("/api/meta-planner/decompose", json={"intent": "add OAuth2 login"})

    assert response.status_code == 200
    body = response.json()
    stored = load_plan(fake_redis, body["plan_id"])
    assert stored.model_dump() == {k: v for k, v in body.items() if k != "plan_id"}


def test_decompose_with_redis_down_is_503(api, fake_redis, fake_agent_client) -> None:
    client = _ParseAndCreateClient(fake_agent_client, _planner_output)
    _use_client(client)
    fake_redis.down = True

    response = api.post("/api/meta-planner/decompose", json={"intent": "add OAuth2 login"})

    assert response.status_code == 503
    body = response.json()
    assert body["error_code"] == "runs.store_unavailable"
    assert "Redis" in body["message"]
    # Redis is checked first, so no tokens were spent.
    assert client.calls == []


def test_start_run_with_redis_down_is_503(api, fake_redis) -> None:
    fake_redis.down = True

    response = api.post("/api/runs", json={"plan_id": "abc", "decisions": []})

    assert response.status_code == 503
    assert response.json()["error_code"] == "runs.store_unavailable"


def test_unknown_run_is_404(api) -> None:
    response = api.get("/api/runs/nope")

    assert response.status_code == 404
    assert response.json()["error_code"] == "runs.not_found"


def test_run_end_to_end_reports_statuses(api, fake_redis, fake_agent_client, project_root) -> None:
    _use_client(fake_agent_client)
    bp = blueprint(
        [
            agent("main", project_root, parent_id=None),
            agent("worker", project_root, depends_on=["main"]),
        ]
    )
    plan_id = save_plan(fake_redis, bp)

    run_id = api.post("/api/runs", json={"plan_id": plan_id, "decisions": []}).json()["run_id"]
    run = api.get(f"/api/runs/{run_id}").json()

    assert run["status"] == "completed"
    assert run["model"] == "claude-opus-5-5"
    assert [(a["agent_id"], a["status"], a["result"]) for a in run["agents"]] == [
        ("main", "completed", "main done"),
        ("worker", "completed", "worker done"),
    ]
    assert run["agents"][1]["depends_on"] == ["main"]


def test_configured_model_reaches_every_claude_call(
    api, fake_redis, fake_agent_client, claude_dir: Path, project_root: Path
) -> None:
    (claude_dir / "settings.local.json").write_text(json.dumps({"model": "sonnet[1m]"}), encoding="utf-8")

    def parsed(kwargs):
        if "Developer intent" in kwargs["messages"][0]["content"]:
            return _planner_output(kwargs)
        from brain.settings_router.models import SettingsRouterOutput

        return SettingsRouterOutput(user_summary="nothing to do")

    client = _ParseAndCreateClient(fake_agent_client, parsed)
    _use_client(client)

    plan = api.post("/api/meta-planner/decompose", json={"intent": "add OAuth2 login"}).json()
    api.post("/api/settings/propose", json={"request": "allow npm test"})
    run_id = api.post("/api/runs", json={"plan_id": plan["plan_id"], "decisions": []}).json()["run_id"]
    run = api.get(f"/api/runs/{run_id}").json()

    assert len(client.calls) == 4  # planner, settings router, two agents
    assert {c["model"] for c in client.calls} == {"claude-sonnet-5-5"}
    assert run["model"] == "claude-sonnet-5-5"


# --- review follow-ups ------------------------------------------------------


def _not_found(message: str):
    import httpx
    from anthropic import NotFoundError

    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return NotFoundError(message, response=httpx.Response(404, request=request), body=None)


def test_real_checkpointer_setup_failure_is_503_and_not_cached(claude_dir, fake_redis, project_root, monkeypatch) -> None:
    import gateway.main as gateway_main
    import langgraph.checkpoint.redis as checkpoint_redis

    calls = {"setup": 0}

    class FailingSaver:
        # Stands in for RedisSaver whether or not a real Redis is running.
        def __init__(self, *args, **kwargs) -> None:
            pass

        def setup(self) -> None:
            calls["setup"] += 1
            raise ConnectionError("Error 61 connecting to localhost:6379. Connection refused.")

    monkeypatch.setattr(checkpoint_redis, "RedisSaver", FailingSaver)
    monkeypatch.setattr(gateway_main, "_checkpointer", None)
    app.dependency_overrides[get_claude_dir] = lambda: claude_dir
    try:
        api = TestClient(app)
        plan_id = save_plan(fake_redis, blueprint([agent("main", project_root, parent_id=None)]))
        responses = [api.post("/api/runs", json={"plan_id": plan_id, "decisions": []}) for _ in range(2)]
    finally:
        app.dependency_overrides.pop(get_claude_dir, None)

    for response in responses:
        assert response.status_code == 503
        assert response.json()["error_code"] == "runs.store_unavailable"
    assert calls["setup"] == 2
    assert gateway_main._checkpointer is None


def test_duplicate_post_returns_same_run_id(api, fake_redis, fake_agent_client, project_root) -> None:
    _use_client(fake_agent_client)
    plan_id = save_plan(fake_redis, blueprint([agent("main", project_root, parent_id=None)]))

    first = api.post("/api/runs", json={"plan_id": plan_id, "decisions": []}).json()["run_id"]
    second = api.post("/api/runs", json={"plan_id": plan_id, "decisions": []}).json()["run_id"]

    assert first == second
    assert len(fake_agent_client.calls) == 1


def test_corrupt_run_is_enveloped_500(api, fake_redis) -> None:
    fake_redis.hashes["run:bad"] = {"agents": "{nope", "status": "executing"}

    response = api.get("/api/runs/bad")

    assert response.status_code == 500
    assert response.json()["error_code"] == "runs.corrupt"


def test_planner_model_rejection_names_model_and_source(api, claude_dir: Path, fake_agent_client) -> None:
    (claude_dir / "settings.json").write_text(json.dumps({"model": "claude-nope"}), encoding="utf-8")

    def parsed(kwargs):
        raise _not_found("model: claude-nope")

    _use_client(_ParseAndCreateClient(fake_agent_client, parsed))

    response = api.post("/api/meta-planner/decompose", json={"intent": "x"})

    assert response.status_code == 502
    body = response.json()
    assert body["error_code"] == "meta_planner.llm_error"
    assert "claude-nope" in body["message"] and str(claude_dir / "settings.json") in body["message"]


def test_settings_model_rejection_names_model_and_source(api, fake_agent_client, monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-nope")

    def parsed(kwargs):
        raise _not_found("model: claude-nope")

    _use_client(_ParseAndCreateClient(fake_agent_client, parsed))

    response = api.post("/api/settings/propose", json={"request": "allow npm test"})

    assert response.status_code == 502
    message = response.json()["message"]
    assert "claude-nope" in message and "ANTHROPIC_MODEL" in message
