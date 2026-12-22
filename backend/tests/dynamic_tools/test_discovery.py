"""Story 4.1a: listing the tools of configured MCP servers with real stdio
servers built with FastMCP in temp folders: which servers start, how they
are stopped, failures, and the cache."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from dynamic_tools import discovery
from dynamic_tools.discovery import discover_servers, known_servers
from tests.dynamic_tools.conftest import started_pids, write_json

SECRET = "sentinel-tok-9f3a7c"


def _gone(pid: int) -> bool:
    """Whether `pid` has exited (a zombie waiting to be reaped counts).
    A stdio server's process group is waited for before discovery returns,
    so this is never checked too early."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False).stdout.strip()
    return state == "" or state.startswith("Z")


def _local(home: Path, project: Path, servers: dict, **extra) -> None:
    write_json(home / ".claude.json", {"projects": {str(project): {"mcpServers": servers, **extra}}})


def test_no_servers(project: Path) -> None:
    assert discover_servers(project) == []


def test_local_server_is_started_listed_and_stopped(project: Path, home: Path, stdio_entry, pid_file: Path) -> None:
    _local(home, project, {"github": stdio_entry()})

    [server] = discover_servers(project)

    assert (server.name, server.scope, server.transport, server.status) == ("github", "local", "local", "available")
    tools = {t.name: t for t in server.tools}
    assert tools["search_issues"].description == "Search the issues."
    # Read-only declared: no flag. Unannotated: can make changes.
    assert tools["search_issues"].can_make_changes is False
    assert tools["create_issue"].can_make_changes is True
    assert server.uses_credentials is False
    assert server.tools_truncated is False
    pids = started_pids(pid_file)
    assert len(pids) == 1
    assert _gone(pids[0])


def _group_kill_allowed() -> bool:
    probe = subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"], start_new_session=True)
    try:
        os.killpg(probe.pid, signal.SIGTERM)
    except PermissionError:
        probe.kill()
        return False
    finally:
        probe.wait()
    return True


def test_the_servers_whole_process_group_is_stopped(
    project: Path, home: Path, spawning_script: Path, pid_file: Path, tmp_path: Path
) -> None:
    if not _group_kill_allowed():
        pytest.skip("this environment forbids signalling a process group (sandbox); only the server is stopped")
    grandchild_file = tmp_path / "grandchild.txt"
    _local(
        home,
        project,
        {"github": {"command": sys.executable, "args": [str(spawning_script), str(pid_file), str(grandchild_file)]}},
    )

    [server] = discover_servers(project)

    assert server.status == "available"
    [server_pid] = started_pids(pid_file)
    grandchild = int(grandchild_file.read_text())
    assert _gone(server_pid)
    assert _gone(grandchild)


def test_approved_project_server_is_started(project: Path, home: Path, stdio_entry) -> None:
    write_json(project / ".mcp.json", {"mcpServers": {"db": stdio_entry()}})
    write_json(home / ".claude.json", {"projects": {str(project): {"enabledMcpjsonServers": ["db"]}}})

    [server] = discover_servers(project)

    assert (server.scope, server.status) == ("project", "available")
    assert server.tools


def test_same_name_uses_the_local_entry(project: Path, home: Path, stdio_entry) -> None:
    write_json(project / ".mcp.json", {"mcpServers": {"github": {"command": "/nonexistent/project-cmd"}}})
    _local(home, project, {"github": stdio_entry()}, enableAllProjectMcpServers=True)

    [server] = discover_servers(project)

    assert (server.scope, server.status) == ("local", "available")


def test_unapproved_project_server_is_never_started(project: Path, stdio_entry, pid_file: Path) -> None:
    write_json(project / ".mcp.json", {"mcpServers": {"db": stdio_entry()}})

    [server] = discover_servers(project)

    assert (server.status, server.reason) == ("not_approved", "Not approved in Claude Code yet")
    assert server.tools == []
    assert started_pids(pid_file) == []


def test_rejected_project_server_is_absent(project: Path, home: Path, stdio_entry, pid_file: Path) -> None:
    write_json(project / ".mcp.json", {"mcpServers": {"db": stdio_entry()}})
    write_json(
        home / ".claude.json",
        {"projects": {str(project): {"enableAllProjectMcpServers": True, "disabledMcpjsonServers": ["db"]}}},
    )

    assert discover_servers(project) == []
    assert started_pids(pid_file) == []


def test_policy_blocked_server_is_never_started(
    project: Path, home: Path, stdio_entry, pid_file: Path, tmp_path: Path, monkeypatch
) -> None:
    from brain import claude_model

    managed = tmp_path / "managed"
    write_json(managed / "managed-settings.json", {"deniedMcpServers": [{"serverName": "github"}]})
    monkeypatch.setattr(claude_model, "default_managed_dir", lambda: managed)
    _local(home, project, {"github": stdio_entry()})

    [server] = discover_servers(project)

    assert (server.status, server.reason) == ("blocked", "Blocked by your organisation's policy")
    assert started_pids(pid_file) == []


def test_missing_variable_is_a_config_error(project: Path, home: Path, stdio_entry, pid_file: Path) -> None:
    _local(home, project, {"github": stdio_entry(env={"DEMO_TOKEN": "${WRAPPER_TEST_UNSET_VAR}"})})

    [server] = discover_servers(project)

    assert (server.status, server.reason) == ("missing_env", "Missing environment variable WRAPPER_TEST_UNSET_VAR")
    assert started_pids(pid_file) == []


def test_invalid_config_is_never_started(project: Path, home: Path, stdio_entry, pid_file: Path) -> None:
    _local(home, project, {"github": stdio_entry(env={"PORT": 8080})})

    [server] = discover_servers(project)

    assert (server.status, server.reason) == ("invalid_config", "invalid config")
    assert started_pids(pid_file) == []


