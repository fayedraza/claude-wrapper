"""The developer's configured Claude Code MCP servers for one project
(Story 4.1a): read and merged per request, env-expanded, with Claude Code's
own approval rules for `.mcp.json` servers and the organisation's managed
allow/deny lists.

Sources, read fresh on every call (so tests' temp HOME is honoured):
- project: `<project>/.mcp.json` -> `mcpServers`
- user:    `~/.claude.json` -> `mcpServers`
- local:   `~/.claude.json` -> `projects["<abs project path>"].mcpServers`
If Claude Code's system `managed-mcp.json` exists, only its servers are used.

A name in several scopes: local beats project beats user, and the winning
entry is used whole. Nothing here writes to any of these files.

Approval of `.mcp.json` servers (`enableAllProjectMcpServers`,
`enabledMcpjsonServers`, `disabledMcpjsonServers`) is read from the
project's `~/.claude.json` entry, the project's `.claude/settings*.json`,
the user's `~/.claude/settings.json` (or `$CLAUDE_CONFIG_DIR/settings.json`)
and managed settings. A rejection anywhere wins.

Managed `allowedMcpServers`/`deniedMcpServers` (entries match by
`serverName`, `serverUrl` with `*` wildcards, or `serverCommand`, the exact
argv): the deny list wins; no allow list means no restriction, and an empty
one allows nothing.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from brain import claude_model
from brain.json_files import read_json_object

from .models import ServerConfig, ServerScope, ServerStatus
from .scrub import secret_parts

MCP_JSON = ".mcp.json"
MANAGED_MCP_FILE = "managed-mcp.json"
BLOCKED_REASON = "Blocked by your organisation's policy"
INVALID_REASON = "invalid config"

_HTTP_TYPES = {"http", "streamable-http"}
_KNOWN_KINDS = {"stdio", "http", "sse"}

_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


class _InvalidConfig(ValueError):
    pass


def expand_env(value: str, environ: Mapping[str, str], missing: set[str] | None = None) -> str:
    """`${VAR}` and `${VAR:-default}`, as Claude Code expands them. An unset
    variable with no default stays literal and is added to `missing`."""

    def _sub(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        if name in environ:
            return environ[name]
        if default is not None:
            return default
        if missing is not None:
            missing.add(name)
        return match.group(0)

    return _VAR.sub(_sub, value)


def managed_mcp_path() -> Path | None:
    managed_dir = claude_model.default_managed_dir()
    return managed_dir / MANAGED_MCP_FILE if managed_dir is not None else None


def managed_settings() -> list[dict]:
    """Managed settings files, highest precedence first (as Claude Code and
    `brain.claude_model` read them)."""
    managed_dir = claude_model.default_managed_dir()
    if managed_dir is None:
        return []
    return [data for _, data in claude_model._managed_files(managed_dir)]


def _user_settings() -> dict:
    path = claude_model._user_settings_path(None, os.environ)
    if path is None:
        return {}
    try:
        return read_json_object(path)
    except OSError:
        return {}


def _read(path: Path) -> dict:
    try:
        return read_json_object(path)
    except OSError:
        return {}


def _servers_in(data: Mapping[str, Any]) -> dict[str, dict]:
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        return {}
    return {str(name): entry for name, entry in servers.items() if isinstance(entry, dict)}


def _string_list(value: Any) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _project_entry(claude_json: Mapping[str, Any], project_root: Path) -> dict:
    projects = claude_json.get("projects")
    if not isinstance(projects, dict):
        return {}
    for key in (str(project_root.resolve()), str(project_root)):
        entry = projects.get(key)
        if isinstance(entry, dict):
            return entry
    return {}


def _approval(sources: list[Mapping[str, Any]]) -> tuple[bool, set[str], set[str]]:
    """`(enable_all, enabled, disabled)` for `.mcp.json` servers."""
    enable_all = False
    enabled: set[str] = set()
    disabled: set[str] = set()
    for source in sources:
        enable_all = enable_all or source.get("enableAllProjectMcpServers") is True
        enabled.update(_string_list(source.get("enabledMcpjsonServers")))
        disabled.update(_string_list(source.get("disabledMcpjsonServers")))
    return enable_all, enabled, disabled


# ---- managed policy ----------------------------------------------------


class Policy:
    """The organisation's managed allow and deny lists."""

    def __init__(self, managed: list[dict]) -> None:
        self.denied: list[dict] = []
        self.allowed: list[dict] | None = None
        for data in managed:
            denied = data.get("deniedMcpServers")
            if isinstance(denied, list):
                self.denied += [e for e in denied if isinstance(e, dict)]
            allowed = data.get("allowedMcpServers")
            if self.allowed is None and isinstance(allowed, list):
                self.allowed = [e for e in allowed if isinstance(e, dict)]

    @staticmethod
    def _url_matches(pattern: str, url: str) -> bool:
        regex = "^" + ".*".join(re.escape(part) for part in pattern.split("*")) + "$"
        return re.match(regex, url) is not None

    def _matches(self, entry: Mapping[str, Any], name: str, command: list[str] | None, url: str | None) -> bool:
        if "serverName" in entry:
            return entry["serverName"] == name
        if "serverUrl" in entry:
            return url is not None and isinstance(entry["serverUrl"], str) and self._url_matches(entry["serverUrl"], url)
        if "serverCommand" in entry:
            return command is not None and entry["serverCommand"] == command
        return False

    def blocks(self, name: str, command: list[str] | None, url: str | None) -> bool:
        if any(self._matches(e, name, command, url) for e in self.denied):
            return True
        if self.allowed is None:
            return False
        return not any(self._matches(e, name, command, url) for e in self.allowed)


