import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3

import pytest

from devo.delivery import run_managed_delivery_request
from devo.delivery_demo import run_demo
from devo.fixture_delivery_git import FixtureGit, MAIN, ZERO
from devo.managed_tasks import VALIDATION_ID
from devo.quota_simulation import SimulatedQuotaAccount, SimulationClock, UsageWindow
from devo.serial_dispatcher import SerialDispatcher
from devo.task_delivery import ManagedTaskDelivery
from devo.task_ledger import TaskLedger, TaskSpec
from devo.task_worktrees import WorkspaceError
from devo.workspace_demo import WorkspaceSimulationWorker, answer_for


def make_task(key, *, dependencies=()):
    return TaskSpec(key, "fixture", "Trusted fixture task", ("Produce reviewed content.",),
                    approval_ref=f"review:{key}", dependencies=dependencies,
                    allowed_paths=("result.txt",), validation_id=VALIDATION_ID)


def setup(tmp_path, *, review=True, validation=True, dependent=False):
    clock = SimulationClock()
    ledger = TaskLedger(tmp_path / "fixture.sqlite3", fixture_root=tmp_path, clock=clock.now)
    primary = ledger.managed.register_project("fixture", {"result.txt": "baseline", "notes.txt": "unchanged"})
    delivery = ManagedTaskDelivery(ledger)
    remote = delivery.provision_fixture_remote("fixture")
    account = SimulatedQuotaAccount(clock, (UsageWindow(40, (10, 20)),))
    tasks = [make_task("A02")]
    if dependent:
        tasks.append(make_task("A04", dependencies=("A02",)))
    ledger.submit(tasks)
    worker = WorkspaceSimulationWorker(account, ledger.managed.worktrees)

    async def run():
        try:
            assert await SerialDispatcher(ledger, worker, operation_timeout=40, lease_seconds=120).run_scheduled(
                wait_until=clock.wait_until,
            ) == "idle"
        finally:
            await worker.close()

    asyncio.run(run())
    attempt, = ledger.attempts()
    if review:
        decision, = ledger.managed.inbox()
        answer_for(ledger, decision, "approve")
    if validation:
        assert ledger.managed.validate(attempt["id"], VALIDATION_ID) == "passed"
    return clock, ledger, delivery, attempt, remote, primary


def authorize(delivery, attempt):
    return delivery.authorize(attempt["id"], delivery.destination(attempt["id"]), authority="fixture authority")


def run(ledger, intent):
    return run_managed_delivery_request(ledger, intent, confirm_runner_delivery=True)


def test_delivery_demo_exact_publication_keeps_integration_and_parked_work_separate(tmp_path):
    result = asyncio.run(run_demo(tmp_path / "demo"))
    assert result["state"] == "published" and result["one_publication"]
    assert result["commit"] == result["observed_ref"]
    assert result["published_content"] == "READY"
    assert not result["integrated"] and result["main_unchanged"] and result["primary_unchanged"]
    assert result["parked_work_preserved"]
    assert result["task_states"] == {
        "A01": "waiting_decision", "A02": "validated", "A04": "waiting_dependency",
    }


@pytest.mark.parametrize(("review", "validation"), [(False, True), (True, False)])
def test_missing_review_or_validation_does_not_authorize(tmp_path, review, validation):
    _, _, delivery, attempt, remote, _ = setup(tmp_path, review=review, validation=validation)
    with pytest.raises(ValueError, match="review and passing formal validation"):
        authorize(delivery, attempt)
    assert delivery.git.ref(remote, delivery.destination(attempt["id"])) is None


def test_requires_exact_destination_and_explicit_trusted_confirmation(tmp_path):
    _, ledger, delivery, attempt, remote, _ = setup(tmp_path)
    with pytest.raises(ValueError, match="enrolled task branch"):
        delivery.authorize(attempt["id"], "refs/heads/devo-task/" + "0" * 32, authority="fixture authority")
    intent = authorize(delivery, attempt)
    assert authorize(delivery, attempt) == intent
    with pytest.raises(ValueError, match="confirmation"):
        run_managed_delivery_request(ledger, intent)
    assert delivery.git.ref(remote, delivery.destination(attempt["id"])) is None


