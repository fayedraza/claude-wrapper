"""Git actions for the project chooser (Story 1.5b): clone, the branch step
(list, switch, create) and `git init`.

Each runs only when the developer asks, with their own git setup (SSH keys,
credential helper, `user.name`/`user.email`). Git never waits on a prompt:
`GIT_TERMINAL_PROMPT=0`, no askpass program, no stdin and no controlling
terminal, and every command has a timeout. Credentials are never asked for,
stored, logged or shown: URLs carrying them are refused, and git's messages
are scrubbed of any that slip through. No fetch, pull, push, stash or commit.

A clone never makes itself the project: it only finishes as `succeeded`
with its folder, and the chooser then opens that folder as usual.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel

from .browse import ProjectPathError, check_folder_name, check_project, is_app_repo

logger = logging.getLogger(__name__)

GIT_TIMEOUT = 15  # seconds, every command but clone
CLONE_TIMEOUT = 10 * 60

TEST_FILE_URLS_ENV = "CLAUDE_WRAPPER_TEST_ALLOW_FILE_URLS"

GIT_MISSING = "Git isn't available. Install git, then try again."
BAD_URL = "Only https, ssh or git@ URLs."
CREDENTIALS_IN_URL = "Leave the password or token out of the URL; git uses your own sign-in."
DIRTY = "This folder has uncommitted changes. Commit or stash them in your terminal first."
CLONE_TIMED_OUT = "The clone took longer than 10 minutes, so it was stopped and its folder removed."
TARGET_GONE = "The folder to clone into no longer exists."

# The app's own saved runs say nothing about the developer's code.
OUTPUT_DIR = "claude-wrapper-output"

# Variables that would point git somewhere else, or let it ask for input.
_DROPPED_ENV = ("GIT_ASKPASS", "SSH_ASKPASS", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX")


class GitError(Exception):
    """A git action that failed or was refused, with a message for the developer."""


class GitUnavailableError(GitError):
    pass


def allow_file_urls() -> bool:
    """Test mode: `file://` clone URLs are allowed too. Never in production."""
    return os.environ.get(TEST_FILE_URLS_ENV) == "1"


def git_available() -> bool:
    return shutil.which("git") is not None


def git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _DROPPED_ENV}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


# `scheme://user:pass@` or `scheme://token@`: the userinfo goes.
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]+@")


def scrub(text: str) -> str:
    """git's message with any credentials in URLs removed."""
    return _URL_USERINFO.sub(r"\1", text)


def run_git(root: Path, *args: str, timeout: float = GIT_TIMEOUT) -> subprocess.CompletedProcess[str]:
    """Run `git -C root <args>`; the result whatever its exit code, stderr
    scrubbed. GitError when git is missing or the command times out."""
    try:
        done = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            errors="replace",
            stdin=subprocess.DEVNULL,
            env=git_env(),
            timeout=timeout,
            # No controlling terminal, so ssh can't ask for anything either.
            start_new_session=True,
        )
    except FileNotFoundError:
        if not git_available():
            raise GitUnavailableError(GIT_MISSING) from None
        raise GitError("That folder no longer exists.") from None
    except subprocess.TimeoutExpired:
        raise GitError(f"git {args[0]} took longer than {int(timeout)} seconds and was stopped.") from None
    except OSError as exc:
        raise GitError(f"git could not be run: {exc.strerror or exc}.") from None
    done.stderr = scrub(done.stderr)
    return done


def _check(root: Path, *args: str, fallback: str) -> str:
    done = run_git(root, *args)
    if done.returncode != 0:
        raise GitError(done.stderr.strip() or fallback)
    return done.stdout


def repo_root(path: Path) -> Path | None:
    """The top of the git repo `path` is in, or None when it isn't in one
    (or git is missing)."""
    try:
        done = run_git(path, "rev-parse", "--show-toplevel")
    except GitError:
        return None
    if done.returncode != 0 or not done.stdout.strip():
        return None
    try:
        return Path(done.stdout.strip()).resolve()
    except (OSError, RuntimeError):
        return None


def _require_repo(path: Path) -> Path:
    done = run_git(path, "rev-parse", "--show-toplevel")
    if done.returncode != 0 or not done.stdout.strip():
        raise GitError("This folder isn't a git repo.")
    return Path(done.stdout.strip()).resolve()


def is_dirty(path: Path) -> bool:
    """Whether the repo `path` is in has changes to tracked files (modified
    or staged). Untracked files don't count, nor the app's own saved runs
    (`claude-wrapper-output/` wherever it is in the repo)."""
    out = _check(
        path,
        "--no-optional-locks",
        "status",
        "--porcelain",
        "--untracked-files=no",
        "--",
        ":(top)",
        f":(top,exclude,glob)**/{OUTPUT_DIR}/**",
        fallback="The folder's changes could not be read.",
    )
    return bool(out.strip())


