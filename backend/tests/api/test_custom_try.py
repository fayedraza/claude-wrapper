"""Story 4.6: trying a custom server's tool in Pre-Flight, before it is
approved (`POST /api/preflight/custom-try`). The real template runs as a
stdio subprocess with the backend's Python against a local fake API on
127.0.0.1; every row of the I/O matrix is checked. The test key never
appears in a response, a log, Redis or a saved file. The MCP Inspector
command is only given to copy: nothing here runs npx."""

from __future__ import annotations

import json
import logging
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from brain.meta_planner.models import AgentSpec, DagBlueprint, Node
from dynamic_tools.custom import build
from dynamic_tools.custom import try_tool as custom_try
from engine.plan_store import save_plan
from tests.engine.conftest import wait_until
from gateway.main import app
from tests.brain.meta_planner.test_recommend import official
from tests.dynamic_tools.test_custom_template import FakeApi, spec_for

KEY = 'SENTINEL-try-key-46/+="x'
PLAN = "fedcba9876543210"
NAME = "custom-evernote"


# The `api` (a fake API on 127.0.0.1) and `project` fixtures are in conftest.py.


def custom_server(api: FakeApi, auth: dict | None = None):
    request = build.CustomRequest("evernote", "Evernote", "notes", reason="Evernote has no official MCP server.")
    return build.summary_of(request, spec_for(api, auth), PLAN, NAME)


def store(fake_redis, project: Path, *servers) -> str:
    nodes = [
        Node(node_id=f"n{i}", topic="notes", source="mcp", source_ref=s.name, required=True, mcp_server=s)
        for i, s in enumerate(servers)
    ]
    bp = DagBlueprint(intent="x", agents=[AgentSpec(node_id="main", parent_id=None, responsibility="r", nodes=nodes)])
    return save_plan(fake_redis, bp, project_root=project, plan_id=PLAN)


# Story 4.6 review: a try must come to this machine's address.
LOCAL = "http://127.0.0.1:8000"
APP_ORIGIN = {"Origin": "http://localhost:3000"}


def try_(body: dict):
    return TestClient(app, base_url=LOCAL).post("/api/preflight/custom-try", json=body, headers=APP_ORIGIN)


def body(tool: str = "get_note", arguments: dict | None = None, key: str | None = KEY, **extra) -> dict:
    return {"plan_id": PLAN, "server": NAME, "tool": tool, "arguments": arguments or {}, "key": key, **extra}


def assert_key_nowhere(fake_redis, caplog, *responses) -> None:
    for response in responses:
        assert KEY not in response.text
    assert KEY not in caplog.text
    assert KEY not in json.dumps({"h": fake_redis.hashes, "s": fake_redis.strings}, default=str)
    for path in (Path.home() / ".claude-wrapper").rglob("*"):
        if path.is_file():
            assert KEY not in path.read_text(errors="replace")


# --- trying a tool ---------------------------------------------------------------------


