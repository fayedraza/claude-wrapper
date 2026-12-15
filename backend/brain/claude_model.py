"""Resolve the Claude model the user already has configured (Story 3.1b).

The wrapper builds on the user's existing Claude configuration, so every
Claude call in the app (Meta-Planner, Settings Router, run agents) uses the
model resolved here, per request.

Settings files, highest precedence first (Claude Code's settings precedence;
the `--settings` command-line level has no equivalent here):

- managed settings: `managed-settings.d/*.json` drop-ins (last in
  alphabetical order first) then `managed-settings.json`, in the system
  directory (`/Library/Application Support/ClaudeCode/` on macOS,
  `/etc/claude-code/` on Linux, `C:\\Program Files\\ClaudeCode\\` on Windows)
- the project's `.claude/settings.local.json`
- the project's `.claude/settings.json`
- the user's `settings.json` in `$CLAUDE_CONFIG_DIR`, else `~/.claude/`

Resolution order, first hit wins (Claude Code docs, model-config and
env-vars "Precedence"):

1. `ANTHROPIC_MODEL` from a settings file's `env` block, highest-precedence
   file first. Claude Code writes `env` entries into the process
   environment, replacing an inherited shell value.
2. `ANTHROPIC_MODEL` from this process's environment.
3. The `model` key, highest-precedence file first. Claude Code reads the
   variable first and uses `model` only when the variable is unset.
4. `ANTHROPIC_DEFAULT_MODEL` (a settings `env` block, then this process),
   which applies only when nothing sets `model`.
5. `DEFAULT_MODEL`.

Any `[...]` suffix (e.g. `opus[1m]`) is stripped, and Claude Code's aliases
are mapped to full ids. Any other string is used as-is. A missing,
unreadable, or malformed settings file is skipped (Claude Code itself
refuses to start on a malformed managed file; the wrapper just ignores it).
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import anthropic

from brain.json_files import read_json_object

DEFAULT_MODEL = "claude-opus-5-5"

_ALIASES = {
    "opus": "claude-opus-5-5",
    "best": "claude-opus-5-5",
    "opusplan": "claude-opus-5-5",
    "default": "claude-opus-5-5",
    "sonnet": "claude-sonnet-5-5",
    "haiku": "claude-haiku-5-5",
}

_SUFFIX = re.compile(r"\[[^\]]*\]\s*$")


def normalize_model(raw: str) -> str | None:
    """Strip a trailing `[...]` suffix and map aliases. `None` when nothing
    usable is left."""
    value = _SUFFIX.sub("", raw.strip()).strip()
    if not value:
        return None
    return _ALIASES.get(value.lower(), value)


@dataclass(frozen=True)
class ResolvedModel:
    """A model id plus where it came from, for error messages."""

    model: str
    source: str


def _read(path: Path) -> dict:
    try:
        return read_json_object(path)
    except OSError:
        return {}


def default_managed_dir() -> Path | None:
    """Claude Code's file-based managed settings directory for this OS."""
    if sys.platform == "darwin":
        return Path("/Library/Application Support/ClaudeCode")
    if sys.platform.startswith("linux"):
        return Path("/etc/claude-code")
    if sys.platform == "win32":
        return Path("C:/Program Files/ClaudeCode")
    return None


_UNSET = object()


def _managed_files(managed_dir: Path) -> list[tuple[str, dict]]:
    """Managed settings sources, highest precedence first. Claude Code
    merges `managed-settings.json` first, then each `managed-settings.d/*.json`
    in alphabetical order (hidden files ignored), so the last drop-in wins."""
    merge_order = [managed_dir / "managed-settings.json"]
    drop_in_dir = managed_dir / "managed-settings.d"
    try:
        drop_ins = sorted(
            p for p in drop_in_dir.iterdir() if p.suffix == ".json" and not p.name.startswith(".") and p.is_file()
        )
    except OSError:
        drop_ins = []
    merge_order += drop_ins
    return [(f"managed settings {path}", _read(path)) for path in reversed(merge_order)]


