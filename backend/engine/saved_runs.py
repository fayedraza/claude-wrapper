"""Runs saved as files in the project (Story 3.11, AD-11).

    claude-wrapper-output/
      index.md
      runs/<date>-<task>/
        run.md, agents/<agent>.md    for people
        run.json                     for this app

A saved run is a snapshot: Redis stays the only live copy. A `run.json` may
come from someone else, so it is untrusted: size-limited, checked against a
strict schema, and only ever treated as text. It holds no approvals and no
engine checkpoints. Nothing outside the output folder is read or written;
links are refused, and agent names can't contain path characters.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import stat
import threading
import uuid
from datetime import datetime
from graphlib import TopologicalSorter
from pathlib import Path
from typing import Annotated, Literal

import redis
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from brain.meta_planner.models import DagBlueprint, Node, TaskType
from brain.settings_router.router import sanitize_slug

from .errors import PlanNotFoundError, RunNotSaveableError, SaveFailedError
from .mirror import Mirror
from .models import (
    MAX_ENTERED_NODES,
    TERMINAL_STATUSES,
    RunAgentView,
    RunSummary,
    RunView,
    SavedFile,
    SavePreview,
)
from .resume import original_plan
from .secret_scan import SecretFinding, SecretScanner

logger = logging.getLogger(__name__)

OUTPUT_DIR_NAME = "claude-wrapper-output"
# 2 added task types, 3 the flight path record, 4 each agent's approved
# estimate, 5 each agent's pauses, 6 each agent's MCP tool calls and server
# problems. Older files can still be read.
FORMAT_VERSION = 6
MAX_RUN_FILE_BYTES = 20 * 1024 * 1024
# Far beyond any real plan; they bound the work a hostile file can cause.
MAX_AGENTS = 200
MAX_NODES = 500

RunId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
AgentId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,99}$")]
Timestamp = Annotated[str, Field(pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z$")]
Tokens = Annotated[int, Field(ge=0)]
Seconds = Annotated[float, Field(ge=0, allow_inf_nan=False)]
FinalStatus = Literal["completed", "cancelled", "failed"]

# One save at a time: two would pick the same folder or lose an index entry.
_save_lock = threading.Lock()


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


# Bounds a context node id from an untrusted file.
NodeId = Annotated[str, Field(max_length=500)]


class SavedEnteredNode(_Strict):
    node_id: NodeId
    at: Timestamp


# Far beyond any real run: one pause per time an agent waited on you.
MAX_PAUSES = 1000


# Far beyond any real run: the tool call limit is 50 per agent.
MAX_TOOL_CALLS = 1000
MAX_SERVER_PROBLEMS = 200


class SavedToolCall(_Strict):
    server: Annotated[str, Field(max_length=500)]
    tool: Annotated[str, Field(max_length=500)]
    can_make_changes: bool = False
    input_summary: Annotated[str, Field(max_length=1000)]
    outcome: Literal["ok", "error", "refused", "cancelled"]
    result_summary: Annotated[str, Field(max_length=1000)]
    duration_seconds: Seconds
    at: Timestamp


class SavedUnavailableServer(_Strict):
    server: Annotated[str, Field(max_length=500)]
    scope: Annotated[str, Field(max_length=50)]
    reason_kind: Literal["failed_to_start", "not_configured", "moved_scope", "stopped", "skipped", "revoked"]


class SavedRevocation(_Strict):
    """Story 4.2 (format 6, unreleased without it): a server revoked
    during the run, and the agents it stopped."""

    server: Annotated[str, Field(max_length=500)]
    scope: Annotated[str, Field(max_length=50)]
    at: Timestamp
    stopped: Annotated[list[AgentId], Field(max_length=MAX_AGENTS)] = []
    source: Literal["run", "grant"] = "run"


class SavedAgent(_Strict):
    agent_id: AgentId
    responsibility: str
    task_type: TaskType | None = None
    depends_on: Annotated[list[AgentId], Field(max_length=MAX_AGENTS)]
    nodes: Annotated[list[Node], Field(max_length=MAX_NODES)]
    # None: the run ended before this agent got a status.
    status: FinalStatus | None
    result: str | None
    error: str | None
    input_tokens: Tokens | None
    output_tokens: Tokens | None
    tokens_estimated: bool
    cancelled_input_tokens: Tokens | None
    cancelled_output_tokens: Tokens | None
    kept_from: RunId | None
    file_fingerprints: dict[str, str | None] | None
    started_at: Timestamp | None
    finished_at: Timestamp | None
    # Story 3.4 (format 3): the planned path and the nodes actually entered.
    flight_path: Annotated[list[NodeId], Field(max_length=MAX_NODES)] = []
    current_node: NodeId | None = None
    entered_nodes: Annotated[list[SavedEnteredNode], Field(max_length=MAX_ENTERED_NODES)] = []
    # Story 3.5 (format 4): the approved estimate. None for kept agents and
    # older files.
    estimated_tokens: Tokens | None = None
    estimated_duration_seconds: Seconds | None = None
    # Format 5: each wait on the developer, [start, end]. Older files had
    # none recorded. A finished agent has no open pause.
    pauses: Annotated[list[tuple[Timestamp, Timestamp]], Field(max_length=MAX_PAUSES)] = []
    # Format 6 (Story 4.1b): its MCP tool calls and server problems. Older
    # files had none.
    tool_calls: Annotated[list[SavedToolCall], Field(max_length=MAX_TOOL_CALLS)] = []
    server_problems: Annotated[list[Annotated[str, Field(max_length=1000)]], Field(max_length=MAX_SERVER_PROBLEMS)] = []
    # Also format 6 (Story 4.1c; format 6 was never released without it):
    # the servers its last call couldn't use, as names, scopes and kinds.
    unavailable_servers: Annotated[list[SavedUnavailableServer], Field(max_length=MAX_SERVER_PROBLEMS)] = []


class SavedRun(_Strict):
    version: Literal[1, 2, 3, 4, 5, 6]
    run_id: RunId
    intent: str
    model: str
    status: FinalStatus
    error: str | None
    created_at: Timestamp
    finished_at: Timestamp | None
    resumed_from: RunId | None
    git_commit: Annotated[str, Field(pattern=r"^[0-9a-f]{7,64}$")] | None
    git_dirty: bool | None
    # What the run was made from, needed to resume it.
    plan: DagBlueprint | None
    agents: Annotated[list[SavedAgent], Field(min_length=1, max_length=MAX_AGENTS)]
    # Story 4.2: the servers revoked during the run. Older files had none.
    revocations: Annotated[list[SavedRevocation], Field(max_length=MAX_AGENTS * 10)] = []

    @model_validator(mode="after")
    def _consistent(self) -> SavedRun:
        by_id = {a.agent_id: (a.responsibility, set(a.depends_on)) for a in self.agents}
        types = {a.agent_id: a.task_type for a in self.agents}
        if len(by_id) != len(self.agents):
            raise ValueError("two agents have the same name")
        if any(not deps <= by_id.keys() for _, deps in by_id.values()):
            raise ValueError("an agent depends on one that isn't in the run")
        TopologicalSorter({a: deps for a, (_, deps) in by_id.items()}).prepare()  # a ValueError if circular
        if self.plan is not None:
            # What is resumed must be what is shown.
            planned = {a.node_id: (a.responsibility, set(a.depends_on)) for a in self.plan.agents}
            if self.plan.intent != self.intent or len(self.plan.agents) != len(planned) or planned != by_id or any(
                types[a.node_id] != a.task_type for a in self.plan.agents
            ):
                raise ValueError("the plan doesn't match the run")
        datetime.fromisoformat(self.created_at)  # e.g. month 13 passes the pattern
        return self


class _Entry(BaseModel):
    """One folder under `runs/`."""

    folder: str
    run: SavedRun | None = None
    problem: str | None = None


# --- paths ---------------------------------------------------------------


def _check_no_link(path: Path) -> None:
    if path.is_symlink():
        raise SaveFailedError(f"{path.name} is a link to somewhere else, so it was not used.")


def _runs_dir(project_root: Path) -> Path:
    output = project_root / OUTPUT_DIR_NAME
    _check_no_link(output)
    _check_no_link(output / "runs")
    return output / "runs"


# --- reading -------------------------------------------------------------


def _read_entry(folder: Path) -> _Entry:
    entry = _Entry(folder=folder.name)
    try:
        # O_NOFOLLOW and fstat on the open file: what is checked is what is read.
        fd = os.open(folder / "run.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            entry.problem = "run.json is not an ordinary file."
            return entry
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(MAX_RUN_FILE_BYTES + 1)
    except FileNotFoundError:
        entry.problem = "It has no run.json."
        return entry
    except OSError:
        entry.problem = "run.json can't be opened."
        return entry
    if len(raw) > MAX_RUN_FILE_BYTES:
        entry.problem = "run.json is too large."
        return entry
    try:
        data = json.loads(raw)
        version = data.get("version") if isinstance(data, dict) else None
        if type(version) is int and version > FORMAT_VERSION:
            entry.problem = "It was saved by a newer version of Claude Wrapper."
            return entry
        entry.run = SavedRun.model_validate_json(raw)
    except (ValueError, RecursionError) as exc:
        # Where and what kind only: the values may be secrets.
        where = (
            [(e["loc"], e["type"]) for e in exc.errors(include_input=False, include_url=False, include_context=False)[:3]]
            if isinstance(exc, ValidationError)
            else type(exc).__name__
        )
        logger.warning("saved run %r is not valid: %s", folder.name, where)
        entry.problem = "run.json is damaged or was changed by hand."
    return entry


def _entries(project_root: Path) -> list[_Entry]:
    try:
        runs = _runs_dir(project_root)
        folders = [f for f in runs.iterdir() if f.is_dir() and not f.is_symlink() and not f.name.startswith(".")]
    except (OSError, SaveFailedError):
        return []
    entries = [_read_entry(folder) for folder in sorted(folders)]
    # Someone may copy a folder as a backup. Exactly one folder stands for a
    # run, and the app never writes to the others: the one with the name the
    # app gave it, else the first.
    owners: dict[str, _Entry] = {}
    for entry in entries:
        if entry.run is None:
            continue
        owner = owners.setdefault(entry.run.run_id, entry)
        if owner is not entry:
            base = _base_name(entry.run)
            original = re.compile(re.escape(base) + r"(?:-\d+)?")
            if original.fullmatch(entry.folder) and not original.fullmatch(owner.folder):
                owners[entry.run.run_id] = entry
    for entry in entries:
        if entry.run is not None and owners[entry.run.run_id] is not entry:
            entry.problem = f"It is a copy of the run in {owners[entry.run.run_id].folder}."
            entry.run = None
    return entries


def _continued_by(entries: list[_Entry]) -> dict[str, str]:
    """For each saved run that another saved run continues, that run's id."""
    return {e.run.resumed_from: e.run.run_id for e in entries if e.run and e.run.resumed_from}


