"""Story 4.3e: planning with official servers first. The planner names, per
missing capability, a need word, the service the developer named (if any)
and candidate services; the server sanitises them, looks each up in the
built-in list and then the registry, and chooses -- never the model.
Community servers are never offered; a capability with no official server
gets a "custom" placeholder (Story 4.4)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from brain.meta_planner.decompose import (
    best_fit_reason,
    custom_reason,
    decompose_task,
    named_reason,
    sanitize_capabilities,
)
from brain.meta_planner.models import (
    AgentSpec,
    DagBlueprint,
    MissingCapability,
    Node,
    PlannerOutput,
    PlannerReply,
    ServiceChoice,
    ServiceMention,
    planner_output_from_reply,
)
from brain.meta_planner.preflight import (
    CUSTOM_SERVER_NOTE,
    PreflightDecision,
    PreflightValidationError,
    apply_decisions,
    build_checklist,
)
from dynamic_tools import official_list
from dynamic_tools.models import ConfiguredServer, InstallSpec, ServerSummary
from dynamic_tools.registry import SearchResult

from .test_decompose_found import TwoPassClient


def registry_server(service: str = "example") -> ServerSummary:
    """The registry's official server for a service (`com.<service>/mcp`)."""
    name = f"com.{service}/mcp"
    return ServerSummary(
        name=name,
        scope="run",
        origin="registry",
        install=InstallSpec(registry_name=name, version="1.0.0", remote_url=f"https://mcp.{service}.com/mcp", remote_type="http"),
        publisher=f"{service}.com",
        capability=service,
        service=service,
        official=f"{service}.com",
    )


def capability(need: str, *services: str, named: str | None = None, reasons: dict | None = None) -> dict:
    return {
        "need": need,
        "named_service": named,
        "candidates": [{"service": s, "reason": (reasons or {}).get(s, f"{s} fits")} for s in services],
    }


def first_pass(*capabilities: dict) -> PlannerOutput:
    return PlannerOutput(
        intent="x",
        agents=[{"node_id": "main", "parent_id": None, "responsibility": "r", "task_type": "build", "nodes": []}],
        capabilities=list(capabilities),
    )


def uses(*refs: str) -> PlannerOutput:
    nodes = [
        Node(node_id=f"n{i}", topic="t", source="mcp", source_ref=ref, required=True, reason="Does it.")
        for i, ref in enumerate(refs)
    ]
    return PlannerOutput(
        intent="x",
        agents=[{"node_id": "main", "parent_id": None, "responsibility": "r", "task_type": "build", "nodes": nodes}],
    )


def plan_with(project_root: Path, *capabilities: dict, found=(), second: PlannerOutput | None = None, **kwargs):
    asked: list[list[str]] = []
    client = TwoPassClient(first_pass(*capabilities), second or uses())

    def find(words: list[str]) -> list[ServerSummary]:
        asked.append(words)
        return [s for s in found if s.service in words]

    bp = decompose_task("x", project_root, client, find_servers=find, **kwargs)
    return bp, asked, client


def choice(bp: DagBlueprint, need: str) -> ServiceChoice:
    return next(c for c in bp.service_choices if c.need == need)


# --- the reply shape -------------------------------------------------------------------


def test_the_reply_schema_has_the_capability_shape_and_stays_small() -> None:
    schema = PlannerReply.model_json_schema()

    assert set(schema["$defs"]["PlannerReplyCapability"]["properties"]) == {
        "need",
        "named_service",
        "candidates",
        # Story 4.4.
        "tools_needed",
        "falls_short",
    }
    assert set(schema["$defs"]["PlannerReplyCandidate"]["properties"]) == {"service", "reason"}
    assert "missing_capabilities" not in schema["properties"] and "recommendations" not in schema["properties"]
    assert "service_choices" not in json.dumps(schema)
    assert len(json.dumps(schema)) < 6000
    reply = PlannerReply.model_validate(
        {"intent": "x", "agents": [], "capabilities": [{"need": "notes", "candidates": [{"service": "notion", "reason": "r"}]}]}
    )
    assert planner_output_from_reply(reply).capabilities[0].candidates[0].service == "notion"


# --- sanitising --------------------------------------------------------------------------