# --- Branches -------------------------------------------------------------


class Branch(BaseModel):
    name: str
    current: bool = False


class BranchList(BaseModel):
    # The top of the repo; differs from the project when it is a subfolder.
    repo_root: str
    # The checked-out branch (also one with no commit yet); None when detached.
    current: str | None
    detached: bool
    # Changes to tracked files: switch and create are refused.
    dirty: bool
    local: list[Branch]
    # Remote branches with no local branch yet, as of the last fetch.
    remote: list[Branch]


def _current_branch(path: Path) -> str | None:
    done = run_git(path, "symbolic-ref", "-q", "--short", "HEAD")
    if done.returncode != 0:
        return None
    return done.stdout.strip() or None


def _refs(path: Path) -> tuple[list[str], list[str]]:
    """`(local branches, remote branches not yet local)`. Never fetches."""
    out = _check(
        path,
        "for-each-ref",
        "--format=%(refname)%00%(upstream)",
        "refs/heads",
        "refs/remotes",
        fallback="The branches could not be read.",
    )
    local: list[str] = []
    remote: list[str] = []
    upstreams: set[str] = set()
    for line in out.splitlines():
        ref, _, upstream = line.partition("\0")
        if ref.startswith("refs/heads/"):
            local.append(ref.removeprefix("refs/heads/"))
            if upstream:
                upstreams.add(upstream)
        elif ref.startswith("refs/remotes/") and not ref.endswith("/HEAD"):
            remote.append(ref)
    local_names = set(local)
    remote_only = []
    for ref in remote:
        short = ref.removeprefix("refs/remotes/")
        _, _, branch = short.partition("/")
        if ref in upstreams or branch in local_names:
            continue
        remote_only.append(short)
    return local, remote_only


def list_branches(path: Path) -> BranchList:
    """Local branches, then remote ones not yet local. Never fetches."""
    top = _require_repo(path)
    local, remote = _refs(path)
    current = _current_branch(path)
    # A branch with no commit yet (right after `git init`) has no ref.
    if current and current not in local:
        local.insert(0, current)
    return BranchList(
        repo_root=str(top),
        current=current,
        detached=current is None,
        dirty=is_dirty(path),
        local=[Branch(name=n, current=n == current) for n in local],
        remote=[Branch(name=n) for n in remote],
    )


def switch_branch(path: Path, name: str) -> None:
    """Check out a local branch, or a remote one as a new local tracking
    branch. Refused with changes to tracked files; when git itself refuses
    (say an untracked file would be overwritten), its reason is the message."""
    local, remote = _refs(path)
    if name in local:
        args = ["switch", name]
    elif name in remote:
        args = ["switch", "--track", name]
    else:
        raise GitError(f"There is no branch named {name}.")
    if is_dirty(path):
        raise GitError(DIRTY)
    _check(path, *args, fallback=f"Could not switch to {name}.")


def create_branch(path: Path, name: str) -> str:
    """Create a branch from the current one and check it out. Refuses an
    invalid name, an existing one, and changes to tracked files."""
    clean = name.strip()
    if not clean or clean.startswith("-") or "@{" in clean:
        raise GitError("That isn't a valid branch name.")
    done = run_git(path, "check-ref-format", "--branch", clean)
    if done.returncode != 0 or done.stdout.strip() != clean:
        raise GitError("That isn't a valid branch name.")
    local, _ = _refs(path)
    if clean in local or clean == _current_branch(path):
        raise GitError(f"A branch named {clean} already exists.")
    if is_dirty(path):
        raise GitError(DIRTY)
    _check(path, "switch", "-c", clean, fallback=f"Could not create {clean}.")
    return clean


def init_repo(path: Path) -> None:
    """`git init` with the developer's default branch setting. No commit.
    Refused when the folder is already in a repo."""
    top = repo_root(path)
    if top is not None:
        raise GitError(f"This folder is already in the git repo at {top}.")
    _check(path, "init", "-q", fallback="git init failed.")


# --- Clone ----------------------------------------------------------------

_SCP_LIKE = re.compile(r"^[A-Za-z0-9._~-]+@[A-Za-z0-9.-]+:(?!/)[^\s]+$")


def check_clone_url(raw: str) -> str:
    """https, ssh or `user@host:path` (and file:// in test mode). Refuses a
    password anywhere, and an https user name other than `git` (a token)."""
    url = raw.strip()
    if not url or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url) or url.startswith("-"):
        raise GitError(BAD_URL)
    lower = url.lower()
    schemes = ("https://", "ssh://", *(("file://",) if allow_file_urls() else ()))
    if lower.startswith(schemes):
        try:
            parts = urlsplit(url)
            password, username, hostname = parts.password, parts.username, parts.hostname
        except ValueError:
            raise GitError(BAD_URL) from None
        if parts.scheme != "file" and not hostname:
            raise GitError(BAD_URL)
        if password is not None:
            raise GitError(CREDENTIALS_IN_URL)
        if parts.scheme == "https" and username is not None and username != "git":
            raise GitError(CREDENTIALS_IN_URL)
        return url
    if _SCP_LIKE.match(url):
        return url
    raise GitError(BAD_URL)


