"""Checking and browsing folders for the project chooser (Story 1.5a).

Folders only, never files. A project must be an existing, readable folder
that isn't the app's own repo. The home folder, `/`, anything above home
and any folder holding the app's own repo are "broad": allowed, but only
after the developer confirms.
"""

from __future__ import annotations

import heapq
import os
from pathlib import Path

from pydantic import BaseModel

# backend/projects/browse.py -> parents[2] is the app's own repo.
APP_ROOT = Path(__file__).resolve().parents[2]

MAX_ENTRIES = 500

BROAD_WARNING = (
    "This folder holds much more than one project. Agents could request any file in it; "
    "Pre-Flight still asks for each one."
)

CONTAINS_APP_WARNING = (
    "It contains Claude Wrapper itself. Agents could request any file in it, including the app's own; "
    "Pre-Flight still asks for each one."
)

HOME_UNREADABLE = "Your home folder can't be read. Enter a folder path instead."

RESERVED_NAMES = {".", "..", ".git"}


class ProjectPathError(Exception):
    """A folder that can't be used, with a message for the developer."""


class FolderEntry(BaseModel):
    name: str
    path: str


class FolderListing(BaseModel):
    path: str
    # None at the top of the file system.
    parent: str | None
    entries: list[FolderEntry]
    # True when there were more than MAX_ENTRIES folders.
    truncated: bool = False


def _absolute(raw: str) -> Path:
    text = raw.strip()
    if not text:
        raise ProjectPathError("Enter a folder path.")
    if "\0" in text:
        raise ProjectPathError("That folder doesn't exist.")
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise ProjectPathError("Enter a full path, starting with /.")
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        raise ProjectPathError("That folder doesn't exist.") from None


def existing_folder(raw: str) -> Path:
    """An existing, readable folder, resolved."""
    path = _absolute(raw)
    try:
        exists, is_dir = path.exists(), path.is_dir()
    except OSError:
        raise ProjectPathError("That folder can't be read.") from None
    if not exists:
        raise ProjectPathError("That folder doesn't exist.")
    if not is_dir:
        raise ProjectPathError("That is a file, not a folder.")
    if not os.access(path, os.R_OK | os.X_OK):
        raise ProjectPathError("That folder can't be read.")
    return path


def is_app_repo(path: Path) -> bool:
    return path == APP_ROOT or APP_ROOT in path.parents


def check_project(raw: str) -> Path:
    """A folder that can be the project, or ProjectPathError."""
    path = existing_folder(raw)
    if is_app_repo(path):
        raise ProjectPathError("That is Claude Wrapper's own folder. Choose your project's folder instead.")
    return path


def is_broad(path: Path) -> bool:
    """The home folder, `/`, or any folder above home."""
    home = Path.home().resolve()
    return path == home or path == Path(path.anchor) or path in home.parents


def needs_confirm(path: Path) -> str | None:
    """The warning to confirm before `path` becomes the project, if any."""
    if is_broad(path):
        return BROAD_WARNING
    if path in APP_ROOT.parents:
        return CONTAINS_APP_WARNING
    return None


def _home() -> Path:
    try:
        return existing_folder(str(Path.home()))
    except (ProjectPathError, RuntimeError, KeyError):
        raise ProjectPathError(HOME_UNREADABLE) from None


def list_folders(raw: str | None, show_hidden: bool = False) -> FolderListing:
    """The folders directly inside a folder (home when none is given)."""
    path = existing_folder(raw) if raw else _home()
    def folders(it):
        for entry in it:
            if not show_hidden and entry.name.startswith("."):
                continue
            try:
                if not entry.is_dir():
                    continue
            except OSError:
                continue
            yield entry.name

    try:
        with os.scandir(path) as it:
            # Only the first MAX_ENTRIES are kept, however many there are.
            names = heapq.nsmallest(MAX_ENTRIES + 1, folders(it), key=lambda n: (n.lower(), n))
    except OSError:
        raise ProjectPathError("That folder can't be read.") from None
    parent = None if path.parent == path else str(path.parent)
    return FolderListing(
        path=str(path),
        parent=parent,
        entries=[FolderEntry(name=n, path=str(path / n)) for n in names[:MAX_ENTRIES]],
        truncated=len(names) > MAX_ENTRIES,
    )


def check_folder_name(name: str) -> str:
    """A name a new folder can have, stripped, or ProjectPathError."""
    clean = name.strip()
    if not clean:
        raise ProjectPathError("Enter a name for the new folder.")
    if (
        clean in RESERVED_NAMES
        or clean.startswith("-")
        or "/" in clean
        or any(ord(c) < 32 or ord(c) == 127 for c in clean)
        or len(clean.encode()) > 255
    ):
        raise ProjectPathError("That name can't be used for a folder.")
    return clean


def create_folder(parent_raw: str, name: str) -> Path:
    """Make a new, empty folder `name` inside `parent_raw`. Never reuses one
    that already exists."""
    parent = existing_folder(parent_raw)
    clean = check_folder_name(name)
    target = parent / clean
    if is_app_repo(target):
        raise ProjectPathError("That is inside Claude Wrapper's own folder. Choose another place.")
    if os.path.lexists(target):
        raise ProjectPathError(f"A folder named {clean} already exists there.")
    try:
        target.mkdir()
    except FileExistsError:
        raise ProjectPathError(f"A folder named {clean} already exists there.") from None
    except OSError as exc:
        raise ProjectPathError(f"The folder could not be created: {exc.strerror or exc}.") from None
    return target
