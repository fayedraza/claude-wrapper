"""Story 4.1b: the MCP server process registry. With two backends, only the
servers of one that is gone are swept; this backend's own entries, and
entries that couldn't be checked, are kept."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from dynamic_tools import processes
from tests.engine.tool_servers import alive, all_stopped

BACKEND = Path(__file__).resolve().parents[2]

# Another backend: records a sleeping server process as its own, prints
# its pid, and waits to be killed.
_OTHER_BACKEND = """\
import subprocess, sys, time
from dynamic_tools import processes
server = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
assert processes.remember(server.pid, server.pid)
print(server.pid, flush=True)
time.sleep(120)
"""


def _entries() -> list[dict]:
    return json.loads(processes.registry_path().read_text())


def test_only_the_servers_of_a_backend_that_is_gone_are_swept() -> None:
    other = subprocess.Popen(
        [sys.executable, "-c", _OTHER_BACKEND],
        cwd=BACKEND,
        env={**os.environ, "HOME": str(Path.home()), "PYTHONPATH": str(BACKEND)},
        stdout=subprocess.PIPE,
        text=True,
    )
    mine = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
    server = None
    try:
        server = int(other.stdout.readline())
        assert processes.remember(mine.pid, mine.pid)
        assert {e["owner_pid"] for e in _entries()} == {other.pid, os.getpid()}

        # The other backend still runs: its server is its own business.
        assert processes.sweep() == 0
        assert alive(server) and alive(mine.pid) and len(_entries()) == 2

        other.kill()
        other.wait(10)
        assert processes.sweep() == 1

        assert all_stopped([server])
        # Ours is kept, and still running.
        assert alive(mine.pid)
        assert [e["pid"] for e in _entries()] == [mine.pid]
    finally:
        for process in (other, mine):
            if process.poll() is None:
                process.kill()
                process.wait()
        if server is not None and alive(server):
            os.kill(server, 9)


def test_an_entry_that_cant_be_checked_now_is_kept(monkeypatch) -> None:
    entry = {"id": "1", "pid": 4242, "pgid": 4242, "started": "x", "command_sha256": "y", "owner_pid": 4243}
    processes._write([entry])

    def unreadable(_pid):
        raise processes.Unreadable

    monkeypatch.setattr(processes, "identity", unreadable)
    monkeypatch.setattr(processes, "_owner", lambda: None)

    assert processes.sweep() == 0
    assert _entries() == [entry]


def test_leftover_temporary_files_are_removed() -> None:
    folder = processes.registry_path().parent
    folder.mkdir(parents=True, exist_ok=True)
    stale = folder / f"{processes.FILE_NAME}.abc.tmp"
    stale.write_text("[]")

    processes.sweep()

    assert not stale.exists()


def test_a_failed_write_leaves_no_temporary_file(monkeypatch) -> None:
    def refuse(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(processes.os, "replace", refuse)
    try:
        processes._write([])
    except OSError:
        pass
    assert list(processes.registry_path().parent.glob("*.tmp")) == []
