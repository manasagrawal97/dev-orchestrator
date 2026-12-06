"""Locked pilot and explicit synthetic peers. No production App Server is launched here."""
import asyncio
import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from dataclasses import replace
import subprocess

import pytest

from devo import codex_pilot as pilot
from devo.capacity_policy import assess_capacity
from devo.codex_stdio import ProtocolError, ServerMessage
from devo.delivery import run_managed_delivery_request
from devo.task_delivery import ManagedTaskDelivery
from devo.task_ledger import TaskLedger, TaskSpec
from devo.serial_dispatcher import SerialDispatcher
from devo.worker import ExecutionBlocked, ExecutionBlocker, NativeSession, NativeTurn, SessionState, TaskRequest
from devo.workspace_demo import answer_for

SCOPE = "test-personal-plus-scope"
HASH = sha256(SCOPE.encode()).hexdigest()


def raw_quota():
    return {
        "accountId": SCOPE, "ordinaryUsageAllowed": True,
        "rateLimitsByLimitId": {"codex": {
            "primary": {"usedPercent": 10, "windowDurationMins": 300},
            "secondary": {"usedPercent": 20, "windowDurationMins": 10080},
            "credits": {"hasCredits": False, "unlimited": False},
        }},
    }


def thread_reply(thread):
    return {"thread": thread, "approvalPolicy": "never", "modelProvider": "openai", "model": pilot.PILOT_MODEL,
            "activePermissionProfile": {"id": pilot.PILOT_PROFILE, "extends": None},
            "cwd": thread["cwd"], "runtimeWorkspaceRoots": [thread["cwd"]],
            "sandbox": {"type": "workspaceWrite", "networkAccess": False, "writableRoots": [],
                        "excludeTmpdirEnvVar": True, "excludeSlashTmp": True}}


class Peer:
    available = True

    def __init__(self, profile: Path):
        self.profile = profile
        self.attempt_events = []
        self.calls = []
        self.thread = None
        self.quota = raw_quota()
        self.version = pilot.PILOT_VERSION
        self.plan = "plus"
        self.backend = "mxc"
        self.config_network = False
        self.layers = []

    async def request(self, name, params=None):
        self.calls.append((name, params))
        if name == "initialize":
            return {"userAgent": f"codex-cli/{self.version}", "codexHome": str(self.profile),
                    "platformFamily": "windows", "platformOs": "windows"}
        if name == "config/read":
            return {"config": {
                "windows": {"sandbox": self.backend}, "default_permissions": pilot.PILOT_PROFILE,
                "approval_policy": "never", "model_provider": "openai", "web_search": "disabled",
                "permissions": {pilot.PILOT_PROFILE: {"filesystem": self.filesystem,
                                                     "network": {"enabled": self.config_network}}},
                "mcp_servers": {}, "features": pilot._FEATURES.copy(),
            }, "layers": self.layers}
        if name == "windowsSandbox/readiness":
            return {"status": "ready"}
        if name == "account/read":
            return {"account": {"type": "chatgpt", "planType": self.plan}}
        if name == "account/rateLimits/read":
            return self.quota
        if name == "thread/start":
            self.thread = {"id": "thread-simulated", "sessionId": "session-simulated", "cwd": params["cwd"],
                           "status": {"type": "idle"}, "turns": [], "modelProvider": "openai"}
            return thread_reply(self.thread)
        if name in ("thread/read", "thread/resume"):
            return thread_reply(self.thread)
        if name == "turn/start":
            assert params["serviceTierForTurn"] == "default"
            assert set(params) == {"threadId", "clientUserMessageId", "input", "serviceTierForTurn"}
            turn = {"id": "turn-simulated", "status": "completed", "error": None}
            self.thread["turns"] = [turn]
            (Path(self.thread["cwd"]) / "labels.py").write_text(
                'def normalize_label(value):\n    return "-".join(value.lower().split()) or "unknown"\n',
                encoding="utf-8",
            )
            self.attempt_events.append(ServerMessage("turn/completed", {"threadId": self.thread["id"], "turn": turn}, None))
            return {"turn": turn}
        raise AssertionError(f"Unexpected simulated RPC {name}")

    async def notify(self, name):
        assert name == "initialized"

    async def receive(self, timeout):
        return self.attempt_events.pop(0)

    async def close(self):
        pass


