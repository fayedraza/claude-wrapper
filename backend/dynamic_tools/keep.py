"""Keep a found MCP server in the developer's Claude Code config (Story 4.3b).

After a run that used an approved server found online (4.3a) that started
at least once, the run view offers "Keep <name> in your Claude Code config",
once per server per run. Offers are derived from the run (no saved-run
change); what the developer did with one (kept, or "Not now") is remembered
per run in Redis for 30 days -- never a value.

Where it goes:
- project, shared: `<project>/.mcp.json` -> `mcpServers`, every credential
  a `${VAR}` reference, never a value; in `.claude/settings.local.json` the
  name is added to `enabledMcpjsonServers` (and removed from
  `disabledMcpjsonServers`) so Claude Code, and this app (`config.py`),
  start it. Both files are backed up under `~/.claude-wrapper/backups/`
  first, and `.mcp.json` is put back if the settings file can't be saved.
- local, just me: `~/.claude.json` -> `projects["<abs path>"].mcpServers`,
  with the credential values: the ones still held for the run
  (`credentials.held`), else ones typed in the dialog. Written by Claude
  Code itself (`claude mcp add-json --scope local`) when the CLI is
  installed, so a running Claude Code can't undo it, then read back through
  `config.py`; otherwise written directly (backed up first).

The entry is built by `registry.config_entry`, the same templates the
server ran with. A direct write changes that one entry (and the one or two
settings lists) and rewrites the rest of the file unchanged in content and
key order, with the file's indent, line endings and ASCII escaping where
they can be told; it is atomic (a temporary file moved into place) under a
lock, and nothing is written if a file changed since the preview (mtime and
hash, checked again just before the move). A malformed file is never
overwritten.

Values are never logged, returned, or put in Redis; the preview masks them.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from . import credentials, discovery, oauth, registry, scrub
from .config import MCP_JSON, _project_entry, _servers_in, load_server_configs, managed_mcp_path
from .discovery import clean_text
from .models import FixedValue, ServerSummary
from .runtime import _short_name, approved_servers

Place = Literal["project", "local"]
OfferState = Literal["offered", "exists", "kept", "dismissed"]
Method = Literal["file", "cli"]
PLACES: tuple[Place, ...] = ("project", "local")

MASK = "••••"
MAX_BACKUPS = 5
STATE_TTL_SECONDS = 30 * 24 * 60 * 60
CLI_TIMEOUT_SECONDS = 30
MAX_CLI_MESSAGE_CHARS = 300
NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
_TERMINAL = frozenset({"completed", "cancelled", "failed"})
_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9_-]+")
# A tool call that shows the server was running.
_RAN = frozenset({"ok", "cancelled"})

PLACE_LABELS: dict[Place, str] = {
    "project": "This project, shared (.mcp.json)",
    "local": "Just me (local)",
}
PLACE_NOTES: dict[Place, str] = {
    "project": "Committed with the project; anyone who opens it can start this server.",
    "local": "Saved in ~/.claude.json for this project only.",
}
PLACE_FILES: dict[Place, str] = {"project": ".mcp.json", "local": "~/.claude.json"}
SETTINGS_FILE = ".claude/settings.local.json"

CHANGED_MESSAGE = "Your config changed; review again"
NOT_OFFERED_MESSAGE = "This server can't be kept from this run."
VALUES_MESSAGE = "Fill in every field."
CLI_NOTE = "Saved by Claude Code (claude mcp add-json), so an open Claude Code session won't undo it."
DIRECT_NOTE = "Close open Claude Code sessions first, or they may undo this."
SIGN_IN_NOTE = "Claude Code will ask you to sign in."


def sign_in_note(summary: ServerSummary) -> str | None:
    """Story 4.3f: what keeping a server that signs you in means: nothing
    you gave during the run is saved."""
    kind = oauth.kind_of(summary)
    if kind == "oauth":
        return SIGN_IN_NOTE
    if kind == "oauth-client":
        return f"Claude Code will need your {oauth.title_of(summary)} app's client ID when you sign in."
    if kind == "token":
        return f"Set {token_var(summary)} to your {oauth.title_of(summary)} token in your environment before using it."
    return None


def token_var(summary: ServerSummary) -> str:
    """The variable a kept token server's `Authorization` header refers to."""
    return _as_var(f"{summary.service or config_name(summary.name)}_TOKEN")
