"""The chosen project and the recent list, kept in
`~/.claude-wrapper/projects.json` (Story 1.5a).

A small file, not Redis: the app must start, and show the chooser, without
Redis. Written atomically (a temporary file moved into place) under a lock
shared by every process, so a crash never leaves half a file and two
writers never lose each other's change. A damaged file is moved aside to
`projects.json.bad`, never silently overwritten.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)

MAX_RECENT = 10


class ProjectStoreError(Exception):
    """The choice could not be saved."""


class RecentEntry(BaseModel):
    path: str
    opened_at: str


class ProjectsFile(BaseModel):
    current: str | None = None
    recent: list[RecentEntry] = []


def store_path() -> Path:
    # Read per call: tests point HOME somewhere else.
    return Path.home() / ".claude-wrapper" / "projects.json"


@contextlib.contextmanager
def _locked() -> Iterator[None]:
    """An exclusive lock on a sidecar file, across processes."""
    lock_path = store_path().with_name("projects.json.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _read() -> ProjectsFile:
    path = store_path()
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return ProjectsFile()
    except OSError as exc:
        logger.warning("could not read %s: %s", path, exc)
        return ProjectsFile()
    try:
        return ProjectsFile.model_validate_json(raw)
    except (ValueError, ValidationError):
        # Keep it for the developer to look at; start afresh.
        try:
            os.replace(path, path.with_name("projects.json.bad"))
            logger.warning("%s was damaged; moved it to projects.json.bad", path)
        except OSError as exc:
            logger.warning("%s is damaged and could not be moved aside: %s", path, exc)
        return ProjectsFile()


def load() -> ProjectsFile:
    if not store_path().parent.exists():
        return ProjectsFile()
    try:
        with _locked():
            return _read()
    except OSError as exc:
        logger.warning("could not lock the projects file: %s", exc)
        return ProjectsFile()


def _save(data: ProjectsFile) -> None:
    path = store_path()
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as fh:
            fh.write(json.dumps(data.model_dump(), indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def set_current(project: Path) -> ProjectsFile:
    """Make `project` current and put it first in the recent list."""
    try:
        with _locked():
            data = _read()
            key = str(project)
            now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            recent = [RecentEntry(path=key, opened_at=now), *(e for e in data.recent if e.path != key)]
            data = ProjectsFile(current=key, recent=recent[:MAX_RECENT])
            _save(data)
            return data
    except OSError as exc:
        raise ProjectStoreError(f"The choice could not be saved: {exc.strerror or exc}.") from exc
