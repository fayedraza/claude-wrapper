"""Story 4.1a: reading and merging the developer's Claude Code MCP config."""

from __future__ import annotations

from pathlib import Path

import pytest

from brain import claude_model
from dynamic_tools.config import expand_env, load_server_configs
from tests.dynamic_tools.conftest import write_json


def _by_name(project: Path, environ: dict | None = None):
    return {c.name: c for c in load_server_configs(project, environ or {})}


def test_nothing_configured(project: Path) -> None:
    assert load_server_configs(project, {}) == []


def test_reads_user_local_and_project_scopes(project: Path, home: Path) -> None:
    write_json(
        home / ".claude.json",
        {
            "mcpServers": {"u": {"command": "u-cmd"}},
            "projects": {str(project): {"mcpServers": {"l": {"command": "l-cmd"}}}},
        },
    )
    write_json(project / ".mcp.json", {"mcpServers": {"p": {"command": "p-cmd"}}})

    servers = _by_name(project)

    assert {n: (c.scope, c.approved) for n, c in servers.items()} == {
        "u": ("user", True),
        "l": ("local", True),
        "p": ("project", False),
    }


def test_local_beats_project_beats_user_and_wins_whole(project: Path, home: Path) -> None:
    write_json(
        home / ".claude.json",
        {
            "mcpServers": {"github": {"command": "user-cmd", "env": {"A": "1"}}, "db": {"command": "user-db"}},
            "projects": {str(project): {"mcpServers": {"github": {"command": "local-cmd"}}}},
        },
    )
    write_json(
        project / ".mcp.json",
        {"mcpServers": {"github": {"command": "project-cmd"}, "db": {"command": "project-db"}}},
    )

    servers = _by_name(project)

    assert servers["github"].scope == "local"
    assert servers["github"].command == "local-cmd"
    # Used whole: nothing merged in from the losing user entry.
    assert servers["github"].env == ()
    assert servers["github"].uses_credentials is False
    assert servers["db"].scope == "project"
    assert servers["db"].command == "project-db"


@pytest.mark.parametrize(
    ("where", "settings"),
    [
        ("claude_json", {"enabledMcpjsonServers": ["db"]}),
        ("claude_json", {"enableAllProjectMcpServers": True}),
        ("settings.json", {"enabledMcpjsonServers": ["db"]}),
        ("settings.local.json", {"enableAllProjectMcpServers": True}),
    ],
)
def test_project_server_approved_in_claude_code(project: Path, home: Path, where: str, settings: dict) -> None:
    write_json(project / ".mcp.json", {"mcpServers": {"db": {"command": "db"}, "other": {"command": "o"}}})
    if where == "claude_json":
        write_json(home / ".claude.json", {"projects": {str(project): settings}})
    else:
        write_json(project / ".claude" / where, settings)

    servers = _by_name(project)

    assert servers["db"].approved is True
    assert servers["other"].approved is (settings.get("enableAllProjectMcpServers") is True)


def test_rejected_project_server_is_absent(project: Path, home: Path) -> None:
    write_json(project / ".mcp.json", {"mcpServers": {"db": {"command": "db"}}})
    write_json(
        home / ".claude.json",
        {"projects": {str(project): {"enableAllProjectMcpServers": True, "disabledMcpjsonServers": ["db"]}}},
    )

    assert _by_name(project) == {}


def test_managed_file_replaces_every_other_source(project: Path, home: Path, tmp_path: Path, monkeypatch) -> None:
    managed = tmp_path / "managed"
    write_json(managed / "managed-mcp.json", {"mcpServers": {"corp": {"type": "http", "url": "https://corp"}}})
    monkeypatch.setattr(claude_model, "default_managed_dir", lambda: managed)
    write_json(home / ".claude.json", {"mcpServers": {"u": {"command": "u"}}})
    write_json(project / ".mcp.json", {"mcpServers": {"p": {"command": "p"}}})

    servers = _by_name(project)

    assert list(servers) == ["corp"]
    assert servers["corp"].scope == "managed"
    assert servers["corp"].kind == "http"


