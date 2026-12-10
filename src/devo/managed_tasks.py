"""Fixture workspace, decision and validation transitions on the shared task ledger."""

from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from typing import TYPE_CHECKING
from uuid import uuid4

from . import mvp_batch as mvp
from .schemas import ValidationRunStatus
from .task_worktrees import FixtureWorktrees, TaskWorkspace, WorkspaceError, fixture_path
from .validation_runner import MAX_TERMINAL_OUTPUT_CHARS
from .worker import ApprovalKind, EventKind, NativeSession, WorkerEvent

if TYPE_CHECKING:
    from .task_ledger import Claim, TaskLedger


# The command executes fixed fixture code. Candidate bytes are read as data.
_FIXTURE_CHECK = (
    "import sys; "
    "ok = sys.stdin.buffer.read().decode('utf-8').strip() == 'READY'; "
    "print('fixture result ready' if ok else 'fixture result failed'); sys.exit(0 if ok else 1)"
)
from .native_enrollment import RELEASE_VALIDATION, enrollment

VALIDATION_ID = "fixture-result"
AUTONOMOUS_VALIDATION_ID = "fixture-task-result"
_CHECK_ARGV = (sys.executable, "-I", "-B", "-c", _FIXTURE_CHECK)
PILOT_PROJECT = "devo-live-pilot"
PILOT_VALIDATIONS = {
    "P01": ("pilot-p01", "durations.py"),
    "P02": ("pilot-p02", "labels.py"),
    "P03": ("pilot-p03", "timer_cli.py"),
}
PILOT_VALIDATOR_SCRIPT = Path(__file__).with_name("_pilot_validator.py")


def _validation_command(task_id, validation_id, *, db=None):
    if validation_id == RELEASE_VALIDATION and db is not None:
        row = enrollment(db, task_id.split("/", 1)[0])
        if row is not None:
            return ("devo-enrolled-fixed-validator", json.loads(row["policy"])["validator_sha256"], task_id)
    if validation_id in (VALIDATION_ID, AUTONOMOUS_VALIDATION_ID):
        return _CHECK_ARGV
    if task_id in PILOT_VALIDATIONS and validation_id == PILOT_VALIDATIONS[task_id][0]:
        return ("devo-pilot-fixed-validator", sha256(PILOT_VALIDATOR_SCRIPT.read_bytes()).hexdigest(), task_id)
    spec = mvp.task_spec(task_id)
    if spec and spec["validation"] == validation_id:
        return ("devo-mvp-fixed-validator", sha256(mvp.VALIDATOR.read_bytes()).hexdigest(), spec["id"])
    raise ValueError("Unknown fixed fixture validation")