@pytest.mark.parametrize("drift", ["bytes", "worktree", "repo", "producer", "validation"])
def test_trusted_runner_rechecks_binding_before_any_publication(tmp_path, drift):
    _, ledger, delivery, attempt, remote, _ = setup(tmp_path)
    intent = authorize(delivery, attempt)
    authorized_ref = delivery.destination(attempt["id"])
    worktree = Path(attempt["workspace"])
    if drift == "bytes":
        (worktree / "result.txt").write_text("Different bytes", encoding="utf-8")
    elif drift == "worktree":
        assert worktree.is_relative_to(tmp_path)
        worktree.rename(worktree.with_name(worktree.name + "-moved"))
    else:
        with closing(sqlite3.connect(ledger.database)) as db, db:
            if drift == "repo":
                db.execute("UPDATE task_deliveries SET repository_token = ?", ("0" * 32,))
            elif drift == "producer":
                db.execute("UPDATE task_workspaces SET candidate_attempt_id = NULL")
            elif drift == "validation":
                db.execute("UPDATE task_validations SET exit_code = 1")
    result = run(ledger, intent)
    assert result["state"] == "blocked" and result["commit_id"] is None
    assert delivery.git.ref(remote, authorized_ref) is None


def test_failed_publication_reuses_exact_commit_after_database_reopens(tmp_path, monkeypatch):
    clock, ledger, delivery, attempt, remote, _ = setup(tmp_path)
    intent = authorize(delivery, attempt)
    actual = FixtureGit.push
    calls = []

    def flaky(self, repo, target, oid, ref):
        calls.append(oid)
        if len(calls) == 1:
            raise WorkspaceError("Fixture publication failure")
        return actual(self, repo, target, oid, ref)

    monkeypatch.setattr(FixtureGit, "push", flaky)
    failed = run(ledger, intent)
    assert failed["state"] == "committed" and failed["last_error"]
    assert delivery.git.ref(remote, failed["destination"]) is None
    reopened = TaskLedger(ledger.database, fixture_root=tmp_path, clock=clock.now)
    published = run(reopened, intent)
    assert published["state"] == "published"
    assert calls == [failed["commit_id"], failed["commit_id"]]
    assert run(reopened, intent) == published and len(calls) == 2
    history = [event["kind"] for event in reopened.history("A02")]
    assert history.count("delivery_commit_created") == history.count("delivery_published") == 1


class FixtureProcessExited(BaseException):
    pass


@pytest.mark.parametrize("boundary", ["commit", "push"])
def test_interruption_after_git_effect_is_reconciled_once(tmp_path, monkeypatch, boundary):
    clock, ledger, delivery, attempt, remote, _ = setup(tmp_path)
    intent = authorize(delivery, attempt)
    method = "write_commit" if boundary == "commit" else "push"
    actual = getattr(FixtureGit, method)
    effects = []

    def interrupted(self, *args):
        result = actual(self, *args)
        effects.append(result)
        if len(effects) == 1:
            raise FixtureProcessExited()
        return result

    monkeypatch.setattr(FixtureGit, method, interrupted)
    with pytest.raises(FixtureProcessExited):
        run(ledger, intent)
    interrupted_state = delivery.get(intent)
    assert interrupted_state["state"] == ("planned" if boundary == "commit" else "committed")
    reopened = TaskLedger(ledger.database, fixture_root=tmp_path, clock=clock.now)
    result = run(reopened, intent)
    assert result["state"] == "published" and result["commit_id"] == interrupted_state["commit_id"]
    assert delivery.git.ref(remote, result["destination"]) == result["commit_id"]
    assert effects == (["created", "reused"] if boundary == "commit" else [None])
    assert sum(item["kind"] == "delivery_published" for item in reopened.history("A02")) == 1