def list_saved(project_root: Path) -> list[RunSummary]:
    summaries: list[RunSummary] = []
    entries = _entries(project_root)
    continued_by = _continued_by(entries)
    for entry in entries:
        if entry.run is None:
            summaries.append(
                RunSummary(run_id="", readable=False, saved_in=_shown_path(entry.folder), problem=entry.problem)
            )
            continue
        run = entry.run
        summaries.append(
            RunSummary(
                run_id=run.run_id,
                intent=run.intent,
                status=run.status,
                created_at=run.created_at,
                agent_count=len(run.agents),
                completed_count=sum(a.status == "completed" for a in run.agents),
                resumed_from=run.resumed_from,
                resumed_by=continued_by.get(run.run_id),
                saved_in=_shown_path(entry.folder),
            )
        )
    return summaries


def _shown_path(folder: str) -> str:
    return f"{OUTPUT_DIR_NAME}/runs/{folder}"


def import_if_missing(client: redis.Redis, run_id: str, project_root: Path) -> None:
    """Make a saved run usable when Redis doesn't have it. A run Redis does
    have is left alone: the live copy always wins."""
    mirror = Mirror(client)
    if mirror.run_exists(run_id):
        return
    entries = _entries(project_root)
    for entry in entries:
        if entry.run is not None and entry.run.run_id == run_id:
            view = _to_view(entry.run)
            view.resumed_by = _continued_by(entries).get(run_id)
            # It belongs to the project it was found in (Story 1.5a).
            view.project_root = str(project_root.resolve())
            mirror.import_run(view, entry.run.plan)
            return


