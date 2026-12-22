"""Story 4.1b: the small rules of `runtime.py` and the per-server tool
timeout in `config.py`."""

from __future__ import annotations

from pathlib import Path

import pytest

from dynamic_tools import config
from dynamic_tools.config import load_server_configs
from dynamic_tools.models import ServerSummary, ServerTool
from dynamic_tools.runtime import TOOL_NAME, approved_servers, scrub_value, summarize, tool_name
from tests.dynamic_tools.conftest import write_json


def test_tool_names_are_namespaced_valid_and_unique() -> None:
    taken: set[str] = set()
    first = tool_name("my server", "search.issues", taken)
    taken.add(first)
    second = tool_name("my_server", "search_issues", taken)
    assert (first, second) == ("my_server__search_issues", "my_server__search_issues_2")
    long = tool_name("s" * 100, "t" * 100, set())
    assert len(long) == 128 and TOOL_NAME.match(long)
    assert TOOL_NAME.match(tool_name("é", "ü", set()))


def test_scrubbing_reaches_every_string_and_summaries_are_short() -> None:
    value = {"token-abcd": ["x token-abcd y", {"k": "token-abcd"}], "n": 3}
    assert scrub_value(value, ["token-abcd"]) == {"[hidden]": ["x [hidden] y", {"k": "[hidden]"}], "n": 3}
    summary = summarize("a\nb " + "x" * 500 + " token-abcd", ["token-abcd"])
    assert len(summary) == 300 and summary.startswith("a b x") and "\n" not in summary


def test_only_required_mcp_nodes_with_a_configured_server_count() -> None:
    from tests.engine.conftest import agent, node

    github = ServerSummary(name="github", scope="local", tools=[ServerTool(name="search")])
    spec = agent(
        "a",
        nodes=[
            node("gh", source="mcp", source_ref="github", mcp_server=github),
            node("gh2", source="mcp", source_ref="github", mcp_server=github),
            node("opt", source="mcp", source_ref="db", required=False, mcp_server=github.model_copy(update={"name": "db"})),
            node("invented", source="mcp", source_ref="weather"),
        ],
    )
    assert approved_servers(spec) == [github]


@pytest.mark.parametrize(
    ("timeout", "seconds"),
    [(30000, 30.0), (100, config.MIN_TOOL_TIMEOUT), (10**9, config.MAX_TOOL_TIMEOUT), ("5", None), (True, None), (0, None)],
)
def test_a_servers_own_timeout_is_read_in_milliseconds(project: Path, home: Path, timeout, seconds) -> None:
    write_json(home / ".claude.json", {"mcpServers": {"s": {"command": "x", "timeout": timeout}}})
    [server] = load_server_configs(project)
    assert server.tool_timeout == seconds


# --- a scripted server --------------------------------------------------------

import asyncio  # noqa: E402
import http.server  # noqa: E402
import threading  # noqa: E402
from contextlib import asynccontextmanager  # noqa: E402

import anyio  # noqa: E402
from mcp import types  # noqa: E402

from dynamic_tools import runtime  # noqa: E402
from dynamic_tools.models import ServerConfig  # noqa: E402
from dynamic_tools.runtime import ToolActivity, ToolBox, ToolUse, _invalid_input  # noqa: E402


class _Session:
    def __init__(self, tools: list[types.Tool], results: dict[str, types.CallToolResult]) -> None:
        self.tools, self.results = tools, results

    async def list_tools(self, cursor=None) -> types.ListToolsResult:
        return types.ListToolsResult(tools=self.tools)

    async def call_tool(self, name, arguments, read_timeout_seconds=None) -> types.CallToolResult:
        return self.results[name]


def _tool(name: str, schema: dict | None = None) -> types.Tool:
    return types.Tool(name=name, inputSchema=schema or {"type": "object", "properties": {}})


def _text(text: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)])


@pytest.fixture
def scripted(monkeypatch):
    """A ToolBox whose one server `s` is `session`; `die` makes it exit
    after it is ready."""
    die = None

    def _use(session: _Session, approved: list[str] | None = None):
        nonlocal die
        die = asyncio.Event()

        @asynccontextmanager
        async def _open(config, timeout, call_timeout=None):
            async def kill() -> None:
                await die.wait()
                raise RuntimeError("it crashed")

            async with anyio.create_task_group() as tg:
                tg.start_soon(kill)
                yield session
                tg.cancel_scope.cancel()

        monkeypatch.setattr(runtime, "open_session", _open)
        monkeypatch.setattr(
            runtime, "configured_servers", lambda _root: [ServerConfig(name="s", scope="local", kind="stdio", command="x")]
        )
        names = approved if approved is not None else [t.name for t in session.tools]
        summary = ServerSummary(name="s", scope="local", tools=[ServerTool(name=n, can_make_changes=n != "ro") for n in names])
        return ToolBox(Path("/nonexistent"), [summary], ToolActivity()), die

    return _use


def _run(box: ToolBox, uses: list[ToolUse], before=None) -> list[dict]:
    async def main():
        async with box:
            if before is not None:
                await before(box)
            return await box.run(uses)

    return asyncio.run(main())


def test_an_invalid_schema_is_offered_as_an_empty_object_and_noted(scripted) -> None:
    box, _ = scripted(_Session([_tool("bad", {"type": "object", "properties": {"q": {"type": 5}}}), _tool("ok")], {}))
    _run(box, [])
    by_name = {t["name"]: t for t in box.activity.offered}
    assert by_name["s__bad"]["input_schema"] == {"type": "object", "properties": {}}
    assert by_name["s__ok"]["input_schema"] == {"type": "object", "properties": {}}
    assert box.activity.problems == ["s: bad has an invalid input schema, so it is offered without one"]


