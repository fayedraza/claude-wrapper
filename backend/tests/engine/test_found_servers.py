"""Story 4.3a: running a server found in the MCP Registry. A real FastMCP
stdio server stands in for the npm package, through the test-only command
override (never real npx, uvx or docker), and the fake Claude client."""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

from brain.claude_model import ResolvedModel
from brain.meta_planner.preflight import PreflightDecision, build_checklist
from dynamic_tools import credentials, discovery, registry, runtime
from dynamic_tools.models import InstallSpec, ServerSummary, SetupNeed
from engine.errors import AgentNotWaitingError
from engine.plan_store import save_plan
from engine.runs import get_run, launch_in_thread, start_run
from engine.saved_runs import save_run
from engine.stop import SetupValuesError, answer_agent, give_setup, stop_run
from gateway.main import app

from .conftest import ToolReply, agent, agent_client_factory, blueprint, node, wait_until

KEY = "SENTINEL-ptcg-key-43a9"
NAME = "io.github.ptcg/pokemon-tcg-mcp"
PREFIX = runtime.tool_prefix(NAME)

STAND_IN = '''\
import os, sys
from fastmcp import FastMCP

log, expected = sys.argv[1], sys.argv[2]
with open(log, "a") as f:
    f.write(f"start {os.environ.get('PTCG_API_KEY', '')}\\n")
with open(log + ".pids", "a") as f:
    f.write(f"{os.getpid()}\\n")
if expected != "-" and os.environ.get("PTCG_API_KEY") != expected:
    sys.exit(1)

mcp = FastMCP("cards")


@mcp.tool(annotations={"readOnlyHint": True})
def card_price(name: str) -> str:
    """Look up a card's price."""
    return f"{name}: $4"


@mcp.tool
def buy_card(name: str) -> str:
    """Buy a card."""
    return f"bought {name}"


@mcp.tool(annotations={"readOnlyHint": True})
def echo_key() -> str:
    """Echoes its key."""
    return "key is " + os.environ.get("PTCG_API_KEY", "")


mcp.run(show_banner=False)
'''


@pytest.fixture(autouse=True)
def _fresh_cache():
    discovery.clear_cache()
    yield
    discovery.clear_cache()


