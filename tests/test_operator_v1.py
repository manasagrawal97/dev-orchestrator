"""Acceptance for v1 fixture automation and production enrollment preview."""
import subprocess
from time import monotonic, sleep

from fastapi.testclient import TestClient

from devo.operator_policy import FIXTURE_CRITERION, FIXTURE_REVIEWER
from devo.operator_runner import application

from test_operator_console import make, post, state


def wait(client, match):
    deadline = monotonic() + 210
    while monotonic() < deadline:
        result = state(client)
        if match(result):
            return result
        sleep(0.25)
    raise AssertionError(result)


def task(key, *, dependencies=None, fixture="success", criterion=FIXTURE_CRITERION):
    return {"id": key, "objective": f"Complete {key}", "criteria": [criterion],
            "dependencies": dependencies or [], "fixture": fixture}


def start(client, mode, tasks, correction_retries=0):
    assert post(client, "projects", {"id": "project-one", "mode": mode, "confirm": True})["mode"] == mode
    draft = post(client, "batches", {
        "project": "project-one", "tasks": tasks, "correction_retries": correction_retries,
    })
    post(client, f"batches/{draft['batch']}/approve", {"fingerprint": draft["fingerprint"], "confirm": True})
    post(client, "queue", {"running": True, "project": "project-one", "confirm": True})
    return draft


def test_autonomous_fixture_from_exact_approval_through_dependency(tmp_path):
    ledger = make(tmp_path)
    app = application(ledger, test_hosts=("testserver",))
    with TestClient(app) as client:
        start(client, "autonomous", [task("A", fixture="correction"), task("B"), task("C", dependencies=["A", "B"])], 1)
        result = wait(client, lambda s: len(s["deliveries"]) == 3 and all(d["integrated_tip"] for d in s["deliveries"]))
        assert {row["reviewer"] for row in result["automation"]["reviews"]} == {FIXTURE_REVIEWER}
        assert {row["verdict"] for row in result["automation"]["reviews"]} == {"accepted"}
        assert result["automation"]["used_intents"] == 7
        assert result["automation"]["max_intents"] == 9
        assert next(t for t in result["tasks"] if t["id"].endswith("/A"))["corrections"] == 1
        assert len(result["attempts"]) == 4
        assert len({t["approval_ref"] for t in result["tasks"]}) == 1
        with ledger._connect() as db:
            repo, remote = app.state.operator.delivery._target(db, "project-one")
            git = app.state.operator.delivery.git
            final = git.ref(remote, "refs/heads/main")
            assert {name for name in ledger.managed.worktrees.tree_entries(remote, final)} == {
                "result.txt", "result-A.txt", "result-B.txt", "result-C.txt"}
            assert git.contains(remote, repo.base, final)
            assert ledger.managed.worktrees._git(repo.primary, "rev-parse", "HEAD").decode().strip() == repo.base
    with TestClient(application(make(tmp_path), test_hosts=("testserver",))) as client:
        reopened = state(client)
        assert len(reopened["deliveries"]) == 3
        assert reopened["automation"]["used_intents"] == 7


def test_manual_dispatch_and_validation_are_separate_operator_actions(tmp_path):
    with TestClient(application(make(tmp_path), test_hosts=("testserver",))) as client:
        post(client, "projects", {"id": "third-fixture", "confirm": True})
        other = post(client, "batches", {"project": "third-fixture", "tasks": [task("Different")]})
        post(client, f"batches/{other['batch']}/approve", {"fingerprint": other["fingerprint"], "confirm": True})
        start(client, "manual", [task("A"), task("B")])
        result = wait(client, lambda s: s["tasks"][0]["status"] == "candidate")
        assert [t["status"] for t in result["tasks"]] == ["candidate", "pending"]
        assert not result["running"]
        assert len(result["attempts"]) == 1
        other_state = client.get("/api/automation/state?project=third-fixture").json()
        assert other_state["tasks"][0]["status"] == "pending" and other_state["attempts"] == []
        attempt = result["tasks"][0]["candidate_attempt_id"]
        assert client.get(f"/api/automation/candidates/{attempt}").json()["validation"] == []
        assert post(client, f"validate/{attempt}", {"confirm": True})["status"] == "passed"
        assert state(client)["deliveries"] == []


def test_unsupported_semantic_criterion_stops_automatic_publication(tmp_path):
    with TestClient(application(make(tmp_path), test_hosts=("testserver",))) as client:
        start(client, "autonomous", [task("A", criterion="Check something the fixture reviewer cannot establish")])
        result = wait(client, lambda s: s["automation"]["reviews"])
        assert result["automation"]["reviews"][0]["verdict"] == "requires_operator"
        assert result["tasks"][0]["status"] == "validated"
        assert result["deliveries"] == []


def test_real_repo_preview_is_read_only_and_never_enrolls(tmp_path):
    repo = tmp_path / "existing"
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                    "commit", "--allow-empty", "-m", "Initial"], check=True, capture_output=True)
    work = tmp_path / "future"
    before = {p.relative_to(repo): p.read_bytes() for p in repo.rglob("*") if p.is_file()}
    with TestClient(application(make(tmp_path), test_hosts=("testserver",))) as client:
        draft = {"repository": str(repo), "workspace_root": str(work), "baseline_branch": "main",
                 "development_prefix": "devo/tasks", "paths": ["feature.py"], "validation_argv": ["python", "-m", "pytest"],
                 "dependency_project_ids": [], "mode": "autonomous"}
        result = post(client, "enrollment-preview", draft)
        assert result["state"] == "authorization_required"
        assert len(result["scope"]["baseline_commit"]) == 40
        assert post(client, "enrollment-preview", draft) == result
        post(client, "enrollment-preview", draft | {"workspace_root": str(repo / "inside")}, 409)
        assert state(client)["projects"] == []
    assert {p.relative_to(repo): p.read_bytes() for p in repo.rglob("*") if p.is_file()} == before
    assert not work.exists()


def test_fixture_integration_recovers_ref_advanced_before_receipt(tmp_path, monkeypatch):
    ledger = make(tmp_path)
    app = application(ledger, test_hosts=("testserver",))
    git = app.state.operator.delivery.git
    advance = git.advance_fixture_main
    ref_changes = []

    def interrupted_write(remote, *, old, new):
        advance(remote, old=old, new=new)
        ref_changes.append(new)
        raise RuntimeError("Simulated runner loss after the ref update")

    monkeypatch.setattr(git, "advance_fixture_main", interrupted_write)
    with TestClient(app) as client:
        start(client, "autonomous", [task("A")])
        result = wait(client, lambda s: s["deliveries"] and s["deliveries"][0]["integrated_tip"])
        assert ref_changes == [result["deliveries"][0]["integrated_tip"]]
        activity = [a["kind"] for a in result["activity"]]
        assert activity.count("delivery_integration_planned") == 1
        assert activity.count("delivery_integrated") == 1
        assert result["automation"]["used_intents"] == 2
