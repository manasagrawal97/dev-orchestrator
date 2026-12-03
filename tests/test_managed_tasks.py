import asyncio
from contextlib import closing
from dataclasses import replace
import os
from pathlib import Path
import sqlite3
import subprocess

import pytest

from devo.managed_tasks import VALIDATION_ID
from devo.quota_simulation import QuotaSimulationWorker, SimulatedQuotaAccount, SimulationClock, UsageWindow
from devo.serial_dispatcher import SerialDispatcher
from devo.simulated_worker import Scenario
from devo.task_ledger import Project, TaskLedger, TaskSpec, TransitionError
from devo.task_worktrees import WorkspaceError, fixture_path
from devo.worker import NativeSession, OutcomeStatus
from devo.workspace_demo import WorkspaceSimulationWorker, answer_for, run_demo


def task(key, *, priority=0, dependencies=()):
    return TaskSpec(key, "fixture", "Fixture objective", ("Keep the assigned workspace.",),
                    priority=priority, approval_ref=f"review:{key}", dependencies=dependencies,
                    allowed_paths=("result.txt",), validation_id=VALIDATION_ID)


def setup(tmp_path, tasks):
    clock = SimulationClock()
    ledger = TaskLedger(tmp_path / "managed.sqlite3", clock=clock.now, fixture_root=tmp_path)
    primary = ledger.managed.register_project("fixture", {"result.txt": "baseline", "notes.txt": "immutable"})
    if tasks:
        ledger.submit(tasks)
    return clock, ledger, primary


def account(clock):
    return SimulatedQuotaAccount(clock, (UsageWindow(20, (10, 20)),))


async def dispatch(clock, ledger, worker, *, timeout=30):
    return await SerialDispatcher(ledger, worker, operation_timeout=timeout, lease_seconds=120).run_scheduled(
        wait_until=clock.wait_until,
    )


def test_demo_worktree_resume_validation_and_dependency_boundary(tmp_path):
    root = tmp_path / "demo"
    result = asyncio.run(run_demo(root))
    assert result["states_before_answer"] == {
        "A01": "waiting_decision", "A02": "candidate", "A03": "candidate", "A04": "waiting_dependency",
    }
    assert result["parked_file"] == "partial"
    assert result["primary_unchanged"] and result["workspace_reused"]
    assert len(set(result["workspaces"].values())) == 3
    assert result["validation"] == {"A02": "passed", "A03": "failed", "A01": "passed"}
    assert set(result["delivery_ready"]) == {"A01", "A02"}
    assert result["states"]["A04"] == "waiting_dependency"
    ledger = TaskLedger(root / "ledger.sqlite3", fixture_root=root)
    old, new = [row for row in ledger.attempts() if row["task_id"] == "A01"]
    assert old["workspace"] == new["workspace"]
    assert old["thread_id"] == new["thread_id"] and old["native_session_id"] == new["native_session_id"]
    assert old["turn_id"] != new["turn_id"]
    assert ledger.managed.delivery_ready(new["id"])
    with pytest.raises(TransitionError):
        ledger.record_simulated_completion(new["id"], evidence_ref="forbidden:simulation-completion")
    (Path(new["workspace"]) / "result.txt").write_text("edited after validation", encoding="utf-8")
    assert not ledger.managed.delivery_ready(new["id"])


def test_managed_dependencies_cannot_use_legacy_simulated_completion_as_baseline(tmp_path):
    clock, ledger, _ = setup(tmp_path, [])
    ledger.register_project(Project("legacy", tmp_path / "inert", "legacy"))
    ledger.submit([
        TaskSpec("old", "legacy", "Unmanaged fixture", ("Produce a simulated result.",), approval_ref="review"),
        task("A02", dependencies=("old",)),
    ])
    worker = QuotaSimulationWorker(account(clock))

    async def scenario():
        assert await SerialDispatcher(ledger, worker, capacity_group="legacy").run_scheduled(
            wait_until=clock.wait_until,
        ) == "idle"
        await worker.close()

    asyncio.run(scenario())
    attempt, = ledger.attempts()
    ledger.record_simulated_validation(attempt["id"], passed=True, evidence_ref="sim:validation")
    ledger.record_simulated_completion(attempt["id"], evidence_ref="sim:completion")
    assert {row["id"]: row["status"] for row in ledger.tasks()} == {
        "old": "completed", "A02": "waiting_dependency",
    }


