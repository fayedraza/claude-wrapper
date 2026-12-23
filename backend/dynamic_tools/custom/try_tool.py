"""Trying a custom server's tool from Pre-Flight (Story 4.6).

Before any agent uses it, and before it is approved, a custom server built
during planning (Story 4.4) can be tested:

- "Try a tool": `try_tool` starts the server as the runtime would (the
  plan's stored spec, `build.server_config`: the backend's own Python on
  the fixed template, only `CUSTOM_API_KEY` in its environment), calls that
  one tool, and stops it. The tool's request is the only one made, and only
  when you press Run. The key is used for that call only: it goes into the
  child's environment and nowhere else, is hidden from logs while the call
  runs, and is never stored or returned. The result is the template's,
  already scrubbed and capped; it is scrubbed again here.
- "Open in MCP Inspector": `inspector_command` is a command to copy and run
  in your own terminal. The backend never launches the Inspector or npx.

`TryRefused` is a request that can't be tried (400, with which field);
`TryBusy` a server already being tried (one call at a time per server).
"""

from __future__ import annotations

import asyncio
import math
import shlex
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from .. import scrub
from ..models import ServerSummary
from . import build
from .spec import CustomTool

TRY_TIMEOUT_SECONDS = 30.0
# Starting it may take at most this much of the 30 s.
TRY_START_SECONDS = 15.0
# At most this many tries run at once, across every server.
MAX_RUNNING = 3
MAX_STRING_CHARS = 10_000
# The template caps a result at 50,000 characters; a little room for its note.
MAX_TEXT_CHARS = 51_000
NEEDS_KEY = "This server needs its API key to try a tool: enter it and press Run again."
NOT_CUSTOM = "Only a custom server built for this plan can be tried here."
BUSY = "This server is already trying a tool: wait for that call to finish."
TOO_MANY = "Too many tests running; try again in a moment"
DIDNT_START = "The server didn't start in time."


def timed_out(seconds: float) -> str:
    return f"Stopped after {seconds:g} s: the tool didn't finish in time."


INSPECTOR_NODE_NOTE = "The MCP Inspector needs Node.js (it runs with npx)."
INSPECTOR_KEY_NOTE = (
    f"This server needs its API key: export {build.KEY_ENV} in that shell first "
    f"(e.g. read -s {build.KEY_ENV} && export {build.KEY_ENV}); the command passes it "
    "to the server with -e."
)


class TryRefused(ValueError):
    """The request can't be tried; the message says why (never a value)."""


class TryBusy(RuntimeError):
    """A call to this server is already running."""


@dataclass(frozen=True)
class TryResult:
    ok: bool
    text: str


# ---- finding and checking --------------------------------------------------


def find_server(plan: Any, name: str) -> ServerSummary | None:
    """The plan's custom server named `name`, from the stored plan only."""
    for agent in plan.agents:
        for node in agent.nodes:
            server = node.mcp_server
            if server is not None and server.name == name and server.origin == "custom" and server.custom is not None:
                return server
    return None


def find_tool(server: ServerSummary, name: str) -> CustomTool:
    assert server.custom is not None
    for tool in server.custom.tools:
        if tool.name == name:
            return tool
    raise TryRefused(f"{server.name} has no tool {name[:60]!r}.")


def check_arguments(tool: CustomTool, arguments: Any) -> dict[str, Any]:
    """`arguments` checked against the tool's schema (from its params):
    an object of declared names only, every required one given, each of
    its type. `TryRefused` names the field. Empty optional values (None)
    are left out."""
    if not isinstance(arguments, dict):
        raise TryRefused("arguments: must be an object")
    declared = {p.name: p for p in tool.params}
    unknown = sorted(str(name) for name in arguments if name not in declared)
    if unknown:
        raise TryRefused(f"{unknown[0][:60]}: not an input of {tool.name}")
    out: dict[str, Any] = {}
    for name, param in declared.items():
        value = arguments.get(name)
        if value is None:
            if param.required:
                raise TryRefused(f"{name}: required")
            continue
        if param.type == "boolean":
            ok = isinstance(value, bool)
        elif param.type == "integer":
            ok = isinstance(value, int) and not isinstance(value, bool)
        elif param.type == "number":
            ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        else:
            ok = isinstance(value, str) and len(value) <= MAX_STRING_CHARS
        if not ok:
            article = "an" if param.type[0] in "aeiou" else "a"
            raise TryRefused(f"{name}: must be {article} {param.type}")
        out[name] = value
    return out


# ---- one call at a time per server ----------------------------------------

_busy: set[tuple[str, str]] = set()
_busy_lock = threading.Lock()


@contextmanager
def _one_at_a_time(plan_id: str, name: str) -> Iterator[None]:
    key = (plan_id, name)
    with _busy_lock:
        if key in _busy:
            raise TryBusy(BUSY)
        if len(_busy) >= MAX_RUNNING:
            raise TryBusy(TOO_MANY)
        _busy.add(key)
    try:
        yield
    finally:
        with _busy_lock:
            _busy.discard(key)


# ---- the call ----------------------------------------------------------------


