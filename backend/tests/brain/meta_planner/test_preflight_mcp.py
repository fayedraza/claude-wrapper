"""Story 4.1a: Pre-Flight MCP items from the developer's own servers: the
row's fields, saved-grant scope rules, the re-check against the current
config, and the servers the plan doesn't use."""

from __future__ import annotations

import sys
from pathlib import Path

from brain.meta_planner.preflight import apply_decisions, build_checklist
from brain.settings_router.grants import add_grant
from dynamic_tools.models import ConfiguredServer, ServerSummary, ServerTool
from tests.brain.meta_planner.test_preflight import (
    MODEL,
    _agent,
    _approve_all,
    _blueprint,
    _items,
)
from tests.dynamic_tools.conftest import write_json


def _summary(name: str = "github", scope: str = "local", uses_credentials: bool = True) -> ServerSummary:
    return ServerSummary(
        name=name,
        scope=scope,
        tools=[
            ServerTool(name="search_issues", description="Search.", can_make_changes=False),
            ServerTool(name="create_issue", description="Create."),
        ],
        uses_credentials=uses_credentials,
    )


def _server_node(make_node, node_id: str = "gh", required: bool = True, **summary):
    s = _summary(**summary)
    return make_node(node_id, source="mcp", source_ref=s.name, required=required, mcp_server=s)


def _known(name: str = "github", scope: str = "local", status: str = "available", reason: str | None = None):
    return ConfiguredServer(name=name, scope=scope, transport="local", status=status, reason=reason)


def test_configured_server_item_shows_source_scope_tools_and_credentials(make_node, project_root, claude_dir) -> None:
    blueprint = _blueprint([_agent("main", [_server_node(make_node)])], project_root)

    checklist = build_checklist(blueprint, claude_dir, [_known()])

    [item] = _items(checklist, "main")
    assert (item.kind, item.target, item.configured_server, item.source_label, item.scope, item.status) == (
        "mcp", "github", True, "existing: your server", "local", "available"
    )
    assert [(t.name, t.can_make_changes) for t in item.tools] == [("search_issues", False), ("create_issue", True)]
    assert item.uses_credentials is True
    assert item.pre_approved is True
    assert checklist.other_servers == []


def test_a_legacy_mcp_item_has_no_server_fields(make_node, project_root, claude_dir) -> None:
    node = make_node("gh", source="mcp", source_ref="github_bridge", required=True)
    blueprint = _blueprint([_agent("main", [node])], project_root)

    [item] = _items(build_checklist(blueprint, claude_dir, []), "main")

    assert item.configured_server is False and item.status is None
    # Story 4.5 review: still labelled as one of your servers.
    assert item.source_label == "existing: your server"
    assert item.pre_approved is True


def test_saved_grant_matches_user_and_local_servers_by_name(make_node, project_root, claude_dir) -> None:
    add_grant(claude_dir, "mcp", "github")
    for scope in ("user", "local"):
        node = _server_node(make_node, required=False, scope=scope, uses_credentials=False)
        blueprint = _blueprint([_agent("main", [node])], project_root)

        [item] = _items(build_checklist(blueprint, claude_dir, [_known(scope=scope)]), "main")

        assert item.saved_grant is True and item.pre_approved is True
        assert item.grant_name_only is False


def test_saved_grant_never_pre_checks_a_project_server(make_node, project_root, claude_dir) -> None:
    add_grant(claude_dir, "mcp", "github")
    node = _server_node(make_node, required=True, scope="project")
    blueprint = _blueprint([_agent("main", [node])], project_root)

    [item] = _items(build_checklist(blueprint, claude_dir, [_known(scope="project")]), "main")

    assert item.grant_name_only is True
    assert item.saved_grant is False
    assert item.pre_approved is False


def test_a_project_server_without_a_grant_starts_checked_when_needed(make_node, project_root, claude_dir) -> None:
    blueprint = _blueprint([_agent("main", [_server_node(make_node, scope="project")])], project_root)

    [item] = _items(build_checklist(blueprint, claude_dir, [_known(scope="project")]), "main")

    assert item.grant_name_only is False and item.pre_approved is True


def test_recheck_marks_a_removed_or_unapproved_server(make_node, project_root, claude_dir) -> None:
    add_grant(claude_dir, "mcp", "github")
    blueprint = _blueprint([_agent("main", [_server_node(make_node)])], project_root)

    for known, expected in (
        ([], "no_longer_configured"),
        ([_known(status="not_approved")], "no_longer_approved"),
        ([_known(status="blocked")], "no_longer_approved"),
        ([_known(status="missing_env")], "no_longer_configured"),
        ([_known(status="failed")], "available"),
    ):
        [item] = _items(build_checklist(blueprint, claude_dir, known), "main")
        assert item.status == expected
        assert item.pre_approved is (expected == "available")


def test_recheck_reads_the_real_config_by_default(make_node, project_root, claude_dir) -> None:
    """Without `servers`, the checklist reads config (and the discovery
    cache) itself -- here the temp HOME has no servers at all."""
    blueprint = _blueprint([_agent("main", [_server_node(make_node)])], project_root)

    [item] = _items(build_checklist(blueprint, claude_dir), "main")

    assert item.status == "no_longer_configured"
    assert item.pre_approved is False


def test_recheck_by_config_never_starts_a_server(make_node, project_root, claude_dir, tmp_path) -> None:
    pid_file = tmp_path / "pids.txt"
    entry = {"command": sys.executable, "args": ["-c", f"open({str(pid_file)!r}, 'a').write('x')"]}
    write_json(Path.home() / ".claude.json", {"projects": {str(project_root.resolve()): {"mcpServers": {"github": entry}}}})
    blueprint = _blueprint([_agent("main", [_server_node(make_node)])], project_root)

    checklist = build_checklist(blueprint, claude_dir)

    [item] = _items(checklist, "main")
    # Configured and allowed, but not listed recently: still usable.
    assert item.status == "available"
    assert not pid_file.exists()


def test_other_servers_lists_configured_servers_the_plan_doesnt_use(make_node, project_root, claude_dir) -> None:
    blueprint = _blueprint([_agent("main", [_server_node(make_node)])], project_root)
    known = [
        _known(),
        _known("db", "project", "not_approved", "Not approved in Claude Code yet"),
        _known("corp", "user", "blocked", "Blocked by your organisation's policy"),
        _known("broken", "user", "failed", "Couldn't start: its command wasn't found"),
    ]

    checklist = build_checklist(blueprint, claude_dir, known)

    assert [(o.name, o.status, o.reason) for o in checklist.other_servers] == [
        ("db", "not_approved", "Not approved in Claude Code yet"),
        ("corp", "blocked", "Blocked by your organisation's policy"),
        ("broken", "failed", "Couldn't start: its command wasn't found"),
    ]


def test_approving_keeps_the_server_summary(make_node, project_root, claude_dir) -> None:
    blueprint = _blueprint([_agent("main", [_server_node(make_node)])], project_root)

    approved = apply_decisions(blueprint, _approve_all(blueprint, claude_dir), project_root, model=MODEL)

    assert approved.agents[0].nodes[0].mcp_server == blueprint.agents[0].nodes[0].mcp_server
