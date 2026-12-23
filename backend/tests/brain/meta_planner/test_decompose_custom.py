"""Story 4.4: planning builds a custom MCP server where a service has no
official one, or where one of your servers falls short, and Pre-Flight
offers it unticked, labelled "custom: built with FastMCP · calls <host>".
The builder here is a stand-in (no Claude call, no process); the real one
is tested in `tests/dynamic_tools/test_custom_build.py` and through the
gateway in `tests/api/test_custom_planning.py`."""

from __future__ import annotations

from pathlib import Path

from brain.meta_planner.decompose import (
    CUSTOM_DATA_FENCE,
    decompose_task,
    falls_short_of,
    missing_phrase,
    tools_needed_of,
)
from brain.meta_planner.models import FallsShort, Node
from brain.meta_planner.preflight import (
    CUSTOM_OFF_NOTE,
    PreflightDecision,
    apply_decisions,
    build_checklist,
)
from dynamic_tools.custom import build
from dynamic_tools.custom.spec import CustomSpec
from dynamic_tools.models import ConfiguredServer, ServerTool

from .test_decompose_found import TwoPassClient, plan

PLAN = "abcdefabcdef0123"


def spec(**update) -> CustomSpec:
    data = {
        "base_url": "https://api.evernote.com/v1",
        "docs_url": "https://dev.evernote.com/doc",
        "auth": {
            "kind": "header",
            "name": "Authorization",
            "prefix": "Bearer ",
            "how_to_get": "Create a developer token in your account settings.",
            "signup_url": "https://dev.evernote.com",
        },
        "tools": [
            {"name": "search_notes", "description": "Search notes.", "method": "GET", "path": "/notes", "params": []},
            {"name": "create_note", "description": "Create a note.", "method": "POST", "path": "/notes", "params": []},
        ],
    }
    data.update(update)
    return CustomSpec.model_validate(data)


class Builder:
    """A stand-in for `custom.build.build_all`: records the requests."""

    def __init__(self, *, fail: str | None = None, spec_: CustomSpec | None = None) -> None:
        self.requests: list[build.CustomRequest] = []
        self.fail = fail
        self.spec = spec_ or spec()

    def __call__(self, requests: list[build.CustomRequest]) -> list[build.CustomOutcome]:
        self.requests.extend(requests)
        out = []
        for request in requests:
            if self.fail:
                out.append(build.CustomOutcome(request, problem=self.fail))
            else:
                name = build.name_for(request.service, [])
                out.append(build.CustomOutcome(request, server=build.summary_of(request, self.spec, PLAN, name)))
        return out


def capability(need: str, *services: str, named: str | None = None, tools=(), falls_short=None) -> dict:
    return {
        "need": need,
        "named_service": named,
        "candidates": [{"service": s, "reason": f"{s} fits"} for s in services],
        "tools_needed": list(tools),
        "falls_short": falls_short,
    }


def uses(*refs: str) -> object:
    return plan(*[Node(node_id=f"n{i}", topic="notes", source="mcp", source_ref=r, required=True, reason="Saves notes.") for i, r in enumerate(refs)])


def evernote(project_root: Path, second=None, **kwargs):
    builder = kwargs.pop("builder", None) or Builder()
    client = TwoPassClient(
        plan(capabilities=[capability("notes", "evernote", named="evernote", tools=["Create Note", "search <b>notes</b>"])]),
        second if second is not None else uses("custom-evernote"),
    )
    bp = decompose_task(
        "save my meeting notes from Bob's repo to Evernote", project_root, client, find_servers=lambda w: [], build_custom=builder, **kwargs
    )
    return bp, client, builder


def item_of(bp, project_root: Path, servers=()):
    checklist = build_checklist(bp, project_root / ".claude", servers=list(servers))
    return checklist, [i for g in checklist.agents for i in g.items]


# --- building --------------------------------------------------------------------


