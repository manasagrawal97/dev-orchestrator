"""Exercise the exact M7 approval and its automatic dispatch against a synthetic peer."""
import asyncio
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from devo import codex_pilot as pilot
from devo import mvp_batch as mvp
from devo.codex_stdio import ServerMessage
from devo.operator_console import Approval, OperatorConsole, ProjectInput, QueueInput, ReconcileInput
from devo.serial_dispatcher import SerialDispatcher
from devo.task_ledger import TaskLedger

from test_codex_pilot import HASH, Peer


class NativeFixturePeer(Peer):
    async def request(self, name, params=None):
        if name != "turn/start":
            return await super().request(name, params)
        self.calls.append((name, params))
        assert "Change only taskapp/models.py" in params["input"][0]["text"]
        (Path(self.thread["cwd"]) / "taskapp").mkdir()
        (Path(self.thread["cwd"]) / "taskapp" / "models.py").write_text("class Task: pass\n", encoding="utf-8")
        turn = {"id": "turn-mvp-test", "status": "completed", "error": None}
        self.thread["turns"] = [turn]
        self.attempt_events.extend(ServerMessage("item/agentMessage/delta", {
            "threadId": self.thread["id"], "turnId": turn["id"], "delta": "progress",
        }, None) for _ in range(360))
        self.attempt_events.append(ServerMessage("turn/completed", {
            "threadId": self.thread["id"], "turn": turn,
        }, None))
        return {"turn": turn}


