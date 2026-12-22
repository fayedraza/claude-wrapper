"""Pre-Flight checklist (Story 3.1a): per-agent file/MCP access items derived
from a `DagBlueprint`, and the approved plan produced from the user's
per-item decisions.

Pure and read-only. Nothing here starts a run, calls Claude, writes a
checkpoint, or writes a `.claude/` grant -- saved grants are only *read* to
pre-check matching items, and decisions apply to this run only.

Items come from required and optional (non-required) nodes alike
(human decision after manual testing, see the 3.1a spec's change log):
- file: a `codebase_file` node, or a `local_docs` node with a `source_ref`.
- mcp: an `mcp` node, labelled by its `source_ref` or else its `topic`
  (or "unnamed MCP server" when both are blank).
- `claude_context` nodes are never items.

Initial checked state ("checked if it's being used"): a required item
starts checked unless it is sensitive, outside the project, or an unnamed
MCP server; an optional item starts unchecked. A matching saved grant also
pre-checks an item (never an unnamed MCP server). Approving an optional
item gives it to the agent: its node becomes required.

An item's identity is `(agent node_id, node node_id)`: node ids are only
unique within one agent. Files are read-only. Story 4.1a: an MCP item from
the developer's own configuration also carries its server's scope and tools
(flagged when they can make changes); an agent calls the approved
server's tools during the run (Story 4.1b).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from brain.settings_router.grants import list_grants
from dynamic_tools.discovery import known_servers
from dynamic_tools.models import ConfiguredServer, ServerScope, ServerStatus, ServerTool

from .estimate import estimate_plan
from .models import AgentSpec, DagBlueprint, Node
from .secret_files import is_secret_path

PreflightItemKind = Literal["file", "mcp"]

UNNAMED_MCP_LABEL = "unnamed MCP server"
# Story 4.1a: the source of an MCP item the plan took from the developer's
# own configuration.
EXISTING_SERVER_LABEL = "existing: your server"
# A saved MCP grant pre-approves a server by name only from these scopes:
# a project's `.mcp.json` could reuse the name of a server you trust.
GRANT_SCOPES = frozenset({"user", "local"})

# Story 4.1a: a planned server, re-checked against the config (read only)
# when the checklist is built.
PlannedServerStatus = Literal["available", "no_longer_configured", "no_longer_approved"]
_NO_LONGER_APPROVED = {"not_approved", "blocked"}
_NO_LONGER_USABLE = {"missing_env", "invalid_config", "unsupported"}


class PreflightItem(BaseModel):
    agent_id: str
    node_id: str
    kind: PreflightItemKind
    target: str
    # True for a secret-looking file, or any file outside the project root.
    sensitive: bool
    # The file resolves outside the project root (absolute path or `..`).
    outside_project: bool = False
    # An MCP item with no source_ref or topic; `target` is a placeholder.
    unnamed: bool = False
    # The plan marked this node as needed; False means optional.
    required: bool = True
    # A saved Permission Manager grant of the same kind matches.
    saved_grant: bool = False
    # The initial checked state shown in the checklist.
    pre_approved: bool
    # Story 4.1a, MCP items from a configured server only (None for files
    # and for plans made before it): where the server comes from, its
    # Claude Code scope, its status and its tools. Never its configuration.
    # `configured_server` is the explicit marker the UI keys off.
    configured_server: bool = False
    source_label: str | None = None
    scope: ServerScope | None = None
    status: PlannedServerStatus | None = None
    tools: list[ServerTool] = []
    # The server had more tools than were listed.
    tools_truncated: bool = False
    # The server's configuration has `env` or `headers`.
    uses_credentials: bool = False
    # A saved grant has this server's name, but the server comes from the
    # project's `.mcp.json`, so the grant doesn't apply.
    grant_name_only: bool = False


class PreflightAgentGroup(BaseModel):
    agent_id: str
    items: list[PreflightItem]


class OtherServer(BaseModel):
    """Story 4.1a: a configured MCP server the plan doesn't use, with its
    status and a scrubbed reason. Never its configuration."""

    name: str
    scope: ServerScope
    status: ServerStatus
    reason: str | None = None


class PreflightChecklist(BaseModel):
    agents: list[PreflightAgentGroup]
    other_servers: list[OtherServer] = []


class PreflightDecision(BaseModel):
    agent_id: str
    node_id: str
    approved: bool


class PreflightValidationError(ValueError):
    """A decision references an unknown agent or a non-item node, an item
    has no decision, or one item has two decisions."""


class PreflightBlueprintError(PreflightValidationError):
    """The blueprint itself is ambiguous: two agents share a node_id, or one
    agent has duplicate node ids, so item identity isn't well defined."""


