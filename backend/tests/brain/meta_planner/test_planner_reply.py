"""The planner's structured-output schema holds only what Claude writes."""

import json

from brain.meta_planner.models import (
    PlannerOutput,
    PlannerReply,
    planner_output_from_reply,
)

SERVER_FILLED = {
    "mcp_server", "status", "telemetry", "live_stream", "checkpoint_ref",
    "flight_path", "estimated_tokens", "estimated_duration_seconds", "estimated_cost_usd",
    "aggregate_estimated_tokens", "aggregate_estimated_duration_seconds", "aggregate_estimated_cost_usd",
}


def _properties(schema: dict) -> set[str]:
    found: set[str] = set(schema.get("properties", {}))
    for definition in schema.get("$defs", {}).values():
        found |= set(definition.get("properties", {}))
    return found


def test_the_reply_schema_leaves_out_every_server_filled_field() -> None:
    schema = PlannerReply.model_json_schema()
    assert not (_properties(schema) & SERVER_FILLED)
    assert not {"ServerSummary", "ServerTool"} & set(schema.get("$defs", {}))


def test_the_reply_schema_stays_small() -> None:
    # The full model was rejected by the API as too large a grammar once MCP
    # fields were added; the reply stays well under the old full size.
    assert len(json.dumps(PlannerReply.model_json_schema())) < len(json.dumps(PlannerOutput.model_json_schema()))
    assert len(json.dumps(PlannerReply.model_json_schema())) < 6000


def test_field_descriptions_carry_over() -> None:
    reply = PlannerReply.model_json_schema()["$defs"]["PlannerReplyNode"]["properties"]
    full = PlannerOutput.model_json_schema()["$defs"]["Node"]["properties"]
    assert reply["source"].get("description") == full["source"].get("description")


def test_a_reply_becomes_the_full_plan() -> None:
    reply = PlannerReply.model_validate({
        "intent": "x",
        "agents": [{
            "node_id": "main", "parent_id": None, "responsibility": "do it", "task_type": "plan",
            "depends_on": [],
            "nodes": [{"node_id": "n1", "topic": "t", "source": "claude_context", "source_ref": None,
                       "neighbors": [], "required": True}],
        }],
    })
    plan = planner_output_from_reply(reply)
    assert isinstance(plan, PlannerOutput)
    assert plan.agents[0].nodes[0].mcp_server is None and plan.agents[0].estimated_tokens == 0
