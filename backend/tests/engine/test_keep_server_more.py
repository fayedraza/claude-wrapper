"""Story 4.3b, more: the Claude Code CLI path and its fallback, re-enabling
a disabled name, two-file atomic shared keeps, names, locking, the stop
path, and request limits. HOME and PATH are temporary; the `claude` used
here is a fake script, never the real CLI."""

from __future__ import annotations

import json
import shutil
import stat
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dynamic_tools import credentials, keep
from dynamic_tools.config import load_server_configs
from engine.runs import get_run
from engine.stop import give_setup, stop_run
from gateway.main import app

from .conftest import blueprint, wait_until
from .test_found_servers import KEY, NAME, found_agent, launch, scripted, stand_in, view, waiting_setup  # noqa: F401
from .test_keep_server import (
    CONFIG_NAME,
    SERVER,
    base,
    claude_json,
    finished_keyless_run,
    finished_run_with_key,
    keep_it,
    offers,
    preview,
    write_claude_json,
)

FAKE_CLAUDE = '''\
import json, os, sys
from pathlib import Path

_, _, _, _, name, entry = sys.argv[1:]
if entry == "-":
    entry = sys.stdin.read()
with open(os.environ["FAKE_CLAUDE_LOG"], "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "stdin": entry, "cwd": os.getcwd()}) + "\\n")
if os.environ.get("FAKE_CLAUDE_FAIL"):
    sys.stderr.write("failed to add " + entry + "\\n")
    sys.exit(1)
path = Path.home() / ".claude.json"
data = json.loads(path.read_text()) if path.exists() else {}
project = data.setdefault("projects", {}).setdefault(os.getcwd(), {})
project.setdefault("mcpServers", {})[name] = json.loads(entry)
path.write_text(json.dumps(data, indent=2))
'''


@pytest.fixture
def api(claude_dir) -> TestClient:
    return TestClient(app)


@pytest.fixture
def fake_claude(tmp_path: Path, monkeypatch) -> Path:
    """A fake `claude` on a temporary PATH; returns its argv log."""
    folder = tmp_path / "bin"
    folder.mkdir()
    script = folder / "claude"
    script.write_text(f"#!{sys.executable}\n{FAKE_CLAUDE}")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "claude-calls.log"
    monkeypatch.setenv("PATH", str(folder))
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setattr(keep, "find_claude", lambda: shutil.which("claude", path=str(folder)))
    return log


def calls(log: Path) -> list[dict]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


# --- local, through the Claude Code CLI ----------------------------------------


def test_local_keep_goes_through_claude_mcp_add_json(
    fake_redis, fake_agent_client, project_root, stand_in, api, fake_claude  # noqa: F811
) -> None:
    run_id = finished_run_with_key(fake_redis, fake_agent_client, project_root, stand_in)
    body = preview(api, run_id, "local").json()
    assert (body["method"], body["method_note"]) == ("cli", keep.CLI_NOTE)
    assert "backups hold every key" in body["backup_note"]

    kept = keep_it(api, run_id, "local", body["expected_hash"])

    assert kept.status_code == 200, kept.text
    assert KEY not in kept.text
    [call] = calls(fake_claude)
    assert call["argv"] == ["mcp", "add-json", "--scope", "local", CONFIG_NAME, "-"]
    # The key goes through stdin, never the command line (the process list).
    assert all(KEY not in arg for arg in call["argv"])
    assert json.loads(call["stdin"])["env"] == {"PTCG_API_KEY": KEY}
    assert Path(call["cwd"]).resolve() == project_root.resolve()
    [config] = [c for c in load_server_configs(project_root) if c.name == CONFIG_NAME]
    assert config.scope == "local" and dict(config.env) == {"PTCG_API_KEY": KEY}