@pytest.mark.parametrize(
    ("entry", "kind", "transport"),
    [
        ({"command": "x"}, "stdio", "local"),
        ({"type": "stdio", "command": "x"}, "stdio", "local"),
        ({"type": "http", "url": "u"}, "http", "remote"),
        ({"type": "streamable-http", "url": "u"}, "http", "remote"),
        ({"type": "sse", "url": "u"}, "sse", "remote"),
        ({"type": "ws", "url": "u"}, "ws", "remote"),
    ],
)
def test_entry_shapes(project: Path, home: Path, entry: dict, kind: str, transport: str) -> None:
    write_json(home / ".claude.json", {"mcpServers": {"s": entry}})

    config = _by_name(project)["s"]

    assert (config.kind, config.transport) == (kind, transport)


def test_env_expansion_everywhere(project: Path, home: Path) -> None:
    write_json(
        home / ".claude.json",
        {
            "mcpServers": {
                "s": {
                    "command": "${BIN:-node}",
                    "args": ["--token=${TOKEN}", "${MISSING}"],
                    "env": {"T": "${TOKEN}", "D": "${UNSET:-fallback}"},
                },
                "r": {"type": "http", "url": "https://${HOST}/mcp", "headers": {"Authorization": "Bearer ${TOKEN}"}},
            }
        },
    )

    servers = _by_name(project, {"TOKEN": "tok-123", "HOST": "example.com"})

    s, r = servers["s"], servers["r"]
    assert s.command == "node"
    assert s.args == ("--token=tok-123", "${MISSING}")
    assert dict(s.env) == {"T": "tok-123", "D": "fallback"}
    assert r.url == "https://example.com/mcp"
    assert dict(r.headers) == {"Authorization": "Bearer tok-123"}
    assert s.uses_credentials and r.uses_credentials
    # An unset ${VAR} with no default is a config error: never started.
    assert s.problem == "Missing environment variable MISSING"
    assert s.problem_status == "missing_env"
    assert not s.startable
    assert r.problem is None and r.startable


def test_expand_env_forms() -> None:
    env = {"A": "1"}
    assert expand_env("${A}-${B:-two}-${C}-$A", env) == "1-two-${C}-$A"


def test_config_repr_hides_values(project: Path, home: Path) -> None:
    write_json(home / ".claude.json", {"mcpServers": {"s": {"command": "c", "env": {"T": "sentinel-secret"}}}})

    config = _by_name(project)["s"]

    assert "sentinel-secret" not in repr(config)
    assert "sentinel-secret" not in str(config)


def test_malformed_files_are_ignored(project: Path, home: Path) -> None:
    (home / ".claude.json").write_text("{not json", encoding="utf-8")
    write_json(project / ".mcp.json", {"mcpServers": ["nope"]})

    assert load_server_configs(project, {}) == []


# ---- Claude Code parity -----------------------------------------------


@pytest.mark.parametrize(
    "entry",
    [
        {"command": ["node"]},
        {"command": "node", "env": {"PORT": 8080}},
        {"command": "node", "args": ["a", 1]},
        {"type": "http", "url": "u", "headers": {"X": None}},
        {"type": "http", "url": 5},
    ],
)
def test_wrong_value_types_are_invalid_config(project: Path, home: Path, entry: dict) -> None:
    write_json(home / ".claude.json", {"mcpServers": {"s": entry}})

    config = _by_name(project)["s"]

    assert (config.problem, config.problem_status, config.startable) == ("invalid config", "invalid_config", False)