def test_create_only_receiver_rejects_fast_forward_race(tmp_path, monkeypatch):
    _, ledger, delivery, attempt, remote, _ = setup(tmp_path)
    intent = authorize(delivery, attempt)
    def compete(self, repo, target, oid, ref):
        base = self.ref(remote, MAIN)
        self._run(remote, "update-ref", ref, base, ZERO)
        # Exercise the receiver's protection independently of the sender's absent-ref lease.
        with pytest.raises(WorkspaceError) as rejected:
            self._run(repo.common, "push", "--", str(target), f"{oid}:{ref}")
        assert "create-only receiver" in str(rejected.value)
        raise rejected.value

    monkeypatch.setattr(FixtureGit, "push", compete)
    result = run(ledger, intent)
    assert result["state"] == "blocked"
    assert delivery.git.ref(remote, result["destination"]) == result["base"]
    assert result["published_at"] is None


def test_sender_requires_absent_destination_even_if_receiver_hook_is_unavailable(tmp_path, monkeypatch):
    _, ledger, delivery, attempt, remote, _ = setup(tmp_path)
    intent = authorize(delivery, attempt)
    push = FixtureGit.push

    def compete(self, repo, target, oid, ref):
        base = self.ref(remote, MAIN)
        self._run(remote, "update-ref", ref, base, ZERO)
        # Model a receiver hook becoming unavailable after target verification.
        hook = remote / "hooks" / "pre-receive"
        disabled = hook.with_name("pre-receive.review-offline")
        hook.rename(disabled)
        try:
            push(self, repo, target, oid, ref)
        finally:
            disabled.rename(hook)

    monkeypatch.setattr(FixtureGit, "push", compete)
    result = run(ledger, intent)
    assert result["state"] == "blocked"
    assert delivery.git.ref(remote, result["destination"]) == result["base"]
    assert result["published_at"] is None


def test_only_verified_integration_and_reapproval_establish_the_dependent_base(tmp_path):
    clock, ledger, delivery, attempt, remote, primary = setup(tmp_path, dependent=True)
    intent = authorize(delivery, attempt)
    published = run(ledger, intent)
    assert published["state"] == "published"
    tip = published["commit_id"]
    with pytest.raises(ValueError, match="absent from"):
        delivery.record_integration(intent, authority="fixture operator")
    with pytest.raises(ValueError, match="recorded same-project"):
        delivery.approve_baseline("A04", tip, approval_ref="review:integrated-base")
    assert ledger.tasks()[1]["status"] == "waiting_dependency"
    # Fixture stand-in for an independently reviewed integration. The runner never updates main.
    delivery.git._run(remote, "update-ref", MAIN, tip, published["base"])
    assert delivery.record_integration(intent, authority="fixture operator") == tip
    assert ledger.tasks()[1]["status"] == "waiting_dependency"
    delivery.approve_baseline("A04", tip, approval_ref="review:integrated-base")
    assert ledger.tasks()[1]["status"] == "ready"
    assert (primary / "result.txt").read_text(encoding="utf-8") == "baseline"

    class ChecksIntegratedBase(WorkspaceSimulationWorker):
        def _script(self, turn, scenario):
            work = self.account.sessions[turn.session].workspace
            path = self.worktrees.fixture_file(work, "result.txt")
            assert path.read_text(encoding="utf-8") == "READY"
            super()._script(turn, scenario)
            path.write_text("READY\n", encoding="utf-8")

    account = SimulatedQuotaAccount(clock, (UsageWindow(20, (10, 20)),))
    worker = ChecksIntegratedBase(account, ledger.managed.worktrees)

    async def execute():
        try:
            assert await SerialDispatcher(ledger, worker, operation_timeout=40, lease_seconds=120).run_scheduled(
                wait_until=clock.wait_until,
            ) == "idle"
        finally:
            await worker.close()

    asyncio.run(execute())
    dependent = next(item for item in ledger.managed.workspaces() if item["task_id"] == "A04")
    assert dependent["base"] == tip and dependent["lifecycle"] == "candidate"
    assert (primary / "result.txt").read_text(encoding="utf-8") == "baseline"
