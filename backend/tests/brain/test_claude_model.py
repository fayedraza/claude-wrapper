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


# --- env blocks, managed settings, CLAUDE_CONFIG_DIR, ANTHROPIC_DEFAULT_MODEL ---


@pytest.fixture
def managed(tmp_path: Path) -> Path:
    d = tmp_path / "managed"
    d.mkdir()
    return d


def _resolve(dirs, managed, env=None):
    claude_dir, home = dirs
    return resolve_model_with_source(claude_dir, home=home, env=env or {}, managed_dir=managed)


def test_env_block_beats_model_key_in_a_higher_file(dirs, managed) -> None:
    claude_dir, home = dirs
    _write(claude_dir / "settings.local.json", {"model": "haiku"})
    _write(home / ".claude" / "settings.json", {"env": {"ANTHROPIC_MODEL": "sonnet[1m]"}})

    resolved = _resolve(dirs, managed)

    assert resolved.model == "claude-sonnet-5-5"
    assert resolved.source == f"the env block (env.ANTHROPIC_MODEL) in {home / '.claude' / 'settings.json'}"


def test_env_block_beats_process_env(dirs, managed) -> None:
    claude_dir, _ = dirs
    _write(claude_dir / "settings.json", {"env": {"ANTHROPIC_MODEL": "haiku"}})

    assert _resolve(dirs, managed, {"ANTHROPIC_MODEL": "sonnet"}).model == "claude-haiku-5-5"


def test_env_blocks_follow_file_precedence(dirs, managed) -> None:
    claude_dir, home = dirs
    _write(home / ".claude" / "settings.json", {"env": {"ANTHROPIC_MODEL": "haiku"}})
    _write(claude_dir / "settings.json", {"env": {"ANTHROPIC_MODEL": "sonnet"}})
    assert _resolve(dirs, managed).model == "claude-sonnet-5-5"

    _write(claude_dir / "settings.local.json", {"env": {"ANTHROPIC_MODEL": "claude-x-1"}})
    assert _resolve(dirs, managed).model == "claude-x-1"

    _write(managed / "managed-settings.json", {"env": {"ANTHROPIC_MODEL": "opus"}})
    resolved = _resolve(dirs, managed)
    assert resolved.model == "claude-opus-5-5"
    assert "managed settings" in resolved.source and "env.ANTHROPIC_MODEL" in resolved.source


def test_process_env_beats_model_key_even_in_managed(dirs, managed) -> None:
    _write(managed / "managed-settings.json", {"model": "haiku"})

    assert _resolve(dirs, managed, {"ANTHROPIC_MODEL": "sonnet"}).model == "claude-sonnet-5-5"


def test_managed_model_key_beats_project_and_user(dirs, managed) -> None:
    claude_dir, home = dirs
    _write(claude_dir / "settings.local.json", {"model": "sonnet"})
    _write(home / ".claude" / "settings.json", {"model": "sonnet"})
    _write(managed / "managed-settings.json", {"model": "haiku"})

    resolved = _resolve(dirs, managed)

    assert resolved.model == "claude-haiku-5-5"
    assert resolved.source == f"managed settings {managed / 'managed-settings.json'}"


def test_managed_drop_ins_merge_after_base_in_alphabetical_order(dirs, managed) -> None:
    drop_ins = managed / "managed-settings.d"
    drop_ins.mkdir()
    _write(managed / "managed-settings.json", {"model": "haiku"})
    _write(drop_ins / "10-team.json", {"model": "sonnet"})
    _write(drop_ins / "20-security.json", {"model": "claude-z-9"})
    _write(drop_ins / ".hidden.json", {"model": "claude-hidden"})
    _write(drop_ins / "30-notes.txt", '{"model": "claude-txt"}')

    resolved = _resolve(dirs, managed)

    assert resolved.model == "claude-z-9"
    assert resolved.source == f"managed settings {drop_ins / '20-security.json'}"


def test_malformed_managed_file_is_skipped(dirs, managed) -> None:
    claude_dir, _ = dirs
    _write(managed / "managed-settings.json", "{broken")
    _write(claude_dir / "settings.json", {"model": "sonnet"})

    assert _resolve(dirs, managed).model == "claude-sonnet-5-5"


@pytest.mark.parametrize("env_block", [{"env": "nope"}, {"env": {"ANTHROPIC_MODEL": 5}}, {"env": {"ANTHROPIC_MODEL": " "}}])
def test_malformed_env_block_is_skipped(dirs, managed, env_block) -> None:
    claude_dir, _ = dirs
    _write(claude_dir / "settings.json", {**env_block, "model": "haiku"})

    assert _resolve(dirs, managed).model == "claude-haiku-5-5"


def test_claude_config_dir_replaces_home_settings(dirs, managed, tmp_path: Path) -> None:
    _, home = dirs
    _write(home / ".claude" / "settings.json", {"model": "haiku"})
    config_dir = tmp_path / "custom-config"
    config_dir.mkdir()
    _write(config_dir / "settings.json", {"model": "sonnet"})

    resolved = _resolve(dirs, managed, {"CLAUDE_CONFIG_DIR": str(config_dir)})

    assert (resolved.model, resolved.source) == ("claude-sonnet-5-5", str(config_dir / "settings.json"))


def test_anthropic_default_model_applies_only_when_no_model_key(dirs, managed) -> None:
    claude_dir, _ = dirs
    assert _resolve(dirs, managed, {"ANTHROPIC_DEFAULT_MODEL": "haiku"}).model == "claude-haiku-5-5"

    _write(claude_dir / "settings.json", {"env": {"ANTHROPIC_DEFAULT_MODEL": "sonnet"}})
    resolved = _resolve(dirs, managed, {"ANTHROPIC_DEFAULT_MODEL": "haiku"})
    assert resolved.model == "claude-sonnet-5-5"
    assert "env.ANTHROPIC_DEFAULT_MODEL" in resolved.source

    _write(claude_dir / "settings.local.json", {"model": "claude-k-1"})
    assert _resolve(dirs, managed, {"ANTHROPIC_DEFAULT_MODEL": "haiku"}).model == "claude-k-1"


def test_default_managed_dir_per_platform(monkeypatch) -> None:
    import brain.claude_model as claude_model

    monkeypatch.undo()  # drop the autouse stub to test the real function
    for platform, expected in [
        ("darwin", Path("/Library/Application Support/ClaudeCode")),
        ("linux", Path("/etc/claude-code")),
        ("win32", Path("C:/Program Files/ClaudeCode")),
        ("sunos5", None),
    ]:
        monkeypatch.setattr(claude_model.sys, "platform", platform)
        assert claude_model.default_managed_dir() == expected
