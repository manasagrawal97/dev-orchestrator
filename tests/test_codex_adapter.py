import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import sys

import pytest

from devo.codex_adapter import CodexWorker, _LivePrerequisites, _MetadataTransport
from devo.codex_events import worker_event
from devo.codex_stdio import (
    _JsonlConnection, ProcessExited, ProtocolError, RequestTimeout, RpcError, ServerMessage,
    TransportClosed,
)
from devo.worker import (
    AccountState, ApprovalKind, EventKind, ExecutionBlocked, ExecutionBlocker, FailureScope,
    NativeSession, OutcomeStatus, TaskRequest,
)


FAKE_SERVER = Path(__file__).parent / "fixtures" / "fake_codex_app_server.py"


def trace_messages(trace):
    return [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]


async def launch(tmp_path, *, mode="signed-out", timeout=2.0, transport=_JsonlConnection):
    trace = tmp_path / "rpc.jsonl"
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ}
    connection = await transport.spawn(
        (sys.executable, "-u", str(FAKE_SERVER), str(trace), mode),
        cwd=tmp_path, env=env, timeout=timeout,
    )
    return connection, trace


class SimulatedTransport(_JsonlConnection):
    execution_blockers = ()

    def require_execution(self):
        pass


@asynccontextmanager
async def simulated_worker(tmp_path, *, mode="signed-out"):
    connection, trace = await launch(tmp_path, mode=mode, transport=SimulatedTransport)
    worker = CodexWorker(connection)
    try:
        await worker._initialize(expected_home=tmp_path)
        yield worker, trace
    finally:
        await worker.close()


async def unexpected_session(_session):
    pytest.fail("Session recording was reached unexpectedly")


def test_initialize_readiness_and_graceful_shutdown(tmp_path):
    async def scenario():
        async with simulated_worker(tmp_path) as (worker, trace):
            readiness = await worker.readiness()
            assert readiness.version == "0.154.0"
            assert readiness.available
            assert readiness.account is AccountState.SIGNED_OUT
            assert readiness.sandbox_reports_ready is False
            assert worker.capabilities.approvals and worker.capabilities.user_input
        assert not (await worker.readiness()).available
        assert trace_messages(trace) == [
            {"id": 1, "method": "initialize", "params": {
                "clientInfo": {"name": "devorchestrator", "version": "0.1.0"},
                "capabilities": None,
            }},
            {"method": "initialized"},
            {"id": 2, "method": "account/read", "params": {"refreshToken": False}},
            {"id": 3, "method": "windowsSandbox/readiness"},
            {"eof": True},
        ]
        with pytest.raises(TransportClosed):
            await worker.next_event(timeout=1.0)

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["wrong-version", "wrong-home", "invalid-init"])
def test_failed_initialization_has_no_initialized_notification(tmp_path, mode):
    async def scenario():
        with pytest.raises(ProtocolError):
            async with simulated_worker(tmp_path, mode=mode):
                pytest.fail("Invalid startup completed")
        assert [message.get("method") for message in trace_messages(tmp_path / "rpc.jsonl")] == [
            "initialize", None,
        ]

    asyncio.run(scenario())


def test_capacity_decodes_distinct_windows_and_uses_named_bucket(tmp_path):
    async def scenario():
        async with simulated_worker(tmp_path, mode="quota") as (worker, trace):
            capacity = await worker.capacity()
        query = next(message for message in trace_messages(trace)
                     if message.get("method") == "account/rateLimits/read")
        assert query["params"] == {"supportsLunaReserve": False, "excludeResetCreditDetails": True}
        assert capacity.account is AccountState.HOSTED_ACCOUNT
        assert capacity.ordinary_usage_allowed is False
        assert capacity.observed_at.tzinfo is UTC
        codex, other = capacity.buckets
        assert (codex.bucket_id, other.bucket_id) == ("codex", "other")
        assert codex.primary.used_percent == 100
        assert codex.primary.duration_minutes == 300
        assert codex.primary.resets_at == datetime.fromtimestamp(1_800_000_100, UTC)
        assert codex.secondary.resets_at == datetime.fromtimestamp(1_800_500_000, UTC)
        assert codex.secondary.duration_minutes == 10080
        assert codex.limit_reached is True
        assert codex.spend_control_reached is False
        assert other.primary.used_percent == 18
        assert other.primary.resets_at is None
        assert other.secondary is None
        assert "fixture-private-account-id" not in repr(capacity)

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["signed-out", "missing-quota"])
def test_unavailable_quota_is_unknown(tmp_path, mode):
    async def scenario():
        async with simulated_worker(tmp_path, mode=mode) as (worker, trace):
            capacity = await worker.capacity()
        assert capacity.ordinary_usage_allowed is None
        assert capacity.buckets == ()
        methods = [message.get("method") for message in trace_messages(trace)]
        assert ("account/rateLimits/read" in methods) == (mode == "missing-quota")

    asyncio.run(scenario())


