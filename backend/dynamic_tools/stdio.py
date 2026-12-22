"""stdio transport for MCP servers that stops the server's whole process
group (Story 4.1a).

Mirrors `mcp.client.stdio.stdio_client`, but the server is started in its
own session (so its process group is its own) and the whole group --
the server and anything it spawned -- is terminated when the context
exits, however it exits: a clean finish, an error, a timeout or a
cancellation. If the OS refuses a group signal (some sandboxes do), only
the server process itself is stopped.

Story 4.1b: while a server runs, its process group is recorded in
`processes.py`'s registry, so a backend that crashes leaves nothing behind
once it starts again; the entry is removed when the group is stopped.
"""

from __future__ import annotations

import logging
import os
import signal
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import TextIO

import anyio
import anyio.lowlevel
import anyio.to_thread
from anyio.streams.text import TextReceiveStream
from mcp import types
from mcp.client.stdio import StdioServerParameters, get_default_environment
from mcp.shared.message import SessionMessage

from . import processes

logger = logging.getLogger(__name__)

STDIN_CLOSE_GRACE_SECONDS = 2.0
TERMINATE_GRACE_SECONDS = 2.0


def _signal_group(pgid: int, sig: int) -> bool:
    """Signal the whole group. False when the OS refuses (or it's gone)."""
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return True


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _stop(process, pgid: int | None) -> None:
    """Stop the server and its process group. Runs shielded."""
    with anyio.CancelScope(shield=True):
        if process.stdin is not None:
            with suppress(Exception):
                await process.stdin.aclose()
        with anyio.move_on_after(STDIN_CLOSE_GRACE_SECONDS):
            await process.wait()

        if pgid is None:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.terminate()
                with anyio.move_on_after(TERMINATE_GRACE_SECONDS):
                    await process.wait()
                if process.returncode is None:
                    with suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()
            return

        # Anything the server started is still in its group even after the
        # server itself has exited.
        if not _signal_group(pgid, signal.SIGTERM):
            logger.warning("Couldn't stop an MCP server's process group; stopping the server process only")
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.terminate()
            with anyio.move_on_after(TERMINATE_GRACE_SECONDS):
                await process.wait()
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
            return
        with anyio.move_on_after(TERMINATE_GRACE_SECONDS):
            await process.wait()
            while _group_alive(pgid):
                await anyio.sleep(0.05)
        if _group_alive(pgid) or process.returncode is None:
            _signal_group(pgid, signal.SIGKILL)
            await process.wait()


@asynccontextmanager
async def stdio_group_client(server: StdioServerParameters, errlog: TextIO) -> AsyncIterator[tuple]:
    read_stream_writer, read_stream = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    write_stream, write_stream_reader = anyio.create_memory_object_stream[SessionMessage](0)

    env = {**get_default_environment(), **(server.env or {})}
    posix = sys.platform != "win32"
    try:
        process = await anyio.open_process(
            [server.command, *server.args],
            env=env,
            stderr=errlog,
            cwd=server.cwd,
            start_new_session=posix,
        )
    except OSError:
        for stream in (read_stream, write_stream, read_stream_writer, write_stream_reader):
            await stream.aclose()
        raise
    pgid: int | None = None
    if posix:
        with suppress(OSError):
            pgid = os.getpgid(process.pid)
    recorded: str | None = None
    if pgid is not None:
        # Shielded: a stop now must not leave the process unrecorded.
        with anyio.CancelScope(shield=True):
            recorded = await anyio.to_thread.run_sync(processes.remember, process.pid, pgid)

    async def stdout_reader() -> None:
        assert process.stdout is not None
        try:
            async with read_stream_writer:
                buffer = ""
                async for chunk in TextReceiveStream(process.stdout, encoding="utf-8", errors="replace"):
                    lines = (buffer + chunk).split("\n")
                    buffer = lines.pop()
                    for line in lines:
                        if not line.strip():
                            continue
                        try:
                            message = types.JSONRPCMessage.model_validate_json(line)
                        except Exception as exc:  # noqa: BLE001 -- passed on to the session
                            await read_stream_writer.send(exc)
                            continue
                        await read_stream_writer.send(SessionMessage(message))
        except anyio.ClosedResourceError:
            await anyio.lowlevel.checkpoint()

    async def stdin_writer() -> None:
        assert process.stdin is not None
        try:
            async with write_stream_reader:
                async for session_message in write_stream_reader:
                    payload = session_message.message.model_dump_json(by_alias=True, exclude_none=True)
                    await process.stdin.send((payload + "\n").encode("utf-8"))
        except anyio.ClosedResourceError:
            await anyio.lowlevel.checkpoint()

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(stdout_reader)
            tg.start_soon(stdin_writer)
            try:
                yield read_stream, write_stream
            finally:
                await _stop(process, pgid)
                tg.cancel_scope.cancel()
    finally:
        with anyio.CancelScope(shield=True):
            if process.returncode is None:
                await _stop(process, pgid)
            for stream in (read_stream, write_stream, read_stream_writer, write_stream_reader):
                await stream.aclose()
            with suppress(Exception):
                await process.aclose()
            if recorded is not None:
                await anyio.to_thread.run_sync(processes.forget, recorded)