def test_decisions_reject_wrong_bindings_and_duplicate_responses(tmp_path):
    clock, ledger, primary = setup(tmp_path, [task("A01")])
    state = account(clock)

    async def scenario():
        worker = WorkspaceSimulationWorker(state, ledger.managed.worktrees)
        try:
            assert await dispatch(clock, ledger, worker) == "idle"
        finally:
            await worker.close()
        decision, = ledger.managed.inbox()
        args = dict(
            task_id=decision["task_id"], attempt_id=decision["attempt_id"], request_id=decision["request_id"],
            session=NativeSession(decision["provider"], decision["thread_id"], decision["session"]),
            workspace_token=decision["workspace_token"], authority="fixture operator", response="Use READY",
        )
        for mismatch in (
            {"request_id": "wrong"}, {"workspace_token": "other"}, {"task_id": "other"},
            {"session": replace(args["session"], session_id="wrong")},
        ):
            with pytest.raises(ValueError, match="stale"):
                ledger.managed.respond(**(args | mismatch))
        ledger.managed.respond(**args)
        with pytest.raises(ValueError, match="stale"):
            ledger.managed.respond(**args)
        response, = ledger.managed.inbox()
        assert response["response_authority"] == "fixture operator"
        assert response["state"] == "answered" and response["responded_at"] is not None
        assert (primary / "result.txt").read_text(encoding="utf-8") == "baseline"

    asyncio.run(scenario())


@pytest.mark.parametrize("drift", ["path", "content"])
def test_drift_prevents_resuming_answered_task(tmp_path, drift):
    clock, ledger, primary = setup(tmp_path, [task("A01")])
    state = account(clock)

    async def scenario():
        worker = WorkspaceSimulationWorker(state, ledger.managed.worktrees)
        try:
            assert await dispatch(clock, ledger, worker) == "idle"
        finally:
            await worker.close()
        decision, = ledger.managed.inbox()
        answer_for(ledger, decision, "Use READY")
        workspace = Path(decision["workspace"])
        if drift == "path":
            assert workspace.is_relative_to(tmp_path)
            workspace.rename(workspace.with_name(workspace.name + "-moved"))
        else:
            (workspace / "result.txt").write_text("changed externally", encoding="utf-8")
        second = WorkspaceSimulationWorker(state, ledger.managed.worktrees)
        try:
            assert await dispatch(clock, ledger, second) == "idle"
            assert second.started == []
        finally:
            await second.close()

    asyncio.run(scenario())
    assert ledger.tasks()[0]["reason"] == "workspace_drift"
    assert ledger.active_attempt() is None


@pytest.mark.parametrize("name", ["../outside.txt", "a/../outside", "C:/path", "nested\\file", "NUL.txt", ".git/config"])
def test_unsafe_fixture_paths_are_refused(name):
    with pytest.raises(WorkspaceError):
        fixture_path(name)


def test_linked_input_or_unregistered_validation_cannot_run(tmp_path):
    clock, ledger, _ = setup(tmp_path, [task("A02")])
    worker = WorkspaceSimulationWorker(account(clock), ledger.managed.worktrees)
    asyncio.run(dispatch(clock, ledger, worker))
    attempt, = ledger.attempts()
    with pytest.raises(ValueError, match="registered"):
        ledger.managed.validate(attempt["id"], "python arbitrary.py")
    with pytest.raises(TransitionError):
        ledger.record_simulated_validation(attempt["id"], passed=True, evidence_ref="false:legacy")
    outside = tmp_path.parent / (tmp_path.name + "-outside.txt")
    outside.write_text("READY", encoding="utf-8")
    target = Path(attempt["workspace"]) / "result.txt"
    target.unlink()
    os.link(outside, target)
    with pytest.raises(WorkspaceError, match="Linked file"):
        ledger.managed.validate(attempt["id"], VALIDATION_ID)
    assert ledger.managed.validations() == []
    assert outside.read_text(encoding="utf-8") == "READY"


@pytest.mark.skipif(os.name != "nt", reason="Windows junction fixture")
def test_reparse_point_is_refused_before_validation(tmp_path):
    clock, ledger, _ = setup(tmp_path, [task("A02")])
    worker = WorkspaceSimulationWorker(account(clock), ledger.managed.worktrees)
    asyncio.run(dispatch(clock, ledger, worker))
    attempt, = ledger.attempts()
    outside = tmp_path / "junction-target"
    outside.mkdir()
    (outside / "marker.txt").write_text("fixture decoy", encoding="utf-8")
    junction = Path(attempt["workspace"]) / "junction"
    result = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(outside)],
        capture_output=True, timeout=5,
    )
    if result.returncode:
        pytest.skip("This host refused creation of a disposable junction")
    with pytest.raises(WorkspaceError, match="reparse point"):
        ledger.managed.validate(attempt["id"], VALIDATION_ID)
    assert ledger.managed.validations() == []
    assert (outside / "marker.txt").read_text(encoding="utf-8") == "fixture decoy"


