"""Story 4.4: building a custom MCP server during planning, with a faked
Claude: the spec call (only the sanitised words, one retry with the
validation errors), the server's files under the temp HOME (never in the
project), the local start and listing, and cleanup."""

from __future__ import annotations

import asyncio
import os
import stat
import time
from pathlib import Path

import anthropic
import pytest

from dynamic_tools.custom import build
from dynamic_tools.custom.spec import CustomSpec

from .test_custom_spec import good

PLAN = "fedcba9876543210"


class _Parsed:
    def __init__(self, output) -> None:
        self.parsed_output = output


class SpecClient:
    """Stands in for `anthropic.Anthropic()`: each spec call gets the next
    reply (a spec dict, an exception, or None)."""

    def __init__(self, *replies) -> None:
        self.replies = list(replies)
        self.calls: list[dict] = []

        class Messages:
            def parse(inner, **kwargs):
                self.calls.append(kwargs)
                reply = self.replies[min(len(self.calls) - 1, len(self.replies) - 1)]
                if isinstance(reply, Exception):
                    raise reply
                return _Parsed(CustomSpec.model_validate(reply) if isinstance(reply, dict) else reply)

        self.messages = Messages()


REQUEST = build.CustomRequest(
    service="evernote", title="Evernote", need="notes", tools_needed=("create note", "search notes"), reason="Why."
)


def test_the_spec_call_gets_only_the_words() -> None:
    client = SpecClient(good())

    spec = build.ask_spec(client, "m", REQUEST)

    assert spec.host == "api.evernote.com"
    (call,) = client.calls
    assert call["output_format"] is CustomSpec and call["system"] == build.SPEC_SYSTEM
    assert call["messages"] == [
        {"role": "user", "content": "Service: evernote\nNeed: notes\nTools the task needs: create note; search notes"}
    ]


def test_an_invalid_spec_is_retried_once_with_its_errors() -> None:
    client = SpecClient(good(base_url="http://api.evernote.com"), good())

    spec = build.ask_spec(client, "m", REQUEST)

    assert spec.base_url == "https://api.evernote.com/v1"
    assert len(client.calls) == 2
    retry = client.calls[1]["messages"]
    assert retry[1]["role"] == "assistant" and "http://api.evernote.com" in retry[1]["content"]
    assert retry[2]["content"].startswith("That spec breaks these rules:\n- base_url must use https")


@pytest.mark.parametrize(
    "bad",
    [
        good(base_url="http://api.evernote.com"),
        good(base_url="https://10.1.2.3"),
        good(tools=[{"name": "x", "description": "d", "method": "GET", "path": "/a/../b", "params": []}]),
    ],
)
def test_twice_invalid_means_no_server_with_the_reason(bad: dict) -> None:
    client = SpecClient(bad, bad)

    with pytest.raises(build.SpecRejected) as caught:
        build.ask_spec(client, "m", REQUEST)

    assert len(client.calls) == 2 and str(caught.value)


@pytest.mark.parametrize(
    "reply, why",
    [
        (anthropic.APIConnectionError(request=None), "Claude couldn't write a spec"),  # type: ignore[arg-type]
        (TypeError("no credentials"), "Claude couldn't write a spec"),
        (None, "Claude didn't return a spec"),
    ],
)
def test_a_failed_spec_call_is_not_retried(reply, why: str) -> None:
    client = SpecClient(reply)

    with pytest.raises(build.SpecRejected) as caught:
        build.ask_spec(client, "m", REQUEST)

    assert str(caught.value).startswith(why) and len(client.calls) == 1


def test_files_are_private_and_under_home_never_the_project(tmp_path: Path) -> None:
    spec = build.ask_spec(SpecClient(good()), "m", REQUEST)

    folder = build.materialize(PLAN, "custom-evernote", spec, project_root=tmp_path / "proj")

    assert folder == Path.home() / ".claude-wrapper" / "servers" / PLAN / "custom-evernote"
    for path in (folder, folder.parent, folder.parent.parent):
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    for name in ("spec.json", "server.py"):
        assert stat.S_IMODE((folder / name).stat().st_mode) == 0o600
    assert CustomSpec.model_validate_json((folder / "spec.json").read_text()) == spec
    assert not list(folder.glob(".*.tmp"))


def test_files_are_never_written_inside_the_project(monkeypatch, tmp_path: Path) -> None:
    spec = build.ask_spec(SpecClient(good()), "m", REQUEST)
    monkeypatch.setenv("HOME", str(tmp_path))

    with pytest.raises(build.InsideProject):
        build.materialize(PLAN, "custom-evernote", spec, project_root=tmp_path)
    assert not (tmp_path / ".claude-wrapper").exists()


