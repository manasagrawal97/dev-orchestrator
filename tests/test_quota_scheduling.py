import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from devo.codex_adapter import CodexWorker, _MetadataTransport
from devo.quota_demo import run_demo
from devo.quota_simulation import QuotaSimulationWorker, SimulatedQuotaAccount, SimulationClock, UsageWindow
from devo.serial_dispatcher import SerialDispatcher
from devo.task_ledger import Project, TaskLedger, TaskSpec
from devo.task_ledger_schema import MIGRATION_2, SCHEMA, VERSION
from devo.worker import (
    AccountCapacity, AccountState, CapacityIdentity, EventKind, ExecutionFailure, FailureScope,
    NativeSession, NativeTurn, OutcomeStatus, QuotaBucket, QuotaWindow, SessionInspection, SessionState,
)


def ledger_with_tasks(tmp_path, clock, count=1):
    ledger = TaskLedger(tmp_path / "quota.sqlite3", clock=clock.now)
    ledger.register_project(Project("fixture", tmp_path / "inert"))
    ledger.submit([
        TaskSpec(f"A{index:02}", "fixture", f"Objective {index}", ("Keep approved scope.",),
                 approval_ref=f"review:{index}")
        for index in range(1, count + 1)
    ])
    return ledger


def snapshot(clock, identity, *, ordinary, percent=10, delays=(None, None), age=0):
    now = clock.now()
    buckets = tuple(
        QuotaBucket(name, name, QuotaWindow(percent, None,
                    datetime.fromtimestamp(now + delay, UTC) if delay is not None else None),
                    None, True if percent >= 100 else None, False)
        for name, delay in zip(("interactive", "account"), delays)
    )
    return AccountCapacity(AccountState.HOSTED_ACCOUNT, datetime.fromtimestamp(now - age, UTC),
                           ordinary, buckets, identity)


async def pause_initial_wait(_wake):
    pass


def test_demo_runs_three_usage_windows_with_two_original_session_resumes(tmp_path):
    database = tmp_path / "demo.sqlite3"
    result = asyncio.run(run_demo(database))
    assert result["windows_used"] == [1, 2, 3]
    assert result["submitted"] == 20
    assert result["starts"] == result["unique_tasks_started"] == 18
    assert result["resumes"] == 2 and result["turns_recorded"] == 20
    assert result["wake_survived_reopen"]
    assert result["status"] == {
        "completed": 14, "failed": 1, "needs_reconciliation": 1,
        "waiting_decision": 2, "waiting_dependency": 2,
    }
    assert result["slot_held"] and result["stop"] == "needs_reconciliation"
    timeline = result["timeline"]
    wakes = [event["wake"] - result["clock_started_at"] for event in timeline if event["event"] == "wait"]
    assert wakes == [47, 62, 139]
    assert result["decisions"] == 2
    ledger = TaskLedger(database)
    attempts = {attempt["id"]: attempt for attempt in ledger.attempts()}
    observations = {item["id"]: item for item in ledger.capacity_observations("simulated")}
    interruptions = [item for item in observations.values() if item["blocker"] == "account_capacity"]
    assert any(item["snapshot"] and len(item["snapshot"]["buckets"]) == 2 for item in interruptions)
    for attempt in (item for item in attempts.values() if item["previous_attempt_id"]):
        previous = attempts[attempt["previous_attempt_id"]]
        assert attempt["task_id"] == previous["task_id"]
        assert attempt["thread_id"] == previous["thread_id"]
        assert attempt["native_session_id"] == previous["native_session_id"]
        assert attempt["turn_id"] != previous["turn_id"]
        assert attempt["workspace"] == previous["workspace"]
        assert attempt["approval_ref"] == previous["approval_ref"]
        assert previous["provider_outcome"] == "interrupted"
        assert observations[attempt["capacity_observation_id"]]["state"] == "available"
        assert observations[attempt["capacity_observation_id"]]["id"] > previous["capacity_observation_id"]
    assert {item["task_id"] for item in attempts.values() if item["previous_attempt_id"]} == {"A03", "A08"}


