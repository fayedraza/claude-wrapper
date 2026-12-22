"""Story 4.1b: agents call the tools of their approved MCP servers. A real
FastMCP stdio server in a temp folder, configured in the temp HOME, and the
fake Claude client."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from brain.claude_model import ResolvedModel
from brain.meta_planner.preflight import PreflightDecision, build_checklist
from dynamic_tools import discovery, processes, runtime
from engine.agent_call import TOOLS_PROMPT
from engine.plan_store import save_plan
from engine.runs import get_run, launch_in_thread, start_run
from engine.saved_runs import save_run

from .conftest import ToolReply, agent, agent_client_factory, blueprint, wait_until
from .tool_servers import SENTINEL, DemoServer, all_stopped, scripted, tool_agent


@pytest.fixture(autouse=True)
def _fresh_cache():
    discovery.clear_cache()
    yield
    discovery.clear_cache()


@pytest.fixture
def demo(tmp_path: Path, project_root: Path) -> DemoServer:
    server = DemoServer(tmp_path / "server")
    server.configure(project_root)
    return server


def approve_all(bp, project_root: Path) -> list[PreflightDecision]:
    return [
        PreflightDecision(agent_id=i.agent_id, node_id=i.node_id, approved=True)
        for g in build_checklist(bp, project_root / ".claude", servers=[]).agents
        for i in g.items
    ]


def run_inline(bp, fake_redis, fake, project_root: Path):
    run_id = start_run(
        save_plan(fake_redis, bp),
        approve_all(bp, project_root),
        redis_client=fake_redis,
        project_root=project_root,
        model=ResolvedModel("claude-sonnet-5-5", "test"),
        make_client=agent_client_factory(fake),
        checkpointer=InMemorySaver(),
        launch=lambda task: task(),
    )
    return run_id, {a.agent_id: a for a in get_run(fake_redis, run_id).agents}


def use(name: str, value: dict, use_id: str = "toolu_1") -> ToolReply:
    return ToolReply([(use_id, f"demo__{name}", value)])


def results_of(request: dict) -> list[dict]:
    last = request["messages"][-1]
    assert last["role"] == "user"
    return [b for b in last["content"] if b["type"] == "tool_result"]


# --- one call, and what Claude is sent ---------------------------------------


def test_one_tool_call_runs_on_the_server_and_is_recorded(fake_redis, fake_agent_client, project_root, demo) -> None:
    first = ToolReply([("toolu_1", "demo__search_issues", {"query": "login"})], text="Searching.\n")
    scripted(fake_agent_client, "a", [first, "Found it."])

    run_id, agents = run_inline(blueprint([tool_agent(parent_id=None)]), fake_redis, fake_agent_client, project_root)

    a = agents["a"]
    assert (a.status, a.result) == ("completed", "Searching.\n\nFound it.")
    one, two = fake_agent_client.calls
    names = [t["name"] for t in one["tools"]]
    assert names == [f"demo__{t}" for t in ["search_issues", "create_issue", "fail", "slow", "token", "crash", "big"]]
    search = one["tools"][0]
    assert search["description"] == "Search the issues."
    assert search["input_schema"]["properties"]["query"]["type"] == "string"
    assert one["tool_choice"] == {"type": "auto"}
    assert TOOLS_PROMPT in one["system"] and "not available in this version" not in one["system"]
    assert "- demo: use its tools, whose names start with `demo__`" in one["messages"][0]["content"]
    # The whole reply goes back, then the result.
    assert two["messages"][1] == {
        "role": "assistant",
        "content": [
            {"type": "text", "text": "Searching.\n"},
            {"type": "tool_use", "id": "toolu_1", "name": "demo__search_issues", "input": {"query": "login"}},
        ],
    }
    assert results_of(two) == [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "found: login", "is_error": False}
    ]
    assert demo.calls() == ["search_issues login"]
    # Recorded, and the tokens of both rounds add up.
    (call,) = a.tool_calls
    assert (call.server, call.tool, call.outcome, call.result_summary) == ("demo", "search_issues", "ok", "found: login")
    assert call.input_summary == '{"query": "login"}' and call.duration_seconds >= 0 and call.at.endswith("Z")
    assert (a.input_tokens, a.output_tokens) == (22, 14)
    assert a.server_problems == []
    # The server ran only during the call, and its record is cleared.
    assert all_stopped(demo.pids())
    assert json.loads(processes.registry_path().read_text()) == []


def test_parallel_calls_run_and_answer_in_one_message(fake_redis, fake_agent_client, project_root, demo) -> None:
    uses = [(f"toolu_{i}", "demo__search_issues", {"query": f"q{i}"}) for i in range(3)]
    scripted(fake_agent_client, "a", [ToolReply(uses), "Done."])

    _, agents = run_inline(blueprint([tool_agent(parent_id=None)]), fake_redis, fake_agent_client, project_root)

    results = results_of(fake_agent_client.calls[1])
    assert [(r["tool_use_id"], r["content"]) for r in results] == [(f"toolu_{i}", f"found: q{i}") for i in range(3)]
    assert len(fake_agent_client.calls[1]["messages"]) == 3
    assert sorted(demo.calls()) == ["search_issues q0", "search_issues q1", "search_issues q2"]
    assert len(agents["a"].tool_calls) == 3


@pytest.mark.parametrize(
    ("reply", "expected", "ran", "outcome"),
    [
        (use("fail", {"reason": "boom"}), "boom", ["fail boom"], "error"),
        (
            use("search_issues", {"query": 1}),
            "Invalid input, so the tool wasn't run: 1 is not of type 'string'",
            [],
            "refused",
        ),
        (ToolReply([("toolu_1", "demo__nope", {})]), "Unknown tool: demo__nope.", [], "refused"),
        (ToolReply([("toolu_1", "github__search_issues", {"query": "x"})]), "Unknown tool", [], "refused"),
    ],
    ids=["tool error", "invalid input", "unknown tool", "another server's"],
)
def test_a_failed_call_is_an_error_result_and_the_agent_goes_on(
    fake_redis, fake_agent_client, project_root, demo, reply, expected, ran, outcome
) -> None:
    scripted(fake_agent_client, "a", [reply, "Went on."])

    _, agents = run_inline(blueprint([tool_agent(parent_id=None)]), fake_redis, fake_agent_client, project_root)

    (result,) = results_of(fake_agent_client.calls[1])
    assert result["is_error"] is True and expected in result["content"]
    assert demo.calls() == ran
    a = agents["a"]
    assert (a.status, a.result) == ("completed", "Went on.")
    assert [c.outcome for c in a.tool_calls] == [outcome]


def test_a_call_past_its_timeout_is_an_error(fake_redis, fake_agent_client, project_root, demo) -> None:
    # The server's own `timeout`, in milliseconds.
    demo.configure(project_root, timeout=1000)
    scripted(fake_agent_client, "a", [use("slow", {"seconds": 20}), "Went on."])

    _, agents = run_inline(blueprint([tool_agent(parent_id=None)]), fake_redis, fake_agent_client, project_root)

    (result,) = results_of(fake_agent_client.calls[1])
    assert result == {
        "type": "tool_result",
        "tool_use_id": "toolu_1",
        "content": "The tool timed out: it didn't respond within 1 second.",
        "is_error": True,
    }
    (call,) = agents["a"].tool_calls
    assert call.outcome == "error" and call.duration_seconds < 10
    assert agents["a"].status == "completed"
    assert all_stopped(demo.pids())


def test_the_default_timeout_is_a_minute() -> None:
    assert runtime.CALL_TIMEOUT_SECONDS == 60 and runtime.MAX_TOOL_CALLS == 50


# --- the limit ---------------------------------------------------------------


def test_the_fifty_first_call_gets_the_limit_and_the_next_round_no_tools(
    fake_redis, fake_agent_client, project_root, demo
) -> None:
    def round_of(n: int, start: int) -> ToolReply:
        return ToolReply([(f"toolu_{i}", "demo__search_issues", {"query": str(i)}) for i in range(start, start + n)])

    scripted(fake_agent_client, "a", [round_of(30, 0), round_of(25, 30), "Finished with what I had."])

    _, agents = run_inline(blueprint([tool_agent(parent_id=None)]), fake_redis, fake_agent_client, project_root)

    one, two, three = fake_agent_client.calls
    assert one["tool_choice"] == two["tool_choice"] == {"type": "auto"}
    # Tools stay defined, as earlier rounds use them, but none may be called.
    assert three["tool_choice"] == {"type": "none"} and three["tools"] == one["tools"]
    results = results_of(three)
    assert [r["is_error"] for r in results] == [False] * 20 + [True] * 5
    assert results[-1]["content"] == "Tool call limit (50) reached. Finish with what you have."
    assert len(demo.calls()) == 50
    a = agents["a"]
    assert a.status == "completed" and len(a.tool_calls) == 55
    # Refused calls aren't run and don't count.
    assert [c.outcome for c in a.tool_calls].count("refused") == 5


# --- which servers and tools --------------------------------------------------


def test_a_server_that_fails_to_start_is_left_out_and_claude_is_told(
    fake_redis, fake_agent_client, project_root, demo
) -> None:
    demo.configure(project_root, command="/nonexistent/demo-server")

    _, agents = run_inline(blueprint([tool_agent(parent_id=None)]), fake_redis, fake_agent_client, project_root)

    (call,) = fake_agent_client.calls
    assert "tools" not in call and "tool_choice" not in call
    problem = "Couldn't start demo: its command wasn't found"
    assert f"- demo: not available now ({problem})" in call["messages"][0]["content"]
    a = agents["a"]
    assert (a.status, a.server_problems) == ("completed", [problem])
    assert "/nonexistent" not in repr(fake_agent_client.calls) + repr(fake_redis.hashes)


def test_a_server_no_longer_configured_or_approved_is_not_started(
    fake_redis, fake_agent_client, project_root, tmp_path
) -> None:
    gone = tool_agent("a", server="gone", parent_id=None)
    # A project server Claude Code hasn't approved (any more).
    unapproved = DemoServer(tmp_path / "server")
    (project_root / ".mcp.json").write_text(json.dumps({"mcpServers": {"proj": unapproved.entry()}}))
    proj = tool_agent("b", server="proj", scope="project", parent_id=None)

    _, agents = run_inline(blueprint([gone, proj]), fake_redis, fake_agent_client, project_root)

    assert agents["a"].server_problems == ["gone is no longer in your configuration, so it wasn't started"]
    assert agents["b"].server_problems == ["proj wasn't started: Not approved in Claude Code yet"]
    assert unapproved.pids() == []
    assert all("tools" not in c for c in fake_agent_client.calls)
    assert {a.status for a in agents.values()} == {"completed"}


def test_a_server_matching_by_name_but_not_scope_is_not_started(fake_redis, fake_agent_client, project_root, demo) -> None:
    _, agents = run_inline(
        blueprint([tool_agent(scope="user", parent_id=None)]), fake_redis, fake_agent_client, project_root
    )

    assert agents["a"].server_problems == [
        "demo is now configured in the local scope, not the user scope it was approved in, so it wasn't started"
    ]
    assert demo.pids() == []


def test_tools_not_approved_are_not_offered_and_noted(fake_redis, fake_agent_client, project_root, demo) -> None:
    scripted(fake_agent_client, "a", [use("create_issue", {"title": "x"}), "ok"])

    _, agents = run_inline(
        blueprint([tool_agent(tools=["search_issues", "removed_since"], parent_id=None)]),
        fake_redis,
        fake_agent_client,
        project_root,
    )

    one = fake_agent_client.calls[0]
    assert [t["name"] for t in one["tools"]] == ["demo__search_issues"]
    # Calling one anyway is an unknown tool: never run.
    assert "Unknown tool" in results_of(fake_agent_client.calls[1])[0]["content"]
    assert demo.calls() == []
    assert agents["a"].server_problems == ["demo: 6 new tools not offered (not approved)"]


# --- stop reasons ---------------------------------------------------------------


def test_a_refusal_never_runs_its_tools(fake_redis, fake_agent_client, project_root, demo) -> None:
    refusal = ToolReply([("toolu_1", "demo__create_issue", {"title": "x"})], text="I won't.", stop_reason="refusal")
    scripted(fake_agent_client, "a", [refusal])

    _, agents = run_inline(blueprint([tool_agent(parent_id=None)]), fake_redis, fake_agent_client, project_root)

    assert len(fake_agent_client.calls) == 1 and demo.calls() == []
    assert (agents["a"].status, agents["a"].result, agents["a"].tool_calls) == ("completed", "I won't.", [])


def test_a_reply_cut_off_with_a_tool_use_never_runs_it(fake_redis, fake_agent_client, project_root, demo) -> None:
    cut = ToolReply([("toolu_1", "demo__create_issue", {"title": "x"})], text="Making it.", stop_reason="max_tokens")
    scripted(fake_agent_client, "a", [cut])
    bp = blueprint([tool_agent(parent_id=None)])
    run_id = start_run(
        save_plan(fake_redis, bp),
        approve_all(bp, project_root),
        redis_client=fake_redis,
        project_root=project_root,
        model=ResolvedModel("m", "test"),
        make_client=agent_client_factory(fake_agent_client),
        checkpointer=InMemorySaver(),
        launch=launch_in_thread,
    )

    wait_until(lambda: fake_redis.hashes.get(f"node:{run_id}:a", {}).get("status") == "trouble", 10)
    assert "cut off at the token limit" in fake_redis.hashes[f"node:{run_id}:a"]["trouble_reason"]
    assert demo.calls() == [] and len(fake_agent_client.calls) == 1
    # Its servers aren't kept running while it waits.
    assert all_stopped(demo.pids())


def test_an_agent_without_servers_makes_one_call_with_no_tools(fake_redis, fake_agent_client, project_root) -> None:
    _, agents = run_inline(blueprint([agent("a", parent_id=None)]), fake_redis, fake_agent_client, project_root)

    (call,) = fake_agent_client.calls
    assert "tools" not in call and "tool_choice" not in call and TOOLS_PROMPT not in call["system"]
    assert "MCP" not in call["messages"][0]["content"]
    assert agents["a"].tool_calls == []


# --- credentials ----------------------------------------------------------------


def test_a_configured_secret_in_a_result_never_reaches_claude_the_store_or_files(
    fake_redis, fake_agent_client, project_root, demo
) -> None:
    scripted(fake_agent_client, "a", [use("token", {}), "Done."])

    run_id, agents = run_inline(blueprint([tool_agent(parent_id=None)]), fake_redis, fake_agent_client, project_root)

    (result,) = results_of(fake_agent_client.calls[1])
    assert result["content"].startswith("token is [hidden] and ghp_")
    assert SENTINEL not in repr(fake_agent_client.calls)
    assert SENTINEL not in repr(fake_redis.hashes)
    (call,) = agents["a"].tool_calls
    assert "[hidden]" in call.result_summary
    folder = project_root / save_run(fake_redis, run_id, project_root)
    saved = "".join(p.read_text() for p in folder.rglob("*") if p.is_file())
    assert SENTINEL not in saved
    # A token-shaped value it wasn't configured with is caught on saving.
    assert "ghp_" + "A" * 36 not in saved and "looks like a GitHub token" in saved
    data = json.loads((folder / "run.json").read_text())
    assert data["version"] == 6 and data["agents"][0]["tool_calls"][0]["tool"] == "token"
    assert "## Tool calls" in (folder / "agents" / "a.md").read_text()


def test_a_server_that_exits_mid_run_fails_later_calls_at_once(fake_redis, fake_agent_client, project_root, demo) -> None:
    crash = ToolReply([("toolu_1", "demo__crash", {})])
    scripted(fake_agent_client, "a", [crash, use("search_issues", {"query": "x"}, "toolu_2"), "Went on."])

    _, agents = run_inline(blueprint([tool_agent(parent_id=None)]), fake_redis, fake_agent_client, project_root)

    (first,) = results_of(fake_agent_client.calls[1])
    (second,) = results_of(fake_agent_client.calls[2])
    assert first["is_error"] and "demo stopped" in first["content"]
    assert second["is_error"] and second["content"].startswith("The demo server isn't running")
    a = agents["a"]
    assert a.server_problems == ["demo stopped: the connection to it closed"]
    assert [c.outcome for c in a.tool_calls] == ["error", "error"]
    assert demo.calls() == ["crash "] and a.status == "completed"
