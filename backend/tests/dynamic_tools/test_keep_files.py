"""Story 4.3b: the credential hold, the saved entry's templates, and the
file writing rules of `dynamic_tools.keep` (temp HOME, no real files)."""

from __future__ import annotations

import json
from pathlib import Path

from dynamic_tools import credentials, keep, registry, scrub
from dynamic_tools.config import load_server_configs
from dynamic_tools.models import FixedValue, InstallSpec, ServerSummary, SetupNeed
from tests.engine.conftest import wait_until

KEY = ("io.github.x/srv", "run")


# --- the hold ------------------------------------------------------------------


def test_a_finished_runs_values_are_held_then_cleared_by_the_timer() -> None:
    credentials.open_run("r1")
    credentials.give("r1", KEY, {"K": "SENTINEL-hold-1"})
    credentials.end_run("r1", hold_seconds=0.2)

    # Held for the offer, never for starting a server.
    assert credentials.held("r1", KEY) == {"K": "SENTINEL-hold-1"}
    assert credentials.get("r1", KEY) is None
    assert "SENTINEL-hold-1" not in scrub.scrub_known("x SENTINEL-hold-1 y")
    # Ending it again never extends the hold.
    credentials.end_run("r1", hold_seconds=1000)
    # The timer clears it, with nobody asking.
    wait_until(lambda: "r1" not in credentials._runs, 5)
    assert credentials.held("r1", KEY) is None
    assert "SENTINEL-hold-1" in scrub.scrub_known("x SENTINEL-hold-1 y")


def test_the_hold_is_thirty_minutes() -> None:
    assert credentials.HOLD_SECONDS == 30 * 60


def test_release_clear_all_and_reopening_drop_held_values() -> None:
    for run_id in ("r1", "r2", "r3"):
        credentials.open_run(run_id)
        credentials.give(run_id, KEY, {"K": f"v-{run_id}"})
        credentials.end_run(run_id)
    credentials.release("r1", KEY)
    assert credentials.held("r1", KEY) is None
    # A run opened again asks again.
    credentials.open_run("r2")
    assert credentials.held("r2", KEY) is None and credentials.get("r2", KEY) is None
    credentials.clear_all()
    assert credentials.held("r3", KEY) is None and credentials._runs == {}


def test_a_run_with_nothing_given_holds_nothing() -> None:
    credentials.open_run("r1")
    credentials.end_run("r1")
    assert "r1" not in credentials._runs


def test_started_marks_are_names_only() -> None:
    credentials.mark_started("r1", KEY)
    credentials.mark_started(None, KEY)
    assert credentials.started("r1") == {KEY}
    assert credentials.started("other") == set()


# --- the entry -----------------------------------------------------------------


def remote() -> ServerSummary:
    return ServerSummary(
        name="com.example/cards",
        scope="run",
        origin="registry",
        official="example.com",  # Story 4.3e: only a company's own server runs
        install=InstallSpec(
            registry_name="com.example/cards",
            version="1.0.0",
            remote_url="https://cards.example.com/mcp",
            remote_type="http",
            fixed_headers=[FixedValue(name="X-Client", value="wrapper")],
        ),
        setup_needs=[SetupNeed(name="X-Api-Key", kind="header")],
    )


def test_a_remote_entry_uses_type_url_and_header_references_in_the_project(tmp_path: Path) -> None:
    project = keep._entry(remote(), "project", None, masked=False)
    assert project == {
        "type": "http",
        "url": "https://cards.example.com/mcp",
        "headers": {"X-Client": "wrapper", "X-Api-Key": "${X_API_KEY}"},
    }
    local = keep._entry(remote(), "local", {"X-Api-Key": "SENTINEL-h"}, masked=False)
    assert local["headers"]["X-Api-Key"] == "SENTINEL-h"
    assert keep._entry(remote(), "local", None, masked=True)["headers"]["X-Api-Key"] == keep.MASK
    # The reader accepts what is written.
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {"cards": project}}))
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.local.json").write_text(json.dumps({"enabledMcpjsonServers": ["cards"]}))
    [config] = load_server_configs(tmp_path, {"X_API_KEY": "k"})
    assert (config.kind, config.url, dict(config.headers)["X-Api-Key"], config.approved) == (
        "http",
        "https://cards.example.com/mcp",
        "k",
        True,
    )


def test_declared_secret_values_are_references_in_the_project_and_masked_in_the_preview() -> None:
    summary = ServerSummary(
        name="io.github.x/srv",
        scope="run",
        origin="registry",
        official="example.com",  # Story 4.3e: only a company's own server runs
        install=InstallSpec(
            registry_name="io.github.x/srv",
            version="2.0.0",
            package_type="pypi",
            identifier="srv",
            package_version="2.0.0",
            fixed_env=[FixedValue(name="MODE", value="fast"), FixedValue(name="TOKEN", value="dflt", secret=True)],
        ),
    )
    assert keep._entry(summary, "project", None, masked=False) == {
        "type": "stdio",
        "command": "uvx",
        "args": ["srv==2.0.0"],
        "env": {"MODE": "fast", "TOKEN": "${TOKEN}"},
    }
    assert keep._entry(summary, "local", None, masked=True)["env"]["TOKEN"] == keep.MASK
    assert keep._env_notes(summary) == ["Set TOKEN in your environment before using it"]
    # The runtime config comes from the same templates.
    config = registry.server_config(summary, None, Path("/p"))
    assert (config.command, config.args, dict(config.env)) == ("uvx", ("srv==2.0.0",), {"MODE": "fast", "TOKEN": "dflt"})


