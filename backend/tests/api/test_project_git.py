"""Story 1.5b: git actions in the project chooser -- clone, the branch step
and creating a repo. Real git in temp folders; clones come from a local bare
repo through the test-only file:// allowance. HOME is a temp folder per test
(conftest), so no global git config applies."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from projects import git_ops

IDENTITY = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
}


@pytest.fixture(autouse=True)
def _no_env_override(monkeypatch) -> None:
    monkeypatch.delenv("CLAUDE_WRAPPER_CLAUDE_DIR", raising=False)
    monkeypatch.delenv(git_ops.TEST_FILE_URLS_ENV, raising=False)


def git(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **IDENTITY},
    )
    return done.stdout.strip()


def make_repo(root: Path, branch: str = "main") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", "-b", branch)
    (root / "README.md").write_text("hello\n")
    git(root, "add", "README.md")
    git(root, "commit", "-q", "-m", "first")
    return root


@pytest.fixture
def bare(tmp_path: Path) -> Path:
    """A bare repo with `main` and `feature`, to clone from."""
    work = make_repo(tmp_path / "upstream-work")
    git(work, "branch", "feature")
    remote = tmp_path / "upstream.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(remote)], check=True)
    return remote


@pytest.fixture
def file_urls(monkeypatch) -> None:
    monkeypatch.setenv(git_ops.TEST_FILE_URLS_ENV, "1")


@pytest.fixture
def repo(tmp_path: Path, client: TestClient) -> Path:
    """A repo with `main` and `dev`, chosen as the project."""
    root = make_repo(tmp_path / "proj")
    git(root, "branch", "dev")
    assert client.put("/api/projects/current", json={"path": str(root)}).status_code == 200
    return root


@pytest.fixture
def slow_ssh(tmp_path: Path, monkeypatch) -> None:
    """ssh that never answers, so a clone hangs until stopped."""
    script = tmp_path / "slow-ssh.sh"
    script.write_text("#!/bin/sh\nsleep 60\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("GIT_SSH_COMMAND", str(script))


def wait_for(client: TestClient, job_id: str, timeout: float = 30) -> dict:
    """The clone's view once its job has finished (its own done signal)."""
    job = git_ops.get_clone(job_id)
    assert job is not None
    assert job.done.wait(timeout=timeout), "the clone never finished"
    return client.get(f"/api/projects/clone/{job_id}").json()


def clone(client: TestClient, url: str, parent: Path, name: str, **extra):
    return client.post("/api/projects/clone", json={"url": url, "parent": str(parent), "name": name, **extra})


# --- Clone -----------------------------------------------------------------


def test_a_clone_becomes_the_project_then_lists_its_branches(
    client: TestClient, bare: Path, tmp_path: Path, file_urls
) -> None:
    parent = tmp_path / "code"
    parent.mkdir()
    response = clone(client, f"file://{bare}", parent, "my-clone")
    assert response.status_code == 200
    body = wait_for(client, response.json()["id"])

    assert body["state"] == "succeeded", body
    target = parent / "my-clone"
    assert body["target"] == str(target)
    assert (target / "README.md").read_text() == "hello\n"
    # A clone never becomes the project by itself: the chooser opens it.
    assert client.get("/api/projects/current").json()["project"] is None
    opened = client.put("/api/projects/current", json={"path": body["target"]}).json()
    assert opened["project"]["branch"] == "main"

    branches = client.get("/api/projects/branches").json()
    assert branches["current"] == "main"
    assert [b["name"] for b in branches["local"]] == ["main"]
    # The remote-tracking `main` is the local one's upstream, so only `feature` is listed.
    assert [b["name"] for b in branches["remote"]] == ["origin/feature"]


def test_a_failed_clone_shows_gits_error_and_removes_its_folder(
    client: TestClient, tmp_path: Path, file_urls
) -> None:
    response = clone(client, f"file://{tmp_path}/no-such-repo.git", tmp_path, "gone")
    body = wait_for(client, response.json()["id"])

    assert body["state"] == "failed"
    assert "fatal" in body["error"] or "does not appear" in body["error"]
    assert not (tmp_path / "gone").exists()
    assert client.get("/api/projects/current").json()["project"] is None


