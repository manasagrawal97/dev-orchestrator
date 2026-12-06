"""Local operator controls backed by the automation ledger."""
import asyncio
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from difflib import unified_diff
import json
import logging
from pathlib import Path
import sqlite3
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from typing import Annotated

from .codex_pilot import PILOT_GROUP, PilotWorker
from .delivery import run_managed_delivery_request
from . import mvp_batch as mvp
from .mvp_batch import fingerprint
from .managed_tasks import VALIDATION_ID
from .serial_dispatcher import SerialDispatcher
from .simulated_worker import Scenario, SimulatedWorker
from .task_delivery import ManagedTaskDelivery
from .task_ledger import TaskLedger, TaskSpec, TransitionError
from .task_worktrees import WorkspaceError
from .worker import AccountCapacity, AccountState, CapacityIdentity, EventKind, NativeSession, NativeTurn, QuotaBucket
from .worker import OutcomeStatus, QuotaWindow, SessionInspection, SessionState

FIXTURE_GROUP = "operator-fixture"
ProjectKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{1,39}$")]
TaskKey = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}$")]
Line = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
OPERATOR = "Local operator via Operator Console"
log = logging.getLogger(__name__)


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProjectInput(Body):
    id: ProjectKey
    confirm: Literal[True]


class TaskInput(Body):
    id: TaskKey
    objective: Line
    criteria: list[Line] = Field(min_length=1, max_length=12)
    dependencies: list[TaskKey] = Field(default_factory=list, max_length=20)
    fixture: Literal["success", "ask", "correction"] = "success"


class BatchInput(Body):
    project: ProjectKey
    tasks: list[TaskInput] = Field(min_length=1, max_length=20)
    correction_retries: Literal[0, 1] = 0


class Approval(Body):
    fingerprint: Digest
    confirm: Literal[True]


class QueueInput(Body):
    running: bool
    confirm: Literal[True]


class Answer(Body):
    attempt: str
    request: str | int
    workspace: str
    digest: Digest
    answer: Line


class Publication(Body):
    attempt: str
    digest: Digest


class ReviewInput(Body):
    candidates: list[Publication] = Field(min_length=1, max_length=20)
    confirm: Literal[True]


class BaselineInput(Body):
    commit: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{40}$")]
    confirm: Literal[True]


class ReconcileInput(Body):
    confirm: Literal[True]


class FixtureWorker(SimulatedWorker):
    """Uses the same provider boundary, with SQLite as the simulated durable receipt."""
    capacity_identity = CapacityIdentity("simulation", "operator-fixtures")

    def __init__(self, ledger: TaskLedger):
        super().__init__()
        self.ledger = ledger

    async def capacity(self):
        now = datetime.now(UTC)
        return AccountCapacity(AccountState.HOSTED_ACCOUNT, now, True, (
            QuotaBucket("codex", "Fixture quota", QuotaWindow(28, 300, now + timedelta(hours=2)),
                        QuotaWindow(14, 10080, now + timedelta(days=4)), False, False),
        ), self.capacity_identity)

    def _outcome(self, task):
        with closing(self.ledger._connect()) as db:
            r = db.execute("""
                SELECT ot.scenario, a.previous_attempt_id
                FROM attempts a JOIN operator_tasks ot ON ot.task_id = a.task_id WHERE a.id = ?
            """, (task.correlation_id,)).fetchone()
        if r is None:
            raise WorkspaceError("Fixture attempt does not have operator scope")
        return r["scenario"], r["previous_attempt_id"] is not None

    def _write_result(self, task, outcome):
        scenario, resumed = outcome
        if scenario != "ask" or resumed:
            self.ledger.managed.worktrees.fixture_file(task.workspace, "result.txt").write_text(
                "INCOMPLETE\n" if scenario == "correction" and not resumed else "READY\n",
                encoding="utf-8",
            )

    async def start(self, task, *, record_session):
        key = task.instructions.split("\n", 1)[0].removeprefix("Task ")
        outcome = self._outcome(task)
        self.scenarios[key] = Scenario.INPUT if outcome == ("ask", False) else Scenario.SUCCESS
        turn = await super().start(task, record_session=record_session)
        self._write_result(task, outcome)
        return turn

    async def inspect_session(self, turn):
        with closing(self.ledger._connect()) as db:
            row = db.execute("""
                SELECT a.workspace FROM attempts a JOIN provider_sessions s ON a.session_id=s.id
                WHERE a.phase='stopped' AND a.provider_outcome IN ('completed','interrupted')
                AND a.turn_id=? AND s.thread_id=? AND s.native_session_id=? AND s.provider='simulation'
            """, (turn.turn_id, turn.session.thread_id, turn.session.session_id)).fetchone()
        if row is None:
            return None
        return SessionInspection(turn, Path(row["workspace"]), self.capacity_identity, SessionState.STOPPED)

    async def resume(self, task, session, *, record_session):
        if self._active is not None:
            raise WorkspaceError("Fixture worker is already active")
        outcome = self._outcome(task)
        await record_session(session)
        self._write_result(task, outcome)
        turn = NativeTurn(session, f"turn-{task.correlation_id}")
        self._active = turn
        self._emit(turn, EventKind.TURN_STARTED)
        self._script(turn, Scenario.SUCCESS)
        return turn