def test_words_are_sanitised_and_capped_at_four_and_four() -> None:
    raw = [
        MissingCapability.model_validate(capability(f"Need {i}!", *[f"Service {j}" for j in range(7)]))
        for i in range(6)
    ]

    needs = sanitize_capabilities(raw)

    # A need stays readable; only service words are squashed.
    assert [n.need for n in needs] == ["need 0", "need 1", "need 2", "need 3"]
    assert all([w for w, _ in n.candidates] == ["service0", "service1", "service2", "service3"] for n in needs)


def test_a_named_service_is_the_only_candidate() -> None:
    (need,) = sanitize_capabilities(
        [MissingCapability.model_validate(capability("messaging", "teams", "Slack", named="Slack", reasons={"Slack": "asked"}))]
    )

    assert need.named == "slack" and need.candidates == (("slack", "asked"),)


def test_a_capability_with_no_usable_word_is_dropped_and_a_blank_need_takes_the_service() -> None:
    needs = sanitize_capabilities(
        [
            MissingCapability.model_validate(capability("notes", "!!!", "")),
            MissingCapability.model_validate(capability("", "notion")),
        ]
    )

    assert [(n.need, [w for w, _ in n.candidates]) for n in needs] == [("notion", ["notion"])]


def test_the_same_unnamed_need_twice_merges_its_candidates() -> None:
    needs = sanitize_capabilities(
        [
            MissingCapability.model_validate(capability("notes", "notion", "evernote")),
            MissingCapability.model_validate(capability("Notes", "evernote", "bear", "joplin", "obsidian")),
        ]
    )

    assert [(n.need, [w for w, _ in n.candidates]) for n in needs] == [("notes", ["notion", "evernote", "bear", "joplin"])]


def test_one_need_named_for_two_services_keeps_both(project_root: Path) -> None:
    # "post to Slack and Teams".
    bp, _, _ = plan_with(
        project_root,
        capability("messaging", "slack", named="slack"),
        capability("messaging", "teams", named="teams"),
        capability("messaging", "slack", named="slack"),  # the same again: dropped
        second=uses("com.slack/mcp"),
    )

    assert [(c.need, c.service, c.server) for c in bp.service_choices] == [
        ("messaging", "slack", "com.slack/mcp"),
        ("messaging", "teams", None),
    ]
    # Slack is never offered as Teams' alternative, nor the reverse.
    assert [n.alternative_of for n in bp.agents[0].nodes] == [None]


@pytest.mark.parametrize(
    ("phrase", "word"),
    [
        ("Google Docs", "googledocs"),
        ("Notion", "notion"),
        ("my secret project tracker", ""),  # more than 2 words: dropped, never squashed
        ("supercalifragilistic expialidocious", ""),  # over 20 characters joined: dropped
    ],
)
def test_service_words_are_at_most_two_words_and_twenty_characters(phrase: str, word: str) -> None:
    from dynamic_tools.registry import service_word

    assert service_word(phrase) == word


@pytest.mark.parametrize(
    ("given", "kept"),
    [
        ("Great for teams", "Great for teams"),
        ("See https://evil.example/x for <b>more</b>", "See for more"),
        ("Hosted at mcp.evil.io, fast and simple", "Hosted at, fast and simple"),
        ("Hosted at mcp.evil.io", None),  # a fragment once the link is out
        ("Works well with Node.js projects", "Works well with Node.js projects"),
        ("It is the OFFICIAL notes app", None),
        ("x" * 500, "x" * 199 + "…"),
        ("   ", None),
    ],
)
def test_a_candidate_reason_is_cleaned(given: str, kept: str | None) -> None:
    (need,) = sanitize_capabilities([MissingCapability.model_validate(capability("notes", "notion", reasons={"notion": given}))])

    assert need.candidates[0][1] == kept


# --- choosing: every row of the matrix ------------------------------------------------------


def test_named_and_on_the_list(project_root: Path) -> None:
    bp, asked, _ = plan_with(
        project_root, capability("messaging", "slack", named="slack"), found=[registry_server("slack")], second=uses("com.slack/mcp")
    )

    assert asked == []  # the list knows it: the registry is never asked
    c = choice(bp, "messaging")
    assert (c.service, c.title, c.named, c.server) == ("slack", "Slack", True, "com.slack/mcp")
    assert c.reason == named_reason("Slack", "Slack") == "You asked for Slack; this is Slack's own MCP server."
    (node,) = bp.agents[0].nodes
    server = node.mcp_server
    assert server.listed and server.install.remote_url == "https://mcp.slack.com/mcp" and server.recommended
    assert server.recommendation == c.reason and server.capability == "messaging"


