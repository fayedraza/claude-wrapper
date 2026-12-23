"""Story 4.4: running a custom MCP server the app built. The fixed template
runs with the backend's own Python as a real stdio process, calling a fake
API on 127.0.0.1. Its API key is asked for in the 4.3a keys drawer and
reaches only the server's environment and the API's host: never Claude,
Redis, the API's responses, the logs, a saved run or spec.json. Stop & Undo
stops the process (the 4.1 lifecycle). No company endpoint is reached."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dynamic_tools import credentials, processes, registry, runtime
from dynamic_tools.custom import build
from engine.saved_runs import save_run
from engine.stop import give_setup, stop_run
from gateway.main import app

from ..dynamic_tools.test_custom_template import FakeApi, spec_for
from .conftest import ToolReply, agent, blueprint, node, wait_until
from .test_found_servers import launch, scripted, view, waiting_setup

KEY = "SENTINEL-custom-run-key-44"
NAME = "custom-evernote"
PREFIX = runtime.tool_prefix(NAME)
PLAN = "1234567890abcdef"


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv(registry.TEST_LOCAL_URLS_ENV, "1")
    fake = FakeApi()
    try:
        yield fake
    finally:
        fake.close()


def custom_agent(api: FakeApi, auth: dict | None = None):
    request = build.CustomRequest("evernote", "Evernote", "notes", reason="Evernote has no official MCP server.")
    summary = build.summary_of(request, spec_for(api, auth), PLAN, NAME)
    return agent("a", parent_id=None, nodes=[node("notes", source="mcp", source_ref=NAME, mcp_server=summary)])


def test_the_key_is_asked_for_and_reaches_only_the_server_and_the_api(
    fake_redis, fake_agent_client, project_root, api, caplog
) -> None:
    caplog.set_level(logging.DEBUG)
    scripted(
        fake_agent_client,
        [
            ToolReply([("t1", f"{PREFIX}get_note", {"id": "a/b"}), ("t2", f"{PREFIX}echo", {})]),
            "Saved.",
        ],
    )
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([custom_agent(api)]))

    wait_until(lambda: waiting_setup(fake_redis, run_id), 15)
    a = view(fake_redis, run_id)
    setup = a.setup
    assert (setup.server, setup.scope, setup.kind, setup.custom, setup.title) == (NAME, "run", "keys", True, "Evernote")
    assert [n.name for n in setup.needs] == ["CUSTOM_API_KEY"]
    assert setup.needs[0].description == "Your Evernote API key. How to get it: Ask."
    # Nothing ran before the key, and no Claude call was made for the pause.
    assert fake_agent_client.calls == [] and api.requests == []

    given = give_setup(fake_redis, run_id, "a", NAME, "run", {"CUSTOM_API_KEY": KEY})

    assert KEY not in given.model_dump_json()
    wait_until(lambda: view(fake_redis, run_id).status == "completed", 30)
    a = view(fake_redis, run_id)
    assert a.result == "Saved."
    # Only the spec's tools are offered, flagged by method.
    offered = sorted(t["name"] for t in fake_agent_client.calls[0]["tools"])
    assert offered == sorted(f"{PREFIX}{t}" for t in ("get_note", "create_note", "echo", "redirect", "big", "slow", "remove_note"))
    assert {c.tool: (c.outcome, c.can_make_changes) for c in a.tool_calls} == {
        "get_note": ("ok", False),
        "echo": ("error", False),
    }
    # One request per call, to the base host only, the path value one segment.
    assert [r["target"] for r in api.requests] == ["/v1/notes/a%2Fb", "/v1/echo"]
    assert all(r["headers"]["Authorization"] == f"Bearer {KEY}" for r in api.requests)
    # The agent was told its descriptions are model-written.
    system = fake_agent_client.calls[0]["system"]
    user = json.dumps(fake_agent_client.calls[0]["messages"])
    assert "custom server built for this run" in user or "custom server built for this run" in system
    # The key never reaches Claude, Redis, the API, the logs, a saved run
    # or spec.json; the echoed key is hidden.
    results = json.dumps(fake_agent_client.calls, default=str)
    assert KEY not in results and "[hidden]" in results
    assert KEY not in json.dumps({"h": fake_redis.hashes, "s": fake_redis.strings}, default=str)
    assert KEY not in TestClient(app).get(f"/api/runs/{run_id}").text
    assert KEY not in TestClient(app).get("/api/runs").text
    assert KEY not in caplog.text
    folder = save_run(fake_redis, run_id, project_root, hide_secrets=False)
    for path in Path(folder).rglob("*"):
        if path.is_file():
            assert KEY not in path.read_text(errors="replace")
    server_files = build.server_dir(PLAN, NAME)
    assert KEY not in (server_files / "spec.json").read_text()
    # Never inside the project.
    assert project_root.resolve() not in server_files.resolve().parents
    # Forgotten once the run ended, and never held for a Keep offer.
    assert credentials.get(run_id, (NAME, "run")) is None
    assert credentials.held(run_id, (NAME, "run")) is None


def test_a_keyless_custom_server_starts_without_asking(fake_redis, fake_agent_client, project_root, api) -> None:
    scripted(fake_agent_client, [ToolReply([("t1", f"{PREFIX}get_note", {"id": "7"})]), "Done."])

    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([custom_agent(api, {"kind": "none"})]))

    wait_until(lambda: view(fake_redis, run_id).status == "completed", 30)
    assert [r["target"] for r in api.requests] == ["/v1/notes/7"]
    assert "Authorization" not in api.requests[0]["headers"]


def test_continuing_without_it_starts_nothing(fake_redis, fake_agent_client, project_root, api) -> None:
    scripted(fake_agent_client, ["Done without it."])
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([custom_agent(api)]))
    wait_until(lambda: waiting_setup(fake_redis, run_id), 15)

    give_setup(fake_redis, run_id, "a", NAME, "run", None)

    wait_until(lambda: view(fake_redis, run_id).status == "completed", 15)
    a = view(fake_redis, run_id)
    assert [(u.server, u.reason_kind) for u in a.unavailable_servers] == [(NAME, "skipped")]
    assert "tools" not in fake_agent_client.calls[0] and api.requests == []


def test_an_invalid_stored_spec_is_never_started(fake_redis, fake_agent_client, project_root, api) -> None:
    scripted(fake_agent_client, ["Done."])
    bad = custom_agent(api, {"kind": "none"})
    server = bad.nodes[0].mcp_server
    tampered = server.model_copy(update={"custom": server.custom.model_copy(update={"base_url": "https://10.0.0.1"})})
    bad = bad.model_copy(update={"nodes": [bad.nodes[0].model_copy(update={"mcp_server": tampered})]})

    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([bad]))

    wait_until(lambda: view(fake_redis, run_id).status == "completed", 15)
    a = view(fake_redis, run_id)
    assert [u.reason_kind for u in a.unavailable_servers] == ["failed_to_start"]
    assert any("its spec or files aren't valid" in p for p in a.server_problems)


def test_stop_mid_call_stops_the_server_process(fake_redis, fake_agent_client, project_root, api) -> None:
    scripted(fake_agent_client, [ToolReply([("t1", f"{PREFIX}slow", {})]), "Never."])
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([custom_agent(api, {"kind": "none"})]))

    wait_until(lambda: any(r["target"] == "/v1/slow" for r in api.requests), 30)
    wait_until(lambda: bool(processes._read()), 10)
    (entry,) = processes._read()
    pid = entry["pid"]

    stop_run(fake_redis, run_id)

    wait_until(lambda: processes._read() == [], 20)

    def gone() -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    wait_until(gone, 10)


@pytest.mark.parametrize("bad", ["has space", "two\nlines", "café"])
def test_a_key_that_isnt_printable_ascii_is_refused(fake_redis, fake_agent_client, project_root, api, bad: str) -> None:
    from engine.stop import SetupValuesError

    scripted(fake_agent_client, ["Done."])
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([custom_agent(api)]))
    wait_until(lambda: waiting_setup(fake_redis, run_id), 15)

    with pytest.raises(SetupValuesError) as caught:
        give_setup(fake_redis, run_id, "a", NAME, "run", {"CUSTOM_API_KEY": bad})

    assert bad not in str(caught.value)
    assert waiting_setup(fake_redis, run_id) and credentials.get(run_id, (NAME, "run")) is None
    give_setup(fake_redis, run_id, "a", NAME, "run", None)
    wait_until(lambda: view(fake_redis, run_id).status == "completed", 15)