def test_git_never_waits_on_a_prompt(monkeypatch) -> None:
    monkeypatch.setenv("GIT_ASKPASS", "/bin/echo")
    monkeypatch.setenv("SSH_ASKPASS", "/bin/echo")
    env = git_ops.git_env()
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert "GIT_ASKPASS" not in env and "SSH_ASKPASS" not in env


def test_an_https_clone_that_needs_a_sign_in_fails_without_a_prompt(client: TestClient, tmp_path: Path) -> None:
    # Nothing listens there, so git fails at once; it never asks for credentials.
    response = clone(client, "https://127.0.0.1:9/private/repo.git", tmp_path, "private")
    body = wait_for(client, response.json()["id"])
    assert body["state"] == "failed"
    assert body["error"]
    assert not (tmp_path / "private").exists()


@pytest.mark.parametrize(
    "url",
    ["https://github.com/a/b.git", "ssh://git@github.com/a/b.git", "git@github.com:a/b.git"],
)
def test_https_ssh_and_scp_urls_are_accepted(url: str) -> None:
    assert git_ops.check_clone_url(url) == url


@pytest.mark.parametrize(
    "url",
    ["file:///x", "ftp://host/repo.git", "/local/path", "ext::sh -c touch", "-uhttps://x", "http://host/r.git", ""],
)
def test_other_urls_are_refused(client: TestClient, tmp_path: Path, url: str) -> None:
    response = clone(client, url, tmp_path, "x")
    assert response.status_code == 400
    assert response.json()["message"] == "Only https, ssh or git@ URLs."
    assert not (tmp_path / "x").exists()


@pytest.mark.parametrize(
    "url",
    [
        "https://me:secret@github.com/a/b.git",
        "https://ghp_TOKEN123@github.com/a/b.git",
        "ssh://git:secret@github.com/a/b.git",
    ],
)
def test_credentials_in_the_url_are_refused(client: TestClient, tmp_path: Path, url: str) -> None:
    response = clone(client, url, tmp_path, "b")
    assert response.status_code == 400
    assert response.json()["message"] == git_ops.CREDENTIALS_IN_URL
    assert not (tmp_path / "b").exists()


@pytest.mark.parametrize("url", ["https://git@github.com/a/b.git", "ssh://git@github.com/a/b.git", "deploy@host:a/b"])
def test_a_plain_user_name_is_fine(url: str) -> None:
    assert git_ops.check_clone_url(url) == url


def test_credentials_are_scrubbed_from_gits_messages() -> None:
    text = "fatal: unable to access 'https://me:pw@host/r.git/': x; also https://TOKEN@host/r.git"
    scrubbed = git_ops.scrub(text)
    assert "pw" not in scrubbed and "TOKEN" not in scrubbed and "me:" not in scrubbed
    assert "https://host/r.git" in scrubbed


def test_file_urls_are_allowed_only_in_test_mode(client: TestClient, bare: Path, tmp_path: Path, monkeypatch) -> None:
    assert client.get("/api/projects/current").json()["allow_file_urls"] is False
    assert clone(client, f"file://{bare}", tmp_path, "a").status_code == 400

    monkeypatch.setenv(git_ops.TEST_FILE_URLS_ENV, "1")
    assert client.get("/api/projects/current").json()["allow_file_urls"] is True
    response = clone(client, f"file://{bare}", tmp_path, "a")
    assert response.status_code == 200
    assert wait_for(client, response.json()["id"])["state"] == "succeeded"


def test_a_non_empty_target_is_refused_before_cloning(
    client: TestClient, bare: Path, tmp_path: Path, file_urls
) -> None:
    (tmp_path / "taken").mkdir()
    (tmp_path / "taken" / "keep.txt").write_text("mine")
    response = clone(client, f"file://{bare}", tmp_path, "taken")
    assert response.status_code == 400
    assert "isn't an empty folder" in response.json()["message"]
    assert (tmp_path / "taken" / "keep.txt").read_text() == "mine"


def test_an_empty_target_folder_is_used_and_kept_on_failure(
    client: TestClient, tmp_path: Path, file_urls
) -> None:
    (tmp_path / "empty").mkdir()
    response = clone(client, f"file://{tmp_path}/nope.git", tmp_path, "empty")
    assert wait_for(client, response.json()["id"])["state"] == "failed"
    # Not the clone's own folder: emptied, never deleted.
    assert (tmp_path / "empty").is_dir()
    assert list((tmp_path / "empty").iterdir()) == []