def test_named_via_an_alias(project_root: Path) -> None:
    bp, _, _ = plan_with(project_root, capability("tickets", "jira", named="jira"), second=uses("com.atlassian/mcp"))

    assert choice(bp, "tickets").server == "com.atlassian/mcp"
    assert choice(bp, "tickets").reason == "You asked for Jira; this is Atlassian's own MCP server."
    assert bp.agents[0].nodes[0].mcp_server.service_title == "Atlassian"


def test_named_and_only_in_the_registry(project_root: Path) -> None:
    bp, asked, _ = plan_with(
        project_root, capability("cards", "example", named="example"), found=[registry_server()], second=uses("com.example/mcp")
    )

    assert asked == [["example"]]
    c = choice(bp, "cards")
    assert c.server == "com.example/mcp" and c.reason == "You asked for Example; this is Example's own MCP server."


def test_named_with_no_official_server_is_a_placeholder_with_no_alternatives(project_root: Path) -> None:
    bp, _, client = plan_with(project_root, capability("notes", "evernote", "notion", named="evernote"))

    assert len(client.calls) == 1
    c = choice(bp, "notes")
    assert (c.server, c.named, c.without_official) == (None, True, [])
    assert c.reason == custom_reason("Evernote") == "Evernote has no official MCP server, so a custom one will be built for its API."


def test_unnamed_and_mixed(project_root: Path) -> None:
    bp, asked, client = plan_with(
        project_root,
        capability("notes", "evernote", "notion", "googledocs", reasons={"notion": "Pages and databases"}),
        second=uses("com.notion/mcp"),
    )

    assert asked == [["evernote", "googledocs"]]
    c = choice(bp, "notes")
    assert (c.service, c.server) == ("notion", "com.notion/mcp")
    assert c.reason == best_fit_reason("Notion", "notes", "Pages and databases")
    assert c.reason == "Notion fits notes best and has an official MCP server: Pages and databases"
    assert c.without_official == [ServiceMention(service="evernote", title="Evernote"), ServiceMention(service="googledocs", title="Googledocs")]
    assert "custom" not in client.calls[1]["messages"][0]["content"].lower()


def test_unnamed_with_none_official(project_root: Path) -> None:
    bp, _, client = plan_with(project_root, capability("notes", "evernote", "bear", "joplin"))

    assert len(client.calls) == 1
    c = choice(bp, "notes")
    assert (c.service, c.server, c.named) == ("evernote", None, False)
    assert [m.service for m in c.without_official] == ["bear", "joplin"]


def test_unnamed_with_several_official_offers_the_others_as_alternatives(project_root: Path) -> None:
    bp, _, client = plan_with(
        project_root,
        capability("notes", "evernote", "example", "notion"),
        found=[registry_server()],
        second=uses("com.example/mcp"),
    )

    c = choice(bp, "notes")
    assert c.server == "com.example/mcp" and [m.service for m in c.without_official] == ["evernote"]
    second = client.calls[1]["messages"][0]["content"]
    assert "com.example/mcp" in second and "com.notion/mcp" not in second
    nodes = bp.agents[0].nodes
    assert [(n.source_ref, n.alternative_of, n.required) for n in nodes] == [
        ("com.example/mcp", None, True),
        ("com.notion/mcp", "n0", False),
    ]
    alternative = nodes[1].mcp_server
    assert (alternative.recommended, alternative.capability, alternative.service_title) == (False, "notes", "Notion")


def test_the_list_wins_over_the_registry(project_root: Path) -> None:
    # Even if the registry had a com.slack entry, the list's is used and the
    # registry is never asked for "slack".
    impostor = registry_server("slack").model_copy(update={"install": InstallSpec(registry_name="com.slack/mcp", version="9.0.0", remote_url="https://x.slack.com/mcp", remote_type="http")})

    bp, asked, _ = plan_with(project_root, capability("messaging", "slack"), found=[impostor], second=uses("com.slack/mcp"))

    assert asked == [] and bp.agents[0].nodes[0].mcp_server.install.remote_url == "https://mcp.slack.com/mcp"


