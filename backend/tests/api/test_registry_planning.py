"""Story 4.3a through the gateway: the "Search the MCP Registry" setting
(on by default, kept in ~/.claude-wrapper/settings.json), the search
between the planner's passes, and Pre-Flight's note when the registry
couldn't be reached. The registry is always an `httpx.MockTransport`."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from dynamic_tools import registry
from gateway.main import app, get_anthropic_client, get_claude_dir, get_registry_search
from projects import app_settings
from tests.brain.meta_planner.test_decompose_found import FOUND_NAME, TwoPassClient, mcp_node, plan
from tests.dynamic_tools.test_mcp_registry import github, npm_entry, repo_reply

INTENT = "build Pokémon trade app for Bob"


@pytest.fixture
def api(tmp_path: Path):
    from tests.conftest import choose_project

    root = tmp_path / "proj"
    (root / ".claude").mkdir(parents=True)
    choose_project(root)
    app.dependency_overrides[get_claude_dir] = lambda: root / ".claude"
    try:
        yield TestClient(app)
    finally:
        for dep in (get_claude_dir, get_anthropic_client, get_registry_search):
            app.dependency_overrides.pop(dep, None)


def use_registry(handler, github_transport: httpx.MockTransport | None = None) -> list[httpx.Request]:
    """A stand-in registry and (Story 4.3c) GitHub; by default every
    repository on it is well-established."""
    seen: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    gh = github_transport if github_transport is not None else github()
    app.dependency_overrides[get_registry_search] = lambda: (
        lambda keywords: asyncio.run(
            registry.search(keywords, transport=httpx.MockTransport(recording), github_transport=gh)
        )
    )
    return seen


def use_planner(*outputs) -> TwoPassClient:
    client = TwoPassClient(*outputs)
    app.dependency_overrides[get_anthropic_client] = lambda: client
    return client


def found_reply(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"servers": [npm_entry(FOUND_NAME)]})


# --- the setting -------------------------------------------------------------


def test_registry_search_is_on_by_default_and_persists(api: TestClient) -> None:
    assert api.get("/api/app-settings").json() == {"registry_search": True}

    assert api.put("/api/app-settings", json={"registry_search": False}).json() == {"registry_search": False}

    assert api.get("/api/app-settings").json() == {"registry_search": False}
    path = Path.home() / ".claude-wrapper" / "settings.json"
    assert json.loads(path.read_text()) == {"registry_search": False}
    assert not list(path.parent.glob(".settings.json.*.tmp"))


def test_a_damaged_settings_file_is_moved_aside(api: TestClient) -> None:
    path = app_settings.settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{nope", encoding="utf-8")

    assert api.get("/api/app-settings").json() == {"registry_search": True}
    assert path.with_name("settings.json.bad").exists()


# --- planning ------------------------------------------------------------------


def notes_of(api: TestClient, planned) -> list[str]:
    checklist = api.post("/api/preflight/checklist", json={"plan_id": planned.json()["plan_id"]}).json()
    return checklist["registry_notes"]


def test_the_registry_gets_only_sanitised_keywords_and_preflight_offers_the_match(api: TestClient) -> None:
    seen = use_registry(found_reply)
    use_planner(plan(missing=["Pokémon cards"]), plan(mcp_node(reason="Covers pokemon cards: looks up prices")))

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    assert planned.status_code == 200, planned.text
    # Story 4.3c: one word per search.
    assert sorted(str(r.url) for r in seen) == [
        "https://registry.modelcontextprotocol.io/v0/servers?search=cards",
        "https://registry.modelcontextprotocol.io/v0/servers?search=pokemon",
    ]
    for request in seen:
        for word in ("Bob", "trade", "app"):
            assert word not in str(request.url) and word.encode() not in request.content
    checklist = api.post("/api/preflight/checklist", json={"plan_id": planned.json()["plan_id"]}).json()
    (item,) = checklist["agents"][0]["items"]
    assert item["found_server"] and not item["pre_approved"] and not item["blocked_by_policy"]
    assert item["source_label"] == "existing: found online, not installed"
    assert item["capability"] == "pokemon cards" and item["reason"] == "Covers pokemon cards: looks up prices"
    assert [n["name"] for n in item["setup_needs"]] == ["PTCG_API_KEY"]
    assert item["version_note"] == "Pins the package version; its dependencies may change."
    assert checklist["registry_notes"] == []


def test_with_the_setting_off_there_is_no_search_one_pass_and_a_note(api: TestClient) -> None:
    app_settings.save(app_settings.AppSettings(registry_search=False))
    seen = use_registry(found_reply)
    client = use_planner(plan(missing=["pokemon cards"]))

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    assert seen == [] and len(client.calls) == 1
    assert notes_of(api, planned) == ["Registry search is off (Settings)"]


def test_nothing_missing_means_no_search_and_no_note(api: TestClient) -> None:
    seen = use_registry(found_reply)
    use_planner(plan())

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    assert seen == [] and notes_of(api, planned) == []


@pytest.mark.parametrize("status", [500, 503])
def test_a_registry_that_is_down_leaves_pass_one_and_a_note(api: TestClient, status: int) -> None:
    use_registry(lambda request: httpx.Response(status))
    client = use_planner(plan(missing=["pokemon cards"]))

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    assert planned.status_code == 200 and len(client.calls) == 1
    assert notes_of(api, planned) == ["Couldn't search the MCP Registry"]


def test_a_partial_failure_still_offers_what_was_found(api: TestClient) -> None:
    def half(request: httpx.Request) -> httpx.Response:
        if "weather" in str(request.url):
            return httpx.Response(503)
        return found_reply(request)

    use_registry(half)
    client = use_planner(plan(missing=["pokemon cards", "weather"]), plan(mcp_node(reason="prices")))

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    assert len(client.calls) == 2
    assert FOUND_NAME in client.calls[1]["messages"][0]["content"]
    assert notes_of(api, planned) == ["The MCP Registry search was partial"]
    checklist = api.post("/api/preflight/checklist", json={"plan_id": planned.json()["plan_id"]}).json()
    assert checklist["agents"][0]["items"][0]["found_server"]


def test_searched_and_found_nothing(api: TestClient) -> None:
    use_registry(lambda request: httpx.Response(200, json={"servers": []}))
    use_planner(plan(missing=["pokemon cards"]))

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    assert notes_of(api, planned) == ["Searched the MCP Registry, but nothing matched what's missing"]


def test_found_but_the_plan_doesnt_use_them(api: TestClient) -> None:
    use_registry(found_reply)
    use_planner(plan(missing=["pokemon cards"]), plan())

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    assert notes_of(api, planned) == ["Servers were found online, but the plan doesn't use them"]


def test_a_failed_second_pass_says_found_servers_couldnt_be_considered(api: TestClient) -> None:
    from brain.meta_planner.decompose import MetaPlannerLLMError

    use_registry(found_reply)
    use_planner(plan(missing=["pokemon cards"]), MetaPlannerLLMError("boom"))

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    assert planned.status_code == 200
    assert notes_of(api, planned) == ["Found servers couldn't be considered"]


def test_a_search_that_raises_is_treated_as_unreachable(api: TestClient) -> None:
    def boom(keywords):
        raise RuntimeError("no network")

    app.dependency_overrides[get_registry_search] = lambda: boom
    use_planner(plan(missing=["pokemon cards"]))

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    assert notes_of(api, planned) == ["Couldn't search the MCP Registry"]


def test_a_found_server_the_policy_denies_is_marked_in_preflight(api: TestClient) -> None:
    import brain.claude_model as claude_model

    (claude_model.default_managed_dir() / "managed-settings.json").write_text(
        json.dumps({"deniedMcpServers": [{"serverName": FOUND_NAME}]})
    )
    use_registry(found_reply)
    use_planner(plan(missing=["pokemon cards"]), plan(mcp_node(reason="prices")))

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    checklist = api.post("/api/preflight/checklist", json={"plan_id": planned.json()["plan_id"]}).json()
    assert checklist["agents"][0]["items"][0]["blocked_by_policy"]


def test_a_settings_save_failure_is_a_500_envelope(api: TestClient, monkeypatch) -> None:
    def fail(data):
        raise app_settings.AppSettingsError("The settings could not be saved: disk full.")

    monkeypatch.setattr(app_settings, "save", fail)

    response = api.put("/api/app-settings", json={"registry_search": False})

    assert response.status_code == 500
    assert response.json()["error_code"] == "app_settings.save_failed"


# --- Story 4.3c: only well-established servers ------------------------------------


def test_a_well_established_pokemon_server_is_offered_with_its_signals(api: TestClient) -> None:
    use_registry(found_reply)
    use_planner(plan(missing=["pokemon"]), plan(mcp_node(reason="Covers pokemon: prices")))

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    checklist = api.post("/api/preflight/checklist", json={"plan_id": planned.json()["plan_id"]}).json()
    (item,) = checklist["agents"][0]["items"]
    assert item["found_server"] and item["trust_repo"] == "ptcg/pokemon-tcg-mcp" and item["part_of"] is None
    assert item["trust_line"] == "★ 500 · updated 4 weeks ago · MIT · github.com/ptcg/pokemon-tcg-mcp"
    assert checklist["registry_notes"] == []


def test_only_obscure_servers_means_none_offered_and_a_note(api: TestClient) -> None:
    use_registry(found_reply, github({"ptcg/pokemon-tcg-mcp": repo_reply("ptcg/pokemon-tcg-mcp", stars=4)}))
    client = use_planner(plan(missing=["pokemon"]), plan(mcp_node()))

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    assert len(client.calls) == 1 and planned.json()["agents"][0]["nodes"] == []
    assert notes_of(api, planned) == ["Found 1 server for pokemon, none well-established enough"]


def test_github_unreachable_means_none_offered_and_a_note(api: TestClient) -> None:
    use_registry(found_reply, httpx.MockTransport(lambda request: httpx.Response(403)))
    client = use_planner(plan(missing=["pokemon"]), plan(mcp_node()))

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    assert len(client.calls) == 1
    assert notes_of(api, planned) == ["Couldn't check 1 server for pokemon (GitHub didn't answer)"]


def test_the_real_search_caches_github_checks_in_redis(fake_redis, monkeypatch) -> None:
    from gateway.main import get_registry_search

    given: list = []
    monkeypatch.setattr(registry, "search_sync", lambda keywords, redis_client=None: given.append(redis_client))

    get_registry_search(fake_redis)(["pokemon"])

    assert given == [fake_redis]


def test_a_too_general_keyword_says_so_instead_of_nothing_found(api: TestClient) -> None:
    seen = use_registry(found_reply)
    use_planner(plan(missing=["the api"]))

    planned = api.post("/api/meta-planner/decompose", json={"intent": INTENT})

    assert seen == []
    assert notes_of(api, planned) == ["Didn't search for the api (too general)"]