class SimulatedTransport(pilot._PilotTransport):
    @property
    def execution_blockers(self):
        return tuple(blocker for blocker in super().execution_blockers if blocker != ExecutionBlocker.MILESTONE_LOCK)


@pytest.fixture
def setup(tmp_path):
    ledger = TaskLedger(tmp_path / "trusted.sqlite3", fixture_root=tmp_path)
    ledger.managed.register_project(pilot.PILOT_PROJECT, {"labels.py": "pass\n"}, group=pilot.PILOT_GROUP)
    ledger.submit((TaskSpec("P02", pilot.PILOT_PROJECT, "Normalize", ("Only labels.py",),
                            approval_ref="fixture-approval", allowed_paths=("labels.py",), validation_id="pilot-p02"),))
    with ledger._connect() as db:
        token = db.execute("SELECT token FROM fixture_projects").fetchone()[0]
    binding = pilot.PilotBinding(tmp_path / "codex.exe", tmp_path, token, HASH)
    peer = Peer(tmp_path)
    worker = pilot.PilotWorker(peer, binding, ledger)
    peer.filesystem = worker._filesystem
    return ledger, peer, worker


def test_real_lock_and_direct_rpc_rejected_before_wire(setup):
    ledger, peer, worker = setup
    async def run():
        await worker.verify_runtime()
        transport = worker._transport
        assert set(transport.execution_blockers) == {ExecutionBlocker.MILESTONE_LOCK, ExecutionBlocker.CONTAINMENT_UNVERIFIED}
        for method in ("command/exec", "command/exec/write", "process/spawn", "fs/writeFile",
                       "thread/shellCommand", "review/start", "account/rateLimitResetCredit/consume"):
            with pytest.raises(ProtocolError, match="allowlist"):
                await transport.request(method, {})
        for method in ("thread/start", "thread/resume", "turn/start", "turn/interrupt"):
            with pytest.raises(ExecutionBlocked):
                await transport.request(method, {})
        assert await SerialDispatcher(ledger, worker, capacity_group=pilot.PILOT_GROUP).run_scheduled() == "worker_locked"
        assert await SerialDispatcher(ledger, worker, capacity_group=pilot.PILOT_GROUP).run_until_idle() == "worker_locked"
        assert all(name not in pilot._TURN_METHODS for name, _ in peer.calls)
    asyncio.run(run())


def test_wrong_checksum_version_and_containment(setup, tmp_path):
    _, peer, worker = setup
    binary = tmp_path / "codex.exe"
    binary.write_bytes(b"wrong binary")
    with pytest.raises(ValueError, match="checksum"):
        pilot.verify_portable_binary(binary)
    peer.version = "0.154.0"
    with pytest.raises(ProtocolError, match="0.173.0"):
        asyncio.run(worker._initialize(expected_home=tmp_path, expected_version=pilot.PILOT_VERSION, windows=True))
    token = worker._binding.repository_token
    proof = pilot.ContainmentEvidence(pilot.PILOT_BINARY_SHA256, pilot._digest(worker._policy),
                                     token, pilot.REQUIRED_CONTAINMENT - {"off_host_network"})
    assert not proof.matches(worker._policy, token)
    assert not pilot.ContainmentEvidence(pilot.PILOT_BINARY_SHA256, "0"*64, token,
                                         pilot.REQUIRED_CONTAINMENT).matches(worker._policy, token)
    async def unpermitted_turn():
        enabled_fixture = SimulatedTransport(peer, containment_matches=True)
        with pytest.raises(ProtocolError, match="dispatch permit"):
            await enabled_fixture.request("turn/start", {
                "threadId": "unowned", "clientUserMessageId": "missing", "input": [],
            })
        assert all(method != "turn/start" for method, _ in peer.calls)
    asyncio.run(unpermitted_turn())
    enabling = SimulatedTransport(peer, containment_matches=False)
    with pytest.raises(ExecutionBlocked) as exc:
        enabling.require_execution()
    assert ExecutionBlocker.CONTAINMENT_UNVERIFIED in exc.value.blockers