class OperatorConsole:
    def __init__(self, ledger: TaskLedger, *, native: PilotWorker | None = None):
        if ledger.managed is None:
            raise ValueError("Operator console requires an isolated fixture root")
        self.ledger = ledger
        self.native = native
        self.fixture = FixtureWorker(ledger)
        self.delivery = ManagedTaskDelivery(ledger)
        self.last_result = "idle"
        self.monitor = {}
        with ledger._write() as db:
            db.execute("CREATE TABLE IF NOT EXISTS operator_state (id INTEGER PRIMARY KEY CHECK(id=1), running INTEGER NOT NULL)")
            db.execute("INSERT OR IGNORE INTO operator_state VALUES (1,0)")
            db.execute("""CREATE TABLE IF NOT EXISTS operator_batches (
                id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id),
                fingerprint TEXT NOT NULL, policy TEXT NOT NULL, approval TEXT
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS operator_tasks (
                task_id TEXT PRIMARY KEY REFERENCES tasks(id), batch TEXT NOT NULL REFERENCES operator_batches(id),
                scenario TEXT NOT NULL, corrections INTEGER NOT NULL DEFAULT 0
            )""")

    def admitted(self, db: sqlite3.Connection) -> bool:
        if self.native and self.native.mvp_scope() is not None:
            if self.native.dispatched_count(db) >= mvp.MAX_TURNS:
                return False
        return bool(db.execute("SELECT running FROM operator_state WHERE id=1").fetchone()[0])

    def register(self, body: ProjectInput):
        if body.id == mvp.PROJECT:
            raise ValueError("Use the exact owner-prepared native enrollment for this project")
        path = self.ledger.managed.register_project(body.id, {"result.txt": "INITIAL\n"}, group=FIXTURE_GROUP)
        self.delivery.provision_fixture_remote(body.id)
        return {"id": body.id, "workspace": str(path), "paths": ["result.txt"], "validation": VALIDATION_ID}

    def submit(self, body: BatchInput):
        project = body.project
        with self.ledger._write() as db:
            row = self.delivery._project(db, project)
            if db.execute("SELECT capacity_group FROM projects WHERE id=?", (project,)).fetchone()[0] != FIXTURE_GROUP:
                raise ValueError("Console task intake requires a registered disposable fixture")
            scope = body.model_dump() | {"paths": ["result.txt"], "validation": VALIDATION_ID,
                                        "repository": row["repository_token"], "base": row["repository_base"]}
            return self._submit_scope(db, scope)

    def submit_native(self, body: ReconcileInput):
        scope = self.native.mvp_scope() if self.native else None
        if scope is None:
            raise ValueError("Connect the exact prepared disposable native project")
        with self.ledger._write() as db:
            repository, _ = self.delivery._target(db, mvp.PROJECT)
            if (repository.token, repository.base) != (scope["repository"], scope["base"]):
                raise ValueError("Prepared repository identity changed")
            existing = db.execute("SELECT id,fingerprint FROM operator_batches WHERE project=?", (mvp.PROJECT,)).fetchall()
            if existing:
                if len(existing) == 1 and existing[0]["fingerprint"] == fingerprint(scope):
                    return {"batch": existing[0]["id"], "fingerprint": existing[0]["fingerprint"]}
                raise ValueError("A different batch already exists for the native fixture")
            return self._submit_scope(db, scope)

    def _submit_scope(self, db, scope):
        project = scope["project"]
        batch, digest = uuid4().hex, fingerprint(scope)
        db.execute("INSERT INTO operator_batches (id,project,fingerprint,policy) VALUES (?,?,?,?)",
                   (batch, project, digest, json.dumps(scope)))
        specs = [TaskSpec(f"{project}/{task['id']}", project, task["objective"], tuple(task["criteria"]),
                          task.get("priority", 0), None, tuple(f"{project}/{d}" for d in task["dependencies"]),
                          tuple(task.get("paths", scope.get("paths", ()))), task.get("validation", scope["validation"]))
                 for task in scope["tasks"]]
        self.ledger.submit(specs, transaction=db)
        db.executemany("INSERT INTO operator_tasks (task_id,batch,scenario) VALUES (?,?,?)",
                       [(spec.id, batch, task["fixture"]) for spec, task in zip(specs, scope["tasks"])])
        return {"batch": batch, "fingerprint": digest}

    def approve(self, batch, body: Approval):
        with self.ledger._write() as db:
            row = db.execute("SELECT * FROM operator_batches WHERE id=?", (batch,)).fetchone()
            if row is None or row["fingerprint"] != body.fingerprint:
                raise ValueError("Batch scope changed")
            scope = json.loads(row["policy"])
            if row["project"] == mvp.PROJECT and (self.native is None or not self.native.mvp_approved(scope)):
                raise ValueError("The owner approval for this exact native batch is missing")
            if row["approval"]:
                return
            repository, _ = self.delivery._target(db, row["project"])
            if fingerprint(scope) != body.fingerprint or repository.token != scope["repository"] or repository.base != scope["base"]:
                raise ValueError("Batch scope changed before approval")
            tasks = db.execute("""SELECT t.*, ot.scenario, fs.paths, fs.validation_id FROM operator_tasks ot
                    JOIN tasks t ON t.id=ot.task_id JOIN fixture_scopes fs ON fs.task_id=t.id
                    WHERE ot.batch=? ORDER BY t.ordinal""", (batch,)).fetchall()
            if len(tasks) != len(scope["tasks"]):
                raise ValueError("Batch task count changed")
            for actual, spec in zip(tasks, scope["tasks"]):
                dependencies = [r[0] for r in db.execute("SELECT prerequisite_id FROM dependencies WHERE task_id=?", (actual["id"],))]
                if (actual["id"] != f"{row['project']}/{spec['id']}" or actual["project_id"] != row["project"]
                        or actual["objective"] != spec["objective"] or json.loads(actual["criteria"]) != spec["criteria"]
                        or actual["priority"] != spec.get("priority", 0) or actual["scenario"] != spec["fixture"]
                        or json.loads(actual["paths"]) != spec.get("paths", scope.get("paths", []))
                        or actual["validation_id"] != spec.get("validation", scope["validation"])
                        or actual["status"] != "pending"
                        or actual["approval_ref"] or set(dependencies) != {f"{row['project']}/{x}" for x in spec["dependencies"]}):
                    raise ValueError("Task scope changed before approval")
            ref = "operator-batch:" + body.fingerprint
            db.execute("UPDATE operator_batches SET approval=? WHERE id=?", (ref, batch))
            for task in tasks:
                db.execute("UPDATE tasks SET approval_ref=? WHERE id=?", (ref, task["id"]))
                self.ledger._history(db, task["id"], None, "batch_approved", {"batch": batch, "fingerprint": body.fingerprint})

    def queue(self, body: QueueInput):
        with self.ledger._write() as db:
            db.execute("UPDATE operator_state SET running=? WHERE id=1", (body.running,))

    def answer(self, body: Answer):
        match = next((row for row in self.ledger.managed.inbox()
                      if row["attempt_id"] == body.attempt and row["request_id"] == body.request), None)
        if (match is None or match["workspace_token"] != body.workspace or match["candidate_digest"] != body.digest
                or match["category"] not in ("requirement", "implementation")):
            raise ValueError("Decision is stale or outside this answer scope")
        self.ledger.managed.respond(task_id=match["task_id"], attempt_id=body.attempt, request_id=body.request,
            session=NativeSession(match["provider"], match["thread_id"], match["session"]),
            workspace_token=match["workspace_token"], authority=OPERATOR, response=body.answer)

    def candidate(self, attempt):
        with closing(self.ledger._connect()) as db, db:
            db.execute("BEGIN")
            a = self.ledger.managed._candidate(db, attempt)
            scope = self.ledger.managed._binding(db, a["task_id"])
            evidence = self.ledger.managed._evidence(scope)
            if evidence.digest != a["candidate_fingerprint"]:
                raise WorkspaceError("Candidate bytes changed")
            repo = self.ledger.managed._repository(scope)
            baseline = self.ledger.managed.worktrees.tree_entries(repo.common, a["candidate_base"])
            diff = []
            for name in evidence.changed:
                old = (self.ledger.managed.worktrees._git(repo.common, "show", f"{a['candidate_base']}:{name}")
                       if name in baseline else None)
                file = next((entry for entry in evidence.files if entry.path == name), None)
                new = None if file is None else file.content
                try:
                    before = [] if old is None else old.decode().splitlines(keepends=True)
                    after = [] if new is None else new.decode().splitlines(keepends=True)
                except UnicodeDecodeError as exc:
                    raise ValueError("Candidate must be UTF-8 for console review") from exc
                diff.extend(unified_diff(before, after, fromfile=f"a/{name}", tofile=f"b/{name}"))
            rows = db.execute("""SELECT status,exit_code,digest,stdout,stderr FROM task_validations
                                 WHERE attempt_id=? ORDER BY started_at""", (attempt,)).fetchall()
            return {"attempt": attempt, "task": a["task_id"], "digest": evidence.digest,
                    "scope": json.loads(scope["paths"]), "changed": evidence.changed, "base": a["candidate_base"],
                    "diff": "".join(diff), "validation": [dict(row) for row in rows]}

    def publish(self, body: ReviewInput):
        if len({record.attempt for record in body.candidates}) != len(body.candidates):
            raise ValueError("Duplicate candidates")
        decisions = self.ledger.managed.inbox()
        reviews = []
        for record in body.candidates:
            match = next((d for d in decisions if d["attempt_id"] == record.attempt and d["category"] == "review"), None)
            candidate = self.candidate(record.attempt)
            if (match is None or match["candidate_digest"] != record.digest or candidate["digest"] != record.digest
                    or not any(v["status"] == "passed" and v["digest"] == record.digest for v in candidate["validation"])
                    or match["state"] not in ("pending", "answered")):
                raise ValueError("Publication requires the exact validated candidate")
            reviews.append(match)
        results = []
        for match in reviews:
            try:
                if match["state"] == "pending":
                    self.ledger.managed.respond(task_id=match["task_id"], attempt_id=match["attempt_id"],
                        request_id=match["request_id"], session=NativeSession(match["provider"], match["thread_id"], match["session"]),
                        workspace_token=match["workspace_token"], authority=OPERATOR, response="approve")
                ref = self.delivery.destination(match["attempt_id"])
                request = self.delivery.authorize(match["attempt_id"], ref, authority=OPERATOR)
                row = run_managed_delivery_request(self.ledger, request, confirm_runner_delivery=True)
                results.append({key: row[key] for key in ("task_id", "state", "commit_id", "destination", "last_error")})
            except (ValueError, WorkspaceError, TransitionError) as error:
                results.append({"task_id": match["task_id"], "state":"blocked", "last_error": str(error)})
        return results

    def approve_baseline(self, task, body: BaselineInput):
        self.delivery.approve_baseline(task, body.commit, approval_ref="operator-baseline:" + uuid4().hex)

    def correction(self, task_id, attempt_id, *, owner_edit_exception=None):
        with self.ledger._write() as db:
            row = db.execute("""SELECT ot.corrections,b.policy,b.approval FROM operator_tasks ot
                       JOIN operator_batches b ON b.id=ot.batch WHERE ot.task_id=?""", (task_id,)).fetchone()
            if row is None or row["approval"] is None:
                return False
            policy = json.loads(row["policy"])
            allowance = policy["correction_retries"]
            if owner_edit_exception is None:
                if row["corrections"] >= allowance:
                    return False
            else:
                digest, authority, inspection = owner_edit_exception
                if (task_id != f"{mvp.PROJECT}/M09" or not authority.strip() or allowance != 1
                        or row["corrections"] != allowance or self.native is None or not self.native.mvp_approved(policy)
                        or self.native.dispatched_count(db) >= mvp.MAX_TURNS
                        or db.execute("SELECT running FROM operator_state WHERE id=1").fetchone()[0]
                        or db.execute("SELECT 1 FROM leases").fetchone()
                        or db.execute("SELECT 1 FROM history WHERE task_id=? AND kind='owner_edit_correction_authorized'",
                                      (task_id,)).fetchone()):
                    raise ValueError("The exact one-time M09 owner exception is unavailable")
            attempt = self.ledger.managed._candidate(db, attempt_id)
            bound = self.ledger.managed._binding(db, task_id)
            if attempt["approval_ref"] != row["approval"]:
                return False
            evidence = self.ledger.managed._evidence(bound)
            failed = db.execute("""SELECT 1 FROM task_validations WHERE attempt_id=? AND digest=? AND status='failed'""",
                                (attempt_id, evidence.digest)).fetchone()
            if evidence.digest != attempt["candidate_fingerprint"] or not failed:
                return False
            pending = db.execute("SELECT category,state FROM decisions WHERE attempt_id=?", (attempt_id,)).fetchall()
            if {(r["category"], r["state"]) for r in pending} != {("review","pending"), ("validation","pending")} or len(pending) != 2:
                return False
            instruction = "Correct the fixed validation failure within the existing file scope and acceptance criteria."
            authority_ref = row["approval"]
            if owner_edit_exception is not None:
                turn = NativeTurn(self.ledger._native_session(db, attempt["session_id"]), attempt["turn_id"])
                if (inspection.state is not SessionState.STOPPED or inspection.turn != turn
                        or inspection.workspace != Path(attempt["workspace"])
                        or inspection.identity != self.native.capacity_identity
                        or digest != evidence.digest):
                    raise ValueError("M09 failed candidate or native session changed")
                self.native._require_mvp_task(db, attempt, bound)
                authority_ref = authority
                instruction = ("Correct only taskapp/edit.py. Trim the supplied title before storing it, "
                               "so ' Edited ' becomes 'Edited'. Preserve the original task ID and completion "
                               "state and all omitted fields. Keep the existing acceptance criteria and file scope.")
                self.ledger._history(db, task_id, attempt_id, "owner_edit_correction_authorized",
                                     {"authority": authority, "digest": digest, "thread": turn.session.thread_id,
                                      "turn": turn.turn_id, "base": bound["base"], "max_dispatch_intents": mvp.MAX_TURNS})
            db.execute("""UPDATE decisions SET state='rejected', response='Candidate superseded after a failed validation',
                        response_authority=?, responded_at=? WHERE attempt_id=?""", (row["approval"], self.ledger.now(), attempt_id))
            self.ledger.managed._escalate(db, attempt, bound, evidence.digest, "implementation",
                                          "Apply the one preapproved validation correction.")
            db.execute("""UPDATE decisions SET state='answered',response=?,response_authority=?,responded_at=?
                       WHERE attempt_id=? AND category='implementation' AND state='pending'""",
                       (instruction, authority_ref, self.ledger.now(), attempt_id))
            db.execute("UPDATE operator_tasks SET corrections=corrections+1 WHERE task_id=?", (task_id,))
            self.ledger._history(db, task_id, attempt_id, "validation_correction_queued", {"digest": evidence.digest})
            self.ledger.managed._save_evidence(db, task_id, "parked", evidence)
            self.ledger._task_state(db, task_id, "waiting_decision", "decision_answered")
            return True

    async def authorize_mvp_edit_correction(self, attempt_id, digest, *, authority):
        """Owner-side authorization. The dispatcher still owns all native turns."""
        if self.native is None:
            raise ValueError("The enrolled native worker is required")
        task_id = f"{mvp.PROJECT}/M09"
        with closing(self.ledger._connect()) as db:
            attempt = self.ledger.managed._candidate(db, attempt_id)
            if attempt["task_id"] != task_id or attempt["candidate_fingerprint"] != digest:
                raise ValueError("The exact failed M09 candidate is required")
            prior = NativeTurn(self.ledger._native_session(db, attempt["session_id"]), attempt["turn_id"])
        inspection = await self.native.inspect_session(prior)
        if inspection is None or inspection.state is not SessionState.STOPPED:
            raise ValueError("M09's native turn cannot be proved stopped")
        if not self.correction(task_id, attempt_id, owner_edit_exception=(digest, authority, inspection)):
            raise ValueError("M09 is missing exact failed validation or pending review evidence")

    async def validate_candidate(self, task_id, attempt_id):
        with closing(self.ledger._connect()) as db:
            scope = self.ledger.managed._binding(db, task_id)
        status = await asyncio.to_thread(self.ledger.managed.validate, attempt_id, scope["validation_id"], timeout=20)
        if status == "failed":
            self.correction(task_id, attempt_id)

    async def after_attempt(self, claim, result):
        if result == "candidate":
            await self.validate_candidate(claim.task_id, claim.attempt_id)

    async def resume_validation(self, group):
        """Recover work with no validation intent. A running receipt requires operator review."""
        with closing(self.ledger._connect()) as db:
            work = db.execute("""
                SELECT t.id, w.candidate_attempt_id, v.status
                FROM tasks t JOIN projects p ON p.id=t.project_id
                JOIN task_workspaces w ON w.task_id=t.id JOIN attempts a ON a.id=w.candidate_attempt_id
                LEFT JOIN task_validations v ON v.attempt_id=a.id AND v.digest=w.digest
                LEFT JOIN operator_tasks ot ON ot.task_id=t.id
                LEFT JOIN operator_batches b ON b.id=ot.batch
                WHERE p.capacity_group=? AND t.status='candidate' AND a.phase='stopped'
                   AND (v.attempt_id IS NULL OR (v.status='failed' AND b.approval=t.approval_ref AND ot.corrections <
                          json_extract(b.policy,'$.correction_retries')))
                ORDER BY t.ordinal LIMIT 1
            """, (group,)).fetchone()
        if work is None:
            return
        if work["status"] == "failed":
            self.correction(work["id"], work["candidate_attempt_id"])
        else:
            await self.validate_candidate(work["id"], work["candidate_attempt_id"])

    async def recover(self, attempt):
        if self.native is None:
            raise ValueError("A verified native stopped-turn receipt is required")
        with closing(self.ledger._connect()) as db:
            row = db.execute("""SELECT a.*,l.owner FROM attempts a JOIN leases l ON l.attempt_id=a.id
                                WHERE a.id=? AND a.phase='reconciliation'""", (attempt,)).fetchone()
            if row is None or row["session_id"] is None or not row["turn_id"]:
                raise ValueError("No exact native turn to reconcile")
            native = self.ledger._native_session(db, row["session_id"])
        turn = NativeTurn(native, row["turn_id"])
        inspection = await self.native.inspect_session(turn)
        if (inspection is None or inspection.state is not SessionState.STOPPED or inspection.turn != turn
                or inspection.identity != self.native.capacity_identity or inspection.workspace != Path(row["workspace"])):
            raise ValueError("The prior turn cannot be proved stopped")
        evidence_ref = f"native:{native.thread_id}:{row['turn_id']}"
        if inspection.clean_terminal is OutcomeStatus.COMPLETED:
            return self._recover_completed(attempt, inspection, evidence_ref)
        if not inspection.loaded_idle:
            raise ValueError("Unloaded turn history alone cannot prove interruption or shutdown")
        self.ledger.confirm_stopped(attempt, evidence_ref=evidence_ref)
        with self.ledger._write() as db:
            self.ledger._task_state(db, row["task_id"], "blocked", "verified_stop_requires_review")
        return "blocked"

    def _recover_completed(self, attempt, inspection, evidence_ref):
        ledger = self.ledger
        with ledger._write() as db:
            row = db.execute("""SELECT a.* FROM attempts a JOIN leases l ON l.attempt_id=a.id
                                WHERE a.id=? AND a.phase='reconciliation'""", (attempt,)).fetchone()
            if (row is None or row["fatal_error_seen"] or row["provider_outcome"] != "unknown"
                    or inspection.turn != NativeTurn(ledger._native_session(db, row["session_id"]), row["turn_id"])
                    or inspection.workspace != Path(row["workspace"])
                    or db.execute("SELECT running FROM operator_state WHERE id=1").fetchone()[0]
                    or db.execute("SELECT 1 FROM decisions WHERE attempt_id=?", (attempt,)).fetchone()):
                raise ValueError("Pause the queue and prove the exact held completion without pending decisions")
            scope = ledger.managed._binding(db, row["task_id"])
            if scope is None or scope["lifecycle"] != "reconciliation" or scope["path"] != row["workspace"]:
                raise ValueError("Held task workspace changed")
            enrolled = db.execute("""
                SELECT t.*, p.workspace, p.capacity_group, f.root AS fixture_root, f.token AS fixture_repo,
                       COALESCE(s.approved_base, f.base) AS fixture_base, s.paths AS fixture_paths,
                       s.validation_id AS fixture_validation
                FROM tasks t JOIN projects p ON p.id=t.project_id
                JOIN fixture_projects f ON f.project_id=t.project_id
                JOIN fixture_scopes s ON s.task_id=t.id
                WHERE t.id=?
            """, (row["task_id"],)).fetchone()
            if enrolled is None or ledger._scope_digest(enrolled) != row["scope_digest"]:
                raise ValueError("Held task differs from the exact dispatch scope")
            self.native._require_mvp_task(db, row, scope)
            if scope["approved_base"]:
                self.delivery.verify_baseline(db, row["task_id"], scope["approved_base"])
            status, reason = ledger.managed.on_terminal(db, row, "candidate", None)
            if status != "candidate":
                raise ValueError("Verified completion did not produce an in-scope candidate")
            db.execute("UPDATE attempts SET provider_outcome='completed' WHERE id=?", (attempt,))
            ledger._phase(db, attempt, "stopped")
            ledger._task_state(db, row["task_id"], status, reason)
            ledger._history(db, row["task_id"], attempt, "provider_terminal_reconciled", {"evidence_ref": evidence_ref})
            db.execute("DELETE FROM leases WHERE attempt_id=?", (attempt,))
            return status

    async def loop(self):
        worker = self.native or self.fixture
        group = PILOT_GROUP if self.native else FIXTURE_GROUP
        observed = None
        dispatcher = SerialDispatcher(self.ledger, worker, capacity_group=group, operation_timeout=600, lease_seconds=665)
        while True:
            try:
                active = await asyncio.to_thread(self.ledger.active_attempt)
                if observed is None or self.ledger.now() - observed >= 45:
                    ready, cap = await worker.readiness(), await worker.capacity()
                    self.monitor = {"available": ready.available, "account": ready.account.value,
                                    "version": ready.version, "blockers": list(ready.execution_blockers),
                                    "included_confirmed": cap.ordinary_usage_allowed is True,
                                    "windows": [asdict(b) for b in cap.buckets], "observed": cap.observed_at}
                    observed = self.ledger.now()
                if active is None and not (self.native and self.native._transport.execution_blockers):
                    await self.resume_validation(group)
                async def wait_until(when):
                    await asyncio.sleep(min(2.0, max(0.0, when - self.ledger.now())))
                with closing(self.ledger._connect()) as db:
                    running = self.admitted(db)
                if running:
                    self.last_result = "dispatching"
                    self.last_result = await dispatcher.run_scheduled(wait_until=wait_until, admit=self.admitted,
                                                                       after_attempt=self.after_attempt)
                else:
                    self.last_result = "paused"
            except asyncio.CancelledError:
                raise
            except sqlite3.OperationalError as exc:
                self.last_result = 'ledger temporarily busy' if exc.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) else 'ledger operation failed'
                log.warning('Operator ledger: %s', exc.sqlite_errorname)
            except Exception as exc:
                self.last_result = f"runner blocked ({type(exc).__name__})"
                self.monitor = {"available": False, "blockers": [self.last_result]}
                observed = self.ledger.now()
                log.warning("Operator runner blocked: %s", type(exc).__name__)
            await asyncio.sleep(0.7)

    def state(self, project=None):
        with closing(self.ledger._connect()) as db, db:
            db.execute("BEGIN")
            projects = [dict(r) for r in db.execute("""SELECT p.id,p.workspace,p.capacity_group AS group_name,
                      SUM(CASE WHEN t.id IS NOT NULL THEN 1 ELSE 0 END) AS task_count,
                      SUM(CASE WHEN t.status='validated' THEN 1 ELSE 0 END) AS validated
                      FROM fixture_projects f JOIN projects p ON p.id=f.project_id
                      LEFT JOIN tasks t ON t.project_id=p.id GROUP BY p.id ORDER BY p.id""")]
            selected = project or (projects[0]["id"] if projects else None)
            if selected is not None and selected not in {p["id"] for p in projects}:
                raise ValueError("Unknown operator project")
            from .task_ledger_schema import UNMET
            tasks = [dict(r) for r in db.execute(f"""SELECT t.id,t.objective,t.criteria,t.approval_ref,t.status,t.reason,
                      EXISTS(SELECT 1 FROM dependencies WHERE task_id=t.id) AS dependent,
                      fs.approved_base,w.path,w.candidate_attempt_id,ot.corrections,
                      (SELECT status FROM task_validations WHERE attempt_id=w.candidate_attempt_id
                       ORDER BY started_at DESC LIMIT 1) AS validation_state,
                      CASE WHEN {UNMET} THEN 1 ELSE 0 END AS unmet
                      FROM tasks t JOIN fixture_scopes fs ON fs.task_id=t.id
                      LEFT JOIN task_workspaces w ON w.task_id=t.id LEFT JOIN operator_tasks ot ON ot.task_id=t.id
                      WHERE t.project_id=? ORDER BY t.ordinal""", (selected,))]
            for task in tasks:
                task["criteria"] = json.loads(task["criteria"])
                if task["status"] == "candidate" and task["validation_state"] in ("running", "failed", "error", "interrupted", "timed_out"):
                    task["reason"] = "validation " + task["validation_state"]
                task["display_status"] = ("needs approval" if not task["approval_ref"] else "waiting dependency"
                                          if task["unmet"] and task["status"]=="pending" else task["status"])
            batches = [dict(r) | {"policy": json.loads(r["policy"])} for r in db.execute(
                "SELECT * FROM operator_batches WHERE project=? ORDER BY rowid DESC", (selected,))]
            activity = [dict(r) for r in db.execute("""SELECT h.task_id,h.attempt_id,h.kind,h.created_at FROM history h
                JOIN tasks t ON t.id=h.task_id WHERE t.project_id=? AND h.kind<>'progress' ORDER BY h.rowid DESC LIMIT 50""", (selected,))]
            attempts = [dict(r) for r in db.execute("""SELECT a.id,a.task_id,a.phase,a.provider_outcome,a.turn_id,s.thread_id
                FROM attempts a JOIN tasks t ON t.id=a.task_id LEFT JOIN provider_sessions s ON s.id=a.session_id
                WHERE t.project_id=? ORDER BY a.rowid DESC LIMIT 100""", (selected,))]
            delivery = [dict(r) for r in db.execute("""SELECT task_id,attempt_id,candidate_digest,commit_id,destination,state,last_error,
                  integrated_tip FROM task_deliveries WHERE project_id=?""", (selected,))]
            capacity = [dict(r) for r in db.execute("SELECT group_id,state,blocker,next_check_at FROM capacity WHERE state IS NOT NULL")]
            active = db.execute("SELECT attempt_id FROM leases").fetchone()
            decisions = [d for d in self.ledger.managed.inbox() if d["state"] == "pending" and
                         d["category"] in ("requirement","implementation","review","validation","security","approval")]
            scope = self.native.mvp_scope() if self.native and selected == mvp.PROJECT else None
            return {"selected": selected, "projects": projects, "tasks": tasks, "batches": batches,
                    "active": active[0] if active else None, "running": self.admitted(db), "attempts": attempts,
                    "worker": self.monitor, "mode": "codex" if self.native else "fixture", "runner": self.last_result,
                    "native_batch": scope,
                    "native_approval_bound": bool(scope and self.native.mvp_approved(scope)),
                    "native_turns_used": self.native.dispatched_count(db) if scope else None,
                    "capacity": capacity, "inbox": decisions, "deliveries": delivery, "activity": activity}