def clone_target(parent_raw: str, name: str) -> Path:
    """Where a clone would go, checked but not yet made: the parent is a
    usable folder, the result isn't in the app's repo. Whether the result is
    broad is the caller's question."""
    parent = check_project(parent_raw)
    target = parent / check_folder_name(name)
    if is_app_repo(target):
        raise ProjectPathError("That is inside Claude Wrapper's own folder. Choose another place.")
    return target


CloneState = Literal["running", "cancelling", "succeeded", "failed", "cancelled"]


class CloneView(BaseModel):
    id: str
    state: CloneState
    target: str
    # True when the clone made its folder (removed on failure); False when
    # it was given an empty one (emptied, kept).
    created_target: bool
    # git's latest progress line.
    progress: str = ""
    error: str | None = None


@dataclass
class CloneJob:
    id: str
    target: Path
    created_target: bool
    process: subprocess.Popen[bytes] | None = None
    state: CloneState = "running"
    progress: str = ""
    error: str | None = None
    lines: list[str] = field(default_factory=list)
    cancel_requested: bool = False
    finished_at: float | None = None
    done: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def view(self) -> CloneView:
        with self.lock:
            state = self.state
            if state == "running" and self.cancel_requested:
                state = "cancelling"
            return CloneView(
                id=self.id,
                state=state,
                target=str(self.target),
                created_target=self.created_target,
                progress=self.progress,
                error=self.error,
            )


_jobs: dict[str, CloneJob] = {}
_jobs_lock = threading.Lock()
_KEEP_FINISHED = 60 * 60


# --- Clones in progress, on disk, for clean-up after a restart -------------


class _Pending(BaseModel):
    target: str
    created: bool


_pending_lock = threading.Lock()


def pending_path() -> Path:
    # Read per call: tests point HOME somewhere else.
    return Path.home() / ".claude-wrapper" / "clones.json"


def _read_pending() -> list[_Pending]:
    try:
        data = json.loads(pending_path().read_text())
        return [_Pending.model_validate(e) for e in data]
    except (OSError, ValueError, TypeError):
        return []


def _write_pending(entries: list[_Pending]) -> None:
    path = pending_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"clones.json.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps([e.model_dump() for e in entries]))
    os.replace(tmp, path)


def _remember(target: Path, created: bool) -> None:
    with _pending_lock:
        entries = [e for e in _read_pending() if e.target != str(target)]
        _write_pending([*entries, _Pending(target=str(target), created=created)])


def _forget(target: Path) -> None:
    with _pending_lock:
        entries = _read_pending()
        kept = [e for e in entries if e.target != str(target)]
        if len(kept) != len(entries):
            _write_pending(kept)


def _empty_folder(path: Path) -> bool:
    try:
        return path.is_dir() and not path.is_symlink() and not any(path.iterdir())
    except OSError:
        return False


def _remove_partial(target: Path, created: bool) -> None:
    """Remove what a clone wrote: its folder if it made it, else only what is
    inside the empty folder it was given."""
    if not target.exists() or target.is_symlink() or not target.is_dir():
        return
    if created:
        shutil.rmtree(target)
        return
    for child in target.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def clean_up_after_restart() -> list[str]:
    """Clones a previous process left unfinished: remove what they wrote
    (only the folders listed) and drop the entries. Returns their folders."""
    with _pending_lock:
        entries = _read_pending()
        cleaned = []
        for entry in entries:
            try:
                _remove_partial(Path(entry.target), entry.created)
                cleaned.append(entry.target)
            except OSError as exc:
                logger.warning("Could not remove the unfinished clone in %s: %s", entry.target, exc)
        if entries:
            _write_pending([])
    return cleaned


# --- Running a clone ------------------------------------------------------