def _to_view(run: SavedRun) -> RunView:
    data = run.model_dump(exclude={"version", "plan", "agents"})
    agents = [RunAgentView(**a.model_dump()) for a in run.agents]
    # An agent without a status never ran.
    for agent in agents:
        agent.status = agent.status or "cancelled"
    return RunView(**data, plan_id="", agents=agents)


# --- writing -------------------------------------------------------------


def _snapshot(client: redis.Redis, run_id: str) -> SavedRun:
    run = Mirror(client).read_run(run_id)
    if run.status not in TERMINAL_STATUSES:
        raise RunNotSaveableError("This run is still going. It can be saved once it has finished.")
    try:
        plan = original_plan(client, run)
    except PlanNotFoundError:
        plan = None
    fields = run.model_dump(include=set(SavedRun.model_fields) - {"version", "plan", "agents"})
    agents = []
    for agent in run.agents:
        data = agent.model_dump(include=set(SavedAgent.model_fields))
        # Finishing closes a pause; one left open ends where the agent did,
        # or the run, or else (no end known) where it began: never at None.
        end = agent.finished_at or run.finished_at
        data["pauses"] = [(start, stop or end or start) for start, stop in data["pauses"]]
        agents.append({**data, "status": data["status"] if data["status"] in TERMINAL_STATUSES else None})
    try:
        return SavedRun.model_validate(
            {
                "version": FORMAT_VERSION,
                **fields,
                "plan": plan.model_dump(include=set(DagBlueprint.model_fields)) if plan else None,
                "agents": agents,
            }
        )
    except ValidationError as exc:
        raise RunNotSaveableError("This run's stored data is incomplete, so it can't be saved.") from exc