class ManagedTasks:
    def __init__(self, ledger: "TaskLedger", root: Path) -> None:
        self.ledger = ledger
        self.worktrees = FixtureWorktrees(root)
        self._pilot_validator = None

    def register_project(self, project_id: str, files: dict[str, str], *, group: str = "simulated") -> Path:
        if not project_id.strip() or not group.strip():
            raise ValueError("Project and capacity group are required")
        with self.ledger._write() as db:
            if db.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone():
                raise ValueError("Project is already registered")
            repo = self.worktrees.create_repository(files)
            db.execute("INSERT INTO projects VALUES (?, ?, ?, ?)",
                       (project_id, str(repo.primary), group, self.ledger.now()))
            db.execute("INSERT INTO fixture_projects VALUES (?, ?, ?, ?)",
                       (project_id, str(repo.root), repo.token, repo.base))
            return repo.primary

    @staticmethod
    def save_scope(db: sqlite3.Connection, task, *, allow_draft: bool = False) -> None:
        project = db.execute("SELECT 1 FROM fixture_projects WHERE project_id = ?", (task.project_id,)).fetchone()
        if project is None and not task.allowed_paths and task.validation_id is None:
            return
        pilot = PILOT_VALIDATIONS.get(task.id) if task.project_id == PILOT_PROJECT else None
        native = mvp.task_spec(task.id) if task.project_id == mvp.PROJECT else None
        if task.project_id == PILOT_PROJECT:
            scoped = pilot is not None and (task.validation_id, task.allowed_paths) == (pilot[0], (pilot[1],))
        elif task.project_id == mvp.PROJECT:
            scoped = native is not None and (task.validation_id, task.allowed_paths) == (
                native["validation"], tuple(native["paths"]))
        else:
            scoped = task.validation_id in (VALIDATION_ID, AUTONOMOUS_VALIDATION_ID)
            if task.validation_id == RELEASE_VALIDATION:
                row = enrollment(db, task.project_id)
                scoped = row is not None and set(task.allowed_paths) <= set(json.loads(row["policy"])["paths"])
        if project is None or (task.approval_ref is None and not allow_draft) or not task.allowed_paths or not scoped:
            raise ValueError("Fixture work requires exact path scope, registered validation, and approval evidence")
        paths = tuple(fixture_path(name) for name in task.allowed_paths)
        if len(set(paths)) != len(paths):
            raise ValueError("Duplicate fixture paths")
        db.execute("INSERT INTO fixture_scopes (task_id, paths, validation_id) VALUES (?, ?, ?)",
                   (task.id, json.dumps(paths), task.validation_id))

    def _repository(self, row):
        if Path(row["root"]) != self.worktrees.root:
            raise WorkspaceError("Fixture root does not match the registered project")
        repo = self.worktrees.repository(row["repository_token"], row["repository_base"])
        if repo.primary != Path(row["primary_path"]):
            raise WorkspaceError("Primary fixture checkout identity changed")
        return replace(repo, base=row["authorized_base"])

    @staticmethod
    def _binding(db: sqlite3.Connection, task_id: str):
        return db.execute("""
            SELECT fp.root, fp.token AS repository_token, fp.base AS repository_base,
                   p.workspace AS primary_path, fs.paths, fs.validation_id, fs.approved_base,
                   COALESCE(fs.approved_base, fp.base) AS authorized_base,
                   w.*
            FROM tasks t JOIN projects p ON p.id = t.project_id
            JOIN fixture_projects fp ON fp.project_id = p.id JOIN fixture_scopes fs ON fs.task_id = t.id
            LEFT JOIN task_workspaces w ON w.task_id = t.id WHERE t.id = ?
        """, (task_id,)).fetchone()

    def _evidence(self, row):
        repo = self._repository(row)
        workspace = TaskWorkspace(Path(row["path"]), row["branch"], row["token"])
        if row["base"] != repo.base:
            raise WorkspaceError("Workspace base differs from registered fixture base")
        return self.worktrees.evidence(repo, workspace, tuple(json.loads(row["paths"])))

    def prepare(self, claim: "Claim") -> "Claim | None":
        ledger = self.ledger
        with ledger._write() as db:
            ledger._owned(db, claim, "claimed")
            row = self._binding(db, claim.task_id)
            if row is None:
                return claim
            new = row["token"] is None
            if new:
                try:
                    repo = self._repository(row)
                    workspace = self.worktrees.workspace(repo, uuid4().hex)
                except (OSError, ValueError, WorkspaceError) as exc:
                    self._reject(db, claim, exc)
                    return None
                db.execute("""
                    INSERT INTO task_workspaces (task_id, token, path, branch, base, lifecycle, updated_at)
                    VALUES (?, ?, ?, ?, ?, 'allocating', ?)
                """, (claim.task_id, workspace.token, str(workspace.path), workspace.branch, repo.base, ledger.now()))
                row = self._binding(db, claim.task_id)
        try:
            if new:
                self.worktrees.allocate(repo, workspace)
            elif row["lifecycle"] not in ("parked", "ready"):
                raise WorkspaceError("A previous allocation or execution has unresolved ownership")
            evidence = self._evidence(row)
            if (new and evidence.changed) or (not new and evidence.digest != row["digest"]):
                raise WorkspaceError("Workspace content changed outside the recorded task execution")
        except (OSError, ValueError, WorkspaceError) as exc:
            with ledger._write() as db:
                ledger._owned(db, claim, "claimed")
                self._reject(db, claim, exc)
            return None
        with ledger._write() as db:
            ledger._owned(db, claim, "claimed")
            self._save_evidence(db, claim.task_id, "running", evidence)
            db.execute("UPDATE attempts SET workspace = ? WHERE id = ?", (row["path"], claim.attempt_id))
        return replace(claim, workspace=Path(row["path"]))

    def _reject(self, db, claim, exc):
        ledger = self.ledger
        self._set_workspace_state(db, claim.task_id, "blocked")
        ledger._phase(db, claim.attempt_id, "stopped")
        ledger._task_state(db, claim.task_id, "blocked", "workspace_drift")
        ledger._history(db, claim.task_id, claim.attempt_id, "workspace_rejected", {"reason": str(exc)[:400]})
        db.execute("DELETE FROM leases WHERE attempt_id = ?", (claim.attempt_id,))

    def _save_evidence(self, db, task, state, evidence, *, producer=None):
        db.execute("""
            UPDATE task_workspaces SET lifecycle = ?, digest = ?, dirty_paths = ?, updated_at = ?,
                candidate_attempt_id = ? WHERE task_id = ?
        """, (state, evidence.digest, json.dumps(evidence.changed), self.ledger.now(), producer, task))

    def _set_workspace_state(self, db, task, state):
        db.execute("""
            UPDATE task_workspaces SET lifecycle = ?, updated_at = ?, candidate_attempt_id = NULL
            WHERE task_id = ?
        """, (state, self.ledger.now(), task))

    def verify_dispatch(self, db, attempt):
        row = self._binding(db, attempt["task_id"])
        if row is None:
            return
        if (row["lifecycle"] != "running" or attempt["workspace"] != row["path"]
                or self._evidence(row).digest != row["digest"]):
            raise WorkspaceError("The attempt does not own the recorded workspace content")
        if row["approved_base"] is not None:
            from .task_delivery import ManagedTaskDelivery
            ManagedTaskDelivery(self.ledger).verify_baseline(db, attempt["task_id"], row["approved_base"])

    def bind_decision(self, db, attempt, request_id: str, event: WorkerEvent) -> None:
        row = self._binding(db, attempt["task_id"])
        if row is None:
            return
        if event.kind is EventKind.INPUT_REQUESTED:
            category = "implementation" if any(
                question.header.casefold().startswith(("design", "architecture"))
                for question in event.decision.questions
            ) else "requirement"
        else:
            category = "security" if event.decision.kind is ApprovalKind.PERMISSIONS else "approval"
        db.execute("""
            UPDATE decisions SET category = ?, workspace_token = ?, native_session_id = ?
            WHERE attempt_id = ? AND request_id = ? AND category IS NULL
        """, (category, row["token"], attempt["session_id"], attempt["id"], request_id))

    def _escalate(self, db, attempt, row, digest, category, question):
        db.execute("""
            INSERT INTO decisions (attempt_id, request_id, kind, payload, created_at, category,
                                   workspace_token, native_session_id, candidate_digest, candidate_base)
            VALUES (?, ?, 'input_requested', ?, ?, ?, ?, ?, ?, ?)
        """, (attempt["id"], json.dumps(f"operator:{uuid4().hex}"), json.dumps({"question": question}),
              self.ledger.now(), category, row["token"], attempt["session_id"], digest, row["base"]))

    @staticmethod
    def _mvp_order_choice(db, attempt, workspace_token):
        answers = db.execute("""
            WITH RECURSIVE prior(id) AS (
                SELECT previous_attempt_id FROM attempts WHERE id=?
                UNION
                SELECT a.previous_attempt_id FROM attempts a JOIN prior ON prior.id=a.id
            )
            SELECT d.response FROM decisions d JOIN prior ON prior.id=d.attempt_id
            WHERE d.native_session_id=? AND d.workspace_token=? AND d.state='answered'
              AND d.category IN ('requirement','implementation')
              AND json_type(d.payload,'$.questions')='array'
        """, (attempt["id"], attempt["session_id"], workspace_token)).fetchall()
        return mvp.ORDER_CHOICES.get(answers[0][0].strip()) if len(answers) == 1 else None

    def on_terminal(self, db, attempt, status, reason):
        row = self._binding(db, attempt["task_id"])
        if row is None:
            return status, reason
        try:
            evidence = self._evidence(row)
        except (OSError, ValueError, WorkspaceError) as exc:
            self._set_workspace_state(db, attempt["task_id"], "blocked")
            self.ledger._history(db, attempt["task_id"], attempt["id"], "workspace_rejected",
                                 {"reason": str(exc)[:400]})
            return "blocked", "workspace_drift"
        if status == "candidate" and attempt["task_id"] == mvp.ORDER_TASK and not self._mvp_order_choice(
                db, attempt, row["token"]):
            self._save_evidence(db, attempt["task_id"], "blocked", evidence)
            return "blocked", "required_native_design_answer_missing"
        if status == "candidate" and not evidence.changed:
            self._save_evidence(db, attempt["task_id"], "blocked", evidence)
            return "blocked", "missing_candidate_changes"
        state = ("candidate" if status == "candidate" else "parked"
                 if status == "waiting_decision" or reason == "waiting_capacity" else "blocked")
        producer = attempt["id"] if state == "candidate" else None
        self._save_evidence(db, attempt["task_id"], state, evidence, producer=producer)
        if status == "waiting_decision":
            db.execute("UPDATE decisions SET candidate_digest = ? WHERE attempt_id = ?",
                       (evidence.digest, attempt["id"]))
        if status == "candidate":
            self._escalate(db, attempt, row, evidence.digest, "review", "Review the exact candidate content.")
        return status, reason

    def inbox(self) -> list[dict]:
        with closing(self.ledger._connect()) as db:
            rows = db.execute("""
                SELECT d.*, a.task_id, s.provider, s.thread_id, s.native_session_id AS session,
                       a.turn_id, w.path AS workspace
                FROM decisions d JOIN attempts a ON a.id = d.attempt_id
                JOIN provider_sessions s ON s.id = d.native_session_id
                JOIN task_workspaces w ON w.token = d.workspace_token
                ORDER BY d.created_at, d.rowid
            """)
            decisions = []
            for row in rows:
                payload = json.loads(row["payload"])
                if row["task_id"] == mvp.ORDER_TASK and row["category"] in ("requirement", "implementation"):
                    for question in payload.get("questions", []):
                        for option in question.get("options", []):
                            value = option["label"].removesuffix(" (Recommended)")
                            if value in mvp.ORDER_CHOICES:
                                option["value"] = value
                decisions.append(dict(row) | {"request_id": json.loads(row["request_id"]), "payload": payload})
            return decisions

    def respond(
        self, *, task_id: str, attempt_id: str, request_id: int | str, session: NativeSession,
        workspace_token: str, authority: str, response: str, reject: bool = False,
    ) -> None:
        if not authority.strip() or not response.strip() or len(response) > 4000:
            raise ValueError("Provide the response authority and a bounded decision")
        ledger = self.ledger
        with ledger._write() as db:
            decision = db.execute("""
                SELECT d.*, a.task_id, a.phase, t.status, a.rowid AS ordinal
                FROM decisions d JOIN attempts a ON a.id = d.attempt_id JOIN tasks t ON t.id = a.task_id
                WHERE d.attempt_id = ? AND d.request_id = ?
            """, (attempt_id, json.dumps(request_id))).fetchone()
            row = self._binding(db, task_id)
            if (
                not decision or decision["task_id"] != task_id or decision["state"] != "pending"
                or decision["phase"] != "stopped" or not row
                or decision["workspace_token"] != workspace_token or row["token"] != workspace_token
                or ledger._native_session(db, decision["native_session_id"]) != session
                or db.execute("SELECT 1 FROM attempts WHERE task_id = ? AND rowid > ?",
                              (task_id, decision["ordinal"])).fetchone()
                or decision["candidate_digest"] is None or self._evidence(row).digest != decision["candidate_digest"]
            ):
                raise ValueError("Decision is stale or its task, session, or workspace does not match")
            category = decision["category"]
            if (task_id == mvp.ORDER_TASK and category in ("requirement", "implementation")
                    and isinstance(json.loads(decision["payload"]).get("questions"), list) and not reject):
                response = response.strip()
                if response not in mvp.ORDER_CHOICES:
                    raise ValueError("Choose Due date first or Priority first")
            if category in ("security", "approval") and not reject:
                raise ValueError("Fixture permission requests can only be rejected")
            if category in ("requirement", "implementation", "approval", "security"):
                if decision["status"] != "waiting_decision":
                    raise ValueError("Task is not parked on this provider decision")
            elif category == "review":
                candidate = self._candidate(db, attempt_id)
                if (decision["candidate_base"] != candidate["candidate_base"]
                        or decision["native_session_id"] != candidate["session_id"]
                        or (not reject and response != "approve")):
                    raise ValueError("Review requires an explicit decision on the current candidate")
            state = "rejected" if reject else "answered"
            db.execute("""
                UPDATE decisions SET state = ?, response = ?, response_authority = ?, responded_at = ?
                WHERE attempt_id = ? AND request_id = ?
            """, (state, response, authority, ledger.now(), attempt_id, json.dumps(request_id)))
            ledger._history(db, task_id, attempt_id, "operator_decision", {"category": category, "state": state})
            if reject and category != "validation":
                ledger._task_state(db, task_id, "blocked", "decision_rejected")
            elif category in ("requirement", "implementation") and not db.execute("""
                SELECT 1 FROM decisions WHERE attempt_id = ? AND state <> 'answered'
            """, (attempt_id,)).fetchone():
                ledger._task_state(db, task_id, "waiting_decision", "decision_answered")

    def validate(self, attempt_id: str, command_id: str, *, timeout: float = 5) -> str:
        if not 0 < timeout <= 30:
            raise ValueError("Use a registered fixture validation and a bounded timeout")
        ledger = self.ledger
        with ledger._write() as db:
            attempt = self._candidate(db, attempt_id)
            row = self._binding(db, attempt["task_id"])
            if row["validation_id"] != command_id:
                raise ValueError("Command is outside the registered task validation scope")
            evidence = self._evidence(row)
            if evidence.digest != attempt["candidate_fingerprint"]:
                raise WorkspaceError("Candidate changed before validation")
            if db.execute("""SELECT 1 FROM task_validations WHERE attempt_id=? AND digest=?
                             AND status IN ('running','passed')""", (attempt_id, evidence.digest)).fetchone():
                raise ValueError("This candidate already has a running or passing validation receipt")
            binding = self._identity(attempt)
            command = _validation_command(attempt["task_id"], command_id, db=db)
            paths = json.loads(row["paths"])
            # Ordinary fixtures use result.txt. Scoped autonomous fixtures have one
            # result file per task so independent results can be combined exactly.
            validation_input = evidence.validation_input
            if command_id == AUTONOMOUS_VALIDATION_ID:
                if len(paths) != 1:
                    raise ValueError("A fixed result check requires one registered fixture path")
                validation_input = next((f.content for f in evidence.files if f.path == paths[0]), None)
            fixed = command_id in (VALIDATION_ID, AUTONOMOUS_VALIDATION_ID)
            run_pilot = None if fixed else self._pilot_validator
            if not fixed and run_pilot is None:
                raise ValueError("The confined pilot validator has not been bound")
            if run_pilot is not None:
                run_pilot.authorize(row["repository_token"])
            order_choice = None
            if attempt["task_id"] == mvp.ORDER_TASK:
                order_choice = self._mvp_order_choice(db, attempt, row["token"])
                if order_choice is None:
                    raise ValueError("The exact native design answer is required for validation")
            db.execute("""
                INSERT INTO task_validations (attempt_id, digest, command, status, started_at,
                                              workspace_token, native_session_id, candidate_base)
                VALUES (?, ?, ?, 'running', ?, ?, ?, ?)
            """, (attempt_id, evidence.digest, json.dumps(command), ledger.now(),
                  attempt["candidate_workspace_token"], attempt["session_id"], attempt["candidate_base"]))
        code, stdout, stderr = None, "", ""
        try:
            if run_pilot is None:
                completed = subprocess.run(
                    _CHECK_ARGV, cwd=row["path"], env=self.worktrees.fixture_env(), capture_output=True,
                    input=validation_input or b"", timeout=timeout,
                )
            else:
                options = {"order_choice": order_choice} if order_choice else {}
                completed = run_pilot.run(attempt["task_id"], command[1], evidence, timeout=timeout, **options)
            code = completed.returncode
            stdout = completed.stdout.decode("utf-8", errors="replace")
            stderr = completed.stderr.decode("utf-8", errors="replace")
            if code < 0 or code == 0xC000013A:
                status = "interrupted"
            else:
                status = ValidationRunStatus.PASSED if code == 0 else ValidationRunStatus.FAILED
        except subprocess.TimeoutExpired as exc:
            status = ValidationRunStatus.TIMED_OUT
            stdout = (exc.stdout or b"").decode("utf-8", errors="replace")
            stderr = (exc.stderr or b"").decode("utf-8", errors="replace")
        except KeyboardInterrupt:
            status = "interrupted"
        except (OSError, RuntimeError, ValueError) as exc:
            status, stderr = ValidationRunStatus.ERROR, str(exc)
        with ledger._write() as db:
            unchanged = False
            try:
                current = self._candidate(db, attempt_id)
                current_row = self._binding(db, current["task_id"])
                unchanged = (self._identity(current) == binding
                             and self._evidence(current_row).digest == evidence.digest)
            except (OSError, ValueError, WorkspaceError):
                pass
            if not unchanged:
                status = ValidationRunStatus.ERROR
                stderr = "Candidate changed during validation or lost its producing attempt."
            updated = db.execute("""
                UPDATE task_validations SET status = ?, exit_code = ?, stdout = ?, stderr = ?, finished_at = ?
                WHERE attempt_id = ? AND status = 'running' AND digest = ?
                  AND workspace_token = ? AND native_session_id = ? AND candidate_base = ?
            """, (status, code, stdout[:MAX_TERMINAL_OUTPUT_CHARS], stderr[:MAX_TERMINAL_OUTPUT_CHARS],
                  ledger.now(), attempt_id, evidence.digest, attempt["candidate_workspace_token"],
                  attempt["session_id"], attempt["candidate_base"]))
            if updated.rowcount != 1:
                raise WorkspaceError("Validation evidence lost its original binding")
            if unchanged and status is ValidationRunStatus.PASSED:
                ledger._task_state(db, attempt["task_id"], "validated", None)
            elif unchanged:
                self._escalate(db, attempt, row, evidence.digest, "validation", "Review the non-passing validation.")
        return str(status)

    @staticmethod
    def _identity(candidate):
        return tuple(candidate[key] for key in (
            "id", "task_id", "session_id", "turn_id", "workspace", "scope_digest",
            "candidate_workspace_token", "candidate_base", "candidate_fingerprint",
        ))

    def _candidate(self, db, attempt_id):
        row = db.execute("""
            SELECT a.*, w.token AS candidate_workspace_token, w.base AS candidate_base,
                   w.digest AS candidate_fingerprint
            FROM attempts a JOIN tasks t ON t.id = a.task_id
            JOIN task_workspaces w ON w.task_id = t.id AND w.candidate_attempt_id = a.id
            JOIN provider_sessions s ON s.id = a.session_id AND s.task_id = a.task_id
            JOIN fixture_projects fp ON fp.project_id = t.project_id
            JOIN fixture_scopes fs ON fs.task_id = t.id
            WHERE a.id = ? AND a.phase = 'stopped' AND a.provider_outcome = 'completed'
              AND t.status IN ('candidate', 'validated') AND t.approval_ref = a.approval_ref
              AND w.lifecycle = 'candidate' AND w.digest IS NOT NULL AND w.path = a.workspace
              AND COALESCE(fs.approved_base, fp.base) = w.base AND a.turn_id IS NOT NULL
        """, (attempt_id,)).fetchone()
        if row is None:
            raise ValueError("A stopped managed candidate with this producing attempt is required")
        scope = db.execute("""
            SELECT t.*, p.workspace, p.capacity_group, fp.root AS fixture_root, fp.token AS fixture_repo,
                   COALESCE(fs.approved_base, fp.base) AS fixture_base,
                   fs.paths AS fixture_paths, fs.validation_id AS fixture_validation
            FROM tasks t JOIN projects p ON p.id = t.project_id
            JOIN fixture_projects fp ON fp.project_id = p.id JOIN fixture_scopes fs ON fs.task_id = t.id
            WHERE t.id = ?
        """, (row["task_id"],)).fetchone()
        if scope is None or self.ledger._scope_digest(scope) != row["scope_digest"]:
            raise ValueError("Candidate scope differs from its producing attempt")
        return row

    @staticmethod
    def _approved_evidence(db, attempt):
        row = db.execute("SELECT validation_id FROM fixture_scopes WHERE task_id = ?", (attempt["task_id"],)).fetchone()
        if row is None:
            return None
        command = _validation_command(attempt["task_id"], row["validation_id"], db=db)
        rows = db.execute("""
            SELECT v.command, v.exit_code, v.started_at, v.finished_at,
                   d.request_id, d.response_authority, d.responded_at
            FROM task_validations v JOIN decisions d ON d.attempt_id = v.attempt_id
            WHERE v.attempt_id = ? AND v.digest = ? AND v.workspace_token = ?
              AND v.native_session_id = ? AND v.candidate_base = ? AND v.status = 'passed'
              AND v.command = ? AND v.exit_code = 0 AND v.finished_at IS NOT NULL
              AND d.category = 'review' AND d.state = 'answered' AND d.response = 'approve'
              AND d.response_authority IS NOT NULL AND d.responded_at IS NOT NULL
              AND d.candidate_digest = v.digest AND d.workspace_token = v.workspace_token
              AND d.native_session_id = v.native_session_id AND d.candidate_base = v.candidate_base
        """, (attempt["id"], attempt["candidate_fingerprint"], attempt["candidate_workspace_token"],
              attempt["session_id"], attempt["candidate_base"], json.dumps(command))).fetchmany(2)
        return rows[0] if len(rows) == 1 else None

    def delivery_ready(self, attempt_id: str) -> bool:
        with closing(self.ledger._connect()) as db, db:
            db.execute("BEGIN")
            try:
                attempt = self._candidate(db, attempt_id)
                row = self._binding(db, attempt["task_id"])
                current = self._evidence(row)
            except (OSError, ValueError, WorkspaceError):
                return False
            if current.digest != row["digest"]:
                return False
            return self._approved_evidence(db, attempt) is not None

    def workspaces(self) -> list[dict]:
        with closing(self.ledger._connect()) as db:
            return [dict(row) for row in db.execute("SELECT * FROM task_workspaces ORDER BY task_id")]

    def validations(self) -> list[dict]:
        with closing(self.ledger._connect()) as db:
            return [dict(row) for row in db.execute("SELECT * FROM task_validations ORDER BY started_at")]