def test_simulated_start_resume_interruption_and_decisions(tmp_path):
    async def scenario():
        async with simulated_worker(tmp_path) as (worker, trace):
            task = TaskRequest("attempt-1", tmp_path, "Fixture instructions")
            recorded = []

            async def record_session(session):
                methods = [message.get("method") for message in trace_messages(trace)]
                assert methods.count("turn/start") == len(recorded)
                recorded.append(session)

            first = await worker.start(task, record_session=record_session)
            assert first.session == NativeSession("codex", "thread-1", "session-1")
            events = [await worker.next_event(timeout=2) for _ in range(10)]
            assert [event.kind for event in events] == [
                EventKind.SESSION_STARTED, EventKind.TURN_STARTED, EventKind.PROGRESS,
                EventKind.INPUT_REQUESTED, EventKind.APPROVAL_REQUESTED, EventKind.REQUEST_RESOLVED,
                EventKind.CAPACITY_CHANGED, EventKind.UNKNOWN, EventKind.TERMINAL, EventKind.TERMINAL,
            ]
            assert events[0].session == first.session
            assert events[2].text == "working"
            assert events[3].request_id == 4
            assert events[3].decision.questions[0].options[0].label == "One"
            assert events[3].decision.auto_resolution_ms == 15000
            assert events[4].request_id == "approval-1"
            assert events[4].decision.kind is ApprovalKind.COMMAND
            assert events[5].request_id == 4
            assert events[6].quota_bucket.bucket_id == "other"
            assert events[7].outcome is None
            assert events[8].turn_id != first.turn_id
            assert events[8].outcome.status is OutcomeStatus.UNKNOWN
            assert events[9].turn_id == first.turn_id
            assert events[9].outcome.status is OutcomeStatus.COMPLETED

            continuation = TaskRequest("attempt-2", tmp_path, "Continue the fixture")
            second = await worker.resume(continuation, first.session, record_session=record_session)
            assert recorded == [first.session, first.session]
            assert second.session == first.session and second.turn_id != first.turn_id
            await worker.interrupt(second)
            events = [await worker.next_event(timeout=2) for _ in range(10)]
            assert events[-1].turn_id == second.turn_id
            assert events[-1].outcome.status is OutcomeStatus.INTERRUPTED

        messages = trace_messages(trace)
        assert all("method" in message for message in messages[:-1])
        assert [message["params"] for message in messages if message.get("method") == "thread/resume"] == [
            {"threadId": first.session.thread_id, "excludeTurns": True},
        ]
        assert [message["params"]["clientUserMessageId"] for message in messages
                if message.get("method") == "turn/start"] == ["attempt-1", "attempt-2"]

    asyncio.run(scenario())