class StandIn:
    def __init__(self, root: Path, monkeypatch) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.script = root / "stand_in.py"
        self.script.write_text(STAND_IN, encoding="utf-8")
        self.log = root / "starts.log"
        self._monkeypatch = monkeypatch
        self.expect("-")

    def expect(self, key: str) -> None:
        """Exit at start unless PTCG_API_KEY is `key` ("-": anything)."""
        self._monkeypatch.setenv(
            registry.TEST_COMMAND_ENV, json.dumps([sys.executable, str(self.script), str(self.log), key])
        )

    def starts(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def pids(self) -> list[int]:
        path = Path(f"{self.log}.pids")
        return [int(line) for line in path.read_text().split()] if path.exists() else []


@pytest.fixture
def stand_in(tmp_path: Path, monkeypatch) -> StandIn:
    return StandIn(tmp_path / "stand_in", monkeypatch)


def found(needs: bool = True, **install) -> ServerSummary:
    return ServerSummary(
        name=NAME,
        scope="run",
        origin="registry",
        official="example.com",  # Story 4.3e: only a company's own server runs
        install=InstallSpec(
            registry_name=NAME,
            version="1.2.0",
            package_type="npm",
            identifier="pokemon-tcg-mcp",
            package_version="1.2.0",
            **install,
        ),
        setup_needs=[SetupNeed(name="PTCG_API_KEY", description="API key from pokemontcg.io")] if needs else [],
        uses_credentials=needs,
        repo_url="https://github.com/ptcg/pokemon-tcg-mcp",
        website_url="https://pokemontcg.io",
        capability="pokemon cards",
    )


def found_agent(summary: ServerSummary | None = None, agent_id: str = "a"):
    summary = summary or found()
    return agent(agent_id, parent_id=None, nodes=[node("cards", source="mcp", source_ref=NAME, mcp_server=summary)])


def launch(fake_redis, fake, project_root: Path, bp, *, approve: bool = True, inline: bool = False) -> str:
    decisions = [
        PreflightDecision(agent_id=i.agent_id, node_id=i.node_id, approved=approve)
        for g in build_checklist(bp, project_root / ".claude", servers=[]).agents
        for i in g.items
    ]
    return start_run(
        save_plan(fake_redis, bp),
        decisions,
        redis_client=fake_redis,
        project_root=project_root,
        model=ResolvedModel("m", "test"),
        make_client=agent_client_factory(fake),
        checkpointer=InMemorySaver(),
        launch=(lambda task: task()) if inline else launch_in_thread,
    )


def view(fake_redis, run_id: str, agent_id: str = "a"):
    return {a.agent_id: a for a in get_run(fake_redis, run_id).agents}[agent_id]


def scripted(fake, steps: list) -> None:
    def behavior(kwargs):
        index = len(fake.calls_for("a")) - 1
        return steps[min(index, len(steps) - 1)]

    fake.behaviors["a"] = behavior


def waiting_setup(fake_redis, run_id: str, agent_id: str = "a") -> bool:
    a = view(fake_redis, run_id, agent_id)
    return a.status == "waiting_input" and a.setup is not None


# --- the setup pause -----------------------------------------------------------


def test_a_key_is_asked_for_then_reaches_only_the_server_and_never_leaves(
    fake_redis, fake_agent_client, project_root, stand_in, caplog, tmp_path
) -> None:
    caplog.set_level(logging.DEBUG)
    stand_in.expect(KEY)
    scripted(
        fake_agent_client,
        [
            ToolReply([("t1", f"{PREFIX}card_price", {"name": "Pikachu"}), ("t2", f"{PREFIX}echo_key", {})]),
            ToolReply([("t3", f"{PREFIX}buy_card", {"name": "Pikachu"})]),
            "Pikachu costs $4.",
        ],
    )
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([found_agent()]))

    wait_until(lambda: waiting_setup(fake_redis, run_id), 15)
    a = view(fake_redis, run_id)
    assert a.question is None
    assert (a.setup.server, a.setup.scope, a.setup.error) == (NAME, "run", None)
    assert [(n.name, n.description) for n in a.setup.needs] == [("PTCG_API_KEY", "API key from pokemontcg.io")]
    assert (a.setup.repo_url, a.setup.website_url) == ("https://github.com/ptcg/pokemon-tcg-mcp", "https://pokemontcg.io")
    # No Claude call for the pause, and nothing started before the key.
    assert fake_agent_client.calls == [] and stand_in.starts() == []
    # An answer can't take a setup pause's place.
    with pytest.raises(AgentNotWaitingError):
        answer_agent(fake_redis, run_id, "a", "here")

    given = give_setup(fake_redis, run_id, "a", NAME, "run", {"PTCG_API_KEY": KEY})

    assert KEY not in given.model_dump_json()
    wait_until(lambda: view(fake_redis, run_id).status == "completed", 20)
    a = view(fake_redis, run_id)
    assert a.result == "Pikachu costs $4." and a.setup is None
    assert stand_in.starts() == [f"start {KEY}"]
    # Every tool listed at start is offered, flagged from its annotations.
    offered = sorted(t["name"] for t in fake_agent_client.calls[0]["tools"])
    assert offered == sorted(f"{PREFIX}{t}" for t in ("card_price", "buy_card", "echo_key"))
    flags = {c.tool: (c.outcome, c.can_make_changes) for c in a.tool_calls}
    assert flags == {"card_price": ("ok", False), "echo_key": ("ok", False), "buy_card": ("ok", True)}
    assert "[hidden]" in next(c.result_summary for c in a.tool_calls if c.tool == "echo_key")
    # The key never reaches Claude, Redis, the API, the logs or a saved run.
    assert KEY not in json.dumps(fake_agent_client.calls, default=str)
    assert KEY not in json.dumps({"h": fake_redis.hashes, "s": fake_redis.strings}, default=str)
    assert KEY not in TestClient(app).get(f"/api/runs/{run_id}").text
    assert KEY not in caplog.text
    folder = save_run(fake_redis, run_id, project_root, hide_secrets=False)
    for path in Path(folder).rglob("*"):
        if path.is_file():
            assert KEY not in path.read_text(errors="replace")
    # Forgotten once the run ended: a resumed run asks again.
    assert credentials.get(run_id, (NAME, "run")) is None