def test_user_settings_approve_project_servers(project: Path, home: Path, monkeypatch, tmp_path: Path) -> None:
    write_json(project / ".mcp.json", {"mcpServers": {"db": {"command": "db"}, "x": {"command": "x"}}})
    write_json(home / ".claude" / "settings.json", {"enabledMcpjsonServers": ["db"]})

    assert {n: c.approved for n, c in _by_name(project).items()} == {"db": True, "x": False}

    # CLAUDE_CONFIG_DIR moves the user settings file, as Claude Code does.
    config_dir = tmp_path / "config"
    write_json(config_dir / "settings.json", {"enableAllProjectMcpServers": True})
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    assert {n: c.approved for n, c in _by_name(project).items()} == {"db": True, "x": True}


def _managed(tmp_path: Path, monkeypatch, settings: dict) -> None:
    managed = tmp_path / "managed"
    write_json(managed / "managed-settings.json", settings)
    monkeypatch.setattr(claude_model, "default_managed_dir", lambda: managed)


def test_managed_settings_approve_and_reject_project_servers(project: Path, tmp_path: Path, monkeypatch) -> None:
    write_json(project / ".mcp.json", {"mcpServers": {"db": {"command": "db"}, "x": {"command": "x"}}})
    write_json(project / ".claude" / "settings.json", {"enableAllProjectMcpServers": True})
    _managed(tmp_path, monkeypatch, {"disabledMcpjsonServers": ["x"]})

    assert {n: c.approved for n, c in _by_name(project).items()} == {"db": True}


# ---- managed allow/deny lists ------------------------------------------


def _servers_for_policy(home: Path) -> None:
    write_json(
        home / ".claude.json",
        {
            "mcpServers": {
                "github": {"command": "npx", "args": ["-y", "gh-mcp"]},
                "corp": {"type": "http", "url": "https://mcp.corp.example/api"},
                "other": {"type": "sse", "url": "https://elsewhere.example/sse"},
            }
        },
    )


def _blocked(project: Path) -> dict[str, bool]:
    return {n: c.blocked for n, c in _by_name(project).items()}


def test_no_policy_blocks_nothing(project: Path, home: Path) -> None:
    _servers_for_policy(home)

    assert _blocked(project) == {"corp": False, "github": False, "other": False}


@pytest.mark.parametrize(
    ("policy", "expected"),
    [
        ({"deniedMcpServers": [{"serverName": "github"}]}, {"corp": False, "github": True, "other": False}),
        ({"deniedMcpServers": [{"serverUrl": "https://*.corp.example/*"}]}, {"corp": True, "github": False, "other": False}),
        ({"deniedMcpServers": [{"serverCommand": ["npx", "-y", "gh-mcp"]}]}, {"corp": False, "github": True, "other": False}),
        ({"deniedMcpServers": [{"serverCommand": ["npx"]}]}, {"corp": False, "github": False, "other": False}),
        ({"allowedMcpServers": []}, {"corp": True, "github": True, "other": True}),
        ({"allowedMcpServers": [{"serverName": "github"}]}, {"corp": True, "github": False, "other": True}),
        (
            {"allowedMcpServers": [{"serverUrl": "https://mcp.corp.example/*"}, {"serverName": "other"}]},
            {"corp": False, "github": True, "other": False},
        ),
        # The deny list wins over the allow list.
        (
            {"allowedMcpServers": [{"serverName": "github"}], "deniedMcpServers": [{"serverName": "github"}]},
            {"corp": True, "github": True, "other": True},
        ),
    ],
)
def test_policy_lists(project: Path, home: Path, tmp_path: Path, monkeypatch, policy: dict, expected: dict) -> None:
    _servers_for_policy(home)
    _managed(tmp_path, monkeypatch, policy)

    assert _blocked(project) == expected


def test_policy_also_applies_to_managed_mcp_servers(project: Path, tmp_path: Path, monkeypatch) -> None:
    managed = tmp_path / "managed"
    write_json(managed / "managed-mcp.json", {"mcpServers": {"corp": {"type": "http", "url": "https://corp"}}})
    write_json(managed / "managed-settings.json", {"deniedMcpServers": [{"serverName": "corp"}]})
    monkeypatch.setattr(claude_model, "default_managed_dir", lambda: managed)

    assert _blocked(project) == {"corp": True}