def test_a_clone_inside_the_app_repo_is_refused(client: TestClient) -> None:
    from projects.browse import APP_ROOT

    inside = clone(client, "https://github.com/a/b.git", APP_ROOT / "backend", "b")
    assert inside.status_code == 400
    assert "Claude Wrapper's own folder" in inside.json()["message"]


def test_a_home_parent_is_fine_but_a_broad_result_needs_a_confirm(
    client: TestClient, bare: Path, tmp_path: Path, file_urls, monkeypatch
) -> None:
    home = Path(os.environ["HOME"]).resolve()
    into_home = clone(client, f"file://{bare}", home, "b")
    assert into_home.status_code == 200
    assert wait_for(client, into_home.json()["id"])["state"] == "succeeded"
    assert (home / "b" / "README.md").exists()

    # Cloning into the (empty) home folder itself is broad. The app's own
    # files live elsewhere here, so that home stays empty.
    other_home = tmp_path / "empty-home"
    other_home.mkdir()
    monkeypatch.setenv("HOME", str(other_home))
    monkeypatch.setattr(git_ops, "pending_path", lambda: tmp_path / "clones.json")
    monkeypatch.setattr("projects.store.store_path", lambda: tmp_path / "projects.json")
    broad = clone(client, f"file://{bare}", other_home.parent, other_home.name)
    assert broad.status_code == 409
    assert broad.json()["error_code"] == "project.needs_confirm"
    assert list(other_home.iterdir()) == []

    confirmed = clone(client, f"file://{bare}", other_home.parent, other_home.name, confirm_broad=True)
    assert confirmed.status_code == 200
    assert wait_for(client, confirmed.json()["id"])["state"] == "succeeded"


def test_two_clones_into_one_folder_are_refused(client: TestClient, tmp_path: Path, slow_ssh) -> None:
    first = clone(client, "ssh://git@example.invalid/a/b.git", tmp_path, "same")
    assert first.status_code == 200
    second = clone(client, "ssh://git@example.invalid/a/b.git", tmp_path, "same")
    assert second.status_code == 400
    assert "already being cloned into" in second.json()["message"]
    client.delete(f"/api/projects/clone/{first.json()['id']}")
    assert not (tmp_path / "same").exists()


def test_a_cancel_after_git_finished_never_switches_project(client: TestClient, bare: Path, tmp_path: Path, file_urls) -> None:
    response = clone(client, f"file://{bare}", tmp_path, "raced")
    job = git_ops.get_clone(response.json()["id"])
    assert job is not None and job.process is not None
    job.process.wait(timeout=30)
    cancelled = client.delete(f"/api/projects/clone/{job.id}").json()

    assert cancelled["state"] in ("succeeded", "cancelled")
    assert client.get("/api/projects/current").json()["project"] is None
    # Either the clone is whole, or its folder is gone: never half of it.
    target = tmp_path / "raced"
    assert (target / "README.md").exists() if cancelled["state"] == "succeeded" else not target.exists()


def test_a_failed_clean_up_still_ends_the_job(tmp_path: Path, file_urls, monkeypatch) -> None:
    def broken(*_args):
        raise OSError("disk on fire")

    monkeypatch.setattr(git_ops, "_remove_partial", broken)
    job = git_ops.start_clone(f"file://{tmp_path}/nope.git", tmp_path / "broken")
    assert job.done.wait(timeout=30)
    view = job.view()
    assert view.state == "failed"
    assert "disk on fire" in view.error