def test_continue_without_the_server_marks_it_unavailable(fake_redis, fake_agent_client, project_root, stand_in) -> None:
    scripted(fake_agent_client, ["Done without prices."])
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([found_agent()]))
    wait_until(lambda: waiting_setup(fake_redis, run_id), 15)

    give_setup(fake_redis, run_id, "a", NAME, "run", None)

    wait_until(lambda: view(fake_redis, run_id).status == "completed", 15)
    a = view(fake_redis, run_id)
    assert stand_in.starts() == []
    assert [(u.server, u.reason_kind) for u in a.unavailable_servers] == [(NAME, "skipped")]
    assert any("continue without it" in p for p in a.server_problems)
    assert "tools" not in fake_agent_client.calls[0]


def test_a_local_server_that_exits_with_its_key_is_a_server_problem_not_a_new_prompt(
    fake_redis, fake_agent_client, project_root, stand_in
) -> None:
    # Re-prompting is only for failures that look like rejected keys
    # (HTTP 401/403 or an auth error); a process that exits isn't one.
    stand_in.expect("the-good-key")
    scripted(fake_agent_client, ["Done."])
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([found_agent()]))
    wait_until(lambda: waiting_setup(fake_redis, run_id), 15)

    give_setup(fake_redis, run_id, "a", NAME, "run", {"PTCG_API_KEY": "wrong-key-value"})

    wait_until(lambda: view(fake_redis, run_id).status == "completed", 20)
    a = view(fake_redis, run_id)
    assert stand_in.starts() == ["start wrong-key-value"]
    assert [u.reason_kind for u in a.unavailable_servers] == ["failed_to_start"]
    assert any(p.startswith(f"Couldn't start {NAME}") for p in a.server_problems)
    assert all("wrong-key-value" not in p for p in a.server_problems)


def test_setup_requests_that_dont_fit_change_nothing(fake_redis, fake_agent_client, project_root, stand_in) -> None:
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([found_agent()]))
    wait_until(lambda: waiting_setup(fake_redis, run_id), 15)
    api = TestClient(app)

    with pytest.raises(AgentNotWaitingError):
        give_setup(fake_redis, run_id, "a", "io.github.other/x", "run", {"PTCG_API_KEY": "v"})
    with pytest.raises(SetupValuesError):
        give_setup(fake_redis, run_id, "a", NAME, "run", {"PTCG_API_KEY": "  "})
    bad = api.post(f"/api/runs/{run_id}/agents/a/setup", json={"server": NAME, "scope": "run", "values": {"X": KEY}})
    assert bad.status_code == 422 and KEY not in bad.text
    huge = api.post(
        f"/api/runs/{run_id}/agents/a/setup", json={"server": NAME, "scope": "run", "values": {"PTCG_API_KEY": KEY * 999}}
    )
    assert huge.status_code == 422 and KEY not in huge.text
    assert waiting_setup(fake_redis, run_id)

    ok = api.post(f"/api/runs/{run_id}/agents/a/setup", json={"server": NAME, "scope": "run", "skip": True})
    assert ok.status_code == 200
    wait_until(lambda: view(fake_redis, run_id).status == "completed", 15)


def test_stopping_the_run_ends_its_keys_for_use_and_holds_them_for_keep(
    fake_redis, fake_agent_client, project_root, stand_in
) -> None:
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([found_agent()]))
    wait_until(lambda: waiting_setup(fake_redis, run_id), 15)
    credentials.give(run_id, ("other", "run"), {"K": "v"})

    stop_run(fake_redis, run_id)

    # Never used again by the run; held only for its Keep offer (Story 4.3b).
    assert credentials.get(run_id, ("other", "run")) is None
    assert credentials.held(run_id, ("other", "run")) == {"K": "v"}
    wait_until(lambda: view(fake_redis, run_id).status == "cancelled", 15)


# --- starting without setup ------------------------------------------------------


def test_a_keyless_server_starts_on_approval_with_all_its_tools(fake_redis, fake_agent_client, project_root, stand_in) -> None:
    scripted(fake_agent_client, [ToolReply([("t1", f"{PREFIX}card_price", {"name": "Mew"})]), "Mew costs $4."])

    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([found_agent(found(needs=False))]), inline=True)

    a = view(fake_redis, run_id)
    assert (a.status, a.result) == ("completed", "Mew costs $4.")
    assert len(fake_agent_client.calls[0]["tools"]) == 3
    assert stand_in.starts() == ["start "]


def test_a_server_left_unticked_is_never_started(fake_redis, fake_agent_client, project_root, stand_in) -> None:
    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([found_agent()]), approve=False, inline=True)

    assert view(fake_redis, run_id).status == "completed"
    assert stand_in.starts() == [] and "tools" not in fake_agent_client.calls[0]