@pytest.mark.parametrize(("condition", "expected"), [
    ("missing_resets", "account_capacity"),
    ("expired_resets", "account_capacity"),
    ("contradictory", "capacity_conflict"),
    ("stale", "capacity_stale"),
    ("unknown", "capacity_unknown"),
    ("unavailable", "worker_metadata_unavailable"),
])
def test_unknown_and_inconsistent_telemetry_have_only_bounded_rechecks(tmp_path, condition, expected):
    clock = SimulationClock()
    ledger = ledger_with_tasks(tmp_path, clock)
    account = SimulatedQuotaAccount(clock, (UsageWindow(10, (15, 30)),))
    waits = []

    class UnavailableWorker(QuotaSimulationWorker):
        async def capacity(self):
            self.account.capacity_reads += 1
            if condition == "unavailable":
                raise OSError("Fixture metadata failed")
            if condition == "stale":
                return snapshot(clock, self.capacity_identity, ordinary=True, age=61)
            if condition == "unknown":
                return snapshot(clock, self.capacity_identity, ordinary=None)
            return snapshot(clock, self.capacity_identity, ordinary=condition == "contradictory", percent=100,
                            delays=(-1, -10) if condition == "expired_resets" else (None, None))

    async def scenario():
        worker = UnavailableWorker(account)
        async def wait(when):
            waits.append(when - clock.now())
            await clock.wait_until(when)
        try:
            dispatcher = SerialDispatcher(ledger, worker)
            assert await dispatcher.run_scheduled(wait_until=wait) == expected
            assert await dispatcher.run_scheduled(wait_until=wait) == expected
        finally:
            await worker.close()
        assert worker.started == []

    asyncio.run(scenario())
    assert waits == [15, 30, 60]
    assert account.capacity_reads == 4
    assert ledger.attempts() == []
    row = ledger.capacity_schedule("simulated", account.identity)
    assert row.rechecks == 3 and row.next_check_at is None


def test_eligibility_must_be_observed_after_latest_applicable_reset(tmp_path):
    clock = SimulationClock()
    ledger = ledger_with_tasks(tmp_path, clock)
    identity = CapacityIdentity("simulation", "same-account")
    scope = "simulated"
    blocked = snapshot(clock, identity, ordinary=False, percent=100, delays=(20, 50))
    assert ledger.claim_scheduled("one", scope, identity, blocked, lease_seconds=60) == (None, "capacity_wait")
    scheduled = ledger.capacity_schedule(scope, identity)
    assert scheduled.next_check_at == clock.now() + 52
    clock.value += 25
    affirmative = snapshot(clock, identity, ordinary=True)
    # Even a fresh-looking response cannot preempt the saved later reset.
    assert ledger.claim_scheduled("two", scope, identity, affirmative, lease_seconds=60) == (None, "capacity_wait")
    clock.value += 27
    assert ledger.claim_scheduled("two", scope, identity, affirmative, lease_seconds=60) == (None, "capacity_wait")
    assert ledger.capacity_schedule(scope, identity).blocker == "capacity_stale"
    clock.value += 30
    incomplete = replace(snapshot(clock, identity, ordinary=True), buckets=affirmative.buckets[:1])
    assert ledger.claim_scheduled("three", scope, identity, incomplete, lease_seconds=60) == (None, "capacity_wait")
    assert ledger.capacity_schedule(scope, identity).blocker == "capacity_unknown"
    clock.value = ledger.capacity_schedule(scope, identity).next_check_at
    complete = snapshot(clock, identity, ordinary=True)
    claim, reason = ledger.claim_scheduled("four", scope, identity, complete, lease_seconds=60)
    assert reason == "claimed" and claim.previous is None
    assert ledger.claim_scheduled("other", scope, identity, complete, lease_seconds=60) == (None, "slot_held")


def test_untrusted_capacity_account_cannot_authorize_any_turn(tmp_path):
    clock = SimulationClock()
    ledger = ledger_with_tasks(tmp_path, clock)
    actual = CapacityIdentity("simulation", "actual")
    wrong = CapacityIdentity("simulation", "different")
    claim, reason = ledger.claim_scheduled(
        "owner", "simulated", actual, snapshot(clock, wrong, ordinary=True), lease_seconds=60,
    )
    assert claim is None and reason == "capacity_identity_mismatch"
    assert ledger.attempts() == []