@pytest.mark.parametrize("recovery", [None, "operator", "automatic"])
def test_native_batch_is_exact_and_dispatches_only_with_owner_scope(tmp_path, monkeypatch, recovery):
    recover_after_restart = recovery is not None
    data = tmp_path / "mvp"
    receipt = mvp.prepare(data)
    assert len(receipt["tasks"]) == 20 and receipt["max_turns"] == 26
    ledger = TaskLedger(data / "pilot.sqlite3", fixture_root=data)
    console = OperatorConsole(ledger)
    assert not console.state()["tasks"]
    with pytest.raises(ValueError, match="owner-prepared"):
        console.register(ProjectInput(id=mvp.PROJECT, confirm=True))

    profile = tmp_path / "profile"
    profile.mkdir()
    binary = tmp_path / "package" / "bin" / "codex.exe"
    binding = pilot.PilotBinding(binary, profile, receipt["repository"], HASH, project_id=mvp.PROJECT)
    peer = NativeFixturePeer(profile)
    worker = pilot.PilotWorker(peer, binding, ledger)
    console.native = worker
    peer.filesystem = worker._filesystem
    proof = pilot.ContainmentEvidence(
        pilot.PILOT_BINARY_SHA256, pilot._digest(worker._policy), receipt["repository"],
        pilot.REQUIRED_CONTAINMENT, pilot._review_rule_files([]), pilot.PILOT_RUNTIME_MANIFEST_SHA256,
    )
    worker._binding = replace(binding, containment=proof)

    async def exercise():
        await worker.verify_runtime()
        assert worker.scheduled_for(ledger, pilot.PILOT_GROUP)
        draft = console.submit_native(ReconcileInput(confirm=True))
        assert console.submit_native(ReconcileInput(confirm=True)) == draft
        assert draft["fingerprint"] == receipt["fingerprint"]
        assert len(console.state()["tasks"]) == 20
        approval = Approval(confirm=True, fingerprint=draft["fingerprint"])
        with pytest.raises(ValueError, match="owner approval"):
            console.approve(draft["batch"], approval)
        assert all(t["display_status"] == "needs approval" for t in console.state()["tasks"])
        worker._binding = replace(worker._binding, approved_scope="0" * 64)
        with pytest.raises(ValueError, match="owner approval"):
            console.approve(draft["batch"], approval)
        worker._binding = replace(worker._binding, approved_scope=draft["fingerprint"])
        with ledger._write() as db:
            db.execute("UPDATE tasks SET objective='tampered' WHERE id=?", (f"{mvp.PROJECT}/M01",))
        with pytest.raises(ValueError, match="Task scope changed"):
            console.approve(draft["batch"], approval)
        with ledger._write() as db:
            db.execute("UPDATE tasks SET objective=? WHERE id=?", (receipt["tasks"][0]["objective"], f"{mvp.PROJECT}/M01"))
        console.approve(draft["batch"], approval)
        console.queue(QueueInput(running=True, confirm=True))
        dispatcher = SerialDispatcher(ledger, worker, capacity_group=pilot.PILOT_GROUP)
        assert await dispatcher.run_scheduled(admit=console.admitted) == "worker_locked"
        assert "turn/start" not in [name for name, _ in peer.calls]

        async def pause_after_first(claim, outcome):
            assert claim.task_id == f"{mvp.PROJECT}/M01"
            assert outcome == ("needs_reconciliation" if recover_after_restart else "candidate")
            console.queue(QueueInput(running=False, confirm=True))

        original_request = peer.request
        if recover_after_restart:
            async def lose_terminal(name, params=None):
                result = await original_request(name, params)
                if name == "turn/start":
                    peer.attempt_events.clear()
                return result

            monkeypatch.setattr(peer, "request", lose_terminal)

        monkeypatch.setattr(pilot, "REAL_PILOT_EXECUTION_ENABLED", True)
        await dispatcher.run_scheduled(admit=console.admitted, after_attempt=pause_after_first)
        if recover_after_restart:
            restarted = TaskLedger(ledger.database, fixture_root=data)
            recovered_console = OperatorConsole(restarted)
            recovered_console.native = pilot.PilotWorker(peer, worker._binding, restarted)
            held = restarted.active_attempt()
            assert held
            peer.thread["status"] = {"type": "notLoaded"}
            peer.thread["turns"][-1]["status"] = "interrupted"
            with pytest.raises(ValueError, match="cannot prove interruption"):
                await recovered_console.recover(held)
            assert restarted.active_attempt() == held
            if recovery == "automatic":
                await recovered_console.native.verify_runtime()
                recovered_console.queue(QueueInput(running=True, confirm=True))
                await recovered_console.reconcile_automatically(held)
                assert recovered_console.recovery and restarted.active_attempt() == held
                peer.thread["turns"][-1]["id"] = "different-native-turn"
                peer.thread["turns"][-1]["status"] = "completed"
                await recovered_console.reconcile_automatically(held)
                assert recovered_console.recovery and restarted.active_attempt() == held
                peer.thread["turns"][-1]["id"] = "turn-mvp-test"
                await recovered_console.reconcile_automatically(held)
                assert recovered_console.recovery is None
            else:
                peer.thread["turns"][-1]["status"] = "completed"
                assert await recovered_console.recover(held) == "candidate"
            assert restarted.active_attempt() is None
            with pytest.raises(ValueError, match="No exact native turn"):
                await recovered_console.recover(held)
        view = console.state()
        assert view["native_turns_used"] == 1
        assert next(t for t in view["tasks"] if t["id"].endswith("/M01"))["status"] == "candidate"
        assert next(t for t in view["tasks"] if t["id"].endswith("/M06"))["display_status"] == "waiting dependency"
        assert [name for name, _ in peer.calls].count("turn/start") == 1
        with pytest.raises(pilot.ProtocolError, match="allowlist"):
            await worker._transport.request("command/exec", {})
        with pytest.raises(pilot.ProtocolError, match="allowlist"):
            await worker._transport.request("thread/shellCommand", {})
        console.queue(QueueInput(running=True, confirm=True))
        monkeypatch.setattr(worker, "dispatched_count", lambda db: mvp.MAX_TURNS)
        with closing(ledger._connect()) as db:
            assert not console.admitted(db)

    asyncio.run(exercise())
