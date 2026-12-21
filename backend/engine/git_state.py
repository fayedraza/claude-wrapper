"""Which commit a run started from (Story 3.11). Read-only."""

from __future__ import annotations

import subprocess
from pathlib import Path


def _git(project_root: Path, *args: str) -> str | None:
    try:
        done = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(project_root), *args],
            capture_output=True,
            text=True,
            timeout=3,
            check=True,
        )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        return None
    return done.stdout.strip()


def git_state(project_root: Path) -> tuple[str | None, bool | None]:
    """`(commit, project folder has uncommitted changes)`, or `(None, None)` when the
    project isn't a Git repository with at least one commit."""
    commit = _git(project_root, "rev-parse", "--verify", "HEAD")
    if not commit:
        return None, None
    # Not the app's own saved runs: they say nothing about the code.
    status = _git(project_root, "status", "--porcelain", "--", ".", ":(exclude)claude-wrapper-output")
    return commit, None if status is None else bool(status)


def current_branch(project_root: Path) -> str | None:
    """The checked-out branch (also one with no commit yet, as right after
    `git init`), `HEAD` when detached, or None when the folder isn't a Git
    repository. Read-only."""
    return (
        _git(project_root, "symbolic-ref", "-q", "--short", "HEAD")
        or _git(project_root, "rev-parse", "--abbrev-ref", "HEAD")
        or None
    )
