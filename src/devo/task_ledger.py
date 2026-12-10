"""Authoritative SQLite state and fenced transitions for new dispatcher work."""

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime
from graphlib import CycleError, TopologicalSorter
from hashlib import sha256
import json
import math
from pathlib import Path
import sqlite3
import time
from typing import Any
from uuid import uuid4

from .managed_tasks import ManagedTasks
from .capacity_policy import BACKOFF_SECONDS, FRESH_SECONDS, MAX_RESUMES, assess_capacity, next_check
from .task_ledger_schema import MIGRATION_2, MIGRATION_3, MIGRATION_4, MIGRATION_5, MIGRATION_6, MIGRATION_7, SCHEMA, UNMET, VERSION
from .worker import (
    AccountCapacity, AccountState, CapacityIdentity, EventKind, FailureScope, NativeSession, NativeTurn,
    OutcomeStatus, SessionInspection, SessionState, TerminalOutcome, WorkerEvent,
)


_APPLICATION_ID = 0x4445564F


class TransitionError(RuntimeError):
    """The transition lacks matching current evidence or ownership."""


@dataclass(frozen=True)
class Project:
    id: str
    workspace: Path
    capacity_group: str = "simulated"


@dataclass(frozen=True)
class TaskSpec:
    id: str
    project_id: str
    objective: str
    acceptance_criteria: tuple[str, ...]
    priority: int = 0
    approval_ref: str | None = None
    dependencies: tuple[str, ...] = ()
    allowed_paths: tuple[str, ...] = ()
    validation_id: str | None = None


@dataclass(frozen=True)
class Claim:
    attempt_id: str
    owner: str
    task_id: str
    workspace: Path
    objective: str
    criteria: tuple[str, ...]
    previous: NativeTurn | None = None
    previous_attempt_id: str | None = None
    answers: tuple[str, ...] = ()


@dataclass(frozen=True)
class CapacitySchedule:
    state: str
    blocker: str | None
    next_check_at: float | None
    rechecks: int


def _nonempty(value: str, label: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be nonempty")


def matches_turn(turn: NativeTurn, event: WorkerEvent) -> bool:
    return (
        event.thread_id == turn.session.thread_id and event.turn_id == turn.turn_id
        and (event.session is None or event.session == turn.session)
    )


def _capacity_blocker(capacity: AccountCapacity, now: float) -> str | None:
    if capacity.observed_at.utcoffset() is None or not -5 <= now - capacity.observed_at.timestamp() <= 60:
        return "capacity_stale"
    if capacity.account is not AccountState.HOSTED_ACCOUNT or capacity.ordinary_usage_allowed is None:
        return "capacity_unknown"
    if capacity.ordinary_usage_allowed is not True or any(
        bucket.limit_reached is True or bucket.spend_control_reached is True for bucket in capacity.buckets
    ):
        return "capacity_blocked"
    return None


def _json_datetime(value: object) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"Unsupported history value: {type(value).__name__}")


