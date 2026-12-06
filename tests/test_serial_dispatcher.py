import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
import os
import sqlite3
import subprocess
import sys
from threading import Barrier

import pytest

from devo.codex_adapter import CodexWorker, _MetadataTransport
from devo.dispatcher_demo import run_demo
from devo.serial_dispatcher import SerialDispatcher
from devo.simulated_worker import Scenario, SimulatedWorker
from devo.task_ledger import Project, TaskLedger, TaskSpec, TransitionError
from devo.task_ledger_schema import VERSION
from devo.worker import (
    AccountCapacity, AccountState, EventKind, ExecutionFailure, FailureScope,
    NativeSession, NativeTurn, OutcomeStatus, TerminalOutcome, WorkerEvent,
)


def spec(key, *, project="first", priority=0, approved=True, dependencies=()):
    return TaskSpec(key, project, f"Implement {key}", ("Keep existing callers working.",),
                    priority, f"fixture:approval:{key}" if approved else None, dependencies)


def make_ledger(tmp_path):
    ledger = TaskLedger(tmp_path / "ledger.sqlite3")
    ledger.register_project(Project("first", tmp_path / "project-one"))
    ledger.register_project(Project("second", tmp_path / "project-two", "secondary"))
    return ledger


def snapshot(allowed=True, *, age=0):
    return AccountCapacity(AccountState.HOSTED_ACCOUNT, datetime.now(UTC) - timedelta(seconds=age), allowed)


def statuses(ledger):
    return {task["id"]: task["status"] for task in ledger.tasks()}


def one_claim(ledger, owner="first"):
    claim, reason = ledger.claim(owner, "simulated", snapshot(), lease_seconds=60)
    assert reason == "claimed"
    return claim


def expire_lease(database):
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE leases SET expires_at = 0")


def test_twenty_task_demo_survives_restart_and_finishes_independent_work(tmp_path):
    database = tmp_path / "demo.sqlite3"
    result = asyncio.run(run_demo(database))
    assert result == {
        "submitted": 20,
        "projects": ["catalog", "reporting"],
        "started": 18,
        "unique_starts": 18,
        "status": {
            "completed": 14, "failed": 1, "needs_reconciliation": 1,
            "waiting_decision": 2, "waiting_dependency": 2,
        },
        "decisions": 2,
        "stop_before_reopen": "needs_reconciliation",
        "lease_survived_reopen": True,
        "stop_after_reopen": "idle",
        "slot_held_at_end": False,
    }
    ledger = TaskLedger(database)
    attempts = {row["task_id"]: row for row in ledger.attempts()}
    assert all(row["thread_id"] and row["native_session_id"] and row["turn_id"] for row in attempts.values())
    assert attempts["A04"]["provider_outcome"] == "failed"
    assert attempts["A05"]["provider_outcome"] == "unknown"
    assert attempts["A05"]["phase"] == "stopped"
    assert attempts["A03"]["provider_outcome"] == "interrupted"
    assert attempts["B03"]["provider_outcome"] == "interrupted"
    done = [item["kind"] for item in ledger.history("B06")]
    assert done.index("session_recorded") < done.index("turn_acknowledged")
    assert done.index("provider_terminal") < done.index("simulated_validation") < done.index("simulated_completion")
    assert {row["kind"] for row in ledger.decisions()} == {"input_requested", "approval_requested"}
    with pytest.raises(FileExistsError):
        asyncio.run(run_demo(database))


@pytest.mark.parametrize(("tasks", "message"), [
    ([], "1 and 20"),
    ([spec(str(index)) for index in range(21)], "1 and 20"),
    ([spec("duplicate"), spec("duplicate")], "Duplicate task"),
    ([spec("valid"), spec("bad", dependencies=("missing",))], "Unknown dependency"),
    ([spec("valid"), spec("bad", project="missing")], "Unknown project"),
    ([spec("left", dependencies=("right",)), spec("right", dependencies=("left",))], "cycle"),
    ([spec("self", dependencies=("self",))], "cycle"),
    ([spec("first"), spec("second", dependencies=("first", "first"))], "Duplicate dependencies"),
])
def test_intake_validation_is_atomic(tmp_path, tasks, message):
    ledger = make_ledger(tmp_path)
    with pytest.raises(ValueError, match=message):
        ledger.submit(tasks)
    assert ledger.tasks() == []


