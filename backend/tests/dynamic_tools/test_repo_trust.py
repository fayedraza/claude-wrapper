"""Story 4.3c: the GitHub repository check (`dynamic_tools/trust.py`):
which URLs name a repository (and a monorepo), who owns it, reading
licences, following a moved repository, GitHub's rate limit, the cache's
24 hours, and how Pre-Flight shows the signals. GitHub is always an
`httpx.MockTransport`, never the real one."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from brain.meta_planner.models import AgentSpec, DagBlueprint, Node
from brain.meta_planner.preflight import build_checklist
from dynamic_tools import registry, trust
from dynamic_tools.models import RepoTrust
from dynamic_tools.trust import GitHubRepo
from tests.conftest import FakeRedis
from tests.dynamic_tools.test_mcp_registry import find, github, npm_entry, repo_reply, serving

REPO = GitHubRepo("a", "b")


def check(handler, repo: GitHubRepo = REPO) -> trust.RepoSignals | None:
    async def run() -> trust.RepoSignals | None:
        async with trust.client(httpx.MockTransport(handler)) as http:
            return await trust.check(http, repo)

    return asyncio.run(run())


# --- repository URLs and owners --------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/a",
        "https://gist.github.com/a/b",
        "https://github.com.evil.example/a/b",
        "https://github.com:8443/a/b",
        "https://github.com/-bad/b",
        "http://github.com/a/b",
    ],
)
def test_only_plain_github_repository_urls_are_checked(url: str) -> None:
    assert trust.github_repo(url) is None


@pytest.mark.parametrize(
    ("path", "monorepo"),
    [
        ("", False),
        (".git", False),
        ("/tree/main/servers/x", True),
        ("/tree/main", False),
        ("/tree/main/", False),
        ("/blob/main/README.md", False),
        ("/blob/main/src/x/README.md", True),
        ("/issues", False),
    ],
)
def test_a_monorepo_is_a_url_into_a_subfolder(path: str, monorepo: bool) -> None:
    assert trust.github_repo(f"https://github.com/a/b{path}") == GitHubRepo("a", "b", subfolder=monorepo)


@pytest.mark.parametrize(("subfolder", "monorepo"), [("src/x", True), ("/src/", True), (".", False), ("./", False), ("", False), (None, False)])
def test_the_registry_subfolder_field_marks_a_monorepo(subfolder, monorepo: bool) -> None:
    assert trust.with_subfolder(REPO, subfolder).subfolder is monorepo


def test_the_owner_comes_from_io_github_or_a_two_label_domain() -> None:
    assert trust.namespace_owner("io.github.ann/x") == "ann"
    assert trust.namespace_owner("com.ann/x") == "ann"
    assert trust.namespace_owner("ai.ann/x") == "ann"
    assert trust.namespace_owner("app.vercel.ann/x") is None
    assert trust.namespace_owner("ai.payments.managed/x") is None
    assert trust.namespace_owner("io.github/x") is None
    assert trust.namespace_owner("1com.ann/x") is None
    assert trust.owner_matches("com.Stripe/mcp", "stripe")
    assert not trust.owner_matches("com.cardshop/x", "pokemon")
    assert trust.namespace_owner("io.github.ann.extra/x") is None
    assert trust.owner_matches("io.github.Ann/x", "ann")
    assert not trust.owner_matches("io.github.ann/x", "bob")


# --- licences and archived ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("license", "expected"),
    [
        ({"key": "mit", "spdx_id": "MIT", "name": "MIT License"}, "MIT"),
        ({"key": "other", "spdx_id": "NOASSERTION", "name": "Other"}, "Other"),
        ({"spdx_id": "NOASSERTION"}, "Other"),
        ({}, None),
        ({"spdx_id": "", "name": ""}, None),
        (None, None),
    ],
)
def test_licences_are_read(license, expected) -> None:
    signals = trust.signals_of({**repo_reply("a/b"), "license": license}, REPO)

    assert signals is not None and signals.license == expected
    assert trust.passes(signals) is (expected is not None)


def test_a_reply_that_doesnt_say_it_isnt_archived_counts_as_archived() -> None:
    reply = repo_reply("a/b")
    del reply["archived"]

    signals = trust.signals_of(reply, REPO)

    assert signals is not None and signals.archived and not trust.passes(signals)


# --- moved repositories -------------------------------------------------------------------


@pytest.mark.parametrize("status", [301, 302, 307])
@pytest.mark.parametrize("location", ["https://api.github.com/repositories/42", "https://api.github.com/repos/a/c", "/repos/a/c"])
def test_a_moved_repository_is_followed_once_on_the_github_api(status: int, location: str) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/repos/a/b":
            return httpx.Response(status, headers={"location": location})
        return httpx.Response(200, json=repo_reply("a/c"))

    signals = check(handler)

    assert signals is not None and trust.passes(signals) and signals.slug == "a/c"
    assert len(seen) == 2 and seen[1].startswith("https://api.github.com/")


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example/repos/a/c",
        "http://api.github.com/repos/a/c",
        "https://api.github.com/users/a",
        "https://api.github.com/repos/a/c?token=x",
        "https://api.github.com:444/repos/a/c",
        "",
    ],
)
def test_a_redirect_elsewhere_is_below_the_bar_and_cached(location: str) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(301, headers={"location": location} if location else {})

    first = check(handler)
    second = check(handler)

    assert first is not None and first.moved and not trust.passes(first)
    assert second == first and len(calls) == 1


def test_a_second_redirect_is_not_followed() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(302, headers={"location": f"https://api.github.com/repositories/{len(calls)}"})

    signals = check(handler)

    assert signals is not None and signals.moved and len(calls) == 2


# --- the rate limit --------------------------------------------------------------------------


@pytest.mark.parametrize("status", [403, 429])
def test_a_used_up_rate_limit_stops_checks_until_it_resets(status: int) -> None:
    calls: list[httpx.Request] = []
    reset = int(time.time()) + 120

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(reset)}
        return httpx.Response(status, headers=headers)

    assert check(handler) is None
    assert trust.rate_limited() and reset - 1 <= trust._rate_limited_until <= reset
    assert check(handler, GitHubRepo("c", "d")) is None
    assert len(calls) == 1
    # Counted as couldn't check, and GitHub isn't asked.
    result = find(["pokemon"], serving({"pokemon": [npm_entry()]}), httpx.MockTransport(handler))
    assert result.notes == ["Couldn't check 1 server for pokemon (GitHub didn't answer)"] and len(calls) == 1


def test_the_rate_limit_pause_is_at_most_an_hour() -> None:
    far = int(time.time()) + 10 * 60 * 60

    check(lambda request: httpx.Response(403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(far)}))

    assert trust._rate_limited_until <= time.time() + trust.MAX_RATE_LIMIT_SECONDS + 1


def test_a_403_with_requests_left_is_not_a_rate_limit() -> None:
    assert check(lambda request: httpx.Response(403, headers={"x-ratelimit-remaining": "12"})) is None
    assert not trust.rate_limited()


# --- the cache's 24 hours ---------------------------------------------------------------------


def _stored(age_seconds: float) -> str:
    signals = trust.signals_of(repo_reply("ptcg/pokemon-tcg-mcp"), GitHubRepo("ptcg", "pokemon-tcg-mcp"))
    assert signals is not None
    data = json.loads(signals.to_json())
    data["checked_at"] = time.time() - age_seconds
    return json.dumps(data)


def test_a_redis_entry_counts_for_24_hours_from_its_check(monkeypatch) -> None:
    redis_client = FakeRedis()
    redis_client.set(trust.REDIS_PREFIX + "ptcg/pokemon-tcg-mcp", _stored(23 * 60 * 60))
    seen: list[httpx.Request] = []
    entries = {"pokemon": [npm_entry()]}

    assert len(find(["pokemon"], serving(entries), github(seen=seen), redis_client=redis_client).servers) == 1
    assert seen == []
    # Copied into memory, it still expires 24 hours after the check.
    later = time.time() + 2 * 60 * 60
    monkeypatch.setattr(trust.time, "time", lambda: later)
    assert trust.cached("ptcg/pokemon-tcg-mcp") is None


def test_a_redis_entry_older_than_a_day_or_without_a_check_time_is_ignored() -> None:
    redis_client = FakeRedis()
    redis_client.set(trust.REDIS_PREFIX + "ptcg/pokemon-tcg-mcp", _stored(25 * 60 * 60))
    seen: list[httpx.Request] = []

    find(["pokemon"], serving({"pokemon": [npm_entry()]}), github(seen=seen), redis_client=redis_client)

    assert len(seen) == 1
    legacy = json.loads(_stored(0))
    del legacy["checked_at"]
    assert trust.RepoSignals.from_json(json.dumps(legacy)) is None


# --- Pre-Flight ------------------------------------------------------------------------------


def _checklist_item(summary, tmp_path):
    (tmp_path / ".claude").mkdir(exist_ok=True)
    node = Node(node_id="n", topic="fetch", source="mcp", source_ref=summary.name, required=True, mcp_server=summary)
    blueprint = DagBlueprint(
        intent="x", agents=[AgentSpec(node_id="main", parent_id=None, responsibility="r", nodes=[node])]
    )
    (item,) = build_checklist(blueprint, tmp_path / ".claude", servers=[]).agents[0].items
    return item


def test_preflight_shows_the_signals_and_part_of_for_a_monorepo(tmp_path) -> None:
    pushed = (datetime.now(UTC) - timedelta(days=21)).strftime("%Y-%m-%dT%H:%M:%SZ")
    summary = registry.summary_of(npm_entry("io.github.modelcontextprotocol/fetch"), "fetch")
    assert summary is not None
    summary = summary.model_copy(
        update={"trust": RepoTrust(repo="modelcontextprotocol/servers", stars=71234, pushed_at=pushed, license="MIT", monorepo=True)}
    )

    item = _checklist_item(summary, tmp_path)

    assert item.trust_line == "★ 71,234 · updated 3 weeks ago · MIT · github.com/modelcontextprotocol/servers"
    assert item.part_of == "part of modelcontextprotocol/servers"
    assert item.trust_repo == "modelcontextprotocol/servers"


def test_the_registry_subfolder_field_shows_part_of_in_preflight(tmp_path) -> None:
    server = npm_entry("io.github.modelcontextprotocol/fetch", description="Fetch pages.")
    server["server"]["repository"] = {"url": "https://github.com/modelcontextprotocol/servers", "subfolder": "src/fetch"}

    (found,) = find(["fetch"], serving({"fetch": [server]})).servers

    assert _checklist_item(found, tmp_path).part_of == "part of modelcontextprotocol/servers"


def test_relative_times() -> None:
    now = datetime(2026, 12, 22, tzinfo=UTC)

    def ago(days: int) -> str:
        return trust.relative_time((now - timedelta(days=days)).isoformat(), now)

    assert [ago(0), ago(1), ago(5), ago(20), ago(90), ago(400), ago(800)] == [
        "today",
        "yesterday",
        "5 days ago",
        "2 weeks ago",
        "3 months ago",
        "1 year ago",
        "2 years ago",
    ]