def test_unsupported_type(project: Path, home: Path) -> None:
    _local(home, project, {"sock": {"type": "ws", "url": "ws://localhost:1"}})

    [server] = discover_servers(project)

    assert (server.status, server.reason) == ("unsupported", "Type ws isn't supported yet")


def test_bad_command_is_listed_as_failed(project: Path, home: Path) -> None:
    _local(home, project, {"broken": {"command": f"/nonexistent/{SECRET}/bin", "env": {"T": SECRET}}})

    [server] = discover_servers(project)

    assert server.status == "failed"
    assert server.reason is not None and server.reason.startswith("Couldn't start: ")
    assert server.tools == []
    assert SECRET not in server.reason
    assert server.uses_credentials is True


def test_a_crashing_server_reason_is_scrubbed(project: Path, home: Path) -> None:
    code = f"import sys; sys.stdout.write('{SECRET}\\n'); sys.exit(3)"
    _local(home, project, {"crash": {"command": sys.executable, "args": ["-c", code], "env": {"T": SECRET}}})

    [server] = discover_servers(project, timeout=3.0)

    assert server.status == "failed"
    assert SECRET not in (server.reason or "")


def test_a_server_that_never_answers_times_out_and_is_stopped(
    project: Path, home: Path, silent_script: Path, pid_file: Path
) -> None:
    _local(home, project, {"slow": {"command": sys.executable, "args": [str(silent_script), str(pid_file)]}})

    [server] = discover_servers(project, timeout=1.0)

    assert server.status == "failed"
    assert server.reason == "Couldn't start: it didn't respond within 1 second"
    pids = started_pids(pid_file)
    assert len(pids) == 1
    assert _gone(pids[0])


def test_servers_start_in_parallel(project: Path, home: Path, silent_script: Path, pid_file: Path) -> None:
    entry = {"command": sys.executable, "args": [str(silent_script), str(pid_file)]}
    _local(home, project, {"a": entry})
    started = time.monotonic()
    discover_servers(project, timeout=1.0)
    one = time.monotonic() - started

    discovery.clear_cache()
    _local(home, project, {"a": entry, "b": entry, "c": entry})
    started = time.monotonic()
    servers = discover_servers(project, timeout=1.0)
    three = time.monotonic() - started

    # One after another would take about three times as long as one.
    assert three < 2 * one
    assert [s.status for s in servers] == ["failed", "failed", "failed"]
    pids = started_pids(pid_file)
    assert len(pids) == 4
    assert all(_gone(p) for p in pids)


def test_env_is_expanded_for_starting(project: Path, home: Path, stdio_entry, pid_file: Path, monkeypatch) -> None:
    monkeypatch.setenv("DEMO_SECRET", SECRET)
    _local(home, project, {"github": stdio_entry(env={"DEMO_TOKEN": "${DEMO_SECRET}"})})

    [server] = discover_servers(project)

    assert server.status == "available"
    assert pid_file.read_text().split()[1] == SECRET
    assert server.uses_credentials is True
    assert SECRET not in server.model_dump_json()


def test_results_are_cached_until_the_config_changes(project: Path, home: Path, stdio_entry, pid_file: Path) -> None:
    _local(home, project, {"github": stdio_entry()})

    discover_servers(project)
    discover_servers(project)
    assert len(started_pids(pid_file)) == 1

    _local(home, project, {"github": stdio_entry(env={"X": "changed"})})
    discover_servers(project)
    assert len(started_pids(pid_file)) == 2
    # The older fingerprint was replaced, not kept beside the new one.
    assert len(discovery._cache) == 1


def test_cache_expires(project: Path, home: Path, stdio_entry, pid_file: Path, monkeypatch) -> None:
    _local(home, project, {"github": stdio_entry()})
    monkeypatch.setattr(discovery, "CACHE_SECONDS", -1.0)

    discover_servers(project)
    discover_servers(project)

    assert len(started_pids(pid_file)) == 2


def test_failures_are_cached_only_briefly(project: Path, home: Path, silent_script: Path, pid_file: Path, monkeypatch) -> None:
    _local(home, project, {"slow": {"command": sys.executable, "args": [str(silent_script), str(pid_file)]}})

    discover_servers(project, timeout=1.0)
    discover_servers(project, timeout=1.0)
    assert len(started_pids(pid_file)) == 1

    monkeypatch.setattr(discovery, "FAILURE_CACHE_SECONDS", -1.0)
    discovery.clear_cache()
    discover_servers(project, timeout=1.0)
    discover_servers(project, timeout=1.0)
    assert len(started_pids(pid_file)) == 3


def test_concurrent_requests_share_one_start(project: Path, home: Path, stdio_entry, pid_file: Path) -> None:
    _local(home, project, {"github": stdio_entry()})
    results: list = []

    threads = [threading.Thread(target=lambda: results.append(discover_servers(project))) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert [r[0].status for r in results] == ["available"] * 3
    assert len(started_pids(pid_file)) == 1


def test_known_servers_never_starts_and_reuses_the_last_listing(
    project: Path, home: Path, stdio_entry, pid_file: Path
) -> None:
    _local(home, project, {"github": stdio_entry()})

    [before] = known_servers(project)
    assert (before.status, before.reason) == ("not_checked", "Tools not listed recently")
    assert started_pids(pid_file) == []

    discover_servers(project)
    [after] = known_servers(project)
    assert after.status == "available"
    assert {t.name for t in after.tools} == {"search_issues", "create_issue"}
    assert len(started_pids(pid_file)) == 1