def _hide_secrets(run: SavedRun) -> tuple[SavedRun, list[SecretFinding]]:
    scanner = SecretScanner()
    data = run.model_dump()
    plan = data.pop("plan")
    agents = []
    for agent in data.pop("agents"):
        # Fingerprints are keyed by file path and hold only hashes.
        fingerprints = agent.pop("file_fingerprints")
        agents.append({**scanner.value(agent, agent["agent_id"]), "file_fingerprints": fingerprints})
    rest = scanner.value(data)
    if plan is not None:
        # It also holds context the run didn't use.
        planned = [scanner.value(a, a["node_id"]) for a in plan.pop("agents")]
        plan = {**scanner.value(plan), "agents": planned}
    return SavedRun.model_validate({**rest, "plan": plan, "agents": agents}), scanner.findings


def _base_name(run: SavedRun) -> str:
    # Always from the version without secrets: the name shows in the index
    # and in Git even if the files are changed later.
    task = SecretScanner().text(run.intent)
    day = datetime.fromisoformat(run.created_at).astimezone().date().isoformat()
    return f"{day}-{sanitize_slug(re.sub(r'[./\\]+', ' ', task))[:60].strip('-')}"


def _choose_folder(project_root: Path, run: SavedRun) -> tuple[str, bool]:
    """The run's folder, and whether it is already saved there."""
    for entry in _entries(project_root):
        if entry.run is not None and entry.run.run_id == run.run_id:
            return entry.folder, True
    runs = _runs_dir(project_root)
    base = _base_name(run)
    folder, n = base, 2
    while os.path.lexists(runs / folder):
        folder, n = f"{base}-{n}", n + 1
    return folder, False


def preview_save(client: redis.Redis, run_id: str, project_root: Path) -> SavePreview:
    """What saving would write, and what in it looks like a secret."""
    hidden, findings = _hide_secrets(_snapshot(client, run_id))
    folder, updating = _choose_folder(project_root, hidden)
    return SavePreview(
        folder=_shown_path(folder),
        updating=updating,
        files=[SavedFile(path=path, bytes=len(text.encode())) for path, text in _render(hidden).items()],
        secrets=findings,
        notes=[TOOL_CALLS_NOTE] if any(a.tool_calls for a in hidden.agents) else [],
    )