def test_a_get_tool_runs_once_and_shows_its_result(fake_redis, project, api, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    store(fake_redis, project, custom_server(api))

    response = try_(body(arguments={"id": "a/b", "limit": 3}))

    assert response.status_code == 200, response.text
    assert response.json()["ok"] is True
    assert json.loads(response.json()["text"]) == {"id": "a%2Fb", "title": "Hello"}
    assert response.headers["cache-control"] == "no-store"
    # One request, to the base host only, with the key in its header.
    assert [r["target"] for r in api.requests] == ["/v1/notes/a%2Fb?limit=3"]
    assert api.requests[0]["headers"]["Authorization"] == f"Bearer {KEY}"
    assert_key_nowhere(fake_redis, caplog, response)


def test_nothing_is_requested_until_run(fake_redis, project, api) -> None:
    store(fake_redis, project, custom_server(api))

    checklist = TestClient(app).post("/api/preflight/checklist", json={"plan_id": PLAN})

    assert checklist.status_code == 200 and api.requests == []


def test_a_changing_tool_runs_with_its_body(fake_redis, project, api, caplog) -> None:
    store(fake_redis, project, custom_server(api))

    response = try_(body("create_note", {"title": "Hi", "pinned": True}))

    assert response.json() == {"ok": True, "text": json.dumps({"created": {"title": "Hi", "pinned": True}}, indent=2)}
    assert [(r["method"], r["target"]) for r in api.requests] == [("POST", "/v1/notes")]
    assert_key_nowhere(fake_redis, caplog, response)


def test_an_api_that_echoes_the_key_has_it_hidden(fake_redis, project, api, caplog) -> None:
    store(fake_redis, project, custom_server(api))

    response = try_(body("echo"))

    assert response.status_code == 200
    assert response.json()["ok"] is False and "HTTP 401" in response.json()["text"]
    assert "[hidden]" in response.json()["text"]
    assert_key_nowhere(fake_redis, caplog, response)


def test_with_no_key_it_asks_for_one_and_sends_nothing(fake_redis, project, api) -> None:
    store(fake_redis, project, custom_server(api))

    for key in (None, ""):
        response = try_(body(arguments={"id": "1"}, key=key))
        assert response.status_code == 400
        assert response.json()["message"] == custom_try.NEEDS_KEY
    assert api.requests == []


def test_a_keyless_server_needs_no_key(fake_redis, project, api) -> None:
    store(fake_redis, project, custom_server(api, {"kind": "none"}))

    response = try_(body(arguments={"id": "7"}, key=None))

    assert response.json()["ok"] is True
    assert "Authorization" not in api.requests[0]["headers"]


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        ("get_note", {}, "id: required"),
        ("get_note", {"id": 5}, "id: must be a string"),
        ("get_note", {"id": "1", "limit": "3"}, "limit: must be an integer"),
        ("get_note", {"id": "1", "limit": True}, "limit: must be an integer"),
        ("get_note", {"id": "1", "full": "yes"}, "full: must be a boolean"),
        ("get_note", {"id": "1", "other": 1}, "other: not an input of get_note"),
        ("create_note", {"title": None}, "title: required"),
        ("nope", {}, "custom-evernote has no tool 'nope'."),
    ],
)
def test_bad_arguments_are_400_naming_the_field(fake_redis, project, api, caplog, tool, arguments, message) -> None:
    store(fake_redis, project, custom_server(api))

    response = try_(body(tool, arguments))

    assert response.status_code == 400
    assert response.json() == {"error_code": "preflight.invalid_try", "message": message, "node_id": None}
    assert api.requests == []
    assert_key_nowhere(fake_redis, caplog, response)


@pytest.mark.parametrize(
    "sent",
    [
        {"plan_id": PLAN, "tool": "get_note", "arguments": {}, "key": KEY},
        {"plan_id": PLAN, "server": NAME, "tool": "get_note", "arguments": [KEY], "key": KEY},
        {"plan_id": PLAN, "server": NAME, "tool": "get_note", "arguments": {}, "key": ["x", KEY]},
        [KEY],
    ],
)
def test_a_malformed_body_never_echoes_the_key(fake_redis, project, api, caplog, sent) -> None:
    store(fake_redis, project, custom_server(api))

    response = TestClient(app, base_url=LOCAL).post("/api/preflight/custom-try", json=sent)

    assert response.status_code == 400 and api.requests == []
    assert_key_nowhere(fake_redis, caplog, response)


def test_a_key_with_spaces_is_refused_unechoed(fake_redis, project, api) -> None:
    store(fake_redis, project, custom_server(api))

    response = try_(body(arguments={"id": "1"}, key="has space " + KEY))

    assert response.status_code == 400 and KEY not in response.text and api.requests == []


def test_a_found_server_or_yours_cant_be_tried(fake_redis, project, api) -> None:
    from dynamic_tools.models import ServerSummary

    mine = ServerSummary(name="github", scope="local")
    store(fake_redis, project, official(), mine, custom_server(api))

    for name in ("com.example/mcp", "github", "unknown"):
        response = try_(body(arguments={"id": "1"}) | {"server": name})
        assert response.status_code == 400
        assert response.json()["error_code"] == "preflight.not_custom"
    assert api.requests == []


