"""Story 4.5: a custom server goes through exactly the same Pre-Flight
approval as any other MCP server. Every row kind -- your server, a server
found online, an official one from the built-in list, and a custom one
built with FastMCP -- has its own source label, and runs through one
parametrized approve/reject path: the same validation, the same removal of
a rejected node, the same refusal of a policy-blocked one, the same
handling of saved grants. The only allowed difference is the default tick
(official starts ticked, custom never). Example domains only; nothing is
started and no network is used."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from brain.meta_planner.models import DagBlueprint, Node
from brain.meta_planner.preflight import (
    PreflightDecision,
    PreflightValidationError,
    apply_decisions,
    build_checklist,
)
from brain.settings_router.grants import add_grant
from dynamic_tools.custom import build
from dynamic_tools.custom.spec import CustomSpec
from dynamic_tools.models import ConfiguredServer, ServerSummary, ServerTool
from tests.brain.meta_planner.test_preflight import MODEL, _agent, _blueprint, _items
from tests.brain.meta_planner.test_recommend import listed, official
from tests.dynamic_tools.test_custom_spec import good

PLAN = "0123456789abcdef"
KINDS = ("existing", "found", "official", "custom")

LABELS = {
    "existing": ("existing: your server", None),
    "found": ("existing: found online, not installed", None),
    "official": ("official: Example's own server", None),
    "custom": ("custom: built with FastMCP", "calls api.evernote.com"),
}
# The only difference allowed: the default tick.
DEFAULT_TICK = {"existing": True, "found": False, "official": True, "custom": False}


def server_of(kind: str) -> ServerSummary:
    if kind == "existing":
        return ServerSummary(
            name="github", scope="local", tools=[ServerTool(name="search_issues", description="Search.")]
        )
    if kind == "found":
        # A company's own server found in the registry, not on the list.
        return official(recommended=True)
    if kind == "official":
        return listed(recommended=True)
    request = build.CustomRequest("evernote", "Evernote", "notes", reason="Evernote has no official MCP server.")
    return build.summary_of(request, CustomSpec.model_validate(good()), PLAN, "custom-evernote")


def known_servers(kind: str) -> list[ConfiguredServer]:
    if kind != "existing":
        return []
    return [ConfiguredServer(name="github", scope="local", transport="local", status="available")]


def plan_with(kind: str, project_root: Path) -> DagBlueprint:
    server = server_of(kind)
    nodes = [
        Node(node_id="srv", topic="notes", source="mcp", source_ref=server.name, required=True, reason="Needed.", mcp_server=server),
        Node(node_id="ctx", topic="the task", source="claude_context", required=True),
    ]
    return _blueprint([_agent("main", nodes)], project_root)


def checklist_item(kind: str, project_root: Path):
    bp = plan_with(kind, project_root)
    checklist = build_checklist(bp, project_root / ".claude", known_servers(kind))
    (item,) = _items(checklist, "main")
    return bp, item


def decide(bp: DagBlueprint, project_root: Path, approved: bool) -> DagBlueprint:
    return apply_decisions(
        bp, [PreflightDecision(agent_id="main", node_id="srv", approved=approved)], project_root, model=MODEL
    )


def deny(name: str) -> None:
    import brain.claude_model as claude_model

    (claude_model.default_managed_dir() / "managed-settings.json").write_text(
        json.dumps({"deniedMcpServers": [{"serverName": name}]})
    )


# --- labels ------------------------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_every_row_kind_has_its_own_source_label(kind: str, project_root: Path) -> None:
    _, item = checklist_item(kind, project_root)

    assert (item.source_label, item.source_detail) == LABELS[kind]
    assert item.kind == "mcp" and item.target == server_of(kind).name


def test_all_four_kinds_side_by_side_in_one_plan(project_root: Path) -> None:
    nodes = [
        Node(node_id=kind, topic=kind, source="mcp", source_ref=server_of(kind).name, required=True, mcp_server=server_of(kind))
        for kind in KINDS
    ]
    bp = _blueprint([_agent("main", nodes)], project_root)

    items = _items(build_checklist(bp, project_root / ".claude", known_servers("existing")), "main")

    assert {i.node_id: i.source_label for i in items} == {kind: LABELS[kind][0] for kind in KINDS}
    assert {i.node_id: i.pre_approved for i in items} == DEFAULT_TICK
    # Each is its own item: one decision each.
    assert len({(i.agent_id, i.node_id) for i in items}) == 4


def test_the_official_line_and_custom_detail_are_kept(project_root: Path) -> None:
    _, official_item = checklist_item("official", project_root)
    _, custom_item = checklist_item("custom", project_root)

    assert official_item.official_line == "official · Example's server at mcp.example.com"
    assert custom_item.source_detail == "calls api.evernote.com" and custom_item.key_note


# --- one approve/reject path -------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_the_default_tick_is_the_only_difference(kind: str, project_root: Path) -> None:
    _, item = checklist_item(kind, project_root)

    assert item.pre_approved is DEFAULT_TICK[kind]
    assert item.blocked_by_policy is False


@pytest.mark.parametrize("kind", KINDS)
def test_approving_keeps_its_node_and_server(kind: str, project_root: Path) -> None:
    bp, _ = checklist_item(kind, project_root)

    approved = decide(bp, project_root, True)

    (srv,) = [n for n in approved.agents[0].nodes if n.node_id == "srv"]
    assert srv.required and srv.mcp_server is not None
    assert (srv.mcp_server.name, srv.mcp_server.origin) == (server_of(kind).name, server_of(kind).origin)


@pytest.mark.parametrize("kind", KINDS)
def test_rejecting_removes_its_node_so_the_run_never_gets_it(kind: str, project_root: Path) -> None:
    bp, _ = checklist_item(kind, project_root)

    rejected = decide(bp, project_root, False)

    assert [n.node_id for n in rejected.agents[0].nodes] == ["ctx"]
    assert all(n.mcp_server is None for a in rejected.agents for n in a.nodes)


@pytest.mark.parametrize("kind", KINDS)
def test_a_missing_or_doubled_decision_is_refused_the_same(kind: str, project_root: Path) -> None:
    bp, _ = checklist_item(kind, project_root)

    with pytest.raises(PreflightValidationError, match="has no decision"):
        apply_decisions(bp, [], project_root, model=MODEL)
    twice = [PreflightDecision(agent_id="main", node_id="srv", approved=True)] * 2
    with pytest.raises(PreflightValidationError, match="More than one decision"):
        apply_decisions(bp, twice, project_root, model=MODEL)
    with pytest.raises(PreflightValidationError, match="no checklist item"):
        apply_decisions(bp, [PreflightDecision(agent_id="main", node_id="ctx", approved=True)], project_root, model=MODEL)


@pytest.mark.parametrize("kind", ["found", "official", "custom"])
def test_a_policy_blocked_server_is_never_ticked(kind: str, project_root: Path) -> None:
    deny(server_of(kind).name)

    _, item = checklist_item(kind, project_root)

    assert item.blocked_by_policy is True and item.pre_approved is False


def test_your_server_blocked_by_policy_is_never_ticked_either(project_root: Path) -> None:
    bp = plan_with("existing", project_root)
    blocked = [ConfiguredServer(name="github", scope="local", transport="local", status="blocked")]

    (item,) = _items(build_checklist(bp, project_root / ".claude", blocked), "main")

    assert item.pre_approved is False and item.status == "no_longer_approved"


@pytest.mark.parametrize("kind", ["found", "official", "custom"])
def test_a_saved_grant_by_name_never_pre_approves_a_server_the_app_brought(kind: str, project_root: Path) -> None:
    claude_dir = project_root / ".claude"
    claude_dir.mkdir(exist_ok=True)
    add_grant(claude_dir, "mcp", server_of(kind).name)

    _, item = checklist_item(kind, project_root)

    assert item.saved_grant is False and item.pre_approved is DEFAULT_TICK[kind]


# --- review: labels of older or thinner records ----------------------------------------


def _one_item(server: ServerSummary, project_root: Path):
    node = Node(node_id="srv", topic="notes", source="mcp", source_ref=server.name, required=True, mcp_server=server)
    (item,) = _items(build_checklist(_blueprint([_agent("main", [node])], project_root), project_root / ".claude", []), "main")
    return item


def test_an_old_plans_community_server_is_found_online_and_not_offered(project_root: Path) -> None:
    community = official(official=None, publisher="someone")

    item = _one_item(community, project_root)

    assert item.source_label == "existing: found online, not installed"
    assert item.not_offered is True and item.pre_approved is False


def test_a_list_server_with_no_title_is_named_by_its_domain(project_root: Path) -> None:
    item = _one_item(official(listed=True, auth="none", recommended=True), project_root)

    assert item.source_label == "official: example.com's own server"


def test_an_old_plans_mcp_row_with_no_record_is_one_of_yours(project_root: Path) -> None:
    node = Node(node_id="srv", topic="github", source="mcp", source_ref="github", required=True)
    (item,) = _items(build_checklist(_blueprint([_agent("main", [node])], project_root), project_root / ".claude", []), "main")

    assert (item.source_label, item.configured_server) == ("existing: your server", False)