def test_unfinished_clones_are_cleaned_up_after_a_restart(client: TestClient, tmp_path: Path, slow_ssh) -> None:
    (tmp_path / "given").mkdir()
    made = clone(client, "ssh://git@example.invalid/a/b.git", tmp_path, "made").json()
    given = clone(client, "ssh://git@example.invalid/a/b.git", tmp_path, "given").json()
    listed = json.loads(git_ops.pending_path().read_text())
    assert {(e["target"], e["created"]) for e in listed} == {
        (str(tmp_path / "made"), True),
        (str(tmp_path / "given"), False),
    }
    # As if the backend died: the jobs are gone, partial files remain.
    for job_id in (made["id"], given["id"]):
        job = git_ops.get_clone(job_id)
        git_ops._kill(job.process)
        job.done.wait(timeout=30)
    (tmp_path / "made").mkdir(exist_ok=True)
    (tmp_path / "made" / "partial").write_text("x")
    (tmp_path / "given" / "partial").write_text("x")
    git_ops._write_pending([git_ops._Pending.model_validate(e) for e in listed])
    (tmp_path / "unrelated").mkdir()

    cleaned = git_ops.clean_up_after_restart()

    assert sorted(cleaned) == sorted([str(tmp_path / "made"), str(tmp_path / "given")])
    assert not (tmp_path / "made").exists()
    assert (tmp_path / "given").is_dir() and list((tmp_path / "given").iterdir()) == []
    assert (tmp_path / "unrelated").is_dir()
    assert json.loads(git_ops.pending_path().read_text()) == []


def test_cancel_stops_git_and_removes_the_folder(client: TestClient, tmp_path: Path, slow_ssh) -> None:
    response = clone(client, "ssh://git@example.invalid/a/b.git", tmp_path, "slow")
    job_id = response.json()["id"]
    assert response.json()["state"] == "running"

    cancelled = client.delete(f"/api/projects/clone/{job_id}").json()
    assert cancelled["state"] == "cancelled"
    assert cancelled["created_target"] is True
    assert not (tmp_path / "slow").exists()
    assert json.loads(git_ops.pending_path().read_text()) == []
    assert client.get("/api/projects/current").json()["project"] is None


def test_a_clone_over_its_time_limit_is_stopped(tmp_path: Path, slow_ssh) -> None:
    job = git_ops.start_clone("ssh://git@example.invalid/a/b.git", tmp_path / "slow", timeout=1)
    assert job.done.wait(timeout=20)
    view = job.view()
    assert view.state == "failed"
    assert view.error == git_ops.CLONE_TIMED_OUT
    assert not (tmp_path / "slow").exists()


def test_an_unknown_clone_is_404(client: TestClient) -> None:
    assert client.get("/api/projects/clone/nope").status_code == 404
    assert client.delete("/api/projects/clone/nope").status_code == 404


# --- Branch step -----------------------------------------------------------


def test_switching_branch_updates_the_header(client: TestClient, repo: Path) -> None:
    branches = client.get("/api/projects/branches").json()
    assert branches["current"] == "main"
    assert branches["dirty"] is False
    assert [(b["name"], b["current"]) for b in branches["local"]] == [("dev", False), ("main", True)]

    response = client.post("/api/projects/branch", json={"name": "dev"})
    assert response.status_code == 200
    assert response.json()["current"]["project"]["branch"] == "dev"
    assert git(repo, "branch", "--show-current") == "dev"


def test_switching_to_a_remote_branch_makes_a_tracking_branch(
    client: TestClient, bare: Path, tmp_path: Path
) -> None:
    root = tmp_path / "cloned"
    subprocess.run(["git", "clone", "-q", str(bare), str(root)], check=True)
    client.put("/api/projects/current", json={"path": str(root)})

    response = client.post("/api/projects/branch", json={"name": "origin/feature"})
    assert response.status_code == 200, response.json()
    assert response.json()["current"]["project"]["branch"] == "feature"
    assert git(root, "rev-parse", "--abbrev-ref", "feature@{upstream}") == "origin/feature"
    assert response.json()["branches"]["remote"] == []


def test_uncommitted_changes_refuse_switch_and_create(client: TestClient, repo: Path) -> None:
    (repo / "README.md").write_text("changed\n")
    assert client.get("/api/projects/branches").json()["dirty"] is True

    for body in ({"name": "dev"}, {"name": "feature/x", "create": True}):
        response = client.post("/api/projects/branch", json=body)
        assert response.status_code == 400
        assert response.json()["message"] == (
            "This folder has uncommitted changes. Commit or stash them in your terminal first."
        )
    assert git(repo, "branch", "--show-current") == "main"
    assert git(repo, "branch", "--list", "feature/x") == ""
    assert (repo / "README.md").read_text() == "changed\n"
    assert git(repo, "stash", "list") == ""