BACKUP_NOTE = (
    "~/.claude.json is backed up to ~/.claude-wrapper/backups first (the last 5 are kept). "
    "Like the file itself, the backups hold every key in it."
)


class KeepError(Exception):
    """A keep request that can't be done; never carries a value."""

    status = 409
    code = "keep.failed"


class KeepNotOfferedError(KeepError):
    code = "keep.not_offered"


class KeepConflictError(KeepError):
    code = "keep.config_changed"


class KeepUnreadableError(KeepError):
    code = "keep.unreadable"


class KeepWriteError(KeepError):
    code = "keep.write_failed"


class KeepCliError(KeepError):
    code = "keep.cli_failed"


class KeepValuesError(KeepError):
    status = 422
    code = "keep.invalid_values"


class KeepNameError(KeepError):
    status = 422
    code = "keep.invalid_name"


def unreadable_message(file: str) -> str:
    return f"Couldn't read {file}; fix it or save to the other place"


# ---- what the API returns ---------------------------------------------------


class KeepNeed(BaseModel):
    """A credential of the server: its name, never a value."""

    name: str
    description: str = ""
    kind: Literal["env", "header"] = "env"
    # The environment variable a shared `.mcp.json` entry refers to.
    env_var: str
    # Still held from the run, so the local place needn't ask for it.
    held: bool = False


class KeepOffer(BaseModel):
    server: str
    scope: str = "run"
    # The name it gets (or got) in the config.
    config_name: str
    agents: list[str] = Field(default_factory=list)
    state: OfferState = "offered"
    kept_place: Place | None = None
    # Shown for the state, e.g. "pokemon-tcg is already in your config".
    message: str
    needs: list[KeepNeed] = Field(default_factory=list)
    # Project place only: "Set PTCG_API_KEY in your environment ..."
    env_notes: list[str] = Field(default_factory=list)


class KeepPlaceInfo(BaseModel):
    place: Place
    label: str
    note: str


def _places() -> list[KeepPlaceInfo]:
    return [KeepPlaceInfo(place=p, label=PLACE_LABELS[p], note=PLACE_NOTES[p]) for p in PLACES]


class KeepOffers(BaseModel):
    offers: list[KeepOffer] = Field(default_factory=list)
    # The places to choose from, with their notes (the dialog's text).
    places: list[KeepPlaceInfo] = Field(default_factory=_places)
    # How long a finished run's keys are held for its offers.
    hold_minutes: int = credentials.HOLD_SECONDS // 60


class KeepPreview(BaseModel):
    server: str
    scope: str = "run"
    config_name: str
    place: Place
    label: str
    note: str
    file: str
    # Exactly what will be written, credentials as `${VAR}` or `••••`.
    preview: str
    # Project only: the change to `.claude/settings.local.json`.
    settings_preview: str | None = None
    # Local only: the credentials no longer held, to type in the dialog.
    needs_values: list[KeepNeed] = Field(default_factory=list)
    env_notes: list[str] = Field(default_factory=list)
    # How it is written (local: by the Claude Code CLI, or directly), and
    # notes about it and its backup.
    method: Method = "file"
    method_note: str | None = None
    backup_note: str | None = None
    # Places other than the settings file that still turn it off.
    warnings: list[str] = Field(default_factory=list)
    hold_minutes: int = credentials.HOLD_SECONDS // 60
    # Story 4.3f: a server that signs you in is kept by its URL only (no
    # token or client secret); Claude Code signs you in itself.
    sign_in_note: str | None = None
    expected_hash: str


# ---- names and variables -----------------------------------------------------


def config_name(registry_name: str, service: str | None = None) -> str:
    """The name a found server gets in the config by default: the part after
    the registry namespace, e.g. `io.github.ann/pokemon-tcg` -> `pokemon-tcg`.
    Story 4.3e: a server from the built-in list is named after its service
    (`huggingface`), not `mcp`."""
    short = service or registry_name.rsplit("/", 1)[-1]
    return _NAME_UNSAFE.sub("-", short).strip("-")[:100] or "server"


