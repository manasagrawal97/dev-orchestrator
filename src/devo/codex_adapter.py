"""Codex 0.154.0 implementation of the worker contract."""

from dataclasses import dataclass
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import Protocol

from .codex_events import (
    account_capacity, account_state, identifier, object_value, session_identity, worker_event,
)
from .codex_stdio import _JsonlConnection, JsonObject, ProtocolError, ServerMessage
from .worker import (
    AccountCapacity, AccountState, ExecutionBlocked, ExecutionBlocker, NativeSession,
    NativeTurn, RecordSession, TaskRequest, WorkerCapabilities, WorkerEvent, WorkerReadiness,
)


_VERSION = "0.154.0"
_INITIALIZE = {
    "clientInfo": {"name": "devorchestrator", "version": "0.1.0"},
    "capabilities": None,
}
_ACCOUNT_READ = {"refreshToken": False}
_QUOTA_READ = {"supportsLunaReserve": False, "excludeResetCreditDetails": True}
_METADATA_METHODS: dict[str, JsonObject | None] = {
    "initialize": _INITIALIZE,
    "account/read": _ACCOUNT_READ,
    "account/rateLimits/read": _QUOTA_READ,
    "windowsSandbox/readiness": None,
}


@dataclass(frozen=True)
class _LivePrerequisites:
    funding_verified: bool = False
    containment_verified: bool = False

    @property
    def blockers(self) -> tuple[ExecutionBlocker, ...]:
        blockers = [ExecutionBlocker.MILESTONE_LOCK]
        if not self.funding_verified:
            blockers.append(ExecutionBlocker.FUNDING_UNVERIFIED)
        if not self.containment_verified:
            blockers.append(ExecutionBlocker.CONTAINMENT_UNVERIFIED)
        return tuple(blockers)


class _WorkerTransport(Protocol):
    @property
    def available(self) -> bool: ...

    @property
    def execution_blockers(self) -> tuple[ExecutionBlocker, ...]: ...

    def require_execution(self) -> None: ...
    async def request(self, method: str, params: JsonObject | None = None) -> JsonObject: ...
    async def notify(self, method: str) -> None: ...
    async def receive(self, timeout: float | None = None) -> ServerMessage: ...
    async def close(self) -> None: ...


class _MetadataTransport:
    """The only production wire path in M1. Unknown methods are denied before writing."""

    def __init__(self, connection: _JsonlConnection) -> None:
        self._connection = connection
        self._prerequisites = _LivePrerequisites()

    @property
    def available(self) -> bool:
        return self._connection.available

    @property
    def execution_blockers(self) -> tuple[ExecutionBlocker, ...]:
        return self._prerequisites.blockers

    def require_execution(self) -> None:
        raise ExecutionBlocked(self.execution_blockers)

    async def request(self, method: str, params: JsonObject | None = None) -> JsonObject:
        if method not in _METADATA_METHODS:
            raise ExecutionBlocked(self.execution_blockers)
        expected = _METADATA_METHODS[method]
        if params != expected:
            raise ProtocolError(f"Unsupported parameters for metadata method {method}")
        # Use fixed parameters, even if equality compared e.g. 0 with False.
        result = await self._connection.request(method, expected)
        if method == "account/read" and result.get("account") is not None:
            raise ProtocolError("The disposable App Server profile unexpectedly has an account")
        return result

    async def notify(self, method: str) -> None:
        if method != "initialized":
            raise ExecutionBlocked(self.execution_blockers)
        await self._connection.notify(method)

    async def receive(self, timeout: float | None = None) -> ServerMessage:
        return await self._connection.receive(timeout)

    async def close(self) -> None:
        await self._connection.close()


