"""Translate Codex 0.154.0 payloads to provider-neutral data."""

from datetime import UTC, datetime
import math

from .codex_stdio import JsonObject, ProtocolError, ServerMessage
from .worker import (
    AccountCapacity, AccountState, ApprovalKind, ApprovalRequest, EventKind,
    ExecutionFailure, FailureScope, InputOption, InputQuestion, InputRequest,
    NativeSession, OutcomeStatus, QuotaBucket, QuotaWindow, TerminalOutcome, WorkerEvent,
)


def object_value(value: object) -> JsonObject:
    if not isinstance(value, dict):
        raise ProtocolError("Expected an object in the Codex payload")
    return value


def identifier(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ProtocolError("Missing or invalid Codex identifier")
    return value


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _required_text(value: object) -> str:
    if not isinstance(value, str):
        raise ProtocolError("Expected text in the Codex payload")
    return value


def _boolean(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _integer(value: object) -> int | None:
    return value if type(value) is int else None


def account_state(response: JsonObject) -> AccountState:
    account = response.get("account")
    if account is None:
        return (
            AccountState.SIGNED_OUT
            if response.get("requiresOpenaiAuth") is True else AccountState.UNKNOWN
        )
    mode = object_value(account).get("type")
    if mode == "chatgpt":
        return AccountState.HOSTED_ACCOUNT
    if mode in ("apiKey", "amazonBedrock"):
        return AccountState.OTHER
    return AccountState.UNKNOWN


def session_identity(thread: JsonObject) -> NativeSession:
    return NativeSession("codex", identifier(thread.get("id")), identifier(thread.get("sessionId")))


def _window(value: object) -> QuotaWindow | None:
    if value is None:
        return None
    payload = object_value(value)
    percent = payload.get("usedPercent")
    try:
        if type(percent) not in (int, float) or not math.isfinite(percent) or percent < 0:
            raise ProtocolError("Invalid Codex quota usage percentage")
    except OverflowError as exc:
        raise ProtocolError("Invalid Codex quota usage percentage") from exc
    seconds = _integer(payload.get("resetsAt"))
    try:
        resets_at = datetime.fromtimestamp(seconds, UTC) if seconds is not None else None
    except (ValueError, OverflowError, OSError) as exc:
        raise ProtocolError("Invalid Codex quota reset timestamp") from exc
    return QuotaWindow(float(percent), _integer(payload.get("windowDurationMins")), resets_at)


def quota_bucket(payload: JsonObject, *, key: str | None = None) -> QuotaBucket:
    limit_type = _text(payload.get("rateLimitReachedType"))
    return QuotaBucket(
        key or _text(payload.get("limitId")),
        _text(payload.get("limitName")),
        _window(payload.get("primary")),
        _window(payload.get("secondary")),
        True if limit_type else None,
        _boolean(payload.get("spendControlReached")),
    )


def account_capacity(account: AccountState, response: JsonObject) -> AccountCapacity:
    named = response.get("rateLimitsByLimitId")
    buckets = {
        identifier(key): quota_bucket(object_value(value), key=key)
        for key, value in (object_value(named).items() if named is not None else ())
    }
    legacy = response.get("rateLimits")
    if legacy is not None:
        bucket = quota_bucket(object_value(legacy))
        buckets.setdefault(bucket.bucket_id, bucket)
    return AccountCapacity(
        account, datetime.now(UTC), _boolean(response.get("ordinaryUsageAllowed")),
        tuple(buckets.values()),
    )


_APPROVALS = {
    "item/commandExecution/requestApproval": ApprovalKind.COMMAND,
    "item/fileChange/requestApproval": ApprovalKind.FILE_CHANGE,
    "item/permissions/requestApproval": ApprovalKind.PERMISSIONS,
}
_TASK_ERRORS = (
    "contextWindowExceeded", "sessionBudgetExceeded", "badRequest", "sandboxError",
    "cyberPolicy", "misalignmentPolicyViolation",
)
_TERMINAL = {
    "completed": OutcomeStatus.COMPLETED,
    "failed": OutcomeStatus.FAILED,
    "interrupted": OutcomeStatus.INTERRUPTED,
}


def _failure(error: object) -> ExecutionFailure | None:
    if error is None:
        return None
    payload = object_value(error)
    code = payload.get("codexErrorInfo")
    if code in ("usageLimitExceeded", "rateLimitExceeded"):
        scope = FailureScope.ACCOUNT_CAPACITY
    elif code in _TASK_ERRORS:
        scope = FailureScope.TASK
    else:
        scope = FailureScope.UNKNOWN
    return ExecutionFailure(scope, _text(payload.get("message")))


def _input_request(payload: JsonObject) -> InputRequest:
    items = payload.get("questions")
    blocking = _boolean(payload.get("isBlocking"))
    if not isinstance(items, list) or blocking is None:
        raise ProtocolError("Invalid Codex user-input request")
    questions = []
    for item in items:
        question = object_value(item)
        raw_options = question.get("options")
        allows_other = _boolean(question.get("isOther", False))
        secret = _boolean(question.get("isSecret", False))
        if (
            (raw_options is not None and not isinstance(raw_options, list))
            or allows_other is None or secret is None
        ):
            raise ProtocolError("Invalid Codex user-input question")
        options = tuple(
            InputOption(_required_text(option.get("label")), _required_text(option.get("description")))
            for option in map(object_value, raw_options or [])
        )
        questions.append(InputQuestion(
            identifier(question.get("id")), _required_text(question.get("header")),
            _required_text(question.get("question")), allows_other, secret, options,
        ))
    return InputRequest(tuple(questions), blocking, _integer(payload.get("autoResolutionMs")))


def worker_event(message: ServerMessage) -> WorkerEvent:
    method, payload, request_id = message.method, message.params, message.request_id
    thread_id = _text(payload.get("threadId"))
    turn_id = _text(payload.get("turnId"))
    if request_id is not None:
        if method in _APPROVALS:
            thread_id, turn_id = identifier(thread_id), identifier(turn_id)
            decision = ApprovalRequest(
                _APPROVALS[method], _text(payload.get("reason")), _text(payload.get("command")),
                _text(payload.get("cwd")), _text(payload.get("grantRoot")),
            )
            return WorkerEvent(EventKind.APPROVAL_REQUESTED, thread_id, turn_id, request_id,
                               decision=decision)
        if method == "item/tool/requestUserInput":
            return WorkerEvent(
                EventKind.INPUT_REQUESTED, identifier(thread_id), identifier(turn_id), request_id,
                decision=_input_request(payload),
            )
        return WorkerEvent(EventKind.UNKNOWN, thread_id, turn_id, request_id)

    if method == "thread/started":
        session = session_identity(object_value(payload.get("thread")))
        return WorkerEvent(EventKind.SESSION_STARTED, session.thread_id, session=session)
    if method in ("turn/started", "turn/completed"):
        turn = object_value(payload.get("turn"))
        turn_id = identifier(turn.get("id"))
        thread_id = identifier(thread_id)
        if method == "turn/started":
            return WorkerEvent(EventKind.TURN_STARTED, thread_id, turn_id)
        status = _TERMINAL.get(_text(turn.get("status")), OutcomeStatus.UNKNOWN)
        failure = _failure(turn.get("error"))
        if status is OutcomeStatus.COMPLETED and ("error" not in turn or failure is not None):
            status = OutcomeStatus.UNKNOWN
        return WorkerEvent(EventKind.TERMINAL, thread_id, turn_id,
                           outcome=TerminalOutcome(status, failure))
    if method == "item/agentMessage/delta":
        return WorkerEvent(EventKind.PROGRESS, thread_id, turn_id, text=_text(payload.get("delta")))
    if method == "error":
        return WorkerEvent(EventKind.ERROR, thread_id, turn_id,
                           failure=_failure(payload.get("error")), retrying=_boolean(payload.get("willRetry")))
    if method == "serverRequest/resolved":
        resolved = payload.get("requestId")
        if type(resolved) not in (str, int):
            raise ProtocolError("Invalid Codex resolved request ID")
        return WorkerEvent(EventKind.REQUEST_RESOLVED, thread_id, request_id=resolved)
    if method == "account/rateLimits/updated":
        bucket = quota_bucket(object_value(payload.get("rateLimits")))
        return WorkerEvent(EventKind.CAPACITY_CHANGED, quota_bucket=bucket)
    if method == "account/updated":
        return WorkerEvent(EventKind.CAPACITY_CHANGED)
    return WorkerEvent(EventKind.UNKNOWN, thread_id, turn_id)
