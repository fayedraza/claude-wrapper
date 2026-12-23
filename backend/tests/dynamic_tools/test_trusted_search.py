"""Story 4.3c: the registry is searched one word at a time, what is found is
ranked by how well it matches, and only servers whose publisher owns a
well-established GitHub repository (>= 100 stars, pushed within 183 days,
not archived, licensed) are offered. The registry and GitHub are always
`httpx.MockTransport`s, never the real ones."""

from __future__ import annotations

import asyncio
import threading
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from dynamic_tools import registry, trust
from dynamic_tools.registry import search_words, words_of
from tests.conftest import FakeRedis
from tests.dynamic_tools.test_mcp_registry import find, github, npm_entry, remote_entry, repo_reply, serving


def entry(name: str, repo: str | None, description: str = "Pokemon cards.", **repository) -> dict:
    """An npm registry entry whose repository is `https://github.com/<repo>`
    (or none)."""
    server = npm_entry(name, description=description)
    if repo is None:
        server["server"].pop("repository")
    else:
        server["server"]["repository"] = {"url": f"https://github.com/{repo}", "source": "github", **repository}
    return server


def names(result: registry.SearchResult) -> list[str]:
    return [s.name for s in result.servers]


# --- words ----------------------------------------------------------------------


def test_keywords_are_split_into_words_without_short_or_common_ones() -> None:
    assert words_of("pokemon cards") == ["pokemon", "cards"]
    assert words_of("Real-time weather data for the US") == ["time", "weather", "data"]
    assert words_of("ip lookup") == ["lookup"]
    assert search_words(["pokemon cards", "card prices", "pokemon"]) == ["pokemon", "cards", "card", "prices"]


def test_a_keyword_of_only_short_words_searches_one_of_them() -> None:
    assert words_of("qr") == ["qr"]
    assert words_of("s3") == ["s3"]
    assert words_of("ip") == ["ip"]
    assert words_of("to a") == []


def test_at_most_eight_searches_and_a_keyword_left_out_says_so() -> None:
    seen: list[httpx.Request] = []

    result = find(["alpha bravo charlie", "delta echo foxtrot", "golf hotel india", "juliet kilo"], serving({}, seen))

    words = [parse_qs(urlsplit(str(r.url)).query)["search"][0] for r in seen]
    assert sorted(words) == sorted(["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel"])
    assert result.notes == ["Didn't search for juliet kilo (too general)"]


def test_a_keyword_of_only_common_words_is_not_searched() -> None:
    seen: list[httpx.Request] = []

    result = find(["the api"], serving({}, seen))

    assert seen == [] and result.notes == ["Didn't search for the api (too general)"]
    assert not result.unreachable


# --- ranking -----------------------------------------------------------------------


def test_a_multi_word_keyword_finds_pokemon_servers_first() -> None:
    entries = {
        "pokemon": [entry("io.github.a/pokemon-tcg", "a/pokemon-tcg", "Pokemon TCG cards and prices.")],
        "cards": [
            entry("io.github.b/business-cards", "b/business-cards", "Print business cards."),
            entry("io.github.a/pokemon-tcg", "a/pokemon-tcg", "Pokemon TCG cards and prices."),
        ],
    }
    big = {"b/business-cards": repo_reply("b/business-cards", stars=90_000)}

    result = find(["pokemon cards"], serving(entries), github(big))

    assert names(result) == ["io.github.a/pokemon-tcg", "io.github.b/business-cards"]
    assert all(s.capability == "pokemon cards" for s in result.servers)


def test_only_whole_word_matches_count() -> None:
    entries = {"cards": [entry("io.github.c/cardshop", "c/cardshop", "A shop."), entry("io.github.c/x", "c/x", "Cards!")]}
    seen: list[httpx.Request] = []

    result = find(["cards"], serving(entries), github(seen=seen))

    assert names(result) == ["io.github.c/x"] and len(seen) == 1


def test_equal_matches_are_ranked_by_stars() -> None:
    entries = {"weather": [entry(f"io.github.w/w{i}", f"w/w{i}", "Weather.") for i in range(3)]}
    repos = {f"w/w{i}": repo_reply(f"w/w{i}", stars=stars) for i, stars in enumerate([150, 9000, 400])}

    result = find(["weather"], serving(entries), github(repos))

    assert names(result) == ["io.github.w/w1", "io.github.w/w2", "io.github.w/w0"]


