"""Story 4.3b: keep a found MCP server in the developer's Claude Code config.

Runs use the 4.3a stand-in server (a real FastMCP stdio server through the
test-only command override, never npx) and the fake Claude client. HOME is
a temporary folder in every test, so `~/.claude.json` here is a fixture.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dynamic_tools import credentials, keep
from dynamic_tools.config import load_server_configs
from dynamic_tools.discovery import discover_servers
from engine.saved_runs import save_run
from engine.stop import give_setup
from gateway.main import app

from .conftest import blueprint, wait_until
from .test_found_servers import KEY, NAME, found, found_agent, launch, scripted, stand_in, view, waiting_setup  # noqa: F401

CONFIG_NAME = "pokemon-tcg-mcp"
SERVER = NAME  # the registry name, as the API names the offer

RICH_CLAUDE_JSON = {
    "numStartups": 42,
    "theme": "dark",
    "oauthAccount": {"emailAddress": "someone@example.com", "organizationUuid": "org-1"},
    "mcpServers": {"user-server": {"command": "user-cmd", "args": ["--x"]}},
    "tipsHistory": {"a": 1, "b": 2},
    "projects": {
        "/some/other/project": {
            "allowedTools": ["Bash"],
            "mcpServers": {"other": {"command": "other-cmd", "env": {"OTHER_TOKEN": "other-secret"}}},
        }
    },
    "userID": "abc123",
}


def base(run_id: str) -> str:
    return f"/api/runs/{run_id}/keep-offers"


def offers(api: TestClient, run_id: str) -> list[dict]:
    response = api.get(base(run_id))
    assert response.status_code == 200, response.text
    return response.json()["offers"]


def preview(api: TestClient, run_id: str, place: str):
    return api.post(f"{base(run_id)}/{SERVER}/preview", json={"place": place})


def keep_it(api: TestClient, run_id: str, place: str, expected: str, values: dict | None = None):
    body: dict = {"place": place, "expected_hash": expected}
    if values is not None:
        body["values"] = values
    return api.post(f"{base(run_id)}/{SERVER}/keep", json=body)


def finished_run_with_key(fake_redis, fake, project_root: Path, stand_in) -> str:  # noqa: F811
    """A completed run whose agent used the found server with KEY. The
    stand-in accepts any key (its argv would otherwise hold KEY, and the
    saved command with it); its own log shows which key it got."""
    stand_in.expect("-")
    scripted(fake, ["Pikachu costs $4."])
    run_id = launch(fake_redis, fake, project_root, blueprint([found_agent()]))
    wait_until(lambda: waiting_setup(fake_redis, run_id), 15)
    give_setup(fake_redis, run_id, "a", NAME, "run", {"PTCG_API_KEY": KEY})
    wait_until(lambda: view(fake_redis, run_id).status == "completed", 20)
    wait_until(lambda: credentials.held(run_id, (NAME, "run")) is not None, 5)
    return run_id


def finished_keyless_run(fake_redis, fake, project_root: Path) -> str:
    scripted(fake, ["Done."])
    run_id = launch(fake_redis, fake, project_root, blueprint([found_agent(found(needs=False))]))
    wait_until(lambda: view(fake_redis, run_id).status == "completed", 20)
    return run_id


def claude_json() -> Path:
    return Path.home() / ".claude.json"


def write_claude_json(data: dict, indent: int | str = 2) -> str:
    text = json.dumps(data, indent=indent) + "\n"
    claude_json().write_text(text, encoding="utf-8")
    return text


@pytest.fixture
def api(claude_dir) -> TestClient:
    return TestClient(app)


# --- keep, local ---------------------------------------------------------------


def test_keep_local_with_the_held_key_round_trips_and_lists_as_your_server(
    fake_redis, fake_agent_client, project_root, stand_in, api, caplog  # noqa: F811
) -> None:
    caplog.set_level(logging.DEBUG)
    write_claude_json(RICH_CLAUDE_JSON)
    run_id = finished_run_with_key(fake_redis, fake_agent_client, project_root, stand_in)

    [offer] = offers(api, run_id)
    assert (offer["server"], offer["config_name"], offer["state"]) == (NAME, CONFIG_NAME, "offered")
    assert offer["message"] == f"Keep {CONFIG_NAME} in your Claude Code config"
    assert offer["agents"] == ["a"]
    assert [(n["name"], n["held"]) for n in offer["needs"]] == [("PTCG_API_KEY", True)]

    shown = preview(api, run_id, "local")
    assert shown.status_code == 200, shown.text
    body = shown.json()
    assert body["note"] == "Saved in ~/.claude.json for this project only."
    assert body["needs_values"] == []
    assert keep.MASK in body["preview"] and KEY not in shown.text
    assert str(project_root.resolve()) in body["preview"]
    # Nothing is written by a preview.
    assert json.loads(claude_json().read_text()) == RICH_CLAUDE_JSON

    kept = keep_it(api, run_id, "local", body["expected_hash"])
    assert kept.status_code == 200, kept.text
    assert KEY not in kept.text
    assert (kept.json()["state"], kept.json()["message"]) == ("kept", f"Kept {CONFIG_NAME} in ~/.claude.json (just you)")

    written = json.loads(claude_json().read_text())
    entry = written["projects"][str(project_root.resolve())]["mcpServers"][CONFIG_NAME]
    assert entry["type"] == "stdio" and entry["env"] == {"PTCG_API_KEY": KEY}
    # Every other key is unchanged, in its order.
    for key, value in RICH_CLAUDE_JSON.items():
        if key != "projects":
            assert written[key] == value
    assert list(written)[: len(RICH_CLAUDE_JSON)] == list(RICH_CLAUDE_JSON)
    assert written["projects"]["/some/other/project"] == RICH_CLAUDE_JSON["projects"]["/some/other/project"]
    [backup] = list(keep.backups_dir().glob("claude.json.*"))
    assert json.loads(backup.read_text()) == RICH_CLAUDE_JSON
    assert backup.stat().st_mode & 0o777 == 0o600
    # The offer is done; the key is no longer held.
    assert offers(api, run_id)[0]["state"] == "kept"
    assert credentials.held(run_id, (NAME, "run")) is None

    # 4.1a's reader takes it as a local server, with the key.
    [config] = [c for c in load_server_configs(project_root) if c.name == CONFIG_NAME]
    assert (config.scope, config.approved, config.problem) == ("local", True, None)
    assert dict(config.env) == {"PTCG_API_KEY": KEY}
    # And the next plan lists it as one of your servers, with its tools,
    # without asking for the key.
    [listed] = [s for s in discover_servers(project_root) if s.name == CONFIG_NAME]
    assert (listed.scope, listed.status) == ("local", "available")
    assert {t.name for t in listed.tools} == {"card_price", "buy_card", "echo_key"}
    assert stand_in.starts()[-1] == f"start {KEY}"

    # The key never leaks: logs, Redis, the API, a saved run.
    assert KEY not in caplog.text
    assert KEY not in json.dumps({"h": fake_redis.hashes, "s": fake_redis.strings}, default=str)
    assert KEY not in api.get(f"/api/runs/{run_id}").text
    folder = save_run(fake_redis, run_id, project_root, hide_secrets=False)
    for path in Path(folder).rglob("*"):
        if path.is_file():
            assert KEY not in path.read_text(errors="replace")


def test_keep_local_after_the_hold_asks_for_the_key(
    fake_redis, fake_agent_client, project_root, stand_in, api  # noqa: F811
) -> None:
    run_id = finished_run_with_key(fake_redis, fake_agent_client, project_root, stand_in)
    with credentials._lock:
        credentials._runs[run_id].held_until = 0.0  # the 30 minutes are up

    body = preview(api, run_id, "local").json()
    assert [n["name"] for n in body["needs_values"]] == ["PTCG_API_KEY"]
    assert offers(api, run_id)[0]["needs"][0]["held"] is False

    missing = keep_it(api, run_id, "local", body["expected_hash"])
    assert missing.status_code == 422
    assert not claude_json().exists()

    typed = "SENTINEL-typed-key-77"
    kept = keep_it(api, run_id, "local", body["expected_hash"], {"PTCG_API_KEY": typed})
    assert kept.status_code == 200, kept.text
    assert typed not in kept.text
    entry = json.loads(claude_json().read_text())["projects"][str(project_root.resolve())]["mcpServers"][CONFIG_NAME]
    assert entry["env"] == {"PTCG_API_KEY": typed}


# --- keep, project ---------------------------------------------------------------


def test_keep_in_the_project_writes_references_only_and_approves_it(
    fake_redis, fake_agent_client, project_root, stand_in, api  # noqa: F811
) -> None:
    mcp_json = project_root / ".mcp.json"
    original = {"mcpServers": {"mine": {"command": "mine", "args": []}}, "extra": True}
    mcp_json.write_text(json.dumps(original, indent=4) + "\n")
    settings = project_root / ".claude" / "settings.local.json"
    settings.write_text(json.dumps({"permissions": {"allow": ["Read"]}, "enabledMcpjsonServers": ["mine"]}, indent=2))
    run_id = finished_run_with_key(fake_redis, fake_agent_client, project_root, stand_in)

    body = preview(api, run_id, "project").json()
    assert body["note"] == "Committed with the project; anyone who opens it can start this server."
    assert "${PTCG_API_KEY}" in body["preview"] and KEY not in json.dumps(body)
    assert CONFIG_NAME in body["settings_preview"]
    assert body["env_notes"] == ["Set PTCG_API_KEY in your environment before using it"]

    kept = keep_it(api, run_id, "project", body["expected_hash"])
    assert kept.status_code == 200, kept.text
    assert kept.json()["env_notes"] == ["Set PTCG_API_KEY in your environment before using it"]
    assert kept.json()["message"] == f"Kept {CONFIG_NAME} in .mcp.json (this project, shared)"

    text = mcp_json.read_text()
    assert KEY not in text
    assert text.startswith('{\n    "mcpServers"')  # its 4-space indent is kept
    data = json.loads(text)
    assert list(data) == ["mcpServers", "extra"] and list(data["mcpServers"]) == ["mine", CONFIG_NAME]
    assert data["mcpServers"][CONFIG_NAME]["env"] == {"PTCG_API_KEY": "${PTCG_API_KEY}"}
    # Backed up outside the project tree, nothing left untracked there.
    assert not (project_root / ".mcp.json.bak").exists()
    [backup] = list(keep._project_backups(project_root).glob("mcp.json.*"))
    assert json.loads(backup.read_text()) == original and backup.stat().st_mode & 0o777 == 0o600
    assert len(list(keep._project_backups(project_root).glob("settings.local.json.*"))) == 1
    saved = json.loads(settings.read_text())
    assert saved == {"permissions": {"allow": ["Read"]}, "enabledMcpjsonServers": ["mine", CONFIG_NAME]}

    # Claude Code (and 4.1a) treat it as approved; the key comes from the env.
    [config] = [c for c in load_server_configs(project_root, {"PTCG_API_KEY": KEY}) if c.name == CONFIG_NAME]
    assert (config.scope, config.approved, config.problem) == ("project", True, None)
    assert dict(config.env) == {"PTCG_API_KEY": KEY}


def test_a_keyless_server_is_written_with_no_key_fields(fake_redis, fake_agent_client, project_root, stand_in, api) -> None:  # noqa: F811
    run_id = finished_keyless_run(fake_redis, fake_agent_client, project_root)
    [offer] = offers(api, run_id)
    assert offer["needs"] == []
    body = preview(api, run_id, "project").json()
    assert body["env_notes"] == []
    assert keep_it(api, run_id, "project", body["expected_hash"]).status_code == 200
    entry = json.loads((project_root / ".mcp.json").read_text())["mcpServers"][CONFIG_NAME]
    assert set(entry) == {"type", "command", "args"}
    assert json.loads((project_root / ".claude" / "settings.local.json").read_text()) == {
        "enabledMcpjsonServers": [CONFIG_NAME]
    }
    assert not keep.backups_dir().exists()  # there was nothing to back up


# --- no offer, conflicts, bad files ---------------------------------------------


def test_a_name_already_configured_is_not_offered(fake_redis, fake_agent_client, project_root, stand_in, api) -> None:  # noqa: F811
    write_claude_json({"mcpServers": {CONFIG_NAME: {"command": "already"}}})
    run_id = finished_keyless_run(fake_redis, fake_agent_client, project_root)
    [offer] = offers(api, run_id)
    assert (offer["state"], offer["message"]) == ("exists", f"{CONFIG_NAME} is already in your config")
    refused = preview(api, run_id, "local")
    assert refused.status_code == 409 and refused.json()["message"] == f"{CONFIG_NAME} is already in your config"


def test_a_file_changed_since_the_preview_is_not_written(fake_redis, fake_agent_client, project_root, stand_in, api) -> None:  # noqa: F811
    write_claude_json(RICH_CLAUDE_JSON)
    run_id = finished_keyless_run(fake_redis, fake_agent_client, project_root)
    body = preview(api, run_id, "local").json()
    changed = write_claude_json({**RICH_CLAUDE_JSON, "numStartups": 43})

    refused = keep_it(api, run_id, "local", body["expected_hash"])

    assert refused.status_code == 409
    assert refused.json() == {
        "error_code": "keep.config_changed",
        "message": "Your config changed; review again",
        "node_id": None,
    }
    assert claude_json().read_text() == changed
    assert not keep.backups_dir().exists()
    assert offers(api, run_id)[0]["state"] == "offered"


def test_a_malformed_file_is_never_overwritten(fake_redis, fake_agent_client, project_root, stand_in, api) -> None:  # noqa: F811
    claude_json().write_text("{ not json")
    (project_root / ".mcp.json").write_text("[1, 2]")
    run_id = finished_keyless_run(fake_redis, fake_agent_client, project_root)

    local = preview(api, run_id, "local")
    assert local.status_code == 409
    assert local.json()["message"] == "Couldn't read ~/.claude.json; fix it or save to the other place"
    project = preview(api, run_id, "project")
    assert project.json()["message"] == "Couldn't read .mcp.json; fix it or save to the other place"
    forced = keep_it(api, run_id, "local", keep._fingerprint([claude_json()]))
    assert forced.status_code == 409
    assert claude_json().read_text() == "{ not json"
    assert (project_root / ".mcp.json").read_text() == "[1, 2]"


def test_not_now_dismisses_for_the_run_and_clears_the_key(
    fake_redis, fake_agent_client, project_root, stand_in, api  # noqa: F811
) -> None:
    run_id = finished_run_with_key(fake_redis, fake_agent_client, project_root, stand_in)
    response = api.post(f"{base(run_id)}/{SERVER}/dismiss")
    assert response.status_code == 200
    assert response.json()["offers"][0]["state"] == "dismissed"
    assert offers(api, run_id)[0]["state"] == "dismissed"
    assert credentials.held(run_id, (NAME, "run")) is None
    assert preview(api, run_id, "local").status_code == 409


def test_a_server_that_never_started_is_not_offered(fake_redis, fake_agent_client, project_root, stand_in, api) -> None:  # noqa: F811
    scripted(fake_agent_client, ["Done without prices."])
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([found_agent()]))
    wait_until(lambda: waiting_setup(fake_redis, run_id), 15)
    # Not finished yet: nothing offered.
    assert offers(api, run_id) == []
    give_setup(fake_redis, run_id, "a", NAME, "run", None)  # continue without it
    wait_until(lambda: view(fake_redis, run_id).status == "completed", 15)
    assert offers(api, run_id) == []
    assert api.post(f"{base(run_id)}/{SERVER}/preview", json={"place": "local"}).status_code == 409


def test_bad_keep_requests_change_nothing_and_echo_nothing(
    fake_redis, fake_agent_client, project_root, stand_in, api  # noqa: F811
) -> None:
    run_id = finished_keyless_run(fake_redis, fake_agent_client, project_root)
    secret = "SENTINEL-never-echoed-5"
    for body in (
        {"place": "elsewhere", "expected_hash": "x"},
        {"place": "local"},
        {"place": "local", "expected_hash": "x", "values": {"K": 5, "S": secret}},
        {"place": "local", "expected_hash": "x", "values": [secret]},
    ):
        response = api.post(f"{base(run_id)}/{SERVER}/keep", json=body)
        assert response.status_code == 422, body
        assert secret not in response.text
    assert not claude_json().exists() and not (project_root / ".mcp.json").exists()
