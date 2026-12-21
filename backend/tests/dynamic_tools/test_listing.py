"""Story 4.1a: how a server's tool list is read -- pagination, the page cap,
duplicates, and cleaning up descriptions -- against a scripted session."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from mcp import types

from dynamic_tools import discovery
from dynamic_tools.discovery import discover_servers
from tests.dynamic_tools.conftest import write_json


def _tool(name: str, description: str | None = None, read_only: bool | None = None) -> types.Tool:
    annotations = types.ToolAnnotations(readOnlyHint=read_only) if read_only is not None else None
    return types.Tool(name=name, description=description, inputSchema={"type": "object"}, annotations=annotations)


class _Session:
    def __init__(self, pages: list[list[types.Tool]], endless: bool = False) -> None:
        self.pages = pages
        self.endless = endless
        self.cursors: list[str | None] = []

    async def list_tools(self, cursor: str | None = None) -> types.ListToolsResult:
        self.cursors.append(cursor)
        index = int(cursor or 0)
        tools = self.pages[index] if index < len(self.pages) else []
        more = self.endless or index + 1 < len(self.pages)
        return types.ListToolsResult(tools=tools, nextCursor=str(index + 1) if more else None)


@pytest.fixture
def scripted(project: Path, home: Path, monkeypatch):
    write_json(home / ".claude.json", {"projects": {str(project): {"mcpServers": {"s": {"command": "unused"}}}}})

    def _use(session: _Session):
        @asynccontextmanager
        async def _open(config, timeout):
            yield session

        monkeypatch.setattr(discovery, "open_session", _open)
        [server] = discover_servers(project)
        return server

    return _use


def test_follows_next_cursor_across_pages(scripted) -> None:
    session = _Session([[_tool("a")], [_tool("b")], [_tool("c", read_only=True)]])

    server = scripted(session)

    assert [t.name for t in server.tools] == ["a", "b", "c"]
    assert session.cursors == [None, "1", "2"]
    assert server.tools_truncated is False
    assert [t.can_make_changes for t in server.tools] == [True, True, False]


def test_stops_at_the_page_cap_and_says_so(scripted) -> None:
    session = _Session([[_tool(f"t{i}")] for i in range(discovery.MAX_TOOL_PAGES + 5)], endless=True)

    server = scripted(session)

    assert len(session.cursors) == discovery.MAX_TOOL_PAGES
    assert len(server.tools) == discovery.MAX_TOOL_PAGES
    assert server.tools_truncated is True
    assert server.summary().tools_truncated is True


def test_a_server_with_no_tools(scripted) -> None:
    server = scripted(_Session([[]]))

    assert (server.status, server.tools, server.tools_truncated) == ("available", [], False)


def test_duplicate_tool_names_keep_the_first(scripted) -> None:
    server = scripted(_Session([[_tool("a", "first"), _tool("a", "second")], [_tool("a", "third")]]))

    assert [(t.name, t.description) for t in server.tools] == [("a", "first")]


def test_descriptions_are_collapsed_and_capped(scripted) -> None:
    long = "word " * 400
    server = scripted(_Session([[_tool("a", "Line one.\n\n\tLine\x00two.\u200b end"), _tool("b", long)]]))

    a, b = server.tools
    assert a.description == "Line one. Line two. end"
    assert len(b.description) == discovery.MAX_DESCRIPTION_CHARS
    assert b.description.endswith("…")
