"""Story 3.11: save runs as files, and open them anywhere."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

from brain.meta_planner.decompose import _read_project_context
from engine import saved_runs
from engine.errors import RunNotSaveableError, SaveFailedError
from engine.mirror import Mirror
from engine.runs import get_run, list_all_runs
from engine.saved_runs import import_if_missing, list_saved, preview_save, save_run
from engine.secret_scan import SecretScanner
from gateway.main import (
    app,
    get_agent_client,
    get_checkpointer,
    get_claude_dir,
    get_redis,
    get_run_launcher,
)
from tests.conftest import FakeRedis

from .conftest import agent, agent_client_factory, agent_id_of, blueprint, node

A, B, C = "a" * 32, "b" * 32, "c" * 32


def _provision(
    redis_client, project_root: Path, run_id: str = A, *, intent: str = "Add dark mode!", result: str = "Use a variable."
) -> None:
    """worker-a completed; worker-b failed and needs it."""
    (project_root / "a.py").write_text("one", encoding="utf-8")
    plan = blueprint(
        [
            agent("worker-a", parent_id=None, nodes=[node("f", source="codebase_file", source_ref="a.py")]),
            agent("worker-b", depends_on=["worker-a"]),
        ]
    ).model_copy(update={"intent": intent})
    plan.agents[0].task_type = "build"
    mirror = Mirror(redis_client)
    mirror.provision_run(run_id, "p", plan, "claude-x", "/Users/me/.claude/settings.json", plan=plan, git=("f" * 40, True), project_root=str(project_root.resolve()))
    mirror.write_run(run_id, created_at="2026-12-15T12:00:00Z")
    from engine.agent_call import fingerprint

    mirror.write_node(
        run_id, "worker-a", status="completed", result=result, input_tokens=900, output_tokens=100,
        file_fingerprints=json.dumps({"a.py": fingerprint(project_root, "a.py")}),
        started_at="2026-12-15T12:00:00Z", finished_at="2026-12-15T12:01:00Z",
    )
    mirror.write_node(run_id, "worker-b", status="failed", error="It broke | badly")
    mirror.write_run(run_id, status="failed", finished_at="2026-12-15T12:02:00Z")


@pytest.fixture
def out(project_root) -> Path:
    return project_root / "claude-wrapper-output"


@pytest.fixture
def api(claude_dir, fake_agent_client):
    app.dependency_overrides[get_claude_dir] = lambda: claude_dir
    app.dependency_overrides[get_checkpointer] = lambda: InMemorySaver()
    app.dependency_overrides[get_run_launcher] = lambda: lambda task: task()
    app.dependency_overrides[get_agent_client] = lambda: agent_client_factory(fake_agent_client)
    try:
        yield TestClient(app)
    finally:
        for dep in (get_claude_dir, get_checkpointer, get_run_launcher, get_agent_client):
            app.dependency_overrides.pop(dep, None)


def _tree(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


# --- writing ----------------------------------------------------------------


def test_save_writes_readable_files(fake_redis, project_root, out) -> None:
    _provision(fake_redis, project_root)

    preview = preview_save(fake_redis, A, project_root)
    assert not out.exists()
    folder = save_run(fake_redis, A, project_root)

    name = "runs/2026-12-15-add-dark-mode"
    assert folder == preview.folder == f"claude-wrapper-output/{name}"
    assert preview.updating is False
    assert _tree(out) == ["index.md", *(f"{name}/{f}" for f in ("agents/worker-a.md", "agents/worker-b.md", "run.json", "run.md"))]
    assert {f.path: f.bytes for f in preview.files} == {
        f: (out / name / f).stat().st_size for f in ("run.md", "agents/worker-a.md", "agents/worker-b.md", "run.json")
    }
    summary = (out / name / "run.md").read_text()
    assert "# Add dark mode!" in summary
    assert "failed, 1 of 2 agents completed" in summary
    assert "`ffffffffffff`, with uncommitted changes" in summary
    assert "| [worker-a](agents/worker-a.md) | build | completed | worker-a work | 1,000 |" in summary
    first, second = ((out / name / "agents" / f"worker-{x}.md").read_text() for x in "ab")
    assert "## Result\n\nUse a variable." in first
    assert "**Files it could read:** a.py" in first
    assert "## Why it stopped\n\nIt broke \\| badly" in second
    assert "[worker-a](worker-a.md)" in second
    assert "[Add dark mode!](<runs/2026-12-15-add-dark-mode/run.md>)" in (out / "index.md").read_text()
    # Where the model was configured can name the user's home folder.
    assert "/Users/me" not in "".join(p.read_text() for p in out.rglob("*") if p.is_file())


def test_saving_again_updates_and_keeps_the_users_own_files(fake_redis, project_root, out) -> None:
    _provision(fake_redis, project_root)
    save_run(fake_redis, A, project_root)
    folder = out / "runs/2026-12-15-add-dark-mode"
    (folder / "my-notes.md").write_text("mine")
    Mirror(fake_redis).write_node(A, "worker-a", result="Changed.")

    assert preview_save(fake_redis, A, project_root).updating is True
    save_run(fake_redis, A, project_root)

    assert "Changed." in (folder / "agents/worker-a.md").read_text()
    assert (folder / "my-notes.md").read_text() == "mine"
    assert len(list((out / "runs").iterdir())) == 1


def test_a_renamed_folder_is_still_the_same_run(fake_redis, project_root, out) -> None:
    _provision(fake_redis, project_root)
    save_run(fake_redis, A, project_root)
    (out / "runs/2026-12-15-add-dark-mode").rename(out / "runs/the good one")

    assert save_run(fake_redis, A, project_root) == "claude-wrapper-output/runs/the good one"
    assert "(<runs/the good one/run.md>)" in (out / "index.md").read_text()


def test_runs_with_the_same_date_and_task_get_their_own_folders(fake_redis, project_root, out) -> None:
    for run_id in (A, B, C):
        _provision(fake_redis, project_root, run_id)

    folders = [save_run(fake_redis, r, project_root).rsplit("/", 1)[1] for r in (A, B, C)]

    assert folders == ["2026-12-15-add-dark-mode", "2026-12-15-add-dark-mode-2", "2026-12-15-add-dark-mode-3"]
    assert (out / "index.md").read_text().count("run.md") == 3


def test_an_active_run_cannot_be_saved(api, fake_redis, project_root, out) -> None:
    _provision(fake_redis, project_root)
    Mirror(fake_redis).write_run(A, status="executing")

    with pytest.raises(RunNotSaveableError):
        save_run(fake_redis, A, project_root)
    for response in (api.get(f"/api/runs/{A}/save"), api.post(f"/api/runs/{A}/save", json={})):
        assert (response.status_code, response.json()["error_code"]) == (409, "runs.not_saveable")
    assert not out.exists()


def test_running_out_of_space_keeps_the_old_copy(api, fake_redis, project_root, out, monkeypatch) -> None:
    _provision(fake_redis, project_root)
    save_run(fake_redis, A, project_root)
    before = {p: p.read_text() for p in out.rglob("*") if p.is_file()}
    Mirror(fake_redis).write_node(A, "worker-a", result="Changed.")
    calls: list[int] = []

    def full(fd: int) -> None:
        calls.append(fd)
        if len(calls) == 3:
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(saved_runs.os, "fsync", full)
    response = api.post(f"/api/runs/{A}/save", json={})

    assert (response.status_code, response.json()["error_code"]) == (500, "runs.save_failed")
    assert "No space left on device" in response.json()["message"]
    assert {p: p.read_text() for p in out.rglob("*") if p.is_file()} == before


def test_a_failed_first_save_leaves_nothing_behind(fake_redis, project_root, out, monkeypatch) -> None:
    _provision(fake_redis, project_root)

    def full(_fd: int) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(saved_runs.os, "fsync", full)
        with pytest.raises(SaveFailedError, match="No space left"):
            save_run(fake_redis, A, project_root)

    assert list((out / "runs").iterdir()) == []
    assert save_run(fake_redis, A, project_root).endswith("2026-12-15-add-dark-mode")


def test_a_folder_that_is_not_writable(fake_redis, project_root, out) -> None:
    _provision(fake_redis, project_root)
    out.mkdir()
    out.chmod(0o500)
    try:
        with pytest.raises(SaveFailedError, match="Permission denied"):
            save_run(fake_redis, A, project_root)
    finally:
        out.chmod(0o700)


def test_files_of_agents_no_longer_in_the_run_are_removed(fake_redis, project_root, out) -> None:
    _provision(fake_redis, project_root)
    save_run(fake_redis, A, project_root)

    def add_agent(data) -> None:
        data["agents"].append({**data["agents"][0], "agent_id": "old-one"})
        data["plan"]["agents"].append({**data["plan"]["agents"][0], "node_id": "old-one"})

    _tamper(out, add_agent)
    extra = out / "runs/2026-12-15-add-dark-mode/agents/old-one.md"
    extra.write_text("x")

    save_run(fake_redis, A, project_root)

    assert not extra.exists()


@pytest.mark.parametrize("link", ["claude-wrapper-output", "claude-wrapper-output/runs", "agents"])
def test_links_are_never_followed_when_writing(fake_redis, project_root, out, tmp_path, link) -> None:
    _provision(fake_redis, project_root)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    if link == "agents":
        save_run(fake_redis, A, project_root)
        path = out / "runs/2026-12-15-add-dark-mode/agents"
        shutil.rmtree(path)
    else:
        path = project_root / link
        path.parent.mkdir(exist_ok=True)
    path.symlink_to(elsewhere)

    with pytest.raises(SaveFailedError, match="link"):
        save_run(fake_redis, A, project_root)
    assert list(elsewhere.iterdir()) == []


# --- secrets ----------------------------------------------------------------

LETTERS = "abcdefghijklmnopqrstuvwxyz"
# Made up, and assembled here so that no file in the repository contains
# something a secret scanner, ours or GitHub's, would take for a real key.
SECRETS = {
    "Anthropic key": "-".join(["sk", "ant", "api03", LETTERS]),
    "AWS key": "AKIA" + LETTERS[:16].upper(),
    "GitHub token": "_".join(["ghp", LETTERS + "0123456789"]),
    "Stripe key": "_".join(["sk", "live", LETTERS]),
    "private key": "\n".join(f"-----{edge} RSA PRIVATE KEY-----" for edge in ("BEGIN", "END")),
}
PASSWORDS = [
    ("password", "postgres://app:hunter22@db/x"),
    ("password", "postgres://app:hunt$er22@db/x"),
    ("password", "redis://:s3cretpw99@host"),
    ("password or key", 'DB_PASSWORD = "c0rrecthorse9"'),
    ("password or key", "DB_PASSWORD=p4$sw0rd9!"),
    ("password or key", "DB_PASSWORD=Tr0ub4dor(3)"),
    ("password or key", "password: 'mySecret123!'"),
    ("password or key", "password='abc12345,def67890xyz'"),
]


@pytest.mark.parametrize(("kind", "text"), [*SECRETS.items(), *PASSWORDS])
def test_secrets_are_found_and_hidden(kind, text) -> None:
    scanner = SecretScanner()

    hidden = scanner.text(f"before {text} after", "x")
    scanner.text(text, "x")

    assert [f.kind for f in scanner.findings] == [kind]
    assert scanner.findings[0].starts_with not in ("", text)
    assert hidden.startswith("before ") and hidden.endswith(" after")
    assert f"[hidden: looks like a {kind}]" in hidden
    assert "def67890xyz" not in hidden
    again = SecretScanner()
    assert again.text(hidden) == hidden and again.findings == []


@pytest.mark.parametrize(
    "text",
    [
        "password: string", "token = os.environ['API_TOKEN1']", "API_KEY=${API_KEY_V2}", "api_key: your-key-123456",
        "secret = get_secret(name1)", "token: process.env.API_TOKEN_2", "postgres://user:password@localhost/x", "max_tokens: 64000", "the token limit", "https://example.com:8080/a@b",
        "redis://user:${PASSWORD}@host", "postgresql://shop:shop@localhost:5432/shop",
    ],
)
def test_ordinary_text_is_left_alone(text) -> None:
    scanner = SecretScanner()
    assert scanner.text(text) == text
    assert scanner.findings == []


@pytest.mark.parametrize(
    "text",
    ["token-" * 20_000, "token-usage-" * 10_000, "eyJ" + "a-" * 50_000, "eyJhbGciOiJI-" * 8_000, "://a:" * 20_000,
     "-----BEGIN PRIVATE KEY-----" * 4_000, "password=" * 12_000, "a-B_9" * 25_000],
)
def test_the_scan_stays_fast_on_awkward_text(text) -> None:
    started = time.perf_counter()
    SecretScanner().text(text)
    assert time.perf_counter() - started < 1


def test_a_secret_only_in_the_plan_is_listed_under_its_agent(fake_redis, project_root) -> None:
    used, unused = (SECRETS["Anthropic key"] + end for end in ("1", "2"))
    _provision(fake_redis, project_root, result=used)
    plan = Mirror(fake_redis).read_plan(A)
    plan.agents[1].nodes = [node("n", topic=f"uses {unused}", required=False)]
    Mirror(fake_redis).write_run(A, plan=plan.model_dump_json())

    secrets = preview_save(fake_redis, A, project_root).secrets

    assert [(s.kind, s.agent_id) for s in secrets] == [("Anthropic key", "worker-a"), ("Anthropic key", "worker-b")]


def test_the_folder_name_never_holds_a_secret(fake_redis, project_root, out) -> None:
    _provision(fake_redis, project_root, intent="use DB_PASSWORD=hunter2222 here")

    folder = save_run(fake_redis, A, project_root, hide_secrets=False)

    assert folder == preview_save(fake_redis, A, project_root).folder
    assert "hunter2222" not in folder
    save_run(fake_redis, A, project_root)
    assert "hunter2222" not in "".join(p.read_text() + str(p) for p in out.rglob("*") if p.is_file())


def test_an_agent_named_like_a_key_can_be_saved(fake_redis, project_root) -> None:
    name = "sk-" + "a" * 24
    plan = blueprint([agent(name, parent_id=None)])
    Mirror(fake_redis).provision_run(A, "p", plan, "m", plan=plan)
    Mirror(fake_redis).write_run(A, status="failed")

    assert f"agents/{name}.md" in [f.path for f in preview_save(fake_redis, A, project_root).files]


def test_saving_hides_secrets_unless_told_not_to(api, fake_redis, project_root, out) -> None:
    key = SECRETS["GitHub token"]
    _provision(fake_redis, project_root, result=f"Use {key} here")

    preview = api.get(f"/api/runs/{A}/save").json()
    assert preview["secrets"] == [{"kind": "GitHub token", "agent_id": "worker-a", "starts_with": "ghp_"}]
    assert key not in json.dumps(preview)

    api.post(f"/api/runs/{A}/save", json={})
    assert key not in "".join(p.read_text() for p in out.rglob("*") if p.is_file())
    assert key in get_run(fake_redis, A).agents[0].result

    api.post(f"/api/runs/{A}/save", json={"hide_secrets": False})
    assert key in (out / "runs/2026-12-15-add-dark-mode/agents/worker-a.md").read_text()


# --- opening elsewhere --------------------------------------------------------


def test_a_saved_run_opens_and_resumes_with_an_empty_redis(api, fake_redis, fake_agent_client, project_root) -> None:
    _provision(fake_redis, project_root)
    original = get_run(fake_redis, A)
    save_run(fake_redis, A, project_root)
    other = FakeRedis()
    app.dependency_overrides[get_redis] = lambda: other

    (listed,) = api.get("/api/runs").json()["runs"]
    assert (listed["run_id"], listed["saved_in"]) == (A, "claude-wrapper-output/runs/2026-12-15-add-dark-mode")
    assert (listed["completed_count"], listed["agent_count"]) == (1, 2)
    assert other.hashes == {}

    opened = api.get(f"/api/runs/{A}").json()
    assert opened["can_resume"] is True
    expected = original.model_dump(mode="json", exclude={"plan_id", "model_source", "project_root", "server_time"})
    assert {k: v for k, v in opened.items() if k in expected} == expected
    # Story 1.5a: it belongs to the project it was found in.
    assert opened["project_root"] == str(project_root)

    plan = api.post(f"/api/runs/{A}/resume", json={}).json()
    # Approval is asked for again, only for the agent that will run.
    checklist = api.post("/api/preflight/checklist", json={"plan_id": plan["plan_id"]}).json()
    assert [g["agent_id"] for g in checklist["agents"]] == ["worker-b"]
    new_id = api.post("/api/runs", json={"plan_id": plan["plan_id"], "decisions": []}).json()["run_id"]

    new = get_run(other, new_id)
    assert new.status == "completed"
    assert [agent_id_of(c) for c in fake_agent_client.calls] == ["worker-b"]
    assert "Use a variable." in fake_agent_client.calls[0]["messages"][0]["content"]


def test_resuming_elsewhere_reports_changed_files(api, fake_redis, project_root) -> None:
    _provision(fake_redis, project_root)
    save_run(fake_redis, A, project_root)
    app.dependency_overrides[get_redis] = lambda: FakeRedis()
    (project_root / "a.py").write_text("two")

    assert api.get(f"/api/runs/{A}/resume").json()["agents"][0]["changed_files"] == ["a.py"]


def test_a_continued_run_is_still_continued_elsewhere(api, fake_redis, project_root) -> None:
    _provision(fake_redis, project_root)
    _provision(fake_redis, project_root, B)
    Mirror(fake_redis).write_run(B, resumed_from=A)
    for run_id in (A, B):
        save_run(fake_redis, run_id, project_root)
    app.dependency_overrides[get_redis] = lambda: FakeRedis()

    listed = {r["run_id"]: r["resumed_by"] for r in api.get("/api/runs").json()["runs"]}
    assert listed == {A: B, B: None}
    opened = api.get(f"/api/runs/{A}").json()
    assert (opened["resumed_by"], opened["can_resume"]) == (B, False)


def test_a_damaged_copy_in_redis_does_not_blame_the_saved_one(api, fake_redis, project_root) -> None:
    _provision(fake_redis, project_root)
    save_run(fake_redis, A, project_root)
    fake_redis.hset(f"run:{A}", {"agents": "{broken"})

    (run,) = api.get("/api/runs").json()["runs"]
    assert (run["readable"], run["saved_in"]) == (False, None)


def test_older_runs_say_the_commit_is_unknown(fake_redis, project_root, out) -> None:
    _provision(fake_redis, project_root)
    for field in ("git_commit", "git_dirty"):
        del fake_redis.hashes[f"run:{A}"][field]

    folder = project_root / save_run(fake_redis, A, project_root)

    assert "**Git commit:** unknown" in (folder / "run.md").read_text()


def test_files_saved_before_task_types_still_open(api, fake_redis, project_root, out) -> None:
    _provision(fake_redis, project_root)
    save_run(fake_redis, A, project_root)

    def as_version_1(data) -> None:
        data["version"] = 1
        for a in [*data["agents"], *data["plan"]["agents"]]:
            del a["task_type"]

    _tamper(out, as_version_1)
    app.dependency_overrides[get_redis] = lambda: FakeRedis()

    opened = api.get(f"/api/runs/{A}").json()
    assert [a["task_type"] for a in opened["agents"]] == [None, None]
    assert opened["can_resume"] is True


def test_the_copy_in_redis_wins(fake_redis, project_root, out) -> None:
    _provision(fake_redis, project_root)
    save_run(fake_redis, A, project_root)
    Mirror(fake_redis).write_node(A, "worker-a", result="Live.")

    import_if_missing(fake_redis, A, project_root)

    assert get_run(fake_redis, A).agents[0].result == "Live."
    (run,) = list_all_runs(fake_redis, project_root).runs
    assert run.saved_in is not None


def test_saved_runs_are_listed_while_redis_is_down(api, fake_redis, project_root) -> None:
    _provision(fake_redis, project_root)
    save_run(fake_redis, A, project_root)
    fake_redis.down = True

    body = api.get("/api/runs").json()

    assert [r["run_id"] for r in body["runs"]] == [A]
    assert "not reachable" in body["store_error"]


# --- untrusted files -----------------------------------------------------------


def _tamper(out: Path, change) -> None:
    path = out / "runs/2026-12-15-add-dark-mode/run.json"
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))


DAMAGED = "run.json is damaged or was changed by hand."


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (lambda d: d.update(version=7), "It was saved by a newer version of Claude Wrapper."),
        (lambda d: d.update(version="1"), DAMAGED),
        (lambda d: d.update(status="executing"), DAMAGED),
        (lambda d: d.update(run_id="../../x"), DAMAGED),
        (lambda d: d.update(run_id=A + "\n"), DAMAGED),
        (lambda d: d.update(created_at="2026-13-45T00:00:00Z"), DAMAGED),
        (lambda d: d.update(decisions=[]), DAMAGED),
        (lambda d: d.update(agents=[]), DAMAGED),
        (lambda d: d["agents"].append(d["agents"][0]), DAMAGED),
        (lambda d: d["agents"][0].update(agent_id="../../../etc/x"), DAMAGED),
        (lambda d: d["agents"][0].update(result=5), DAMAGED),
        (lambda d: d["agents"][0].update(task_type="hack"), DAMAGED),
        (lambda d: d["agents"][0].update(task_type="test"), DAMAGED),
        (lambda d: d["agents"][0].update(depends_on=["ghost"]), DAMAGED),
        (lambda d: d["plan"]["agents"].pop(), DAMAGED),
        (lambda d: d["plan"].update(intent="OTHER TASK"), DAMAGED),
        (lambda d: d["plan"]["agents"][0].update(responsibility="other"), DAMAGED),
        (lambda d: [x["agents"][0].update(depends_on=["worker-b"]) for x in (d, d["plan"])], DAMAGED),
    ],
)
def test_tampered_files_are_refused_without_hiding_others(api, fake_redis, project_root, out, change, problem) -> None:
    _provision(fake_redis, project_root)
    _provision(fake_redis, project_root, B, intent="Another")
    for run_id in (A, B):
        save_run(fake_redis, run_id, project_root)
    _tamper(out, change)
    app.dependency_overrides[get_redis] = lambda: FakeRedis()

    good, bad = api.get("/api/runs").json()["runs"]

    assert (good["run_id"], good["readable"]) == (B, True)
    assert (bad["readable"], bad["problem"]) == (False, problem)
    assert bad["saved_in"].endswith("add-dark-mode")
    assert api.get(f"/api/runs/{A}").status_code == 404


def test_a_huge_file_is_refused_quickly(fake_redis, project_root, out) -> None:
    _provision(fake_redis, project_root)
    save_run(fake_redis, A, project_root)

    def grow(data) -> None:
        names = [f"x{i}" for i in range(6_000)]
        data["agents"] = [{**data["agents"][0], "agent_id": n, "nodes": [], "depends_on": names[:60]} for n in names]

    _tamper(out, grow)
    started = time.perf_counter()
    assert list_saved(project_root)[0].problem == DAMAGED
    assert time.perf_counter() - started < 3


def test_refused_files_keep_secrets_out_of_the_log(fake_redis, project_root, out, caplog) -> None:
    _provision(fake_redis, project_root)
    save_run(fake_redis, A, project_root)
    _tamper(out, lambda d: d.update(status="sk-ant-SECRETVALUE"))

    list_saved(project_root)

    assert "is not valid" in caplog.text
    assert "SECRETVALUE" not in caplog.text


def test_a_copied_folder_is_listed_as_a_copy_and_never_written(api, fake_redis, project_root, out) -> None:
    _provision(fake_redis, project_root)
    save_run(fake_redis, A, project_root)
    original = out / "runs/2026-12-15-add-dark-mode"
    copy = out / "runs/2026 backup"  # sorts before the original
    shutil.copytree(original, copy)
    before = (copy / "run.json").read_text()
    Mirror(fake_redis).write_node(A, "worker-a", result="Changed.")

    assert save_run(fake_redis, A, project_root).endswith("2026-12-15-add-dark-mode")

    assert "Changed." in (original / "run.json").read_text()
    assert (copy / "run.json").read_text() == before
    runs = api.get("/api/runs").json()["runs"]
    assert [(r["run_id"], r["problem"]) for r in runs] == [
        (A, None), ("", "It is a copy of the run in 2026-12-15-add-dark-mode."),
    ]


def test_unreadable_run_files(project_root, out, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(saved_runs, "MAX_RUN_FILE_BYTES", 100)
    runs = out / "runs"
    for name in ("big", "bomb", "dir", "empty", "link", "pipe"):
        (runs / name).mkdir(parents=True)
    (runs / "big/run.json").write_text("x" * 101)
    (runs / "bomb/run.json").write_text("[" * 100)
    (runs / "dir/run.json").mkdir()
    (tmp_path / "private.json").write_text("{}")
    (runs / "link/run.json").symlink_to(tmp_path / "private.json")
    os.mkfifo(runs / "pipe/run.json")
    (runs / "linked-folder").symlink_to(tmp_path)
    (runs / "stray.txt").write_text("x")

    problems = {r.saved_in.rsplit("/", 1)[1]: r.problem for r in list_saved(project_root)}

    assert problems == {
        "big": "run.json is too large.",
        "bomb": DAMAGED,
        "dir": "run.json is not an ordinary file.",
        "empty": "It has no run.json.",
        "link": "run.json can't be opened.",
        "pipe": "run.json is not an ordinary file.",
    }


def test_a_task_cannot_break_the_markdown_or_the_folder_name(fake_redis, project_root, out) -> None:
    _provision(fake_redis, project_root, intent="../../x | [a](http://evil)\n# <script>")

    folder = project_root / save_run(fake_redis, A, project_root)

    assert folder.parent == out / "runs"
    index = (out / "index.md").read_text().splitlines()
    assert len(index) == 7
    assert "\\| \\[a\\](http://evil) \\# \\<script\\>" in index[-1]


# --- project -------------------------------------------------------------------


def test_the_planner_does_not_read_saved_runs(fake_redis, project_root) -> None:
    _provision(fake_redis, project_root, result="OLD RUN TEXT")
    save_run(fake_redis, A, project_root)

    context = _read_project_context(project_root)

    assert "a.py" in context
    assert "OLD RUN TEXT" not in context and "claude-wrapper-output" not in context


def test_git_state_is_recorded_when_a_run_starts(tmp_path) -> None:
    from engine.git_state import git_state

    assert git_state(tmp_path) == (None, None)
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "init", "-q"], check=True)
    assert git_state(tmp_path) == (None, None)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    commit, dirty = git_state(tmp_path)
    assert (len(commit), dirty) == (40, False)
    (tmp_path / "new").write_text("x")
    assert git_state(tmp_path) == (commit, True)
    (tmp_path / "new").unlink()
    (tmp_path / "claude-wrapper-output").mkdir()
    (tmp_path / "claude-wrapper-output/index.md").write_text("x")
    assert git_state(tmp_path) == (commit, False)


def test_starting_a_run_stores_its_commit(api, fake_redis, project_root, monkeypatch) -> None:
    from engine import runs
    from engine.plan_store import save_plan

    monkeypatch.setattr(runs, "git_state", lambda root: ("c" * 40, False) if root == project_root else None)
    plan_id = save_plan(fake_redis, blueprint([agent("a", parent_id=None)]))
    run_id = api.post("/api/runs", json={"plan_id": plan_id, "decisions": []}).json()["run_id"]

    run = get_run(fake_redis, run_id)
    assert (run.git_commit, run.git_dirty) == ("c" * 40, False)
