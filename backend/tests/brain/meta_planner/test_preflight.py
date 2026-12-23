"""Story 3.1a: Pre-Flight checklist derivation and decision application
(`brain/meta_planner/preflight.py`), plus the plan_id-based checklist and run-start endpoints (Story 3.1b)."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from brain.claude_model import DEFAULT_MODEL
from brain.meta_planner.estimate import estimate_plan
from brain.meta_planner.flight_path import select_flight_path
from brain.meta_planner.models import AgentSpec, DagBlueprint
from brain.meta_planner.preflight import (
    PreflightDecision,
    PreflightValidationError,
    apply_decisions,
    build_checklist,
)
from brain.settings_router.grants import add_grant, list_grants
from engine.agent_call import build_user_message
from engine.plan_store import save_plan
from gateway.main import app, get_anthropic_client, get_checkpointer, get_claude_dir, get_run_launcher
from langgraph.checkpoint.memory import InMemorySaver


MODEL = DEFAULT_MODEL


def _agent(node_id: str, nodes, parent_id: str | None = None) -> AgentSpec:
    """An agent with its flight path; `_blueprint` estimates it."""
    return select_flight_path(
        AgentSpec(node_id=node_id, parent_id=parent_id, responsibility=f"{node_id} work", nodes=nodes)
    )


def _blueprint(agents: list[AgentSpec], project_root: Path = Path("/nonexistent")) -> DagBlueprint:
    """A plan estimated like `decompose_task` estimates one."""
    return estimate_plan(DagBlueprint(intent="add OAuth2 login", agents=agents), project_root, MODEL)


@pytest.fixture
def mixed_blueprint(make_node, project_root: Path) -> DagBlueprint:
    (project_root / "backend").mkdir()
    (project_root / "backend" / "x.py").write_text("x" * 400, encoding="utf-8")
    orchestrator = _agent(
        "main",
        [
            make_node("ctx", source="claude_context", required=True, neighbors=["code"]),
            make_node("code", source="codebase_file", source_ref="backend/x.py", required=True, neighbors=["gh"]),
            make_node("gh", source="mcp", source_ref="github_bridge", required=True),
            make_node("extra", source="codebase_file", source_ref="backend/other.py", required=False),
        ],
    )
    worker = _agent(
        "worker",
        [
            make_node("docs", source="local_docs", source_ref="docs/arch.md", required=True),
            make_node("docs_noref", source="local_docs", source_ref=None, required=True),
            make_node("search", source="mcp", topic="Web search", required=True),
        ],
        parent_id="main",
    )
    return _blueprint([orchestrator, worker], project_root)


def _items(checklist, agent_id: str):
    return next(g for g in checklist.agents if g.agent_id == agent_id).items


def _approve_all(blueprint: DagBlueprint, claude_dir: Path, **overrides: bool) -> list[PreflightDecision]:
    checklist = build_checklist(blueprint, claude_dir)
    return [
        PreflightDecision(
            agent_id=item.agent_id,
            node_id=item.node_id,
            approved=overrides.get(f"{item.agent_id}:{item.node_id}", True),
        )
        for group in checklist.agents
        for item in group.items
    ]


# --- build_checklist --------------------------------------------------------


def test_lists_required_and_optional_file_and_mcp_items(mixed_blueprint, claude_dir) -> None:
    checklist = build_checklist(mixed_blueprint, claude_dir)

    main_items = _items(checklist, "main")
    assert [(i.node_id, i.kind, i.target, i.required) for i in main_items] == [
        ("code", "file", "backend/x.py", True),
        ("gh", "mcp", "github_bridge", True),
        ("extra", "file", "backend/other.py", False),
    ]
    worker_items = _items(checklist, "worker")
    # local_docs with a source_ref is a file item; without one it isn't. An
    # mcp node with no source_ref is labelled by its topic.
    assert [(i.node_id, i.kind, i.target) for i in worker_items] == [
        ("docs", "file", "docs/arch.md"),
        ("search", "mcp", "Web search"),
    ]
    # Needed items start checked, optional ones don't.
    assert all(i.pre_approved is i.required for i in main_items + worker_items)
    assert not any(i.saved_grant for i in main_items + worker_items)


def test_saved_file_grant_pre_checks_normalized_path(mixed_blueprint, claude_dir) -> None:
    add_grant(claude_dir, "file", "./backend/x.py")

    items = _items(build_checklist(mixed_blueprint, claude_dir), "main")

    assert next(i for i in items if i.node_id == "code").saved_grant is True
    assert next(i for i in items if i.node_id == "gh").saved_grant is False


def test_saved_grant_pre_checks_optional_and_sensitive_items(make_node, mixed_blueprint, project_root, claude_dir) -> None:
    add_grant(claude_dir, "file", "backend/other.py")
    add_grant(claude_dir, "file", "config/.env")
    env = _agent("env", [make_node("env", source="local_docs", source_ref="config/.env", required=True)])
    blueprint = _blueprint([*mixed_blueprint.agents, env])

    checklist = build_checklist(blueprint, claude_dir)

    assert next(i for i in _items(checklist, "main") if i.node_id == "extra").pre_approved is True
    assert _items(checklist, "env")[0].pre_approved is True


def test_saved_mcp_grant_pre_checks_exact_trimmed(mixed_blueprint, claude_dir) -> None:
    add_grant(claude_dir, "mcp", "  github_bridge  ", scope="team")

    items = _items(build_checklist(mixed_blueprint, claude_dir), "main")

    assert next(i for i in items if i.node_id == "gh").saved_grant is True


def test_saved_grant_of_other_kind_does_not_pre_check(make_node, project_root, claude_dir) -> None:
    add_grant(claude_dir, "mcp", "x.py")
    blueprint = _blueprint(
        [_agent("main", [make_node("f", source="codebase_file", source_ref="x.py", required=False)])]
    )

    items = _items(build_checklist(blueprint, claude_dir), "main")

    assert (items[0].saved_grant, items[0].pre_approved) == (False, False)


def test_sensitive_file_is_flagged(make_node, project_root, claude_dir) -> None:
    blueprint = _blueprint(
        [
            _agent(
                "main",
                [
                    make_node("env", source="local_docs", source_ref="config/.env", required=True),
                    make_node("plain", source="local_docs", source_ref="config/app.toml", required=True),
                ],
            )
        ]
    )

    items = _items(build_checklist(blueprint, claude_dir), "main")

    # A needed file that looks like a secret still starts unchecked.
    assert [(i.node_id, i.sensitive, i.pre_approved) for i in items] == [("env", True, False), ("plain", False, True)]


def test_agent_with_only_claude_context_has_no_items(make_node, project_root, claude_dir) -> None:
    blueprint = _blueprint(
        [_agent("main", [make_node("ctx", source="claude_context", required=True)])]
    )

    checklist = build_checklist(blueprint, claude_dir)

    assert checklist.agents[0].agent_id == "main"
    assert checklist.agents[0].items == []


def test_build_checklist_never_writes_grants(mixed_blueprint, claude_dir) -> None:
    build_checklist(mixed_blueprint, claude_dir)

    assert list(claude_dir.iterdir()) == []
    assert list_grants(claude_dir).grants == []


# --- apply_decisions --------------------------------------------------------


def test_reject_one_item_removes_node_and_recomputes(mixed_blueprint, claude_dir, project_root) -> None:
    decisions = _approve_all(mixed_blueprint, claude_dir, **{"main:code": False, "main:extra": False})

    approved = apply_decisions(mixed_blueprint, decisions, project_root, model=MODEL)

    main_before = mixed_blueprint.agents[0]
    main_after = approved.agents[0]
    assert "code" not in [n.node_id for n in main_after.nodes]
    assert main_after.flight_path == ["ctx", "gh"]
    # Dangling neighbor reference to the rejected node is dropped.
    assert all("code" not in n.neighbors for n in main_after.nodes)
    assert main_after.estimated_tokens < main_before.estimated_tokens
    assert main_after == select_flight_path(main_after)
    # Other agents unchanged.
    assert approved.agents[1] == mixed_blueprint.agents[1]
    # Tokens and cost are sums; time is the longest dependency chain (these
    # two agents don't depend on each other).
    assert approved.aggregate_estimated_tokens == sum(a.estimated_tokens for a in approved.agents)
    assert approved.aggregate_estimated_duration_seconds == pytest.approx(
        max(a.estimated_duration_seconds for a in approved.agents)
    )
    assert approved.aggregate_estimated_cost_usd == pytest.approx(sum(a.estimated_cost_usd for a in approved.agents))


def test_approving_an_optional_item_gives_it_to_the_agent(mixed_blueprint, claude_dir, project_root) -> None:
    (project_root / "backend" / "other.py").write_text("OPTIONAL CONTENT" * 50, encoding="utf-8")

    approved = apply_decisions(mixed_blueprint, _approve_all(mixed_blueprint, claude_dir), project_root, model=MODEL)

    main = approved.agents[0]
    assert "extra" in main.flight_path
    assert main.estimated_tokens > mixed_blueprint.agents[0].estimated_tokens
    assert approved.aggregate_estimated_tokens == sum(a.estimated_tokens for a in approved.agents)
    assert "OPTIONAL CONTENT" in build_user_message(approved.intent, main, {}, project_root)
    # An agent with no optional items is unchanged.
    assert approved.agents[1] == mixed_blueprint.agents[1]


def test_rejecting_an_optional_item_changes_nothing_the_agent_uses(mixed_blueprint, claude_dir, project_root) -> None:
    (project_root / "backend" / "other.py").write_text("OPTIONAL CONTENT", encoding="utf-8")
    decisions = _approve_all(mixed_blueprint, claude_dir, **{"main:extra": False})

    approved = apply_decisions(mixed_blueprint, decisions, project_root, model=MODEL)

    main = approved.agents[0]
    assert main.flight_path == mixed_blueprint.agents[0].flight_path
    assert approved.aggregate_estimated_tokens == mixed_blueprint.aggregate_estimated_tokens
    assert "OPTIONAL CONTENT" not in build_user_message(approved.intent, main, {}, project_root)


def test_reject_all_still_returns_a_plan(mixed_blueprint, claude_dir, project_root) -> None:
    decisions = [d.model_copy(update={"approved": False}) for d in _approve_all(mixed_blueprint, claude_dir)]

    approved = apply_decisions(mixed_blueprint, decisions, project_root, model=MODEL)

    assert approved.agents[0].flight_path == ["ctx"]
    assert approved.agents[1].flight_path == ["docs_noref"]
    assert approved.aggregate_estimated_tokens == sum(a.estimated_tokens for a in approved.agents)


@pytest.mark.parametrize(
    ("agent_id", "node_id"),
    [
        ("ghost", "code"),  # unknown agent
        ("main", "ghost"),  # unknown node
        ("worker", "code"),  # node exists, but on another agent
        ("main", "ctx"),  # claude_context: never an item
        ("worker", "docs_noref"),  # local_docs without a path: never an item
    ],
)
def test_stale_decision_keys_are_rejected(mixed_blueprint, claude_dir, project_root, agent_id, node_id) -> None:
    decisions = [*_approve_all(mixed_blueprint, claude_dir), PreflightDecision(agent_id=agent_id, node_id=node_id, approved=True)]

    with pytest.raises(PreflightValidationError):
        apply_decisions(mixed_blueprint, decisions, project_root, model=MODEL)


def test_missing_decision_is_rejected(mixed_blueprint, claude_dir, project_root) -> None:
    decisions = _approve_all(mixed_blueprint, claude_dir)[1:]

    with pytest.raises(PreflightValidationError):
        apply_decisions(mixed_blueprint, decisions, project_root, model=MODEL)


def test_duplicate_decision_is_rejected(mixed_blueprint, claude_dir, project_root) -> None:
    decisions = _approve_all(mixed_blueprint, claude_dir)
    decisions.append(decisions[0].model_copy(update={"approved": False}))

    with pytest.raises(PreflightValidationError):
        apply_decisions(mixed_blueprint, decisions, project_root, model=MODEL)


# --- gateway ----------------------------------------------------------------


@pytest.fixture
def launched() -> list:
    return []


@pytest.fixture
def api_client(claude_dir: Path, launched: list, make_fake_client):
    # Run start is exercised here only for decision validation: the launcher
    # records the dispatch instead of running it (see tests/engine/ for runs).
    app.dependency_overrides[get_claude_dir] = lambda: claude_dir
    app.dependency_overrides[get_checkpointer] = lambda: InMemorySaver()
    app.dependency_overrides[get_run_launcher] = lambda: launched.append
    app.dependency_overrides[get_anthropic_client] = lambda: make_fake_client()
    try:
        yield TestClient(app)
    finally:
        for dep in (get_claude_dir, get_checkpointer, get_run_launcher, get_anthropic_client):
            app.dependency_overrides.pop(dep, None)


def _start_run(api_client, plan_id: str, decisions) -> object:
    return api_client.post(
        "/api/runs",
        json={"plan_id": plan_id, "decisions": [d.model_dump() if hasattr(d, "model_dump") else d for d in decisions]},
    )


def test_checklist_endpoint(api_client, mixed_blueprint, claude_dir, fake_redis) -> None:
    add_grant(claude_dir, "file", "./backend/x.py")
    plan_id = save_plan(fake_redis, mixed_blueprint)

    response = api_client.post("/api/preflight/checklist", json={"plan_id": plan_id})

    assert response.status_code == 200
    groups = response.json()["agents"]
    assert [g["agent_id"] for g in groups] == ["main", "worker"]
    assert groups[0]["items"][0] == {
        "agent_id": "main",
        "node_id": "code",
        "kind": "file",
        "target": "backend/x.py",
        "sensitive": False,
        "outside_project": False,
        "unnamed": False,
        "required": True,
        "saved_grant": True,
        "pre_approved": True,
        "configured_server": False,
        "source_label": None,
        "source_detail": None,
        "scope": None,
        "status": None,
        "tools": [],
        "tools_truncated": False,
        "uses_credentials": False,
        "grant_name_only": False,
        "found_server": False,
        "capability": None,
        "reason": None,
        "description": None,
        "publisher": None,
        "repo_url": None,
        "version": None,
        "runs": None,
        "runs_locally": None,
        "setup_needs": [],
        "host": None,
        "version_note": None,
        "blocked_by_policy": False,
        # Story 4.3d.
        "official": None,
        "official_line": None,
        "recommended": False,
        "recommendation": None,
        "alternative_of": None,
        "needs_sign_in": False,
        "sign_in_note": None,
        # Story 4.3f.
        "sign_in_warning": None,
        # Story 4.3e.
        "access_need": None,
        "signup_url": None,
        "without_official": [],
        "not_offered": False,
        "not_offered_note": None,
        # Story 4.4.
        "custom_server": False,
        "key_note": None,
        "how_to_get": None,
        "falls_short": None,
        # Story 4.6.
        "try_tools": [],
        "inspector": None,
    }


def test_checklist_endpoint_ignores_a_browser_blueprint(api_client, mixed_blueprint) -> None:
    # The checklist only works from the stored plan: a blueprint body is a 422.
    response = api_client.post("/api/preflight/checklist", json=mixed_blueprint.model_dump())

    assert response.status_code == 422


def test_unknown_plan_is_404(api_client, mixed_blueprint, claude_dir) -> None:
    checklist = api_client.post("/api/preflight/checklist", json={"plan_id": "nope"})
    run = _start_run(api_client, "nope", [])

    for response in (checklist, run):
        assert response.status_code == 404
        assert response.json()["error_code"] == "preflight.plan_not_found"


def test_approve_endpoint_is_gone(api_client) -> None:
    assert api_client.post("/api/preflight/approve", json={}).status_code == 404


def test_run_start_applies_decisions_without_writing_grants(
    api_client, mixed_blueprint, claude_dir, fake_redis, launched
) -> None:
    plan_id = save_plan(fake_redis, mixed_blueprint)
    decisions = _approve_all(mixed_blueprint, claude_dir, **{"main:code": False})

    response = _start_run(api_client, plan_id, decisions)

    assert response.status_code == 200
    assert len(launched) == 1
    run = api_client.get(f"/api/runs/{response.json()['run_id']}").json()
    assert [a["agent_id"] for a in run["agents"]] == ["main", "worker"]
    assert all(a["status"] is None for a in run["agents"])
    # Per-run only: no grant was written.
    assert list_grants(claude_dir).grants == []


def test_run_start_stale_key_is_400(api_client, mixed_blueprint, claude_dir, fake_redis, launched) -> None:
    plan_id = save_plan(fake_redis, mixed_blueprint)
    decisions = [*_approve_all(mixed_blueprint, claude_dir), PreflightDecision(agent_id="ghost", node_id="x", approved=True)]

    response = _start_run(api_client, plan_id, decisions)

    assert response.status_code == 400
    assert response.json()["error_code"] == "preflight.invalid_decision"
    assert launched == []


# --- review follow-ups ------------------------------------------------------


def test_same_node_id_on_two_agents_rejects_only_one(make_node, project_root, claude_dir) -> None:
    (project_root / "shared.py").write_text("y" * 800, encoding="utf-8")
    shared = dict(source="codebase_file", source_ref="shared.py", required=True)
    blueprint = _blueprint(
        [
            _agent("main", [make_node("code", **shared), make_node("ctx", source="claude_context", required=True)]),
            _agent("worker", [make_node("code", **shared)], parent_id="main"),
        ],
        project_root,
    )
    decisions = [
        PreflightDecision(agent_id="main", node_id="code", approved=False),
        PreflightDecision(agent_id="worker", node_id="code", approved=True),
    ]

    approved = apply_decisions(blueprint, decisions, project_root, model=MODEL)

    assert [n.node_id for n in approved.agents[0].nodes] == ["ctx"]
    assert approved.agents[0].flight_path == ["ctx"]
    assert approved.agents[1] == blueprint.agents[1]
    assert approved.agents[1].flight_path == ["code"]


@pytest.mark.parametrize("source_ref", ["../outside.py", "sub/../../outside.py", "/etc/passwd"])
def test_file_outside_project_is_sensitive(make_node, project_root, claude_dir, source_ref) -> None:
    blueprint = _blueprint(
        [_agent("main", [make_node("f", source="local_docs", source_ref=source_ref, required=True)])]
    )

    item = _items(build_checklist(blueprint, claude_dir), "main")[0]

    assert item.sensitive is True
    assert item.outside_project is True
    assert item.pre_approved is False


def test_file_inside_project_via_dotdot_is_not_outside(make_node, project_root, claude_dir) -> None:
    blueprint = _blueprint(
        [_agent("main", [make_node("f", source="local_docs", source_ref="a/../b.md", required=True)])]
    )

    item = _items(build_checklist(blueprint, claude_dir), "main")[0]

    assert (item.sensitive, item.outside_project) == (False, False)


@pytest.mark.parametrize(
    "source_ref", ["config/.ENV", "certs/KEY.PEM", ".ssh/config", "home/.aws/config", "x/.GnuPG/pubring.kbx"]
)
def test_secret_names_and_dirs_are_sensitive(make_node, project_root, claude_dir, source_ref) -> None:
    blueprint = _blueprint(
        [_agent("main", [make_node("f", source="local_docs", source_ref=source_ref, required=True)])]
    )

    item = _items(build_checklist(blueprint, claude_dir), "main")[0]

    assert item.sensitive is True
    assert item.outside_project is False


def test_unnamed_mcp_gets_placeholder_and_is_never_pre_checked(make_node, project_root, claude_dir) -> None:
    add_grant(claude_dir, "mcp", "unnamed MCP server")
    blueprint = _blueprint(
        [_agent("main", [make_node("m", source="mcp", source_ref=None, topic="   ", required=True)])]
    )

    item = _items(build_checklist(blueprint, claude_dir), "main")[0]

    assert item.target == "unnamed MCP server"
    assert item.unnamed is True
    assert item.pre_approved is False


def _dup_agent_blueprint(make_node, project_root) -> DagBlueprint:
    node = make_node("code", source="local_docs", source_ref="a.md", required=True)
    return _blueprint([_agent("main", [node]), _agent("main", [node], parent_id="main")])


def _dup_node_blueprint(make_node, project_root) -> DagBlueprint:
    node = make_node("code", source="local_docs", source_ref="a.md", required=True)
    return _blueprint([_agent("main", [node, node])])


@pytest.mark.parametrize("factory", [_dup_agent_blueprint, _dup_node_blueprint])
def test_duplicate_ids_are_rejected(make_node, project_root, claude_dir, factory) -> None:
    blueprint = factory(make_node, project_root)

    with pytest.raises(PreflightValidationError):
        build_checklist(blueprint, claude_dir)
    with pytest.raises(PreflightValidationError):
        apply_decisions(blueprint, [], project_root, model=MODEL)


@pytest.mark.parametrize("factory", [_dup_agent_blueprint, _dup_node_blueprint])
def test_gateway_duplicate_ids_is_400(api_client, make_node, project_root, factory, fake_redis) -> None:
    plan_id = save_plan(fake_redis, factory(make_node, project_root))

    checklist = api_client.post("/api/preflight/checklist", json={"plan_id": plan_id})
    run = _start_run(api_client, plan_id, [])

    for response in (checklist, run):
        assert response.status_code == 400
        assert response.json()["error_code"] == "preflight.invalid_blueprint"


def test_gateway_missing_decision_is_400(api_client, mixed_blueprint, claude_dir, fake_redis) -> None:
    plan_id = save_plan(fake_redis, mixed_blueprint)
    decisions = _approve_all(mixed_blueprint, claude_dir)[1:]

    response = _start_run(api_client, plan_id, decisions)

    assert response.status_code == 400
    assert response.json()["error_code"] == "preflight.invalid_decision"


def test_gateway_duplicate_decision_is_400(api_client, mixed_blueprint, claude_dir, fake_redis) -> None:
    plan_id = save_plan(fake_redis, mixed_blueprint)
    decisions = _approve_all(mixed_blueprint, claude_dir)
    decisions.append(decisions[0])

    response = _start_run(api_client, plan_id, decisions)

    assert response.status_code == 400
    assert response.json()["error_code"] == "preflight.invalid_decision"