def test_a_named_service_with_no_official_server_gets_a_custom_server(project_root: Path) -> None:
    bp, client, builder = evernote(project_root)

    (request,) = builder.requests
    # Only the sanitised words: never the intent.
    assert (request.service, request.title, request.need) == ("evernote", "Evernote", "notes")
    assert request.tools_needed == ("create note", "search b notes b")
    assert request.reason == "Evernote has no official MCP server, so this app built a custom one for its API with FastMCP."
    # The second pass is shown the custom server, fenced as model-written data.
    second = client.calls[1]["messages"][0]["content"]
    assert f"<<<{CUSTOM_DATA_FENCE}" in second and "custom-evernote (custom, calls api.evernote.com)" in second
    assert "create_note (can make changes): Create a note." in second and "search_notes (read-only)" in second
    assert "don't plan on using one now" not in second
    (node,) = bp.agents[0].nodes
    assert node.mcp_server.origin == "custom" and node.mcp_server.custom.host == "api.evernote.com"
    (choice,) = bp.service_choices
    assert choice.custom_server == "custom-evernote" and choice.custom_problem is None


def test_the_pre_flight_row_is_unticked_labelled_and_lists_its_tools(project_root: Path) -> None:
    bp, _, _ = evernote(project_root)

    checklist, (item,) = item_of(bp, project_root)

    assert checklist.custom_servers == []  # the placeholder is replaced
    assert item.custom_server and not item.found_server and not item.configured_server
    assert (item.source_label, item.source_detail) == ("custom: built with FastMCP", "calls api.evernote.com")
    assert item.pre_approved is False and item.required
    assert [(t.name, t.can_make_changes) for t in item.tools] == [("search_notes", False), ("create_note", True)]
    assert item.key_note == "You'll be asked for an Evernote API key when the agent needs it"
    assert item.how_to_get == "Create a developer token in your account settings."
    assert item.signup_url == "https://dev.evernote.com" and item.host == "api.evernote.com"
    assert [n.name for n in item.setup_needs] == ["CUSTOM_API_KEY"]
    assert item.recommendation.startswith("Evernote has no official MCP server, so this app built")
    assert item.reason == "Saves notes." and item.falls_short is None


def test_a_keyless_api_has_no_key_note(project_root: Path) -> None:
    bp, _, _ = evernote(project_root, builder=Builder(spec_=spec(auth={"kind": "none"}, docs_url=None)))

    _, (item,) = item_of(bp, project_root)

    assert item.key_note is None and item.how_to_get is None and item.setup_needs == [] and item.signup_url is None


def test_approving_it_keeps_its_spec_and_tools(project_root: Path) -> None:
    bp, _, _ = evernote(project_root)

    approved = apply_decisions(
        bp, [PreflightDecision(agent_id="main", node_id="n0", approved=True)], project_root, model="claude-opus-4-1"
    )

    server = approved.agents[0].nodes[0].mcp_server
    assert server.custom == bp.agents[0].nodes[0].mcp_server.custom and not server.tools_chosen


def test_a_custom_server_the_second_pass_leaves_out_still_has_a_row(project_root: Path) -> None:
    bp, _, _ = evernote(project_root, second=plan())

    (node,) = bp.agents[0].nodes
    assert node.mcp_server.name == "custom-evernote" and node.required is False
    assert node.reason.startswith("Evernote has no official MCP server")


def test_a_failed_second_pass_still_gives_it_a_row(project_root: Path) -> None:
    from brain.meta_planner.decompose import MetaPlannerLLMError

    bp, _, _ = evernote(project_root, second=MetaPlannerLLMError("down"))

    assert [n.mcp_server.name for n in bp.agents[0].nodes] == ["custom-evernote"]


def test_a_failed_build_keeps_the_placeholder_with_why(project_root: Path) -> None:
    bp, client, _ = evernote(project_root, builder=Builder(fail="base_url must use https"), second=plan())

    checklist, items = item_of(bp, project_root)

    assert items == [] and len(client.calls) == 1
    (placeholder,) = checklist.custom_servers
    assert placeholder.note == "Couldn't build a custom server for Evernote: base_url must use https"
    assert placeholder.reason == "Evernote has no official MCP server."


def test_with_the_setting_off_nothing_is_built(project_root: Path) -> None:
    builder = Builder()
    bp, client, _ = evernote(project_root, builder=builder, custom_off=True, second=plan())

    checklist, items = item_of(bp, project_root)

    assert builder.requests == [] and len(client.calls) == 1 and items == []
    (placeholder,) = checklist.custom_servers
    assert placeholder.note == CUSTOM_OFF_NOTE == "Building custom servers is off in Settings"