def test_config_names_come_from_the_registry_name() -> None:
    assert keep.config_name("io.github.ann/pokemon-tcg") == "pokemon-tcg"
    assert keep.config_name("com.example/a.b c") == "a-b-c"


# --- files -----------------------------------------------------------------------


def test_the_files_own_style_is_kept() -> None:
    data = {"a": 1, "b": {"c": [1, 2]}}
    assert keep._dumps(data, '{\n\t"a": 0\n}') == '{\n\t"a": 1,\n\t"b": {\n\t\t"c": [\n\t\t\t1,\n\t\t\t2\n\t\t]\n\t}\n}'
    assert keep._dumps(data, '{"a":0}\n') == '{"a":1,"b":{"c":[1,2]}}\n'
    assert keep._dumps(data, '{"a": 0, "x": 1}') == '{"a": 1, "b": {"c": [1, 2]}}'
    assert keep._dumps(data, None).startswith('{\n  "a": 1')


def test_only_the_last_five_claude_json_backups_are_kept() -> None:
    folder = keep.backups_dir()
    folder.mkdir(parents=True)
    for n in range(6):
        (folder / f"claude.json.2000010{n}T000000000000Z").write_text(json.dumps({"n": n}))
    path = Path.home() / ".claude.json"
    path.write_text(json.dumps({"n": "now"}))
    keep._backup(keep._load(path, "~/.claude.json"), folder, "claude.json")
    backups = sorted(folder.glob("claude.json.*"))
    assert [json.loads(p.read_text())["n"] for p in backups] == [2, 3, 4, 5, "now"]
    assert backups[-1].stat().st_mode & 0o777 == 0o600


def test_a_write_keeps_the_files_permissions_and_follows_a_link(tmp_path: Path) -> None:
    real = tmp_path / "real.json"
    real.write_text("{}")
    real.chmod(0o600)
    link = tmp_path / "link.json"
    link.symlink_to(real)
    keep._atomic_write(link, b'{"a": 1}', 0o644)
    assert link.is_symlink() and json.loads(real.read_text()) == {"a": 1}
    assert real.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


def test_a_declared_secret_fixed_header_is_a_reference_and_colliding_variables_get_a_suffix() -> None:
    summary = ServerSummary(
        name="com.example/cards",
        scope="run",
        origin="registry",
        official="example.com",  # Story 4.3e: only a company's own server runs
        install=InstallSpec(
            registry_name="com.example/cards",
            version="1.0.0",
            remote_url="https://cards.example.com/mcp",
            remote_type="sse",
            fixed_headers=[FixedValue(name="X-Secret", value="SENTINEL-declared", secret=True)],
        ),
        setup_needs=[SetupNeed(name="X-Api-Key", kind="header"), SetupNeed(name="X_API_KEY", kind="header")],
    )
    entry = keep._entry(summary, "project", None, masked=False)
    assert entry == {
        "type": "sse",
        "url": "https://cards.example.com/mcp",
        "headers": {"X-Secret": "${X_SECRET}", "X-Api-Key": "${X_API_KEY}", "X_API_KEY": "${X_API_KEY_2}"},
    }
    assert keep._env_notes(summary) == [
        f"Set {var} in your environment before using it" for var in ("X_API_KEY", "X_API_KEY_2", "X_SECRET")
    ]
    assert "SENTINEL-declared" not in json.dumps(keep._entry(summary, "local", None, masked=True))


def test_line_endings_and_ascii_escaping_are_kept() -> None:
    data = {"name": "café"}
    assert keep._dumps(data, '{\r\n  "a": 1\r\n}\r\n') == '{\r\n  "name": "café"\r\n}\r\n'
    assert keep._dumps(data, '{\n  "a": "caf\\u00e9"\n}') == '{\n  "name": "caf\\u00e9"\n}'


def test_expired_started_marks_are_not_returned() -> None:
    credentials.mark_started("r1", KEY)
    with credentials._lock:
        credentials._started["r1"] = (credentials._started["r1"][0] - credentials.STARTED_SECONDS - 1, {KEY})
    assert credentials.started("r1") == set()


def test_rejected_values_stay_scrubbed_until_the_agents_have_stopped() -> None:
    credentials.open_run("r1")
    credentials.give("r1", KEY, {"K": "SENTINEL-rejected-1"})
    credentials.reject("r1", KEY, {"K": "SENTINEL-rejected-1"})
    credentials.end_run("r1", final=False)  # Stop: agents may still be stopping
    assert credentials.held("r1", KEY) is None  # a rejected value is never held
    assert "SENTINEL-rejected-1" not in scrub.scrub_known("x SENTINEL-rejected-1")
    credentials.end_run("r1")  # the run's thread ended
    assert "r1" not in credentials._runs
    assert "SENTINEL-rejected-1" in scrub.scrub_known("x SENTINEL-rejected-1")