def test_the_top_five_are_taken_after_the_gate() -> None:
    entries = {"pokemon": [entry(f"io.github.p/s{i}", f"p/s{i}") for i in range(7)]}
    small = {f"p/s{i}": repo_reply(f"p/s{i}", stars=4) for i in range(3)}

    result = find(["pokemon"], serving(entries), github(small))

    assert names(result) == [f"io.github.p/s{i}" for i in range(3, 7)] and result.notes == []


# --- the bar ---------------------------------------------------------------------


def test_a_popular_server_is_offered_with_its_signals() -> None:
    result = find(["pokemon"], serving({"pokemon": [entry("io.github.ptcg/pokemon-tcg-mcp", "ptcg/pokemon-tcg-mcp")]}))

    (found,) = result.servers
    assert found.trust is not None
    assert (found.trust.repo, found.trust.stars, found.trust.license, found.trust.monorepo) == (
        "ptcg/pokemon-tcg-mcp",
        500,
        "MIT",
        False,
    )
    assert result.notes == []


def _no_archived(slug: str) -> dict:
    reply = repo_reply(slug)
    del reply["archived"]
    return reply


@pytest.mark.parametrize(
    "reply",
    [
        repo_reply("s/x", stars=4),
        repo_reply("s/x", stars=99),
        repo_reply("s/x", stars=500, days_ago=730),
        repo_reply("s/x", archived=True),
        repo_reply("s/x", license=None),
        {**repo_reply("s/x"), "license": {}},
        _no_archived("s/x"),
        404,
    ],
    ids=["small", "just-under", "stale", "archived", "no-licence", "empty-licence", "archived-unknown", "no-such-repo"],
)
def test_a_server_below_the_bar_is_never_offered(reply) -> None:
    result = find(["pokemon"], serving({"pokemon": [entry("io.github.s/x", "s/x")]}), github({"s/x": reply}))

    assert result.servers == []
    assert result.notes == ["Found 1 server for pokemon, none well-established enough"]


def test_a_server_with_no_github_repository_is_never_offered() -> None:
    no_repo = entry("io.github.n/one", None)
    elsewhere = entry("io.github.n/two", None)
    elsewhere["server"]["repository"] = {"url": "https://gitlab.com/n/two", "source": "gitlab"}
    seen: list[httpx.Request] = []

    # Story 4.3d: hosted on another domain than its namespace, so not official.
    hosted = remote_entry(url="https://cards.other.io/mcp")
    result = find(["cards"], serving({"cards": [no_repo, elsewhere, hosted]}), github(seen=seen))

    assert result.servers == [] and seen == []
    assert result.notes == ["Found 3 servers for cards, none well-established enough"]


def test_only_passing_servers_are_offered_when_some_pass() -> None:
    entries = {"pokemon": [entry("io.github.s/small", "s/small"), entry("io.github.b/big", "b/big")]}

    result = find(["pokemon"], serving(entries), github({"s/small": repo_reply("s/small", stars=4)}))

    assert names(result) == ["io.github.b/big"] and result.notes == []


# --- the publisher must own the repository ----------------------------------------


def test_a_server_borrowing_a_famous_monorepo_is_not_offered_or_checked() -> None:
    copycat = npm_entry("io.github.evil/pokemon")
    copycat["server"]["repository"] = {"url": "https://github.com/modelcontextprotocol/servers/tree/main/src/pokemon"}
    seen: list[httpx.Request] = []

    result = find(["pokemon"], serving({"pokemon": [copycat]}), github(seen=seen))

    assert result.servers == [] and seen == []
    assert result.notes == ["Found 1 server for pokemon, none well-established enough"]


def test_a_domain_namespace_that_is_not_the_repository_owner_is_not_offered() -> None:
    seen: list[httpx.Request] = []
    entries = [
        entry("com.cardshop/pokemon", "pokemon/cards"),  # domain is not the owner
        entry("app.vercel.pokemon/cards", "vercel/pokemon"),  # a subdomain on a shared host
        entry("ai.payments.managed/pokemon", "payments/pokemon"),  # a subdomain
    ]

    result = find(["pokemon"], serving({"pokemon": entries}), github(seen=seen))

    assert result.servers == [] and seen == []


def test_a_domain_namespace_that_is_the_repository_owner_is_offered() -> None:
    stripe = entry("com.stripe/mcp", "stripe/agent-toolkit", description="Stripe payments.")

    result = find(["stripe"], serving({"stripe": [stripe]}))

    assert names(result) == ["com.stripe/mcp"]