@pytest.mark.parametrize("change", ["fallback", "network", "filesystem"])
def test_effective_mxc_profile_rejects_drift(setup, change):
    _, peer, worker = setup
    if change == "fallback":
        peer.backend = "elevated"
    elif change == "network":
        peer.config_network = True
    else:
        peer.filesystem = {":minimal": "read"}
    with pytest.raises(ProtocolError, match="Strict MXC"):
        asyncio.run(worker.verify_runtime())


@pytest.mark.parametrize("kind", ["account", "plan", "missing", "exhausted", "credits", "credit_unknown", "credit_balance", "expired_reset"])
def test_fresh_quota_and_funding_fail_closed(setup, kind):
    _, peer, worker = setup
    bucket = peer.quota["rateLimitsByLimitId"]["codex"]
    if kind == "account":
        peer.quota["accountId"] = "different"
    elif kind == "plan":
        peer.plan = "pro"
    elif kind == "missing":
        bucket.pop("secondary")
    elif kind == "exhausted":
        bucket["secondary"]["usedPercent"] = 100
    elif kind == "credits":
        bucket["credits"]["hasCredits"] = True
    elif kind == "credit_unknown":
        bucket.pop("credits")
    elif kind == "credit_balance":
        bucket["credits"]["balance"] = "1"
    else:
        bucket["primary"]["resetsAt"] = int((datetime.now(UTC) - timedelta(hours=1)).timestamp())
    if kind in ("account", "plan"):
        with pytest.raises(pilot.WorkerAuthenticationError):
            asyncio.run(worker.capacity())
    else:
        capacity = asyncio.run(worker.capacity())
        recorded = assess_capacity(capacity, worker.capacity_identity, datetime.now(UTC).timestamp(),
                                   required_after=None, previous_telemetry=None, metadata_error=None,
                                   known_windows=pilot._REQUIRED_WINDOWS, reset_floor=None, previously_blocked=False)
        assert recorded.blocker is not None


def test_scheduled_only_and_unbound_task_or_workspace_refused(setup, tmp_path):
    ledger, peer, worker = setup

    async def record(_):
        raise AssertionError("Unowned task advanced")

    async def run():
        worker._transport = SimulatedTransport(peer, containment_matches=True)
        await worker.verify_runtime()
        assert await SerialDispatcher(ledger, worker, capacity_group="wrong").run_scheduled() == "worker_locked"
        with pytest.raises(ProtocolError, match="lease"):
            await worker.start(TaskRequest("unknown", tmp_path, "do not start"), record_session=record)
        dispatch = SerialDispatcher(ledger, worker, capacity_group=pilot.PILOT_GROUP)
        capacity = await worker.capacity()
        claim, _ = ledger.claim_scheduled(dispatch.owner, pilot.PILOT_GROUP, worker.capacity_identity,
                                         capacity, lease_seconds=60)
        assert claim
        claim = ledger.managed.prepare(claim)
        ledger.begin_dispatch(claim)
        with pytest.raises(ProtocolError, match="workspace"):
            await worker.start(TaskRequest(claim.attempt_id, tmp_path, "outside"), record_session=record)
        with pytest.raises(ProtocolError, match="reconciliation"):
            await worker.resume(TaskRequest(claim.attempt_id, claim.workspace, "retry"),
                                NativeSession("codex", "prior", "prior"), record_session=record)
        with ledger._write() as db:
            db.executemany("""
                INSERT INTO attempts (id, task_id, phase, capacity_group, created_at, updated_at, intent_at)
                VALUES (?, 'P02', 'stopped', ?, ?, ?, ?)
            """, ((f"previous-{i}", pilot.PILOT_GROUP, ledger.now(), ledger.now(), ledger.now())
                  for i in range(pilot.MAX_PILOT_TURNS)))
        with pytest.raises(ProtocolError, match="four-dispatch"):
            await worker.start(TaskRequest(claim.attempt_id, claim.workspace, "outside budget"),
                               record_session=record)
        assert all(method not in pilot._TURN_METHODS for method, _ in peer.calls)
    asyncio.run(run())