def test_untracked_files_dont_block_a_switch(client: TestClient, repo: Path) -> None:
    (repo / "notes.txt").write_text("mine")
    assert client.get("/api/projects/branches").json()["dirty"] is False
    assert client.post("/api/projects/branch", json={"name": "dev"}).status_code == 200
    assert (repo / "notes.txt").read_text() == "mine"


def test_staged_changes_block_a_switch(client: TestClient, repo: Path) -> None:
    (repo / "new.txt").write_text("x")
    git(repo, "add", "new.txt")
    assert client.post("/api/projects/branch", json={"name": "dev"}).json()["message"] == git_ops.DIRTY


def test_git_refusing_to_overwrite_an_untracked_file_says_why(client: TestClient, repo: Path) -> None:
    git(repo, "switch", "-q", "dev")
    (repo / "clash.txt").write_text("on dev")
    git(repo, "add", "clash.txt")
    git(repo, "commit", "-q", "-m", "clash")
    git(repo, "switch", "-q", "main")
    (repo / "clash.txt").write_text("mine, untracked")

    response = client.post("/api/projects/branch", json={"name": "dev"})
    assert response.status_code == 400
    assert "untracked working tree files would be overwritten" in response.json()["message"]
    assert (repo / "clash.txt").read_text() == "mine, untracked"
    assert git(repo, "branch", "--show-current") == "main"


def test_the_apps_own_saved_runs_dont_count_as_changes(client: TestClient, repo: Path) -> None:
    # Even when tracked, and in a subfolder project's own output.
    for folder in (repo / "claude-wrapper-output", repo / "pkg" / "claude-wrapper-output"):
        folder.mkdir(parents=True)
        (folder / "run.json").write_text("{}")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "runs")
    for folder in (repo / "claude-wrapper-output", repo / "pkg" / "claude-wrapper-output"):
        (folder / "run.json").write_text('{"changed": true}')
    assert client.get("/api/projects/branches").json()["dirty"] is False
    client.put("/api/projects/current", json={"path": str(repo / "pkg")})
    assert client.get("/api/projects/branches").json()["dirty"] is False


def test_creating_a_branch_from_the_current_one(client: TestClient, repo: Path) -> None:
    head = git(repo, "rev-parse", "HEAD")
    response = client.post("/api/projects/branch", json={"name": "feature/x", "create": True})
    assert response.status_code == 200
    assert response.json()["current"]["project"]["branch"] == "feature/x"
    assert git(repo, "rev-parse", "feature/x") == head


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("bad..name", "That isn't a valid branch name."),
        ("-x", "That isn't a valid branch name."),
        ("has space", "That isn't a valid branch name."),
        ("@{-1}", "That isn't a valid branch name."),
        ("dev", "A branch named dev already exists."),
    ],
)
def test_bad_or_existing_branch_names_are_refused(client: TestClient, repo: Path, name: str, message: str) -> None:
    response = client.post("/api/projects/branch", json={"name": name, "create": True})
    assert response.status_code == 400
    assert response.json()["message"] == message
    assert git(repo, "branch", "--show-current") == "main"


def test_an_unknown_branch_is_refused(client: TestClient, repo: Path) -> None:
    response = client.post("/api/projects/branch", json={"name": "nope"})
    assert response.status_code == 400
    assert response.json()["message"] == "There is no branch named nope."


def test_a_running_run_needs_a_confirm_before_a_switch(client: TestClient, repo: Path, fake_redis) -> None:
    fake_redis.hset(
        "run:r1",
        mapping={
            "intent": "x",
            "status": "executing",
            "created_at": "2026-12-20T00:00:00Z",
            "agents": json.dumps([]),
            "project_root": str(repo),
        },
    )
    for body in ({"name": "dev"}, {"name": "new-one", "create": True}):
        response = client.post("/api/projects/branch", json=body)
        assert response.status_code == 409
        assert response.json()["error_code"] == "project.run_executing"
        assert "Agents that haven't started yet will read files from the new branch" in response.json()["message"]
    assert git(repo, "branch", "--show-current") == "main"

    confirmed = client.post("/api/projects/branch", json={"name": "dev", "confirm_running": True})
    assert confirmed.status_code == 200
    assert git(repo, "branch", "--show-current") == "dev"


