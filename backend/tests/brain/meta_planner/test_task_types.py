"""Story 3.3: every planned agent has a task type, and the planner is told
that results are passed on only through dependencies."""

from __future__ import annotations

import pytest
from anthropic import transform_schema
from pydantic import ValidationError

from brain.meta_planner.decompose import (
    SYSTEM_PROMPT,
    MetaPlannerLLMError,
    decompose_task,
)
from brain.meta_planner.models import (
    AgentSpec,
    DagBlueprint,
    PlannerOutput,
    PlannerReply,
)


def _plan(**fields) -> dict:
    return {
        "intent": "x",
        "agents": [{"node_id": "main", "parent_id": None, "responsibility": "r", **fields}],
    }


def test_the_planner_must_give_a_known_type() -> None:
    assert PlannerOutput.model_validate(_plan(task_type="plan")).agents[0].task_type == "plan"
    for bad in ({}, {"task_type": None}, {"task_type": "cook"}):
        with pytest.raises(ValidationError):
            PlannerOutput.model_validate(_plan(**bad))


def test_the_schema_sent_to_claude_requires_the_type() -> None:
    agent = transform_schema(PlannerOutput)["$defs"]["PlannedAgent"]

    assert "task_type" in agent["required"]
    assert agent["properties"]["task_type"]["enum"] == [
        "coordinate", "research", "plan", "build", "test", "review", "document",
    ]


def test_older_plans_without_a_type_still_load() -> None:
    assert DagBlueprint.model_validate(_plan()).agents[0].task_type is None


def test_the_type_is_kept_in_the_plan(project_root, make_fake_client) -> None:
    output = PlannerOutput.model_validate(_plan(task_type="coordinate"))
    client = make_fake_client(output=output)

    plan = decompose_task("x", project_root, client, model="m")

    assert plan.agents[0].task_type == "coordinate"
    assert client.messages.calls[0]["output_format"] is PlannerReply


def test_a_plan_in_the_wrong_form_is_a_planner_error(project_root, make_fake_client) -> None:
    with pytest.raises(ValidationError) as caught:
        PlannerOutput.model_validate(_plan(task_type="cook"))

    with pytest.raises(MetaPlannerLLMError, match="unexpected form"):
        decompose_task("x", project_root, make_fake_client(error=caught.value), model="m")


def test_the_planner_leaves_an_open_choice_to_the_developer() -> None:
    prompt = " ".join(SYSTEM_PROMPT.split())

    assert "never make an agent responsible for deciding it" in prompt
    assert "Word the responsibility so the agent asks the developer" in prompt


def test_the_planner_is_told_how_results_are_passed_on() -> None:
    prompt = " ".join(SYSTEM_PROMPT.split())

    assert "depends_on is the only way results are passed on" in prompt
    assert 'A "test" or "review" agent must depend on every agent whose work it tests or reviews' in prompt
    assert AgentSpec.model_fields["depends_on"].description.startswith("node_ids of other agents")


def test_the_schema_says_mcp_nodes_name_a_listed_server() -> None:
    """Story 4.1a: the Node schema is sent to Claude, so it must say mcp
    nodes name a listed server, and that the server summary is ours."""
    node = transform_schema(PlannerOutput)["$defs"]["Node"]["properties"]

    assert "Your MCP servers" in node["source"]["description"]
    assert "LLM-proposed" not in node["source"]["description"]
    assert node["mcp_server"]["description"].startswith("Server-filled")