def save_run(client: redis.Redis, run_id: str, project_root: Path, *, hide_secrets: bool = True) -> str:
    """Write the run's folder and refresh the index. Returns the folder."""
    run = _snapshot(client, run_id)
    if hide_secrets:
        run, _ = _hide_secrets(run)
    with _save_lock:
        try:
            folder, updating = _choose_folder(project_root, run)
            runs = _runs_dir(project_root)
            if updating:
                _update_folder(runs / folder, run)
            else:
                _create_folder(runs / folder, run)
            _write_files(runs.parent, {"index.md": _render_index(_entries(project_root))})
        except OSError as exc:
            raise SaveFailedError(f"The run could not be saved: {exc.strerror or exc}.") from exc
    return _shown_path(folder)


def _create_folder(target: Path, run: SavedRun) -> None:
    """Build the folder out of sight, so a failure leaves nothing behind."""
    target.parent.mkdir(parents=True, exist_ok=True)
    building = target.parent / f".{uuid.uuid4().hex}.tmp"
    try:
        (building / "agents").mkdir(parents=True)
        _write_files(building, _render(run))
        building.rename(target)
    except BaseException:
        shutil.rmtree(building, ignore_errors=True)
        raise


def _update_folder(target: Path, run: SavedRun) -> None:
    """Replace the app's own files; anything the user added stays."""
    _check_no_link(target)
    _check_no_link(target / "agents")
    (target / "agents").mkdir(exist_ok=True)
    previous = _read_entry(target).run
    _write_files(target, _render(run))
    kept = {a.agent_id for a in run.agents}
    for agent in previous.agents if previous else []:
        if agent.agent_id not in kept:
            (target / "agents" / f"{agent.agent_id}.md").unlink(missing_ok=True)


