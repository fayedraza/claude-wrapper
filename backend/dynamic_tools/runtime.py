"""Agents calling the tools of their approved MCP servers (Story 4.1b).

An agent's servers are its required MCP nodes' servers, after Pre-Flight.
Each is re-resolved from the current configuration by name and scope when
the agent's Claude call starts, and re-checked (approved, policy,
startable); one that no longer resolves is not started and is recorded as
a server problem. The rest are started in parallel, each owned by a task of
its own for the life of the call (`ToolBox`), and stopped when the call
ends, however it ends. A server that fails to start is recorded and left
out; the agent goes on without it.

Tools: only those listed at approval (`mcp_server.tools`), matched against
the server's current list; newer ones are not offered, and the record says
how many. Names are namespaced `<server>__<tool>`. What is offered is fixed
on the agent's first call (`ToolActivity`), so a push or an answer sends
Claude the same tool definitions as before: changing them would make its
earlier thinking invalid.

Calls: each input is checked against the tool's schema first (never
fetching a remote `$ref`); every call is limited in time; a failure of any
kind becomes an error result the agent can read, never a failed agent.
Inputs and results are scrubbed of the server's configured secrets before
they are sent to Claude, stored or shown; a server's configuration is never
sent. At most `MAX_TOOL_CALLS` calls are run per agent, across all its
calls; refused calls (an unknown tool, invalid input, over the limit) don't
count. A server that dies mid-call is moved to unavailable, and later calls
to it fail at once.

Servers are keyed by (name, scope) throughout, so two servers with the same
name in different scopes never mix.

Story 4.3a: a server found in the MCP Registry (origin `registry`, scope
`run`) is built from its install spec in the plan and the credentials given
for this run (`credentials.py`), never from the configuration; the
organisation's policy lists apply. All its tools are offered, flagged from
their annotations. One the developer chose to go on without is left out. If
it fails to start with the credentials given, `SetupRejected` is raised
before any Claude call, so the agent can ask for them again.

Story 4.3f: a company's own hosted server that signs you in starts with
the run's personal token (`Authorization: Bearer`) or its sign-in
(`oauth.provider_for`, memory only); refused, the agent asks again.

Story 4.2: a server you revoked during the run is never started again in
it; each call records it as unavailable ("You revoked <server> during the
run.").

Story 4.4: a custom server (origin `custom`) runs the fixed FastMCP
template on the plan's validated spec, with the backend's own Python, and
the key given for this run in `CUSTOM_API_KEY` only (`custom.build`). Only
the spec's tools are offered.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anyio

from brain.meta_planner.models import AgentSpec
from brain.meta_planner.preflight import checklist_item

from . import credentials, discovery, oauth, registry, revoked, scrub
from .config import Policy, current_policy
from .discovery import (
    MAX_TOOL_PAGES,
    _cap,
    _seconds,
    clean_text,
    configured_servers,
    failure_reason,
    open_session,
    without_starting,
)
from .models import ServerConfig, ServerSummary, ServerTool

logger = logging.getLogger(__name__)

MAX_TOOL_CALLS = 50
CALL_TIMEOUT_SECONDS = 60.0
# How long a server may take to start (tests make it shorter).
START_TIMEOUT_SECONDS = discovery.START_TIMEOUT_SECONDS
# Longest recorded input or result summary, in characters.
MAX_SUMMARY_CHARS = 300
# Longest server or tool name, and server problem, recorded.
MAX_NAME_CHARS = 200
MAX_PROBLEM_CHARS = 1000
# Longest tool result sent to Claude, in characters.
MAX_RESULT_CHARS = 100_000
# Tool result characters one agent may send Claude in all; past it, each
# later result is cut to `CUT_RESULT_CHARS`.
RESULT_BUDGET_CHARS = 400_000
CUT_RESULT_CHARS = 2_000
MAX_DESCRIPTION_CHARS = 2_000
# How long stopping the servers may take before they are cancelled.
CLOSE_TIMEOUT_SECONDS = 10.0
LIMIT_MESSAGE = f"Tool call limit ({MAX_TOOL_CALLS}) reached. Finish with what you have."
LIMIT_NOTE = "Tool call limit reached; finish without tools."
CANCELLED_NOTE = "Stopped while it ran; it may have run."

TOOL_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")
_UNSAFE = re.compile(r"[^a-zA-Z0-9_-]")
_EMPTY_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}

ServerKey = tuple[str, str]  # (name, scope)

# Why a server isn't available to an agent's call (Story 4.1c).
FAILED_TO_START = "failed_to_start"
NOT_CONFIGURED = "not_configured"
MOVED_SCOPE = "moved_scope"
STOPPED = "stopped"
SKIPPED = "skipped"
# Story 4.2: you revoked it during the run.
REVOKED = "revoked"


@dataclass(frozen=True)
class Rejection:
    """A found server that refused the credentials given for it: its key,
    the values it was started with (to forget only those), and the
    scrubbed reason."""

    server: str
    scope: str
    used: dict[str, str] | None
    reason: str
    # Story 4.3f: how the server signs you in ("keys": 4.3a credentials),
    # and the company's name.
    kind: str = "keys"
    title: str = ""

    @property
    def key(self) -> ServerKey:
        return (self.server, self.scope)

    @property
    def message(self) -> str:
        if self.kind == "token":
            return f"{oauth.TOKEN_REJECTED}: {self.reason}"
        if self.kind in ("oauth", "oauth-client"):
            return f"The {self.title or self.server} sign-in expired or was refused; sign in again ({self.reason})"
        return f"{self.server} didn't start with that key: {self.reason}"


class SetupRejected(Exception):
    """Found servers refused the credentials given for them (Story 4.3a),
    every one of them. Raised before any Claude call, once every server
    this call started has been stopped."""

    def __init__(self, rejections: list[Rejection]) -> None:
        super().__init__("; ".join(r.message for r in rejections))
        self.rejections = rejections


_AUTH_WORDS = ("unauthori", "forbidden", "authenticat", "api key", "api_key", "apikey", "invalid key", "invalid token", "credential")


def _auth_failure(exc: BaseException) -> bool:
    """Whether a failed start looks like rejected credentials: HTTP 401 or
    403, or an MCP error that says so."""
    import httpx
    from mcp import McpError

    from .discovery import _leaves

    for leaf in _leaves(exc):
        if isinstance(leaf, oauth.SignInNeeded):
            return True
        if isinstance(leaf, httpx.HTTPStatusError) and leaf.response.status_code in (401, 403):
            return True
        if isinstance(leaf, McpError) and any(word in str(leaf).lower() for word in _AUTH_WORDS):
            return True
    return False


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def approved_servers(agent: AgentSpec) -> list[ServerSummary]:
    """The servers of an agent's required MCP nodes (after Pre-Flight, the
    approved ones), once each by (name, scope)."""
    servers: dict[ServerKey, ServerSummary] = {}
    for node in agent.nodes:
        if not node.required or node.mcp_server is None:
            continue
        item = checklist_item(node)
        if item is None or item[0] != "mcp":
            continue
        servers.setdefault((node.mcp_server.name, node.mcp_server.scope), node.mcp_server)
    return list(servers.values())


def scrub_value(value: Any, secrets: Iterable[str]) -> Any:
    """`value` with every string in it (keys included) scrubbed."""
    secrets = tuple(secrets)
    if isinstance(value, str):
        return scrub.scrub_known(scrub.scrub(value, secrets))
    if isinstance(value, list):
        return [scrub_value(v, secrets) for v in value]
    if isinstance(value, dict):
        return {scrub_value(str(k), secrets): scrub_value(v, secrets) for k, v in value.items()}
    return value


def summarize(text: str, secrets: Iterable[str] = ()) -> str:
    """One short, scrubbed line for the record."""
    return _cap(clean_text(scrub.scrub_known(scrub.scrub(text, tuple(secrets)))), MAX_SUMMARY_CHARS)


def _short_name(text: str) -> str:
    return _cap(clean_text(text), MAX_NAME_CHARS)


def tool_prefix(server: str) -> str:
    """The start of every tool name offered from `server`."""
    return _UNSAFE.sub("_", f"{server}__")[:128]


def tool_name(server: str, tool: str, taken: set[str]) -> str:
    """`<server>__<tool>`, made valid for Claude and unique among `taken`."""
    base = (tool_prefix(server) + _UNSAFE.sub("_", tool))[:128] or "tool"
    name, n = base, 2
    while name in taken:
        suffix = f"_{n}"
        name = base[: 128 - len(suffix)] + suffix
        n += 1
    return name


@dataclass(frozen=True)
class Route:
    """Where an offered tool goes: its server and scope, its name there,
    the input schema it was listed with (empty: not checked here), and
    whether it was approved as one that can make changes."""

    server: str
    scope: str
    tool: str
    schema: dict[str, Any]
    can_make_changes: bool = True

    @property
    def key(self) -> ServerKey:
        return (self.server, self.scope)


@dataclass
class ToolActivity:
    """One agent's tool use across all its calls, pushes and answers: the
    calls made, the calls running now, server problems, the servers not
    available to its current or last call, and what it was offered (fixed
    on its first call). `count` is the calls actually run. `on_change` is
    called after every change, on the agent's thread, with what changed:
    `CHANGE_ACTIVE` when only the running calls did (a call starting),
    `CHANGE_RECORD` otherwise."""

    cap: int = MAX_TOOL_CALLS
    count: int = 0
    calls: list[dict[str, Any]] = field(default_factory=list)
    # The calls running now (Story 4.1c): server, tool, can_make_changes,
    # started_at. Live only: shown while they run, never saved.
    active: list[dict[str, Any]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    # The servers its current or last call couldn't use (Story 4.1c):
    # {server, scope, reason_kind}, reset as each call starts.
    unavailable: list[dict[str, str]] = field(default_factory=list)
    on_change: Callable[[str], None] | None = None
    offered: list[dict[str, Any]] | None = None
    routes: dict[str, Route] = field(default_factory=dict)
    # Tool result characters sent to Claude so far.
    result_chars: int = 0

    @property
    def limit_reached(self) -> bool:
        return self.count >= self.cap

    def _changed(self, what: str = "record") -> None:
        if self.on_change is not None:
            try:
                self.on_change(what)
            except Exception:  # noqa: BLE001 -- recording must never fail the agent
                logger.exception("recording tool activity failed")

    def add_problem(self, text: str) -> None:
        text = _cap(text, MAX_PROBLEM_CHARS)
        if text not in self.problems:
            self.problems.append(text)
            self._changed()

    def new_call(self) -> None:
        """A Claude call starts: no server is unavailable to it yet."""
        if self.unavailable:
            self.unavailable = []
            self._changed()

    def add_unavailable(self, server: str, scope: str, reason_kind: str, problem: str) -> None:
        """A server this call can't use, and the problem as text."""
        entry = {"server": _short_name(server), "scope": scope, "reason_kind": reason_kind}
        changed = False
        if entry not in self.unavailable:
            self.unavailable.append(entry)
            changed = True
        text = _cap(problem, MAX_PROBLEM_CHARS)
        if text not in self.problems:
            self.problems.append(text)
            changed = True
        if changed:
            self._changed()

    def start(self, call: dict[str, Any]) -> None:
        """A call to a server starts."""
        self.active.append(call)
        self._changed("active")

    def _drop(self, active: dict[str, Any] | None) -> bool:
        for i, running in enumerate(self.active):
            if running is active:
                del self.active[i]
                return True
        return False

    def end(self, active: dict[str, Any]) -> None:
        """A started call ends without a record (one is normally written
        with `record`, which ends it too)."""
        if self._drop(active):
            self._changed()

    def record(self, call: dict[str, Any], ending: dict[str, Any] | None = None) -> None:
        """Record a finished call, ending its running entry in the same
        change."""
        self._drop(ending)
        self.calls.append(call)
        self._changed()


