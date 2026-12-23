"""Building a custom MCP server during planning (Story 4.4).

For one capability: ask Claude for a tool spec (`ask_spec`: one
`messages.parse` call, plus one retry with the validation errors), write
the server's files (`materialize`: `spec.json` and a copy of the fixed
template as `server.py`, under `~/.claude-wrapper/servers/<plan>/<name>/`,
never inside a project), start it locally and list its tools (`check`: no
network call, as the API is called only when a tool is), and describe it as
a `ServerSummary` with origin "custom".

The spec call is given only the service word, the need word and the
needed-tool phrases (all sanitised by the planner) and the model's own
knowledge: never the intent, file names or code.

At run time (`server_config`) the files are written again from the plan's
stored spec, and the server runs with the backend's own Python
(`sys.executable -I server.py`): no uv, uvx or npx, nothing installed. Its
environment holds only `CUSTOM_API_KEY` (the key given in the setup
drawer), never the backend's own.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import sys
import time
import uuid
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .. import registry, scrub
from ..models import ServerConfig, ServerSummary, ServerTool, SetupNeed
from . import spec as spec_rules
from .spec import CustomSpec

logger = logging.getLogger(__name__)

TEMPLATE_PATH = Path(__file__).with_name("template.py")
KEY_ENV = "CUSTOM_API_KEY"
SERVERS_DIR_NAME = "servers"
# Kept a little longer than the plan (24 h), then removed.
KEEP_SECONDS = 24 * 60 * 60 + 60 * 60
START_TIMEOUT_SECONDS = 15.0
MAX_TOKENS = 4000
MAX_BUILDS = 4
LABEL = "custom: built with FastMCP"

_PLAN_ID = re.compile(r"^[a-z0-9]{8,64}$")
_NAME = re.compile(r"^custom-[a-z0-9]{2,20}(?:-[0-9]{1,2})?$")

SPEC_SYSTEM = """\
You write the tool spec of a small MCP server for one web service's public \
HTTP API. You write no code: a fixed server reads your spec and makes one \
HTTP request per tool call.

From your own knowledge of the service's API, give:
- base_url: the API's https base URL (a public host, no port, no query), \
e.g. "https://api.example.com/v1".
- docs_url: the https URL of its API docs, if you know it; else null.
- auth: how the API takes a key. kind "none" if it needs none; "header" \
with the header `name` (e.g. "Authorization" with prefix "Bearer ", or \
"X-Api-Key" with no prefix); or "query" with the query parameter `name`. \
how_to_get: one plain sentence on how a developer gets a key. signup_url: \
the https page where they sign up or create a key, if you know it.
- tools: 1 to 8, covering the tools the task needs. Each has a snake_case \
name (at most 40 characters), a one-line description (at most 300 \
characters), an HTTP method, a path under the base URL made of literal \
segments and {param} placeholders (e.g. "/notes/{note_id}"; no "..", no \
query string, no host), and params. Each param has a name, a type \
(string, integer, number or boolean), where it goes ("path" for a \
{placeholder}, which must be required; "query"; or "body" for a JSON body, \
never on GET), whether it is required, and a one-line description.

