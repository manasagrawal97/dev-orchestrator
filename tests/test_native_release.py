"""Deterministic replay of the release flow. No live App Server or spending."""
import asyncio
from contextlib import closing, suppress
from dataclasses import replace
import json
from pathlib import Path
import subprocess
from uuid import uuid4

import pytest

from devo import codex_pilot as pilot, native_review
from devo.codex_stdio import ProtocolError, ServerMessage
from devo.mvp_batch import fingerprint
from devo.native_enrollment import activate, prepare_scope
from devo.operator_console import Approval, BatchInput, OperatorConsole, QueueInput
from devo.operator_policy import EnrollmentInput
from devo.serial_dispatcher import SerialDispatcher
from devo.task_ledger import TaskLedger

from test_codex_pilot import HASH, Peer, SimulatedTransport, thread_reply


def source_repo(path):
    path.mkdir()
    def git(*args):
        return subprocess.run(["git", "-C", str(path), *args], capture_output=True, check=True).stdout
    git("init", "-b", "main")
    (path / "logic.txt").write_text("START", encoding="utf-8")
    (path / "checks.py").write_text("import sys\nprint('PASS', sys.argv[1])\n", encoding="utf-8")
    git("add", "--", "logic.txt", "checks.py")
    git("-c", "user.name=Disposable", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Setup")
    (path / "logic.txt").write_text("KEEP DIRTY", encoding="utf-8")
    return git


class ReviewReplay(Peer):
    def __init__(self, profile, defect=None):
        super().__init__(profile)
        self.threads = {}
        self.defect = defect

    async def request(self, name, params=None):
        if name == "config/read":
            reply = await super().request(name, params)
            reply["config"]["permissions"][native_review.REVIEW_PROFILE] = {
                "filesystem": self.readonly, "network": {"enabled": False},
            }
            return reply
        if name == "thread/start":
            self.calls.append((name, params))
            number = len(self.threads) + 1
            key = f"thread-{number}"
            self.thread = {"id": key, "sessionId": f"session-{number}", "cwd": params["cwd"],
                           "status": {"type": "idle"}, "turns": [], "modelProvider": "openai"}
            self.threads[key] = self.thread
            reply = thread_reply(self.thread)
            if params["permissions"] == native_review.REVIEW_PROFILE:
                assert not any(Path(params["cwd"]).iterdir())
                reply["activePermissionProfile"]["id"] = native_review.REVIEW_PROFILE
                reply["sandbox"] = {"type": "readOnly", "networkAccess": self.defect == "network"}
            return reply
        if name == "thread/read":
            return thread_reply(self.threads[params["threadId"]])
        if name == "turn/start":
            self.calls.append((name, params))
            thread_id = params["threadId"]
            turn = {"id": f"turn-{thread_id}", "status": "completed", "error": None}
            self.threads[thread_id]["turns"] = [turn]
            content = params["input"][0]["text"]
            if "outputSchema" in params:
                assert params["outputSchema"] == native_review.REVIEW_SCHEMA
                header, raw = content.splitlines()[-2:]
                docket = json.loads(raw)
                result = {"candidate": docket["candidate"], "baseline": docket["baseline"],
                          "docket": header.split()[-1], "verdict": "reject" if self.defect == "reject" else "accept",
                          "findings": ["Checked the approved result against exact content."]}
                if self.defect == "digest":
                    result["candidate"] = "0" * 64
                if self.defect == "tool":
                    self.attempt_events.append(ServerMessage("item/started", {
                        "threadId": thread_id, "turnId": turn["id"], "item": {"type": "commandExecution"},
                    }, None))
                item = {"type": "agentMessage", "text": json.dumps(result)}
                self.attempt_events.append(ServerMessage("item/completed", {
                    "threadId": thread_id, "turnId": turn["id"], "item": item,
                }, None))
                if self.defect == "lost-terminal" and len(self.threads) == 2:
                    turn.update(itemsView="full", items=[item])
                    return {"turn": turn}
            else:
                cwd = Path(self.threads[thread_id]["cwd"])
                if "release-demo/SECOND" in content:
                    assert (cwd / "logic.txt").read_text() == "ONE"
                    (cwd / "logic.txt").write_text("ONE THEN TWO", encoding="utf-8")
                else:
                    assert (cwd / "logic.txt").read_text() == "START"
                    (cwd / "logic.txt").write_text("ONE", encoding="utf-8")
            self.attempt_events.append(ServerMessage("turn/completed", {"threadId": thread_id, "turn": turn}, None))
            return {"turn": turn}
        return await super().request(name, params)


def make_release(tmp_path, defect=None):
    source = tmp_path / "source"
    git = source_repo(source)
    root = tmp_path / "fixtures"
    root.mkdir()
    ledger = TaskLedger(tmp_path / "operator.sqlite3", fixture_root=root)
    console = OperatorConsole(ledger)
    body = EnrollmentInput(project="release-demo", repository=str(source), workspace_root=str(root / uuid4().hex),
                           baseline_branch="main", development_prefix="local/tasks", integration_branch="local/accepted",
                           paths=["logic.txt"], validation_argv=["python", "-I", "-B", "checks.py"], mode="autonomous",
                           max_tasks=2, max_intents=6, correction_retries=1)
    plan = prepare_scope(ledger.managed.worktrees, body)
    with pytest.raises(ValueError, match="exact enrollment"):
        activate(console, body, "0"*64)
    active = activate(console, body, fingerprint(plan))
    draft = console.submit(BatchInput(project=body.project, correction_retries=1, max_intents=6, tasks=[
        {"id":"FIRST","objective":"First change","criteria":["Write ONE"],"paths":["logic.txt"]},
        {"id":"SECOND","objective":"Build on first","criteria":["Write ONE THEN TWO"],"paths":["logic.txt"],
         "dependencies":["FIRST"]},
    ]))
    approval = Approval(confirm=True,fingerprint=draft["fingerprint"])
    with pytest.raises(ValueError, match="Owner settings"):
        console.approve(draft["batch"], approval)
    profile = tmp_path / "profile"
    profile.mkdir()
    binding = pilot.PilotBinding(tmp_path/"runtime"/"bin"/"codex.exe", profile, active["repository_token"], HASH,
                                project_id=body.project, approved_scope=draft["fingerprint"])
    peer = ReviewReplay(profile, defect=defect)
    worker = pilot.PilotWorker(peer, binding, ledger)
    console.native = worker
    peer.filesystem, peer.readonly = worker._filesystem, worker._review_filesystem
    worker._binding = replace(binding, containment=pilot.ContainmentEvidence(
        pilot.PILOT_BINARY_SHA256, pilot._digest(worker._policy), binding.repository_token,
        pilot.REQUIRED_CONTAINMENT, pilot._review_rule_files([]), pilot.PILOT_RUNTIME_MANIFEST_SHA256,
        pilot._digest(worker._review_policy), native_review.REVIEW_PROBES))
    return ledger, console, git, source, body, draft, approval, worker, peer


@pytest.mark.parametrize("defect", [None, "lost-terminal", "reject", "digest", "tool", "network"])
def test_release_workflow_uses_only_separate_review_threads(tmp_path, monkeypatch, defect):
    ledger, console, git, source, body, draft, approval, worker, peer = make_release(tmp_path, defect)
    selectors = []

    def validate(_worker, project, files, selector, *, timeout):
        selectors.append(selector)
        assert project == body.project
        material = {item.path: item.content for item in files}
        assert material["logic.txt"] == (b"ONE THEN TWO" if "SECOND" in selector else b"ONE")
        return subprocess.CompletedProcess([], 0, f"PASS {selector}\n".encode(), b"")

    monkeypatch.setattr(pilot, "verify_portable_binary", lambda path: None)
    monkeypatch.setattr(pilot, "run_validation", validate)
    monkeypatch.setattr("devo.operator_policy.run_validation", validate)
    ledger.managed._pilot_validator = pilot._PilotValidator(worker)

    async def run():
        await worker.verify_runtime()
        dispatcher = SerialDispatcher(ledger, worker, capacity_group=pilot.PILOT_GROUP)
        console.approve(draft["batch"], approval)
        console.queue(QueueInput(confirm=True, running=True, project=body.project))
        assert await dispatcher.run_scheduled(admit=console.admitted) == "worker_locked"
        assert all(rpc != "turn/start" for rpc, _ in peer.calls)

        # Change only the in-memory replay peer, never the process-wide production gate.
        transport = SimulatedTransport(peer, containment_matches=True)
        transport._review_root = worker._review_root
        worker._transport = transport
        if defect in (None, "lost-terminal"):
            supervisor = asyncio.create_task(console.loop())
            try:
                async with asyncio.timeout(210):
                    while True:
                        snapshot = console.state(body.project)
                        if len(snapshot["deliveries"]) == 2 and all(x["integrated_tip"] for x in snapshot["deliveries"]):
                            break
                        await asyncio.sleep(0.35)
            finally:
                supervisor.cancel()
                with suppress(asyncio.CancelledError):
                    await supervisor
        else:
            await dispatcher.run_scheduled(admit=console.admitted, admit_task=console.policy.admit_task,
                                           after_attempt=console.after_attempt, project=body.project)
        state = console.state(body.project)
        calls = [params for name,params in peer.calls if name == "turn/start"]
        assert (source / "logic.txt").read_text() == "KEEP DIRTY"
        assert git("rev-parse", "main").decode().strip() == state["batches"][0]["policy"]["base"]
        if defect in (None, "lost-terminal"):
            if defect == "lost-terminal":
                assert sum(item["kind"] == "provider_terminal_reconciled" for item in state["activity"]) == 1
            assert len(calls) == 4 and len({p["threadId"] for p in calls}) == 4
            assert selectors == ["FIRST", "combined:FIRST", "SECOND", "combined:FIRST,SECOND"]
            assert len(state["deliveries"]) == 2 and all(x["integrated_tip"] for x in state["deliveries"])
            assert ledger.active_attempt() is None
            assert state["native_turns_used"] == 4
            assert state["tasks"][1]["approved_base"] == next(d["integrated_tip"] for d in state["deliveries"] if d["task_id"].endswith("/FIRST"))
        else:
            assert not state["deliveries"]
            assert len(calls) == (1 if defect == "network" else 2)
        for method in ("command/exec", "thread/shellCommand", "fs/writeFile", "review/start"):
            with pytest.raises(ProtocolError, match="allowlist"):
                await transport.request(method, {})
    asyncio.run(run())


def test_changed_source_ref_blocks_exact_enrollment(tmp_path):
    ledger, console, git, source, body, draft, approval, worker, _peer = make_release(tmp_path)
    git("-c", "user.name=Disposable", "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty", "-m", "Drift")
    console.approve(draft["batch"], approval)
    from devo.native_enrollment import batch_authority
    from devo.task_worktrees import WorkspaceError
    with closing(ledger._connect()) as db:
        with pytest.raises(WorkspaceError, match="branch changed"):
            batch_authority(ledger, db, body.project+"/FIRST", approved=draft["fingerprint"])