@dataclass(frozen=True)
class ToolUse:
    id: str
    name: str
    input: Any


@dataclass
class _Running:
    config: ServerConfig
    done: asyncio.Event
    task: asyncio.Task
    session: Any = None


def _result_text(result: Any) -> str:
    """A tool result as text: its text parts; other kinds are named."""
    parts: list[str] = []
    for item in getattr(result, "content", None) or []:
        kind = getattr(item, "type", None)
        if kind == "text":
            parts.append(getattr(item, "text", "") or "")
        elif kind == "resource":
            resource = getattr(item, "resource", None)
            text = getattr(resource, "text", None)
            parts.append(text if isinstance(text, str) else f"[resource {getattr(resource, 'uri', '')}]")
        elif kind == "resource_link":
            parts.append(f"[link {getattr(item, 'uri', '')}]")
        else:
            parts.append(f"[{kind or 'content'} not shown]")
    text = "\n".join(parts)
    structured = getattr(result, "structuredContent", None)
    if not text.strip() and structured is not None:
        text = json.dumps(structured, ensure_ascii=False, default=str)
    return text


CONNECTION_LOST = "the connection to it closed"


def _connection_lost(exc: BaseException) -> bool:
    from mcp import McpError

    if isinstance(exc, (anyio.ClosedResourceError, anyio.BrokenResourceError, anyio.EndOfStream)):
        return True
    return isinstance(exc, McpError) and "connection closed" in str(exc).lower()