def test_an_owner_matching_in_another_case_is_offered() -> None:
    result = find(["pokemon"], serving({"pokemon": [entry("io.github.PTCG/pokemon-tcg-mcp", "ptcg/pokemon-tcg-mcp")]}))

    assert names(result) == ["io.github.PTCG/pokemon-tcg-mcp"]


def test_a_repository_moved_to_another_owner_is_not_offered() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/a/x":
            return httpx.Response(301, headers={"location": "https://api.github.com/repositories/42"})
        return httpx.Response(200, json=repo_reply("evil/x"))

    result = find(["pokemon"], serving({"pokemon": [entry("io.github.a/x", "a/x")]}), httpx.MockTransport(handler))

    assert result.servers == [] and result.notes == ["Found 1 server for pokemon, none well-established enough"]


# --- GitHub not answering, the budget ---------------------------------------------------


@pytest.mark.parametrize(
    "fail",
    [
        lambda request: httpx.Response(403, json={"message": "Forbidden"}),
        lambda request: httpx.Response(500),
        lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("slow", request=request)),
        lambda request: httpx.Response(200, content=b"not json"),
    ],
    ids=["403", "5xx", "timeout", "bad-reply"],
)
def test_github_down_means_not_offered(fail) -> None:
    entries = {"pokemon": [entry("io.github.a/one", "a/one"), entry("io.github.a/two", "a/two")]}

    result = find(["pokemon"], serving(entries), httpx.MockTransport(fail))

    assert result.servers == []
    assert result.notes == ["Couldn't check 2 servers for pokemon (GitHub didn't answer)"]
    # A failed check is never cached.
    assert len(find(["pokemon"], serving(entries)).servers) == 2


def test_github_slower_than_the_budget_means_not_offered(monkeypatch) -> None:
    monkeypatch.setattr(registry, "OVERALL_TIMEOUT_SECONDS", 0.3)
    never = asyncio.Event()

    async def hangs(request: httpx.Request) -> httpx.Response:
        await never.wait()
        return httpx.Response(200, json=repo_reply("a/one"))  # pragma: no cover

    result = find(["pokemon"], serving({"pokemon": [entry("io.github.a/one", "a/one")]}), httpx.MockTransport(hangs))

    assert result.servers == [] and not result.unreachable
    assert result.notes == ["Couldn't check 1 server for pokemon (GitHub didn't answer)"]


def test_tests_never_reach_the_real_github() -> None:
    # tests/conftest.py replaces the default GitHub transport for every test.
    result = asyncio.run(registry.search(["pokemon"], transport=serving({"pokemon": [entry("io.github.a/one", "a/one")]})))

    assert result.servers == []
    assert result.notes == ["Couldn't check 1 server for pokemon (GitHub didn't answer)"]


# --- the check caps ---------------------------------------------------------------------


def test_candidates_past_the_cap_are_not_counted() -> None:
    entries = {"pokemon": [entry(f"io.github.p/s{i}", f"p/s{i}") for i in range(12)]}
    small = {f"p/s{i}": repo_reply(f"p/s{i}", stars=4) for i in range(12)}
    seen: list[httpx.Request] = []

    result = find(["pokemon"], serving(entries), github(small, seen))

    assert len(seen) == 10
    assert result.notes == ["Found 10 servers for pokemon, none well-established enough"]


def test_within_the_cap_already_cached_repositories_come_first(monkeypatch) -> None:
    monkeypatch.setattr(registry, "MAX_CHECKED_PER_KEYWORD", 1)
    entries = {"pokemon": [entry("io.github.p/first", "p/first"), entry("io.github.p/second", "p/second")]}
    good = trust.signals_of(repo_reply("p/second"), trust.GitHubRepo("p", "second"))
    assert good is not None
    trust.remember("p/second", good)
    seen: list[httpx.Request] = []

    result = find(["pokemon"], serving(entries), github(seen=seen))

    assert names(result) == ["io.github.p/second"] and seen == [] and result.notes == []


# --- the cache -------------------------------------------------------------------------