Use only endpoints you are confident the real API has. Prefer GET tools \
for reading. The key is never part of the spec."""


@dataclass(frozen=True)
class CustomRequest:
    """One custom server to build: the service word and its title, the
    need word, the tool phrases the step needs (all sanitised), and why
    it is built (shown in Pre-Flight)."""

    service: str
    title: str
    need: str
    tools_needed: tuple[str, ...] = ()
    reason: str = ""


@dataclass(frozen=True)
class CustomOutcome:
    request: CustomRequest
    server: ServerSummary | None = None
    # Why there is no server, in plain words.
    problem: str | None = None


# ---- the spec call -------------------------------------------------------


class SpecRejected(Exception):
    """No valid spec: the reason, in plain words."""


def _request_text(request: CustomRequest) -> str:
    lines = [f"Service: {request.service}", f"Need: {request.need or request.service}"]
    if request.tools_needed:
        lines.append("Tools the task needs: " + "; ".join(request.tools_needed))
    return "\n".join(lines)


def _parse(client: Any, model: str, messages: list[dict]) -> CustomSpec:
    import anthropic

    try:
        response = client.messages.parse(
            model=model, max_tokens=MAX_TOKENS, system=SPEC_SYSTEM, messages=messages, output_format=CustomSpec
        )
    except ValidationError as exc:
        raise SpecRejected("Claude's spec wasn't in the expected form") from exc
    except (anthropic.AnthropicError, TypeError) as exc:
        raise SpecRejected(f"Claude couldn't write a spec ({type(exc).__name__})") from exc
    parsed = getattr(response, "parsed_output", None)
    if not isinstance(parsed, CustomSpec):
        raise SpecRejected("Claude didn't return a spec")
    return parsed


def ask_spec(client: Any, model: str, request: CustomRequest) -> CustomSpec:
    """A validated spec for `request`, or `SpecRejected`. One retry, with
    the rules the first spec broke."""
    messages: list[dict] = [{"role": "user", "content": _request_text(request)}]
    first = _parse(client, model, messages)
    found = spec_rules.problems(first)
    if not found:
        return spec_rules.cleaned(first)
    messages += [
        {"role": "assistant", "content": first.model_dump_json(by_alias=True)},
        {
            "role": "user",
            "content": "That spec breaks these rules:\n- " + "\n- ".join(found) + "\nWrite the whole spec again, fixed.",
        },
    ]
    second = _parse(client, model, messages)
    found = spec_rules.problems(second)
    if found:
        raise SpecRejected(found[0])
    return spec_rules.cleaned(second)


# ---- files -----------------------------------------------------------------


def servers_root() -> Path:
    # Read per call: tests point HOME somewhere else.
    return Path.home() / ".claude-wrapper" / SERVERS_DIR_NAME


def server_dir(plan_id: str, name: str) -> Path:
    """Where a custom server's files are. `ValueError` for a plan id or
    name that isn't one this app makes."""
    if not _PLAN_ID.fullmatch(plan_id or "") or not _NAME.fullmatch(name or ""):
        raise ValueError("not a custom server's plan or name")
    return servers_root() / plan_id / name


def _private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise OSError(f"{path.name} isn't a folder")
    os.chmod(path, 0o700)


def _write(path: Path, data: bytes) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class InsideProject(ValueError):
    """The project folder holds `~/.claude-wrapper` (it is at or above it):
    a custom server's files would be inside the project."""


INSIDE_PROJECT = (
    "your project folder contains ~/.claude-wrapper, where custom servers are kept, "
    "so none can be built for it; choose a project folder inside your home folder instead"
)


def check_project(project_root: Path | None) -> None:
    """`InsideProject` when the servers' folder would be in the project."""
    if project_root is None:
        return
    project = project_root.resolve()
    target = servers_root().resolve()
    if target == project or project in target.parents:
        raise InsideProject(INSIDE_PROJECT)


KEY_PATTERN = re.compile(r"[\x21-\x7e]{1,4096}")


def key_problem(key: str | None) -> str | None:
    """Story 4.4 review: an API key is printable ASCII with no whitespace."""
    if key is None or KEY_PATTERN.fullmatch(key):
        return None
    return "An API key is printable ASCII characters with no spaces or line breaks."


def materialize(plan_id: str, name: str, spec: CustomSpec, project_root: Path | None = None) -> Path:
    """Write `spec.json` and the template as `server.py` (each 0600, in
    folders made 0700). Written afresh every time, from the validated spec
    and the shipped template. Never inside `project_root`."""
    folder = server_dir(plan_id, name)
    root = servers_root()
    check_project(project_root)
    for path in (root.parent, root, root / plan_id, folder):
        _private_dir(path)
    _write(folder / "spec.json", spec.as_json().encode("utf-8"))
    _write(folder / "server.py", TEMPLATE_PATH.read_bytes())
    os.utime(root / plan_id)
    return folder