def test_authentication_and_security_fail_closed(tmp_path):
    clock = SimulationClock()
    auth = ledger_with_tasks(tmp_path, clock)
    account = SimulatedQuotaAccount(clock, (UsageWindow(10, (20, 40)),))

    class SignedOut(QuotaSimulationWorker):
        async def readiness(self):
            return replace(await super().readiness(), account=AccountState.SIGNED_OUT)

    async def auth_check():
        worker = SignedOut(account)
        try:
            assert await SerialDispatcher(auth, worker).run_scheduled() == "authentication_failure"
            assert account.capacity_reads == 0 and not worker.started
        finally:
            await worker.close()

    asyncio.run(auth_check())
    assert auth.capacity_schedule("simulated", account.identity).next_check_at is None

    other = tmp_path / "separate"
    other.mkdir()
    security = ledger_with_tasks(other, clock)

    class SecurityFailure(QuotaSimulationWorker):
        def _script(self, turn, scenario):
            self._terminal(turn, OutcomeStatus.FAILED,
                           ExecutionFailure(FailureScope.SECURITY, "Fixture policy rejection"))

    async def security_check():
        worker = SecurityFailure(account)
        dispatcher = SerialDispatcher(security, worker)
        try:
            assert await dispatcher.run_scheduled() == "blocked"
            assert await dispatcher.run_scheduled() == "idle"
            assert len(worker.started) == 1
        finally:
            await worker.close()

    asyncio.run(security_check())
    assert security.tasks()[0]["reason"] == "security_violation"


@pytest.mark.parametrize("bad_inspection", ["missing", "active", "unknown", "workspace", "session", "account", "turn"])
def test_resume_requires_exact_verified_stopped_session(tmp_path, bad_inspection):
    clock = SimulationClock()
    ledger = ledger_with_tasks(tmp_path, clock, count=2)
    account = SimulatedQuotaAccount(clock, (UsageWindow(0, (5, 10)), UsageWindow(10, (10, 20))))

    class WrongInspection(QuotaSimulationWorker):
        async def inspect_session(self, turn):
            evidence = await super().inspect_session(turn)
            if bad_inspection == "missing":
                return None
            if bad_inspection == "active":
                return replace(evidence, state=SessionState.ACTIVE)
            if bad_inspection == "unknown":
                return replace(evidence, state=SessionState.UNKNOWN)
            if bad_inspection == "workspace":
                return replace(evidence, workspace=tmp_path / "other")
            if bad_inspection == "session":
                session = replace(turn.session, session_id="wrong")
                return replace(evidence, turn=replace(turn, session=session))
            if bad_inspection == "account":
                return replace(evidence, identity=CapacityIdentity("simulation", "different-account"))
            return replace(evidence, turn=replace(turn, turn_id="different"))

    async def scenario():
        first = QuotaSimulationWorker(account)
        try:
            assert await SerialDispatcher(ledger, first).run_scheduled(wait_until=pause_initial_wait) == "wait_interrupted"
        finally:
            await first.close()
        replacement_ledger = TaskLedger(ledger.database, clock=clock.now)
        second = WrongInspection(account)
        try:
            dispatcher = SerialDispatcher(replacement_ledger, second)
            assert await dispatcher.run_scheduled(wait_until=clock.wait_until) == "needs_reconciliation"
            assert second.started == []
            assert await dispatcher.run_scheduled(wait_until=clock.wait_until) == "slot_held"
        finally:
            await second.close()

    asyncio.run(scenario())
    old, resume = ledger.attempts()
    assert old["phase"] == "stopped" and old["provider_outcome"] == "interrupted"
    assert resume["phase"] == "reconciliation" and resume["previous_attempt_id"] == old["id"]
    assert resume["turn_id"] is None
    assert [task["status"] for task in ledger.tasks()] == ["needs_reconciliation", "ready"]


