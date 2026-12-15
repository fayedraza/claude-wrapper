"""Story 3.1b: resolving the user's configured Claude model."""

import json
from pathlib import Path

import pytest

from brain.claude_model import DEFAULT_MODEL, resolve_model, resolve_model_with_source


@pytest.fixture
def dirs(tmp_path: Path) -> tuple[Path, Path]:
    claude_dir = tmp_path / "project" / ".claude"
    claude_dir.mkdir(parents=True)
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    return claude_dir, home


def _write(path: Path, data) -> None:
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")


def test_model_from_env_alias(dirs) -> None:
    claude_dir, home = dirs
    _write(claude_dir / "settings.local.json", {"model": "haiku"})

    assert resolve_model(claude_dir, home=home, env={"ANTHROPIC_MODEL": "sonnet"}) == "claude-sonnet-5-5"


def test_model_from_project_local_strips_suffix(dirs) -> None:
    claude_dir, home = dirs
    _write(claude_dir / "settings.local.json", {"model": "opus[1m]"})
    _write(claude_dir / "settings.json", {"model": "haiku"})

    assert resolve_model(claude_dir, home=home, env={}) == "claude-opus-5-5"


def test_full_id_is_used_as_is(dirs) -> None:
    claude_dir, home = dirs
    _write(claude_dir / "settings.json", {"model": "claude-opus-5"})

    assert resolve_model(claude_dir, home=home, env={}) == "claude-opus-5"


def test_project_settings_then_user_settings(dirs) -> None:
    claude_dir, home = dirs
    _write(home / ".claude" / "settings.json", {"model": "haiku"})

    assert resolve_model(claude_dir, home=home, env={}) == "claude-haiku-5-5"
    _write(claude_dir / "settings.json", {"model": "sonnet"})
    assert resolve_model(claude_dir, home=home, env={}) == "claude-sonnet-5-5"


@pytest.mark.parametrize("alias", ["opus", "opusplan", "default", "OPUS", " sonnet[1m] "])
def test_aliases(dirs, alias) -> None:
    claude_dir, home = dirs
    expected = "claude-sonnet-5-5" if "sonnet" in alias else "claude-opus-5-5"

    assert resolve_model(claude_dir, home=home, env={"ANTHROPIC_MODEL": alias}) == expected


def test_nothing_set_uses_default(dirs) -> None:
    claude_dir, home = dirs

    assert resolve_model(claude_dir, home=home, env={}) == DEFAULT_MODEL == "claude-opus-5-5"


@pytest.mark.parametrize("bad", ["{not json", "[1, 2]", json.dumps({"model": 5}), json.dumps({"model": "  "})])
def test_malformed_files_are_skipped(dirs, bad) -> None:
    claude_dir, home = dirs
    _write(claude_dir / "settings.local.json", bad)
    _write(home / ".claude" / "settings.json", {"model": "haiku"})

    assert resolve_model(claude_dir, home=home, env={"ANTHROPIC_MODEL": ""}) == "claude-haiku-5-5"


def test_all_malformed_falls_back_to_default(dirs) -> None:
    claude_dir, home = dirs
    _write(claude_dir / "settings.local.json", "{broken")

    assert resolve_model(claude_dir, home=home, env={}) == "claude-opus-5-5"


def test_unreadable_settings_file_falls_through(dirs) -> None:
    claude_dir, home = dirs
    (claude_dir / "settings.local.json").mkdir()  # a directory where the file should be
    _write(claude_dir / "settings.json", {"model": "haiku"})

    assert resolve_model(claude_dir, home=home, env={}) == "claude-haiku-5-5"


def test_permission_denied_settings_file_falls_through(dirs, monkeypatch) -> None:
    claude_dir, home = dirs
    _write(claude_dir / "settings.local.json", {"model": "sonnet"})
    _write(claude_dir / "settings.json", {"model": "haiku"})
    original = Path.read_text

    def deny(self, *args, **kwargs):
        if self.name == "settings.local.json":
            raise PermissionError(13, "Permission denied", str(self))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", deny)

    assert resolve_model(claude_dir, home=home, env={}) == "claude-haiku-5-5"


def test_unresolvable_home_is_skipped(dirs, monkeypatch) -> None:
    claude_dir, _ = dirs

    def no_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", staticmethod(no_home))

    resolved = resolve_model_with_source(claude_dir, env={})
    assert (resolved.model, resolved.source) == ("claude-opus-5-5", "the default (no model configured)")


def test_source_is_reported(dirs) -> None:
    claude_dir, home = dirs
    _write(claude_dir / "settings.json", {"model": "sonnet"})

    assert resolve_model_with_source(claude_dir, home=home, env={}).source == str(claude_dir / "settings.json")
    assert "ANTHROPIC_MODEL" in resolve_model_with_source(claude_dir, home=home, env={"ANTHROPIC_MODEL": "x"}).source
