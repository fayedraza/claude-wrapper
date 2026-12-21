"""`gateway.main`'s project resolution (Story 1.5a).

The project is the one chosen in the app, resolved per request; there is no
fallback to this app's own repo. `CLAUDE_WRAPPER_CLAUDE_DIR` still sets it,
for a live server (e.g. an E2E run) where `dependency_overrides` can't
reach. pytest's `HOME` is a temp folder (conftest), so nothing is
remembered at the start of each test.
"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from gateway.main import get_claude_dir


@pytest.fixture(autouse=True)
def _no_env_override(monkeypatch) -> None:
    monkeypatch.delenv("CLAUDE_WRAPPER_CLAUDE_DIR", raising=False)


@pytest.mark.parametrize(
    ("method", "url", "body"),
    [
        ("get", "/api/settings/current", None),
        ("get", "/api/permission-grants", None),
        ("get", "/api/runs", None),
        ("post", "/api/meta-planner/decompose", {"intent": "do it"}),
        ("post", "/api/settings/propose", {"request": "add a rule"}),
    ],
)
def test_no_project_chosen_is_409(client: TestClient, method: str, url: str, body) -> None:
    response = getattr(client, method)(url, **({"json": body} if body is not None else {}))
    assert response.status_code == 409
    assert response.json()["error_code"] == "project.not_chosen"


def test_no_fallback_to_the_app_repo() -> None:
    from gateway.main import ProjectNotChosenError

    with pytest.raises(ProjectNotChosenError):
        get_claude_dir()


def test_env_override_is_the_project(client: TestClient, monkeypatch, tmp_path: Path) -> None:
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    monkeypatch.setenv("CLAUDE_WRAPPER_CLAUDE_DIR", str(claude_dir))
    assert get_claude_dir() == claude_dir
    assert client.get("/api/settings/current").status_code == 200
    current = client.get("/api/projects/current").json()
    assert current["locked"] is True
    assert current["project"]["path"] == str(tmp_path)


def test_env_override_disables_the_chooser(client: TestClient, monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CLAUDE_WRAPPER_CLAUDE_DIR", str(tmp_path / ".claude"))
    other = tmp_path / "other"
    other.mkdir()
    response = client.put("/api/projects/current", json={"path": str(other)})
    assert response.status_code == 409
    assert response.json()["error_code"] == "project.locked"
    response = client.post("/api/projects/create", json={"parent": str(tmp_path), "name": "x"})
    assert response.json()["error_code"] == "project.locked"
    assert not (tmp_path / "x").exists()