def _kill(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except OSError:
        try:
            process.kill()
        except OSError:
            pass


def _read_stderr(job: CloneJob) -> None:
    """git's progress lines end in `\\r`, the rest in `\\n`."""
    assert job.process is not None and job.process.stderr is not None
    stream = job.process.stderr
    buffer = b""

    def keep(raw: bytes) -> None:
        line = scrub(raw.decode("utf-8", "replace").strip())
        if not line:
            return
        with job.lock:
            job.progress = line
            job.lines.append(line)
            del job.lines[:-200]

    while True:
        chunk = stream.read1(4096)
        if not chunk:
            break
        buffer += chunk
        parts = re.split(rb"[\r\n]", buffer)
        buffer = parts.pop()
        for raw in parts:
            keep(raw)
    keep(buffer)


_PROGRESS = re.compile(r"^(Cloning into|remote: (Enumerating|Counting|Compressing|Total)|Receiving|Resolving|Updating files)")


def _failure_message(lines: list[str]) -> str:
    useful = [ln for ln in lines if not _PROGRESS.match(ln)]
    return "\n".join(useful[-10:]) or "The clone failed."


def _watch(job: CloneJob, timeout: float) -> None:
    assert job.process is not None
    state: CloneState = "failed"
    error: str | None = "The clone stopped unexpectedly."
    try:
        reader = threading.Thread(target=_read_stderr, args=(job,), daemon=True)
        reader.start()
        timed_out = False
        try:
            job.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill(job.process)
            job.process.wait()
        reader.join(timeout=5)
        with job.lock:
            cancelled = job.cancel_requested
            lines = list(job.lines)
            ok = not cancelled and not timed_out and job.process.returncode == 0
            if ok:
                # Decided under the lock, so a cancel can't land in between.
                state, error = "succeeded", None
        if not ok:
            if cancelled:
                state, error = "cancelled", None
            elif timed_out:
                state, error = "failed", CLONE_TIMED_OUT
            else:
                state, error = "failed", _failure_message(lines)
            _remove_partial(job.target, job.created_target)
    except Exception as exc:  # noqa: BLE001 -- the job must still end
        logger.warning("Clean-up of the clone in %s failed: %s", job.target, exc)
        if state != "succeeded":
            error = f"{error + ' ' if error else ''}Its folder could not be fully removed: {exc}"
    finally:
        with job.lock:
            job.state, job.error, job.finished_at = state, error, time.monotonic()
        try:
            _forget(job.target)
        except OSError:
            pass
        job.done.set()


def _prune() -> None:
    now = time.monotonic()
    with _jobs_lock:
        for job_id in [j.id for j in _jobs.values() if j.finished_at and now - j.finished_at > _KEEP_FINISHED]:
            _jobs.pop(job_id, None)


def _reserve(target: Path) -> bool:
    """Claim the clone's folder: make it (True), or take an existing empty
    one (False). Called under `_jobs_lock`."""
    if any(j.target == target and j.state == "running" for j in _jobs.values()):
        raise ProjectPathError(f"{target.name} is already being cloned into. Choose another name.")
    try:
        target.mkdir()
        return True
    except FileExistsError:
        if _empty_folder(target):
            return False
        raise ProjectPathError(
            f"{target.name} already exists there and isn't an empty folder. Choose another name."
        ) from None
    except FileNotFoundError:
        raise ProjectPathError("That folder doesn't exist.") from None
    except OSError as exc:
        raise ProjectPathError(f"The folder could not be created: {exc.strerror or exc}.") from None


def start_clone(url: str, target: Path, timeout: float = CLONE_TIMEOUT) -> CloneJob:
    """Start `git clone --progress` into `target` (checked by clone_target)
    in the background; it never becomes the project by itself."""
    clean_url = check_clone_url(url)
    if not git_available():
        raise GitUnavailableError(GIT_MISSING)
    _prune()
    with _jobs_lock:
        created = _reserve(target)
        job = CloneJob(id=uuid.uuid4().hex, target=target, created_target=created)
        _jobs[job.id] = job
    try:
        _remember(target, created)
        job.process = subprocess.Popen(
            ["git", "clone", "--progress", "--", clean_url, str(target)],
            cwd=str(target.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=git_env(),
            start_new_session=True,
        )
    except BaseException as exc:
        with _jobs_lock:
            _jobs.pop(job.id, None)
        try:
            _remove_partial(target, created)
            _forget(target)
        except OSError:
            pass
        if isinstance(exc, FileNotFoundError):
            raise (GitUnavailableError(GIT_MISSING) if not git_available() else GitError(TARGET_GONE)) from None
        if isinstance(exc, OSError):
            raise GitError(f"git could not be run: {exc.strerror or exc}.") from None
        raise
    threading.Thread(target=_watch, args=(job, timeout), daemon=True, name=f"clone-{job.id}").start()
    return job


def get_clone(job_id: str) -> CloneJob | None:
    _prune()
    with _jobs_lock:
        return _jobs.get(job_id)


def cancel_clone(job_id: str, wait: float = GIT_TIMEOUT) -> CloneJob | None:
    """Stop git and remove the partial folder. Waits up to `wait` seconds
    for the clean-up; the view says `cancelling` until it is done."""
    job = get_clone(job_id)
    if job is None:
        return None
    with job.lock:
        running = job.state == "running"
        if running:
            job.cancel_requested = True
    if running and job.process is not None:
        _kill(job.process)
        job.done.wait(timeout=wait)
    return job