def test_a_failing_cli_writes_nothing_and_its_message_is_scrubbed(
    fake_redis, fake_agent_client, project_root, stand_in, api, fake_claude, monkeypatch  # noqa: F811
) -> None:
    original = write_claude_json({"numStartups": 1})
    run_id = finished_run_with_key(fake_redis, fake_agent_client, project_root, stand_in)
    monkeypatch.setenv("FAKE_CLAUDE_FAIL", "1")
    body = preview(api, run_id, "local").json()

    refused = keep_it(api, run_id, "local", body["expected_hash"])

    assert refused.status_code == 409 and refused.json()["error_code"] == "keep.cli_failed"
    assert refused.json()["message"].startswith("Claude Code couldn't add it: failed to add")
    assert KEY not in refused.text
    assert claude_json().read_text() == original
    assert offers(api, run_id)[0]["state"] == "offered"


def test_without_the_cli_the_direct_write_says_to_close_claude_code(
    fake_redis, fake_agent_client, project_root, stand_in, api  # noqa: F811
) -> None:
    run_id = finished_keyless_run(fake_redis, fake_agent_client, project_root)
    body = preview(api, run_id, "local").json()
    assert (body["method"], body["method_note"]) == ("file", keep.DIRECT_NOTE)
    assert keep_it(api, run_id, "local", body["expected_hash"]).status_code == 200
    assert CONFIG_NAME in json.loads(claude_json().read_text())["projects"][str(project_root.resolve())]["mcpServers"]


def test_a_change_just_before_the_move_is_not_written(
    fake_redis, fake_agent_client, project_root, stand_in, api, monkeypatch  # noqa: F811
) -> None:
    write_claude_json({"numStartups": 1})
    run_id = finished_keyless_run(fake_redis, fake_agent_client, project_root)
    body = preview(api, run_id, "local").json()
    real_print = keep._print
    seen: list[Path] = []

    def changed_meanwhile(path: Path) -> str:
        # The pre-move check is the third read of ~/.claude.json.
        seen.append(path)
        return "changed" if len(seen) > 2 and path.name == ".claude.json" else real_print(path)

    monkeypatch.setattr(keep, "_print", changed_meanwhile)
    refused = keep_it(api, run_id, "local", body["expected_hash"])
    assert refused.status_code == 409 and refused.json()["error_code"] == "keep.config_changed"
    assert json.loads(claude_json().read_text()) == {"numStartups": 1}


# --- shared ----------------------------------------------------------------------


def test_a_shared_keep_re_enables_a_disabled_name(
    fake_redis, fake_agent_client, project_root, stand_in, api  # noqa: F811
) -> None:
    settings = project_root / ".claude" / "settings.local.json"
    settings.write_text(json.dumps({"disabledMcpjsonServers": [CONFIG_NAME, "other"], "enabledMcpjsonServers": ["x", 3]}))
    (project_root / ".claude" / "settings.json").write_text(json.dumps({"disabledMcpjsonServers": [CONFIG_NAME]}))
    run_id = finished_keyless_run(fake_redis, fake_agent_client, project_root)

    body = preview(api, run_id, "project").json()
    shown = json.loads(body["settings_preview"])
    assert shown == {"enabledMcpjsonServers": ["x", CONFIG_NAME], "disabledMcpjsonServers": ["other"]}
    assert body["warnings"] == [
        f"{CONFIG_NAME} is also turned off in .claude/settings.json; Claude Code won't start it until it's removed there."
    ]
    assert keep_it(api, run_id, "project", body["expected_hash"]).status_code == 200

    # Written exactly as previewed; the other file is never touched.
    saved = json.loads(settings.read_text())
    assert {k: saved[k] for k in shown} == shown
    assert json.loads((project_root / ".claude" / "settings.json").read_text()) == {"disabledMcpjsonServers": [CONFIG_NAME]}


def test_a_failed_settings_write_puts_mcp_json_back(
    fake_redis, fake_agent_client, project_root, stand_in, api, monkeypatch  # noqa: F811
) -> None:
    original = '{\n  "mcpServers": {}\n}\n'
    (project_root / ".mcp.json").write_text(original)
    run_id = finished_keyless_run(fake_redis, fake_agent_client, project_root)
    body = preview(api, run_id, "project").json()
    real_write = keep._atomic_write

    def failing(path: Path, content: bytes, mode: int, expect: str | None = None) -> None:
        if path.name == "settings.local.json" and expect is not None:
            raise OSError(28, "No space left on device")
        real_write(path, content, mode, expect)

    monkeypatch.setattr(keep, "_atomic_write", failing)
    refused = keep_it(api, run_id, "project", body["expected_hash"])

    assert refused.status_code == 409 and refused.json()["error_code"] == "keep.write_failed"
    assert "put back" in refused.json()["message"]
    assert (project_root / ".mcp.json").read_text() == original
    assert not (project_root / ".claude" / "settings.local.json").exists()
    assert offers(api, run_id)[0]["state"] == "offered"