# ---- one entry ---------------------------------------------------------


def _str(value: Any, *, required: bool = False) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise _InvalidConfig
    return value


def _str_map(value: Any) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
        raise _InvalidConfig
    return {str(k): v for k, v in value.items()}


def _str_args(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise _InvalidConfig
    return list(value)


# Bounds for a server's own tool-call `timeout` (seconds).
MIN_TOOL_TIMEOUT = 1.0
MAX_TOOL_TIMEOUT = 1800.0


def _tool_timeout(value: Any) -> float | None:
    """A server's `timeout`, in milliseconds, as seconds; None when unset or
    not a positive number (Story 4.1b)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
        return None
    return min(max(float(value) / 1000.0, MIN_TOOL_TIMEOUT), MAX_TOOL_TIMEOUT)


def _to_config(
    name: str,
    scope: ServerScope,
    entry: Mapping[str, Any],
    *,
    approved: bool,
    policy: Policy,
    project_root: Path,
    environ: Mapping[str, str],
) -> ServerConfig:
    raw_type = entry.get("type")
    kind = "stdio" if raw_type is None else str(raw_type).strip().lower()
    if kind in _HTTP_TYPES:
        kind = "http"
    if kind not in _KNOWN_KINDS:
        kind = str(raw_type)
    base: dict[str, Any] = {
        "name": name,
        "scope": scope,
        "kind": kind,
        "approved": approved,
        "cwd": str(project_root),
        "tool_timeout": _tool_timeout(entry.get("timeout")),
    }

    try:
        raw_command = _str(entry.get("command"))
        raw_args = _str_args(entry.get("args"))
        raw_env = _str_map(entry.get("env"))
        raw_url = _str(entry.get("url"))
        raw_headers = _str_map(entry.get("headers"))
    except _InvalidConfig:
        uses = bool(entry.get("env") or entry.get("headers"))
        blocked = policy.blocks(name, None, None)
        return ServerConfig(
            **base,
            blocked=blocked,
            problem=INVALID_REASON,
            problem_status="invalid_config",
            uses_credentials=uses,
        )

    missing: set[str] = set()
    command = expand_env(raw_command, environ, missing)
    args = tuple(expand_env(a, environ, missing) for a in raw_args)
    env = tuple((k, expand_env(v, environ, missing)) for k, v in raw_env.items())
    url = expand_env(raw_url, environ, missing)
    headers = tuple((k, expand_env(v, environ, missing)) for k, v in raw_headers.items())

    problem: str | None = None
    problem_status: ServerStatus | None = None
    if missing:
        problem = "Missing environment variable " + ", ".join(sorted(missing))
        problem_status = "missing_env"

    blocked = policy.blocks(
        name,
        [command, *args] if kind == "stdio" else None,
        url if kind != "stdio" else None,
    )
    return ServerConfig(
        **base,
        command=command,
        args=args,
        env=env,
        url=url,
        headers=headers,
        blocked=blocked,
        problem=problem,
        problem_status=problem_status,
        uses_credentials=bool(env or headers),
        secrets=secret_parts(
            command=command,
            args=args,
            env=[v for _, v in env],
            url=url,
            headers=[v for _, v in headers],
        ),
    )


def load_server_configs(project_root: Path, environ: Mapping[str, str] | None = None) -> list[ServerConfig]:
    """Every configured server for `project_root`, merged and expanded,
    sorted by name. Project servers Claude Code rejected are left out;
    unapproved ones are returned with `approved=False`, and ones the
    managed policy denies with `blocked=True`."""
    environ = os.environ if environ is None else environ
    managed = managed_settings()
    policy = Policy(managed)

    def build(name: str, scope: ServerScope, entry: dict, approved: bool) -> ServerConfig:
        return _to_config(
            name, scope, entry, approved=approved, policy=policy, project_root=project_root, environ=environ
        )

    managed_file = managed_mcp_path()
    if managed_file is not None and managed_file.is_file():
        servers = _servers_in(_read(managed_file))
        return [build(name, "managed", entry, True) for name, entry in sorted(servers.items())]

    claude_json = _read(Path.home() / ".claude.json")
    project_entry = _project_entry(claude_json, project_root)
    enable_all, enabled, disabled = _approval(
        [
            project_entry,
            _read(project_root / ".claude" / "settings.json"),
            _read(project_root / ".claude" / "settings.local.json"),
            _user_settings(),
            *managed,
        ]
    )

    merged: dict[str, tuple[ServerScope, dict, bool]] = {}
    for name, entry in _servers_in(claude_json).items():
        merged[name] = ("user", entry, True)
    for name, entry in _servers_in(_read(project_root / MCP_JSON)).items():
        if name in disabled:
            continue
        merged[name] = ("project", entry, enable_all or name in enabled)
    for name, entry in _servers_in(project_entry).items():
        merged[name] = ("local", entry, True)

    return [build(name, scope, entry, approved) for name, (scope, entry, approved) in sorted(merged.items())]


def current_policy() -> Policy:
    """The organisation's managed allow and deny lists, read now."""
    return Policy(managed_settings())