def test_simulated_peer_dispatch_reconciliation_validation_and_trusted_delivery(setup, monkeypatch):
    ledger, peer, worker = setup
    delivery = ManagedTaskDelivery(ledger)
    receiver = delivery.provision_fixture_remote(pilot.PILOT_PROJECT)

    async def run():
        worker._transport = SimulatedTransport(peer, containment_matches=True)
        await worker.verify_runtime()
        dispatch = SerialDispatcher(ledger, worker, capacity_group=pilot.PILOT_GROUP,
                                    operation_timeout=30, lease_seconds=90)
        assert await dispatch.run_scheduled() == "idle"
        assert any(method == "turn/start" for method, _ in peer.calls)
        native = NativeTurn(NativeSession("codex", "thread-simulated", "session-simulated"), "turn-simulated")
        stopped = await worker.inspect_session(native)
        assert stopped and stopped.state is SessionState.STOPPED
        peer.thread["status"] = {"type": "active"}
        active = await worker.inspect_session(native)
        assert active and active.state is SessionState.ACTIVE
        assert await worker.inspect_session(NativeTurn(native.session, "different")) is None
        return ledger.tasks()[0]["attempt_id"]

    attempt = asyncio.run(run())

    class ConfinedFixture:
        def authorize(self, token):
            assert token == worker._binding.repository_token

        def run(self, task_id, expected_sha, evidence, *, timeout):
            # Assert the precise sealed candidate reaches the fixed validator.
            assert task_id == "P02" and timeout == 5 and len(expected_sha) == 64
            assert len(evidence.files) == 1 and b"normalize_label" in evidence.files[0].content
            return subprocess.CompletedProcess([], 0, b"PASS P02\n", b"")

    ledger.managed._pilot_validator = ConfinedFixture()
    assert ledger.managed.validate(attempt, "pilot-p02") == "passed"
    review, = [item for item in ledger.managed.inbox() if item["category"] == "review"]
    answer_for(ledger, review, "approve")
    ref = delivery.destination(attempt)
    request = delivery.authorize(attempt, ref, authority="fixture owner")
    result = run_managed_delivery_request(ledger, request, confirm_runner_delivery=True)
    assert result["state"] == "published" and delivery.git.ref(receiver, ref) == result["commit_id"]



@pytest.mark.parametrize("late", ["credits", "partial"])
def test_late_restriction_persists_before_turn_dispatch(setup, late):
    ledger, peer, worker = setup
    first = peer.request
    reads = 0

    async def reply(method, params=None):
        nonlocal reads
        if method == "account/rateLimits/read":
            reads += 1
            if reads == 2:
                buckets = peer.quota["rateLimitsByLimitId"]
                if late == "credits":
                    buckets["codex"]["credits"]["hasCredits"] = True
                else:
                    buckets["codex"].pop("secondary")
                    buckets["additional"] = {"primary": {"usedPercent": 100, "windowDurationMins": 120}}
        return await first(method, params)

    async def run():
        peer.request = reply
        worker._transport = SimulatedTransport(peer, containment_matches=True)
        await worker.verify_runtime()
        dispatch = SerialDispatcher(ledger, worker, capacity_group=pilot.PILOT_GROUP,
                                    operation_timeout=30, lease_seconds=90)
        assert await dispatch.run_scheduled() == "needs_reconciliation"
        assert ledger.active_attempt() is not None
        assert reads == 2
        reopened = TaskLedger(ledger.database)
        with reopened._connect() as db:
            state = reopened._capacity_row(db, pilot.PILOT_GROUP, worker.capacity_identity)
            assert state["blocker"] == ("capacity_unknown" if late == "credits" else "account_capacity")
            if late == "partial":
                assert ["additional", "primary"] in json.loads(state["known_windows"])
        assert any(method == "thread/start" for method, _ in peer.calls)
        assert all(method != "turn/start" for method, _ in peer.calls)

    asyncio.run(run())