@pytest.mark.parametrize("change", ["objective", "revoked_approval"])
def test_changed_scope_or_revoked_approval_cannot_resume(tmp_path, change):
    clock = SimulationClock()
    ledger = ledger_with_tasks(tmp_path, clock)
    account = SimulatedQuotaAccount(clock, (UsageWindow(0, (5, 10)), UsageWindow(10, (10, 20))))

    async def scenario():
        worker = QuotaSimulationWorker(account)
        try:
            dispatcher = SerialDispatcher(ledger, worker)
            assert await dispatcher.run_scheduled(wait_until=pause_initial_wait) == "wait_interrupted"
            with closing(sqlite3.connect(ledger.database)) as db, db:
                if change == "objective":
                    db.execute("UPDATE tasks SET objective = 'Unapproved edit to scope'")
                else:
                    db.execute("UPDATE tasks SET approval_ref = NULL")
            assert await dispatcher.run_scheduled(wait_until=clock.wait_until) == "idle"
            assert len(worker.started) == 1
        finally:
            await worker.close()

    asyncio.run(scenario())
    assert len(ledger.attempts()) == 1
    assert ledger.active_attempt() is None


def test_conflicting_security_and_quota_evidence_never_authorizes_resume(tmp_path):
    clock = SimulationClock()
    ledger = ledger_with_tasks(tmp_path, clock)
    account = SimulatedQuotaAccount(clock, (UsageWindow(10, (5, 10)),))

    class Conflicting(QuotaSimulationWorker):
        def _script(self, turn, scenario):
            self._emit(turn, EventKind.ERROR, retrying=False,
                       failure=ExecutionFailure(FailureScope.SECURITY, "Fixture policy rejection"))
            self._terminal(turn, OutcomeStatus.INTERRUPTED,
                           ExecutionFailure(FailureScope.ACCOUNT_CAPACITY, "Contradictory fixture report"))

    async def scenario():
        worker = Conflicting(account)
        try:
            assert await SerialDispatcher(ledger, worker).run_scheduled(
                wait_until=clock.wait_until,
            ) == "needs_reconciliation"
            assert len(worker.started) == 1
        finally:
            await worker.close()

    asyncio.run(scenario())
    assert ledger.active_attempt() is not None
    assert ledger.attempts()[0]["retryable_quota"] == 0


def test_resume_limit_is_two_per_task_and_preserves_attempt_chain(tmp_path):
    clock = SimulationClock()
    ledger = ledger_with_tasks(tmp_path, clock)
    account = SimulatedQuotaAccount(clock, (UsageWindow(0, (5, 10)),) * 3)

    async def scenario():
        worker = QuotaSimulationWorker(account)
        try:
            assert await SerialDispatcher(ledger, worker).run_scheduled(wait_until=clock.wait_until) == "idle"
        finally:
            await worker.close()

    asyncio.run(scenario())
    attempts = ledger.attempts()
    assert len(attempts) == 3 and len({attempt["thread_id"] for attempt in attempts}) == 1
    assert attempts[1]["previous_attempt_id"] == attempts[0]["id"]
    assert attempts[2]["previous_attempt_id"] == attempts[1]["id"]
    assert ledger.tasks()[0]["reason"] == "resume_limit"
    assert ledger.active_attempt() is None


def test_resume_disconnect_does_not_relaunch_after_lease_expiry(tmp_path):
    clock = SimulationClock()
    ledger = ledger_with_tasks(tmp_path, clock, count=2)
    account = SimulatedQuotaAccount(clock, (UsageWindow(0, (5, 10)), UsageWindow(10, (10, 20))))

    class DropAck(QuotaSimulationWorker):
        async def resume(self, task, session, *, record_session):
            await super().resume(task, session, record_session=record_session)
            raise ConnectionError("Simulated disconnect after turn submission")

    async def scenario():
        worker = DropAck(account)
        competitor = QuotaSimulationWorker(account)
        try:
            assert await SerialDispatcher(ledger, worker).run_scheduled(wait_until=clock.wait_until) == "needs_reconciliation"
            assert len(worker.started) == 2
            clock.value += 120
            reopened = TaskLedger(ledger.database, clock=clock.now)
            dispatcher = SerialDispatcher(reopened, competitor)
            assert await dispatcher.run_scheduled(wait_until=clock.wait_until) == "slot_held"
            assert competitor.started == []
            assert len(reopened.attempts()) == 2
            await worker.close()
            receipt = worker.stop_receipt
            reopened.confirm_stopped(receipt.attempt_id, evidence_ref=receipt.reference)
            assert await dispatcher.run_scheduled(wait_until=clock.wait_until) == "idle"
            assert [key for key, _ in competitor.started] == ["A02"]
        finally:
            await worker.close()
            await competitor.close()

    asyncio.run(scenario())
    assert ledger.tasks()[0]["status"] == "needs_reconciliation"


