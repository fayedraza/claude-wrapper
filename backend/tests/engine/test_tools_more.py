"""Story 4.1b review: prompt caching and its tokens, the call's overall
limit, a conversation that grows too long, thinking retries, the limit
note, names in the prompt, records over Stop, resume and saving."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver

from brain.claude_model import ResolvedModel
from brain.meta_planner.preflight import PreflightDecision, build_checklist
from dynamic_tools import discovery
from engine import agent_call
from engine.agent_call import _usage_of
from engine.mirror import Mirror
from engine.plan_store import load_plan, load_resume_note, save_plan
from engine.resume import agents_to_run, plan_resume
from engine.runs import get_run, launch_in_thread, start_run
from engine.saved_runs import import_if_missing, preview_save, save_run
from engine.stop import answer_agent, stop_agent
from tests.conftest import FakeRedis

from .conftest import ToolReply, agent, agent_client_factory, blueprint, wait_until
from .test_tools import approve_all, run_inline, use
from .tool_servers import DemoServer, scripted, tool_agent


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


def launch(fake_redis, fake, project_root: Path, *agents) -> str:
    bp = blueprint(list(agents))
    return start_run(
        save_plan(fake_redis, bp),
        approve_all(bp, project_root),
        redis_client=fake_redis,
        project_root=project_root,
        model=ResolvedModel("m", "test"),
        make_client=agent_client_factory(fake),
        checkpointer=InMemorySaver(),
        launch=launch_in_thread,
    )


def node_of(fake_redis, run_id: str, agent_id: str = "a") -> dict:
    return fake_redis.hashes.get(f"node:{run_id}:{agent_id}", {})


def bad_request(message: str) -> anthropic.BadRequestError:
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return anthropic.BadRequestError(message, response=httpx.Response(400, request=request), body=None)


# --- caching ------------------------------------------------------------------


def test_every_request_asks_for_automatic_caching(fake_redis, fake_agent_client, project_root, demo) -> None:
    scripted(fake_agent_client, "a", [use("search_issues", {"query": "x"}), "Done."])

    run_inline(blueprint([tool_agent(parent_id=None), agent("b")]), fake_redis, fake_agent_client, project_root)

    assert [c["cache_control"] for c in fake_agent_client.calls] == [{"type": "ephemeral"}] * 3


def test_cache_reads_and_writes_count_as_input() -> None:
    usage = SimpleNamespace(input_tokens=10, cache_read_input_tokens=1000, cache_creation_input_tokens=200, output_tokens=5)
    assert _usage_of(SimpleNamespace(usage=usage)) == (1210, 5)
    assert _usage_of(SimpleNamespace(usage=SimpleNamespace(input_tokens=3, output_tokens=1))) == (3, 1)


# --- limits and failures ----------------------------------------------------------


def test_a_call_past_its_overall_limit_is_trouble_and_stops_its_servers(
    fake_redis, fake_agent_client, project_root, demo, monkeypatch
) -> None:
    monkeypatch.setattr(agent_call, "CALL_LIMIT_SECONDS", 2.0)
    scripted(fake_agent_client, "a", [use("slow", {"seconds": 30})])

    run_id = launch(fake_redis, fake_agent_client, project_root, tool_agent(parent_id=None))
    wait_until(lambda: node_of(fake_redis, run_id).get("status") == "trouble", 20)

    assert node_of(fake_redis, run_id)["trouble_reason"] == "Took longer than 0 minutes."
    from .tool_servers import all_stopped

    assert all_stopped(demo.pids())
    (call,) = json.loads(node_of(fake_redis, run_id)["tool_calls"])
    assert (call["outcome"], call["result_summary"]) == ("cancelled", "Stopped while it ran; it may have run.")


def test_the_limit_message_names_an_hour() -> None:
    assert agent_call.CALL_LIMIT_SECONDS == 3600


def test_a_conversation_too_long_for_the_model_is_trouble(fake_redis, fake_agent_client, project_root, demo) -> None:
    def too_long(_kwargs):
        raise bad_request("prompt is too long: 250000 tokens > 200000 maximum")

    scripted(fake_agent_client, "a", [use("search_issues", {"query": "x"}), too_long])

    run_id = launch(fake_redis, fake_agent_client, project_root, tool_agent(parent_id=None))
    wait_until(lambda: node_of(fake_redis, run_id).get("status") == "trouble", 15)

    assert node_of(fake_redis, run_id)["trouble_reason"] == (
        "The conversation grew too long for the model after 1 tool call."
    )


def test_thinking_is_never_dropped_after_a_tool_round(fake_redis, fake_agent_client, project_root, demo) -> None:
    def refuse_thinking(_kwargs):
        raise bad_request("thinking.type: adaptive thinking is not supported on this model")

    scripted(fake_agent_client, "a", [use("search_issues", {"query": "x"}), refuse_thinking, "never"])

    _, agents = run_inline(blueprint([tool_agent(parent_id=None)]), fake_redis, fake_agent_client, project_root)

    # (The fake records a refused request again when its stream is read.)
    assert all("thinking" in c for c in fake_agent_client.calls)
    assert agents["a"].status == "failed"


def test_thinking_is_dropped_when_refused_on_the_first_round(fake_redis, fake_agent_client, project_root) -> None:
    scripted(fake_agent_client, "a", [lambda _kw: (_ for _ in ()).throw(bad_request("thinking is not supported")), "ok"])

    _, agents = run_inline(blueprint([agent("a", parent_id=None)]), fake_redis, fake_agent_client, project_root)

    calls = fake_agent_client.calls
    assert "thinking" in calls[0] and "thinking" not in calls[-1]
    assert (agents["a"].status, agents["a"].thinking_available) == ("completed", False)


def test_an_agent_at_its_limit_is_told_after_an_answer(fake_redis, fake_agent_client, project_root, demo) -> None:
    many = ToolReply([(f"toolu_{i}", "demo__search_issues", {"query": str(i)}) for i in range(50)])
    scripted(fake_agent_client, "a", [many, "@@question: which?\n", "Done."])

    run_id = launch(fake_redis, fake_agent_client, project_root, tool_agent(parent_id=None))
    wait_until(lambda: node_of(fake_redis, run_id).get("status") == "waiting_input", 30)
    answer_agent(fake_redis, run_id, "a", "the first")
    wait_until(lambda: node_of(fake_redis, run_id).get("status") == "completed", 30)

    third = fake_agent_client.calls[2]
    assert third["tool_choice"] == {"type": "none"}
    last = third["messages"][-1]["content"]
    text = last if isinstance(last, str) else last[-1]["text"]
    assert text.endswith("Tool call limit reached; finish without tools.")


def test_a_server_name_is_sanitised_in_the_prompt_as_in_tool_names(
    fake_redis, fake_agent_client, project_root, demo
) -> None:
    demo.configure(project_root, name="my.demo server")

    run_inline(
        blueprint([tool_agent(server="my.demo server", parent_id=None)]), fake_redis, fake_agent_client, project_root
    )

    (call,) = fake_agent_client.calls
    assert call["tools"][0]["name"] == "my_demo_server__search_issues"
    assert "- my.demo server: use its tools, whose names start with `my_demo_server__`" in call["messages"][0]["content"]


# --- records -----------------------------------------------------------------------


def test_calls_show_while_it_runs_and_survive_a_stop_in_a_later_round(
    fake_redis, fake_agent_client, project_root, demo
) -> None:
    scripted(fake_agent_client, "a", [use("create_issue", {"title": "t"}), use("slow", {"seconds": 60}, "toolu_2")])

    run_id = launch(fake_redis, fake_agent_client, project_root, tool_agent(parent_id=None))
    wait_until(lambda: "slow 60.0" in demo.calls(), 15)
    live = get_run(fake_redis, run_id).agents[0]
    assert live.status == "executing"
    assert [(c.tool, c.outcome, c.can_make_changes) for c in live.tool_calls] == [("create_issue", "ok", True)]

    stop_agent(fake_redis, run_id, "a")
    wait_until(lambda: get_run(fake_redis, run_id).finished_at is not None, 15)
    wait_until(lambda: len(get_run(fake_redis, run_id).agents[0].tool_calls) == 2, 10)

    a = get_run(fake_redis, run_id).agents[0]
    assert a.status == "cancelled"
    assert [(c.tool, c.outcome) for c in a.tool_calls] == [("create_issue", "ok"), ("slow", "cancelled")]


def test_a_kept_agents_tool_calls_carry_into_the_resumed_run(fake_redis, fake_agent_client, project_root, demo) -> None:
    scripted(fake_agent_client, "a", [use("search_issues", {"query": "x"}), "a done"])
    fake_agent_client.behaviors["b"] = lambda _kw: (_ for _ in ()).throw(RuntimeError("b broke"))
    run_id, agents = run_inline(
        blueprint([tool_agent(parent_id=None), agent("b", depends_on=["a"])]), fake_redis, fake_agent_client, project_root
    )
    assert agents["b"].status == "failed"
    fake_agent_client.behaviors.pop("b")

    plan = plan_resume(fake_redis, run_id, set(), project_root, "m")
    to_run = agents_to_run(load_plan(fake_redis, plan.plan_id), load_resume_note(fake_redis, plan.plan_id))
    decisions = [
        PreflightDecision(agent_id=i.agent_id, node_id=i.node_id, approved=True)
        for g in build_checklist(to_run, project_root / ".claude", servers=[]).agents
        for i in g.items
    ]
    new_id = start_run(
        plan.plan_id,
        decisions,
        redis_client=fake_redis,
        project_root=project_root,
        model=ResolvedModel("m", "test"),
        make_client=agent_client_factory(fake_agent_client),
        checkpointer=InMemorySaver(),
        launch=lambda task: task(),
    )

    kept = {a.agent_id: a for a in get_run(fake_redis, new_id).agents}["a"]
    assert kept.kept_from == run_id
    assert kept.tool_calls == agents["a"].tool_calls and len(kept.tool_calls) == 1


def test_a_saved_run_with_tool_calls_reads_back_equal_elsewhere(
    fake_redis, fake_agent_client, project_root, demo, tmp_path
) -> None:
    demo.configure(project_root, name="broken", command="/nonexistent/x")
    from dynamic_tools.models import ServerSummary, ServerTool

    from .conftest import node

    both = tool_agent(parent_id=None)
    both.nodes.append(
        node("b2", source="mcp", source_ref="broken", mcp_server=ServerSummary(name="broken", scope="local", tools=[ServerTool(name="x")]))
    )
    steps = [ToolReply([("1", "demo__search_issues", {"query": "x"}), ("2", "demo__nope", {})]), "Done."]
    scripted(fake_agent_client, "a", steps)
    run_id, agents = run_inline(blueprint([both]), fake_redis, fake_agent_client, project_root)
    original = agents["a"]
    assert sorted(c.outcome for c in original.tool_calls) == ["ok", "refused"]
    assert original.server_problems == ["Couldn't start broken: its command wasn't found"]

    assert preview_save(fake_redis, run_id, project_root).notes == [
        "Includes summaries of tool calls to outside services."
    ]
    folder = project_root / save_run(fake_redis, run_id, project_root)
    text = (folder / "agents" / "a.md").read_text()
    assert "## MCP server problems\n\n- Couldn't start broken: its command wasn't found" in text
    assert "## Tool calls\n\n" in text and "demo/search\\_issues, can make changes: ok" in text
    assert "## Tool calls refused (not run)\n\n" in text and "nope: refused" in text

    elsewhere = FakeRedis()
    import_if_missing(elsewhere, run_id, project_root)
    opened = Mirror(elsewhere).read_run(run_id).agents[0]
    assert opened.tool_calls == original.tool_calls
    assert opened.server_problems == original.server_problems