def test_simulated_question_parks_and_resumes_the_exact_native_thread(tmp_path):
    ledger = TaskLedger(tmp_path / "pilot.sqlite3", fixture_root=tmp_path)
    ledger.managed.register_project(pilot.PILOT_PROJECT, {"durations.py": "pass\n"}, group=pilot.PILOT_GROUP)
    ledger.submit((TaskSpec("P01", pilot.PILOT_PROJECT, "Format", ("Only durations.py",),
                            approval_ref="fixture-approval", allowed_paths=("durations.py",),
                            validation_id="pilot-p01"),))
    with ledger._connect() as db:
        token = db.execute("SELECT token FROM fixture_projects").fetchone()[0]

    class ParkingPeer(Peer):
        started = 0

        async def request(self, name, params=None):
            if name == "turn/interrupt":
                self.calls.append((name, params))
                assert params["turnId"] == "parked"
                terminal = {"id": "parked", "status": "interrupted", "error": None}
                self.thread["turns"] = [terminal]
                self.attempt_events.append(ServerMessage(
                    "turn/completed", {"threadId": self.thread["id"], "turn": terminal}, None))
                return {}
            if name == "thread/resume":
                self.thread["status"] = {"type": "idle"}
            if name != "turn/start":
                return await super().request(name, params)
            self.calls.append((name, params))
            self.started += 1
            if self.started == 1:
                self.attempt_events.append(ServerMessage("item/tool/requestUserInput", {
                    "threadId": self.thread["id"], "turnId": "parked", "isBlocking": False,
                    "questions": [{"id": "format", "header": "Requirement", "question": "Pad minutes?",
                                   "options": None}],
                }, 7))
                return {"turn": {"id": "parked", "status": "inProgress"}}
            assert "minutes unpadded" in params["input"][0]["text"]
            (Path(self.thread["cwd"]) / "durations.py").write_text(
                'def format_duration(seconds):\n    return f"{seconds//60}:{seconds%60:02}"\n', encoding="utf-8")
            terminal = {"id": "resumed", "status": "completed", "error": None}
            self.thread["turns"].append(terminal)
            self.attempt_events.append(ServerMessage(
                "turn/completed", {"threadId": self.thread["id"], "turn": terminal}, None))
            return {"turn": terminal}

    peer = ParkingPeer(tmp_path)
    binding = pilot.PilotBinding(tmp_path / "codex.exe", tmp_path, token, HASH)
    worker = pilot.PilotWorker(peer, binding, ledger)
    peer.filesystem = worker._filesystem
    worker._transport = SimulatedTransport(peer, containment_matches=True)

    async def run():
        await worker.verify_runtime()
        dispatcher = SerialDispatcher(ledger, worker, capacity_group=pilot.PILOT_GROUP,
                                      operation_timeout=30, lease_seconds=90)
        assert await dispatcher.run_scheduled() == "idle"
        assert ledger.tasks()[0]["status"] == "waiting_decision"
        question, = ledger.managed.inbox()
        answer_for(ledger, question, "minutes unpadded")
        peer.thread["status"] = {"type": "notLoaded"}
        assert await dispatcher.run_scheduled() == "idle"
        first, resumed = ledger.attempts()
        assert resumed["previous_attempt_id"] == first["id"]
        assert first["workspace"] == resumed["workspace"] and ledger.tasks()[0]["status"] == "candidate"
        names = [name for name, _ in peer.calls]
        assert names.count("thread/start") == 1
        assert names.index("thread/read") < names.index("thread/resume")

    asyncio.run(run())



