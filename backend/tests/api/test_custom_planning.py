"""Story 4.4 through the gateway, with the real builder: planning asks a
faked Claude for the tool spec (only the sanitised words), writes the
server under the temp HOME for this plan, starts the fixed template with
the backend's Python and lists it (no call to the service), and Pre-Flight
offers it unticked, with "View spec". No company endpoint is reached."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from brain.meta_planner.models import Node, PlannerOutput
from dynamic_tools.custom import build
from dynamic_tools.registry import SearchResult
from dynamic_tools.custom.spec import CustomSpec
from gateway.main import app, get_anthropic_client, get_claude_dir, get_custom_builder, get_registry_search
from projects import app_settings
from tests.brain.meta_planner.test_decompose_found import plan
from tests.dynamic_tools.test_custom_spec import good

INTENT = "save the meeting notes from Bob's secret-project to Evernote"


class _Parsed:
    def __init__(self, output) -> None:
        self.parsed_output = output


class Claude:
    """Planner replies in turn, and spec replies for the spec calls."""

    def __init__(self, planner: list[PlannerOutput], specs: list) -> None:
        self.planner, self.specs = list(planner), list(specs)
        self.planner_calls: list[dict] = []
        self.spec_calls: list[dict] = []
        self.messages = self

    def parse(self, **kwargs):
        if kwargs["output_format"] is CustomSpec:
            self.spec_calls.append(kwargs)
            reply = self.specs[min(len(self.spec_calls), len(self.specs)) - 1]
            if isinstance(reply, Exception):
                raise reply
            return _Parsed(CustomSpec.model_validate(reply))
        self.planner_calls.append(kwargs)
        reply = self.planner[min(len(self.planner_calls), len(self.planner)) - 1]
        if isinstance(reply, Exception):
            raise reply
        return _Parsed(reply)


@pytest.fixture
def api(tmp_path: Path):
    from tests.conftest import choose_project

    root = tmp_path / "proj"
    (root / ".claude").mkdir(parents=True)
    choose_project(root)
    app.dependency_overrides[get_claude_dir] = lambda: root / ".claude"
    app.dependency_overrides[get_registry_search] = lambda: (lambda words: SearchResult(answered=list(words)))
    try:
        yield TestClient(app)
    finally:
        for dep in (get_claude_dir, get_anthropic_client, get_registry_search, get_custom_builder):
            app.dependency_overrides.pop(dep, None)


def use(claude: Claude) -> Claude:
    app.dependency_overrides[get_anthropic_client] = lambda: claude
    return claude


def evernote_plan() -> list[PlannerOutput]:
    capability = {
        "need": "notes",
        "named_service": "evernote",
        "candidates": [{"service": "evernote", "reason": "it holds notes"}],
        "tools_needed": ["create note"],
        "falls_short": None,
    }
    second = plan(Node(node_id="notes", topic="notes", source="mcp", source_ref="custom-evernote", required=True, reason="Saves notes."))
    return [plan(capabilities=[capability]), second]


def test_planning_builds_it_and_pre_flight_offers_it_unticked(api: TestClient) -> None:
    claude = use(Claude(evernote_plan(), [good()]))

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    assert planned.status_code == 200, planned.text
    plan_id = planned.json()["plan_id"]
    # The spec call is given only the words.
    (spec_call,) = claude.spec_calls
    sent = repr(spec_call["messages"])
    assert spec_call["messages"][0]["content"] == "Service: evernote\nNeed: notes\nTools the task needs: create note"
    for word in ("Bob", "secret", "meeting", "project"):
        assert word not in sent
    # Its files are under the temp HOME for this plan, never the project.
    folder = Path.home() / ".claude-wrapper" / "servers" / plan_id / "custom-evernote"
    assert (folder / "spec.json").exists() and (folder / "server.py").exists()
    node = planned.json()["agents"][0]["nodes"][0]
    assert node["mcp_server"]["origin"] == "custom" and node["mcp_server"]["custom_plan"] == plan_id

    checklist = api.post("/api/preflight/checklist", json={"plan_id": plan_id}).json()
    (item,) = checklist["agents"][0]["items"]
    assert (item["source_label"], item["source_detail"]) == ("custom: built with FastMCP", "calls api.evernote.com")
    assert item["custom_server"] and item["pre_approved"] is False
    assert [t["name"] for t in item["tools"]] == ["get_note", "create_note"]
    assert checklist["custom_servers"] == []

    shown = api.post("/api/preflight/custom-spec", json={"plan_id": plan_id, "agent_id": "main", "node_id": "notes"})
    assert shown.status_code == 200
    assert shown.json()["spec"] == (folder / "spec.json").read_text()
    assert shown.json()["host"] == "api.evernote.com"


def test_view_spec_is_only_for_a_custom_server(api: TestClient) -> None:
    use(Claude(evernote_plan(), [good()]))
    plan_id = api.post("/api/meta-planner/decompose", json={"intent": INTENT}).json()["plan_id"]

    response = api.post("/api/preflight/custom-spec", json={"plan_id": plan_id, "agent_id": "main", "node_id": "nope"})

    assert response.status_code == 400


def test_an_invalid_spec_twice_leaves_the_placeholder_with_why(api: TestClient) -> None:
    bad = good(base_url="http://api.evernote.com")
    claude = use(Claude(evernote_plan()[:1], [bad, bad]))

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT}).json()

    assert len(claude.spec_calls) == 2 and len(claude.planner_calls) == 1
    (placeholder,) = api.post("/api/preflight/checklist", json={"plan_id": planned["plan_id"]}).json()["custom_servers"]
    assert placeholder["note"] == "Couldn't build a custom server for Evernote: base_url must use https"
    assert not (Path.home() / ".claude-wrapper" / "servers" / planned["plan_id"]).joinpath("custom-evernote").exists()


def test_with_the_setting_off_no_spec_is_asked_for(api: TestClient) -> None:
    app_settings.save(app_settings.AppSettings(build_custom_servers=False))
    claude = use(Claude(evernote_plan()[:1], [good()]))

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT}).json()

    assert claude.spec_calls == []
    (placeholder,) = api.post("/api/preflight/checklist", json={"plan_id": planned["plan_id"]}).json()["custom_servers"]
    assert placeholder["note"] == "Building custom servers is off in Settings"


def test_a_planning_failure_leaves_no_server_files(api: TestClient) -> None:
    calls: list[str] = []

    def builder(client, model, plan_id, requests, taken=(), project_root=None):
        calls.append(plan_id)
        return build.build_all(client, model, plan_id, requests, taken, project_root)

    app.dependency_overrides[get_custom_builder] = lambda: builder
    first = evernote_plan()[0]
    # Pass 2 names an agent parent that doesn't exist: the plan is refused.
    broken = PlannerOutput(
        intent="x",
        agents=[{"node_id": "main", "parent_id": "ghost", "responsibility": "r", "task_type": "build", "nodes": []}],
    )
    use(Claude([first, broken], [good()]))

    response = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    assert response.status_code == 502 and calls
    assert not (Path.home() / ".claude-wrapper" / "servers" / calls[0]).exists()