def remove_plan(plan_id: str) -> None:
    """Delete every custom server built for a plan."""
    if not _PLAN_ID.fullmatch(plan_id or ""):
        return
    shutil.rmtree(servers_root() / plan_id, ignore_errors=True)


def sweep(keep_seconds: float = KEEP_SECONDS, now: float | None = None) -> int:
    """Delete the servers of plans that have expired (by the folder's last
    write). Returns how many plans' folders were removed."""
    root = servers_root()
    if not root.is_dir():
        return 0
    now = time.time() if now is None else now
    removed = 0
    for entry in root.iterdir():
        if not _PLAN_ID.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir():
            continue
        try:
            if now - entry.stat().st_mtime < keep_seconds:
                continue
        except OSError:
            continue
        shutil.rmtree(entry, ignore_errors=True)
        removed += 1
    return removed


# ---- running ---------------------------------------------------------------


def command_of(summary: ServerSummary) -> list[str]:
    """The command a custom server runs with (for the policy lists).
    `ValueError` if it isn't one."""
    if summary.custom_plan is None:
        raise ValueError("not a custom server")
    return [sys.executable, "-I", str(server_dir(summary.custom_plan, summary.name) / "server.py")]


def server_config(
    summary: ServerSummary,
    key: str | None,
    blocks: Callable[[str, list[str] | None, str | None], bool] | None = None,
    project_root: Path | None = None,
) -> ServerConfig:
    """How a custom server runs: the backend's own Python, isolated (`-I`),
    on its `server.py`, with only `CUSTOM_API_KEY` in its environment.
    The files are written again from the plan's spec (validated again).
    `ValueError` if the spec or its place isn't valid."""
    if summary.origin != "custom" or summary.custom is None or not summary.custom_plan:
        raise ValueError("not a custom server")
    if key_problem(key):
        raise ValueError("the API key isn't printable ASCII without spaces")
    # No DNS lookup here (this runs on the agent's event loop): the template
    # resolves and checks the host on every call.
    found = spec_rules.problems(summary.custom, resolve=False)
    if found:
        raise ValueError(found[0])
    folder = materialize(summary.custom_plan, summary.name, summary.custom, project_root)
    env: list[tuple[str, str]] = []
    if key:
        env.append((KEY_ENV, key))
    if registry.local_urls_allowed():
        env.append((registry.TEST_LOCAL_URLS_ENV, "1"))
    command, *rest = command_of(summary)
    args = tuple(rest)
    secrets = scrub.secret_parts(env=[key] if key else [])
    blocked = blocks(summary.name, [command, *args], None) if blocks is not None else False
    return ServerConfig(
        name=summary.name,
        scope="run",
        kind="stdio",
        command=command,
        args=args,
        env=tuple(env),
        cwd=str(folder),
        uses_credentials=bool(key),
        secrets=secrets,
        blocked=blocked,
    )


async def check(
    summary: ServerSummary, timeout: float = START_TIMEOUT_SECONDS, project_root: Path | None = None
) -> str | None:
    """Start the server locally, without its key, and list its tools: they
    must be the spec's, with the schemas built from it. No request goes to
    the API. Why it isn't offered, or None."""
    from ..discovery import failure_reason, open_session

    assert summary.custom is not None
    config = server_config(summary, None, project_root=project_root)
    try:
        async with asyncio.timeout(timeout * 2 + 5):
            async with open_session(config, timeout) as session:
                listed = await asyncio.wait_for(session.list_tools(), timeout)
    except Exception as exc:  # noqa: BLE001 -- shown as a note
        return f"it didn't start ({failure_reason(exc, config, timeout)})"
    expected = {tool.name: spec_rules.input_schema(tool) for tool in summary.custom.tools}
    got = {tool.name: tool.inputSchema for tool in listed.tools}
    if set(got) != set(expected):
        return "its tools didn't match its spec"
    if any(got[name] != schema for name, schema in expected.items()):
        return "its tools' inputs didn't match its spec"
    return None


# ---- one server --------------------------------------------------------------


