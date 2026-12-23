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

Story 4.3d: per agent and capability, the found server the planner
recommends comes first and starts checked when it is official; the others
follow it as alternatives, unchecked. One that asked for a sign-in this app
can't do can't be checked.

Story 4.3e: a server from the built-in list says what it needs from you (a
sign-in, an app's client ID or a token) and where to sign up; until Story
4.3f one that needs any of those can't be checked or approved. A
capability with no official server is a "custom" placeholder row
(`custom_servers`), which can't be checked; the services considered that
have no official server are listed with the chosen row.
"""

from __future__ import annotations

import os
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from brain.settings_router.grants import list_grants
from dynamic_tools import registry, trust
from dynamic_tools.config import current_policy
from dynamic_tools.discovery import known_servers
from dynamic_tools.models import (
    ConfiguredServer,
    ServerScope,
    ServerStatus,
    ServerSummary,
    ServerTool,
    SetupNeed,
)
from dynamic_tools.official_list import access_need, official_label, sign_in_warning
from dynamic_tools.registry import host_of, runs_on, version_note

from .estimate import estimate_plan
from .models import AgentSpec, DagBlueprint, Node, ServiceChoice
from .secret_files import is_secret_path

PreflightItemKind = Literal["file", "mcp"]

UNNAMED_MCP_LABEL = "unnamed MCP server"
# Story 4.1a: the source of an MCP item the plan took from the developer's
# own configuration.
EXISTING_SERVER_LABEL = "existing: your server"
# Story 4.3a: an MCP item for a server found in the MCP Registry.
FOUND_SERVER_LABEL = "existing: found online, not installed"
NO_REASON_GIVEN = "No further reason given"
# Story 4.3a: what planning's registry search came to.
REGISTRY_UNREACHABLE_NOTE = "Couldn't search the MCP Registry"
REGISTRY_PARTIAL_NOTE = "The MCP Registry search was partial"
REGISTRY_OFF_NOTE = "Registry search is off (Settings)"
REGISTRY_UNUSED_NOTE = "Servers were found online, but the plan doesn't use them"
REGISTRY_PASS_FAILED_NOTE = "Found servers couldn't be considered"
POLICY_BLOCKED_NOTE = "Blocked by your organisation's policy"
# Story 4.3e: the placeholder row for a capability with no official server.
# Story 4.4: a custom server is built in its place; the placeholder stays
# only when none was, saying why.
CUSTOM_SERVER_NOTE = "no official MCP server, and no custom server was built for it"
CUSTOM_OFF_NOTE = "Building custom servers is off in Settings"
# Story 4.4: a custom server this app built with FastMCP.
CUSTOM_LABEL = "custom: built with FastMCP"


def official_source_label(title: str) -> str:
    """Story 4.5: the source of a server from the app's built-in list of
    companies' own servers."""
    return f"official: {title}'s own server"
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
    # Story 4.5: every MCP row's source, one of "existing: your server",
    # "existing: found online, not installed", "official: <Title>'s own
    # server" or "custom: built with FastMCP"; `source_detail` is what
    # follows it on the same line ("calls <host>" for a custom server).
    source_label: str | None = None
    source_detail: str | None = None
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
    # Story 4.3a, an MCP item for a server found in the MCP Registry: never
    # pre-approved, never matched to a saved grant, no tools until it
    # starts. Why it's needed (the missing capability, and the planner's
    # reason), what the registry says it does, who publishes it, its
    # version, how it runs, and the credentials it needs (names only).
    found_server: bool = False
    capability: str | None = None
    reason: str | None = None
    description: str | None = None
    publisher: str | None = None
    repo_url: str | None = None
    version: str | None = None
    runs: str | None = None
    # True for a package that runs on this machine, False when hosted.
    runs_locally: bool | None = None
    setup_needs: list[SetupNeed] = []
    # The host a hosted found server sends tool requests to.
    host: str | None = None
    # What pinning its version does and doesn't fix.
    version_note: str | None = None
    # The organisation's policy denies it: it can't be ticked.
    blocked_by_policy: bool = False
    # Story 4.3d: an official server (its registry namespace is the domain
    # it is hosted on): the domain, and "official · hosted by <domain>",
    # shown in place of the trust line.
    official: str | None = None
    official_line: str | None = None
    # The planner's pick among the servers found for this capability, and
    # its one-sentence reason. Per agent and capability, the recommended
    # item comes first; the others name it in `alternative_of` (its
    # node_id) and are offered as alternatives.
    recommended: bool = False
    recommendation: str | None = None
    alternative_of: str | None = None
    # Listing its tools asked for a sign-in (OAuth), or (Story 4.3e) it is
    # a server from the built-in list that signs you in. Story 4.3f: it can
    # be ticked; you sign in (or give a client ID or token) when an agent
    # first needs it, as `sign_in_warning` says. `sign_in_note` is the
    # 4.3d note of a registry-only server that asked for a sign-in.
    needs_sign_in: bool = False
    sign_in_note: str | None = None
    sign_in_warning: str | None = None
    # Story 4.3e, a server from the built-in list: what it needs from you,
    # from how it signs you in ("Needs a Slack sign-in"; none for a server
    # that needs no sign-in), and where to sign up (https, from the list).
    access_need: str | None = None
    signup_url: str | None = None
    # The other services the planner considered for this capability that
    # have no official MCP server (or couldn't be checked).
    without_official: list["OtherService"] = []
    # Story 4.3e: a community server a plan from before holds: it can't be
    # ticked or approved, and never runs.
    not_offered: bool = False
    not_offered_note: str | None = None
    # Story 4.4, a custom server this app built with FastMCP: never
    # pre-approved. `source_label` is "custom: built with FastMCP · calls
    # <host>"; `tools` are its spec's (flagged when not GET); `key_note`
    # says it asks for an API key during the run, `how_to_get` how to get
    # one, and `signup_url` (https) where. `falls_short` is why one of
    # your own servers was passed over for it.
    custom_server: bool = False
    key_note: str | None = None
    how_to_get: str | None = None
    falls_short: str | None = None
    # Story 4.6, "Test it": each tool's params (the form "Try a tool"
    # builds), and the command that opens it in the MCP Inspector.
    try_tools: list["TryTool"] = []
    inspector: "InspectorInfo | None" = None


class TryParam(BaseModel):
    name: str
    type: str
    location: str
    required: bool = False
    # Model-written: shown as text.
    description: str = ""


class TryTool(BaseModel):
    """Story 4.6: one tool of a custom server, as "Try a tool" shows it."""

    name: str
    description: str = ""
    method: str
    can_make_changes: bool
    params: list[TryParam] = []


class InspectorInfo(BaseModel):
    """Story 4.6: a command to copy and run in your own terminal; the
    backend never runs it."""

    folder: str
    python: str
    command: str
    notes: list[str] = []


class OtherService(BaseModel):
    """A service considered that has no official server; `checked` is False
    when that couldn't be checked."""

    title: str
    checked: bool = True


class CustomServer(BaseModel):
    """Story 4.3e: a capability with no official MCP server. A custom
    FastMCP server will be built for its API (Story 4.4); until then the
    row can't be ticked and nothing is given to an agent for it."""

    need: str
    service: str
    title: str
    named: bool = False
    # "custom: <Title or service>".
    label: str
    note: str = ""
    reason: str
    # The other services considered, which have no official server either.
    without_official: list[OtherService] = []
    # Story 4.4: why one of your own servers was passed over for it.
    falls_short: str | None = None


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
    # Story 4.3a: what planning's MCP Registry search came to, e.g.
    # "Couldn't search the MCP Registry".
    registry_notes: list[str] = []
    # Story 4.3e: capabilities with no official server (placeholders).
    custom_servers: list[CustomServer] = []


class PreflightDecision(BaseModel):
    agent_id: str
    node_id: str
    approved: bool
    # Story 4.3a, a found server listed in Pre-Flight: the tools ticked
    # (by name). Only tools it listed count; None means all of them.
    tools: list[str] | None = Field(default=None, max_length=500)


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


def _policy_blocks(server: ServerSummary) -> bool:
    """Whether the organisation's policy denies a found server, by its
    name and the command or URL it would run with."""
    install = server.install
    assert install is not None
    policy = current_policy()
    if install.local:
        try:
            command, args = registry.command_for(install, [n.name for n in server.setup_needs])
        except registry.InvalidInstallSpec:
            return False
        return policy.blocks(server.name, [command, *args], None)
    return policy.blocks(server.name, None, install.remote_url)


def falls_short_line(choice: ServiceChoice) -> str | None:
    """Story 4.4: "Your <server> server was passed over: it has no <missing>"."""
    if choice.falls_short is None:
        return None
    return f"Your {choice.falls_short.server} server was passed over: it has no {choice.falls_short.missing}"


def _placeholder_note(choice: ServiceChoice) -> str:
    if choice.custom_off:
        return CUSTOM_OFF_NOTE
    if choice.custom_problem:
        return f"Couldn't build a custom server for {choice.title}: {choice.custom_problem}"
    return CUSTOM_SERVER_NOTE


def custom_servers(choices: list[ServiceChoice]) -> list[CustomServer]:
    """Story 4.3e: a placeholder row per capability with no official
    server. Story 4.4: only where no custom server was built (the note says
    why), and where one of your servers falls short and none was built."""
    return [
        CustomServer(
            need=choice.need,
            service=choice.service,
            title=choice.title,
            named=choice.named,
            label=f"custom: {choice.title}",
            note=_placeholder_note(choice),
            reason=choice.reason if choice.server is None else f"{choice.title}'s own server was chosen for {choice.need}.",
            without_official=_others(choice.without_official),
            falls_short=falls_short_line(choice),
        )
        for choice in choices
        if choice.custom_server is None and (choice.server is None or choice.falls_short is not None)
    ]


def key_note(server: ServerSummary) -> str | None:
    """Story 4.4: what a custom server asks for during the run."""
    if server.custom is None or not server.custom.needs_key:
        return None
    return f"You'll be asked for a{_an(server.service_title or server.name)} {server.service_title or server.name} API key when the agent needs it"


def _an(title: str) -> str:
    return "n" if title[:1].lower() in "aeiou" else ""


def _custom_fields(server: ServerSummary, node: Node, choices: list[ServiceChoice]) -> dict:
    """Story 4.4: a custom server's row."""
    from dynamic_tools.custom import build as custom_build
    from dynamic_tools.custom import try_tool

    spec = server.custom
    assert spec is not None
    link = spec.auth.signup_url or spec.docs_url
    try:
        blocked = current_policy().blocks(server.name, custom_build.command_of(server), None)
    except ValueError:
        blocked = False
    choice = next((c for c in choices if c.custom_server == server.name), None)
    inspector = try_tool.inspector_command(server)
    return {
        "custom_server": True,
        "source_label": CUSTOM_LABEL,
        "source_detail": f"calls {spec.host}",
        "try_tools": [TryTool.model_validate(tool) for tool in try_tool.try_tools(server)],
        "inspector": InspectorInfo(
            folder=inspector.folder, python=inspector.python, command=inspector.command, notes=list(inspector.notes)
        )
        if inspector is not None
        else None,
        "scope": server.scope,
        "capability": server.capability,
        "reason": node.reason or NO_REASON_GIVEN,
        "recommendation": server.recommendation,
        "host": spec.host,
        "tools": server.tools,
        "setup_needs": server.setup_needs,
        "uses_credentials": bool(server.setup_needs),
        "key_note": key_note(server),
        "how_to_get": spec.auth.how_to_get or None if spec.needs_key else None,
        "signup_url": link if link and link.startswith("https://") else None,
        "blocked_by_policy": blocked,
        "falls_short": falls_short_line(choice) if choice is not None else None,
    }


def _others(mentions) -> list[OtherService]:
    return [OtherService(title=m.title, checked=m.checked) for m in mentions]


def _without_official(server: ServerSummary, choices: list[ServiceChoice]) -> list[OtherService]:
    """The services with no official server considered with the one a row's
    server was chosen for, across every need it was chosen for."""
    out: list[OtherService] = []
    for choice in choices:
        if choice.server == server.name:
            out.extend(o for o in _others(choice.without_official) if o not in out)
    return out


def _official_fields(server: ServerSummary, node: Node, signed_out: bool) -> dict:
    """Story 4.3d: an official server's label, the planner's recommendation,
    whether it is an alternative to another row, and whether it asked for
    a sign-in when its tools were listed for this plan."""
    fields: dict = {
        "recommended": server.recommended,
        "recommendation": server.recommendation,
        "alternative_of": node.alternative_of,
    }
    if server.official:
        fields |= {"official": server.official, "official_line": official_label(server)}
    # Story 4.3f: a server that signs you in can be ticked; it is never
    # contacted before the run, and you are asked when an agent needs it.
    if server.official and (signed_out or registry.signs_in_first(server)):
        fields |= {
            "needs_sign_in": True,
            # The 4.3d note, for one that asked when it was listed.
            "sign_in_note": trust.sign_in_note(server.official)
            if signed_out and not registry.signs_in_first(server)
            else None,
            "sign_in_warning": sign_in_warning(server, signed_out),
        }
    if not registry.offered(server):
        # A plan from before 4.3e may hold a community server.
        fields |= {"not_offered": True, "not_offered_note": registry.NOT_OFFERED}
    if server.listed:
        fields |= {"access_need": access_need(server), "signup_url": server.signup_url}
    return fields


def _group_alternatives(items: list[PreflightItem]) -> list[PreflightItem]:
    """Story 4.3d: one agent's items with each alternative the server added
    (`alternative_of`) moved right after the row it is an alternative to.
    The planner's own rows keep their place and their default tick."""
    ids = {item.node_id for item in items}
    alternatives: dict[str, list[PreflightItem]] = {}
    for item in items:
        if item.alternative_of and item.alternative_of in ids and item.alternative_of != item.node_id:
            alternatives.setdefault(item.alternative_of, []).append(item)
    moved = {id(item) for group in alternatives.values() for item in group}
    out: list[PreflightItem] = []
    for item in items:
        if id(item) in moved:
            continue
        out.append(item)
        out.extend(alternatives.get(item.node_id, []))
    # An alternative whose row isn't in this agent stands on its own.
    return [i if i.alternative_of in ids else i.model_copy(update={"alternative_of": None}) for i in out]


def build_checklist(
    blueprint: DagBlueprint,
    claude_dir: Path,
    servers: list[ConfiguredServer] | None = None,
    needs_sign_in: Collection[str] | None = None,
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

    Story 4.3d: a found server the planner recommends starts checked if it
    is official (and the policy allows it, and it didn't ask for a sign-in
    when listed for this plan: `needs_sign_in`, by server name); its alternatives
    follow it, unchecked.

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
            if server is not None and server.origin == "custom":
                # Story 4.4: built by this app, never pre-approved (code the
                # app built itself is never ticked for you), no grant applies.
                saved_grant = False
                blocked_item = True
                server_fields = _custom_fields(server, node, blueprint.service_choices)
            elif server is not None and server.origin == "registry":
                # Found online: never pre-approved (it is still tickable),
                # no grant applies, and nothing to re-check until it is
                # ticked.
                saved_grant = False
                install = server.install
                policy_blocked = install is not None and _policy_blocks(server)
                official = _official_fields(server, node, server.name in (needs_sign_in or ()))
                # Story 4.3d/4.3e: only a chosen server from the reviewed
                # list starts ticked; a registry-only one never does.
                blocked_item = not (
                    server.recommended
                    and server.listed
                    and server.official
                    and not policy_blocked
                    and not official.get("not_offered")
                )
                server_fields = {
                    "found_server": True,
                    "source_label": official_source_label(server.service_title or server.official or server.name)
                    if server.listed and server.official
                    else FOUND_SERVER_LABEL,
                    "scope": server.scope,
                    "capability": server.capability,
                    "reason": node.reason or NO_REASON_GIVEN,
                    "description": server.description,
                    "publisher": server.publisher,
                    "repo_url": server.repo_url,
                    # A listed server's "version" is the date it was checked.
                    "version": install.version if install is not None and not server.listed else None,
                    "runs": runs_on(install) if install is not None else None,
                    "runs_locally": install.local if install is not None else None,
                    "setup_needs": server.setup_needs,
                    "uses_credentials": bool(server.setup_needs),
                    "host": host_of(install) if install is not None else None,
                    "version_note": version_note(install) if install is not None else None,
                    "blocked_by_policy": policy_blocked,
                    **official,
                    "without_official": _without_official(server, blueprint.service_choices)
                    if server.recommended
                    else [],
                }
            elif server is not None:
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
            if kind == "mcp" and server is None and not unnamed:
                # Story 4.5 review: a plan from before Story 4.1a names one
                # of your servers without its record.
                server_fields = {"source_label": EXISTING_SERVER_LABEL}
            used_by_default = node.required and not (sensitive or outside or unnamed)
            if server is not None and server.origin == "registry":
                # Story 4.3d: needed or optional, an official recommended
                # server starts ticked; every other found server unticked.
                used_by_default = not unnamed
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
        groups.append(PreflightAgentGroup(agent_id=agent.node_id, items=_group_alternatives(items)))
    others = [
        OtherServer(name=server.name, scope=server.scope, status=server.status, reason=server.reason)
        for server in servers
        if server.name not in used_servers
    ]
    return PreflightChecklist(agents=groups, other_servers=others, custom_servers=custom_servers(blueprint.service_choices))


def _item_keys(blueprint: DagBlueprint) -> set[tuple[str, str]]:
    return {
        (agent.node_id, node.node_id)
        for agent in blueprint.agents
        for node in agent.nodes
        if _item_kind_and_target(node) is not None
    }


def _apply_to_agent(
    agent: AgentSpec, rejected: set[str], opted_in: set[str], servers: Mapping[str, ServerSummary] | None = None
) -> AgentSpec:
    """Drop `rejected` nodes (and any neighbor references to them) from one
    agent and mark `opted_in` optional nodes required. No re-planning.
    `servers` replace the found servers of nodes, by node id (Story 4.3a:
    with the tools ticked)."""
    servers = servers or {}
    kept = [
        node.model_copy(
            update={
                "neighbors": [n for n in node.neighbors if n not in rejected],
                "required": node.required or node.node_id in opted_in,
                **({"mcp_server": servers[node.node_id]} if node.node_id in servers else {}),
            }
        )
        for node in agent.nodes
        if node.node_id not in rejected
    ]
    return agent.model_copy(update={"nodes": kept})


def _ticked(server: ServerSummary, listed: list[ServerTool], names: list[str] | None) -> ServerSummary:
    """A found server listed in Pre-Flight, offering only the tools ticked
    there: names the client sends only pick from what the server listed."""
    chosen = listed if names is None else [t for t in listed if t.name in set(names)]
    return server.model_copy(update={"tools": chosen, "tools_chosen": True})


def apply_decisions(
    blueprint: DagBlueprint,
    decisions: list[PreflightDecision],
    project_root: Path,
    *,
    model: str,
    kept_results: Mapping[str, str | None] | None = None,
    planned: DagBlueprint | None = None,
    found_tools: Mapping[str, list[ServerTool]] | None = None,
    needs_sign_in: Collection[str] | None = None,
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

    Story 4.3a: `found_tools` are the tools each keyless found server
    listed when it was ticked in Pre-Flight (by server name); an approved
    one offers only the tools its decision ticked. One never listed offers
    every tool it lists when it starts. One whose listing is gone but whose
    decision ticked tools offers only those names, if it lists them at
    start.

    Story 4.3f: a found server in `needs_sign_in` (it asked for a sign-in
    when listed for this plan) is approved as "oauth": you sign in when an
    agent first needs it. One from the built-in list that signs you in
    offers every tool it lists once you have.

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
    chosen_by_agent: dict[str, dict[str, ServerSummary]] = {}
    nodes_by_key = {(agent.node_id, node.node_id): node for agent in blueprint.agents for node in agent.nodes}
    listed = found_tools or {}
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
            continue
        server = nodes_by_key[key].mcp_server
        if server is not None and not registry.offered(server):
            raise PreflightValidationError(f"{server.name}: {registry.NOT_OFFERED}, so it can't be approved")
        if key in optional_keys:
            opted_in_by_agent.setdefault(decision.agent_id, set()).add(decision.node_id)
        if server is None or server.origin != "registry" or server.setup_needs:
            continue
        if registry.signs_in_first(server):
            # Never listed before the run: every tool it lists then.
            continue
        if server.official and server.name in (needs_sign_in or ()):
            # Story 4.3f: it asked for a sign-in when listed: you sign in
            # during the run, and every tool it lists then is offered.
            chosen_by_agent.setdefault(decision.agent_id, {})[decision.node_id] = server.model_copy(
                update={"auth": "oauth", "tools": [], "tools_chosen": False}
            )
            continue
        if server.name in listed:
            chosen = _ticked(server, listed[server.name], decision.tools)
        elif decision.tools is not None:
            # Ticked tools, but the listing is gone (expired or lost): offer
            # only those names, matched against what it lists at start.
            chosen = server.model_copy(
                update={"tools": [ServerTool(name=name) for name in dict.fromkeys(decision.tools)], "tools_chosen": True}
            )
        else:
            continue
        chosen_by_agent.setdefault(decision.agent_id, {})[decision.node_id] = chosen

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
            chosen_by_agent.get(agent.node_id),
        )
        if agent.node_id in rejected_by_agent or agent.node_id in opted_in_by_agent or agent.node_id in chosen_by_agent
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


PreflightItem.model_rebuild()