def test_results_of_every_kind_are_text_and_long_ones_are_cut(scripted, monkeypatch) -> None:
    image = types.ImageContent(type="image", data="aGk=", mimeType="image/png")
    resource = types.EmbeddedResource(
        type="resource", resource=types.TextResourceContents(uri="file:///r.txt", text="resource text")
    )
    blob = types.EmbeddedResource(
        type="resource", resource=types.BlobResourceContents(uri="file:///b.bin", blob="aGk=")
    )
    results = {
        "long": _text("x" * (runtime.MAX_RESULT_CHARS + 10)),
        "structured": types.CallToolResult(content=[], structuredContent={"n": 1}),
        "mixed": types.CallToolResult(content=[image, resource, blob]),
    }
    box, _ = scripted(_Session([_tool(n) for n in results], results))
    out = _run(box, [ToolUse(str(i), f"s__{n}", {}) for i, n in enumerate(results)])
    long, structured, mixed = (r["content"] for r in out)
    assert long == "x" * runtime.MAX_RESULT_CHARS + f"\n[... truncated at {runtime.MAX_RESULT_CHARS} characters]"
    assert structured == '{"n": 1}'
    assert mixed == "[image not shown]\nresource text\n[resource file:///b.bin]"
    assert [c["can_make_changes"] for c in box.activity.calls] == [True, True, True]


def test_past_the_budget_later_results_are_cut_short(scripted, monkeypatch) -> None:
    monkeypatch.setattr(runtime, "RESULT_BUDGET_CHARS", 10)
    box, _ = scripted(_Session([_tool("t")], {"t": _text("y" * 5000)}))
    first, second = (r["content"] for r in _run(box, [ToolUse("1", "s__t", {}), ToolUse("2", "s__t", {})]))
    assert first == "y" * 5000
    assert second.startswith("y" * runtime.CUT_RESULT_CHARS + "\n[... cut to 2000 characters")


def test_a_server_that_dies_after_starting_fails_later_calls_at_once(scripted) -> None:
    box, die = scripted(_Session([_tool("t")], {"t": _text("ok")}))

    async def kill(box: ToolBox) -> None:
        die.set()
        for _ in range(100):
            if ("s", "local") not in box._running:
                break
            await asyncio.sleep(0.01)

    (result,) = _run(box, [ToolUse("1", "s__t", {})], before=kill)
    assert result["is_error"] is True
    assert result["content"].startswith("The s server isn't running")
    assert box.activity.problems == ["s stopped: RuntimeError: it crashed"]
    assert box.activity.count == 0 and box.activity.calls[0]["outcome"] == "error"


def test_refusals_are_recorded_apart_and_never_counted(scripted) -> None:
    box, _ = scripted(_Session([_tool("ro", {"type": "object", "required": ["q"]})], {"ro": _text("ok")}))
    out = _run(box, [ToolUse("1", "s__nope", {}), ToolUse("2", "s__ro", {}), ToolUse("3", "s__ro", {"q": 1})])
    assert [r["is_error"] for r in out] == [True, True, False]
    assert [c["outcome"] for c in box.activity.calls] == ["refused", "refused", "ok"]
    assert box.activity.count == 1
    assert box.activity.calls[2]["can_make_changes"] is False


def test_long_names_and_problems_are_capped_before_recording() -> None:
    activity = ToolActivity()
    activity.add_problem("p" * 5000)
    assert len(activity.problems[0]) == runtime.MAX_PROBLEM_CHARS


def test_a_remote_ref_is_never_fetched() -> None:
    hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hits.append(self.path)
            body = b'{"type": "string"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{httpd.server_address[1]}/s.json"
        schema = {"type": "object", "properties": {"q": {"$ref": url}}}
        # Unresolvable here: left to the server, never fetched.
        assert _invalid_input(schema, {"q": 1}) is None
        assert _invalid_input(schema, {"q": "x"}) is None
    finally:
        httpd.shutdown()
    assert hits == []


# --- a remote server's slow call ---------------------------------------------------

SLOW_HTTP = '''\
import asyncio, sys
import uvicorn
from fastmcp import FastMCP

mcp = FastMCP("slow")


@mcp.tool
async def slow(seconds: float) -> str:
    """Takes a while."""
    await asyncio.sleep(seconds)
    return "slept"


class Server(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets)
        print("ready", flush=True)


Server(uvicorn.Config(mcp.http_app(transport="http"), host="127.0.0.1", port=int(sys.argv[1]), log_level="error")).run()
'''


def test_a_remote_call_may_outlast_the_start_timeout(tmp_path: Path, project: Path, home: Path, monkeypatch) -> None:
    import socket
    import subprocess
    import sys

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    script = tmp_path / "slow_http.py"
    script.write_text(SLOW_HTTP, encoding="utf-8")
    process = subprocess.Popen(
        [sys.executable, str(script), str(port)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True
    )
    try:
        assert process.stdout.readline().strip() == "ready"
        url = f"http://127.0.0.1:{port}/mcp"
        write_json(home / ".claude.json", {"mcpServers": {"r": {"type": "http", "url": url, "timeout": 20000}}})
        monkeypatch.setattr(runtime, "START_TIMEOUT_SECONDS", 1.0)
        summary = ServerSummary(name="r", scope="user", tools=[ServerTool(name="slow")])
        box = ToolBox(project, [summary], ToolActivity())

        (result,) = _run(box, [ToolUse("1", "r__slow", {"seconds": 2.5})])

        assert (result["content"], result["is_error"]) == ("slept", False)
    finally:
        process.terminate()
        process.wait(timeout=10)