def _run(fake_redis, run_id: str, root: Path, status: str | None = "executing") -> None:
    fields = {"intent": "x", "agents": "[]", "project_root": str(root)}
    if status is not None:
        fields["status"] = status
    fake_redis.hset(f"run:{run_id}", mapping=fields)


def test_a_run_in_a_subfolder_counts_for_the_repo_and_the_reverse(
    client: TestClient, repo: Path, fake_redis
) -> None:
    sub = repo / "pkg"
    sub.mkdir()
    _run(fake_redis, "r1", sub)
    assert client.post("/api/projects/branch", json={"name": "dev"}).status_code == 409

    fake_redis.delete("run:r1")
    _run(fake_redis, "r2", repo)
    client.put("/api/projects/current", json={"path": str(sub)})
    assert client.post("/api/projects/branch", json={"name": "dev"}).status_code == 409


def test_a_run_in_a_nested_repo_doesnt_count(client: TestClient, repo: Path, fake_redis) -> None:
    nested = make_repo(repo / "vendor" / "lib")
    _run(fake_redis, "r1", nested)
    assert client.post("/api/projects/branch", json={"name": "dev"}).status_code == 200


def test_a_run_of_unknown_status_counts_as_running(client: TestClient, repo: Path, fake_redis) -> None:
    _run(fake_redis, "r1", repo, status=None)
    response = client.post("/api/projects/branch", json={"name": "feature/x", "create": True})
    assert response.status_code == 409
    assert response.json()["message"].endswith("Create the branch anyway?")


def test_without_redis_a_branch_change_needs_a_confirm(client: TestClient, repo: Path, fake_redis) -> None:
    fake_redis.down = True
    response = client.post("/api/projects/branch", json={"name": "dev"})
    assert response.status_code == 409
    assert response.json() == {
        "error_code": "project.run_unknown",
        "message": "Can't check for running runs. Switch anyway?",
        "node_id": None,
    }
    assert client.post("/api/projects/branch", json={"name": "dev", "confirm_running": True}).status_code == 200


def test_init_with_a_running_run_needs_a_confirm(client: TestClient, tmp_path: Path, fake_redis) -> None:
    folder = tmp_path / "plain"
    folder.mkdir()
    client.put("/api/projects/current", json={"path": str(folder)})
    _run(fake_redis, "r1", folder)
    assert client.post("/api/projects/init").json()["error_code"] == "project.run_executing"
    assert not (folder / ".git").exists()
    assert client.post("/api/projects/init", json={"confirm_running": True}).status_code == 200


@pytest.mark.parametrize("endpoint", ["branch", "init"])
def test_locked_projects_refuse_branch_and_init(client: TestClient, repo: Path, monkeypatch, endpoint: str) -> None:
    (repo / ".claude").mkdir()
    monkeypatch.setenv("CLAUDE_WRAPPER_CLAUDE_DIR", str(repo / ".claude"))
    body = {"name": "dev"} if endpoint == "branch" else {}
    response = client.post(f"/api/projects/{endpoint}", json=body)
    assert response.status_code == 409
    assert response.json()["error_code"] == "project.locked"
    assert git(repo, "branch", "--show-current") == "main"


def test_creating_a_branch_in_a_repo_with_no_commits(client: TestClient, tmp_path: Path) -> None:
    client.post("/api/projects/create", json={"parent": str(tmp_path), "name": "fresh", "init": True})
    response = client.post("/api/projects/branch", json={"name": "first-work", "create": True})
    assert response.status_code == 200, response.json()
    assert response.json()["current"]["project"]["branch"] == "first-work"


def test_an_unborn_branch_shows_in_the_header_and_runs_record_no_commit(tmp_path: Path) -> None:
    from engine.git_state import current_branch, git_state

    folder = tmp_path / "fresh"
    folder.mkdir()
    git(folder, "init", "-q", "-b", "trunk")
    assert current_branch(folder) == "trunk"
    assert git_state(folder) == (None, None)
    assert current_branch(tmp_path) is None


def test_a_finished_run_needs_no_confirm(client: TestClient, repo: Path, fake_redis) -> None:
    fake_redis.hset(
        "run:r1",
        mapping={"intent": "x", "status": "completed", "agents": "[]", "project_root": str(repo)},
    )
    assert client.post("/api/projects/branch", json={"name": "dev"}).status_code == 200


