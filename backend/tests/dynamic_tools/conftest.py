"""Fixtures for Story 4.1a's MCP server tests: real stdio servers built with
FastMCP in temp folders, and Claude Code config files under the temp HOME
that `tests/conftest.py` sets for every test (never the real one)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SERVER_SOURCE = '''\
import os, sys
from fastmcp import FastMCP

with open(sys.argv[1], "a") as f:
    f.write(f"{os.getpid()} {os.environ.get('DEMO_TOKEN', '')}\\n")

mcp = FastMCP("demo")


@mcp.tool(annotations={"readOnlyHint": True})
def search_issues(query: str) -> str:
    """Search the issues."""
    return query


@mcp.tool
def create_issue(title: str) -> str:
    """Create an issue."""
    return title


if len(sys.argv) > 3:
    # Over HTTP ("http" or "sse" in argv[2]): record the Authorization
    # header each request sends, and say "ready" on stdout once listening.
    import uvicorn

    app = mcp.http_app(transport=sys.argv[2])

    async def recording(scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope["headers"])
            with open(sys.argv[1] + ".headers", "a") as f:
                f.write(headers.get(b"authorization", b"").decode() + "\\n")
        await app(scope, receive, send)

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets)
            print("ready", flush=True)

    Server(uvicorn.Config(recording, host="127.0.0.1", port=int(sys.argv[3]), log_level="error")).run()
else:
    mcp.run(show_banner=False)
'''

# Starts, records its pid, then never answers and ignores its stdin
# closing, so only being terminated stops it.
SILENT_SOURCE = '''\
import os, signal, sys
with open(sys.argv[1], "a") as f:
    f.write(f"{os.getpid()}\\n")
signal.pause()
'''


# A stdio server that first starts a grandchild process which records its
# pid and never exits on its own.
SPAWNING_SOURCE = '''\
import subprocess, sys
child = "import os, signal, sys; open(sys.argv[1], 'w').write(str(os.getpid())); signal.pause()"
subprocess.Popen([sys.executable, "-c", child, sys.argv[2]])
sys.argv = sys.argv[:2]
exec(open(sys.argv[0].replace("spawning.py", "server.py")).read())
'''


@pytest.fixture
def home() -> Path:
    return Path.home()


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    return root.resolve()


@pytest.fixture
def server_script(tmp_path: Path) -> Path:
    path = tmp_path / "server.py"
    path.write_text(SERVER_SOURCE, encoding="utf-8")
    return path


@pytest.fixture
def silent_script(tmp_path: Path) -> Path:
    path = tmp_path / "silent.py"
    path.write_text(SILENT_SOURCE, encoding="utf-8")
    return path


@pytest.fixture
def spawning_script(tmp_path: Path, server_script: Path) -> Path:
    path = tmp_path / "spawning.py"
    path.write_text(SPAWNING_SOURCE, encoding="utf-8")
    return path


@pytest.fixture
def pid_file(tmp_path: Path) -> Path:
    return tmp_path / "pids.txt"


@pytest.fixture
def stdio_entry(server_script: Path, pid_file: Path):
    def _make(**extra) -> dict:
        return {"command": sys.executable, "args": [str(server_script), str(pid_file)], **extra}

    return _make


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def started_pids(pid_file: Path) -> list[int]:
    if not pid_file.exists():
        return []
    return [int(line.split()[0]) for line in pid_file.read_text().splitlines() if line.strip()]