@pytest.mark.parametrize(("mode", "error"), [("wrong-thread", "identity"), ("active-thread", "idle")])
def test_invalid_workspace_and_resume_state_stop_before_turn(tmp_path, mode, error):
    async def scenario():
        task = TaskRequest("attempt", tmp_path, "Fixture instructions")
        wrong_cwd = tmp_path / "wrong-cwd"
        wrong_thread = tmp_path / "wrong-thread"
        wrong_cwd.mkdir()
        wrong_thread.mkdir()
        async with simulated_worker(wrong_cwd, mode="wrong-cwd") as (worker, trace):
            with pytest.raises(ProtocolError, match="workspace"):
                await worker.start(task, record_session=unexpected_session)
        assert all(message.get("method") != "turn/start" for message in trace_messages(trace))

        async with simulated_worker(wrong_thread, mode=mode) as (worker, trace):
            first = await worker.start(task, record_session=lambda _: asyncio.sleep(0))
            with pytest.raises(ProtocolError, match=error):
                await worker.resume(task, first.session, record_session=unexpected_session)
        assert sum(message.get("method") == "turn/start" for message in trace_messages(trace)) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(("code", "scope"), [
    ("usageLimitExceeded", FailureScope.ACCOUNT_CAPACITY),
    ("sandboxError", FailureScope.TASK),
    ({"responseStreamDisconnected": {"httpStatusCode": 429}}, FailureScope.UNKNOWN),
])
def test_error_scope_requires_typed_provider_evidence(code, scope):
    error = {"message": "fixture", "codexErrorInfo": code}
    event = worker_event(ServerMessage("error", {
        "threadId": "thread", "turnId": "turn", "willRetry": True, "error": error,
    }, None))
    assert event.kind is EventKind.ERROR
    assert event.failure.scope is scope
    assert event.retrying is True
    assert event.outcome is None
    outcome = worker_event(ServerMessage("turn/completed", {
        "threadId": "thread", "turn": {"id": "turn", "status": "failed", "error": error},
    }, None)).outcome
    assert outcome.status is OutcomeStatus.FAILED
    assert outcome.failure.scope is scope


@pytest.mark.parametrize("turn", [
    {"status": "future", "error": None},
    {"status": "inProgress", "error": None},
    {"status": "completed"},
    {"status": "completed", "error": {"message": "contradiction"}},
])
def test_unknown_or_inconsistent_terminal_payload_cannot_succeed(turn):
    event = worker_event(ServerMessage("turn/completed", {
        "threadId": "thread", "turn": {"id": "turn", **turn},
    }, None))
    assert event.outcome.status is OutcomeStatus.UNKNOWN


@pytest.mark.parametrize(("prerequisites", "expected"), [
    (_LivePrerequisites(), {ExecutionBlocker.FUNDING_UNVERIFIED, ExecutionBlocker.CONTAINMENT_UNVERIFIED}),
    (_LivePrerequisites(containment_verified=True), {ExecutionBlocker.FUNDING_UNVERIFIED}),
    (_LivePrerequisites(funding_verified=True), {ExecutionBlocker.CONTAINMENT_UNVERIFIED}),
    (_LivePrerequisites(True, True), set()),
])
def test_real_metadata_transport_never_transmits_execution(tmp_path, prerequisites, expected):
    async def scenario():
        connection, trace = await launch(tmp_path)
        transport = _MetadataTransport(connection)
        transport._prerequisites = prerequisites
        worker = CodexWorker(transport)
        task = TaskRequest("correlation", tmp_path, "Fixture only")
        session = NativeSession("codex", "thread", "session")
        blockers = {*expected, ExecutionBlocker.MILESTONE_LOCK}
        try:
            await worker._initialize(expected_home=tmp_path)
            assert set((await worker.readiness()).execution_blockers) == blockers
            for operation in (
                lambda: worker.start(task, record_session=unexpected_session),
                lambda: worker.resume(task, session, record_session=unexpected_session),
                lambda: transport.request("turn/start"),
                lambda: transport.request("turn/steer"),
                lambda: transport.request("turn/interrupt"),
                lambda: transport.request("thread/start"),
                lambda: transport.request("thread/resume"),
                lambda: transport.request("command/exec"),
                lambda: transport.request("account/rateLimitResetCredit/consume"),
                lambda: transport.notify("turn/start"),
            ):
                with pytest.raises(ExecutionBlocked) as error:
                    await operation()
                assert set(error.value.blockers) == blockers
            with pytest.raises(ProtocolError):
                await transport.request("account/read", {"refreshToken": True})
        finally:
            await worker.close()
        assert [message.get("method") for message in trace_messages(trace)] == [
            "initialize", "initialized", "account/read", "windowsSandbox/readiness", None,
        ]

    asyncio.run(scenario())