def _leaves(exc: BaseException) -> list[BaseException]:
    if isinstance(exc, BaseExceptionGroup):
        return [leaf for inner in exc.exceptions for leaf in _leaves(inner)]
    return [exc]


def _text(result: Any) -> str:
    parts = [getattr(item, "text", "") or "" for item in getattr(result, "content", None) or [] if getattr(item, "type", None) == "text"]
    return "\n".join(parts) or "(empty response)"


async def try_tool(
    server: ServerSummary,
    tool_name: str,
    arguments: Any,
    key: str | None,
    *,
    blocks: Callable[[str, list[str] | None, str | None], bool],
    project_root: Path | None = None,
    timeout: float | None = None,
) -> TryResult:
    """Start `server`, call one tool, stop it. `TryRefused` before anything
    starts when the tool, the arguments, the key or the policy says no."""
    from ..discovery import failure_reason, open_session

    if server.origin != "custom" or server.custom is None or not server.custom_plan:
        raise TryRefused(NOT_CUSTOM)
    tool = find_tool(server, tool_name)
    checked = check_arguments(tool, arguments)
    if build.key_problem(key):
        raise TryRefused("key: " + (build.key_problem(key) or ""))
    if server.custom.needs_key and not key:
        raise TryRefused(NEEDS_KEY)
    try:
        command = build.command_of(server)
    except ValueError:
        raise TryRefused(NOT_CUSTOM) from None
    if blocks(server.name, command, None):
        raise TryRefused(build.POLICY_BLOCKED)
    limit = TRY_TIMEOUT_SECONDS if timeout is None else timeout
    owner = f"custom-try:{server.custom_plan}:{server.name}"
    with _one_at_a_time(server.custom_plan, server.name):
        try:
            config = build.server_config(
                server, key if server.custom.needs_key else None, blocks, project_root=project_root
            )
        except ValueError as exc:
            raise TryRefused(f"Its spec or files aren't valid: {exc}") from None
        if config.blocked:
            raise TryRefused(build.POLICY_BLOCKED)
        # The key is hidden from every log record while the call runs.
        scrub.register(owner, config.secrets)
        try:
            started = False
            try:
                async with asyncio.timeout(limit):
                    async with open_session(config, min(limit, TRY_START_SECONDS), limit) as session:
                        started = True
                        result = await session.call_tool(
                            tool.name, checked, read_timeout_seconds=timedelta(seconds=limit)
                        )
            except Exception as exc:  # noqa: BLE001 -- shown, scrubbed
                timed = any(isinstance(leaf, TimeoutError) for leaf in _leaves(exc))
                if timed and not started:
                    return TryResult(ok=False, text=DIDNT_START)
                if timed:
                    return TryResult(ok=False, text=timed_out(limit))
                return TryResult(ok=False, text=f"It didn't run: {failure_reason(exc, config, limit)}")
            text = scrub.scrub(_text(result), config.secrets)
            if len(text) > MAX_TEXT_CHARS:
                text = text[:MAX_TEXT_CHARS]
            return TryResult(ok=not bool(getattr(result, "isError", False)), text=text)
        finally:
            scrub.register(owner, ())


# ---- MCP Inspector -------------------------------------------------------------


@dataclass(frozen=True)
class InspectorCommand:
    folder: str
    python: str
    command: str
    notes: tuple[str, ...]


def inspector_command(server: ServerSummary) -> InspectorCommand | None:
    """The command that opens this custom server in the MCP Inspector, to
    run in your own terminal: the Inspector starts the same server (the
    backend's Python on its `server.py`) over stdio. None for one that
    isn't a custom server of a plan."""
    if server.origin != "custom" or server.custom is None or not server.custom_plan:
        return None
    try:
        folder = build.server_dir(server.custom_plan, server.name)
    except ValueError:
        return None
    python = sys.executable
    # The Inspector's documented form: `-e KEY=value -- command args`. The
    # key is never in the command: the shell expands it from your own
    # environment when you run it.
    env = f'-e {build.KEY_ENV}="${build.KEY_ENV}" ' if server.custom.needs_key else ""
    command = (
        f"cd {shlex.quote(str(folder))} && "
        f"npx @modelcontextprotocol/inspector {env}-- {shlex.quote(python)} -I server.py"
    )
    notes = [INSPECTOR_NODE_NOTE]
    if server.custom.needs_key:
        notes.append(INSPECTOR_KEY_NOTE)
    return InspectorCommand(folder=str(folder), python=python, command=command, notes=tuple(notes))


def try_tools(server: ServerSummary) -> list[dict]:
    """The tools of a custom server as "Try a tool" builds its form: each
    one's params (name, type, where, required, description) and whether it
    can make changes. Descriptions are model-written: shown as text."""
    if server.custom is None:
        return []
    return [
        {
            "name": tool.name,
            "description": tool.description,
            "method": tool.method,
            "can_make_changes": tool.method != "GET",
            "params": [
                {
                    "name": p.name,
                    "type": p.type,
                    "location": p.location,
                    "required": p.required,
                    "description": p.description,
                }
                for p in tool.params
            ],
        }
        for tool in server.custom.tools
    ]
