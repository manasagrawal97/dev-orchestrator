"""Local fixture worker. Outcomes are scripted and workspaces are inert."""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from .worker import (
    AccountCapacity, AccountState, ApprovalKind, ApprovalRequest, EventKind, ExecutionFailure,
    FailureScope, InputQuestion, InputRequest, NativeSession, NativeTurn, OutcomeStatus,
    RecordSession, TaskRequest, TerminalOutcome, WorkerCapabilities, WorkerEvent, WorkerReadiness,
)


class Scenario(StrEnum):
    SUCCESS = "success"
    INPUT = "input"
    APPROVAL = "approval"
    FAILURE = "failure"
    UNCERTAIN = "uncertain"
    CAPACITY = "capacity"


@dataclass(frozen=True)
class SimulatedStop:
    attempt_id: str
    reference: str


class SimulatedWorker:
    def __init__(
        self, scenarios: Mapping[str, Scenario] | None = None, *, allowed: bool | None = True,
    ) -> None:
        self.scenarios = dict(scenarios or {})
        self.allowed = allowed
        self.started: list[tuple[str, str]] = []
        self.interrupts: list[str] = []
        self._active: NativeTurn | None = None
        self._closed = False
        self._events: asyncio.Queue[WorkerEvent] = asyncio.Queue()
        self.stop_receipt: SimulatedStop | None = None

    @property
    def capabilities(self) -> WorkerCapabilities:
        return WorkerCapabilities(
            account_capacity=True, native_resume=False, interruption=True,
            user_input=True, approvals=True,
        )

    async def readiness(self) -> WorkerReadiness:
        return WorkerReadiness(not self._closed, "simulation", AccountState.HOSTED_ACCOUNT, None, ())

    async def capacity(self) -> AccountCapacity:
        return AccountCapacity(AccountState.HOSTED_ACCOUNT, datetime.now(UTC), self.allowed)

    async def start(self, task: TaskRequest, *, record_session: RecordSession) -> NativeTurn:
        if self._closed or self._active is not None:
            raise RuntimeError("Simulated worker is unavailable")
        label = task.instructions.split("\n", 1)[0].removeprefix("Task ")
        session = NativeSession("simulation", f"thread-{task.correlation_id}", f"session-{task.correlation_id}")
        await record_session(session)
        turn = NativeTurn(session, f"turn-{task.correlation_id}")
        self._active = turn
        self.started.append((label, task.correlation_id))
        self._emit(turn, EventKind.TURN_STARTED)
        self._script(turn, self.scenarios.get(label, Scenario.SUCCESS))
        return turn

    def _script(self, turn: NativeTurn, scenario: Scenario) -> None:
        if scenario is Scenario.INPUT:
            question = InputQuestion("fixture-question", "Product choice", "Choose the default format.",
                                     True, False, ())
            self._emit(turn, EventKind.INPUT_REQUESTED, request_id=1,
                       decision=InputRequest((question,), True, None))
        elif scenario is Scenario.APPROVAL:
            self._emit(turn, EventKind.APPROVAL_REQUESTED, request_id="permission-1",
                       decision=ApprovalRequest(ApprovalKind.PERMISSIONS, "Fixture asks for more scope"))
        elif scenario is Scenario.UNCERTAIN:
            self._terminal(turn, OutcomeStatus.UNKNOWN)
        elif scenario is Scenario.CAPACITY:
            self.allowed = False
            self._terminal(turn, OutcomeStatus.FAILED,
                           ExecutionFailure(FailureScope.ACCOUNT_CAPACITY, "Fixture account exhausted"))
        elif scenario is Scenario.FAILURE:
            self._terminal(turn, OutcomeStatus.FAILED,
                           ExecutionFailure(FailureScope.TASK, "Fixture implementation failed"))
        else:
            self._terminal(turn, OutcomeStatus.COMPLETED)

    def _emit(self, turn: NativeTurn, kind: EventKind, **fields: object) -> None:
        self._events.put_nowait(WorkerEvent(
            kind, turn.session.thread_id, turn.turn_id, session=turn.session, **fields,
        ))

    def _terminal(
        self, turn: NativeTurn, status: OutcomeStatus, failure: ExecutionFailure | None = None,
    ) -> None:
        self._emit(turn, EventKind.TERMINAL, outcome=TerminalOutcome(status, failure))

    async def next_event(self, *, timeout: float | None = None) -> WorkerEvent:
        async with asyncio.timeout(timeout):
            event = await self._events.get()
        active = self._active
        if (
            active is not None and event.thread_id == active.session.thread_id and event.turn_id == active.turn_id
            and (event.session is None or event.session == active.session)
            and event.kind is EventKind.TERMINAL and event.outcome is not None
            and event.outcome.status in (OutcomeStatus.COMPLETED, OutcomeStatus.FAILED, OutcomeStatus.INTERRUPTED)
        ):
            self._active = None
        return event

    async def interrupt(self, turn: NativeTurn) -> None:
        if self._active != turn:
            raise RuntimeError("Simulated interruption requires the active turn")
        self.interrupts.append(turn.turn_id)
        self._terminal(turn, OutcomeStatus.INTERRUPTED)

    async def resume(
        self, task: TaskRequest, session: NativeSession, *, record_session: RecordSession,
    ) -> NativeTurn:
        raise NotImplementedError("M2 simulation submits fresh, approved tasks")

    async def close(self) -> None:
        if self._active is not None:
            attempt_id = self.started[-1][1]
            self.stop_receipt = SimulatedStop(attempt_id, f"simulation:closed:{attempt_id}")
        self._active = None
        self._closed = True