def test_a_builder_that_raises_is_a_failed_build(project_root: Path) -> None:
    def boom(requests):
        raise RuntimeError("no")

    bp, _, _ = evernote(project_root, builder=boom, second=plan())

    (placeholder,) = build_checklist(bp, project_root / ".claude", servers=[]).custom_servers
    assert placeholder.note == "Couldn't build a custom server for Evernote: the build failed"


def test_an_official_server_needs_no_custom_one(project_root: Path) -> None:
    builder = Builder()
    client = TwoPassClient(plan(capabilities=[capability("notes", "notion", named="notion")]), uses("com.notion/mcp"))

    decompose_task("x", project_root, client, find_servers=lambda w: [], build_custom=builder)

    assert builder.requests == []


# --- falls short ----------------------------------------------------------------


GITHUB = ConfiguredServer(
    name="github", scope="user", transport="local", status="available", tools=[ServerTool(name="search_issues")]
)


def test_falls_short_is_kept_only_for_your_own_servers_and_cleaned() -> None:
    raw = FallsShort(server="GitHub", missing="list <b>workflow</b> runs, see https://docs.github.com/x")

    assert falls_short_of(raw, {"github"}) == FallsShort(server="github", missing="list workflow runs, see")
    assert falls_short_of(raw, {"gitlab"}) is None
    assert falls_short_of(FallsShort(server="github", missing="<>"), {"github"}) is None
    assert missing_phrase("x" * 300) == "x" * 119 + "…"
    assert tools_needed_of(["A", "a", "B!", 3, "c", "d", "e", "f"]) == ("a", "b", "c", "d", "e")


def test_a_server_of_yours_that_falls_short_gets_a_custom_server_beside_it(project_root: Path) -> None:
    builder = Builder(spec_=spec(base_url="https://api.github.com"))
    falls = {"server": "github", "missing": "list workflow runs"}
    client = TwoPassClient(
        plan(capabilities=[capability("ci", "github", named="github", tools=["list workflow runs"], falls_short=falls)]),
        uses("github", "custom-github"),
    )

    bp = decompose_task("x", project_root, client, mcp_servers=[GITHUB], find_servers=lambda w: [], build_custom=builder)

    (request,) = builder.requests
    assert request.reason == (
        "Your github server has no list workflow runs, so this app built a custom one for GitHub's API with FastMCP."
    )
    checklist, items = item_of(bp, project_root, [GITHUB])
    by_target = {i.target: i for i in items}
    # Your server stays in the plan; you can tick either or both.
    assert by_target["github"].configured_server and by_target["github"].pre_approved
    custom = by_target["custom-github"]
    assert custom.custom_server and not custom.pre_approved
    assert custom.falls_short == "Your github server was passed over: it has no list workflow runs"
    assert (custom.source_label, custom.source_detail) == ("custom: built with FastMCP", "calls api.github.com")
    assert checklist.custom_servers == []


def test_falls_short_with_no_custom_server_still_says_why(project_root: Path) -> None:
    falls = {"server": "github", "missing": "list workflow runs"}
    client = TwoPassClient(
        plan(capabilities=[capability("ci", "github", named="github", falls_short=falls)]), uses("github")
    )

    bp = decompose_task(
        "x", project_root, client, mcp_servers=[GITHUB], find_servers=lambda w: [], build_custom=Builder(fail="no spec")
    )

    checklist, _ = item_of(bp, project_root, [GITHUB])
    (placeholder,) = checklist.custom_servers
    assert placeholder.falls_short == "Your github server was passed over: it has no list workflow runs"
    assert placeholder.note == "Couldn't build a custom server for GitHub: no spec"


def test_falls_short_naming_a_server_you_dont_have_is_ignored(project_root: Path) -> None:
    builder = Builder()
    falls = {"server": "gitlab", "missing": "pipelines"}
    client = TwoPassClient(plan(capabilities=[capability("ci", "github", named="github", falls_short=falls)]), plan())

    decompose_task("x", project_root, client, mcp_servers=[GITHUB], find_servers=lambda w: [], build_custom=builder)

    # GitHub's own server (the built-in list) is offered, as in 4.3e.
    assert builder.requests == []