def test_a_detached_head_can_switch_when_clean(client: TestClient, repo: Path) -> None:
    git(repo, "checkout", "-q", "--detach")
    branches = client.get("/api/projects/branches").json()
    assert branches["detached"] is True
    assert branches["current"] is None
    assert client.get("/api/projects/current").json()["project"]["branch"] == "HEAD"

    assert client.post("/api/projects/branch", json={"name": "dev"}).status_code == 200
    assert git(repo, "branch", "--show-current") == "dev"


# --- Create a repo ---------------------------------------------------------


def test_a_new_folder_with_init_is_a_repo_with_no_commits(client: TestClient, tmp_path: Path) -> None:
    response = client.post("/api/projects/create", json={"parent": str(tmp_path), "name": "fresh", "init": True})
    assert response.status_code == 200
    body = response.json()
    target = tmp_path / "fresh"
    assert body["git_error"] is None
    assert body["notice"] is None
    assert body["git_available"] is True
    assert body["project"]["repo_root"] == str(target)
    assert (target / ".git").is_dir()
    no_head = subprocess.run(["git", "-C", str(target), "rev-parse", "--verify", "-q", "HEAD"], capture_output=True)
    assert no_head.returncode != 0
    # The header shows the branch-to-be, so the branch step can be opened.
    assert body["project"]["branch"]
    assert client.get("/api/projects/branches").json()["local"][0]["current"] is True


def test_a_new_folder_without_init_is_not_a_repo(client: TestClient, tmp_path: Path) -> None:
    body = client.post("/api/projects/create", json={"parent": str(tmp_path), "name": "plain"}).json()
    assert body["project"]["repo_root"] is None
    assert not (tmp_path / "plain" / ".git").exists()


def test_init_without_git_keeps_the_folder_and_says_so(client: TestClient, tmp_path: Path, monkeypatch) -> None:
    empty = tmp_path / "no-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    body = client.post("/api/projects/create", json={"parent": str(tmp_path), "name": "kept", "init": True}).json()
    assert (tmp_path / "kept").is_dir()
    assert body["project"]["path"] == str(tmp_path / "kept")
    assert "Git isn't available" in body["git_error"]
    assert body["git_available"] is False


def test_an_existing_folder_can_be_made_a_repo(client: TestClient, tmp_path: Path) -> None:
    folder = tmp_path / "plain"
    folder.mkdir()
    client.put("/api/projects/current", json={"path": str(folder)})

    response = client.post("/api/projects/init")
    assert response.status_code == 200
    assert response.json()["project"]["repo_root"] == str(folder)
    assert (folder / ".git").is_dir()


def test_a_folder_inside_a_repo_shows_its_repo_and_gets_no_init(client: TestClient, tmp_path: Path) -> None:
    root = make_repo(tmp_path / "outer")
    sub = root / "packages" / "app"
    sub.mkdir(parents=True)
    body = client.put("/api/projects/current", json={"path": str(sub)}).json()
    assert body["project"]["repo_root"] == str(root)

    response = client.post("/api/projects/init")
    assert response.status_code == 400
    assert response.json()["message"] == f"This folder is already in the git repo at {root}."
    assert not (sub / ".git").exists()
    # A new folder inside a repo isn't made a repo either.
    created = client.post("/api/projects/create", json={"parent": str(sub), "name": "child", "init": True}).json()
    assert created["project"]["repo_root"] == str(root)
    assert created["notice"] == f"No new repo: this folder is already in the git repo at {root}."
    assert not (sub / "child" / ".git").exists()


def test_git_not_installed_is_a_clear_message(client: TestClient, repo: Path, monkeypatch) -> None:
    empty = repo.parent / "no-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    for response in (
        client.get("/api/projects/branches"),
        client.post("/api/projects/branch", json={"name": "dev"}),
        client.post("/api/projects/init"),
    ):
        assert response.status_code == 400
        assert response.json() == {
            "error_code": "project.git_unavailable",
            "message": "Git isn't available. Install git, then try again.",
            "node_id": None,
        }
    clone_response = clone(client, "https://github.com/a/b.git", repo.parent, "b")
    assert clone_response.json()["message"] == "Git isn't available. Install git, then try again."