def test_an_unknown_plan_is_404(fake_redis, project, api) -> None:
    response = try_(body(arguments={"id": "1"}))

    assert response.status_code == 404


def test_a_server_the_policy_blocks_is_never_started(fake_redis, project, api) -> None:
    import brain.claude_model as claude_model

    (claude_model.default_managed_dir() / "managed-settings.json").write_text(
        json.dumps({"deniedMcpServers": [{"serverName": NAME}]})
    )
    store(fake_redis, project, custom_server(api))

    response = try_(body(arguments={"id": "1"}))

    assert response.status_code == 400
    assert response.json()["message"] == "blocked by your organisation's policy"
    assert api.requests == []


def test_a_hanging_tool_is_stopped_at_the_limit_and_its_process_is_gone(fake_redis, project, api, monkeypatch) -> None:
    from dynamic_tools import processes

    # Room enough to start (it takes about a second); the call then hangs.
    monkeypatch.setattr(custom_try, "TRY_TIMEOUT_SECONDS", 6.0)
    started: list[tuple[int, int]] = []
    real_remember = processes.remember

    def remember(pid, pgid):
        started.append((pid, pgid))
        return real_remember(pid, pgid)

    monkeypatch.setattr(processes, "remember", remember)
    store(fake_redis, project, custom_server(api))

    response = try_(body("slow"))

    assert response.status_code == 200
    assert response.json() == {"ok": False, "text": "Stopped after 6 s: the tool didn't finish in time."}
    assert any(r["target"] == "/v1/slow" for r in api.requests)
    # The child and its process group are gone before the API answers.
    ((pid, pgid),) = started
    wait_until(lambda: not alive(pid) and not group_alive(pgid), 10)
    assert processes._read() == []
    api.release.set()
    assert try_(body(arguments={"id": "1"})).json()["ok"] is True


def alive(pid: int) -> bool:
    import os

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def group_alive(pgid: int) -> bool:
    import os

    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_a_server_that_doesnt_start_in_time_says_so(fake_redis, project, api, monkeypatch) -> None:
    monkeypatch.setattr(custom_try, "TRY_START_SECONDS", 0.001)
    store(fake_redis, project, custom_server(api))

    response = try_(body(arguments={"id": "1"}))

    assert response.json() == {"ok": False, "text": "The server didn't start in time."}
    assert api.requests == []


def test_the_default_limit_is_30_seconds() -> None:
    assert custom_try.TRY_TIMEOUT_SECONDS == 30.0
    assert custom_try.timed_out(30.0) == "Stopped after 30 s: the tool didn't finish in time."


def test_at_most_three_tries_run_at_once(fake_redis, project, api) -> None:
    store(fake_redis, project, custom_server(api))

    with custom_try._one_at_a_time(PLAN, "custom-a"), custom_try._one_at_a_time(PLAN, "custom-b"):
        with custom_try._one_at_a_time("0000000000000000", "custom-c"):
            response = try_(body(arguments={"id": "1"}))
        assert try_(body(arguments={"id": "1"})).status_code == 200

    assert response.status_code == 409
    assert response.json()["message"] == "Too many tests running; try again in a moment"


def test_one_call_at_a_time_per_server(fake_redis, project, api) -> None:
    store(fake_redis, project, custom_server(api))

    with custom_try._one_at_a_time(PLAN, NAME):
        response = try_(body(arguments={"id": "1"}))

    assert response.status_code == 409 and response.json()["error_code"] == "preflight.try_busy"
    assert api.requests == []
    assert try_(body(arguments={"id": "1"})).status_code == 200


def test_two_tries_at_once_one_is_refused(fake_redis, project, api) -> None:
    store(fake_redis, project, custom_server(api))
    results: list[int] = []

    def slow() -> None:
        results.append(try_(body("slow")).status_code)

    first = threading.Thread(target=slow)
    first.start()
    try:
        wait_until(lambda: any(r["target"] == "/v1/slow" for r in api.requests), 30)
        second = try_(body(arguments={"id": "1"}))
    finally:
        api.release.set()
        first.join(30)

    assert second.status_code == 409 and results == [200]