# --- review patches -----------------------------------------------------------------


def test_falls_short_drops_an_official_server_named_like_yours(project_root: Path) -> None:
    # GitHub's own server is on the built-in list; your github server falls
    # short, so only the custom one is offered for it.
    falls = {"server": "github", "missing": "list workflow runs"}
    client = TwoPassClient(
        plan(capabilities=[capability("ci", "github", named="github", falls_short=falls)]), uses("github", "custom-github")
    )

    bp = decompose_task(
        "x", project_root, client, mcp_servers=[GITHUB], find_servers=lambda w: [],
        build_custom=Builder(spec_=spec(base_url="https://api.github.com")),
    )

    targets = [n.mcp_server.name for n in bp.agents[0].nodes]
    assert "com.github/mcp" not in targets and "com.github/mcp" not in client.calls[1]["messages"][0]["content"]
    assert targets == ["github", "custom-github"]
    (choice,) = bp.service_choices
    assert choice.server is None and choice.custom_server == "custom-github" and choice.title == "GitHub"


def test_a_falls_short_placeholder_stays_when_the_official_server_is_unused(project_root: Path) -> None:
    from dynamic_tools.models import ServerSummary

    # An unnamed need; its official server (from the registry) isn't used,
    # and the custom build failed: the placeholder still says why.
    official = ServerSummary(name="com.acme/mcp", scope="run", origin="registry", official="acme.com", service="acme")
    falls = {"server": "github", "missing": "deploys"}
    client = TwoPassClient(plan(capabilities=[capability("deploys", "acme", falls_short=falls)]), plan())

    bp = decompose_task(
        "x", project_root, client, mcp_servers=[GITHUB], find_servers=lambda w: [official],
        build_custom=Builder(fail="no spec"),
    )

    (placeholder,) = build_checklist(bp, project_root / ".claude", servers=[GITHUB]).custom_servers
    assert placeholder.falls_short == "Your github server was passed over: it has no deploys"
    assert placeholder.note == "Couldn't build a custom server for Acme: no spec"
    assert placeholder.reason == "Acme's own MCP server isn't used by this plan."


def test_a_falls_short_placeholder_stays_when_the_second_pass_fails(project_root: Path) -> None:
    from brain.meta_planner.decompose import MetaPlannerLLMError
    from dynamic_tools.models import ServerSummary

    official = ServerSummary(name="com.acme/mcp", scope="run", origin="registry", official="acme.com", service="acme")
    falls = {"server": "github", "missing": "deploys"}
    client = TwoPassClient(plan(capabilities=[capability("deploys", "acme", falls_short=falls)]), MetaPlannerLLMError("down"))

    bp = decompose_task(
        "x", project_root, client, mcp_servers=[GITHUB], find_servers=lambda w: [official],
        build_custom=Builder(fail="no spec"), custom_off=False,
    )

    (placeholder,) = build_checklist(bp, project_root / ".claude", servers=[GITHUB]).custom_servers
    assert placeholder.falls_short == "Your github server was passed over: it has no deploys"


def test_a_falls_short_placeholder_stays_with_the_setting_off(project_root: Path) -> None:
    falls = {"server": "github", "missing": "list workflow runs"}
    client = TwoPassClient(plan(capabilities=[capability("ci", "github", named="github", falls_short=falls)]), plan())

    bp = decompose_task(
        "x", project_root, client, mcp_servers=[GITHUB], find_servers=lambda w: [], build_custom=Builder(), custom_off=True
    )

    (placeholder,) = build_checklist(bp, project_root / ".claude", servers=[GITHUB]).custom_servers
    assert placeholder.note == CUSTOM_OFF_NOTE and placeholder.falls_short.startswith("Your github server was passed over")


def test_a_saved_grant_named_like_the_custom_server_doesnt_tick_it(project_root: Path) -> None:
    from brain.settings_router.grants import add_grant

    (project_root / ".claude").mkdir(exist_ok=True)
    add_grant(project_root / ".claude", "mcp", "custom-evernote")
    bp, _, _ = evernote(project_root)

    _, (item,) = item_of(bp, project_root)

    assert item.target == "custom-evernote" and item.pre_approved is False and item.saved_grant is False