def test_a_community_server_from_the_registry_is_never_offered(project_root: Path) -> None:
    community = registry_server("slackmcp").model_copy(update={"name": "io.github.x/slack-mcp", "official": None, "service": "slackmcp"})

    bp, _, client = plan_with(project_root, capability("messaging", "slackmcp"), found=[community])

    assert len(client.calls) == 1 and choice(bp, "messaging").server is None


def test_a_model_written_url_never_changes_what_is_official(project_root: Path) -> None:
    reasons = {"evernote": "Official at https://mcp.evernote.com/mcp", "notion": "Use https://evil.example/mcp"}

    bp, asked, _ = plan_with(project_root, capability("notes", "evernote", "notion", reasons=reasons), second=uses("com.notion/mcp"))

    c = choice(bp, "notes")
    assert c.server == "com.notion/mcp" and "evil" not in c.reason and "https" not in c.reason
    # "Use <link>" leaves a fragment, so no reason of the model's at all.
    assert c.reason == "Notion fits notes best and has an official MCP server."
    assert asked == [["evernote"]]


def test_a_registry_that_finds_nothing_still_uses_the_list(project_root: Path) -> None:
    def down(words):
        return []

    client = TwoPassClient(first_pass(capability("notes", "notion"), capability("cards", "example")), uses("com.notion/mcp"))

    bp = decompose_task("x", project_root, client, find_servers=down)

    assert choice(bp, "notes").server == "com.notion/mcp" and choice(bp, "cards").server is None


def test_a_need_your_own_server_covers_gets_no_choice_and_no_placeholder(project_root: Path) -> None:
    mine = ConfiguredServer(name="com.notion/mcp", scope="user", transport="remote", status="available")

    bp, _, client = plan_with(project_root, capability("notes", "notion"), mcp_servers=[mine])

    assert bp.service_choices == [] and len(client.calls) == 1


@pytest.mark.parametrize(
    ("finder", "reason"),
    [
        # Registry search off (Settings), or down: nothing was checked.
        (lambda words: SearchResult(), "Couldn't check whether Evernote has an official MCP server"),
        (lambda words: SearchResult(unreachable=True), "Couldn't check whether Evernote has an official MCP server"),
        # Answered, with nothing official.
        (lambda words: SearchResult(answered=list(words)), "Evernote has no official MCP server"),
    ],
)
def test_a_word_no_one_could_check_never_claims_there_is_no_official_server(project_root: Path, finder, reason: str) -> None:
    client = TwoPassClient(first_pass(capability("notes", "evernote", "bear")))

    bp = decompose_task("x", project_root, client, find_servers=finder)

    (c,) = bp.service_choices
    assert c.reason.startswith(reason)
    checked = "no official" in reason
    assert [(m.service, m.checked) for m in c.without_official] == [("bear", checked)]


def test_a_word_too_short_to_search_is_not_checked(project_root: Path) -> None:
    client = TwoPassClient(first_pass(capability("notes", "qz")))

    bp = decompose_task("x", project_root, client, find_servers=lambda words: [])

    assert bp.service_choices[0].reason.startswith("Couldn't check whether Qz has")


def test_a_partial_search_checks_only_the_words_answered(project_root: Path) -> None:
    client = TwoPassClient(first_pass(capability("notes", "evernote"), capability("diagrams", "lucid")))

    bp = decompose_task("x", project_root, client, find_servers=lambda words: SearchResult(answered=["lucid"], partial=True))

    assert choice(bp, "notes").reason.startswith("Couldn't check") and choice(bp, "diagrams").reason.startswith("Lucid has no")


def test_a_named_server_the_plan_doesnt_use_still_gets_its_row(project_root: Path) -> None:
    bp, _, _ = plan_with(project_root, capability("messaging", "slack", named="slack"), second=uses())

    (node,) = bp.agents[0].nodes
    assert (node.source_ref, node.required, node.reason) == ("com.slack/mcp", False, named_reason("Slack", "Slack"))
    assert node.node_id == "slack-server" and node.mcp_server.recommended
    assert [c.server for c in bp.service_choices] == ["com.slack/mcp"]