def test_a_symlinked_mcp_json_is_followed(fake_redis, fake_agent_client, project_root, stand_in, api, tmp_path) -> None:  # noqa: F811
    real = tmp_path / "shared-mcp.json"
    real.write_text('{"mcpServers": {}}')
    (project_root / ".mcp.json").symlink_to(real)
    run_id = finished_keyless_run(fake_redis, fake_agent_client, project_root)
    body = preview(api, run_id, "project").json()
    assert keep_it(api, run_id, "project", body["expected_hash"]).status_code == 200
    assert (project_root / ".mcp.json").is_symlink()
    assert CONFIG_NAME in json.loads(real.read_text())["mcpServers"]


def test_a_held_key_never_reaches_a_shared_entry(fake_redis, fake_agent_client, project_root, stand_in, api) -> None:  # noqa: F811
    run_id = finished_run_with_key(fake_redis, fake_agent_client, project_root, stand_in)
    body = preview(api, run_id, "project").json()
    assert keep_it(api, run_id, "project", body["expected_hash"]).status_code == 200
    entry = json.loads((project_root / ".mcp.json").read_text())["mcpServers"][CONFIG_NAME]
    assert all(KEY not in arg for arg in [entry["command"], *entry["args"]])
    assert KEY not in json.dumps(entry)