class CodexWorker:
    def __init__(self, transport: _WorkerTransport) -> None:
        self._transport = transport
        self._profile: TemporaryDirectory[str] | None = None

    @classmethod
    async def connect(
        cls, executable: Path, scratch_dir: Path, *, timeout: float = 10.0
    ) -> "CodexWorker":
        """Open a metadata-only worker with a disposable, unauthenticated profile."""
        if not executable.is_absolute() or not scratch_dir.is_absolute():
            raise ValueError("The Codex executable and scratch paths must be absolute")
        profile = TemporaryDirectory(prefix="codex-preflight-", dir=scratch_dir)
        root = Path(profile.name)
        try:
            (root / "config.toml").write_text('cli_auth_credentials_store = "ephemeral"\n',
                                              encoding="utf-8")
            env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE")
                   if key in os.environ}
            env.update(dict.fromkeys(
                ("CODEX_HOME", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"),
                str(root),
            ))
            connection = await _JsonlConnection.spawn(
                (str(executable), "app-server", "--listen", "stdio://"),
                cwd=root, env=env, timeout=timeout,
            )
            worker = cls(_MetadataTransport(connection))
            try:
                await worker._initialize(expected_home=root)
            except BaseException:
                await worker.close()
                raise
            worker._profile = profile
            return worker
        except BaseException:
            profile.cleanup()
            raise

    async def _initialize(
        self, *, expected_home: Path, expected_version: str = _VERSION, windows: bool = False,
    ) -> None:
        result = await self._transport.request("initialize", _INITIALIZE)
        agent = identifier(result.get("userAgent"))
        agent_version = re.match(r"[^/\s]+/([^\s]+)", agent)
        if agent_version is None or agent_version[1] != expected_version:
            raise ProtocolError(f"Expected Codex App Server {expected_version}")
        if Path(identifier(result.get("codexHome"))) != expected_home:
            raise ProtocolError("App Server reported an unexpected profile directory")
        identifier(result.get("platformFamily"))
        platform = identifier(result.get("platformOs"))
        if windows and platform != "windows":
            raise ProtocolError("Expected a native Windows App Server")
        await self._transport.notify("initialized")

    @property
    def capabilities(self) -> WorkerCapabilities:
        """Protocol capabilities. Readiness separately reports execution blockers."""
        return WorkerCapabilities(
            account_capacity=True, native_resume=True, interruption=True,
            user_input=True, approvals=True,
        )

    async def _account(self) -> AccountState:
        return account_state(await self._transport.request("account/read", _ACCOUNT_READ))

    async def readiness(self) -> WorkerReadiness:
        blockers = self._transport.execution_blockers
        if not self._transport.available:
            return WorkerReadiness(False, _VERSION, AccountState.UNKNOWN, None, blockers)
        account = await self._account()
        sandbox = (await self._transport.request("windowsSandbox/readiness")).get("status")
        ready = {"ready": True, "notConfigured": False, "updateRequired": False}
        reported_ready = ready.get(sandbox) if isinstance(sandbox, str) else None
        return WorkerReadiness(True, _VERSION, account, reported_ready, blockers)

    async def capacity(self) -> AccountCapacity:
        account = await self._account()
        if account is not AccountState.HOSTED_ACCOUNT:
            return account_capacity(account, {})
        response = await self._transport.request("account/rateLimits/read", _QUOTA_READ)
        return account_capacity(account, response)

    async def start(self, task: TaskRequest, *, record_session: RecordSession) -> NativeTurn:
        self._transport.require_execution()
        return await self._run(task, None, record_session)

    async def resume(
        self, task: TaskRequest, session: NativeSession, *, record_session: RecordSession
    ) -> NativeTurn:
        self._transport.require_execution()
        if session.provider != "codex":
            raise ValueError("Cannot resume a session owned by another provider")
        return await self._run(task, session, record_session)

    async def _run(
        self, task: TaskRequest, previous: NativeSession | None, record_session: RecordSession
    ) -> NativeTurn:
        if not task.workspace.is_absolute() or not task.correlation_id or not task.instructions.strip():
            raise ValueError("A task requires an absolute workspace, correlation ID and instructions")
        method = "thread/start" if previous is None else "thread/resume"
        reply = await self._transport.request(method, self._thread_parameters(task, previous))
        thread = object_value(reply.get("thread"))
        session = session_identity(thread)
        if Path(identifier(thread.get("cwd"))) != task.workspace:
            raise ProtocolError("Reported thread workspace differs from the task workspace")
        if previous is not None and previous != session:
            raise ProtocolError("Reported thread identity differs from the resume request")
        if object_value(thread.get("status")).get("type") != "idle":
            raise ProtocolError("The Codex thread must be idle before submitting a turn")
        await record_session(session)
        await self._before_turn(task, session)
        reply = await self._transport.request("turn/start", {
            "threadId": session.thread_id,
            "clientUserMessageId": task.correlation_id,
            "input": [{"type": "text", "text": task.instructions, "text_elements": []}],
        })
        return NativeTurn(session, identifier(object_value(reply.get("turn")).get("id")))

    def _thread_parameters(self, task: TaskRequest, previous: NativeSession | None) -> dict:
        if previous is None:
            return {"cwd": str(task.workspace), "ephemeral": False}
        return {"threadId": previous.thread_id, "excludeTurns": True}

    async def _before_turn(self, task: TaskRequest, session: NativeSession) -> None:
        pass

    async def next_event(self, *, timeout: float | None = None) -> WorkerEvent:
        return worker_event(await self._transport.receive(timeout))

    async def interrupt(self, turn: NativeTurn) -> None:
        self._transport.require_execution()
        if turn.session.provider != "codex":
            raise ValueError("Cannot interrupt a turn owned by another provider")
        await self._transport.request("turn/interrupt", {
            "threadId": turn.session.thread_id, "turnId": turn.turn_id,
        })

    async def close(self) -> None:
        try:
            await self._transport.close()
        finally:
            if self._profile is not None:
                self._profile.cleanup()
                self._profile = None