def test_it_works_before_approval_and_leaves_no_key_behind(fake_redis, project, api, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    store(fake_redis, project, custom_server(api))

    response = try_(body(arguments={"id": "1"}))

    assert response.json()["ok"] is True
    folder = build.server_dir(PLAN, NAME)
    assert (folder / "server.py").exists() and (folder / "spec.json").exists()
    # Not inside the project, and nothing about the try was kept.
    assert project.resolve() not in folder.resolve().parents
    assert custom_try._busy == set()
    from dynamic_tools import scrub

    assert KEY not in scrub.known_secrets()
    assert_key_nowhere(fake_redis, caplog, response)


# --- the MCP Inspector command -------------------------------------------------------


def test_the_row_has_the_inspector_command_and_the_try_form(fake_redis, project, api, monkeypatch) -> None:
    import subprocess

    def never(*args, **kwargs):
        raise AssertionError("the backend never runs a command for the Inspector")

    monkeypatch.setattr(subprocess, "Popen", never)
    store(fake_redis, project, custom_server(api))

    checklist = TestClient(app).post("/api/preflight/checklist", json={"plan_id": PLAN}).json()

    (item,) = checklist["agents"][0]["items"]
    folder = str(build.server_dir(PLAN, NAME))
    inspector = item["inspector"]
    assert inspector["folder"] == folder and inspector["python"] == sys.executable
    assert inspector["command"] == (
        f'cd {folder} && npx @modelcontextprotocol/inspector -e CUSTOM_API_KEY="$CUSTOM_API_KEY" -- {sys.executable} -I server.py'
    )
    assert inspector["notes"] == [
        "The MCP Inspector needs Node.js (it runs with npx).",
        "This server needs its API key: export CUSTOM_API_KEY in that shell first "
        "(e.g. read -s CUSTOM_API_KEY && export CUSTOM_API_KEY); the command passes it to the server with -e.",
    ]
    tools = {t["name"]: t for t in item["try_tools"]}
    assert tools["get_note"]["can_make_changes"] is False and tools["create_note"]["can_make_changes"] is True
    assert tools["remove_note"]["method"] == "DELETE" and tools["remove_note"]["can_make_changes"] is True
    assert [(p["name"], p["type"], p["location"], p["required"]) for p in tools["get_note"]["params"]] == [
        ("id", "string", "path", True),
        ("limit", "integer", "query", False),
        ("full", "boolean", "query", False),
    ]
    assert api.requests == []


def test_a_keyless_server_has_no_key_note() -> None:
    from dynamic_tools.custom.spec import CustomSpec
    from tests.dynamic_tools.test_custom_spec import good

    spec = CustomSpec.model_validate(good(auth={"kind": "none"}))
    request = build.CustomRequest("evernote", "Evernote", "notes")
    command = custom_try.inspector_command(build.summary_of(request, spec, PLAN, NAME))

    assert command is not None and command.notes == ("The MCP Inspector needs Node.js (it runs with npx).",)
    assert command.command.endswith(f"npx @modelcontextprotocol/inspector -- {sys.executable} -I server.py")
    assert "-e " not in command.command


def test_a_folder_with_spaces_is_quoted(monkeypatch, tmp_path: Path) -> None:
    from dynamic_tools.custom.spec import CustomSpec
    from tests.dynamic_tools.test_custom_spec import good

    monkeypatch.setenv("HOME", str(tmp_path / "a home"))
    spec = CustomSpec.model_validate(good())
    command = custom_try.inspector_command(build.summary_of(build.CustomRequest("evernote", "Evernote", "notes"), spec, PLAN, NAME))

    assert command is not None and command.command.startswith(f"cd '{tmp_path}/a home/.claude-wrapper/servers/{PLAN}/{NAME}' && ")