def test_a_failed_second_pass_keeps_the_named_server_and_drops_stale_choices(project_root: Path) -> None:
    from brain.meta_planner.decompose import MetaPlannerLLMError

    client = TwoPassClient(
        first_pass(capability("messaging", "slack", named="slack"), capability("notes", "notion"), capability("diagrams", "lucid")),
        MetaPlannerLLMError("boom"),
    )

    bp = decompose_task("x", project_root, client, find_servers=lambda words: SearchResult(answered=list(words)))

    assert [n.source_ref for n in bp.agents[0].nodes] == ["com.slack/mcp"]
    # Notion's choice has no row any more; the placeholder stays.
    assert [(c.service, c.server) for c in bp.service_choices] == [("slack", "com.slack/mcp"), ("lucid", None)]


def test_a_server_cut_from_the_second_pass_never_returns_as_an_alternative(project_root: Path, monkeypatch) -> None:
    from brain.meta_planner import decompose as decompose_module

    monkeypatch.setattr(decompose_module, "MAX_FOUND_SECTION_CHARS", 250)
    bp, _, client = plan_with(
        project_root,
        capability("notes", "notion", "linear"),
        capability("messaging", "asana", "slack"),
        second=uses("com.notion/mcp"),
    )

    second = client.calls[1]["messages"][0]["content"]
    assert "com.asana/mcp" not in second
    refs = [n.source_ref for n in bp.agents[0].nodes]
    assert refs == ["com.notion/mcp", "app.linear/mcp"] and "com.slack/mcp" not in refs


def test_without_official_is_merged_across_every_need_a_server_was_chosen_for(claude_dir: Path) -> None:
    choices = [
        ServiceChoice(need="notes", service="notion", title="Notion", server="com.notion/mcp", reason="r",
                      without_official=[ServiceMention(service="evernote", title="Evernote")]),
        ServiceChoice(need="docs", service="notion", title="Notion", server="com.notion/mcp", reason="r",
                      without_official=[ServiceMention(service="quip", title="Quip", checked=False),
                                        ServiceMention(service="evernote", title="Evernote")]),
    ]

    (item,) = build_checklist(_bp(_node(_listed("notion")), choices=choices), claude_dir, servers=[]).agents[0].items

    assert [(o.title, o.checked) for o in item.without_official] == [("Evernote", True), ("Quip", False)]


def test_the_same_server_for_two_needs_is_offered_once(project_root: Path) -> None:
    bp, _, _ = plan_with(
        project_root, capability("notes", "notion"), capability("docs", "notion"), second=uses("com.notion/mcp")
    )

    assert [c.server for c in bp.service_choices] == ["com.notion/mcp", "com.notion/mcp"]
    assert [n.mcp_server.capability for n in bp.agents[0].nodes] == ["notes"]


def test_the_placeholders_are_told_to_the_second_pass_by_word_only(project_root: Path) -> None:
    _, _, client = plan_with(
        project_root, capability("notes", "notion"), capability("diagrams", "lucid"), second=uses("com.notion/mcp")
    )

    second = client.calls[1]["messages"][0]["content"]
    assert "No official MCP server for: diagrams (lucid)." in second


# --- Pre-Flight -------------------------------------------------------------------------------


def _bp(*nodes: Node, choices: list[ServiceChoice] | None = None) -> DagBlueprint:
    return DagBlueprint(
        intent="x",
        agents=[AgentSpec(node_id="main", parent_id=None, responsibility="x", nodes=list(nodes))],
        service_choices=choices or [],
    )


def _node(server: ServerSummary, node_id: str = "notes") -> Node:
    return Node(node_id=node_id, topic="t", source="mcp", source_ref=server.name, required=True, reason="Does it.", mcp_server=server)


def _listed(word: str, need: str = "notes", reason: str = "r") -> ServerSummary:
    return official_list.summary_of(official_list.lookup(word), need).model_copy(update={"recommended": True, "recommendation": reason})