def test_two_keeps_at_once_write_one_entry(fake_redis, fake_agent_client, project_root, stand_in) -> None:  # noqa: F811
    run_id = finished_keyless_run(fake_redis, fake_agent_client, project_root)
    run = get_run(fake_redis, run_id)
    shown = keep.preview(fake_redis, run, project_root, NAME, "project")
    results: list[str] = []

    def one() -> None:
        try:
            keep.keep(fake_redis, run, project_root, NAME, "project", None, shown.expected_hash)
            results.append("kept")
        except keep.KeepError as exc:
            results.append(exc.code)

    threads = [threading.Thread(target=one) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    # Exactly one wins; the other is refused, by whichever check it reaches
    # first (the file changed, the offer is no longer open, or the name is
    # now taken).
    assert sorted(results)[1] == "kept" and results.count("kept") == 1
    assert sorted(results)[0] in {"keep.config_changed", "keep.not_offered", "keep.invalid_name"}
    assert list(json.loads((project_root / ".mcp.json").read_text())["mcpServers"]) == [CONFIG_NAME]


# --- names, files, offers ---------------------------------------------------------


def test_the_name_can_be_changed_but_not_to_one_in_use(fake_redis, fake_agent_client, project_root, stand_in, api) -> None:  # noqa: F811
    write_claude_json({"mcpServers": {"taken": {"command": "x"}}})
    run_id = finished_keyless_run(fake_redis, fake_agent_client, project_root)
    url = f"{base(run_id)}/{SERVER}/preview"
    for bad in ("taken", "has space", ""):
        refused = api.post(url, json={"place": "project", "name": bad})
        assert refused.status_code == 422 and refused.json()["error_code"] == "keep.invalid_name", bad
    body = api.post(url, json={"place": "project", "name": "cards"}).json()
    assert body["config_name"] == "cards" and '"cards"' in body["preview"]
    kept = api.post(f"{base(run_id)}/{SERVER}/keep", json={"place": "project", "name": "cards", "expected_hash": body["expected_hash"]})
    assert kept.json()["config_name"] == "cards" and kept.json()["message"].startswith("Kept cards in .mcp.json")
    assert "cards" in json.loads((project_root / ".mcp.json").read_text())["mcpServers"]


@pytest.mark.parametrize(
    ("file", "content"),
    [
        ("home", {"projects": []}),
        ("home", {"mcpServers": []}),
        ("home", {"projects": {"PROJECT": {"mcpServers": ["x"]}}}),
        ("project", {"mcpServers": "x"}),
    ],
)
def test_wrong_shapes_are_unreadable_and_never_overwritten(
    fake_redis, fake_agent_client, project_root, stand_in, api, file, content  # noqa: F811
) -> None:
    text = json.dumps(content).replace("PROJECT", str(project_root.resolve()))
    path = claude_json() if file == "home" else project_root / ".mcp.json"
    path.write_text(text)
    run_id = finished_keyless_run(fake_redis, fake_agent_client, project_root)
    refused = preview(api, run_id, "local" if file == "home" else "project")
    assert refused.status_code == 409 and refused.json()["error_code"] == "keep.unreadable"
    assert path.read_text() == text


def test_dismiss_after_keep_is_refused_and_the_state_has_a_ttl(
    fake_redis, fake_agent_client, project_root, stand_in, api  # noqa: F811
) -> None:
    run_id = finished_keyless_run(fake_redis, fake_agent_client, project_root)
    body = preview(api, run_id, "project").json()
    assert keep_it(api, run_id, "project", body["expected_hash"]).status_code == 200
    refused = api.post(f"{base(run_id)}/{SERVER}/dismiss")
    assert refused.status_code == 409
    assert offers(api, run_id)[0]["state"] == "kept"
    assert fake_redis.ttls[f"keep-offers:{run_id}"] == keep.STATE_TTL_SECONDS
    assert api.post(f"{base(run_id)}/{SERVER}/dismiss?scope=project").status_code == 409


def test_oversized_or_too_many_values_are_refused_unechoed(
    fake_redis, fake_agent_client, project_root, stand_in, api  # noqa: F811
) -> None:
    run_id = finished_keyless_run(fake_redis, fake_agent_client, project_root)
    url = f"{base(run_id)}/{SERVER}/keep"
    secret = "SENTINEL-oversize-"
    bodies = [
        {"place": "local", "expected_hash": "x", "values": {"K": secret + "x" * 10_001}},
        {"place": "local", "expected_hash": "x", "values": {f"K{i}": secret for i in range(21)}},
        {"place": "local", "expected_hash": "x", "values": {"K": secret}, "pad": "y" * 70_000},
    ]
    for body in bodies:
        response = api.post(url, json=body)
        assert response.status_code == 422 and secret not in response.text
    assert not claude_json().exists() and not (project_root / ".mcp.json").exists()


def test_unknown_runs_are_refused_on_every_endpoint(api) -> None:
    for method, path in (
        ("get", "/api/runs/nope/keep-offers"),
        ("post", f"/api/runs/nope/keep-offers/{SERVER}/preview"),
        ("post", f"/api/runs/nope/keep-offers/{SERVER}/keep"),
        ("post", f"/api/runs/nope/keep-offers/{SERVER}/dismiss"),
    ):
        kwargs = {"json": {"place": "local", "expected_hash": "x"}} if method == "post" else {}
        assert getattr(api, method)(path, **kwargs).status_code == 404, path


# --- the stop path ------------------------------------------------------------------


def test_a_run_stopped_after_its_server_started_offers_it_with_the_key_held(
    fake_redis, fake_agent_client, project_root, stand_in, api  # noqa: F811
) -> None:
    stand_in.expect("-")
    release = threading.Event()

    def slow(kwargs):
        # The server has started (runtime's mark_started); no tool call yet.
        release.wait(10)
        return "late"

    fake_agent_client.behaviors["a"] = slow
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([found_agent()]))
    wait_until(lambda: waiting_setup(fake_redis, run_id), 15)
    give_setup(fake_redis, run_id, "a", NAME, "run", {"PTCG_API_KEY": KEY})
    wait_until(lambda: (NAME, "run") in credentials.started(run_id), 20)

    stop_run(fake_redis, run_id)
    release.set()
    wait_until(lambda: get_run(fake_redis, run_id).status == "cancelled", 15)

    assert view(fake_redis, run_id).tool_calls == []
    assert credentials.held(run_id, (NAME, "run")) == {"PTCG_API_KEY": KEY}
    [offer] = offers(api, run_id)
    assert offer["state"] == "offered" and offer["needs"][0]["held"] is True