@pytest.mark.parametrize("plan, name", [("../x", "custom-evernote"), (PLAN, "../../etc"), (PLAN, "evernote"), ("", "custom-x")])
def test_only_names_this_app_makes_are_used(plan: str, name: str) -> None:
    with pytest.raises(ValueError):
        build.server_dir(plan, name)


def test_names_never_clash() -> None:
    assert build.name_for("evernote", ["github"]) == "custom-evernote"
    assert build.name_for("evernote", ["custom-evernote", "custom-evernote-2"]) == "custom-evernote-3"


def test_the_summary_is_a_custom_server_needing_a_key() -> None:
    spec = build.ask_spec(SpecClient(good()), "m", REQUEST)

    summary = build.summary_of(REQUEST, spec, PLAN, "custom-evernote")

    assert (summary.origin, summary.scope, summary.custom_plan) == ("custom", "run", PLAN)
    assert [(t.name, t.can_make_changes) for t in summary.tools] == [("get_note", False), ("create_note", True)]
    (need,) = summary.setup_needs
    assert need.name == "CUSTOM_API_KEY" and need.kind == "env"
    assert need.description == "Your Evernote API key. How to get it: Create a developer token in your account settings."
    assert summary.website_url == "https://dev.evernote.com" and summary.recommendation == "Why."
    keyless = build.summary_of(REQUEST, spec.model_copy(update={"auth": spec.auth.model_copy(update={"kind": "none"})}), PLAN, "x")
    assert keyless.setup_needs == [] and not keyless.uses_credentials


def test_build_all_asks_writes_starts_and_lists() -> None:
    client = SpecClient(good())

    (outcome,) = build.build_all(client, "m", PLAN, [REQUEST], taken=["custom-evernote"])

    assert outcome.problem is None and outcome.server is not None
    assert outcome.server.name == "custom-evernote-2"
    assert (build.server_dir(PLAN, "custom-evernote-2") / "server.py").exists()


def test_a_build_that_fails_leaves_no_files(monkeypatch, tmp_path: Path) -> None:
    broken = tmp_path / "broken.py"
    broken.write_text("raise SystemExit(3)\n", encoding="utf-8")
    monkeypatch.setattr(build, "TEMPLATE_PATH", broken)
    monkeypatch.setattr(build, "START_TIMEOUT_SECONDS", 5.0)

    (outcome,) = build.build_all(SpecClient(good()), "m", PLAN, [REQUEST])

    assert outcome.server is None and outcome.problem.startswith("it didn't start")
    assert not build.server_dir(PLAN, "custom-evernote").exists()


def test_a_spec_rejected_twice_is_the_outcomes_problem() -> None:
    bad = good(base_url="http://api.evernote.com")

    (outcome,) = build.build_all(SpecClient(bad, bad), "m", PLAN, [REQUEST])

    assert outcome.server is None and outcome.problem == "base_url must use https"


def test_at_most_four_are_built() -> None:
    requests = [build.CustomRequest(service=f"svc{i}", title=f"Svc{i}", need="n") for i in range(5)]
    client = SpecClient(good(auth={"kind": "none"}))

    outcomes = build.build_all(client, "m", PLAN, requests)

    assert len(outcomes) == 4 and len(client.calls) == 4


def test_expired_plans_are_swept_and_a_plan_can_be_removed() -> None:
    spec = build.ask_spec(SpecClient(good()), "m", REQUEST)
    build.materialize(PLAN, "custom-evernote", spec)
    build.materialize("aaaaaaaaaaaaaaaa", "custom-evernote", spec)
    old = time.time() - build.KEEP_SECONDS - 10
    os.utime(build.servers_root() / "aaaaaaaaaaaaaaaa", (old, old))

    assert build.sweep() == 1
    assert not (build.servers_root() / "aaaaaaaaaaaaaaaa").exists()
    assert (build.servers_root() / PLAN).exists()

    build.remove_plan(PLAN)
    assert not (build.servers_root() / PLAN).exists()
    build.remove_plan("../..")  # never anything else
    assert build.servers_root().parent.exists()


def test_server_config_validates_the_plans_spec_again() -> None:
    spec = build.ask_spec(SpecClient(good()), "m", REQUEST)
    summary = build.summary_of(REQUEST, spec, PLAN, "custom-evernote")
    tampered = summary.model_copy(update={"custom": spec.model_copy(update={"base_url": "https://10.0.0.1"})})

    with pytest.raises(ValueError):
        build.server_config(tampered, "k")
    with pytest.raises(ValueError):
        build.server_config(summary.model_copy(update={"origin": "registry"}), "k")
    config = build.server_config(summary, "the-key")
    assert config.secret_values() and "the-key" in config.secret_values()
    assert "the-key" not in repr(config)


# --- review patches -------------------------------------------------------------


class Blocking:
    def __init__(self, blocked: bool) -> None:
        self.blocked = blocked
        self.asked: list[tuple] = []

    def blocks(self, name, command, url) -> bool:
        self.asked.append((name, command, url))
        return self.blocked