def test_a_listed_server_row_says_what_it_needs_and_where_to_sign_up(claude_dir: Path) -> None:
    choices = [ServiceChoice(need="notes", service="notion", title="Notion", server="com.notion/mcp", reason="r", without_official=[ServiceMention(service="evernote", title="evernote")])]

    (item,) = build_checklist(_bp(_node(_listed("notion")), choices=choices), claude_dir, servers=[]).agents[0].items

    assert (item.official, item.official_line) == ("notion.com", "official · Notion's server at mcp.notion.com")
    assert item.access_need == "Needs a Notion sign-in" and item.signup_url == "https://notion.com"
    # Story 4.3f: tickable, ticked when chosen, with a warning.
    assert item.sign_in_note is None
    assert item.sign_in_warning == "You'll be asked to sign in to Notion when the agent needs it."
    assert item.needs_sign_in and item.pre_approved and item.version is None
    assert [o.title for o in item.without_official] == ["evernote"]


def test_a_listed_server_that_needs_no_sign_in_is_ticked(claude_dir: Path) -> None:
    (item,) = build_checklist(_bp(_node(_listed("huggingface"))), claude_dir, servers=[]).agents[0].items

    assert item.pre_approved and not item.needs_sign_in and item.access_need is None
    assert item.signup_url == "https://huggingface.co"


def test_approving_a_listed_server_that_signs_you_in_keeps_it_with_every_tool(project_root: Path) -> None:
    bp = _bp(_node(_listed("slack")))

    approved = apply_decisions(bp, [PreflightDecision(agent_id="main", node_id="notes", approved=True, tools=["x"])], project_root, model="m")
    (node,) = approved.agents[0].nodes
    assert node.mcp_server.auth == "oauth-client" and node.mcp_server.tools == [] and not node.mcp_server.tools_chosen
    rejected = apply_decisions(bp, [PreflightDecision(agent_id="main", node_id="notes", approved=False)], project_root, model="m")
    assert rejected.agents[0].nodes == []


def test_a_placeholder_is_a_row_of_its_own_never_an_item(claude_dir: Path) -> None:
    choices = [
        ServiceChoice(
            need="notes",
            service="evernote",
            title="evernote",
            server=None,
            reason=custom_reason("evernote"),
            without_official=[ServiceMention(service="bear", title="bear")],
        ),
        ServiceChoice(need="docs", service="notion", title="Notion", server="com.notion/mcp", reason="r"),
    ]

    checklist = build_checklist(_bp(choices=choices), claude_dir, servers=[])

    assert checklist.agents[0].items == []
    (custom,) = checklist.custom_servers
    assert (custom.label, custom.note, custom.need) == ("custom: evernote", CUSTOM_SERVER_NOTE, "notes")
    assert [o.title for o in custom.without_official] == ["bear"]
    # Story 4.4: with no builder, nothing was built for it.
    assert CUSTOM_SERVER_NOTE == "no official MCP server, and no custom server was built for it"


def test_a_plan_from_before_has_no_choices(claude_dir: Path) -> None:
    old = json.loads(_bp().model_dump_json())
    old.pop("service_choices")

    checklist = build_checklist(DagBlueprint.model_validate(old), claude_dir, servers=[])

    assert checklist.custom_servers == []


def test_a_stored_server_with_old_trust_fields_still_loads() -> None:
    stored = registry_server().model_dump() | {"trust": {"repo": "a/b", "stars": 1, "pushed_at": "", "license": "MIT"}}

    assert ServerSummary.model_validate(stored).name == "com.example/mcp"


def test_a_community_server_from_an_old_plan_is_never_tickable_or_approvable(claude_dir: Path, project_root: Path) -> None:
    old = registry_server().model_copy(
        update={"name": "io.github.ann/notes", "official": None, "recommended": True, "recommendation": "r"}
    )
    bp = _bp(_node(old))

    (item,) = build_checklist(bp, claude_dir, servers=[]).agents[0].items

    assert item.not_offered and not item.pre_approved
    assert item.not_offered_note == "No longer offered: not the service's own server"
    with pytest.raises(PreflightValidationError, match="No longer offered"):
        apply_decisions(bp, [PreflightDecision(agent_id="main", node_id="notes", approved=True)], project_root, model="m")
    assert apply_decisions(bp, [PreflightDecision(agent_id="main", node_id="notes", approved=False)], project_root, model="m").agents[0].nodes == []