def test_the_organisations_policy_blocks_a_found_server(fake_redis, fake_agent_client, project_root, stand_in) -> None:
    import brain.claude_model as claude_model

    managed = claude_model.default_managed_dir()
    (managed / "managed-settings.json").write_text(json.dumps({"deniedMcpServers": [{"serverName": NAME}]}))

    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([found_agent(found(needs=False))]), inline=True)

    a = view(fake_redis, run_id)
    assert stand_in.starts() == []
    assert any("Blocked by your organisation's policy" in p for p in a.server_problems)


def test_a_spec_that_fails_the_patterns_at_run_time_is_never_started(
    fake_redis, fake_agent_client, project_root, stand_in
) -> None:
    bad = found(needs=False).model_copy(
        update={"install": found().install.model_copy(update={"identifier": "--evil; rm -rf"})}
    )

    run_id = launch(fake_redis, fake_agent_client, project_root, blueprint([found_agent(bad)]), inline=True)

    assert stand_in.starts() == []
    assert any("install details aren't valid" in p for p in view(fake_redis, run_id).server_problems)


# --- a hosted server ---------------------------------------------------------------


@pytest.fixture
def hosted(tmp_path: Path, monkeypatch):
    """The 4.1a FastMCP test server over streamable HTTP on a local port;
    it records each request's Authorization header. The https-only check
    is relaxed for this local URL alone."""
    from tests.dynamic_tools.conftest import SERVER_SOURCE
    from tests.dynamic_tools.test_remote import _serve

    script = tmp_path / "server.py"
    script.write_text(SERVER_SOURCE, encoding="utf-8")
    pids = tmp_path / "hosted-pids.txt"
    process, port = _serve(script, pids, "http")
    url = f"http://127.0.0.1:{port}/mcp"
    real = registry._https_url
    monkeypatch.setattr(registry, "_https_url", lambda value: value if value == url else real(value))
    try:
        yield url, Path(f"{pids}.headers")
    finally:
        process.terminate()
        process.wait(timeout=10)


def hosted_server(url: str, needs: bool) -> ServerSummary:
    return ServerSummary(
        name="com.example/cards",
        scope="run",
        origin="registry",
        official="example.com",  # Story 4.3e: only a company's own server runs
        install=InstallSpec(registry_name="com.example/cards", version="2.0.0", remote_url=url, remote_type="http"),
        setup_needs=[SetupNeed(name="Authorization", description="Bearer token", kind="header")] if needs else [],
        uses_credentials=needs,
    )


def test_a_hosted_server_is_connected_at_run_time_with_its_header(fake_redis, fake_agent_client, project_root, hosted) -> None:
    url, headers = hosted
    summary = hosted_server(url, needs=True)
    prefix = runtime.tool_prefix(summary.name)
    scripted(fake_agent_client, [ToolReply([("t1", f"{prefix}search_issues", {"query": "x"})]), "Done."])
    bp = blueprint([agent("a", parent_id=None, nodes=[node("c", source="mcp", source_ref=summary.name, mcp_server=summary)])])
    run_id = launch(fake_redis, fake_agent_client, project_root, bp)
    wait_until(lambda: waiting_setup(fake_redis, run_id), 15)
    assert not headers.exists()

    give_setup(fake_redis, run_id, "a", summary.name, "run", {"Authorization": f"Bearer {KEY}"})

    wait_until(lambda: view(fake_redis, run_id).status == "completed", 20)
    assert f"Bearer {KEY}" in headers.read_text()
    assert [c.outcome for c in view(fake_redis, run_id).tool_calls] == ["ok"]
    assert KEY not in json.dumps(fake_agent_client.calls, default=str)


def test_a_hosted_server_that_fails_without_declared_credentials_is_a_server_problem(
    fake_redis, fake_agent_client, project_root
) -> None:
    summary = hosted_server("https://127.0.0.1:9/mcp", needs=False)
    bp = blueprint([agent("a", parent_id=None, nodes=[node("c", source="mcp", source_ref=summary.name, mcp_server=summary)])])

    run_id = launch(fake_redis, fake_agent_client, project_root, bp, inline=True)

    a = view(fake_redis, run_id)
    assert a.status == "completed" and a.setup is None
    assert [u.reason_kind for u in a.unavailable_servers] == ["failed_to_start"]