def _default_name(summary: ServerSummary) -> str:
    return config_name(summary.name, summary.service if summary.listed else None)


def _as_var(name: str) -> str:
    var = re.sub(r"[^A-Za-z0-9_]", "_", name).upper()
    return var if re.match(r"^[A-Za-z_]", var) else f"_{var}"


VarKey = tuple[str, str]  # ("env" | "header" | "fixed-env" | "fixed-header", name)


def _vars(summary: ServerSummary) -> dict[VarKey, str]:
    """The `${VAR}` each credential (and declared-secret value) of a shared
    entry refers to; two that would share one get `_2`, `_3`..."""
    items: list[VarKey] = [(n.kind, n.name) for n in summary.setup_needs]
    install = summary.install
    if install is not None:
        taken = {(n.kind, n.name) for n in summary.setup_needs}
        for kind, values in (("env", install.fixed_env), ("header", install.fixed_headers)):
            items += [(f"fixed-{kind}", v.name) for v in values if v.secret and (kind, v.name) not in taken]
    used: set[str] = set()
    out: dict[VarKey, str] = {}
    for kind, name in items:
        base = name if kind == "env" else _as_var(name)
        var, n = base, 2
        while var in used:
            var, n = f"{base}_{n}", n + 1
        used.add(var)
        out[(kind, name)] = var
    return out


def _env_notes(summary: ServerSummary) -> list[str]:
    notes = [f"Set {var} in your environment before using it" for var in dict.fromkeys(_vars(summary).values())]
    if oauth.kind_of(summary) == "token":
        notes.append(f"Set {token_var(summary)} in your environment before using it")
    return notes


# ---- the offers -------------------------------------------------------------


@dataclass
class _Candidate:
    summary: ServerSummary
    agents: list[str] = field(default_factory=list)

    @property
    def key(self) -> tuple[str, str]:
        return (self.summary.name, self.summary.scope)


def _started_in(agent: Any, summary: ServerSummary, marked: set[tuple[str, str]]) -> bool:
    """Whether a found server started at least once for this agent: this
    process saw it start, or the agent made a call to it that ran."""
    if (summary.name, summary.scope) in marked:
        return True
    short = _short_name(summary.name)
    return any(c.server == short and c.outcome in _RAN for c in agent.tool_calls)


def _candidates(run: Any) -> list[_Candidate]:
    """The approved found servers that started at least once in a finished
    run, once each by (name, scope), with the agents that used them."""
    if run.status not in _TERMINAL:
        return []
    marked = credentials.started(run.run_id)
    # Story 4.2: a server you revoked during the run is never offered.
    revoked = {(r.server, r.scope) for r in getattr(run, "revocations", [])}
    found: dict[tuple[str, str], _Candidate] = {}
    for agent in run.agents:
        if agent.kept_from:
            continue
        for summary in approved_servers(agent):
            if summary.origin != "registry" or summary.install is None:
                continue
            if (summary.name, summary.scope) in revoked:
                continue
            if not _started_in(agent, summary, marked):
                continue
            candidate = found.setdefault((summary.name, summary.scope), _Candidate(summary))
            candidate.agents.append(agent.agent_id)
    return list(found.values())


