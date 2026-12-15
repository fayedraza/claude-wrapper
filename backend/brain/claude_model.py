"""Resolve the Claude model the user already has configured (Story 3.1b).

The wrapper builds on the user's existing Claude configuration, so every
Claude call in the app (Meta-Planner, Settings Router, run agents) uses the
model resolved here, per request. Resolution order, first hit wins:

1. `ANTHROPIC_MODEL` environment variable
2. `model` in the project's `.claude/settings.local.json`
3. `model` in the project's `.claude/settings.json`
4. `model` in `~/.claude/settings.json`
5. `DEFAULT_MODEL`

Any `[...]` suffix (e.g. `opus[1m]`) is stripped, and Claude Code's aliases
are mapped to full ids. Any other string is used as-is. A missing,
unreadable, or malformed settings file is skipped.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import anthropic

from brain.json_files import read_json_object

DEFAULT_MODEL = "claude-opus-5-5"

_ALIASES = {
    "opus": "claude-opus-5-5",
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


def _model_from_file(path: Path) -> str | None:
    try:
        data = read_json_object(path)
    except OSError:
        return None
    model = data.get("model")
    return normalize_model(model) if isinstance(model, str) else None


@dataclass(frozen=True)
class ResolvedModel:
    """A model id plus where it came from, for error messages."""

    model: str
    source: str


def _home_or_none(home: Path | None) -> Path | None:
    if home is not None:
        return home
    try:
        return Path.home()
    except (RuntimeError, KeyError, OSError):
        # No resolvable home directory: skip the user settings file.
        return None


def resolve_model_with_source(
    claude_dir: Path, home: Path | None = None, env: Mapping[str, str] | None = None
) -> ResolvedModel:
    """The model id to use for every Claude call in this request, and its source."""
    env = os.environ if env is None else env

    from_env = env.get("ANTHROPIC_MODEL")
    if from_env:
        model = normalize_model(from_env)
        if model:
            return ResolvedModel(model, "the ANTHROPIC_MODEL environment variable")

    candidates = [claude_dir / "settings.local.json", claude_dir / "settings.json"]
    resolved_home = _home_or_none(home)
    if resolved_home is not None:
        candidates.append(resolved_home / ".claude" / "settings.json")
    for path in candidates:
        model = _model_from_file(path)
        if model:
            return ResolvedModel(model, str(path))
    return ResolvedModel(DEFAULT_MODEL, "the default (no model configured)")


def resolve_model(claude_dir: Path, home: Path | None = None, env: Mapping[str, str] | None = None) -> str:
    """The model id to use for every Claude call in this request."""
    return resolve_model_with_source(claude_dir, home=home, env=env).model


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