def _check_unique_ids(blueprint: DagBlueprint) -> None:
    seen_agents: set[str] = set()
    for agent in blueprint.agents:
        if agent.node_id in seen_agents:
            raise PreflightBlueprintError(f"More than one agent has node_id {agent.node_id!r}")
        seen_agents.add(agent.node_id)
        seen_nodes: set[str] = set()
        for node in agent.nodes:
            if node.node_id in seen_nodes:
                raise PreflightBlueprintError(
                    f"Agent {agent.node_id!r} has more than one node with node_id {node.node_id!r}"
                )
            seen_nodes.add(node.node_id)


def _item_kind_and_target(node: Node) -> tuple[PreflightItemKind, str] | None:
    """The checklist item for `node` as `(kind, target)`, or `None` when it
    isn't one, whether or not the node is required. An MCP item with no
    usable label gets an empty target here; the caller substitutes the
    placeholder label."""
    source_ref = (node.source_ref or "").strip()
    if node.source in ("codebase_file", "local_docs") and source_ref:
        return "file", source_ref
    if node.source == "mcp":
        return "mcp", source_ref or node.topic.strip()
    return None


def checklist_item(node: Node) -> tuple[PreflightItemKind, str] | None:
    """Public form of the item rule: `(kind, target)` when `node` is a
    checklist item, else `None`. The Engine uses it, together with
    `node.required`, to pick an agent's approved file and MCP nodes: after
    `apply_decisions`, every approved item's node is required."""
    return _item_kind_and_target(node)


def _normalize_file_target(project_root: Path, target: str) -> str:
    """Lexically normalize a file path against the project root, so
    `./backend/x.py` and `backend/x.py` compare equal. An absolute path is
    kept as-is (before normalizing). No filesystem access."""
    path = Path(target.strip())
    absolute = path if path.is_absolute() else project_root / path
    return os.path.normpath(str(absolute))


def _is_outside_project(project_root: Path, target: str) -> bool:
    """True when `target` resolves outside `project_root`, lexically (`..`,
    absolute paths) or through a symlink. The file need not exist. A
    malformed path counts as outside."""
    try:
        root = project_root.resolve()
        resolved = Path(_normalize_file_target(project_root, target)).resolve()
        resolved.relative_to(root)
    except (OSError, ValueError, RuntimeError):
        return True
    return False


def _planned_status(server: ConfiguredServer | None) -> PlannedServerStatus:
    if server is None or server.status in _NO_LONGER_USABLE:
        return "no_longer_configured"
    if server.status in _NO_LONGER_APPROVED:
        return "no_longer_approved"
    return "available"


def build_checklist(
    blueprint: DagBlueprint, claude_dir: Path, servers: list[ConfiguredServer] | None = None
) -> PreflightChecklist:
    """Derive the per-agent checklist, required and optional items alike.
    `pre_approved` is the initial checked state: a required item that isn't
    sensitive, outside the project, or an unnamed MCP server, or any item a
    saved grant of the same kind matches (file: same normalized
    project-relative path; mcp: exact trimmed string). An unnamed MCP item
    never starts checked.

    Story 4.1a: `servers` are the project's configured MCP servers, from
    config and the discovery cache only (`known_servers`, the default) --
    nothing is started here. Each planned server is re-checked against
    them: one no longer configured or approved never starts checked. A
    saved MCP grant only pre-checks a user- or local-scope server. Servers
    the plan doesn't use are listed in `other_servers`.

    Raises `PreflightBlueprintError` on duplicate agent or node ids.
    """
    _check_unique_ids(blueprint)
    project_root = claude_dir.parent
    if servers is None:
        servers = known_servers(project_root)
    known = {server.name: server for server in servers}
    used_servers: set[str] = set()
    grants = list_grants(claude_dir).grants
    granted_files = {_normalize_file_target(project_root, g.target) for g in grants if g.kind == "file"}
    granted_mcp = {g.target.strip() for g in grants if g.kind == "mcp"}

    groups: list[PreflightAgentGroup] = []
    for agent in blueprint.agents:
        items: list[PreflightItem] = []
        for node in agent.nodes:
            resolved = _item_kind_and_target(node)
            if resolved is None:
                continue
            kind, target = resolved
            outside = False
            unnamed = False
            if kind == "file":
                outside = _is_outside_project(project_root, target)
                sensitive = outside or is_secret_path(target)
                saved_grant = _normalize_file_target(project_root, target) in granted_files
            elif target:
                sensitive = False
                saved_grant = target in granted_mcp
            else:
                target = UNNAMED_MCP_LABEL
                unnamed = True
                sensitive = False
                saved_grant = False
            server = node.mcp_server if kind == "mcp" else None
            server_fields: dict = {}
            blocked_item = False
            if server is not None:
                used_servers.add(server.name)
                current = known.get(server.name)
                status = _planned_status(current)
                scope = current.scope if current is not None else server.scope
                grant_name_only = saved_grant and scope not in GRANT_SCOPES
                if grant_name_only:
                    saved_grant = False
                blocked_item = grant_name_only or status != "available"
                server_fields = {
                    "configured_server": True,
                    "source_label": EXISTING_SERVER_LABEL,
                    "scope": scope,
                    "status": status,
                    "tools": server.tools,
                    "tools_truncated": server.tools_truncated,
                    "uses_credentials": server.uses_credentials,
                    "grant_name_only": grant_name_only,
                }
            used_by_default = node.required and not (sensitive or outside or unnamed)
            pre_approved = not unnamed and not blocked_item and (used_by_default or saved_grant)
            items.append(
                PreflightItem(
                    agent_id=agent.node_id,
                    node_id=node.node_id,
                    kind=kind,
                    target=target,
                    sensitive=sensitive,
                    outside_project=outside,
                    unnamed=unnamed,
                    required=node.required,
                    saved_grant=saved_grant,
                    pre_approved=pre_approved,
                    **server_fields,
                )
            )
        groups.append(PreflightAgentGroup(agent_id=agent.node_id, items=items))
    others = [
        OtherServer(name=server.name, scope=server.scope, status=server.status, reason=server.reason)
        for server in servers
        if server.name not in used_servers
    ]
    return PreflightChecklist(agents=groups, other_servers=others)


