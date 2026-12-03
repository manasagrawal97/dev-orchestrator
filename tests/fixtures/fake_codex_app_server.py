"""Deterministic Codex 0.154.0 JSONL peer. It never invokes an agent."""

import json
from pathlib import Path
import sys


trace, mode = Path(sys.argv[1]), sys.argv[2]
workspace = None
held = None
turn_number = 0


def log(message):
    with trace.open("a", encoding="utf-8") as output:
        output.write(json.dumps(message) + "\n")


def send(message):
    print(json.dumps(message), flush=True)


def event(method, params, request_id=None):
    message = {"method": method, "params": params}
    if request_id is not None:
        message["id"] = request_id
    send(message)


def result(request_id, value=None):
    send({"id": request_id, "result": {} if value is None else value})


def bucket(limit_id, percent, reset, duration):
    return {
        "limitId": limit_id, "limitName": limit_id, "secondary": None,
        "primary": {"usedPercent": percent, "resetsAt": reset, "windowDurationMins": duration},
    }


for line in sys.stdin:
    message = json.loads(line)
    log(message)
    method = message.get("method")
    request_id = message.get("id")
    params = message.get("params", {})
    if method == "initialize":
        if mode == "invalid-init":
            result(request_id, {"platformOs": "windows"})
        else:
            version = "0.155.0" if mode == "wrong-version" else "0.154.0"
            result(request_id, {
                "userAgent": f"devorchestrator/{version} (Windows; x86_64)",
                "codexHome": str(Path.cwd() / "wrong") if mode == "wrong-home" else str(Path.cwd()),
                "platformFamily": "windows", "platformOs": "windows",
            })
    elif method == "initialized":
        continue
    elif method == "account/read":
        account = None
        if mode != "signed-out":
            account = {"type": "chatgpt", "email": "fixture@example.invalid", "planType": "plus"}
        result(request_id, {"account": account, "requiresOpenaiAuth": True})
    elif method == "windowsSandbox/readiness":
        assert "params" not in message
        result(request_id, {"status": "notConfigured"})
    elif method == "account/rateLimits/read":
        if mode == "missing-quota":
            result(request_id, {"ordinaryUsageAllowed": None, "rateLimitsByLimitId": None})
            continue
        legacy = bucket("codex", 99, 1_800_000_000, 300)
        primary = bucket("codex", 100, 1_800_000_100, 300)
        primary["secondary"] = {"usedPercent": 80, "resetsAt": 1_800_500_000, "windowDurationMins": 10080}
        primary["rateLimitReachedType"] = "rate_limit_reached"
        primary["spendControlReached"] = False
        result(request_id, {
            "ordinaryUsageAllowed": False, "rateLimits": legacy,
            "rateLimitsByLimitId": {"codex": primary, "other": bucket("other", 18, None, None)},
            "accountId": "fixture-private-account-id",
        })
    elif method in ("thread/start", "thread/resume"):
        if method == "thread/start":
            workspace = params["cwd"]
        thread = {
            "id": "thread-1", "sessionId": "session-1", "cwd": workspace,
            "status": {"type": "idle"},
        }
        if method == "thread/resume" and mode == "active-thread":
            thread["status"] = {"type": "active", "activeFlags": []}
        if method == "thread/resume" and mode == "wrong-thread":
            thread["id"] = "unrelated-thread"
        if mode == "wrong-cwd":
            thread["cwd"] = str(Path.cwd() / "other")
        event("thread/started", {"thread": thread})
        result(request_id, {"thread": thread})
    elif method == "turn/start":
        turn_number += 1
        turn_id = f"turn-{turn_number}"
        turn = {"id": turn_id, "status": "inProgress", "error": None}
        scope = {"threadId": params["threadId"], "turnId": turn_id}
        event("turn/started", {"threadId": scope["threadId"], "turn": turn})
        event("item/agentMessage/delta", {**scope, "itemId": "agent", "delta": "working"})
        event("item/tool/requestUserInput", {
            **scope, "itemId": "query", "isBlocking": True, "autoResolutionMs": 15000,
            "questions": [{
                "id": "q1", "header": "Choice", "question": "Choose a fixture.",
                "isOther": True, "isSecret": False,
                "options": [{"label": "One", "description": "Use fixture one."}],
            }],
        }, 4)
        event("item/commandExecution/requestApproval", {
            **scope, "itemId": "command", "kind": "ordinary", "startedAtMs": 1,
            "environmentId": None, "reason": "Fixture only", "command": "fixture",
        }, "approval-1")
        result(request_id, {"turn": turn})
        event("serverRequest/resolved", {"threadId": scope["threadId"], "requestId": 4})
        event("account/rateLimits/updated", {"rateLimits": bucket("other", 19, None, None)})
        event("future/successLike", {**scope, "status": "completed"})
        event("turn/completed", {
            "threadId": scope["threadId"], "turn": {**turn, "id": "unrelated", "status": "newStatus"},
        })
        if turn_number == 1:
            event("turn/completed", {
                "threadId": scope["threadId"], "turn": {**turn, "status": "completed"},
            })
    elif method == "turn/interrupt":
        result(request_id)
        event("turn/completed", {
            "threadId": params["threadId"],
            "turn": {"id": params["turnId"], "status": "interrupted", "error": None},
        })
    elif method == "fixture/hold":
        held = request_id
        event("fixture/held", {})
    elif method == "fixture/release":
        result(request_id, {"order": "first"})
        result(held, {"order": "second"})
    elif method == "fixture/error":
        send({"id": request_id, "error": {"code": -32600, "message": "Fixture error", "data": {"reason": "fixture"}}})
    elif method == "fixture/invalid-json":
        print("{ invalid", flush=True)
    elif method == "fixture/invalid-envelope":
        send({"id": request_id, "result": {}, "error": None})
    elif method == "fixture/oversize":
        print(" " * (1024 * 1024 + 1), flush=True)
    elif method == "fixture/exit":
        sys.exit(17)
    else:
        raise AssertionError(f"Unexpected message: {message}")
else:
    log({"eof": True})
