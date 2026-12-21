"""Story 4.1a: remote MCP servers over streamable HTTP and SSE, run as real
FastMCP servers on a free local port."""

from __future__ import annotations

import http.server
import logging
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from dynamic_tools.discovery import discover_servers
from tests.dynamic_tools.conftest import write_json

SECRET = "sentinel-tok-77ab21"


def _local(home: Path, project: Path, servers: dict) -> None:
    write_json(home / ".claude.json", {"projects": {str(project): {"mcpServers": servers}}})


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _serve(server_script: Path, pid_file: Path, transport: str):
    """The FastMCP test server; it prints "ready" once it is listening."""
    port = _free_port()
    process = subprocess.Popen(
        [sys.executable, str(server_script), str(pid_file), transport, str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    assert process.stdout is not None
    assert process.stdout.readline().strip() == "ready"
    return process, port


@pytest.fixture
def http_server(server_script: Path, pid_file: Path):
    process, port = _serve(server_script, pid_file, "http")
    try:
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        process.terminate()
        process.wait(timeout=10)


@pytest.fixture
def sse_server(server_script: Path, pid_file: Path):
    process, port = _serve(server_script, pid_file, "sse")
    try:
        yield f"http://127.0.0.1:{port}/sse"
    finally:
        process.terminate()
        process.wait(timeout=10)


def test_remote_http_server_is_connected(project: Path, home: Path, http_server: str, pid_file: Path) -> None:
    _local(
        home, project, {"remote": {"type": "http", "url": http_server, "headers": {"Authorization": f"Bearer {SECRET}"}}}
    )

    [server] = discover_servers(project)

    assert (server.transport, server.status) == ("remote", "available")
    assert {t.name for t in server.tools} == {"search_issues", "create_issue"}
    assert server.uses_credentials is True
    assert f"Bearer {SECRET}" in Path(str(pid_file) + ".headers").read_text()


def test_remote_sse_server_is_connected_with_its_headers(
    project: Path, home: Path, sse_server: str, pid_file: Path, caplog
) -> None:
    caplog.set_level(logging.DEBUG)
    _local(
        home, project, {"remote": {"type": "sse", "url": sse_server, "headers": {"Authorization": f"Bearer {SECRET}"}}}
    )

    [server] = discover_servers(project)

    assert (server.transport, server.status) == ("remote", "available")
    assert {t.name for t in server.tools} == {"search_issues", "create_issue"}
    assert f"Bearer {SECRET}" in Path(str(pid_file) + ".headers").read_text()
    assert SECRET not in server.model_dump_json()
    assert SECRET not in caplog.text


class _Unauthorized(http.server.BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        self.send_response(401)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST

    def log_message(self, *args) -> None:
        pass


def test_remote_auth_failure_is_couldnt_start(project: Path, home: Path, caplog) -> None:
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Unauthorized)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}/mcp?key={SECRET}"
    try:
        caplog.set_level(logging.DEBUG)
        _local(home, project, {"remote": {"type": "http", "url": url, "headers": {"X-Key": SECRET}}})

        [server] = discover_servers(project, timeout=5.0)
    finally:
        httpd.shutdown()

    assert server.status == "failed"
    assert server.reason == "Couldn't start: the server answered HTTP 401 (check its credentials)"
    assert SECRET not in caplog.text