def test_the_organisations_policy_is_checked_before_the_server_starts(monkeypatch) -> None:
    policy = Blocking(True)
    monkeypatch.setattr(build, "current_policy", lambda: policy)

    (outcome,) = build.build_all(SpecClient(good()), "m", PLAN, [REQUEST])

    assert outcome.server is None and outcome.problem == "blocked by your organisation's policy"
    (name, command, url) = policy.asked[0]
    assert name == "custom-evernote" and command[1:] == ["-I", str(build.server_dir(PLAN, name) / "server.py")]
    assert not build.server_dir(PLAN, "custom-evernote").exists()


def test_a_project_holding_the_servers_folder_refuses_builds_before_any_claude_call(monkeypatch) -> None:
    client = SpecClient(good())

    (outcome,) = build.build_all(client, "m", PLAN, [REQUEST], project_root=Path.home())

    assert outcome.server is None and outcome.problem == build.INSIDE_PROJECT
    assert client.calls == [] and not build.servers_root().exists()


def test_the_project_root_reaches_the_server_config(monkeypatch, tmp_path: Path) -> None:
    seen: list = []
    real = build.server_config

    def spying(summary, key, blocks=None, project_root=None):
        seen.append(project_root)
        return real(summary, key, blocks, project_root)

    monkeypatch.setattr(build, "server_config", spying)

    (outcome,) = build.build_all(SpecClient(good()), "m", PLAN, [REQUEST], project_root=tmp_path / "proj")

    assert outcome.server is not None and seen == [tmp_path / "proj"]


def test_an_unexpected_error_fails_only_its_own_build(monkeypatch) -> None:
    other = build.CustomRequest(service="notion", title="Notion", need="notes")
    real = build.ask_spec

    def flaky(client, model, request):
        if request.service == "evernote":
            raise KeyError("boom")
        return real(client, model, request)

    monkeypatch.setattr(build, "ask_spec", flaky)

    bad, good_one = build.build_all(SpecClient(good(auth={"kind": "none"})), "m", PLAN, [REQUEST, other])

    assert bad.server is None and bad.problem == "the build failed: KeyError"
    assert good_one.server is not None


def test_a_non_ascii_host_is_a_normal_problem_with_the_retry() -> None:
    client = SpecClient(good(base_url="https://api.évernote.com"), good())

    spec = build.ask_spec(client, "m", REQUEST)

    assert spec.host == "api.evernote.com" and len(client.calls) == 2
    assert "ASCII" in client.calls[1]["messages"][2]["content"]


def test_a_lookup_that_cant_encode_the_host_is_refused(monkeypatch) -> None:
    from dynamic_tools import registry

    def unicode_error(host):
        raise UnicodeError("label too long")

    monkeypatch.setattr(registry, "_resolve", unicode_error)

    assert registry.resolves_to_private("https://api.example.com") is True


def test_check_says_when_the_tools_dont_match_the_spec(monkeypatch) -> None:
    spec = build.ask_spec(SpecClient(good()), "m", REQUEST)
    summary = build.summary_of(REQUEST, spec, PLAN, "custom-evernote")
    real = build.materialize

    def fewer(plan_id, name, written, project_root=None):
        return real(plan_id, name, written.model_copy(update={"tools": written.tools[:1]}), project_root)

    monkeypatch.setattr(build, "materialize", fewer)
    assert asyncio.run(build.check(summary)) == "its tools didn't match its spec"

    monkeypatch.setattr(build, "materialize", real)
    monkeypatch.setattr(build.spec_rules, "input_schema", lambda tool: {"type": "object"})
    assert asyncio.run(build.check(summary)) == "its tools' inputs didn't match its spec"


@pytest.mark.parametrize("key", ["has space", "line\nbreak", "tab\there", "café", "", "x" * 4097])
def test_a_key_must_be_printable_ascii_without_whitespace(key: str) -> None:
    spec = build.ask_spec(SpecClient(good()), "m", REQUEST)
    summary = build.summary_of(REQUEST, spec, PLAN, "custom-evernote")

    assert build.key_problem(key) is not None
    with pytest.raises(ValueError):
        build.server_config(summary, key or "\x00")
    assert build.key_problem('ok-KEY_1.2~/+="\\') is None


def test_server_config_does_no_dns_lookup(monkeypatch) -> None:
    from dynamic_tools import registry

    spec = build.ask_spec(SpecClient(good()), "m", REQUEST)
    summary = build.summary_of(REQUEST, spec, PLAN, "custom-evernote")

    def no_lookups(host):
        raise AssertionError("looked up on the event loop")

    monkeypatch.setattr(registry, "_resolve", no_lookups)
    assert build.server_config(summary, "k").command
