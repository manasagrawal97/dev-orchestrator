"""Run one approved attempt at a time through the M1 worker contract."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
import math
import sqlite3
from uuid import uuid4

from .codex_pilot import PilotWorker
from .task_ledger import Claim, TaskLedger, TransitionError, matches_turn
from .task_worktrees import WorkspaceError
from .worker import (
    AccountState, ApprovalRequest, EventKind, InputRequest, NativeSession, NativeTurn, OutcomeStatus,
    RecoverableWorker, SessionState, TaskRequest, TerminalOutcome, Worker, WorkerAuthenticationError,
    WorkerEvent,
)


class SerialDispatcher:
    def __init__(
        self, ledger: TaskLedger, worker: Worker, *, capacity_group: str = "simulated",
        operation_timeout: float = 20, lease_seconds: float = 60, max_events: int = 8192,
    ) -> None:
        if (
            not math.isfinite(operation_timeout) or not math.isfinite(lease_seconds)
            or not 0 < operation_timeout < lease_seconds
            or type(max_events) is not int or max_events < 1
        ):
            raise ValueError("Require a positive operation timeout, longer lease and bounded event count")
        self.ledger = ledger
        self.worker = worker
        self.capacity_group = capacity_group
        self.operation_timeout = operation_timeout
        self.lease_seconds = lease_seconds
        self.max_events = max_events
        self.owner = uuid4().hex

    async def run_until_idle(self) -> str:
        """Drain eligible work and report what stopped the loop."""
        if isinstance(self.worker, PilotWorker):
            return "worker_locked"
        while True:
            if self.ledger.active_attempt() is not None:
                return "slot_held"
            try:
                async with asyncio.timeout(self.operation_timeout):
                    readiness = await self.worker.readiness()
                    if readiness.execution_blockers:
                        return "worker_locked"
                    if not readiness.available:
                        return "worker_unavailable"
                    capacity = await self.worker.capacity()
            except Exception:
                return "worker_metadata_unavailable"
            claim, reason = self.ledger.claim(
                self.owner, self.capacity_group, capacity, lease_seconds=self.lease_seconds,
            )
            if claim is None:
                return reason
            result = await self._execute(claim)
            if result in ("needs_reconciliation", "blocked", "claim_lost"):
                return result

    async def run_scheduled(
        self, *, wait_until: Callable[[float], Awaitable[None]] | None = None,
        admit: Callable[[sqlite3.Connection], bool] | None = None,
        admit_task: Callable[[sqlite3.Connection, sqlite3.Row], bool] | None = None,
        project: str | None = None,
        after_attempt: Callable[[Claim, str], Awaitable[None]] | None = None,
    ) -> str:
        """Run eligible work and sleep until the next persisted account check."""
        if not isinstance(self.worker, RecoverableWorker):
            return "worker_recovery_unsupported"
        identity = self.worker.capacity_identity
        if identity.provider != "simulation" and (
            not isinstance(self.worker, PilotWorker)
            or not self.worker.scheduled_for(self.ledger, self.capacity_group)
        ):
            return "worker_locked"
        group = self.capacity_group
        while True:
            if self.ledger.active_attempt() is not None:
                return "slot_held"
            if not self.ledger.has_scheduled_work(group):
                return "idle"
            try:
                scheduled = self.ledger.capacity_schedule(group, identity)
            except TransitionError:
                return "capacity_identity_mismatch"
            if scheduled and scheduled.blocker:
                wake = scheduled.next_check_at
                if wake is None:
                    return scheduled.blocker
                if wake > self.ledger.now():
                    if wait_until is None:
                        await asyncio.sleep(max(0.0, wake - self.ledger.now()))
                    else:
                        await wait_until(wake)
                    if self.ledger.now() < wake:
                        return "wait_interrupted"
                    continue

            capacity, error = None, None
            try:
                async with asyncio.timeout(self.operation_timeout):
                    readiness = await self.worker.readiness()
                    if readiness.execution_blockers:
                        return "worker_locked"
                    if readiness.account is AccountState.SIGNED_OUT:
                        error = "authentication_failure"
                    elif not readiness.available:
                        error = "worker_unavailable"
                    elif readiness.account is not AccountState.HOSTED_ACCOUNT:
                        error = "capacity_unknown"
                    else:
                        capacity = await self.worker.capacity()
            except WorkerAuthenticationError:
                error = "authentication_failure"
            except Exception:
                error = "worker_metadata_unavailable"
            try:
                claim, reason = self.ledger.claim_scheduled(
                    self.owner, group, identity, capacity, lease_seconds=self.lease_seconds,
                    metadata_error=error, admit=admit, admit_task=admit_task, project=project,
                )
            except TransitionError:
                return "capacity_identity_mismatch"
            if claim is None:
                if reason in ("capacity_wait", "resume_blocked"):
                    continue
                return reason
            result = await self._execute(claim)
            if after_attempt is not None:
                await after_attempt(claim, result)
            if result in ("needs_reconciliation", "blocked", "claim_lost"):
                return result

    async def _execute(self, claim: Claim) -> str:
        try:
            if self.ledger.managed is not None:
                prepared = self.ledger.managed.prepare(claim)
                if prepared is None:
                    return "workspace_blocked"
                claim = prepared
            if isinstance(self.worker, PilotWorker) and getattr(self.worker, "_release", False):
                from .native_review import job, workspace as review_workspace
                with self.ledger._write() as db:
                    review = job(db, claim.task_id)
                    if review is not None:
                        self.ledger._owned(db, claim, "claimed")
                        path = review_workspace(self.ledger, db, review)
                        db.execute("UPDATE attempts SET workspace=? WHERE id=?", (str(path), claim.attempt_id))
                        claim = replace(claim, workspace=path)
            self.ledger.begin_dispatch(claim)
        except (TransitionError, WorkspaceError):
            return "claim_lost"

        async def record_session(session: NativeSession) -> None:
            self.ledger.record_session(claim, session)

        criteria = "\n".join(f"- {criterion}" for criterion in claim.criteria)
        instructions = f"Task {claim.task_id}\n{claim.objective}\n\nAcceptance criteria\n{criteria}"
        if claim.answers:
            instructions += "\n\nScoped operator answers\n" + "\n".join(claim.answers)
        if isinstance(self.worker, PilotWorker) and claim.task_id in {
            "devo-personal-tasks/M18", "devo-personal-tasks/M19", "devo-personal-tasks/M20",
        }:
            instructions += "\n\nMake the smallest in-scope change. Use targeted checks and summarize briefly."
        task = TaskRequest(claim.attempt_id, claim.workspace, instructions)
        acknowledged = None
        try:
            async with asyncio.timeout(self.operation_timeout):
                if claim.previous is None:
                    turn = await self.worker.start(task, record_session=record_session)
                else:
                    if not isinstance(self.worker, RecoverableWorker):
                        raise TransitionError("Worker does not support native recovery")
                    inspection = await self.worker.inspect_session(claim.previous)
                    if inspection is None or inspection.state is not SessionState.STOPPED:
                        reason = "resume_session_missing" if inspection is None else f"resume_turn_{inspection.state}"
                        self.ledger.mark_uncertain(claim, reason)
                        return "needs_reconciliation"
                    self.ledger.record_resume_inspection(claim, inspection)
                    turn = await self.worker.resume(task, claim.previous.session, record_session=record_session)
                self.ledger.acknowledge_turn(claim, turn)
                acknowledged = turn
                return await self._observe_turn(claim, turn)
        except asyncio.CancelledError:
            self.ledger.mark_uncertain(claim, "dispatcher_cancelled")
            raise
        except TimeoutError:
            if isinstance(self.worker, PilotWorker) and acknowledged is not None:
                # The original lease and turn still own the slot. An interrupt
                # acknowledgement alone never releases it.
                grace = min(20, (self.lease_seconds - self.operation_timeout) / 2)
                try:
                    async with asyncio.timeout(grace):
                        await self.worker.interrupt(acknowledged)
                        return await self._observe_turn(claim, acknowledged, interrupt_sent=True)
                except asyncio.CancelledError:
                    self.ledger.mark_uncertain(claim, "dispatcher_cancelled_during_interrupt")
                    raise
                except Exception:
                    pass
            reason = "worker_timeout"
        except Exception as exc:
            reason = f"worker_or_protocol_error:{type(exc).__name__}"
        self.ledger.mark_uncertain(claim, reason)
        return "needs_reconciliation"

    async def _observe_turn(self, claim: Claim, turn: NativeTurn, *, interrupt_sent: bool = False) -> str:
        failure = None
        loop = asyncio.get_running_loop()
        next_progress = 0.0
        for index in range(self.max_events):
            if index and index % 32 == 0:
                await asyncio.sleep(0)
            event = await self.worker.next_event(timeout=self.operation_timeout)
            if not matches_turn(turn, event) or event.kind is EventKind.UNKNOWN:
                continue
            if event.kind is EventKind.ERROR and event.retrying is not True:
                failure = event.failure or failure
            if event.kind in (EventKind.INPUT_REQUESTED, EventKind.APPROVAL_REQUESTED):
                if not self._valid_decision(event):
                    self.ledger.mark_uncertain(claim, "malformed_decision")
                    return "needs_reconciliation"
                self.ledger.observe(claim, event)
                if not interrupt_sent:
                    await self.worker.interrupt(turn)
                    interrupt_sent = True
            elif event.kind is EventKind.TERMINAL:
                outcome = event.outcome
                if (
                    failure is not None and isinstance(outcome, TerminalOutcome)
                    and outcome.failure is None and outcome.status in (OutcomeStatus.FAILED, OutcomeStatus.INTERRUPTED)
                ):
                    event = replace(event, outcome=TerminalOutcome(outcome.status, failure))
                if isinstance(self.worker, PilotWorker) and getattr(self.worker, "_release", False):
                    return self.ledger.finish(claim, event, review_text=self.worker.review_text(turn))
                return self.ledger.finish(claim, event)
            elif event.kind is EventKind.PROGRESS and isinstance(self.worker, PilotWorker):
                # Progress deltas can dominate a long native turn. Keep the
                # activity feed bounded while persisting every control event.
                now = loop.time()
                if now >= next_progress:
                    self.ledger.observe(claim, event)
                    next_progress = now + 0.5
            else:
                self.ledger.observe(claim, event)
        self.ledger.mark_uncertain(claim, "event_budget_exhausted")
        return "needs_reconciliation"

    @staticmethod
    def _valid_decision(event: WorkerEvent) -> bool:
        expected = InputRequest if event.kind is EventKind.INPUT_REQUESTED else ApprovalRequest
        return type(event.request_id) in (str, int) and isinstance(event.decision, expected)