def _no_retrieval(uri: str) -> Any:
    from referencing.exceptions import NoSuchResource

    raise NoSuchResource(ref=uri)


def _validator_class(schema: dict[str, Any]) -> Any:
    """The validator for `schema`, or None if the schema itself is invalid."""
    import jsonschema
    from jsonschema.exceptions import SchemaError

    cls = jsonschema.validators.validator_for(schema)
    try:
        cls.check_schema(schema)
    except SchemaError:
        return None
    return cls


def _invalid_input(schema: dict[str, Any], value: Any) -> str | None:
    """Why `value` doesn't fit `schema`, or None. Never fetches a remote
    `$ref`; a schema that can't be used to check is left to the server."""
    if not isinstance(value, dict):
        return "the input must be an object"
    if not schema:
        return None
    try:
        from jsonschema.exceptions import best_match
        from referencing import Registry

        cls = _validator_class(schema)
        if cls is None:
            return None
        validator = cls(schema, registry=Registry(retrieve=_no_retrieval))
        error = best_match(validator.iter_errors(value))
    except Exception:  # noqa: BLE001 -- an unusable schema isn't the agent's error
        return None
    if error is None:
        return None
    where = "/".join(str(p) for p in error.absolute_path)
    return f"{error.message}" + (f" (at {where})" if where else "")


