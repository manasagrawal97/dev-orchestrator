"""Deterministic account, clock and native-session fixtures for M3."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from .simulated_worker import Scenario, SimulatedWorker
from .worker import (
    AccountCapacity, AccountState, CapacityIdentity, EventKind, ExecutionFailure, FailureScope,
    NativeSession, NativeTurn, OutcomeStatus, QuotaBucket, QuotaWindow, RecordSession,
    SessionInspection, SessionState, TaskRequest, WorkerCapabilities, WorkerEvent,
)


@dataclass
class SimulationClock:
    value: float = 2_000_000_000

    def now(self) -> float:
        return self.value

    async def wait_until(self, when: float) -> None:
        self.value = max(self.value, when)


@dataclass(frozen=True)
class UsageWindow:
    turns: int
    reset_delays: tuple[int, int]
    hide_second_reset_once: bool = False


class SimulatedQuotaAccount:
    def __init__(
        self, clock: SimulationClock, windows: tuple[UsageWindow, ...], *, account_scope: str = "fixture",
    ) -> None:
        if not windows:
            raise ValueError("The simulation needs at least one usage window")
        self.clock = clock
        self.identity = CapacityIdentity("simulation", account_scope)
        self.windows = windows
        self.index = 0
        self.used = 0
        self.resets: tuple[float, float] | None = None
        self.exhausted_reads = 0
        self.capacity_reads = 0
        self.sessions: dict[NativeSession, SessionInspection] = {}
        self.timeline: list[dict[str, object]] = []

    def note(self, event: str, **details: object) -> None:
        self.timeline.append({"at": self.clock.now(), "event": event, **details})

    def submit(self, label: str, turn: NativeTurn, *, resumed: bool) -> bool:
        self.note("resume" if resumed else "start", task=label, thread=turn.session.thread_id,
                  turn=turn.turn_id, window=self.index + 1)
        self.used += 1
        if self.used <= self.windows[self.index].turns:
            return True
        if self.resets is None:
            first, second = self.windows[self.index].reset_delays
            now = self.clock.now()
            self.resets = now + first, now + second
            self.exhausted_reads = 0
            self.note("exhausted", task=label, resets=list(self.resets))
        return False

    def snapshot(self) -> AccountCapacity:
        self.capacity_reads += 1
        now = self.clock.now()
        if self.resets is not None and now >= max(self.resets):
            self.resets = None
            self.index = min(self.index + 1, len(self.windows) - 1)
            self.used = 0
            self.note("capacity_verified", window=self.index + 1)
        exhausted = self.resets is not None
        if exhausted:
            self.exhausted_reads += 1
        buckets = []
        for index, name in enumerate(("interactive", "account")):
            reset = self.resets[index] if self.resets else None
            limited = reset is not None and reset > now
            hidden = index == 1 and self.exhausted_reads == 1 and self.windows[self.index].hide_second_reset_once
            time = datetime.fromtimestamp(reset, UTC) if reset is not None and not hidden else None
            buckets.append(QuotaBucket(
                name, name, QuotaWindow(100 if limited else 10, None, time), None,
                True if limited else None, False,
            ))
        return AccountCapacity(AccountState.HOSTED_ACCOUNT, datetime.fromtimestamp(now, UTC),
                               not exhausted, tuple(buckets), self.identity)


class QuotaSimulationWorker(SimulatedWorker):
    def __init__(
        self, account: SimulatedQuotaAccount, scenarios: Mapping[str, Scenario] | None = None,
    ) -> None:
        super().__init__(scenarios)
        self.account = account

    @property
    def capacity_identity(self) -> CapacityIdentity:
        return self.account.identity

    @property
    def capabilities(self) -> WorkerCapabilities:
        return WorkerCapabilities(True, True, True, True, True)

    async def capacity(self) -> AccountCapacity:
        return self.account.snapshot()

    async def inspect_session(self, turn: NativeTurn) -> SessionInspection | None:
        return self.account.sessions.get(turn.session)

    async def start(self, task: TaskRequest, *, record_session: RecordSession) -> NativeTurn:
        session = NativeSession(self.capacity_identity.provider, f"thread-{task.correlation_id}",
                                f"session-{task.correlation_id}")
        return await self._launch(task, session, record_session, resumed=False)

    async def resume(
        self, task: TaskRequest, session: NativeSession, *, record_session: RecordSession,
    ) -> NativeTurn:
        prior = self.account.sessions.get(session)
        if prior is None or prior.state is not SessionState.STOPPED or prior.workspace != task.workspace:
            raise RuntimeError("Simulated session is unavailable in this workspace")
        return await self._launch(task, session, record_session, resumed=True)

    async def _launch(
        self, task: TaskRequest, session: NativeSession, record_session: RecordSession, *, resumed: bool,
    ) -> NativeTurn:
        if self._closed or self._active is not None or any(
            item.state is SessionState.ACTIVE for item in self.account.sessions.values()
        ):
            raise RuntimeError("Simulated account already has active work")
        await record_session(session)
        label = task.instructions.split("\n", 1)[0].removeprefix("Task ")
        turn = NativeTurn(session, f"turn-{task.correlation_id}")
        self._active = turn
        self.started.append((label, task.correlation_id))
        self.account.sessions[session] = SessionInspection(
            turn, task.workspace, self.capacity_identity, SessionState.ACTIVE,
        )
        self._emit(turn, EventKind.TURN_STARTED)
        if self.account.submit(label, turn, resumed=resumed):
            self._script(turn, self.scenarios.get(label, Scenario.SUCCESS))
        else:
            self._terminal(turn, OutcomeStatus.INTERRUPTED,
                           ExecutionFailure(FailureScope.ACCOUNT_CAPACITY, "Simulated usage limit"))
        return turn

    async def next_event(self, *, timeout: float | None = None) -> WorkerEvent:
        active = self._active
        event = await super().next_event(timeout=timeout)
        if active is not None and self._active is None:
            self._store_stopped(active)
        return event

    def _store_stopped(self, turn: NativeTurn) -> None:
        record = self.account.sessions[turn.session]
        self.account.sessions[turn.session] = SessionInspection(
            turn, record.workspace, record.identity, SessionState.STOPPED,
        )

    async def close(self) -> None:
        active = self._active
        await super().close()
        if active is not None:
            self._store_stopped(active)
