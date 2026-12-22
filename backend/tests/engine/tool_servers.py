"""Helpers for Story 4.1b's tool-loop tests: a real FastMCP stdio server in
a temp folder, configured as a local-scope server in the temp HOME's
`~/.claude.json` (never the real one), and an agent approved to use it."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from dynamic_tools.models import ServerSummary, ServerTool

from .conftest import agent, node

SENTINEL = "SENTINEL-tool-secret-4f1b"

SERVER_SOURCE = '''\
import os, sys, time
from fastmcp import FastMCP

log = sys.argv[1]
with open(log + ".pids", "a") as f:
    f.write(f"{os.getpid()}\\n")

mcp = FastMCP("demo")


def _called(name, value):
    with open(log, "a") as f:
        f.write(f"{name} {value}\\n")


@mcp.tool(annotations={"readOnlyHint": True})
def search_issues(query: str) -> str:
    """Search the issues."""
    _called("search_issues", query)
    return f"found: {query}"


@mcp.tool
def create_issue(title: str) -> str:
    """Create an issue."""
    _called("create_issue", title)
    return f"created {title}"


@mcp.tool
def fail(reason: str) -> str:
    """Always fails."""
    _called("fail", reason)
    raise ValueError(reason)


@mcp.tool
def slow(seconds: float) -> str:
    """Takes a while."""
    _called("slow", seconds)
    time.sleep(seconds)
    return "slept"


@mcp.tool
def token() -> str:
    """Echoes its credential."""
    _called("token", "")
    return "token is " + os.environ.get("DEMO_TOKEN", "") + " and ghp_" + "A" * 36


@mcp.tool
def crash() -> str:
    """Exits the server."""
    _called("crash", "")
    os._exit(1)


@mcp.tool
def big(chars: int) -> str:
    """A long result."""
    return "x" * chars


mcp.run(show_banner=False)
'''

ALL_TOOLS = ["search_issues", "create_issue", "fail", "slow", "token", "crash", "big"]


class DemoServer:
    """The demo server's files: its script, the log of calls it ran, and
    the pid of every process started."""

    def __init__(self, root: Path) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.script = root / "demo_server.py"
        self.script.write_text(SERVER_SOURCE, encoding="utf-8")
        self.log = root / "calls.log"

    def entry(self, **extra) -> dict:
        return {
            "command": sys.executable,
            "args": [str(self.script), str(self.log)],
            "env": {"DEMO_TOKEN": SENTINEL},
            **extra,
        }

    def configure(self, project_root: Path, name: str = "demo", **extra) -> None:
        """Make it a local-scope server of `project_root`."""
        path = Path.home() / ".claude.json"
        data = json.loads(path.read_text()) if path.exists() else {}
        for key in {str(project_root), str(project_root.resolve())}:
            data.setdefault("projects", {}).setdefault(key, {}).setdefault("mcpServers", {})[name] = self.entry(**extra)
        path.write_text(json.dumps(data), encoding="utf-8")

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def pids(self) -> list[int]:
        path = Path(f"{self.log}.pids")
        return [int(line) for line in path.read_text().split()] if path.exists() else []


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def all_stopped(pids: list[int], seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + seconds
    while any(alive(p) for p in pids):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def tool_agent(
    agent_id: str = "a", *, tools: list[str] | None = None, server: str = "demo", scope: str = "local", **kwargs
):
    """An agent with one approved MCP node for `server`, approved for
    `tools` (default: all of the demo server's)."""
    summary = ServerSummary(
        name=server,
        scope=scope,
        tools=[ServerTool(name=t) for t in (ALL_TOOLS if tools is None else tools)],
        uses_credentials=True,
    )
    return agent(
        agent_id,
        nodes=[node("gh", source="mcp", source_ref=server, mcp_server=summary)],
        **kwargs,
    )


def scripted(fake, agent_id: str, steps: list) -> None:
    """`fake` replies to `agent_id`'s i-th request with `steps[i]` (a
    callable gets the request)."""

    def behavior(kwargs):
        index = len(fake.calls_for(agent_id)) - 1
        step = steps[min(index, len(steps) - 1)]
        return step(kwargs) if callable(step) else step

    fake.behaviors[agent_id] = behavior
