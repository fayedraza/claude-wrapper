"""Which MCP server processes this backend started, so none outlive a crash
(Story 4.1b).

Each stdio server is started in its own process group (`stdio.py`). While
it runs, its group is recorded in `~/.claude-wrapper/mcp-processes.json`
with the process's start time and a hash of its command line (never the
command itself: it may carry credentials), and with the backend that owns
it (its pid, start time and command hash). The entry is removed once the
group is stopped. The file is written atomically, and locked across
processes (`fcntl.flock` on a sidecar lock file) as well as threads.

On backend start (`sweep`), every recorded group whose owning backend is
gone, and whose leading process is still the same process -- same start
time, same command -- is stopped, and its entry dropped. Entries of another
backend that is still running, and of this one, are kept; so is an entry
whose process couldn't be checked just now. A recorded pid that is gone,
or now belongs to some other process, is never signalled.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

logger = logging.getLogger(__name__)

FILE_NAME = "mcp-processes.json"
TERMINATE_GRACE_SECONDS = 2.0
_PS_TIMEOUT_SECONDS = 5.0

_lock = threading.Lock()


class Unreadable(Exception):
    """A process couldn't be checked just now (`ps` failed to run)."""


def registry_path() -> Path:
    # Read per call: tests point HOME somewhere else.
    return Path.home() / ".claude-wrapper" / FILE_NAME


def _ps(pid: int, field: str) -> str | None:
    """`ps` output for one field of `pid`; None if there is no such
    process. Raises `Unreadable` if `ps` itself fails."""
    try:
        done = subprocess.run(
            ["ps", "-ww", "-o", f"{field}=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=_PS_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise Unreadable from exc
    value = done.stdout.strip()
    if done.returncode == 0 and value:
        return value
    if done.returncode == 1 and not value:
        return None  # ps found no such process
    raise Unreadable


def identity(pid: int) -> tuple[str, str] | None:
    """`(start time, sha256 of the command line)` of a running process, or
    None if there is no such process. Raises `Unreadable`."""
    started = _ps(pid, "lstart")
    command = _ps(pid, "command") if started is not None else None
    if started is None or command is None:
        return None
    return started, hashlib.sha256(command.encode("utf-8", "replace")).hexdigest()


_self: tuple[int, tuple[str, str]] | None = None


def _owner() -> tuple[int, tuple[str, str]] | None:
    """This backend's pid and identity, read once per process."""
    global _self
    pid = os.getpid()
    if _self is None or _self[0] != pid:
        try:
            found = identity(pid)
        except Unreadable:
            return None
        if found is None:
            return None
        _self = (pid, found)
    return _self


@contextmanager
def _locked() -> Iterator[None]:
    """The registry, locked against other threads and other processes."""
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock:
        fd = os.open(path.with_name(FILE_NAME + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if sys.platform != "win32":
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)  # closing releases the lock


def _read() -> list[dict]:
    try:
        data = json.loads(registry_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [e for e in data if isinstance(e, dict)]


def _write(entries: list[dict]) -> None:
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{FILE_NAME}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(entries), encoding="utf-8")
        os.replace(temporary, path)
    except BaseException:
        with suppress(OSError):
            temporary.unlink()
        raise


def remember(pid: int, pgid: int) -> str | None:
    """Record a started server's process group. Returns the entry's id, or
    None if it couldn't be recorded (the server still runs; it just won't be
    swept after a crash). Blocking: call from a worker thread."""
    if sys.platform == "win32":
        return None
    owner = _owner()
    try:
        found = identity(pid)
    except Unreadable:
        found = None
    if found is None or owner is None:
        return None
    entry_id = uuid.uuid4().hex
    entry = {
        "id": entry_id,
        "pid": pid,
        "pgid": pgid,
        "started": found[0],
        "command_sha256": found[1],
        "owner_pid": owner[0],
        "owner_started": owner[1][0],
        "owner_command_sha256": owner[1][1],
    }
    try:
        with _locked():
            _write([*_read(), entry])
    except OSError as exc:
        logger.warning("Couldn't record an MCP server process: %s", type(exc).__name__)
        return None
    return entry_id


def forget(entry_id: str | None) -> None:
    """Drop a stopped server's entry. Blocking: call from a worker thread."""
    if entry_id is None:
        return
    try:
        with _locked():
            entries = _read()
            kept = [e for e in entries if e.get("id") != entry_id]
            if len(kept) != len(entries):
                _write(kept)
    except OSError as exc:
        logger.warning("Couldn't update the MCP server process record: %s", type(exc).__name__)


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _stop_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.monotonic() + TERMINATE_GRACE_SECONDS
    while time.monotonic() < deadline and _group_alive(pgid):
        time.sleep(0.05)
    if _group_alive(pgid):
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, signal.SIGKILL)


def _remove_stale_temporaries() -> None:
    for stale in registry_path().parent.glob(f"{FILE_NAME}.*.tmp"):
        with suppress(OSError):
            stale.unlink()


def _ints(entry: dict, *names: str) -> bool:
    return all(type(entry.get(n)) is int and entry[n] > 1 for n in names)


def sweep() -> int:
    """Stop every recorded process group a backend that is gone left
    running, if its process is still the one recorded. Returns how many
    groups were stopped. Blocking: call from a worker thread."""
    if sys.platform == "win32":
        return 0
    stopped = 0
    me = _owner()
    try:
        lock = _locked()
        lock.__enter__()
    except OSError as exc:
        logger.warning("Couldn't open the MCP server process record: %s", type(exc).__name__)
        return 0
    try:
        _remove_stale_temporaries()
        entries = _read()
        kept: list[dict] = []
        for entry in entries:
            if not _ints(entry, "pid", "pgid"):
                continue  # unusable: dropped
            owner_pid = entry.get("owner_pid")
            try:
                if type(owner_pid) is int and owner_pid > 1:
                    if me is not None and owner_pid == me[0] and (
                        entry.get("owner_started"),
                        entry.get("owner_command_sha256"),
                    ) == me[1]:
                        kept.append(entry)  # ours
                        continue
                    owner = identity(owner_pid)
                    if owner == (entry.get("owner_started"), entry.get("owner_command_sha256")):
                        kept.append(entry)  # another backend, still running
                        continue
                found = identity(entry["pid"])
            except Unreadable:
                kept.append(entry)  # try again next time
                continue
            if entry["pgid"] == os.getpgrp():
                continue  # never our own group
            if found is None or found != (entry.get("started"), entry.get("command_sha256")):
                continue  # gone, or the pid now belongs to another process
            _stop_group(entry["pgid"])
            stopped += 1
        if entries or registry_path().exists():
            try:
                _write(kept)
            except OSError as exc:
                logger.warning("Couldn't clear the MCP server process record: %s", type(exc).__name__)
    finally:
        lock.__exit__(None, None, None)
    return stopped