def test_intake_preserves_complete_fields_and_supports_prior_dependencies(tmp_path):
    ledger = make_ledger(tmp_path)
    objective = "Full objective α\n" + "step " * 1200
    criteria = ("First requirement\nSecond line", "final criterion é")
    ledger.submit([TaskSpec("parent", "first", objective, criteria, approval_ref="review:parent")])
    ledger.submit([spec("child", dependencies=("parent",))])
    with pytest.raises(ValueError, match="already exists"):
        ledger.submit([spec("parent")])
    rows = TaskLedger(ledger.database).tasks()
    assert rows[0]["objective"] == objective
    assert rows[0]["criteria"] == criteria
    assert rows[1]["status"] == "waiting_dependency"


def test_dependencies_wait_for_both_boundaries_and_unapproved_work_is_skipped(tmp_path):
    ledger = make_ledger(tmp_path)
    ledger.submit([
        spec("new", priority=100, approved=False), spec("child", priority=90, dependencies=("parent",)),
        spec("low", priority=0), spec("parent", priority=10),
    ])

    async def scenario():
        worker = SimulatedWorker()
        try:
            dispatcher = SerialDispatcher(ledger, worker)
            assert await dispatcher.run_until_idle() == "idle"
            assert [label for label, _ in worker.started] == ["parent", "low"]
            assert statuses(ledger) == {
                "new": "unapproved", "child": "waiting_dependency", "low": "candidate", "parent": "candidate",
            }
            parent = worker.started[0][1]
            with pytest.raises(TransitionError, match="validated"):
                ledger.record_simulated_completion(parent, evidence_ref="fixture:premature")
            ledger.record_simulated_validation(parent, passed=True, evidence_ref="fixture:passed")
            assert await dispatcher.run_until_idle() == "idle"
            assert [label for label, _ in worker.started] == ["parent", "low"]
            ledger.record_simulated_completion(parent, evidence_ref="fixture:completed")
            assert await dispatcher.run_until_idle() == "idle"
            assert [label for label, _ in worker.started] == ["parent", "low", "child"]
            low = worker.started[1][1]
            ledger.record_simulated_validation(low, passed=False, evidence_ref="fixture:test-failed")
            assert statuses(ledger)["low"] == "failed"
            with pytest.raises(TransitionError):
                ledger.record_simulated_completion(low, evidence_ref="fixture:invalid")
        finally:
            await worker.close()

    asyncio.run(scenario())


def test_concurrent_initialization_and_claims_use_one_slot(tmp_path):
    database = tmp_path / "ledger.sqlite3"
    entry = Barrier(2, timeout=15)
    with ThreadPoolExecutor(max_workers=2) as pool:
        def open_ledger(_):
            entry.wait()
            return TaskLedger(database)

        first, second = pool.map(open_ledger, (1, 2))
        first.register_project(Project("first", tmp_path / "project-one"))
        first.submit([spec("a"), spec("b")])

        def take(pair):
            connection, owner = pair
            entry.wait()
            return connection.claim(owner, "simulated", snapshot(), lease_seconds=60)

        results = list(pool.map(take, ((first, "A"), (second, "B"))))
    assert sorted(reason for _, reason in results) == ["claimed", "slot_held"]
    assert len(first.attempts()) == 1
    assert sum(value == "running" for value in statuses(second).values()) == 1


_CRASH = """
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from devo.task_ledger import TaskLedger
from devo.worker import AccountCapacity, AccountState, NativeSession, NativeTurn
database, phase = sys.argv[1:]
ledger = TaskLedger(Path(database))
capacity = AccountCapacity(AccountState.HOSTED_ACCOUNT, datetime.now(UTC), True)
claim, reason = ledger.claim("prior-process", "simulated", capacity, lease_seconds=60)
assert reason == "claimed"
if phase != "claimed":
    ledger.begin_dispatch(claim)
if phase in ("session", "acknowledged"):
    session = NativeSession("simulation", "original-thread", "original-session")
    ledger.record_session(claim, session)
if phase == "acknowledged":
    ledger.acknowledge_turn(claim, NativeTurn(session, "original-turn"))
os._exit(73)
"""