def test_deny_only_rules_and_runtime_binding(setup, tmp_path):
    ledger, peer, worker = setup
    config = tmp_path / "config.toml"
    rules = tmp_path / "rules"
    rules.mkdir()
    rule = rules / "pilot.rules"
    peer.layers = [{"name": {"type": "user", "file": str(config)}}]

    async def run():
        rule.write_text('prefix_rule(pattern=["fixture"], decision="allow")', encoding="utf-8")
        with pytest.raises(ProtocolError, match="outside the literal pilot deny policy"):
            await worker.verify_runtime()
        rule.write_text('prefix_rule(pattern=["fixture"])', encoding="utf-8")
        with pytest.raises(ProtocolError, match="outside the literal pilot deny policy"):
            await worker.verify_runtime()
        rule.write_text('prefix_rule(pattern=["fixture"], decision="forbidden")', encoding="utf-8")
        digest = pilot._review_rule_files(peer.layers)
        worker._binding = replace(worker._binding, containment=pilot.ContainmentEvidence(
            pilot.PILOT_BINARY_SHA256, pilot._digest(worker._policy), worker._binding.repository_token,
            pilot.REQUIRED_CONTAINMENT, digest, pilot.PILOT_RUNTIME_MANIFEST_SHA256,
        ))
        await worker.verify_runtime()
        assert worker._transport.execution_blockers == (ExecutionBlocker.MILESTONE_LOCK,)
        rule.write_text('prefix_rule(pattern=["different"], decision="forbidden")', encoding="utf-8")
        await worker.verify_runtime()
        assert ExecutionBlocker.CONTAINMENT_UNVERIFIED in worker._transport.execution_blockers
    asyncio.run(run())


def test_thread_requires_effective_profile_and_no_escalation(setup):
    _, peer, worker = setup

    async def run():
        expected = worker._repo.primary
        transport = SimulatedTransport(peer, containment_matches=True)
        params = {"cwd": str(expected), "ephemeral": False}
        result = await transport.request("thread/start", params)
        assert result["thread"]["cwd"] == str(expected)
        assert peer.calls[-1][1]["approvalPolicy"] == "never"
        assert peer.calls[-1][1]["allowProviderModelFallback"] is False
        assert peer.calls[-1][1]["permissions"] == pilot.PILOT_PROFILE

        request = peer.request

        async def drift(method, parameters):
            response = await request(method, parameters)
            response["runtimeWorkspaceRoots"] += [str(expected.parent)]
            return response

        peer.request = drift
        with pytest.raises(ProtocolError, match="exact offline"):
            await transport.request("thread/start", params)
        peer.attempt_events.append(ServerMessage(
            "item/commandExecution/requestApproval", {}, 99,
        ))
        with pytest.raises(ProtocolError, match="permission changes are disabled"):
            await transport.receive()
        peer.attempt_events.append(ServerMessage("item/tool/requestUserInput", {
            "threadId": "t", "turnId": "1", "isBlocking": True,
            "questions": [{"id": "q", "header": "Test", "question": "Test?", "isSecret": True}],
        }, 100))
        with pytest.raises(ProtocolError, match="non-secret project decision"):
            await worker.next_event()
    asyncio.run(run())


def test_packaged_integrity_pins_companions_and_rejects_extra_files(tmp_path, monkeypatch):
    package = tmp_path / "package"
    bin_dir = package / "bin"
    bin_dir.mkdir(parents=True)
    executable = bin_dir / "codex.exe"
    companion = bin_dir / "codex-code-mode-host.exe"
    executable.write_bytes(b"entrypoint")
    companion.write_bytes(b"companion")
    files = {"bin/codex.exe": sha256(executable.read_bytes()).hexdigest(),
             "bin/codex-code-mode-host.exe": sha256(companion.read_bytes()).hexdigest()}
    manifest = json.dumps({"files": files}).encode()
    (package / "devo-runtime-sha256.json").write_bytes(manifest)
    monkeypatch.setattr(pilot, "PILOT_BINARY_SHA256", files["bin/codex.exe"])
    monkeypatch.setattr(pilot, "PILOT_RUNTIME_MANIFEST_SHA256", sha256(manifest).hexdigest())
    pilot.verify_portable_binary(executable)
    companion.write_bytes(b"changed")
    with pytest.raises(ValueError, match="checksum mismatch: bin/codex-code-mode-host.exe"):
        pilot.verify_portable_binary(executable)
    companion.unlink()
    with pytest.raises(ValueError, match="incomplete: bin/codex-code-mode-host.exe"):
        pilot.verify_portable_binary(executable)
    companion.write_bytes(b"companion")
    (bin_dir / "unexpected.dll").write_bytes(b"fixture")
    with pytest.raises(ValueError, match="Unexpected portable runtime entry"):
        pilot.verify_portable_binary(executable)