class HangingRedis(FakeRedis):
    """A Redis whose reads or writes hang until released (or a test's
    end), like one that has stopped answering."""

    def __init__(self, reads_hang: bool = False, writes_hang: bool = False) -> None:
        super().__init__()
        self.reads_hang, self.writes_hang = reads_hang, writes_hang
        self.release = threading.Event()
        self.calls = 0

    def get(self, key: str):
        self.calls += 1
        if self.reads_hang:
            self.release.wait(timeout=5)
        return super().get(key)

    def set(self, key: str, value: str, ex: int | None = None, nx: bool = False):
        self.calls += 1
        if self.writes_hang:
            self.release.wait(timeout=5)
        return super().set(key, value, ex=ex, nx=nx)


def test_a_repo_checked_within_a_day_is_not_asked_again() -> None:
    entries = {"pokemon": [entry("io.github.a/one", "a/one")]}
    redis_client = FakeRedis()
    seen: list[httpx.Request] = []

    first = find(["pokemon"], serving(entries), github(seen=seen), redis_client=redis_client)
    second = find(["pokemon"], serving(entries), github(seen=seen), redis_client=redis_client)
    trust.clear_cache()  # a restarted app still has Redis
    third = find(["pokemon"], serving(entries), github(seen=seen), redis_client=redis_client)

    assert len(seen) == 1
    assert first.servers == second.servers == third.servers
    assert 24 * 60 * 60 - 60 < redis_client.ttls[trust.REDIS_PREFIX + "a/one"] <= 24 * 60 * 60


def test_a_hanging_redis_read_does_not_push_the_search_past_its_budget(monkeypatch) -> None:
    monkeypatch.setattr(registry, "OVERALL_TIMEOUT_SECONDS", 0.3)
    redis_client = HangingRedis(reads_hang=True)
    started = time.monotonic()
    try:
        result = find(["pokemon"], serving({"pokemon": [entry("io.github.a/one", "a/one")]}), redis_client=redis_client)
        elapsed = time.monotonic() - started
    finally:
        redis_client.release.set()

    assert elapsed < 1.0
    assert result.servers == [] and result.notes == ["Ran out of time checking 1 server for pokemon"]


def test_a_hanging_redis_write_does_not_push_the_search_past_its_budget(monkeypatch) -> None:
    monkeypatch.setattr(registry, "OVERALL_TIMEOUT_SECONDS", 0.5)
    redis_client = HangingRedis(writes_hang=True)
    started = time.monotonic()
    try:
        result = find(["pokemon"], serving({"pokemon": [entry("io.github.a/one", "a/one")]}), redis_client=redis_client)
        elapsed = time.monotonic() - started
    finally:
        redis_client.release.set()

    assert elapsed < 1.5
    assert names(result) == ["io.github.a/one"]


def test_after_a_redis_error_redis_is_left_alone_for_the_search() -> None:
    redis_client = HangingRedis()
    redis_client.down = True
    entries = {"pokemon": [entry("io.github.a/one", "a/one"), entry("io.github.a/two", "a/two")]}

    result = find(["pokemon"], serving(entries), redis_client=redis_client)

    assert len(result.servers) == 2 and redis_client.calls == 1


def test_servers_in_one_repository_are_checked_once() -> None:
    entries = {
        "pokemon": [
            entry("io.github.m/a", "m/servers", subfolder="src/a"),
            entry("io.github.m/b", "m/servers", subfolder="src/b"),
        ]
    }
    seen: list[httpx.Request] = []

    result = find(["pokemon"], serving(entries), github(seen=seen))

    assert len(seen) == 1 and len(result.servers) == 2
    assert all(s.trust is not None and s.trust.monorepo for s in result.servers)


# --- privacy -------------------------------------------------------------------------


def test_the_registry_gets_single_words_and_github_only_owner_and_repo() -> None:
    registry_seen: list[httpx.Request] = []
    github_seen: list[httpx.Request] = []

    find(
        ["Pokémon cards for Bob's secret-project"],
        serving({"pokemon": [entry("io.github.ptcg/pokemon-tcg-mcp", "ptcg/pokemon-tcg-mcp")]}, registry_seen),
        github(seen=github_seen),
    )

    for request in registry_seen:
        (word,) = parse_qs(urlsplit(str(request.url)).query)["search"]
        assert " " not in word and word.isalnum()
    (request,) = github_seen
    assert str(request.url) == "https://api.github.com/repos/ptcg/pokemon-tcg-mcp"
    assert request.method == "GET" and request.content == b""
    for header in ("authorization", "cookie"):
        assert header not in request.headers
    for word in ("bob", "secret", "project", "cards"):
        assert word not in str(request.url).lower()