def router(console):
    def controlled(req: Request):
        origin = req.headers.get("origin")
        if (req.headers.get("x-devo-operator") != "1"
                or (origin is not None and origin != str(req.base_url).rstrip("/"))):
            raise HTTPException(403, "Operator writes require the local console origin")
    api = APIRouter(prefix="/api/automation")
    operator = [Depends(controlled)]

    def checked(func, *args):
        try:
            return func(*args)
        except (ValueError, WorkspaceError, TransitionError, sqlite3.IntegrityError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @api.get("/state")
    def state(project: str | None = None):
        return checked(console.state, project)

    @api.get("/candidates/{attempt}")
    def candidate(attempt: str):
        return checked(console.candidate, attempt)

    @api.post("/projects", dependencies=operator)
    def project(body: ProjectInput):
        return checked(console.register, body)

    @api.post("/batches", dependencies=operator)
    def intake(body: BatchInput):
        return checked(console.submit, body)

    @api.post("/native-batch", dependencies=operator)
    def native_batch(body: ReconcileInput):
        return checked(console.submit_native, body)

    @api.post("/batches/{batch}/approve", dependencies=operator)
    def approve(batch: str, body: Approval):
        return checked(console.approve, batch, body)

    @api.post("/queue", dependencies=operator)
    def queue(body: QueueInput):
        return checked(console.queue, body)

    @api.post("/answers", dependencies=operator)
    def answer(body: Answer):
        return checked(console.answer, body)

    @api.post("/publish", dependencies=operator)
    def review(body: ReviewInput):
        return checked(console.publish, body)

    @api.post("/baseline/{task:path}", dependencies=operator)
    def baseline(task: str, body: BaselineInput):
        return checked(console.approve_baseline, task, body)

    @api.post("/recover/{attempt}", dependencies=operator)
    async def recover(attempt: str, body: ReconcileInput):
        try:
            await console.recover(attempt)
        except (ValueError, WorkspaceError, TransitionError) as exc:
            raise HTTPException(409, str(exc)) from exc

    return api
