"""Story 1.5a: choosing the project -- `/api/projects/*`, the remembered
choice, and every feature reading the chosen project. HOME is a temp folder
per test (conftest), so `~/.claude-wrapper/projects.json` starts empty."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from projects import store
from projects.browse import APP_ROOT, MAX_ENTRIES


@pytest.fixture(autouse=True)
def _no_env_override(monkeypatch) -> None:
    monkeypatch.delenv("CLAUDE_WRAPPER_CLAUDE_DIR", raising=False)


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    path = tmp_path / "my-project"
    path.mkdir()
    return path


def _choose(client: TestClient, path: Path | str, **extra):
    return client.put("/api/projects/current", json={"path": str(path), **extra})


def test_first_launch_has_no_project(client: TestClient) -> None:
    body = client.get("/api/projects/current").json()
    assert body["project"] is None
    assert body["locked"] is False
    assert body["problem"] is None
    assert client.get("/api/runs").json()["error_code"] == "project.not_chosen"


def test_opening_a_folder_makes_it_current_and_recent(client: TestClient, folder: Path) -> None:
    response = _choose(client, folder)

    assert response.status_code == 200
    assert response.json()["project"] == {"path": str(folder), "name": "my-project", "branch": None, "repo_root": None}
    assert client.get("/api/projects/current").json()["project"]["path"] == str(folder)
    (recent,) = client.get("/api/projects/recent").json()["projects"]
    assert (recent["path"], recent["missing"]) == (str(folder), False)
    # Every feature now works on it.
    assert client.get("/api/settings/current").status_code == 200


def test_the_choice_survives_a_restart(client: TestClient, folder: Path) -> None:
    _choose(client, folder)
    saved = json.loads(store.store_path().read_text())
    assert saved["current"] == str(folder)
    assert store.store_path() == Path(os.environ["HOME"]) / ".claude-wrapper" / "projects.json"

    # A new app instance reads only the file.
    assert TestClient(client.app).get("/api/projects/current").json()["project"]["path"] == str(folder)


def test_a_damaged_store_means_nothing_is_remembered(client: TestClient) -> None:
    store.store_path().parent.mkdir(parents=True)
    store.store_path().write_text("{not json")
    assert client.get("/api/projects/current").json()["project"] is None


@pytest.mark.parametrize(
    ("path", "message"),
    [
        ("/nope/definitely/not/here", "That folder doesn't exist."),
        ("relative/path", "Enter a full path, starting with /."),
        ("", "Enter a folder path."),
    ],
)
def test_bad_paths_are_refused(client: TestClient, path: str, message: str) -> None:
    response = _choose(client, path)
    assert response.status_code == 400
    assert response.json() == {"error_code": "project.invalid_folder", "message": message, "node_id": None}
    assert client.get("/api/projects/current").json()["project"] is None


def test_a_file_is_refused(client: TestClient, tmp_path: Path) -> None:
    file = tmp_path / "notes.txt"
    file.write_text("x")
    assert _choose(client, file).json()["message"] == "That is a file, not a folder."


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read anything")
def test_an_unreadable_folder_is_refused(client: TestClient, tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir(mode=0)
    try:
        assert _choose(client, locked).json()["message"] == "That folder can't be read."
    finally:
        locked.chmod(0o755)


@pytest.mark.parametrize("inside", ["", "backend"])
def test_the_apps_own_repo_is_refused(client: TestClient, inside: str) -> None:
    response = _choose(client, APP_ROOT / inside)
    assert response.status_code == 400
    assert "Claude Wrapper's own folder" in response.json()["message"]


@pytest.mark.parametrize("which", ["home", "root", "above-home"])
def test_a_broad_folder_needs_a_confirm(client: TestClient, which: str) -> None:
    home = Path(os.environ["HOME"]).resolve()
    path = {"home": home, "root": Path("/"), "above-home": home.parent}[which]

    response = _choose(client, path)
    assert response.status_code == 409
    assert response.json()["error_code"] == "project.needs_confirm"
    assert "Pre-Flight still asks for each one" in response.json()["message"]
    assert client.get("/api/projects/current").json()["project"] is None

    confirmed = _choose(client, path, confirm_broad=True)
    assert confirmed.status_code == 200
    assert confirmed.json()["project"]["path"] == str(path)


def test_a_new_folder_is_created_empty_and_opened(client: TestClient, tmp_path: Path) -> None:
    response = client.post("/api/projects/create", json={"parent": str(tmp_path), "name": "my-app"})

    assert response.status_code == 200
    assert response.json()["project"]["path"] == str(tmp_path / "my-app")
    assert list((tmp_path / "my-app").iterdir()) == []


def test_a_new_folder_that_exists_is_refused(client: TestClient, tmp_path: Path) -> None:
    (tmp_path / "my-app").mkdir()
    (tmp_path / "my-app" / "keep.txt").write_text("mine")

    response = client.post("/api/projects/create", json={"parent": str(tmp_path), "name": "my-app"})

    assert response.status_code == 400
    assert response.json()["message"] == "A folder named my-app already exists there."
    assert (tmp_path / "my-app" / "keep.txt").read_text() == "mine"
    assert client.get("/api/projects/current").json()["project"] is None


@pytest.mark.parametrize("name", ["", "  ", "..", "a/b"])
def test_bad_new_folder_names_are_refused(client: TestClient, tmp_path: Path, name: str) -> None:
    response = client.post("/api/projects/create", json={"parent": str(tmp_path), "name": name})
    assert response.status_code == 400
    assert sorted(p.name for p in tmp_path.iterdir()) == []


def test_recent_projects_are_newest_first_and_capped(client: TestClient, tmp_path: Path) -> None:
    folders = []
    for i in range(12):
        folders.append(tmp_path / f"p{i}")
        folders[-1].mkdir()
        _choose(client, folders[-1])
    _choose(client, folders[3])

    recent = [p["path"] for p in client.get("/api/projects/recent").json()["projects"]]
    assert len(recent) == 10
    assert recent[0] == str(folders[3])
    assert recent[1:4] == [str(folders[11]), str(folders[10]), str(folders[9])]
    assert recent.count(str(folders[3])) == 1


def test_a_recent_project_whose_folder_is_gone_is_missing(client: TestClient, tmp_path: Path) -> None:
    gone, kept = tmp_path / "gone", tmp_path / "kept"
    gone.mkdir()
    kept.mkdir()
    _choose(client, gone)
    _choose(client, kept)
    gone.rmdir()

    recent = {p["name"]: p["missing"] for p in client.get("/api/projects/recent").json()["projects"]}
    assert recent == {"kept": False, "gone": True}
    assert _choose(client, tmp_path / "gone").json()["message"] == "That folder doesn't exist."


def test_a_current_project_whose_folder_is_gone_asks_again(client: TestClient, folder: Path) -> None:
    _choose(client, folder)
    folder.rmdir()

    body = client.get("/api/projects/current").json()
    assert body["project"] is None
    assert "doesn't exist" in body["problem"]
    response = client.get("/api/settings/current")
    assert response.status_code == 409
    assert response.json()["error_code"] == "project.not_chosen"


def test_the_header_shows_the_git_branch(client: TestClient, folder: Path) -> None:
    import subprocess

    git = ["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q", "-b", "feature-x"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "first"], check=True)

    assert _choose(client, folder).json()["project"]["branch"] == "feature-x"


def test_browse_lists_folders_only(client: TestClient, tmp_path: Path) -> None:
    (tmp_path / "b-folder").mkdir()
    (tmp_path / "A-folder").mkdir()
    (tmp_path / ".hidden").mkdir()
    (tmp_path / "file.txt").write_text("x")

    body = client.get("/api/projects/browse", params={"path": str(tmp_path)}).json()
    assert body["path"] == str(tmp_path)
    assert body["parent"] == str(tmp_path.parent)
    assert [e["name"] for e in body["entries"]] == ["A-folder", "b-folder"]
    assert body["truncated"] is False

    hidden = client.get("/api/projects/browse", params={"path": str(tmp_path), "show_hidden": True}).json()
    assert [e["name"] for e in hidden["entries"]] == [".hidden", "A-folder", "b-folder"]


def test_browse_starts_at_home(client: TestClient) -> None:
    assert client.get("/api/projects/browse").json()["path"] == str(Path(os.environ["HOME"]).resolve())


def test_browse_shows_at_most_500_folders(client: TestClient, tmp_path: Path) -> None:
    for i in range(MAX_ENTRIES + 5):
        (tmp_path / f"d{i:04}").mkdir()

    body = client.get("/api/projects/browse", params={"path": str(tmp_path)}).json()
    assert len(body["entries"]) == MAX_ENTRIES
    assert body["truncated"] is True


def test_browse_refuses_a_missing_folder(client: TestClient) -> None:
    response = client.get("/api/projects/browse", params={"path": "/nope/not/here"})
    assert response.status_code == 400
    assert response.json()["message"] == "That folder doesn't exist."


def test_settings_and_permissions_use_the_chosen_project(client: TestClient, tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    for root in (a, b):
        (root / ".claude").mkdir(parents=True)
    _choose(client, a)
    client.post("/api/permission-grants", json={"kind": "file", "target": "src/a.py", "scope": "local"})
    _choose(client, b)

    assert client.get("/api/permission-grants").json()["grants"] == []
    assert "src/a.py" in (a / ".claude" / "settings.local.json").read_text()
    assert not (b / ".claude" / "settings.local.json").exists()


# --- review follow-ups --------------------------------------------------------


def test_a_new_folder_inside_the_app_repo_is_refused(client: TestClient) -> None:
    name = "never-created-by-tests"
    response = client.post("/api/projects/create", json={"parent": str(APP_ROOT / "backend"), "name": name})

    assert response.status_code == 400
    assert "Claude Wrapper's own folder" in response.json()["message"]
    assert not (APP_ROOT / "backend" / name).exists()


@pytest.mark.parametrize("name", [".git", "-rf", "a\tb", "a\x7fb"])
def test_more_names_are_refused(client: TestClient, tmp_path: Path, name: str) -> None:
    response = client.post("/api/projects/create", json={"parent": str(tmp_path), "name": name})
    assert response.json()["message"] == "That name can't be used for a folder."
    assert list(tmp_path.iterdir()) == []


def test_a_folder_holding_the_app_needs_a_confirm(client: TestClient) -> None:
    response = _choose(client, APP_ROOT.parent)

    assert response.status_code == 409
    assert response.json()["error_code"] == "project.needs_confirm"
    assert response.json()["message"].startswith("It contains Claude Wrapper itself")
    assert client.get("/api/projects/current").json()["project"] is None


@pytest.mark.parametrize("which", ["app-repo", "missing"])
def test_an_unusable_env_override_is_refused(client: TestClient, monkeypatch, tmp_path: Path, which: str) -> None:
    claude_dir = {"app-repo": APP_ROOT / ".claude", "missing": tmp_path / "gone" / ".claude"}[which]
    monkeypatch.setenv("CLAUDE_WRAPPER_CLAUDE_DIR", str(claude_dir))

    current = client.get("/api/projects/current").json()
    assert current["project"] is None
    assert current["locked"] is True
    assert "CLAUDE_WRAPPER_CLAUDE_DIR" in current["problem"]
    response = client.get("/api/settings/current")
    assert response.status_code == 409
    assert response.json()["error_code"] == "project.not_chosen"
    assert _choose(client, tmp_path).json()["error_code"] == "project.locked"


def test_a_damaged_store_is_moved_aside(client: TestClient, folder: Path) -> None:
    store.store_path().parent.mkdir(parents=True)
    store.store_path().write_text("{not json")

    assert client.get("/api/projects/current").json()["project"] is None
    assert store.store_path().with_name("projects.json.bad").read_text() == "{not json"
    assert _choose(client, folder).status_code == 200
    assert json.loads(store.store_path().read_text())["current"] == str(folder)


def test_a_store_write_failure_is_reported(client: TestClient, folder: Path, tmp_path: Path, monkeypatch) -> None:
    def fail(data) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(store, "_save", fail)

    response = _choose(client, folder)
    assert response.status_code == 500
    assert response.json() == {
        "error_code": "project.save_failed",
        "message": "The choice could not be saved: No space left on device.",
        "node_id": None,
    }
    # A folder made for a choice that couldn't be saved is removed again.
    response = client.post("/api/projects/create", json={"parent": str(tmp_path), "name": "new-app"})
    assert response.status_code == 500
    assert not (tmp_path / "new-app").exists()


def test_a_detached_head_is_labelled_head(client: TestClient, folder: Path) -> None:
    import subprocess

    git = ["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "first"], check=True)
    subprocess.run([*git, "checkout", "-q", "--detach"], check=True)

    assert _choose(client, folder).json()["project"]["branch"] == "HEAD"


def test_browse_without_a_readable_home_says_so(client: TestClient, monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "no-such-home"))
    response = client.get("/api/projects/browse")
    assert response.status_code == 400
    assert response.json()["message"] == "Your home folder can't be read. Enter a folder path instead."