def _write_files(target: Path, files: dict[str, str]) -> None:
    """Write everything to temporary files first, then move them into place,
    `run.json` last. Running out of space leaves the old copy untouched."""
    staged: list[tuple[Path, Path]] = []
    try:
        for name, text in files.items():
            final = target / name
            temporary = final.with_name(f".{final.name}.{uuid.uuid4().hex}.tmp")
            staged.append((temporary, final))
            # "x" never follows or overwrites anything already there.
            with temporary.open("x", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
        for temporary, final in staged:
            os.replace(temporary, final)
    finally:
        for temporary, _ in staged:
            temporary.unlink(missing_ok=True)


# --- Markdown ------------------------------------------------------------


def _inline(text: str) -> str:
    """Text on one line that Markdown won't interpret, also in a table."""
    return re.sub(r"([\\`*_\[\]<>|#~])", r"\\\1", " ".join(text.split()))


def _time(timestamp: str | None) -> str:
    return timestamp[:16].replace("T", " ") + " UTC" if timestamp else "unknown"


def _tokens(agent: SavedAgent) -> str:
    if agent.kept_from:
        return "kept from an earlier run"
    parts = []
    if agent.input_tokens is not None or agent.output_tokens is not None:
        total = (agent.input_tokens or 0) + (agent.output_tokens or 0)
        parts.append(f"{'at least ' if agent.tokens_estimated else ''}{total:,}")
    if agent.cancelled_input_tokens or agent.cancelled_output_tokens:
        total = (agent.cancelled_input_tokens or 0) + (agent.cancelled_output_tokens or 0)
        parts.append(f"at least {total:,} cancelled")
    return ", ".join(parts) or "none"


def _commit(run: SavedRun) -> str:
    if run.git_commit is None:
        return "unknown"
    return f"`{run.git_commit[:12]}`" + (", with uncommitted changes" if run.git_dirty else "")


def _render(run: SavedRun) -> dict[str, str]:
    done = sum(a.status == "completed" for a in run.agents)
    lines = [
        f"# {_inline(run.intent)}",
        "",
        f"- **Status:** {run.status}, {done} of {len(run.agents)} agents completed",
        f"- **Started:** {_time(run.created_at)}",
        f"- **Finished:** {_time(run.finished_at)}",
        f"- **Model:** {_inline(run.model)}",
        f"- **Git commit:** {_commit(run)}",
    ]
    if run.error:
        lines.append(f"- **Problem:** {_inline(run.error)}")
    lines += ["", "## Agents", "", "| Agent | Type | Outcome | Task | Tokens |", "| --- | --- | --- | --- | --- |"]
    lines += [
        f"| [{a.agent_id}](agents/{a.agent_id}.md) | {a.task_type or ''} | {a.status or 'not run'} | {_inline(a.responsibility)} | {_tokens(a)} |"
        for a in run.agents
    ]
    lines += [
        "",
        "---",
        "",
        "Saved by Claude Wrapper. Agents read files, could use the MCP tools you approved, and replied with text; "
        "they changed none of the project's files.",
        "To open or resume this run, open the project in Claude Wrapper and choose it under **Runs**.",
        "",
    ]
    files = {"run.md": "\n".join(lines)}
    for agent in run.agents:
        files[f"agents/{agent.agent_id}.md"] = _render_agent(run, agent)
    files["run.json"] = run.model_dump_json(indent=2) + "\n"
    return files


def _tool_call_line(call: SavedToolCall) -> str:
    name = _inline(f"{call.server}/{call.tool}" if call.server else call.tool)
    changes = ", can make changes" if call.can_make_changes else ""
    return (
        f"- {_time(call.at)}: {name}{changes}: {call.outcome} ({call.duration_seconds:.1f} s). "
        f"Input: {_inline(call.input_summary)}. Result: {_inline(call.result_summary)}"
    )


TOOL_CALLS_NOTE = "Includes summaries of tool calls to outside services."


def _render_agent(run: SavedRun, agent: SavedAgent) -> str:
    lines = [
        f"# {agent.agent_id}",
        "",
        f"Part of [{_inline(run.intent)}](../run.md).",
        "",
        f"- **Task:** {_inline(agent.responsibility)}",
        *([f"- **Type of work:** {agent.task_type}"] if agent.task_type else []),
        f"- **Outcome:** {agent.status or 'not run'}",
        f"- **Tokens:** {_tokens(agent)}",
    ]
    if agent.depends_on:
        lines.append("- **Used results from:** " + ", ".join(f"[{d}]({d}.md)" for d in agent.depends_on))
    files = [n.source_ref for n in agent.nodes if n.source_ref and n.source in ("codebase_file", "local_docs")]
    if files:
        lines.append("- **Files it could read:** " + ", ".join(_inline(f) for f in files))
    if agent.entered_nodes:
        lines.append("- **Context nodes entered:** " + " → ".join(_inline(e.node_id) for e in agent.entered_nodes))
    if agent.server_problems:
        lines += ["", "## MCP server problems", ""]
        lines += [f"- {_inline(problem)}" for problem in agent.server_problems]
    ran = [c for c in agent.tool_calls if c.outcome != "refused"]
    refused = [c for c in agent.tool_calls if c.outcome == "refused"]
    if ran:
        lines += ["", "## Tool calls", ""]
        lines += [_tool_call_line(c) for c in ran]
    if refused:
        lines += ["", "## Tool calls refused (not run)", ""]
        lines += [_tool_call_line(c) for c in refused]
    if agent.error:
        lines += ["", "## Why it stopped", "", _inline(agent.error)]
    if agent.result:
        lines += ["", "## Result", "", agent.result]
    return "\n".join(lines).rstrip() + "\n"


def _render_index(entries: list[_Entry]) -> str:
    runs = sorted((e for e in entries if e.run), key=lambda e: e.run.created_at, reverse=True)
    lines = [
        "# Saved runs",
        "",
        "Written by Claude Wrapper each time a run is saved.",
        "",
        "| Started | Task | Status | Agents completed |",
        "| --- | --- | --- | --- |",
    ]
    for entry in runs:
        run = entry.run
        done = sum(a.status == "completed" for a in run.agents)
        # Folder names from elsewhere may hold anything; <> allows all but these.
        link = re.sub(r"[<>\n\r]", "", entry.folder)
        lines.append(
            f"| {_time(run.created_at)} | [{_inline(run.intent)}](<runs/{link}/run.md>) | {run.status} "
            f"| {done} of {len(run.agents)} |"
        )
    return "\n".join(lines) + "\n"