def _read_lenient(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def configured_names(project_root: Path) -> set[str]:
    """Every server name in the project's config, in any scope."""
    names: set[str] = set()
    managed = managed_mcp_path()
    if managed is not None and managed.is_file():
        names.update(_servers_in(_read_lenient(managed)))
    claude_json = _read_lenient(Path.home() / ".claude.json")
    names.update(_servers_in(claude_json))
    names.update(_servers_in(_project_entry(claude_json, project_root)))
    names.update(_servers_in(_read_lenient(project_root / MCP_JSON)))
    return names


def _state_key(run_id: str) -> str:
    return f"keep-offers:{run_id}"


def _field(key: tuple[str, str]) -> str:
    return f"{key[1]}:{key[0]}"


def _states(client: Any, run_id: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for name, raw in (client.hgetall(_state_key(run_id)) or {}).items():
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict):
            out[name.decode() if isinstance(name, bytes) else str(name)] = value
    return out


def _remember(client: Any, run_id: str, key: tuple[str, str], state: dict) -> None:
    client.hset(_state_key(run_id), mapping={_field(key): json.dumps(state)})
    client.expire(_state_key(run_id), STATE_TTL_SECONDS)


def _needs(run_id: str, candidate: _Candidate) -> list[KeepNeed]:
    held = credentials.held(run_id, candidate.key) or {}
    variables = _vars(candidate.summary)
    return [
        KeepNeed(
            name=n.name,
            description=n.description,
            kind=n.kind,
            env_var=variables[(n.kind, n.name)],
            held=bool(held.get(n.name)),
        )
        for n in candidate.summary.setup_needs
    ]


def kept_message(place: Place, name: str) -> str:
    where = " (this project, shared)" if place == "project" else " (just you)"
    return f"Kept {name} in {PLACE_FILES[place]}{where}"


def _offer(run_id: str, candidate: _Candidate, names: set[str], states: dict[str, dict]) -> KeepOffer:
    summary = candidate.summary
    name = _default_name(summary)
    state = states.get(_field(candidate.key), {})
    base: dict[str, Any] = {
        "server": summary.name,
        "scope": summary.scope,
        "agents": candidate.agents,
        "needs": _needs(run_id, candidate),
    }
    if state.get("state") == "kept" and state.get("place") in PLACES:
        place: Place = state["place"]
        kept_name = state.get("name") if isinstance(state.get("name"), str) else name
        notes = _env_notes(summary) if place == "project" else []
        return KeepOffer(
            **base,
            config_name=kept_name,
            state="kept",
            kept_place=place,
            message=kept_message(place, kept_name),
            env_notes=notes,
        )
    if name in names:
        return KeepOffer(**base, config_name=name, state="exists", message=f"{name} is already in your config")
    if state.get("state") == "dismissed":
        return KeepOffer(**base, config_name=name, state="dismissed", message="Not kept")
    return KeepOffer(**base, config_name=name, state="offered", message=f"Keep {name} in your Claude Code config")


def offers(client: Any, run: Any, project_root: Path) -> KeepOffers:
    """The run's Keep offers (empty until it has finished)."""
    candidates = _candidates(run)
    if not candidates:
        return KeepOffers()
    names = configured_names(project_root)
    states = _states(client, run.run_id)
    return KeepOffers(offers=[_offer(run.run_id, c, names, states) for c in candidates])


def _candidate(run: Any, server: str, scope: str) -> _Candidate:
    for candidate in _candidates(run):
        if candidate.key == (server, scope):
            return candidate
    raise KeepNotOfferedError(NOT_OFFERED_MESSAGE)


def _open_offer(client: Any, run: Any, project_root: Path, server: str, scope: str) -> _Candidate:
    candidate = _candidate(run, server, scope)
    offer = _offer(run.run_id, candidate, configured_names(project_root), _states(client, run.run_id))
    if offer.state != "offered":
        raise KeepNotOfferedError(offer.message)
    return candidate


def dismiss(client: Any, run: Any, project_root: Path, server: str, scope: str = "run") -> KeepOffers:
    """"Not now": the offer is gone for this run, its held values too. Only
    an open offer can be dismissed."""
    candidate = _open_offer(client, run, project_root, server, scope)
    _remember(client, run.run_id, candidate.key, {"state": "dismissed"})
    credentials.release(run.run_id, candidate.key)
    return offers(client, run, project_root)


def _chosen_name(summary: ServerSummary, name: str | None, project_root: Path) -> str:
    chosen = _default_name(summary) if name is None else name.strip()
    if not NAME_PATTERN.match(chosen):
        raise KeepNameError("Use letters, digits, - and _ only, at most 100 characters.")
    if chosen in configured_names(project_root):
        raise KeepNameError(f"{chosen} is already in your config; choose another name.")
    return chosen


# ---- files --------------------------------------------------------------------


def _targets(place: Place, project_root: Path) -> list[tuple[Path, str]]:
    if place == "project":
        return [
            (project_root / MCP_JSON, ".mcp.json"),
            (project_root / ".claude" / "settings.local.json", SETTINGS_FILE),
        ]
    return [(Path.home() / ".claude.json", "~/.claude.json")]


def _print(path: Path) -> str:
    """A file's mtime and content hash, or "missing"."""
    try:
        stat = path.stat()
        data = path.read_bytes()
    except FileNotFoundError:
        return "missing"
    return f"{stat.st_mtime_ns}:{hashlib.sha256(data).hexdigest()}"


def _fingerprint(paths: list[Path]) -> str:
    """Every file's print, together."""
    digest = hashlib.sha256()
    for path in paths:
        digest.update(f"{path}\0{_print(path)}\0".encode())
    return digest.hexdigest()


@dataclass
class _File:
    path: Path
    shown: str
    text: str | None
    data: dict
    raw: bytes | None = None
    printed: str = "missing"


def _load(path: Path, shown: str) -> _File:
    """A JSON object file; missing is empty. Anything else is unreadable."""
    printed = _print(path)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return _File(path, shown, None, {})
    except OSError:
        raise KeepUnreadableError(unreadable_message(shown)) from None
    try:
        text = raw.decode("utf-8")
        data = json.loads(text)
    except ValueError:
        raise KeepUnreadableError(unreadable_message(shown)) from None
    if not isinstance(data, dict):
        raise KeepUnreadableError(unreadable_message(shown))
    return _File(path, shown, text, data, raw, printed)


def _project_key(claude_json: Mapping[str, Any], project_root: Path) -> str:
    projects = claude_json.get("projects")
    if isinstance(projects, dict):
        for key in (str(project_root.resolve()), str(project_root)):
            if key in projects:
                return key
    return str(project_root.resolve())


def _check_shapes(place: Place, files: list[_File], project_root: Path) -> None:
    """The parts this write touches must be objects (or lists) already."""
    if place == "project":
        mcp, settings = files
        if "mcpServers" in mcp.data and not isinstance(mcp.data["mcpServers"], dict):
            raise KeepUnreadableError(unreadable_message(mcp.shown))
        for key in ("enabledMcpjsonServers", "disabledMcpjsonServers"):
            if settings.data.get(key) is not None and not isinstance(settings.data[key], list):
                raise KeepUnreadableError(unreadable_message(settings.shown))
        return
    (claude,) = files
    if "mcpServers" in claude.data and not isinstance(claude.data["mcpServers"], dict):
        raise KeepUnreadableError(unreadable_message(claude.shown))
    projects = claude.data.get("projects")
    if projects is None:
        return
    if not isinstance(projects, dict):
        raise KeepUnreadableError(unreadable_message(claude.shown))
    entry = projects.get(_project_key(claude.data, project_root))
    if entry is None:
        return
    if not isinstance(entry, dict) or ("mcpServers" in entry and not isinstance(entry["mcpServers"], dict)):
        raise KeepUnreadableError(unreadable_message(claude.shown))


def _dumps(data: Any, original: str | None) -> str:
    """JSON in the original file's style where it can be told: its indent
    (or compact separators), line endings, ASCII escaping and trailing
    newline. A new file gets two spaces."""
    if original is None:
        return json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    ascii_only = re.search(r"\\u[0-9a-fA-F]{4}", original) is not None
    match = re.search(r"\n([ \t]+)\S", original)
    if match is not None:
        text = json.dumps(data, indent=match.group(1), ensure_ascii=ascii_only)
    elif "\n" in original.strip():
        text = json.dumps(data, indent=2, ensure_ascii=ascii_only)
    else:
        item = ", " if re.search(r",\s", original) else ","
        key = ": " if re.search(r":\s", original) else ":"
        text = json.dumps(data, separators=(item, key), ensure_ascii=ascii_only)
    text += "\n" if original.endswith("\n") else ""
    return text.replace("\n", "\r\n") if "\r\n" in original else text


def _lock_path() -> Path:
    return Path.home() / ".claude-wrapper" / "locks" / "keep-server.lock"


@contextlib.contextmanager
def _locked() -> Iterator[None]:
    """One writer at a time, across processes."""
    path = _lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _atomic_write(path: Path, content: bytes, default_mode: int, expect: str | None = None) -> None:
    """Write via a temporary file in the same folder, moved into place,
    keeping the file's permissions. A link is followed, never replaced.
    With `expect`, the file must still have that print just before the move."""
    real = path.resolve() if path.is_symlink() else path
    real.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = real.stat().st_mode & 0o777
    except FileNotFoundError:
        mode = default_mode
    temporary = real.with_name(f".{real.name}.{uuid.uuid4().hex}.tmp")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(temporary, mode)
        if expect is not None and _print(real) != expect:
            raise KeepConflictError(CHANGED_MESSAGE)
        os.replace(temporary, real)
    finally:
        temporary.unlink(missing_ok=True)


def backups_dir() -> Path:
    return Path.home() / ".claude-wrapper" / "backups"


def _project_backups(project_root: Path) -> Path:
    return backups_dir() / hashlib.sha256(str(project_root.resolve()).encode()).hexdigest()[:16]


def _backup(file: _File, folder: Path, prefix: str) -> None:
    """A copy of the file as read (mode 0600), the last 5 kept per file."""
    if file.raw is None:
        return
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    os.chmod(backups_dir(), 0o700)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    target = folder / f"{prefix}.{stamp}"
    _atomic_write(target, file.raw, 0o600)
    os.chmod(target, 0o600)
    old = sorted(p for p in folder.glob(f"{prefix}.*") if not p.name.endswith(".tmp"))
    for stale in old[:-MAX_BACKUPS]:
        stale.unlink(missing_ok=True)


# ---- the entry ------------------------------------------------------------------


def _entry(summary: ServerSummary, place: Place, values: Mapping[str, str] | None, masked: bool) -> dict[str, Any]:
    """The config entry. Project: `${VAR}` references only. Local: the
    values, or `••••` for the preview. Story 4.3f: a server that signs you
    in is its URL only, in both places; a token server's header refers to
    a variable you set (`Bearer ${GITHUB_TOKEN}`), never the token."""
    kind = oauth.kind_of(summary)
    if kind is not None:
        entry = registry.config_entry(summary, None)
        if kind == "token":
            entry["headers"] = {"Authorization": "Bearer ${" + token_var(summary) + "}"}
        return entry
    if place == "project":
        variables = _vars(summary)
        refs = {n.name: "${" + variables[(n.kind, n.name)] + "}" for n in summary.setup_needs}
        install = summary.install
        kinds = {id(v): "env" for v in install.fixed_env} if install else {}

        def fixed(value: FixedValue) -> str:
            if not value.secret:
                return value.value
            kind = kinds.get(id(value), "header")
            return "${" + variables.get((f"fixed-{kind}", value.name), _as_var(value.name)) + "}"

        return registry.config_entry(summary, refs, fixed)
    if masked:
        return registry.config_entry(
            summary, {n.name: MASK for n in summary.setup_needs}, lambda v: MASK if v.secret else v.value
        )
    return registry.config_entry(summary, values)


def _fragment(place: Place, project_key: str, name: str, entry: dict) -> dict:
    if place == "project":
        return {"mcpServers": {name: entry}}
    return {"projects": {project_key: {"mcpServers": {name: entry}}}}


def _strings(value: Any) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _settings_change(settings: dict, name: str) -> dict[str, list[str]]:
    """The settings lists after keeping `name`: added to the enabled list,
    removed from the disabled one. The preview shows exactly this."""
    enabled = _strings(settings.get("enabledMcpjsonServers"))
    change = {"enabledMcpjsonServers": enabled if name in enabled else [*enabled, name]}
    disabled = _strings(settings.get("disabledMcpjsonServers"))
    if name in disabled:
        change["disabledMcpjsonServers"] = [v for v in disabled if v != name]
    return change


def _disabled_elsewhere(project_root: Path, name: str) -> list[str]:
    """Other places that keep a project server off (never written here)."""
    found = []
    sources = [
        (".claude/settings.json", _read_lenient(project_root / ".claude" / "settings.json")),
        ("~/.claude.json", _project_entry(_read_lenient(Path.home() / ".claude.json"), project_root)),
    ]
    for shown, data in sources:
        if name in _strings(data.get("disabledMcpjsonServers")):
            found.append(f"{name} is also turned off in {shown}; Claude Code won't start it until it's removed there.")
    return found


def _load_all(place: Place, project_root: Path) -> list[_File]:
    files = [_load(path, shown) for path, shown in _targets(place, project_root)]
    _check_shapes(place, files, project_root)
    return files


def find_claude() -> str | None:
    """The Claude Code CLI, if installed (tests replace this)."""
    return shutil.which("claude")


def preview(
    client: Any, run: Any, project_root: Path, server: str, place: Place, scope: str = "run", name: str | None = None
) -> KeepPreview:
    """Exactly what keeping would write, masked. Writes nothing."""
    candidate = _open_offer(client, run, project_root, server, scope)
    summary = candidate.summary
    chosen = _chosen_name(summary, name, project_root)
    paths = [path for path, _ in _targets(place, project_root)]
    expected = _fingerprint(paths)
    files = _load_all(place, project_root)
    try:
        entry = _entry(summary, place, None, masked=True)
    except registry.InvalidInstallSpec as exc:
        raise KeepNotOfferedError(f"Its install details aren't valid ({exc}).") from None
    project_key = _project_key(files[0].data, project_root) if place == "local" else ""
    shown = json.dumps(_fragment(place, project_key, chosen, entry), indent=2, ensure_ascii=False)
    needs = _needs(run.run_id, candidate)
    extra: dict[str, Any] = {}
    if place == "project":
        extra = {
            "settings_preview": json.dumps(_settings_change(files[1].data, chosen), indent=2, ensure_ascii=False),
            "env_notes": _env_notes(summary),
            "warnings": _disabled_elsewhere(project_root, chosen),
        }
    else:
        cli = find_claude() is not None
        extra = {
            "needs_values": [n for n in needs if not n.held],
            # Story 4.3f: a kept token server refers to a variable here too.
            "env_notes": _env_notes(summary) if oauth.kind_of(summary) == "token" else [],
            "method": "cli" if cli else "file",
            "method_note": CLI_NOTE if cli and summary.setup_needs else (None if cli else DIRECT_NOTE),
            "backup_note": BACKUP_NOTE,
        }
    return KeepPreview(
        server=summary.name,
        scope=summary.scope,
        config_name=chosen,
        place=place,
        label=PLACE_LABELS[place],
        note=PLACE_NOTES[place],
        file=PLACE_FILES[place],
        preview=shown,
        expected_hash=expected,
        sign_in_note=sign_in_note(summary),
        **extra,
    )


def _local_values(run_id: str, candidate: _Candidate, given: Mapping[str, str] | None) -> dict[str, str]:
    held = credentials.held(run_id, candidate.key) or {}
    given = dict(given or {})
    values: dict[str, str] = {}
    for need in candidate.summary.setup_needs:
        value = held.get(need.name) or (given.get(need.name) or "").strip()
        if not value:
            raise KeepValuesError(VALUES_MESSAGE)
        values[need.name] = value
    return values


def _write_project(files: list[_File], name: str, entry: dict, project_root: Path) -> None:
    """`.mcp.json` and the settings file, both backed up; `.mcp.json` is put
    back if the settings file can't be saved."""
    mcp, settings = files
    mcp.data.setdefault("mcpServers", {})[name] = entry
    settings.data.update(_settings_change(settings.data, name))
    folder = _project_backups(project_root)
    _backup(mcp, folder, "mcp.json")
    _backup(settings, folder, "settings.local.json")
    try:
        _atomic_write(mcp.path, _dumps(mcp.data, mcp.text).encode("utf-8"), 0o644, mcp.printed)
    except OSError as exc:
        raise KeepWriteError(f"Couldn't save .mcp.json ({exc.strerror or exc}); nothing was changed.") from None
    try:
        _atomic_write(settings.path, _dumps(settings.data, settings.text).encode("utf-8"), 0o644, settings.printed)
    except (OSError, KeepConflictError) as exc:
        try:
            if mcp.raw is None:
                mcp.path.unlink(missing_ok=True)
            else:
                _atomic_write(mcp.path, mcp.raw, 0o644)
        except OSError:
            raise KeepWriteError(
                f"Couldn't save {SETTINGS_FILE}, nor put .mcp.json back; restore it from {folder}."
            ) from None
        if isinstance(exc, KeepConflictError):
            raise
        reason = exc.strerror or exc
        raise KeepWriteError(f"Couldn't save {SETTINGS_FILE} ({reason}); .mcp.json was put back, nothing changed.") from None


def _cli_message(text: str, secrets: tuple[str, ...]) -> str:
    cleaned = clean_text(scrub.scrub_known(scrub.scrub(text, secrets))) or "no reason given"
    return cleaned[:MAX_CLI_MESSAGE_CHARS]


def _write_local_cli(cli: str, project_root: Path, name: str, entry: dict, values: Mapping[str, str]) -> None:
    """`claude mcp add-json --scope local`, from the project folder, then
    read back through `config.py`."""
    secrets = scrub.secret_parts(env=list(values.values()))
    # The JSON (and any key in it) goes through stdin ("-"), never argv, so
    # it never shows in the process list.
    argv = [cli, "mcp", "add-json", "--scope", "local", name, "-"]
    try:
        done = subprocess.run(
            argv,
            cwd=project_root,
            input=json.dumps(entry),
            capture_output=True,
            text=True,
            timeout=CLI_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise KeepCliError(
            f"Claude Code didn't finish within {CLI_TIMEOUT_SECONDS} s; check with `claude mcp list` before trying again."
        ) from None
    except OSError as exc:
        raise KeepCliError(f"Couldn't run Claude Code: {_cli_message(str(exc), secrets)}") from None
    if done.returncode != 0:
        reason = _cli_message(done.stderr or done.stdout or "", secrets)
        raise KeepCliError(f"Claude Code couldn't add it: {reason}")
    if not any(c.name == name and c.scope == "local" for c in load_server_configs(project_root, {})):
        raise KeepCliError("Claude Code said it added it, but it isn't in ~/.claude.json for this project.")


def _write_local_file(file: _File, name: str, entry: dict, project_root: Path) -> None:
    data = file.data
    project = data.setdefault("projects", {}).setdefault(_project_key(data, project_root), {})
    project.setdefault("mcpServers", {})[name] = entry
    _backup(file, backups_dir(), "claude.json")
    try:
        _atomic_write(file.path, _dumps(data, file.text).encode("utf-8"), 0o600, file.printed)
    except OSError as exc:
        raise KeepWriteError(f"Couldn't save ~/.claude.json ({exc.strerror or exc}); nothing was changed.") from None


def keep(
    client: Any,
    run: Any,
    project_root: Path,
    server: str,
    place: Place,
    values: Mapping[str, str] | None,
    expected_hash: str,
    scope: str = "run",
    name: str | None = None,
) -> KeepOffer:
    """Write the server's entry where the developer chose, after checking
    nothing changed since the preview. Returns the offer, now kept."""
    candidate = _open_offer(client, run, project_root, server, scope)
    summary = candidate.summary
    entry_values = _local_values(run.run_id, candidate, values) if place == "local" else None
    paths = [path for path, _ in _targets(place, project_root)]
    with _locked():
        if _fingerprint(paths) != expected_hash:
            raise KeepConflictError(CHANGED_MESSAGE)
        files = _load_all(place, project_root)
        chosen = _chosen_name(summary, name, project_root)
        try:
            entry = _entry(summary, place, entry_values, masked=False)
        except registry.InvalidInstallSpec as exc:
            raise KeepNotOfferedError(f"Its install details aren't valid ({exc}).") from None
        if place == "project":
            _write_project(files, chosen, entry, project_root)
        else:
            cli = find_claude()
            if cli is not None:
                _backup(files[0], backups_dir(), "claude.json")
                _write_local_cli(cli, project_root, chosen, entry, entry_values or {})
            else:
                _write_local_file(files[0], chosen, entry, project_root)
    # The next plan lists it as one of the developer's own servers.
    discovery.clear_cache()
    _remember(client, run.run_id, candidate.key, {"state": "kept", "place": place, "name": chosen})
    credentials.release(run.run_id, candidate.key)
    return _offer(run.run_id, candidate, configured_names(project_root), _states(client, run.run_id))