_EXIT_DURING_WAIT = """
import asyncio
from dataclasses import asdict
import json
import os
from pathlib import Path
import sys
from devo.quota_simulation import QuotaSimulationWorker, SimulatedQuotaAccount, SimulationClock, UsageWindow
from devo.serial_dispatcher import SerialDispatcher
from devo.task_ledger import TaskLedger

db, evidence = map(Path, sys.argv[1:])
clock = SimulationClock()
ledger = TaskLedger(db, clock=clock.now)
account = SimulatedQuotaAccount(clock, (UsageWindow(1, (15, 35)),))
worker = QuotaSimulationWorker(account)
async def wait(wake):
    interrupted = ledger.attempts()[-1]
    record = next(item for item in account.sessions.values() if item.turn.turn_id == interrupted["turn_id"])
    assert record.state == "stopped"
    evidence.write_text(json.dumps({"wake": wake, "inspection": asdict(record)}, default=str), encoding="utf-8")
    os._exit(76)
asyncio.run(SerialDispatcher(ledger, worker).run_scheduled(wait_until=wait))
"""


def test_process_exit_during_wait_recovers_persisted_schedule(tmp_path):
    clock = SimulationClock()
    ledger = ledger_with_tasks(tmp_path, clock, count=2)
    proof_file = tmp_path / "simulated-provider-evidence.json"
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP") if key in os.environ}
    env.update(PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"), PYTHONDONTWRITEBYTECODE="1")
    child = subprocess.run([sys.executable, "-c", _EXIT_DURING_WAIT, str(ledger.database), str(proof_file)],
                           cwd=tmp_path, env=env, capture_output=True, timeout=30)
    assert child.returncode == 76, child.stderr.decode(errors="replace")
    proof = json.loads(proof_file.read_text(encoding="utf-8"))
    record = proof["inspection"]
    session = NativeSession(**record["turn"]["session"])
    account = SimulatedQuotaAccount(clock, (UsageWindow(50, (20, 30)),))
    account.sessions[session] = SessionInspection(
        NativeTurn(session, record["turn"]["turn_id"]), Path(record["workspace"]),
        CapacityIdentity(**record["identity"]), SessionState(record["state"]),
    )
    reopened = TaskLedger(ledger.database, clock=clock.now)
    wake = reopened.capacity_schedule("simulated", account.identity).next_check_at
    assert wake == proof["wake"] == clock.now() + 37

    async def scenario():
        worker = QuotaSimulationWorker(account)
        async def wait(scheduled):
            assert scheduled == wake
            assert not worker.started and account.capacity_reads == 0
            await clock.wait_until(scheduled)
        try:
            assert await SerialDispatcher(reopened, worker).run_scheduled(wait_until=wait) == "idle"
            assert [key for key, _ in worker.started] == ["A02"]
        finally:
            await worker.close()

    asyncio.run(scenario())
    first, interrupted, resumed = reopened.attempts()
    assert first["task_id"] == "A01"
    assert resumed["previous_attempt_id"] == interrupted["id"]
    assert resumed["thread_id"] == interrupted["thread_id"] and resumed["turn_id"] != interrupted["turn_id"]


def test_real_transport_stays_locked_on_both_dispatcher_entry_points(tmp_path):
    ledger = ledger_with_tasks(tmp_path, SimulationClock())

    class MetadataOnly:
        available = True

        def __init__(self):
            self.methods = []

        async def request(self, method, params=None):
            self.methods.append(method)
            if method == "account/read":
                return {"account": None, "requiresOpenaiAuth": True}
            if method == "windowsSandbox/readiness":
                return {"status": "notConfigured"}
            pytest.fail(f"Unexpected Codex RPC {method}")

    async def scenario():
        connection = MetadataOnly()
        worker = CodexWorker(_MetadataTransport(connection))
        dispatcher = SerialDispatcher(ledger, worker)
        assert await dispatcher.run_scheduled() == "worker_recovery_unsupported"
        assert connection.methods == []
        assert await dispatcher.run_until_idle() == "worker_locked"
        assert connection.methods == ["account/read", "windowsSandbox/readiness"]
        assert ledger.attempts() == []

    asyncio.run(scenario())


def test_migrating_a_version_one_database_preserves_existing_work(tmp_path):
    database = tmp_path / "from-m2.sqlite3"
    clock = SimulationClock()
    with closing(sqlite3.connect(database)) as db, db:
        db.executescript(SCHEMA)
        db.execute("PRAGMA application_id = 0x4445564F")
        db.execute("PRAGMA user_version = 1")
        db.execute("INSERT INTO projects VALUES ('fixture', ?, 'simulated', ?)", (str(tmp_path), clock.now()))
        db.execute("""
            INSERT INTO tasks (id, project_id, objective, criteria, priority, approval_ref, status, created_at, updated_at)
            VALUES ('prior', 'fixture', 'M2 task', '["complete criterion"]', 1, 'fixture:approval', 'pending', ?, ?)
        """, (clock.now(), clock.now()))
        db.execute("INSERT INTO attempts (id, task_id, phase, created_at, updated_at) VALUES ('prior-attempt', 'prior', 'stopped', ?, ?)",
                   (clock.now(), clock.now()))
    ledger = TaskLedger(database, clock=clock.now)
    assert ledger.tasks()[0]["criteria"] == ("complete criterion",)
    assert ledger.attempts()[0]["id"] == "prior-attempt" and ledger.attempts()[0]["previous_attempt_id"] is None
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == VERSION
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("reset_delay", [None, 40])
def test_partial_exhaustion_is_preserved_across_reopening(tmp_path, reset_delay):
    clock = SimulationClock()
    scope = "simulated"
    identity = CapacityIdentity("simulation", "partial")
    good = snapshot(clock, identity, ordinary=True)
    ledger = TaskLedger(tmp_path / "reopened.sqlite3", clock=clock.now)
    ledger.register_project(Project("fixture", tmp_path / "inert"))
    assert ledger.claim_scheduled("seed", scope, identity, good, lease_seconds=60) == (None, "idle")
    ledger.submit([TaskSpec("A01", "fixture", "Partial quota", ("Check all windows.",), approval_ref="review")])
    clock.value += 1
    partial = snapshot(clock, identity, ordinary=False, percent=100, delays=(reset_delay, None))
    weekly = replace(partial.buckets[0], bucket_id="weekly")
    partial = replace(partial, buckets=(weekly,))
    assert ledger.claim_scheduled("one", scope, identity, partial, lease_seconds=60) == (None, "capacity_wait")
    evidence = ledger.capacity_observations(scope)[-1]
    assert evidence["snapshot"]["buckets"][0]["bucket_id"] == "weekly"
    assert evidence["state"] == "exhausted"
    ledger = TaskLedger(ledger.database, clock=clock.now)
    expected_wait = 15 if reset_delay is None else 42
    assert ledger.capacity_schedule(scope, identity).next_check_at == clock.now() + expected_wait
    clock.value += expected_wait
    incomplete = snapshot(clock, identity, ordinary=True)
    assert ledger.claim_scheduled("two", scope, identity, incomplete, lease_seconds=60) == (None, "capacity_wait")
    assert ledger.attempts() == []
    clock.value = ledger.capacity_schedule(scope, identity).next_check_at
    complete = snapshot(clock, identity, ordinary=True)
    cleared = replace(weekly, primary=QuotaWindow(20, None, None), limit_reached=False)
    admitted, reason = ledger.claim_scheduled(
        "three", scope, identity, replace(complete, buckets=(*complete.buckets, cleared)), lease_seconds=60,
    )
    assert reason == "claimed" and admitted.task_id == "A01"


def test_out_of_order_positive_cannot_clear_partial_window(tmp_path):
    clock = SimulationClock()
    ledger = ledger_with_tasks(tmp_path, clock)
    identity = CapacityIdentity("simulation", "ordered")
    clock.value += 25
    negative = snapshot(clock, identity, ordinary=False, percent=100, delays=(None, None))
    assert ledger.claim_scheduled("one", "simulated", identity, negative, lease_seconds=60) == (None, "capacity_wait")
    clock.value += 15
    earlier = snapshot(clock, identity, ordinary=True, age=16)
    assert ledger.claim_scheduled("two", "simulated", identity, earlier, lease_seconds=60) == (None, "capacity_wait")
    assert ledger.capacity_schedule("simulated", identity).blocker == "capacity_stale"
    assert ledger.attempts() == []


@pytest.mark.parametrize("condition", ["during_budget", "after_budget", "authentication_blocked"])
def test_authoritative_window_retirement_can_restore_eligibility(tmp_path, condition):
    clock = SimulationClock()
    ledger = ledger_with_tasks(tmp_path, clock)
    identity = CapacityIdentity("simulation", "retirement")
    negative = snapshot(clock, identity, ordinary=False, percent=100)
    assert ledger.claim_scheduled("one", "simulated", identity, negative, lease_seconds=60) == (None, "capacity_wait")
    if condition != "during_budget":
        for check in range(3):
            clock.value = ledger.capacity_schedule("simulated", identity).next_check_at
            negative = snapshot(clock, identity, ordinary=False, percent=100)
            error = "authentication_failure" if check == 2 and condition == "authentication_blocked" else None
            ledger.claim_scheduled("one", "simulated", identity, negative, lease_seconds=60, metadata_error=error)
        assert ledger.capacity_schedule("simulated", identity).next_check_at is None
        clock.value += 1
    else:
        clock.value += 15
    positive = snapshot(clock, identity, ordinary=True)
    positive = replace(positive, buckets=positive.buckets[:1], retired_windows=(("account", "primary"),))
    claim, reason = ledger.claim_scheduled("two", "simulated", identity, positive, lease_seconds=60)
    if condition == "authentication_blocked":
        assert claim is None and reason == "authentication_failure"
    else:
        assert reason == "claimed" and claim.task_id == "A01"


def test_partial_restriction_cannot_move_between_accounts(tmp_path):
    clock = SimulationClock()
    ledger = ledger_with_tasks(tmp_path, clock)
    first = CapacityIdentity("simulation", "first")
    second = CapacityIdentity("simulation", "second")
    restricted = snapshot(clock, first, ordinary=False, percent=100)
    assert ledger.claim_scheduled("one", "simulated", first, restricted, lease_seconds=60) == (None, "capacity_wait")
    clock.value += 15
    wrong = snapshot(clock, second, ordinary=True)
    assert ledger.claim_scheduled("two", "simulated", first, wrong, lease_seconds=60) == (None, "capacity_identity_mismatch")
    assert ledger.claim_scheduled("two", "other-group", second, wrong, lease_seconds=60) == (None, "idle")
    assert ledger.capacity_schedule("other-group", second).state == "available"
    assert ledger.capacity_schedule("simulated", first).state == "unknown"
    assert ledger.attempts() == []


def test_v2_migration_parks_groups_with_lost_partial_history(tmp_path):
    database = tmp_path / "legacy-v2.sqlite3"
    with closing(sqlite3.connect(database)) as db, db:
        db.executescript(SCHEMA + MIGRATION_2)
        db.execute("PRAGMA application_id = 0x4445564F")
        db.execute("PRAGMA user_version = 2")
        db.execute("INSERT INTO capacity (group_id, observed_at, state, provider, account_scope) VALUES ('simulated', 1, 'available', 'simulation', 'fixture')")
        db.execute("""
            INSERT INTO capacity_observations (group_id, checked_at, state, blocker, next_check_at, rechecks)
            VALUES ('simulated', 1, 'exhausted', 'account_capacity', 16, 0)
        """)
    ledger = TaskLedger(database)
    schedule = ledger.capacity_schedule("simulated", CapacityIdentity("simulation", "fixture"))
    assert schedule.blocker == "capacity_history_incomplete" and schedule.next_check_at is None