def _item_keys(blueprint: DagBlueprint) -> set[tuple[str, str]]:
    return {
        (agent.node_id, node.node_id)
        for agent in blueprint.agents
        for node in agent.nodes
        if _item_kind_and_target(node) is not None
    }


def _apply_to_agent(agent: AgentSpec, rejected: set[str], opted_in: set[str]) -> AgentSpec:
    """Drop `rejected` nodes (and any neighbor references to them) from one
    agent and mark `opted_in` optional nodes required. No re-planning."""
    kept = [
        node.model_copy(
            update={
                "neighbors": [n for n in node.neighbors if n not in rejected],
                "required": node.required or node.node_id in opted_in,
            }
        )
        for node in agent.nodes
        if node.node_id not in rejected
    ]
    return agent.model_copy(update={"nodes": kept})


def apply_decisions(
    blueprint: DagBlueprint,
    decisions: list[PreflightDecision],
    project_root: Path,
    *,
    model: str,
    kept_results: Mapping[str, str | None] | None = None,
    planned: DagBlueprint | None = None,
) -> DagBlueprint:
    """Return the approved plan: every rejected item's node is removed from
    its agent and every approved optional item's node becomes required. Then
    every agent's flight path and estimates, and the aggregates, are
    recomputed for `model`. An agent that loses context is expected to write
    less, so its dependents are sent less too. What each agent keeps is
    measured against `planned`, the whole plan before any decisions (kept
    agents included); it defaults to `blueprint`, which must then be that
    plan, never one that decisions were already applied to.
    `kept_results` are results of agents kept from an earlier run that some
    of these agents depend on (None for a missing one).

    Raises `PreflightBlueprintError` on duplicate agent or node ids, and
    `PreflightValidationError` when a decision references an unknown agent
    or a node that isn't a checklist item, when one item has more than one
    decision, or when an item has no decision.
    """
    _check_unique_ids(blueprint)
    agent_ids = {agent.node_id for agent in blueprint.agents}
    item_keys = _item_keys(blueprint)

    seen: set[tuple[str, str]] = set()
    optional_keys = {
        (agent.node_id, node.node_id) for agent in blueprint.agents for node in agent.nodes if not node.required
    }
    rejected_by_agent: dict[str, set[str]] = {}
    opted_in_by_agent: dict[str, set[str]] = {}
    for decision in decisions:
        key = (decision.agent_id, decision.node_id)
        if decision.agent_id not in agent_ids:
            raise PreflightValidationError(f"Unknown agent {decision.agent_id!r}")
        if key not in item_keys:
            raise PreflightValidationError(
                f"Agent {decision.agent_id!r} has no checklist item {decision.node_id!r}"
            )
        if key in seen:
            raise PreflightValidationError(
                f"More than one decision for item {decision.node_id!r} on agent {decision.agent_id!r}"
            )
        seen.add(key)
        if not decision.approved:
            rejected_by_agent.setdefault(decision.agent_id, set()).add(decision.node_id)
        elif key in optional_keys:
            opted_in_by_agent.setdefault(decision.agent_id, set()).add(decision.node_id)

    missing = item_keys - seen
    if missing:
        agent_id, node_id = sorted(missing)[0]
        raise PreflightValidationError(
            f"Item {node_id!r} on agent {agent_id!r} has no decision ({len(missing)} missing in total)"
        )

    agents = [
        _apply_to_agent(
            agent,
            rejected_by_agent.get(agent.node_id, set()),
            opted_in_by_agent.get(agent.node_id, set()),
        )
        if agent.node_id in rejected_by_agent or agent.node_id in opted_in_by_agent
        else agent
        for agent in blueprint.agents
    ]
    return estimate_plan(
        blueprint.model_copy(update={"agents": agents}),
        project_root,
        model,
        kept_results,
        planned=planned or blueprint,
    )