def test_security_request_rejection_never_resumes_execution(tmp_path):
    clock, ledger, _ = setup(tmp_path, [task("A02")])
    worker = WorkspaceSimulationWorker(account(clock), ledger.managed.worktrees)
    worker.scenarios["A02"] = Scenario.APPROVAL

    async def scenario():
        assert await dispatch(clock, ledger, worker) == "idle"
        decision, = ledger.managed.inbox()
        assert decision["category"] == "security"
        with pytest.raises(ValueError, match="only be rejected"):
            answer_for(ledger, decision, "approve")
        answer_for(ledger, decision, "decline scope extension", reject=True)
        assert await dispatch(clock, ledger, worker) == "idle"
        assert len(worker.started) == 1
        await worker.close()

    asyncio.run(scenario())
    assert ledger.tasks()[0]["reason"] == "decision_rejected"
    assert ledger.active_attempt() is None


def test_interrupt_acknowledgement_without_terminal_keeps_workspace_and_lease(tmp_path):
    clock, ledger, _ = setup(tmp_path, [task("A01", priority=5), task("A02")])

    class AcknowledgementOnly(WorkspaceSimulationWorker):
        async def interrupt(self, turn):
            self.interrupts.append(turn.turn_id)

    state = account(clock)

    async def scenario():
        worker = AcknowledgementOnly(state, ledger.managed.worktrees)
        second = WorkspaceSimulationWorker(state, ledger.managed.worktrees)
        try:
            assert await dispatch(clock, ledger, worker, timeout=3) == "needs_reconciliation"
            assert worker.interrupts
            assert await dispatch(clock, ledger, second) == "slot_held"
            assert not second.started
        finally:
            await worker.close()
            await second.close()

    asyncio.run(scenario())
    path = Path(ledger.managed.workspaces()[0]["path"])
    assert (path / "result.txt").read_text(encoding="utf-8") == "partial"
    assert ledger.managed.workspaces()[0]["lifecycle"] == "reconciliation"
    assert ledger.active_attempt() is not None