def test_factory_uses_fresh_profile_and_sanitized_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-key")
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "fixture-token")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "do-not-use"))
    trace = tmp_path / "factory.jsonl"
    original_spawn = _JsonlConnection.spawn
    roots = []

    async def fake_spawn(argv, *, cwd, env, timeout):
        assert argv[1:] == ("app-server", "--listen", "stdio://")
        assert cwd.parent == tmp_path
        assert env["CODEX_HOME"] == env["USERPROFILE"] == str(cwd)
        assert "OPENAI_API_KEY" not in env and "CODEX_ACCESS_TOKEN" not in env
        assert (cwd / "config.toml").read_text(encoding="utf-8") == 'cli_auth_credentials_store = "ephemeral"\n'
        roots.append(cwd)
        return await original_spawn(
            (sys.executable, "-u", str(FAKE_SERVER), str(trace), "signed-out"),
            cwd=cwd, env=env, timeout=timeout,
        )

    monkeypatch.setattr(_JsonlConnection, "spawn", fake_spawn)

    async def scenario():
        worker = await CodexWorker.connect(tmp_path / "codex.exe", tmp_path, timeout=2.0)
        try:
            assert (await worker.readiness()).account is AccountState.SIGNED_OUT
        finally:
            await worker.close()
        assert len(roots) == 1 and not roots[0].exists()

    asyncio.run(scenario())


def test_out_of_order_responses_and_structured_rpc_error(tmp_path):
    async def scenario():
        connection, _ = await launch(tmp_path)
        try:
            first = asyncio.create_task(connection.request("fixture/hold"))
            assert (await connection.receive(2)).method == "fixture/held"
            second = await connection.request("fixture/release")
            assert second == {"order": "first"}
            assert await first == {"order": "second"}
            with pytest.raises(RpcError) as error:
                await connection.request("fixture/error")
            assert (error.value.code, error.value.message, error.value.data) == (
                -32600, "Fixture error", {"reason": "fixture"},
            )
            assert connection.available
        finally:
            await connection.close()

    asyncio.run(scenario())


def test_timeout_drops_late_response_without_misrouting(tmp_path):
    async def scenario():
        connection, _ = await launch(tmp_path, timeout=0.75)
        try:
            with pytest.raises(RequestTimeout, match="fixture/hold"):
                await connection.request("fixture/hold")
            assert (await connection.receive(1)).method == "fixture/held"
            assert await connection.request("fixture/release") == {"order": "first"}
            with pytest.raises(RequestTimeout, match="event"):
                await connection.receive(0.03)
            assert connection.available
        finally:
            await connection.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("method", ["invalid-json", "invalid-envelope", "oversize", "exit"])
def test_malformed_frame_or_unexpected_exit_fails_pending_requests(tmp_path, method):
    async def scenario():
        connection, _ = await launch(tmp_path)
        expectation = ProcessExited if method == "exit" else ProtocolError
        try:
            with pytest.raises(expectation):
                await connection.request("fixture/" + method)
            assert not connection.available
            with pytest.raises(expectation):
                await connection.receive(1)
        finally:
            await connection.close()

    asyncio.run(scenario())


def test_disposable_transport_aborts_on_unexpected_account(tmp_path):
    async def scenario():
        connection, trace = await launch(tmp_path, mode="quota")
        worker = CodexWorker(_MetadataTransport(connection))
        try:
            await worker._initialize(expected_home=tmp_path)
            with pytest.raises(ProtocolError, match="unexpectedly has an account"):
                await worker.capacity()
        finally:
            await worker.close()
        assert [message.get("method") for message in trace_messages(trace)] == [
            "initialize", "initialized", "account/read", None,
        ]

    asyncio.run(scenario())


def test_recording_failure_prevents_turn_submission(tmp_path):
    async def cannot_record(_session):
        raise OSError("Fixture could not record the session")

    async def scenario():
        async with simulated_worker(tmp_path) as (worker, trace):
            task = TaskRequest("attempt", tmp_path, "Fixture instructions")
            with pytest.raises(OSError, match="could not record"):
                await worker.start(task, record_session=cannot_record)
        assert [message.get("method") for message in trace_messages(trace)] == [
            "initialize", "initialized", "thread/start", None,
        ]

    asyncio.run(scenario())


def test_malformed_decision_cannot_be_emitted_as_typed_request():
    with pytest.raises(ProtocolError, match="user-input request"):
        worker_event(ServerMessage("item/tool/requestUserInput", {
            "threadId": "thread", "turnId": "turn", "questions": [], "isBlocking": "true",
        }, 4))