def key_need(spec: CustomSpec, title: str) -> SetupNeed:
    how = spec.auth.how_to_get
    return SetupNeed(
        name=KEY_ENV,
        description=f"Your {title} API key." + (f" How to get it: {how}" if how else ""),
        kind="env",
    )


def summary_of(request: CustomRequest, spec: CustomSpec, plan_id: str, name: str) -> ServerSummary:
    """The server record of a custom server, from its validated spec."""
    return ServerSummary(
        name=name,
        scope="run",
        origin="custom",
        tools=[
            ServerTool(name=tool.name, description=tool.description, can_make_changes=tool.method != "GET")
            for tool in spec.tools
        ],
        uses_credentials=spec.needs_key,
        setup_needs=[key_need(spec, request.title)] if spec.needs_key else [],
        website_url=spec.auth.signup_url or spec.docs_url,
        capability=request.need,
        service=request.service,
        service_title=request.title,
        recommended=True,
        recommendation=request.reason or None,
        custom=spec,
        custom_plan=plan_id,
    )


def name_for(service: str, taken: Iterable[str]) -> str:
    """`custom-<service>`, with a number if a server already has it."""
    taken = set(taken)
    base = f"custom-{service}"
    if base not in taken:
        return base
    n = 2
    while f"{base}-{n}" in taken:
        n += 1
    return f"{base}-{n}"


POLICY_BLOCKED = "blocked by your organisation's policy"


def build_one(
    client: Any, model: str, plan_id: str, request: CustomRequest, name: str, project_root: Path | None = None
) -> CustomOutcome:
    """Ask for the spec, write the files, start the server and list it.
    Never raises: any failure is this request's problem only."""
    try:
        return _build_one(client, model, plan_id, request, name, project_root)
    except Exception as exc:  # noqa: BLE001 -- one bad build never fails the others
        logger.warning("Building a custom MCP server failed: %s", type(exc).__name__)
        remove_server(plan_id, name)
        return CustomOutcome(request, problem=f"the build failed: {type(exc).__name__}")


def _build_one(
    client: Any, model: str, plan_id: str, request: CustomRequest, name: str, project_root: Path | None
) -> CustomOutcome:
    try:
        check_project(project_root)
    except InsideProject as exc:
        return CustomOutcome(request, problem=str(exc))
    try:
        spec = ask_spec(client, model, request)
    except SpecRejected as exc:
        return CustomOutcome(request, problem=str(exc))
    summary = summary_of(request, spec, plan_id, name)
    if current_policy().blocks(name, command_of(summary), None):
        return CustomOutcome(request, problem=POLICY_BLOCKED)
    try:
        problem = asyncio.run(check(summary, project_root=project_root))
    except InsideProject as exc:
        problem = str(exc)
    except (OSError, ValueError) as exc:
        problem = f"its files couldn't be written ({type(exc).__name__})"
    if problem is not None:
        remove_server(plan_id, name)
        return CustomOutcome(request, problem=problem)
    return CustomOutcome(request, server=summary)


def current_policy():
    """The organisation's policy (tests replace this)."""
    from ..config import current_policy as policy

    return policy()


def remove_server(plan_id: str, name: str) -> None:
    try:
        shutil.rmtree(server_dir(plan_id, name), ignore_errors=True)
    except ValueError:
        pass


def build_all(
    client: Any,
    model: str,
    plan_id: str,
    requests: list[CustomRequest],
    taken: Iterable[str] = (),
    project_root: Path | None = None,
) -> list[CustomOutcome]:
    """Build each requested server (at most 4, in parallel), in order, for
    the project at `project_root` (never inside it)."""
    names: list[str] = []
    used = set(taken)
    for request in requests[:MAX_BUILDS]:
        name = name_for(request.service, used)
        used.add(name)
        names.append(name)
    if not names:
        return []
    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        futures = [
            pool.submit(build_one, client, model, plan_id, request, name, project_root)
            for request, name in zip(requests, names)
        ]
        return [future.result() for future in futures]