class ToolBox:
    """The running servers of one agent's Claude call. Use as an async
    context manager inside that call's event loop: entering starts the
    servers (and, on the agent's first call, decides what is offered);
    leaving stops every one of them."""

    def __init__(
        self,
        project_root: Path,
        servers: list[ServerSummary],
        activity: ToolActivity,
        run_id: str | None = None,
    ) -> None:
        self._project_root = project_root
        self._servers = servers
        self.activity = activity
        # Story 4.3a: the run whose credentials found servers start with.
        self._run_id = run_id
        # Found servers that refused the credentials given.
        self._rejected: list[Rejection] = []
        # The credentials each found server is started with.
        self._used: dict[ServerKey, dict[str, str] | None] = {}
        # Story 4.3f: how each found server signs you in, its title, and
        # (sign-ins) set when the sign-in is lost mid-call.
        self._kinds: dict[ServerKey, str] = {}
        self._titles: dict[ServerKey, str] = {}
        self._lost: dict[ServerKey, asyncio.Event] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._running: dict[ServerKey, _Running] = {}
        # Every server task started, with the event that ends it.
        self._hosts: list[tuple[asyncio.Event, asyncio.Task]] = []
        # (name, scope) -> why it isn't running now.
        self.unavailable: dict[ServerKey, str] = {}
        self._closing = False

    @property
    def tools(self) -> list[dict[str, Any]]:
        return list(self.activity.offered or [])

    # ---- lifetime ------------------------------------------------------

    async def __aenter__(self) -> ToolBox:
        try:
            await self._open()
        except BaseException:
            await self._close()
            raise
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._close()

    def _found_config(self, summary: ServerSummary, policy: Policy) -> ServerConfig | None:
        """A found server's config, from its install spec and this run's
        credentials; None (recorded as unavailable) if it can't start."""
        key = (summary.name, summary.scope)
        why = credentials.skip_reason(self._run_id, key)
        if why is not None:
            self._unavailable(key, f"{summary.name} wasn't used: {why}", SKIPPED)
            return None
        given = credentials.get(self._run_id, key)
        kind = oauth.kind_of(summary)
        extra: dict = {}
        if kind == "token":
            token = (given or {}).get("token")
            if not token:
                self._unavailable(key, f"{summary.name} wasn't started: it needs a token", FAILED_TO_START)
                return None
            extra = {"bearer": token}
        elif kind is not None:
            auth = oauth.provider_for(self._run_id, summary, self._lost_callback(key))
            if auth is None:
                self._unavailable(key, f"{summary.name} wasn't started: you haven't signed in", FAILED_TO_START)
                return None
            extra = {"auth": auth}
        missing = [n.name for n in summary.setup_needs if not (given or {}).get(n.name)]
        if missing:
            self._unavailable(key, f"{summary.name} wasn't started: it needs {', '.join(missing)}", FAILED_TO_START)
            return None
        try:
            config = registry.server_config(
                summary, None if kind is not None else given, self._project_root, policy.blocks, **extra
            )
        except registry.InvalidInstallSpec as exc:
            self._unavailable(
                key, f"{summary.name} wasn't started: its install details aren't valid ({exc})", FAILED_TO_START
            )
            return None
        self._used[key] = given
        if kind is not None:
            self._kinds[key] = kind
            self._titles[key] = oauth.title_of(summary)
        record = without_starting(config)
        if record is not None:
            self._unavailable(key, f"{summary.name} wasn't started: {record.reason}", FAILED_TO_START)
            return None
        return config

    def _custom_config(self, summary: ServerSummary, policy: Policy) -> ServerConfig | None:
        """Story 4.4: a custom server's config, from the plan's spec and
        the key given for this run; None (recorded) if it can't start."""
        from .custom import build as custom_build

        key = (summary.name, summary.scope)
        why = credentials.skip_reason(self._run_id, key)
        if why is not None:
            self._unavailable(key, f"{summary.name} wasn't used: {why}", SKIPPED)
            return None
        given = credentials.get(self._run_id, key) or {}
        missing = [n.name for n in summary.setup_needs if not given.get(n.name)]
        if missing:
            self._unavailable(key, f"{summary.name} wasn't started: it needs {', '.join(missing)}", FAILED_TO_START)
            return None
        try:
            config = custom_build.server_config(
                summary, given.get(custom_build.KEY_ENV), policy.blocks, self._project_root
            )
        except (OSError, ValueError) as exc:
            self._unavailable(
                key, f"{summary.name} wasn't started: its spec or files aren't valid ({type(exc).__name__})", FAILED_TO_START
            )
            return None
        self._used[key] = given or None
        record = without_starting(config)
        if record is not None:
            self._unavailable(key, f"{summary.name} wasn't started: {record.reason}", FAILED_TO_START)
            return None
        return config

    def _resolve(self) -> list[ServerConfig]:
        configs = configured_servers(self._project_root)
        by_key = {(c.name, c.scope): c for c in configs}
        wanted: list[ServerConfig] = []
        # One read of the organisation's policy for this whole pass.
        policy = current_policy() if any(s.origin in ("registry", "custom") for s in self._servers) else None
        for summary in self._servers:
            key = (summary.name, summary.scope)
            if revoked.is_revoked(self._run_id, key):
                # Story 4.2: never started again in this run.
                self._unavailable(key, revoked.problem(summary.name), REVOKED)
                continue
            if summary.origin == "custom":
                assert policy is not None
                built = self._custom_config(summary, policy)
                if built is not None:
                    wanted.append(built)
                continue
            if summary.origin == "registry":
                assert policy is not None
                found = self._found_config(summary, policy)
                if found is not None:
                    wanted.append(found)
                continue
            config = by_key.get(key)
            if config is None:
                other = next((c for c in configs if c.name == summary.name), None)
                if other is not None:
                    problem = (
                        f"{summary.name} is now configured in the {other.scope} scope, not the {summary.scope} "
                        "scope it was approved in, so it wasn't started"
                    )
                    kind = MOVED_SCOPE
                else:
                    problem = f"{summary.name} is no longer in your configuration, so it wasn't started"
                    kind = NOT_CONFIGURED
                self._unavailable(key, problem, kind)
                continue
            record = without_starting(config)
            if record is not None:
                self._unavailable(key, f"{summary.name} wasn't started: {record.reason}", FAILED_TO_START)
                continue
            wanted.append(config)
        return wanted

    def _unavailable(self, key: ServerKey, problem: str, reason_kind: str) -> None:
        self.unavailable[key] = problem
        self.activity.add_unavailable(key[0], key[1], reason_kind, problem)

    def _lost_callback(self, key: ServerKey) -> Callable[[], None]:
        """Story 4.3f: called (on any thread) when a server's sign-in is
        lost; a tool call waiting on it ends at once."""
        event = self._lost.setdefault(key, asyncio.Event())

        def lost() -> None:
            loop = self._loop
            if loop is None:
                return
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass  # the call's loop has closed

        return lost

    async def _open(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.activity.new_call()
        configs = self._resolve()
        await asyncio.gather(*(self._start(config) for config in configs))
        if self._rejected:
            # `__aenter__` stops every server started so far.
            raise SetupRejected(list(self._rejected))
        if self.activity.offered is None:
            await self._choose_tools()

    def _died(self, key: ServerKey, config: ServerConfig, exc: BaseException | None) -> None:
        """A server that stopped while the call still needed it: later
        calls to it fail at once."""
        if self._closing or key not in self._running:
            return
        del self._running[key]
        reason = failure_reason(exc, config, CALL_TIMEOUT_SECONDS) if exc is not None else CONNECTION_LOST
        self._unavailable(key, f"{config.name} stopped: {reason}", STOPPED)

    async def _start(self, config: ServerConfig) -> None:
        loop = asyncio.get_running_loop()
        ready: asyncio.Future = loop.create_future()
        # A failure set after nobody waits any more is still retrieved.
        ready.add_done_callback(lambda f: f.cancelled() or f.exception())
        done = asyncio.Event()
        key = (config.name, config.scope)
        call_timeout = config.tool_timeout or CALL_TIMEOUT_SECONDS
        start_timeout = START_TIMEOUT_SECONDS

        async def host() -> None:
            try:
                async with open_session(config, start_timeout, call_timeout + 5) as session:
                    if not ready.done():
                        ready.set_result(session)
                    await done.wait()
            except Exception as exc:  # noqa: BLE001 -- reported through `ready`, or as the server stopping
                if not ready.done():
                    ready.set_exception(exc)
                else:
                    self._died(key, config, exc)
            finally:
                if not ready.done():
                    ready.cancel()

        task = asyncio.create_task(host())
        self._hosts.append((done, task))
        running = _Running(config=config, done=done, task=task)
        try:
            running.session = await asyncio.wait_for(asyncio.shield(ready), start_timeout * 2 + 5)
        except asyncio.CancelledError:
            if ready.cancelled() and not task.cancelled():
                # The server went away before it was ready; not a stop.
                self._unavailable(key, f"Couldn't start {config.name}: it stopped while starting", FAILED_TO_START)
                done.set()
                return
            raise
        except BaseException as exc:  # noqa: BLE001 -- a failed start is reported on the agent
            reason = failure_reason(exc, config, start_timeout)
            if config.scope == "run" and config.uses_credentials and _auth_failure(exc):
                # A found server that refused its credentials: ask again.
                self._rejected.append(
                    Rejection(
                        key[0], key[1], self._used.get(key), reason, self._kinds.get(key, "keys"), self._titles.get(key, "")
                    )
                )
            else:
                self._unavailable(key, f"Couldn't start {config.name}: {reason}", FAILED_TO_START)
            done.set()
            return
        if task.done():
            # It stopped between being ready and now.
            self._unavailable(key, f"{config.name} stopped right after starting", FAILED_TO_START)
            return
        self._running[key] = running
        if config.scope == "run":
            # Story 4.3b: a found server that started can be kept.
            credentials.mark_started(self._run_id, key)

    async def _close(self) -> None:
        self._closing = True
        self._running.clear()
        for done, _task in self._hosts:
            done.set()
        hosts = [task for _done, task in self._hosts if not task.done()]
        self._hosts.clear()
        if not hosts:
            return
        _, pending = await asyncio.wait(hosts, timeout=CLOSE_TIMEOUT_SECONDS)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.wait(pending, timeout=CLOSE_TIMEOUT_SECONDS)

    # ---- what is offered -------------------------------------------------

    async def _list(self, running: _Running) -> list[Any]:
        tools: list[Any] = []
        cursor: str | None = None
        for _ in range(MAX_TOOL_PAGES):
            with anyio.fail_after(START_TIMEOUT_SECONDS):
                result = await running.session.list_tools(cursor)
            tools.extend(result.tools)
            cursor = result.nextCursor
            if not cursor:
                break
        return tools

    async def _choose_tools(self) -> None:
        offered: list[dict[str, Any]] = []
        routes: dict[str, Route] = {}
        for summary in self._servers:
            key = (summary.name, summary.scope)
            running = self._running.get(key)
            if running is None:
                continue
            config = running.config
            try:
                live = await self._list(running)
            except Exception as exc:  # noqa: BLE001
                reason = failure_reason(exc, config, START_TIMEOUT_SECONDS)
                self.activity.add_problem(f"Couldn't list the tools of {summary.name}: {reason}")
                continue
            approved = {t.name: t for t in summary.tools}
            if summary.origin == "registry" and summary.tools_chosen:
                # Ticked in Pre-Flight: only those, flagged from what it
                # lists now. A ticked tool it no longer lists is a problem.
                live_flags = {
                    clean_text(t.name): not bool(t.annotations and t.annotations.readOnlyHint is True) for t in live
                }
                approved = {
                    clean_text(t.name): ServerTool(name=clean_text(t.name), can_make_changes=live_flags[clean_text(t.name)])
                    for t in summary.tools
                    if clean_text(t.name) in live_flags
                }
                gone = [clean_text(t.name) for t in summary.tools if clean_text(t.name) not in live_flags]
                if gone:
                    noun = "tool" if len(gone) == 1 else "tools"
                    self.activity.add_problem(
                        f"{summary.name}: ticked {noun} not listed now, so not offered: "
                        + _short_name(", ".join(gone))
                    )
            elif summary.origin == "registry":
                # Found online and not listed in Pre-Flight (it needed a
                # key): every tool listed at start is offered, flagged from
                # its own annotations.
                approved = {
                    clean_text(t.name): ServerTool(
                        name=clean_text(t.name),
                        can_make_changes=not bool(t.annotations and t.annotations.readOnlyHint is True),
                    )
                    for t in live
                }
            seen: set[str] = set()
            new = 0
            for tool in live:
                name = clean_text(tool.name)
                if name in seen:
                    continue
                seen.add(name)
                if name not in approved:
                    new += 1
                    continue
                namespaced = tool_name(summary.name, name, set(routes))
                schema = tool.inputSchema if isinstance(tool.inputSchema, dict) else {}
                if schema.get("type") != "object" or _validator_class(schema) is None:
                    if schema:
                        self.activity.add_problem(
                            f"{summary.name}: {_short_name(name)} has an invalid input schema, "
                            "so it is offered without one"
                        )
                    schema = {}
                shown_schema = scrub_value(schema, config.secrets) if schema else _EMPTY_SCHEMA
                description = scrub.scrub_known(
                    scrub.scrub(_cap((tool.description or "").strip(), MAX_DESCRIPTION_CHARS), config.secrets)
                )
                offered.append(
                    {
                        "name": namespaced,
                        "description": description or f"{name} (from the {summary.name} MCP server)",
                        "input_schema": shown_schema,
                    }
                )
                routes[namespaced] = Route(
                    server=summary.name,
                    scope=summary.scope,
                    tool=tool.name,
                    schema=schema,
                    can_make_changes=approved[name].can_make_changes,
                )
            if new:
                noun = "tool" if new == 1 else "tools"
                self.activity.add_problem(f"{summary.name}: {new} new {noun} not offered (not approved)")
        self.activity.offered = offered
        self.activity.routes = routes

    # ---- calls -----------------------------------------------------------

    def _refusal(self, use: ToolUse, route: Route | None) -> str | None:
        """Why a call is refused without running, or None."""
        if route is None:
            return f"Unknown tool: {_cap(clean_text(use.name), 200)}. Use only the tools you were given."
        problem = _invalid_input(route.schema, use.input)
        if problem is not None:
            return f"Invalid input, so the tool wasn't run: {problem}"
        if self.activity.limit_reached:
            return LIMIT_MESSAGE
        return None

    async def run(self, uses: list[ToolUse]) -> list[dict[str, Any]]:
        """Run every call of one round concurrently; one `tool_result`
        block per call, in order. Refused calls (an unknown tool, invalid
        input, over the limit) aren't run and don't count."""
        plans: list[tuple[ToolUse, Route | None, str | None]] = []
        for use in uses:
            route = self.activity.routes.get(use.name)
            refusal = self._refusal(use, route)
            if refusal is None and route is not None and route.key in self._running:
                self.activity.count += 1
            plans.append((use, route, refusal))
        return list(await asyncio.gather(*(self._one(use, route, refusal) for use, route, refusal in plans)))

    def _record(
        self, use: ToolUse, route: Route | None, secrets, outcome: str, result: str, started, at, active=None
    ) -> None:
        self.activity.record(
            {
                "server": _short_name(route.server) if route is not None else "",
                "tool": _short_name(route.tool if route is not None else use.name),
                "can_make_changes": route.can_make_changes if route is not None else False,
                "input_summary": summarize(json.dumps(use.input, ensure_ascii=False, default=str), secrets),
                "outcome": outcome,
                "result_summary": summarize(result, secrets),
                "duration_seconds": round(time.monotonic() - started, 3),
                "at": at,
            },
            ending=active,
        )

    def _fit(self, text: str) -> str:
        """Cut a result to the per-result limit, and to `CUT_RESULT_CHARS`
        once the agent's results have used their budget."""
        activity = self.activity
        limit = MAX_RESULT_CHARS
        note = f"\n[... truncated at {MAX_RESULT_CHARS} characters]"
        if activity.result_chars >= RESULT_BUDGET_CHARS:
            limit = CUT_RESULT_CHARS
            note = (
                f"\n[... cut to {CUT_RESULT_CHARS} characters: this agent's tool results have passed "
                f"{RESULT_BUDGET_CHARS} characters]"
            )
        if len(text) > limit:
            text = text[:limit] + note
        activity.result_chars += len(text)
        return text

    async def _one(self, use: ToolUse, route: Route | None, refusal: str | None) -> dict[str, Any]:
        at = _now()
        started = time.monotonic()
        running = self._running.get(route.key) if route is not None else None
        secrets = running.config.secrets if running is not None else ()
        active: dict[str, Any] | None = None
        if refusal is not None:
            text, is_error, outcome = refusal, True, "refused"
        elif running is None:
            assert route is not None
            reason = self.unavailable.get(route.key)
            text = f"The {route.server} server isn't running, so its tools can't be used now."
            text += f" ({reason})" if reason else ""
            is_error, outcome = True, "error"
        else:
            assert route is not None
            # Shown live while it runs (Story 4.1c).
            active = {
                "server": _short_name(route.server),
                "tool": _short_name(route.tool),
                "can_make_changes": route.can_make_changes,
                "started_at": at,
            }
            self.activity.start(active)
            try:
                text, is_error = await self._call(running, route, use.input)
            except asyncio.CancelledError:
                try:
                    self._record(use, route, secrets, "cancelled", CANCELLED_NOTE, started, at, active)
                finally:
                    self.activity.end(active)
                raise
            except BaseException:
                self.activity.end(active)
                raise
            outcome = "error" if is_error else "ok"
        try:
            text = self._fit(scrub.scrub_known(scrub.scrub(text, secrets)))
            self._record(use, route, secrets, outcome, text, started, at, active)
        finally:
            if active is not None:
                self.activity.end(active)
        return {
            "type": "tool_result",
            "tool_use_id": use.id,
            "content": text if text.strip() else "(no output)",
            "is_error": is_error,
        }

    def _expired(self, key: ServerKey) -> str:
        title = self._titles.get(key) or key[0]
        return f"The {title} sign-in expired; you'll be asked to sign in again."

    async def _call(self, running: _Running, route: Route, arguments: dict[str, Any]) -> tuple[str, bool]:
        config = running.config
        timeout = config.tool_timeout or CALL_TIMEOUT_SECONDS
        lost = self._lost.get(route.key)
        try:
            with anyio.fail_after(timeout):
                call = asyncio.ensure_future(
                    running.session.call_tool(route.tool, arguments, read_timeout_seconds=timedelta(seconds=timeout + 5))
                )
                if lost is not None:
                    # Story 4.3f: a sign-in lost mid-call ends it at once (an
                    # SSE server would otherwise leave it waiting).
                    waiter = asyncio.ensure_future(lost.wait())
                    try:
                        await asyncio.wait({call, waiter}, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        waiter.cancel()
                    if lost.is_set() and not call.done():
                        call.cancel()
                        await asyncio.gather(call, return_exceptions=True)
                if lost is not None and lost.is_set() and (not call.done() or call.cancelled() or call.exception()):
                    self._died(route.key, config, None)
                    return self._expired(route.key), True
                result = await call
        except TimeoutError:
            return f"The tool timed out: it didn't respond within {_seconds(timeout)}.", True
        except Exception as exc:  # noqa: BLE001 -- the agent reads the failure and goes on
            if lost is not None and lost.is_set():
                self._died(route.key, config, None)
                return self._expired(route.key), True
            if _connection_lost(exc) or running.task.done():
                # The server exited: a stdio server's session sees only
                # its connection close, never an error of its own.
                self._died(route.key, config, None)
                return f"The tool call failed: {config.name} stopped ({CONNECTION_LOST}).", True
            return f"The tool call failed: {failure_reason(exc, config, timeout)}", True
        return _result_text(result), bool(getattr(result, "isError", False))