def test_validation_runs_against_bound_bytes_and_rejects_changed_candidate(tmp_path, monkeypatch):
    clock, ledger, _ = setup(tmp_path, [task("A02")])
    worker = WorkspaceSimulationWorker(account(clock), ledger.managed.worktrees)
    asyncio.run(dispatch(clock, ledger, worker))
    attempt, = ledger.attempts()
    actual = subprocess.run

    def change_candidate(args, **kwargs):
        if kwargs.get("input") is not None:
            assert kwargs["input"] == b"READY"
            (Path(kwargs["cwd"]) / "result.txt").write_text("BAD", encoding="utf-8")
        return actual(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", change_candidate)
    assert ledger.managed.validate(attempt["id"], VALIDATION_ID) == "error"
    evidence, = ledger.managed.validations()
    assert evidence["exit_code"] == 0
    assert "changed during validation" in evidence["stderr"]
    assert not ledger.managed.delivery_ready(attempt["id"])


@pytest.mark.parametrize("mode", ["timeout", "interrupted"])
def test_validation_preserves_nonpassing_execution_outcomes(tmp_path, monkeypatch, mode):
    clock, ledger, _ = setup(tmp_path, [task("A02")])
    worker = WorkspaceSimulationWorker(account(clock), ledger.managed.worktrees)
    asyncio.run(dispatch(clock, ledger, worker))
    attempt, = ledger.attempts()
    actual = subprocess.run

    def fail_validation(args, **kwargs):
        if kwargs.get("input") is None:
            return actual(args, **kwargs)
        if mode == "timeout":
            raise subprocess.TimeoutExpired(args, kwargs["timeout"], output=b"partial")
        return subprocess.CompletedProcess(args, -2, b"", b"interrupted")

    monkeypatch.setattr(subprocess, "run", fail_validation)
    expected = "timed_out" if mode == "timeout" else "interrupted"
    assert ledger.managed.validate(attempt["id"], VALIDATION_ID) == expected
    evidence, = ledger.managed.validations()
    assert evidence["status"] == expected and evidence["finished_at"] is not None
    assert not ledger.managed.delivery_ready(attempt["id"])


class CompletesWithPendingQuestion(WorkspaceSimulationWorker):
    def _script(self, turn, scenario):
        super()._script(turn, scenario)
        if scenario is Scenario.INPUT:
            self._terminal(turn, OutcomeStatus.COMPLETED)


@pytest.mark.parametrize(("worker_type", "outcome"), [
    (WorkspaceSimulationWorker, "interrupted"),
    (CompletesWithPendingQuestion, "completed"),
])
def test_only_resumed_attempt_can_produce_review_and_validation_evidence(tmp_path, worker_type, outcome):
    clock, ledger, _ = setup(tmp_path, [task("A01")])
    backend = account(clock)

    async def run():
        first = worker_type(backend, ledger.managed.worktrees)
        try:
            assert await dispatch(clock, ledger, first) == "idle"
        finally:
            await first.close()
        assert ledger.tasks()[0]["status"] == "waiting_decision"
        before, = ledger.attempts()
        assert before["provider_outcome"] == outcome
        assert ledger.managed.workspaces()[0]["candidate_attempt_id"] is None
        question, = ledger.managed.inbox()
        path = Path(question["workspace"]) / "result.txt"
        assert path.read_text(encoding="utf-8") == "partial"
        reopened = TaskLedger(ledger.database, fixture_root=tmp_path, clock=clock.now)
        answer_for(reopened, question, "Use READY")
        second = WorkspaceSimulationWorker(backend, reopened.managed.worktrees)
        try:
            assert await dispatch(clock, reopened, second) == "idle"
        finally:
            await second.close()
        earlier, current = reopened.attempts()
        assert earlier["id"] != current["id"]
        assert earlier["thread_id"] == current["thread_id"]
        assert earlier["workspace"] == current["workspace"]
        assert path.read_text(encoding="utf-8") == "READY"
        assert reopened.managed.workspaces()[0]["candidate_attempt_id"] == current["id"]
        assert reopened.tasks()[0]["status"] == "candidate"
        with pytest.raises(ValueError, match="producing attempt"):
            reopened.managed.validate(earlier["id"], VALIDATION_ID)
        review, = [decision for decision in reopened.managed.inbox() if decision["category"] == "review"]
        # Simulate a stale review record preserved during migration.
        with closing(sqlite3.connect(reopened.database)) as db, db:
            db.execute("""
                INSERT INTO decisions (attempt_id, request_id, kind, payload, created_at, category,
                                       workspace_token, native_session_id, candidate_digest, candidate_base)
                SELECT ?, request_id, kind, payload, created_at, category, workspace_token,
                       native_session_id, candidate_digest, candidate_base
                FROM decisions WHERE attempt_id = ? AND category = 'review'
            """, (earlier["id"], current["id"]))
        with pytest.raises(ValueError, match="stale"):
            answer_for(reopened, review | {"attempt_id": earlier["id"]}, "approve")
        assert reopened.tasks()[0]["status"] == "candidate" and reopened.managed.validations() == []
        assert reopened.managed.validate(current["id"], VALIDATION_ID) == "passed"
        answer_for(reopened, review, "approve")
        assert reopened.managed.delivery_ready(current["id"])
        assert not reopened.managed.delivery_ready(earlier["id"])
        proof, = reopened.managed.validations()
        assert proof["attempt_id"] == current["id"] and proof["candidate_base"]
        historical = TaskLedger(reopened.database, fixture_root=tmp_path, clock=clock.now)
        assert historical.managed.delivery_ready(current["id"])
        with closing(sqlite3.connect(historical.database)) as db, db:
            db.execute("UPDATE task_workspaces SET candidate_attempt_id = NULL WHERE task_id = 'A01'")
        assert not historical.managed.delivery_ready(current["id"])
        assert historical.managed.validations() == [proof]
        assert any(item["state"] == "answered" and item["category"] == "review"
                   for item in historical.managed.inbox())

    asyncio.run(run())


def test_validation_rechecks_candidate_owner_before_persisting_a_pass(tmp_path, monkeypatch):
    clock, ledger, _ = setup(tmp_path, [task("A02")])
    worker = WorkspaceSimulationWorker(account(clock), ledger.managed.worktrees)
    assert asyncio.run(dispatch(clock, ledger, worker)) == "idle"
    attempt, = ledger.attempts()
    actual = subprocess.run

    def supersede(args, **kwargs):
        result = actual(args, **kwargs)
        if kwargs.get("input") is not None:
            with closing(sqlite3.connect(ledger.database)) as db, db:
                db.execute("UPDATE task_workspaces SET candidate_attempt_id = NULL WHERE task_id = 'A02'")
        return result

    monkeypatch.setattr(subprocess, "run", supersede)
    assert ledger.managed.validate(attempt["id"], VALIDATION_ID) == "error"
    assert ledger.tasks()[0]["status"] == "candidate"
    evidence, = ledger.managed.validations()
    assert evidence["exit_code"] == 0 and evidence["status"] == "error"
    assert not ledger.managed.delivery_ready(attempt["id"])