@pytest.mark.parametrize("phase", ["claimed", "dispatching", "session", "acknowledged"])
def test_process_termination_preserves_claim_intent_and_acknowledgement(tmp_path, phase):
    ledger = make_ledger(tmp_path)
    ledger.submit([spec("first", priority=10), spec("other")])
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP") if key in os.environ}
    env.update(PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"), PYTHONDONTWRITEBYTECODE="1")
    child = subprocess.run(
        [sys.executable, "-c", _CRASH, str(ledger.database), phase], cwd=tmp_path, env=env,
        capture_output=True, timeout=30,
    )
    assert child.returncode == 73, child.stderr.decode(errors="replace")
    reopened = TaskLedger(ledger.database)
    original, = reopened.attempts()
    assert reopened.active_attempt() == original["id"]
    expire_lease(ledger.database)

    async def scenario():
        worker = SimulatedWorker()
        try:
            dispatcher = SerialDispatcher(reopened, worker)
            stop = await dispatcher.run_until_idle()
            if phase == "claimed":
                assert stop == "idle"
                assert [label for label, _ in worker.started] == ["first", "other"]
                assert len(reopened.attempts()) == 3
                assert "unsubmitted_claim_expired" in [record["kind"] for record in reopened.history("first")]
            else:
                assert stop == "slot_held"
                assert worker.started == []
                assert reopened.attempts()[0]["turn_id"] == ("original-turn" if phase == "acknowledged" else None)
                assert reopened.attempts()[0]["thread_id"] == (
                    "original-thread" if phase in ("session", "acknowledged") else None
                )
                assert statuses(reopened)["first"] == "needs_reconciliation"
                assert reopened.active_attempt() == original["id"]
                with pytest.raises(TransitionError):
                    reopened.confirm_stopped("wrong-attempt", evidence_ref="fixture:observed-exit")
                reopened.confirm_stopped(original["id"], evidence_ref="fixture:observed-child-exit")
                assert await dispatcher.run_until_idle() == "idle"
                assert [label for label, _ in worker.started] == ["other"]
                assert len(reopened.attempts()) == 2
                assert statuses(reopened)["first"] == "needs_reconciliation"
        finally:
            await worker.close()

    asyncio.run(scenario())


def test_owner_of_expired_preintent_claim_cannot_submit_after_replacement(tmp_path):
    ledger = make_ledger(tmp_path)
    ledger.submit([spec("first")])
    original = one_claim(ledger, "old")
    expire_lease(ledger.database)
    replacement = one_claim(TaskLedger(ledger.database), "new")
    assert replacement.task_id == original.task_id and replacement.attempt_id != original.attempt_id
    with pytest.raises(TransitionError):
        ledger.begin_dispatch(original)
    ledger.begin_dispatch(replacement)


def test_interrupt_ack_without_terminal_holds_slot_and_preserves_request(tmp_path):
    ledger = make_ledger(tmp_path)
    ledger.submit([spec("human", priority=10), spec("other")])

    class AcknowledgementOnly(SimulatedWorker):
        async def interrupt(self, turn):
            self.interrupts.append(turn.turn_id)

    async def scenario():
        first = AcknowledgementOnly({"human": Scenario.INPUT})
        other = SimulatedWorker()
        try:
            result = await SerialDispatcher(ledger, first, operation_timeout=0.5).run_until_idle()
            assert result == "needs_reconciliation"
            assert len(first.interrupts) == 1
            assert statuses(ledger)["human"] == "needs_reconciliation"
            request, = ledger.decisions()
            assert request["request_id"] == 1
            assert request["payload"]["questions"][0]["question_id"] == "fixture-question"
            dispatcher = SerialDispatcher(TaskLedger(ledger.database), other)
            assert await dispatcher.run_until_idle() == "slot_held"
            assert other.started == []
            await first.close()
            receipt = first.stop_receipt
            ledger.confirm_stopped(receipt.attempt_id, evidence_ref=receipt.reference)
            assert await dispatcher.run_until_idle() == "idle"
            assert [label for label, _ in other.started] == ["other"]
        finally:
            await first.close()
            await other.close()

    asyncio.run(scenario())


def test_concurrent_dispatchers_do_not_start_a_second_turn(tmp_path):
    ledger = make_ledger(tmp_path)
    ledger.submit([spec("first", priority=10), spec("other")])

    async def scenario():
        turn_sent = asyncio.Event()
        allow_ack = asyncio.Event()

        class PausedAcknowledgement(SimulatedWorker):
            async def start(self, task, *, record_session):
                turn = await super().start(task, record_session=record_session)
                if len(self.started) == 1:
                    turn_sent.set()
                    await allow_ack.wait()
                return turn

        first = PausedAcknowledgement()
        second = SimulatedWorker()
        active = asyncio.create_task(SerialDispatcher(ledger, first).run_until_idle())
        try:
            await asyncio.wait_for(turn_sent.wait(), 5)
            assert await SerialDispatcher(TaskLedger(ledger.database), second).run_until_idle() == "slot_held"
            assert second.started == []
            held, = ledger.attempts()
            assert held["phase"] == "dispatching"
            assert held["thread_id"] and held["turn_id"] is None
            allow_ack.set()
            assert await asyncio.wait_for(active, 10) == "idle"
            assert [label for label, _ in first.started] == ["first", "other"]
            assert len(ledger.attempts()) == 2
        finally:
            allow_ack.set()
            await asyncio.gather(active, return_exceptions=True)
            await first.close()
            await second.close()

    asyncio.run(scenario())


def test_unknown_events_and_unrelated_terminal_notifications_cannot_complete(tmp_path):
    ledger = make_ledger(tmp_path)
    ledger.submit([spec("task")])

    class UnrelatedWorker(SimulatedWorker):
        def _script(self, turn, scenario):
            completed = TerminalOutcome(OutcomeStatus.COMPLETED)
            self._emit(turn, EventKind.UNKNOWN, outcome=completed)
            for thread_id, turn_id, session in (
                ("different-thread", turn.turn_id, None),
                (turn.session.thread_id, "different-turn", None),
                (turn.session.thread_id, turn.turn_id,
                 NativeSession("simulation", turn.session.thread_id, "different-session")),
            ):
                self._events.put_nowait(WorkerEvent(
                    EventKind.TERMINAL, thread_id, turn_id, session=session, outcome=completed,
                ))

    async def scenario():
        worker = UnrelatedWorker()
        try:
            assert await SerialDispatcher(ledger, worker, max_events=5).run_until_idle() == "needs_reconciliation"
            assert statuses(ledger)["task"] == "needs_reconciliation"
            assert ledger.tasks()[0]["reason"] == "event_budget_exhausted"
            assert ledger.active_attempt() is not None
            assert all(item["kind"] != "provider_terminal" for item in ledger.history("task"))
        finally:
            await worker.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("conflict", ["prior_error", "terminal_error"])
def test_contradictory_completion_cannot_release_slot(tmp_path, conflict):
    ledger = make_ledger(tmp_path)
    ledger.submit([spec("task")])

    class Contradictory(SimulatedWorker):
        def _script(self, turn, scenario):
            failure = ExecutionFailure(FailureScope.TASK, "Fixture failure")
            if conflict == "prior_error":
                self._emit(turn, EventKind.ERROR, failure=failure, retrying=False)
                self._terminal(turn, OutcomeStatus.COMPLETED)
            else:
                self._terminal(turn, OutcomeStatus.COMPLETED, failure)

    async def scenario():
        worker = Contradictory()
        try:
            assert await SerialDispatcher(ledger, worker).run_until_idle() == "needs_reconciliation"
            assert statuses(ledger)["task"] == "needs_reconciliation"
            assert ledger.active_attempt() is not None
        finally:
            await worker.close()

    asyncio.run(scenario())


def test_duplicate_decision_requests_are_stored_once(tmp_path):
    ledger = make_ledger(tmp_path)
    ledger.submit([spec("decision")])

    class DuplicateRequest(SimulatedWorker):
        def _script(self, turn, scenario):
            super()._script(turn, scenario)
            super()._script(turn, scenario)

    async def scenario():
        worker = DuplicateRequest({"decision": Scenario.APPROVAL})
        try:
            assert await SerialDispatcher(ledger, worker).run_until_idle() == "idle"
            assert statuses(ledger)["decision"] == "waiting_decision"
            assert len(ledger.decisions()) == len(worker.interrupts) == 1
        finally:
            await worker.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(("capacity", "reason"), [
    (snapshot(None), "capacity_unknown"),
    (snapshot(False), "capacity_blocked"),
    (snapshot(age=3600), "capacity_stale"),
])
def test_capacity_must_be_fresh_and_affirmative(tmp_path, capacity, reason):
    ledger = make_ledger(tmp_path)
    ledger.submit([spec("task")])
    if reason != "capacity_stale":
        # Refresh the observation so collection and execution need not be adjacent.
        capacity = snapshot(capacity.ordinary_usage_allowed)
    assert ledger.claim("owner", "simulated", capacity, lease_seconds=60) == (None, reason)
    assert ledger.attempts() == []


def test_account_capacity_failure_blocks_group_without_blocking_others(tmp_path):
    ledger = make_ledger(tmp_path)
    ledger.submit([spec("quota", priority=10), spec("same-group"), spec("other", project="second")])

    async def scenario():
        worker = SimulatedWorker({"quota": Scenario.CAPACITY})
        other = SimulatedWorker()
        old_capacity = snapshot()
        try:
            assert await SerialDispatcher(ledger, worker).run_until_idle() == "blocked"
            assert [label for label, _ in worker.started] == ["quota"]
            assert ledger.tasks()[0]["reason"] == "account_capacity"
            assert ledger.active_attempt() is None
            assert ledger.claim("old", "simulated", old_capacity, lease_seconds=60) == (None, "account_capacity")
            assert await SerialDispatcher(ledger, other, capacity_group="secondary").run_until_idle() == "idle"
            assert [label for label, _ in other.started] == ["other"]
            assert statuses(ledger)["same-group"] == "ready"
        finally:
            await worker.close()
            await other.close()

    asyncio.run(scenario())


def test_m1_metadata_transport_stays_locked_when_used_by_dispatcher(tmp_path):
    ledger = make_ledger(tmp_path)
    ledger.submit([spec("task")])

    class RecordingConnection:
        available = True

        def __init__(self):
            self.methods = []

        async def request(self, method, params=None):
            self.methods.append(method)
            if method == "account/read":
                return {"account": None, "requiresOpenaiAuth": True}
            if method == "windowsSandbox/readiness":
                return {"status": "notConfigured"}
            pytest.fail(f"Unexpected real-transport method {method}")

    async def scenario():
        connection = RecordingConnection()
        worker = CodexWorker(_MetadataTransport(connection))
        assert await SerialDispatcher(ledger, worker).run_until_idle() == "worker_locked"
        assert connection.methods == ["account/read", "windowsSandbox/readiness"]
        assert ledger.attempts() == []

    asyncio.run(scenario())


def test_foreign_database_is_rejected_and_sqlite_backup_reopens(tmp_path):
    foreign = tmp_path / "legacy.sqlite3"
    with closing(sqlite3.connect(foreign)) as db, db:
        db.execute("CREATE TABLE legacy (marker TEXT)")
        db.execute("INSERT INTO legacy VALUES ('preserved')")
    before = foreign.read_bytes()
    with pytest.raises(ValueError, match="unversioned"):
        TaskLedger(foreign)
    assert foreign.read_bytes() == before

    ledger = make_ledger(tmp_path)
    ledger.submit([spec("backup")])
    backup = tmp_path / "backup.sqlite3"
    with closing(sqlite3.connect(ledger.database)) as source, closing(sqlite3.connect(backup)) as dest:
        assert source.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert source.execute("PRAGMA user_version").fetchone()[0] == VERSION
        source.backup(dest)
    assert statuses(TaskLedger(backup)) == {"backup": "ready"}
    assert TaskLedger(backup).history("backup")[0]["kind"] == "submitted"


def test_ledger_rejects_incorrect_native_ack_and_unrelated_release(tmp_path):
    ledger = make_ledger(tmp_path)
    ledger.submit([spec("task")])
    claim = one_claim(ledger)
    ledger.begin_dispatch(claim)
    session = NativeSession("simulation", "thread", "session")
    ledger.record_session(claim, session)
    wrong_session = NativeSession("simulation", "thread", "other-session")
    with pytest.raises(TransitionError, match="recorded session"):
        ledger.acknowledge_turn(claim, NativeTurn(wrong_session, "turn"))
    ledger.acknowledge_turn(claim, NativeTurn(session, "turn"))
    event = WorkerEvent(EventKind.TERMINAL, "thread", "different-turn",
                        outcome=TerminalOutcome(OutcomeStatus.COMPLETED))
    with pytest.raises(TransitionError, match="acknowledged turn"):
        ledger.finish(claim, event)
    assert ledger.active_attempt() == claim.attempt_id
    assert ledger.attempts()[0]["provider_outcome"] is None


@pytest.mark.parametrize("ending", ["complete", "decision", "missing"])
def test_long_event_stream_preserves_control_events_and_restart_fencing(tmp_path, ending):
    ledger = make_ledger(tmp_path)
    ledger.submit([spec("first", priority=10), spec("second")])

    class LongStream(SimulatedWorker):
        def _script(self, turn, scenario):
            if len(self.started) != 1:
                return super()._script(turn, scenario)
            for index in range(350):
                self._emit(turn, EventKind.PROGRESS if index % 30 == 0 else EventKind.UNKNOWN, text=f"progress {index}")
            self._events.put_nowait(WorkerEvent(
                EventKind.TERMINAL, turn.session.thread_id, "unrelated-turn",
                outcome=TerminalOutcome(OutcomeStatus.COMPLETED),
            ))
            if ending == "complete":
                self._terminal(turn, OutcomeStatus.COMPLETED)
                self._terminal(turn, OutcomeStatus.COMPLETED)
            elif ending == "decision":
                super()._script(turn, Scenario.INPUT)

    async def run():
        first = LongStream()
        other = SimulatedWorker()
        try:
            dispatcher = SerialDispatcher(ledger, first, operation_timeout=2 if ending == "missing" else 20)
            result = await dispatcher.run_until_idle()
            reopened = TaskLedger(ledger.database)
            records = [r for r in reopened.history("first") if r["kind"] == "provider_terminal"]
            if ending == "missing":
                assert result == "needs_reconciliation" and reopened.active_attempt() is not None
                assert await SerialDispatcher(reopened, other).run_until_idle() == "slot_held"
                assert other.started == [] and len(first.started) == 1 and records == []
            else:
                assert result == "idle" and reopened.active_attempt() is None
                assert len(records) == 1 and len(first.started) == 2
                assert statuses(reopened)["first"] == ("candidate" if ending == "complete" else "waiting_decision")
                assert len(reopened.decisions()) == (1 if ending == "decision" else 0)
                assert await SerialDispatcher(reopened, other).run_until_idle() == "idle"
                assert other.started == []
        finally:
            await first.close()
            await other.close()

    asyncio.run(run())

@pytest.mark.parametrize("shutdown", ["failure", "ack_only", "terminal"])
def test_native_timeout_interrupt_drains_only_authoritative_terminal(tmp_path, monkeypatch, shutdown):
    from devo import serial_dispatcher as dispatcher_module

    ledger = make_ledger(tmp_path)
    ledger.submit([spec("first", priority=10), spec("second")])

    class TimedNative(SimulatedWorker):
        def _script(self, turn, scenario):
            if len(self.started) > 1:
                super()._script(turn, scenario)

        async def interrupt(self, turn):
            self.interrupts.append(turn.turn_id)
            if shutdown == "failure":
                raise RuntimeError("interrupt transport failed")
            if shutdown == "terminal":
                self._terminal(turn, OutcomeStatus.COMPLETED)

    monkeypatch.setattr(dispatcher_module, "PilotWorker", TimedNative)

    async def run():
        worker = TimedNative()
        restarted = SimulatedWorker()
        try:
            claim = one_claim(ledger, "timed-native")
            result = await SerialDispatcher(ledger, worker, operation_timeout=2, lease_seconds=6)._execute(claim)
            assert len(worker.interrupts) == 1
            reopened = TaskLedger(ledger.database)
            if shutdown == "terminal":
                assert result == "candidate"
                assert reopened.active_attempt() is None
                assert await SerialDispatcher(reopened, restarted).run_until_idle() == "idle"
                assert [label for label, _ in restarted.started] == ["second"]
            else:
                assert result == "needs_reconciliation" and reopened.active_attempt() is not None
                assert await SerialDispatcher(reopened, restarted).run_until_idle() == "slot_held"
                assert len(worker.started) == 1 and restarted.started == []
        finally:
            await worker.close()
            await restarted.close()

    asyncio.run(run())
