"""Provider-neutral contracts for the automation-first worker adapter."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Protocol, runtime_checkable


class AccountState(StrEnum):
    SIGNED_OUT = "signed_out"
    HOSTED_ACCOUNT = "hosted_account"
    OTHER = "other"
    UNKNOWN = "unknown"


class ExecutionBlocker(StrEnum):
    FUNDING_UNVERIFIED = "funding_unverified"
    CONTAINMENT_UNVERIFIED = "containment_unverified"
    MILESTONE_LOCK = "milestone_lock"


class ExecutionBlocked(RuntimeError):
    def __init__(self, blockers: tuple[ExecutionBlocker, ...]) -> None:
        self.blockers = blockers
        super().__init__(", ".join(blockers))


@dataclass(frozen=True)
class WorkerCapabilities:
    account_capacity: bool
    native_resume: bool
    interruption: bool
    user_input: bool
    approvals: bool


@dataclass(frozen=True)
class WorkerReadiness:
    available: bool
    version: str
    account: AccountState
    sandbox_reports_ready: bool | None
    execution_blockers: tuple[ExecutionBlocker, ...]


@dataclass(frozen=True)
class QuotaWindow:
    used_percent: float
    duration_minutes: int | None
    resets_at: datetime | None


@dataclass(frozen=True)
class QuotaBucket:
    bucket_id: str | None
    name: str | None
    primary: QuotaWindow | None
    secondary: QuotaWindow | None
    limit_reached: bool | None
    spend_control_reached: bool | None


@dataclass(frozen=True)
class CapacityIdentity:
    provider: str
    account_scope: str


@dataclass(frozen=True)
class AccountCapacity:
    account: AccountState
    observed_at: datetime
    ordinary_usage_allowed: bool | None = None
    buckets: tuple[QuotaBucket, ...] = ()
    identity: CapacityIdentity | None = None
    retired_windows: tuple[tuple[str | None, str], ...] = ()


@dataclass(frozen=True)
class TaskRequest:
    correlation_id: str
    workspace: Path
    instructions: str


@dataclass(frozen=True)
class NativeSession:
    provider: str
    thread_id: str
    session_id: str


@dataclass(frozen=True)
class NativeTurn:
    session: NativeSession
    turn_id: str


class EventKind(StrEnum):
    SESSION_STARTED = "session_started"
    TURN_STARTED = "turn_started"
    PROGRESS = "progress"
    INPUT_REQUESTED = "input_requested"
    APPROVAL_REQUESTED = "approval_requested"
    REQUEST_RESOLVED = "request_resolved"
    CAPACITY_CHANGED = "capacity_changed"
    ERROR = "error"
    TERMINAL = "terminal"
    UNKNOWN = "unknown"


class OutcomeStatus(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"
    UNKNOWN = "unknown"


class FailureScope(StrEnum):
    ACCOUNT_CAPACITY = "account_capacity"
    AUTHENTICATION = "authentication"
    SECURITY = "security"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    TASK = "task"
    UNKNOWN = "unknown"


class ApprovalKind(StrEnum):
    COMMAND = "command"
    FILE_CHANGE = "file_change"
    PERMISSIONS = "permissions"


@dataclass(frozen=True)
class InputOption:
    label: str
    description: str


@dataclass(frozen=True)
class InputQuestion:
    question_id: str
    header: str
    text: str
    allows_other: bool
    secret: bool
    options: tuple[InputOption, ...]


@dataclass(frozen=True)
class InputRequest:
    questions: tuple[InputQuestion, ...]
    blocking: bool
    auto_resolution_ms: int | None


@dataclass(frozen=True)
class ApprovalRequest:
    kind: ApprovalKind
    reason: str | None
    command: str | None = None
    workspace: str | None = None
    grant_root: str | None = None


@dataclass(frozen=True)
class ExecutionFailure:
    scope: FailureScope
    message: str | None


@dataclass(frozen=True)
class TerminalOutcome:
    status: OutcomeStatus
    failure: ExecutionFailure | None = None


@dataclass(frozen=True)
class WorkerEvent:
    kind: EventKind
    thread_id: str | None = None
    turn_id: str | None = None
    request_id: str | int | None = None
    session: NativeSession | None = None
    text: str | None = None
    decision: InputRequest | ApprovalRequest | None = None
    quota_bucket: QuotaBucket | None = None
    failure: ExecutionFailure | None = None
    retrying: bool | None = None
    outcome: TerminalOutcome | None = None


RecordSession = Callable[[NativeSession], Awaitable[None]]


class Worker(Protocol):
    @property
    def capabilities(self) -> WorkerCapabilities: ...

    async def readiness(self) -> WorkerReadiness: ...
    async def capacity(self) -> AccountCapacity: ...
    async def start(self, task: TaskRequest, *, record_session: RecordSession) -> NativeTurn: ...
    async def resume(
        self, task: TaskRequest, session: NativeSession, *, record_session: RecordSession
    ) -> NativeTurn: ...
    async def next_event(self, *, timeout: float | None = None) -> WorkerEvent: ...
    async def interrupt(self, turn: NativeTurn) -> None: ...
    async def close(self) -> None: ...


class SessionState(StrEnum):
    STOPPED = "stopped"
    ACTIVE = "active"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class SessionInspection:
    turn: NativeTurn
    workspace: Path
    identity: CapacityIdentity
    state: SessionState
    clean_terminal: OutcomeStatus | None = None
    loaded_idle: bool = False


class WorkerAuthenticationError(RuntimeError):
    """The worker cannot establish the expected account authorization."""


@runtime_checkable
class RecoverableWorker(Worker, Protocol):
    @property
    def capacity_identity(self) -> CapacityIdentity: ...

    async def inspect_session(self, turn: NativeTurn) -> SessionInspection | None: ...
