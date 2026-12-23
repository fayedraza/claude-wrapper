"""Story 4.3a through the gateway: the "Search the MCP Registry" setting
(on by default, kept in ~/.claude-wrapper/settings.json), the search
between the planner's passes, and Pre-Flight's note when the registry
couldn't be reached. Story 4.3e: the built-in list first, official servers
only, a custom placeholder when there is none. The registry is always an
`httpx.MockTransport`; no company endpoint is ever reached."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from dynamic_tools import registry
from dynamic_tools.custom import build as custom_build
from gateway.main import app, get_anthropic_client, get_claude_dir, get_custom_builder, get_registry_search
from projects import app_settings
from tests.brain.meta_planner.test_decompose_found import FOUND_NAME, TwoPassClient, capability, mcp_node, plan
from tests.dynamic_tools.test_mcp_registry import npm_entry, official_entry

INTENT = "build Pokémon trade app for Bob"


@pytest.fixture
def api(tmp_path: Path):
    from tests.conftest import choose_project

    root = tmp_path / "proj"
    (root / ".claude").mkdir(parents=True)
    choose_project(root)
    app.dependency_overrides[get_claude_dir] = lambda: root / ".claude"
    # Story 4.4: no custom server is built here (`test_custom_planning.py`
    # covers that): the stand-in builder makes no Claude call.
    app.dependency_overrides[get_custom_builder] = lambda: unbuilt
    try:
        yield TestClient(app)
    finally:
        for dep in (get_claude_dir, get_anthropic_client, get_registry_search, get_custom_builder):
            app.dependency_overrides.pop(dep, None)


def unbuilt(client, model, plan_id, requests, taken=(), project_root=None) -> list[custom_build.CustomOutcome]:
    return [custom_build.CustomOutcome(request, problem="not built in this test") for request in requests]


def use_registry(handler) -> list[httpx.Request]:
    """A stand-in registry."""
    seen: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    app.dependency_overrides[get_registry_search] = lambda: (
        lambda words: asyncio.run(registry.search(words, transport=httpx.MockTransport(recording)))
    )
    return seen


def use_planner(*outputs) -> TwoPassClient:
    client = TwoPassClient(*outputs)
    app.dependency_overrides[get_anthropic_client] = lambda: client
    return client


def found_reply(request: httpx.Request) -> httpx.Response:
    """The registry's answer: a community server and example.com's own."""
    return httpx.Response(200, json={"servers": [npm_entry("io.github.ann/example-mcp"), official_entry(FOUND_NAME)]})


# --- the setting -------------------------------------------------------------


def test_registry_search_is_on_by_default_and_persists(api: TestClient) -> None:
    assert api.get("/api/app-settings").json() == {"registry_search": True, "build_custom_servers": True}

    off = {"registry_search": False, "build_custom_servers": True}
    assert api.put("/api/app-settings", json={"registry_search": False}).json() == off

    assert api.get("/api/app-settings").json() == off
    path = Path.home() / ".claude-wrapper" / "settings.json"
    assert json.loads(path.read_text()) == off
    # Story 4.4: a setting left out keeps its saved value.
    assert api.put("/api/app-settings", json={"build_custom_servers": False}).json() == {
        "registry_search": False,
        "build_custom_servers": False,
    }
    assert not list(path.parent.glob(".settings.json.*.tmp"))


def test_a_damaged_settings_file_is_moved_aside(api: TestClient) -> None:
    path = app_settings.settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{nope", encoding="utf-8")

    assert api.get("/api/app-settings").json() == {"registry_search": True, "build_custom_servers": True}
    assert path.with_name("settings.json.bad").exists()


# --- planning ------------------------------------------------------------------


def notes_of(api: TestClient, planned) -> list[str]:
    return checklist_of(api, planned)["registry_notes"]


def checklist_of(api: TestClient, planned) -> dict:
    assert planned.status_code == 200, planned.text
    return api.post("/api/preflight/checklist", json={"plan_id": planned.json()["plan_id"]}).json()


def test_a_named_service_on_the_list_is_used_with_no_search(api: TestClient) -> None:
    # "post to Slack": Slack's own server, from the built-in list.
    seen = use_registry(found_reply)
    client = use_planner(
        plan(capabilities=[capability("messaging", "slack", named="slack")]),
        plan(mcp_node("post", ref="com.slack/mcp", reason="Posts the summary")),
    )

    planned = api.post("/api/meta-planner/decompose", json={"intent": "post the summary to Slack for Bob"})

    assert seen == [] and len(client.calls) == 2
    assert "Bob" not in client.calls[1]["messages"][0]["content"].split("Developer intent:")[0]
    checklist = checklist_of(api, planned)
    (item,) = checklist["agents"][0]["items"]
    assert (item["target"], item["official_line"], item["host"]) == (
        "com.slack/mcp",
        "official · Slack's server at mcp.slack.com",
        "mcp.slack.com",
    )
    assert item["recommended"] and item["recommendation"] == "You asked for Slack; this is Slack's own MCP server."
    assert item["access_need"] == "Needs a Slack app's client ID"
    assert item["signup_url"] == "https://slack.com"
    # Story 4.3f: ticked, with what you'll be asked for during the run.
    assert item["needs_sign_in"] and item["pre_approved"]
    assert item["sign_in_note"] is None
    assert item["sign_in_warning"] == "You'll be asked for a Slack app's client ID and to sign in when the agent needs it."
    assert item["without_official"] == [] and checklist["custom_servers"] == [] and checklist["registry_notes"] == []
    # It is never contacted before the run.
    body = {"plan_id": planned.json()["plan_id"], "agent_id": "main", "node_id": "post"}
    assert api.post("/api/preflight/found-tools", json=body).json()["status"] == "needs_sign_in"


def test_an_alias_names_its_service(api: TestClient) -> None:
    use_registry(found_reply)
    use_planner(
        plan(capabilities=[capability("tickets", "jira", named="Jira")]),
        plan(mcp_node("ticket", ref="com.atlassian/mcp")),
    )

    (item,) = checklist_of(api, api.post("/api/meta-planner/decompose", json={"intent": "create a Jira ticket"}))["agents"][0]["items"]

    assert item["target"] == "com.atlassian/mcp" and item["access_need"] == "Needs an Atlassian sign-in"
    assert item["recommendation"] == "You asked for Jira; this is Atlassian's own MCP server."


def test_a_named_service_only_in_the_registry_is_used(api: TestClient) -> None:
    seen = use_registry(found_reply)
    use_planner(plan(capabilities=[capability("cards", "example", named="example")]), plan(mcp_node(reason="prices")))

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    # Only the sanitised word is sent.
    assert [str(r.url) for r in seen] == ["https://registry.modelcontextprotocol.io/v0/servers?search=example"]
    for request in seen:
        for word in ("Bob", "trade", "Pokémon"):
            assert word not in str(request.url) and word.encode() not in request.content
    (item,) = checklist_of(api, planned)["agents"][0]["items"]
    assert item["target"] == FOUND_NAME and item["official"] == "example.com"
    assert item["recommendation"] == "You asked for Example; this is Example's own MCP server."
    # Story 4.3e: not on the reviewed list, so never ticked for you.
    assert not item["pre_approved"] and not item["needs_sign_in"] and item["access_need"] is None
    assert item["official_line"] == "official · hosted by example.com — not on the reviewed list"


def test_a_named_service_with_no_official_server_is_a_custom_placeholder(api: TestClient) -> None:
    use_registry(lambda request: httpx.Response(200, json={"servers": [npm_entry("io.github.x/evernote-mcp")]}))
    client = use_planner(plan(capabilities=[capability("notes", "evernote", named="evernote")]))

    planned = api.post("/api/meta-planner/decompose", json={"intent": "save my notes to Evernote"})

    assert len(client.calls) == 1
    checklist = checklist_of(api, planned)
    assert checklist["agents"][0]["items"] == []
    (custom,) = checklist["custom_servers"]
    assert custom["label"] == "custom: Evernote" and custom["named"]
    assert custom["note"] == "Couldn't build a custom server for Evernote: not built in this test"
    assert custom["reason"] == "Evernote has no official MCP server."
    assert checklist["registry_notes"] == []


def test_an_unnamed_need_prefers_a_service_with_an_official_server(api: TestClient) -> None:
    use_registry(lambda request: httpx.Response(200, json={"servers": []}))
    use_planner(
        plan(capabilities=[capability("notes", "evernote", "notion", "googledocs")]),
        plan(mcp_node("notes", ref="com.notion/mcp")),
    )

    checklist = checklist_of(api, api.post("/api/meta-planner/decompose", json={"intent": "save my notes somewhere"}))

    (item,) = checklist["agents"][0]["items"]
    assert item["target"] == "com.notion/mcp"
    assert item["recommendation"] == "Notion fits notes best and has an official MCP server: notion has card prices"
    assert item["without_official"] == [{"title": "Evernote", "checked": True}, {"title": "Googledocs", "checked": True}]
    assert checklist["custom_servers"] == []


def test_with_the_setting_off_the_list_is_still_used_but_nothing_is_searched(api: TestClient) -> None:
    app_settings.save(app_settings.AppSettings(registry_search=False))
    seen = use_registry(found_reply)
    client = use_planner(
        plan(capabilities=[capability("notes", "notion"), capability("cards", "example")]),
        plan(mcp_node(ref="com.notion/mcp")),
    )

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    assert seen == [] and len(client.calls) == 2
    checklist = checklist_of(api, planned)
    assert checklist["registry_notes"] == ["Registry search is off (Settings)"]
    assert [c["service"] for c in checklist["custom_servers"]] == ["example"]


def test_nothing_missing_means_no_search_and_no_note(api: TestClient) -> None:
    seen = use_registry(found_reply)
    use_planner(plan())

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    assert seen == [] and notes_of(api, planned) == []


@pytest.mark.parametrize("status", [500, 503])
def test_a_registry_that_is_down_leaves_the_list_and_a_note(api: TestClient, status: int) -> None:
    use_registry(lambda request: httpx.Response(status))
    client = use_planner(
        plan(capabilities=[capability("notes", "notion"), capability("cards", "example")]),
        plan(mcp_node(ref="com.notion/mcp")),
    )

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    assert len(client.calls) == 2
    checklist = checklist_of(api, planned)
    assert checklist["registry_notes"] == ["Couldn't search the MCP Registry"]
    assert checklist["agents"][0]["items"][0]["target"] == "com.notion/mcp"


def test_a_partial_failure_still_offers_what_was_found(api: TestClient) -> None:
    def half(request: httpx.Request) -> httpx.Response:
        if "weather" in str(request.url):
            return httpx.Response(503)
        return found_reply(request)

    use_registry(half)
    client = use_planner(
        plan(capabilities=[capability("cards", "example"), capability("forecast", "weather")]), plan(mcp_node(reason="prices"))
    )

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    assert len(client.calls) == 2
    assert FOUND_NAME in client.calls[1]["messages"][0]["content"]
    assert notes_of(api, planned) == ["The MCP Registry search was partial"]


def test_found_but_the_plan_doesnt_use_them(api: TestClient) -> None:
    use_registry(found_reply)
    use_planner(plan(capabilities=[capability()]), plan())

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    assert notes_of(api, planned) == ["Servers were found online, but the plan doesn't use them"]


def test_a_failed_second_pass_says_found_servers_couldnt_be_considered(api: TestClient) -> None:
    from brain.meta_planner.decompose import MetaPlannerLLMError

    use_registry(found_reply)
    use_planner(plan(capabilities=[capability()]), MetaPlannerLLMError("boom"))

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    assert planned.status_code == 200
    assert notes_of(api, planned) == ["Found servers couldn't be considered"]


def test_a_search_that_raises_is_treated_as_unreachable(api: TestClient) -> None:
    def boom(words):
        raise RuntimeError("no network")

    app.dependency_overrides[get_registry_search] = lambda: boom
    use_planner(plan(capabilities=[capability()]))

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    assert notes_of(api, planned) == ["Couldn't search the MCP Registry"]


def test_a_found_server_the_policy_denies_is_marked_in_preflight(api: TestClient) -> None:
    import brain.claude_model as claude_model

    (claude_model.default_managed_dir() / "managed-settings.json").write_text(
        json.dumps({"deniedMcpServers": [{"serverName": FOUND_NAME}]})
    )
    use_registry(found_reply)
    use_planner(plan(capabilities=[capability()]), plan(mcp_node(reason="prices")))

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    (item,) = checklist_of(api, planned)["agents"][0]["items"]
    assert item["blocked_by_policy"] and not item["pre_approved"]


def test_a_settings_save_failure_is_a_500_envelope(api: TestClient, monkeypatch) -> None:
    def fail(data):
        raise app_settings.AppSettingsError("The settings could not be saved: disk full.")

    monkeypatch.setattr(app_settings, "update", fail)

    response = api.put("/api/app-settings", json={"registry_search": False})

    assert response.status_code == 500
    assert response.json()["error_code"] == "app_settings.save_failed"


def test_the_real_search_is_the_registry_search() -> None:
    assert get_registry_search() is registry.search_sync