class TaskLedger:
    def __init__(
        self, database: Path, *, clock: Callable[[], float] = time.time, fixture_root: Path | None = None,
    ) -> None:
        self.database = database.resolve()
        self.now = clock
        self.managed = ManagedTasks(self, fixture_root) if fixture_root is not None else None
        with self._write() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            app_id = db.execute("PRAGMA application_id").fetchone()[0]
            if version == 0 and app_id == 0:
                if db.execute("SELECT 1 FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'").fetchone():
                    raise ValueError("Database already contains an unversioned schema")
                for statement in SCHEMA.split(";"):
                    if statement.strip():
                        db.execute(statement)
                db.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
            elif not 1 <= version <= VERSION or app_id != _APPLICATION_ID:
                raise ValueError(f"Unsupported task ledger database (schema version {version})")
            for target, migration in ((2, MIGRATION_2), (3, MIGRATION_3), (4, MIGRATION_4), (5, MIGRATION_5), (6, MIGRATION_6), (7, MIGRATION_7)):
                if version < target:
                    for statement in migration.split(";"):
                        if statement.strip():
                            db.execute(statement)
                    db.execute(f"PRAGMA user_version = {target}")
        deadline = time.monotonic() + 5
        with closing(self._connect()) as db:
            while True:
                try:
                    if db.execute("PRAGMA journal_mode = WAL").fetchone()[0] != "wal":
                        raise RuntimeError("SQLite WAL mode is unavailable")
                    break
                except sqlite3.OperationalError as exc:
                    if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.02)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.database, isolation_level=None, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def register_project(self, project: Project) -> None:
        _nonempty(project.id, "Project ID")
        _nonempty(project.capacity_group, "Capacity group")
        if not project.workspace.is_absolute():
            raise ValueError("Project workspace must be absolute")
        workspace = str(project.workspace.resolve())
        with self._write() as db:
            saved = db.execute(
                "SELECT workspace, capacity_group FROM projects WHERE id = ?", (project.id,),
            ).fetchone()
            if saved is not None:
                if tuple(saved) != (workspace, project.capacity_group):
                    raise ValueError(f"Project {project.id} already has a different binding")
                return
            db.execute("INSERT INTO projects VALUES (?, ?, ?, ?)",
                       (project.id, workspace, project.capacity_group, self.now()))

    def submit(self, tasks: Sequence[TaskSpec], *, transaction: sqlite3.Connection | None = None) -> None:
        if not 1 <= len(tasks) <= 20:
            raise ValueError("Submit between 1 and 20 tasks per batch")
        specifications = {task.id: task for task in tasks}
        if len(specifications) != len(tasks):
            raise ValueError("Duplicate task ID in submission")
        for task in tasks:
            _nonempty(task.id, "Task ID")
            if any(char.isspace() for char in task.id):
                raise ValueError("Task ID cannot contain whitespace")
            _nonempty(task.objective, "Task objective")
            if not task.acceptance_criteria:
                raise ValueError("At least one acceptance criterion is required")
            for criterion in task.acceptance_criteria:
                _nonempty(criterion, "Acceptance criterion")
            if task.approval_ref is not None:
                _nonempty(task.approval_ref, "Approval evidence reference")
            if type(task.priority) is not int:
                raise ValueError("Priority must be an integer")
            if len(set(task.dependencies)) != len(task.dependencies):
                raise ValueError(f"Duplicate dependencies for {task.id}")
        try:
            tuple(TopologicalSorter({task.id: task.dependencies for task in tasks}).static_order())
        except CycleError as exc:
            raise ValueError("Task dependency cycle") from exc

        if transaction is not None and not transaction.in_transaction:
            raise ValueError("Batch submission requires an active ledger transaction")
        with (self._write() if transaction is None else nullcontext(transaction)) as db:
            current_ids = {row[0] for row in db.execute("SELECT id FROM tasks")}
            projects = {row[0] for row in db.execute("SELECT id FROM projects")}
            if current_ids.intersection(specifications):
                raise ValueError("Task ID already exists")
            now = self.now()
            for task in tasks:
                if task.project_id not in projects:
                    raise ValueError(f"Unknown project {task.project_id}")
                for dependency in task.dependencies:
                    if dependency not in specifications and dependency not in current_ids:
                        raise ValueError(f"Unknown dependency {dependency} for {task.id}")
                db.execute("""
                    INSERT INTO tasks (id, project_id, objective, criteria, priority, approval_ref,
                                       status, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """, (task.id, task.project_id, task.objective, json.dumps(task.acceptance_criteria),
                      task.priority, task.approval_ref, now, now))
                ManagedTasks.save_scope(db, task, allow_draft=transaction is not None)
                self._history(db, task.id, None, "submitted", {"approval_ref": task.approval_ref})
            db.executemany("INSERT INTO dependencies VALUES (?, ?)",
                           ((task.id, dependency) for task in tasks for dependency in task.dependencies))

    def active_attempt(self) -> str | None:
        with self._write() as db:
            self._expire(db, self.now())
            row = db.execute("SELECT attempt_id FROM leases").fetchone()
            return row[0] if row else None

    def claim(
        self, owner: str, group: str, capacity: AccountCapacity, *, lease_seconds: float,
    ) -> tuple[Claim | None, str]:
        _nonempty(owner, "Owner")
        _nonempty(group, "Capacity group")
        if not math.isfinite(lease_seconds) or lease_seconds <= 0:
            raise ValueError("Lease duration must be finite and positive")
        with self._write() as db:
            now = self.now()
            self._expire(db, now)
            if db.execute("SELECT 1 FROM leases").fetchone():
                return None, "slot_held"
            binding = db.execute("SELECT provider FROM capacity WHERE group_id = ?", (group,)).fetchone()
            if binding and binding["provider"] is not None:
                return None, "scheduled_capacity_required"
            blocker = _capacity_blocker(capacity, now)
            # An older report cannot erase a later account-wide block.
            if blocker != "capacity_stale":
                db.execute("""
                    INSERT INTO capacity (group_id, ordinary_allowed, observed_at, blocker) VALUES (?, ?, ?, ?)
                    ON CONFLICT(group_id) DO UPDATE SET ordinary_allowed = excluded.ordinary_allowed,
                        observed_at = excluded.observed_at, blocker = excluded.blocker
                    WHERE excluded.observed_at > capacity.observed_at
                """, (group, capacity.ordinary_usage_allowed, capacity.observed_at.timestamp(), blocker))
            saved = db.execute("SELECT blocker FROM capacity WHERE group_id = ?", (group,)).fetchone()
            if blocker or (saved and saved[0]):
                return None, blocker or saved[0]
            return self._claim_task(db, owner, group, now, lease_seconds)

    def has_scheduled_work(self, group: str) -> bool:
        with closing(self._connect()) as db:
            return self._eligible_task(db, group, scheduled=True) is not None

    def capacity_schedule(self, group: str, identity: CapacityIdentity) -> CapacitySchedule | None:
        with closing(self._connect()) as db:
            row = self._capacity_row(db, group, identity)
            if row is None or row["state"] is None:
                return None
            return CapacitySchedule(row["state"], row["blocker"], row["next_check_at"], row["rechecks"])

    def claim_scheduled(
        self, owner: str, group: str, identity: CapacityIdentity, capacity: AccountCapacity | None,
        *, lease_seconds: float, metadata_error: str | None = None,
        admit: Callable[[sqlite3.Connection], bool] | None = None,
        admit_task: Callable[[sqlite3.Connection, sqlite3.Row], bool] | None = None,
        project: str | None = None,
    ) -> tuple[Claim | None, str]:
        _nonempty(owner, "Owner")
        _nonempty(group, "Capacity group")
        _nonempty(identity.provider, "Provider")
        _nonempty(identity.account_scope, "Account scope")
        if not math.isfinite(lease_seconds) or lease_seconds <= 0:
            raise ValueError("Lease duration must be finite and positive")
        with self._write() as db:
            now = self.now()
            self._expire(db, now)
            if db.execute("SELECT 1 FROM leases").fetchone():
                return None, "slot_held"
            if admit is not None and not admit(db):
                return None, "paused"
            row = self._capacity_row(db, group, identity)
            if row and row["state"] is not None and row["blocker"]:
                if row["next_check_at"] is None:
                    # Automatic scheduling stops here. An explicit provider retirement may resolve exhausted polling.
                    retryable = row["blocker"] in (
                        "account_capacity", "capacity_conflict", "capacity_unknown", "capacity_stale",
                    )
                    if not (retryable and row["rechecks"] == len(BACKOFF_SECONDS)
                            and capacity and capacity.retired_windows):
                        return None, row["blocker"]
                elif row["next_check_at"] > now:
                    return None, "capacity_wait"
            if row is None:
                db.execute("""
                    INSERT INTO capacity (group_id, observed_at, provider, account_scope)
                    VALUES (?, ?, ?, ?)
                """, (group, now, identity.provider, identity.account_scope))
                row = self._capacity_row(db, group, identity)
            assessment, observation, wake = self._record_scheduled_capacity(
                db, group, identity, capacity, now, row, metadata_error=metadata_error,
            )
            if assessment.blocker:
                return None, "capacity_wait" if wake is not None else assessment.blocker
            return self._claim_task(db, owner, group, now, lease_seconds, identity, observation, admit_task, project)

    def _record_scheduled_capacity(
        self, db: sqlite3.Connection, group: str, identity: CapacityIdentity,
        capacity: AccountCapacity | None, now: float, row: sqlite3.Row, *,
        metadata_error: str | None, required_windows=frozenset(),
    ):
        saved = json.loads(row["snapshot"]) if row["snapshot"] else {"buckets": []}
        known_windows = (
            {tuple(key) for key in json.loads(row["known_windows"])}
            if row["known_windows"] is not None else {
                (bucket["bucket_id"], kind) for bucket in saved["buckets"]
                for kind in ("primary", "secondary") if bucket[kind] is not None
            }
        )
        assessment = assess_capacity(
            capacity, identity, now, required_after=row["required_after"],
            previous_telemetry=row["telemetry_at"], metadata_error=metadata_error,
            known_windows=known_windows | required_windows, reset_floor=row["reset_floor"], previously_blocked=bool(row["blocker"]),
        )
        rechecks, wake, floor = 0, None, None
        if assessment.blocker:
            rechecks = row["rechecks"]
            if row["next_check_at"] is not None and row["next_check_at"] > row["observed_at"]:
                rechecks = min(rechecks + 1, len(BACKOFF_SECONDS))
            wake, floor = next_check(assessment, now, row["reset_floor"], rechecks)
        fresh = assessment.snapshot_at is not None
        observed = (json.dumps(asdict(capacity), default=_json_datetime)
                    if assessment.telemetry_at is not None else None)
        serialized = observed if fresh else row["snapshot"]
        coverage = row["known_windows"]
        if assessment.known_windows is not None:
            coverage = json.dumps(sorted(assessment.known_windows, key=lambda key: (key[0] or "", key[1])))
        db.execute("""
            UPDATE capacity SET provider = ?, account_scope = ?, state = ?, blocker = ?,
                ordinary_allowed = ?, observed_at = ?, snapshot = ?, snapshot_at = ?,
                next_check_at = ?, rechecks = ?, reset_floor = ?, required_after = ?,
                known_windows = ?, telemetry_at = COALESCE(?, telemetry_at)
            WHERE group_id = ?
        """, (identity.provider, identity.account_scope, assessment.state, assessment.blocker,
              capacity.ordinary_usage_allowed if fresh else None, now, serialized,
              assessment.snapshot_at if fresh else row["snapshot_at"], wake, rechecks, floor,
              row["required_after"] if assessment.blocker else None, coverage, assessment.telemetry_at, group))
        observation = self._capacity_history(db, group, snapshot=observed, snapshot_at=assessment.telemetry_at)
        return assessment, observation, wake

    @staticmethod
    def _capacity_history(
        db: sqlite3.Connection, group: str, *, snapshot: str | None = None, snapshot_at: float | None = None,
    ) -> int:
        cursor = db.execute("""
            INSERT INTO capacity_observations
                (group_id, checked_at, snapshot_at, state, blocker, snapshot, next_check_at, rechecks)
            SELECT group_id, observed_at, ?, state, blocker, ?, next_check_at, rechecks
            FROM capacity WHERE group_id = ?
        """, (snapshot_at, snapshot, group))
        return cursor.lastrowid

    @staticmethod
    def _capacity_row(
        db: sqlite3.Connection, group: str, identity: CapacityIdentity,
    ) -> sqlite3.Row | None:
        row = db.execute("SELECT * FROM capacity WHERE group_id = ?", (group,)).fetchone()
        alias = db.execute("""
            SELECT 1 FROM capacity WHERE provider = ? AND account_scope = ? AND group_id <> ?
        """, (identity.provider, identity.account_scope, group)).fetchone()
        if alias or (row and row["provider"] is not None
                     and (row["provider"], row["account_scope"]) != (identity.provider, identity.account_scope)):
            raise TransitionError("Capacity group is bound to a different account scope")
        return row

    def _eligible_task(self, db: sqlite3.Connection, group: str, *, scheduled: bool, project: str | None = None) -> sqlite3.Row | None:
        return db.execute(f"""
            SELECT t.*, p.workspace, p.capacity_group,
                   fp.root AS fixture_root, fp.token AS fixture_repo, COALESCE(fs.approved_base, fp.base) AS fixture_base,
                   fs.paths AS fixture_paths, fs.validation_id AS fixture_validation
            FROM tasks t JOIN projects p ON p.id = t.project_id
            LEFT JOIN fixture_projects fp ON fp.project_id = p.id
            LEFT JOIN fixture_scopes fs ON fs.task_id = t.id
            WHERE p.capacity_group = ? AND (? IS NULL OR t.project_id = ?) AND t.approval_ref IS NOT NULL AND NOT {UNMET}
              AND (fp.project_id IS NULL OR (? AND (fs.task_id IS NOT NULL OR EXISTS(SELECT 1 FROM native_reviews n WHERE n.task_id=t.id))))
              AND (t.status = 'pending' OR (? AND t.status = 'blocked' AND t.reason = 'waiting_capacity')
                   OR (? AND t.status = 'waiting_decision' AND t.reason = 'decision_answered'))
            ORDER BY t.priority DESC, t.ordinal LIMIT 1
        """, (group, project, project, scheduled and self.managed is not None, scheduled, scheduled)).fetchone()

    @staticmethod
    def _scope_digest(task: sqlite3.Row) -> str:
        values = tuple(task[key] for key in (
            "id", "project_id", "workspace", "capacity_group", "approval_ref", "objective", "criteria",
        ))
        if task["fixture_repo"] is not None:
            values += tuple(task[key] for key in (
                "fixture_root", "fixture_repo", "fixture_base", "fixture_paths", "fixture_validation",
            ))
        return sha256(json.dumps(values).encode()).hexdigest()

    def _claim_task(
        self, db: sqlite3.Connection, owner: str, group: str, now: float, lease_seconds: float,
        identity: CapacityIdentity | None = None, observation: int | None = None,
        admit_task: Callable[[sqlite3.Connection, sqlite3.Row], bool] | None = None,
        project: str | None = None,
    ) -> tuple[Claim | None, str]:
        task = self._eligible_task(db, group, scheduled=identity is not None, project=project)
        if task is None:
            return None, "idle"
        attempt = uuid4().hex
        digest = self._scope_digest(task) if identity else None
        prior_id, previous, resume_kind = None, None, None
        answers = ()
        if task["status"] in ("blocked", "waiting_decision"):
            resume_kind = "decision" if task["status"] == "waiting_decision" else "quota"
            prior = db.execute("""
                SELECT * FROM attempts WHERE task_id = ? AND phase = 'stopped' AND turn_id IS NOT NULL
                    AND (? = 'decision' OR retryable_quota = 1)
                ORDER BY rowid DESC LIMIT 1
            """, (task["id"], resume_kind)).fetchone()
            session = self._native_session(db, prior["session_id"]) if prior is not None else None
            if (
                prior is None or session is None or session.provider != identity.provider
                or not prior["turn_id"] or prior["scope_digest"] != digest
                or prior["capacity_group"] != group
            ):
                self._task_state(db, task["id"], "blocked", "resume_binding_mismatch")
                self._history(db, task["id"], None, "resume_binding_mismatch")
                return None, "resume_blocked"
            prior_id = prior["id"]
            previous = NativeTurn(session, prior["turn_id"])
            if resume_kind == "decision":
                decisions = db.execute("""
                    SELECT category, state, response FROM decisions WHERE attempt_id = ? ORDER BY rowid
                """, (prior_id,)).fetchall()
                correction = db.execute(
                    "SELECT 1 FROM history WHERE attempt_id = ? AND kind = 'validation_correction_queued'", (prior_id,),
                ).fetchone()
                if correction:
                    decisions = [item for item in decisions if not (
                        item["category"] in ("validation", "review") and item["state"] == "rejected"
                    )]
                if not decisions or any(
                    item["category"] not in ("requirement", "implementation") or item["state"] != "answered"
                    for item in decisions
                ):
                    self._task_state(db, task["id"], "blocked", "decision_binding_mismatch")
                    return None, "resume_blocked"
                answers = tuple(item["response"] for item in decisions)
        if admit_task is not None and not admit_task(db, task):
            return None, "task_policy_hold"
        db.execute("""
            INSERT INTO attempts (id, task_id, phase, created_at, updated_at, previous_attempt_id,
                                  workspace, approval_ref, scope_digest, capacity_group, capacity_observation_id,
                                  resume_kind)
            VALUES (?, ?, 'claimed', ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (attempt, task["id"], now, now, prior_id, task["workspace"] if identity else None,
              task["approval_ref"] if identity else None, digest, group if identity else None, observation, resume_kind))
        db.execute("INSERT INTO leases VALUES (1, ?, ?, ?)", (attempt, owner, now + lease_seconds))
        self._task_state(db, task["id"], "running", "claimed")
        self._history(db, task["id"], attempt, "claimed", {"owner": owner, "previous_attempt_id": prior_id})
        return Claim(attempt, owner, task["id"], Path(task["workspace"]), task["objective"],
                     tuple(json.loads(task["criteria"])), previous, prior_id, answers), "claimed"

    def begin_dispatch(self, claim: Claim) -> None:
        with self._write() as db:
            attempt = self._owned(db, claim, "claimed")
            self._require_scheduled_scope(db, attempt)
            self._phase(db, claim.attempt_id, "dispatching")
            db.execute("UPDATE attempts SET intent_at = ? WHERE id = ?", (self.now(), claim.attempt_id))
            self._history(db, claim.task_id, claim.attempt_id, "dispatch_intent",
                          {"previous_attempt_id": attempt["previous_attempt_id"]})

    def _require_scheduled_scope(self, db: sqlite3.Connection, attempt: sqlite3.Row) -> None:
        if attempt["capacity_group"] is None:
            return
        valid = db.execute(f"""
            SELECT t.*, p.workspace, p.capacity_group, c.snapshot_at,
                   fp.root AS fixture_root, fp.token AS fixture_repo, COALESCE(fs.approved_base, fp.base) AS fixture_base,
                   fs.paths AS fixture_paths, fs.validation_id AS fixture_validation
            FROM tasks t JOIN projects p ON p.id = t.project_id
            JOIN capacity c ON c.group_id = p.capacity_group
            LEFT JOIN fixture_projects fp ON fp.project_id = p.id
            LEFT JOIN fixture_scopes fs ON fs.task_id = t.id
            WHERE t.id = ? AND t.approval_ref IS NOT NULL AND NOT {UNMET}
              AND c.state = 'available' AND c.blocker IS NULL
        """, (attempt["task_id"],)).fetchone()
        if (valid is None or self._scope_digest(valid) != attempt["scope_digest"]
                or not 0 <= self.now() - valid["snapshot_at"] <= FRESH_SECONDS):
            raise TransitionError("Scheduled task scope or capacity changed before dispatch")
        if valid["fixture_repo"] is not None:
            if self.managed is None:
                raise TransitionError("Fixture workspace manager is required")
            self.managed.verify_dispatch(db, attempt)

    def record_resume_inspection(self, claim: Claim, inspection: SessionInspection) -> None:
        with self._write() as db:
            attempt = self._owned(db, claim, "dispatching")
            self._require_scheduled_scope(db, attempt)
            prior = db.execute("""
                SELECT session_id, turn_id FROM attempts
                WHERE id = ? AND task_id = ? AND phase = 'stopped'
                  AND (? = 'decision' OR retryable_quota = 1)
            """, (attempt["previous_attempt_id"], claim.task_id, attempt["resume_kind"])).fetchone()
            identity = db.execute("SELECT provider, account_scope FROM capacity WHERE group_id = ?",
                                  (attempt["capacity_group"],)).fetchone()
            if (
                inspection.state is not SessionState.STOPPED or prior is None or identity is None
                or inspection.identity != CapacityIdentity(*identity)
                or inspection.workspace != Path(attempt["workspace"])
                or inspection.turn.session != self._native_session(db, prior["session_id"])
                or inspection.turn.turn_id != prior["turn_id"]
            ):
                raise TransitionError("Resume inspection does not prove the original execution stopped")
            self._history(db, claim.task_id, claim.attempt_id, "resume_verified", {
                "previous_attempt_id": attempt["previous_attempt_id"],
                "previous_turn_id": prior["turn_id"], "workspace": str(inspection.workspace),
            })

    def record_session(self, claim: Claim, session: NativeSession) -> None:
        for value in (session.provider, session.thread_id, session.session_id):
            _nonempty(value, "Native identity")
        with self._write() as db:
            entry = self._owned(db, claim, "dispatching")
            self._require_scheduled_scope(db, entry)
            if entry["session_id"] is not None:
                raise TransitionError("Attempt already has a recorded session")
            if entry["capacity_group"] is not None:
                provider, = db.execute("SELECT provider FROM capacity WHERE group_id = ?",
                                       (entry["capacity_group"],)).fetchone()
                if session.provider != provider:
                    raise TransitionError("Session provider differs from the capacity binding")
            if entry["previous_attempt_id"] is not None:
                if not db.execute("""
                    SELECT 1 FROM history WHERE attempt_id = ? AND kind = 'resume_verified'
                """, (claim.attempt_id,)).fetchone():
                    raise TransitionError("Resume requires verified stop evidence")
                prior = db.execute("SELECT session_id FROM attempts WHERE id = ? AND phase = 'stopped'",
                                   (entry["previous_attempt_id"],)).fetchone()
                if prior is None or self._native_session(db, prior["session_id"]) != session:
                    raise TransitionError("Native session changed during resume")
                session_id, kind = prior["session_id"], "session_reused"
            else:
                native = db.execute("""
                    INSERT INTO provider_sessions (task_id, provider, thread_id, native_session_id, created_at)
                    VALUES (?, ?, ?, ?, ?)
                """, (claim.task_id, session.provider, session.thread_id, session.session_id, self.now()))
                session_id, kind = native.lastrowid, "session_recorded"
            db.execute("UPDATE attempts SET session_id = ?, updated_at = ? WHERE id = ?",
                       (session_id, self.now(), claim.attempt_id))
            self._history(db, claim.task_id, claim.attempt_id, kind, asdict(session))

    def acknowledge_turn(self, claim: Claim, turn: NativeTurn) -> None:
        _nonempty(turn.turn_id, "Native turn ID")
        with self._write() as db:
            row = self._owned(db, claim, "dispatching")
            if self._native_session(db, row["session_id"]) != turn.session:
                raise TransitionError("Turn acknowledgement differs from the recorded session")
            db.execute("UPDATE attempts SET turn_id = ? WHERE id = ?", (turn.turn_id, claim.attempt_id))
            self._phase(db, claim.attempt_id, "running")
            self._task_state(db, claim.task_id, "running", None)
            self._history(db, claim.task_id, claim.attempt_id, "turn_acknowledged", {"turn_id": turn.turn_id})

    def observe(self, claim: Claim, event: WorkerEvent) -> None:
        with self._write() as db:
            attempt = self._owned_event(db, claim, event)
            self._history(db, claim.task_id, claim.attempt_id, event.kind, asdict(event))
            if event.kind is EventKind.ERROR and event.retrying is not True:
                db.execute("UPDATE attempts SET fatal_error_seen = 1 WHERE id = ?", (claim.attempt_id,))
            if event.kind in (EventKind.INPUT_REQUESTED, EventKind.APPROVAL_REQUESTED):
                db.execute("""
                    INSERT INTO decisions (attempt_id, request_id, kind, payload, created_at)
                    VALUES (?, ?, ?, ?, ?) ON CONFLICT(attempt_id, request_id) DO NOTHING
                """, (claim.attempt_id, json.dumps(event.request_id), event.kind,
                      json.dumps(asdict(event.decision)), self.now()))
                if self.managed is not None:
                    self.managed.bind_decision(db, attempt, json.dumps(event.request_id), event)

    def finish(self, claim: Claim, event: WorkerEvent, *, review_text=None) -> str:
        outcome = event.outcome
        if event.kind is not EventKind.TERMINAL:
            raise TransitionError("Slot release requires a terminal worker event")
        with self._write() as db:
            attempt = self._owned_event(db, claim, event)
            if (
                not isinstance(outcome, TerminalOutcome)
                or outcome.status not in (OutcomeStatus.COMPLETED, OutcomeStatus.FAILED, OutcomeStatus.INTERRUPTED)
                or (outcome.status is OutcomeStatus.COMPLETED
                    and (attempt["fatal_error_seen"] or outcome.failure is not None))
                or (attempt["capacity_group"] is not None and outcome.failure is not None
                    and outcome.failure.scope is FailureScope.ACCOUNT_CAPACITY
                    and self._conflicting_quota_error(db, claim.attempt_id))
            ):
                self._history(db, claim.task_id, claim.attempt_id, "terminal_observed", asdict(event))
                self._uncertain(db, attempt, "uncertain_terminal_outcome")
                return "needs_reconciliation"
            has_decision = db.execute(
                "SELECT 1 FROM decisions WHERE attempt_id = ?", (claim.attempt_id,),
            ).fetchone()
            error = outcome.failure
            if outcome.status is OutcomeStatus.COMPLETED and error is None:
                status, reason = ("waiting_decision", "pending_decision") if has_decision else ("candidate", None)
            elif outcome.status is OutcomeStatus.INTERRUPTED and has_decision and error is None:
                status, reason = "waiting_decision", "pending_decision"
            elif error and error.scope is FailureScope.ACCOUNT_CAPACITY:
                status, reason = self._quota_stop(db, attempt, has_decision is not None)
            elif error and error.scope in (
                FailureScope.AUTHENTICATION, FailureScope.SECURITY, FailureScope.PROVIDER_UNAVAILABLE,
            ):
                status, reason = "blocked", {
                    FailureScope.AUTHENTICATION: "authentication_failure",
                    FailureScope.SECURITY: "security_violation",
                    FailureScope.PROVIDER_UNAVAILABLE: "provider_execution_failure",
                }[error.scope]
                if error.scope is FailureScope.AUTHENTICATION and attempt["capacity_group"] is not None:
                    db.execute("""
                        UPDATE capacity SET state = 'unavailable', blocker = ?, next_check_at = NULL,
                            ordinary_allowed = NULL, observed_at = ? WHERE group_id = ?
                    """, (reason, self.now(), attempt["capacity_group"]))
                    self._capacity_history(db, attempt["capacity_group"])
            else:
                status, reason = "failed", str(outcome.status)
            from .native_review import finish as finish_review, job
            review = job(db, claim.task_id)
            if review is not None and status == "candidate":
                status, reason = finish_review(self, db, attempt, review, review_text)
            elif self.managed is not None:
                status, reason = self.managed.on_terminal(db, attempt, status, reason)
            db.execute("UPDATE attempts SET provider_outcome = ? WHERE id = ?",
                       (outcome.status, claim.attempt_id))
            self._phase(db, claim.attempt_id, "stopped")
            self._task_state(db, claim.task_id, status, reason)
            self._history(db, claim.task_id, claim.attempt_id, "provider_terminal", asdict(outcome))
            db.execute("DELETE FROM leases WHERE attempt_id = ?", (claim.attempt_id,))
            if error and error.scope is FailureScope.ACCOUNT_CAPACITY and attempt["capacity_group"] is not None:
                return "waiting_capacity"
            return status

    @staticmethod
    def _conflicting_quota_error(db: sqlite3.Connection, attempt_id: str) -> bool:
        errors = db.execute("""
            SELECT detail FROM history WHERE attempt_id = ? AND kind = 'error'
        """, (attempt_id,))
        for row in errors:
            error = json.loads(row["detail"])
            if error["retrying"] is not True and (error["failure"] or {}).get("scope") != FailureScope.ACCOUNT_CAPACITY:
                return True
        return False

    def _quota_stop(
        self, db: sqlite3.Connection, attempt: sqlite3.Row, has_decision: bool,
    ) -> tuple[str, str]:
        group = attempt["capacity_group"]
        now = self.now()
        if group is None:
            db.execute("""
                INSERT INTO capacity (group_id, ordinary_allowed, observed_at, blocker)
                SELECT p.capacity_group, 0, ?, 'account_capacity'
                FROM tasks t JOIN projects p ON p.id = t.project_id WHERE t.id = ?
                ON CONFLICT(group_id) DO UPDATE SET ordinary_allowed = 0,
                    observed_at = excluded.observed_at, blocker = excluded.blocker
            """, (now, attempt["task_id"]))
            return "blocked", "account_capacity"
        db.execute("""
            UPDATE capacity SET state = 'exhausted', blocker = 'account_capacity', ordinary_allowed = 0,
                observed_at = ?, next_check_at = ?, required_after = ?, rechecks = 0, reset_floor = NULL
            WHERE group_id = ?
        """, (now, now, now, group))
        self._capacity_history(db, group)
        if has_decision:
            return "waiting_decision", "pending_decision"
        resumes, = db.execute("""
            SELECT COUNT(*) FROM attempts
            WHERE task_id = ? AND previous_attempt_id IS NOT NULL AND intent_at IS NOT NULL
              AND COALESCE(resume_kind, 'quota') = 'quota'
        """, (attempt["task_id"],)).fetchone()
        if resumes >= MAX_RESUMES:
            return "blocked", "resume_limit"
        db.execute("UPDATE attempts SET retryable_quota = 1 WHERE id = ?", (attempt["id"],))
        return "blocked", "waiting_capacity"

    def mark_uncertain(self, claim: Claim, reason: str) -> None:
        with self._write() as db:
            row = db.execute("""
                SELECT a.* FROM leases l JOIN attempts a ON a.id = l.attempt_id
                WHERE a.id = ? AND l.owner = ?
            """, (claim.attempt_id, claim.owner)).fetchone()
            if row and row["phase"] in ("dispatching", "running"):
                self._uncertain(db, row, reason)

    def confirm_stopped(self, attempt_id: str, *, evidence_ref: str) -> None:
        """Accept already-verified stop evidence without requeueing the task."""
        _nonempty(evidence_ref, "Verified stop evidence reference")
        with self._write() as db:
            row = db.execute("""
                SELECT a.* FROM leases l JOIN attempts a ON a.id = l.attempt_id
                WHERE a.id = ? AND a.phase = 'reconciliation'
            """, (attempt_id,)).fetchone()
            if row is None:
                raise TransitionError("No held reconciliation attempt matches the stop evidence")
            self._phase(db, attempt_id, "stopped")
            self._history(db, row["task_id"], attempt_id, "verified_stop", {"evidence_ref": evidence_ref})
            db.execute("DELETE FROM leases WHERE attempt_id = ?", (attempt_id,))

    def record_simulated_validation(self, attempt_id: str, *, passed: bool, evidence_ref: str) -> None:
        if type(passed) is not bool:
            raise ValueError("Simulated validation requires an explicit pass or fail")
        self._advance_boundary(attempt_id, "candidate", "validated" if passed else "failed",
                               "simulated_validation", evidence_ref)

    def record_simulated_completion(self, attempt_id: str, *, evidence_ref: str) -> None:
        self._advance_boundary(attempt_id, "validated", "completed", "simulated_completion", evidence_ref)

    def _advance_boundary(
        self, attempt_id: str, expected: str, status: str, kind: str, evidence: str,
    ) -> None:
        _nonempty(evidence, "Simulation evidence reference")
        with self._write() as db:
            row = db.execute("""
                SELECT t.id FROM attempts a JOIN tasks t ON t.id = a.task_id
                WHERE a.id = ? AND a.phase = 'stopped' AND a.provider_outcome = 'completed'
                  AND t.status = ? AND NOT EXISTS (SELECT 1 FROM fixture_scopes fs WHERE fs.task_id = t.id)
            """, (attempt_id, expected)).fetchone()
            if row is None:
                raise TransitionError(f"Simulation boundary requires a matching {expected} attempt")
            self._task_state(db, row["id"], status, kind if status == "failed" else None)
            self._history(db, row["id"], attempt_id, kind, {"evidence_ref": evidence, "status": status})

    def tasks(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            rows = db.execute(f"""
                SELECT t.id, t.project_id, t.objective, t.criteria, t.priority, t.approval_ref, t.reason,
                       t.created_at, t.updated_at,
                       CASE WHEN t.status = 'blocked' AND t.reason = 'waiting_capacity'
                                 THEN 'waiting_capacity'
                            WHEN t.status <> 'pending' THEN t.status
                            WHEN t.approval_ref IS NULL THEN 'unapproved'
                            WHEN {UNMET} THEN 'waiting_dependency'
                            ELSE 'ready' END AS status,
                       (SELECT a.id FROM attempts a WHERE a.task_id = t.id
                        ORDER BY a.rowid DESC LIMIT 1) AS attempt_id
                FROM tasks t ORDER BY t.ordinal
            """)
            return [dict(row) | {"criteria": tuple(json.loads(row["criteria"]))} for row in rows]

    def attempts(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            return [dict(row) for row in db.execute("""
                SELECT a.id, a.task_id, a.phase, a.turn_id, a.provider_outcome,
                       a.created_at, a.updated_at, a.previous_attempt_id, a.workspace, a.approval_ref,
                       a.capacity_group, a.capacity_observation_id, a.retryable_quota, a.intent_at,
                       s.provider, s.thread_id, s.native_session_id,
                       l.owner, l.expires_at
                FROM attempts a LEFT JOIN provider_sessions s ON s.id = a.session_id
                LEFT JOIN leases l ON l.attempt_id = a.id ORDER BY a.rowid
            """)]

    def capacity_observations(self, group: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            return [
                dict(row) | {"snapshot": json.loads(row["snapshot"]) if row["snapshot"] else None}
                for row in db.execute("SELECT * FROM capacity_observations WHERE group_id = ? ORDER BY id", (group,))
            ]

    def history(self, task_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            return [
                dict(row) | {"detail": json.loads(row["detail"])}
                for row in db.execute("SELECT * FROM history WHERE task_id = ? ORDER BY sequence", (task_id,))
            ]

    def decisions(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            return [
                dict(row) | {"request_id": json.loads(row["request_id"]), "payload": json.loads(row["payload"])}
                for row in db.execute("SELECT * FROM decisions ORDER BY rowid")
            ]

    def _owned(self, db: sqlite3.Connection, claim: Claim, phase: str) -> sqlite3.Row:
        row = db.execute("""
            SELECT a.* FROM attempts a JOIN leases l ON a.id = l.attempt_id
            WHERE a.id = ? AND l.owner = ? AND a.task_id = ? AND a.phase = ? AND l.expires_at > ?
        """, (claim.attempt_id, claim.owner, claim.task_id, phase, self.now())).fetchone()
        if row is None:
            raise TransitionError(f"Attempt no longer owns an unexpired {phase} lease")
        return row

    def _owned_event(self, db: sqlite3.Connection, claim: Claim, event: WorkerEvent) -> sqlite3.Row:
        row = self._owned(db, claim, "running")
        session = self._native_session(db, row["session_id"])
        if session is None or not matches_turn(NativeTurn(session, row["turn_id"]), event):
            raise TransitionError("Worker event does not match the acknowledged turn")
        return row

    @staticmethod
    def _native_session(db: sqlite3.Connection, session_id: int | None) -> NativeSession | None:
        row = db.execute("""
            SELECT provider, thread_id, native_session_id FROM provider_sessions WHERE id = ?
        """, (session_id,)).fetchone()
        return NativeSession(*row) if row is not None else None

    def _expire(self, db: sqlite3.Connection, now: float) -> None:
        row = db.execute("""
            SELECT a.* FROM leases l JOIN attempts a ON a.id = l.attempt_id WHERE l.expires_at <= ?
        """, (now,)).fetchone()
        if row is None:
            return
        if row["phase"] == "claimed":
            self._phase(db, row["id"], "stopped")
            if row["resume_kind"] == "decision":
                status, reason = "waiting_decision", "decision_answered"
            else:
                status, reason = ("blocked", "waiting_capacity") if row["previous_attempt_id"] else ("pending", None)
            db.execute("""
                UPDATE task_workspaces SET lifecycle = ? WHERE task_id = ? AND lifecycle = 'running'
            """, ("parked" if row["previous_attempt_id"] else "ready", row["task_id"]))
            self._task_state(db, row["task_id"], status, reason)
            self._history(db, row["task_id"], row["id"], "unsubmitted_claim_expired")
            db.execute("DELETE FROM leases WHERE attempt_id = ?", (row["id"],))
        elif row["phase"] in ("dispatching", "running"):
            self._uncertain(db, row, "lease_expired")

    def _uncertain(self, db: sqlite3.Connection, row: sqlite3.Row, reason: str) -> None:
        self._phase(db, row["id"], "reconciliation")
        db.execute("""
            UPDATE task_workspaces SET lifecycle = 'reconciliation', candidate_attempt_id = NULL
            WHERE task_id = ?
        """, (row["task_id"],))
        db.execute("UPDATE attempts SET provider_outcome = 'unknown' WHERE id = ?", (row["id"],))
        self._task_state(db, row["task_id"], "needs_reconciliation", reason)
        self._history(db, row["task_id"], row["id"], "reconciliation_required", {"reason": reason})

    def _phase(self, db: sqlite3.Connection, attempt_id: str, phase: str) -> None:
        db.execute("UPDATE attempts SET phase = ?, updated_at = ? WHERE id = ?", (phase, self.now(), attempt_id))

    def _task_state(self, db: sqlite3.Connection, task_id: str, status: str, reason: str | None) -> None:
        db.execute("UPDATE tasks SET status = ?, reason = ?, updated_at = ? WHERE id = ?",
                   (status, reason, self.now(), task_id))

    def _history(
        self, db: sqlite3.Connection, task_id: str, attempt_id: str | None, kind: str,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        db.execute("""
            INSERT INTO history (task_id, attempt_id, kind, detail, created_at) VALUES (?, ?, ?, ?, ?)
        """, (task_id, attempt_id, kind, json.dumps(detail or {}, default=_json_datetime), self.now()))