def _user_settings_path(home: Path | None, env: Mapping[str, str]) -> Path | None:
    config_dir = env.get("CLAUDE_CONFIG_DIR")
    if config_dir:
        return Path(config_dir).expanduser() / "settings.json"
    resolved_home = _home_or_none(home)
    return None if resolved_home is None else resolved_home / ".claude" / "settings.json"


def _settings_sources(
    claude_dir: Path, home: Path | None, env: Mapping[str, str], managed_dir: Path | None
) -> list[tuple[str, dict]]:
    """`(label, parsed settings)` for every settings file, highest precedence first."""
    sources: list[tuple[str, dict]] = []
    if managed_dir is not None:
        sources += _managed_files(managed_dir)
    paths = [claude_dir / "settings.local.json", claude_dir / "settings.json"]
    user = _user_settings_path(home, env)
    if user is not None:
        paths.append(user)
    sources += [(str(path), _read(path)) for path in paths]
    return sources


def _env_block_value(data: dict, name: str) -> str | None:
    block = data.get("env")
    if not isinstance(block, dict):
        return None
    value = block.get(name)
    return normalize_model(value) if isinstance(value, str) else None


def _home_or_none(home: Path | None) -> Path | None:
    if home is not None:
        return home
    try:
        return Path.home()
    except (RuntimeError, KeyError, OSError):
        # No resolvable home directory: skip the user settings file.
        return None


def resolve_model_with_source(
    claude_dir: Path,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    managed_dir: Path | None | object = _UNSET,
) -> ResolvedModel:
    """The model id to use for every Claude call in this request, and its
    source. `managed_dir=None` skips managed settings; the default is this
    OS's managed settings directory."""
    env = os.environ if env is None else env
    managed = default_managed_dir() if managed_dir is _UNSET else managed_dir
    sources = _settings_sources(claude_dir, home, env, managed)  # type: ignore[arg-type]

    for label, data in sources:
        model = _env_block_value(data, "ANTHROPIC_MODEL")
        if model:
            return ResolvedModel(model, f"the env block (env.ANTHROPIC_MODEL) in {label}")

    from_env = env.get("ANTHROPIC_MODEL")
    if from_env:
        model = normalize_model(from_env)
        if model:
            return ResolvedModel(model, "the ANTHROPIC_MODEL environment variable")

    for label, data in sources:
        raw = data.get("model")
        model = normalize_model(raw) if isinstance(raw, str) else None
        if model:
            return ResolvedModel(model, label)

    for label, data in sources:
        model = _env_block_value(data, "ANTHROPIC_DEFAULT_MODEL")
        if model:
            return ResolvedModel(model, f"the env block (env.ANTHROPIC_DEFAULT_MODEL) in {label}")
    from_default_env = env.get("ANTHROPIC_DEFAULT_MODEL")
    if from_default_env:
        model = normalize_model(from_default_env)
        if model:
            return ResolvedModel(model, "the ANTHROPIC_DEFAULT_MODEL environment variable")

    return ResolvedModel(DEFAULT_MODEL, "the default (no model configured)")


def resolve_model(
    claude_dir: Path,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    managed_dir: Path | None | object = _UNSET,
) -> str:
    """The model id to use for every Claude call in this request."""
    return resolve_model_with_source(claude_dir, home=home, env=env, managed_dir=managed_dir).model


def model_rejection_message(exc: BaseException, resolved: ResolvedModel) -> str | None:
    """A readable message when Claude rejected the configured model itself
    (unknown model, or a 400 about the model), else `None`."""
    rejected = isinstance(exc, anthropic.NotFoundError) or (
        isinstance(exc, anthropic.BadRequestError) and "model" in str(exc).lower()
    )
    if not rejected:
        return None
    return (
        f"Claude rejected the model {resolved.model!r} (configured in {resolved.source}). "
        f"Set a model your account can use there, then try again. ({exc})"
    )
