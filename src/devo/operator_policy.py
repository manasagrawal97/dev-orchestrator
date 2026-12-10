"""Operator project policy and deterministic independent fixture review."""

from contextlib import closing
import json
from pathlib import Path
import re
import subprocess
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .fixture_delivery_git import OID
from .mvp_batch import fingerprint
from .task_ledger import TransitionError
from .task_worktrees import WorkspaceError, fixture_path
from .native_enrollment import REVIEW_AUTHORITY, batch_authority, enrollment, run_validation, tree_files
from . import native_review


FIXTURE_REVIEWER = "Devo deterministic fixture reviewer"
FIXTURE_CRITERION = "Set the fixture result to READY"


class EnrollmentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repository: str = Field(min_length=3, max_length=600)
    workspace_root: str = Field(min_length=3, max_length=600)
    baseline_branch: str = Field(min_length=1, max_length=120)
    development_prefix: str = Field(min_length=1, max_length=120)
    paths: list[str] = Field(min_length=1, max_length=40)
    validation_argv: list[str] = Field(min_length=1, max_length=30)
    project: str = Field(default="local-project", pattern=r"^[a-z][a-z0-9-]{1,39}$")
    integration_branch: str = Field(default="devo-integrated", min_length=1, max_length=120)
    max_tasks: int = Field(default=2, ge=1, le=20)
    max_intents: int = Field(default=6, ge=1, le=80)
    correction_retries: Literal[0, 1] = 0
    dependency_project_ids: list[str] = Field(default_factory=list, max_length=20)
    mode: Literal["manual", "assisted", "autonomous"]


def enrollment_preview(worktrees, body):
    source, work = Path(body.repository), Path(body.workspace_root)
    if not source.is_absolute() or not work.is_absolute():
        raise ValueError("Use absolute local repository and workspace paths")
    if any(p.drive.startswith("\\\\") for p in (source, work)):
        raise ValueError("Use local filesystem paths")
    source, work = source.resolve(strict=True), work.resolve()
    if not work.parent.is_dir() or work.is_relative_to(source) or source.is_relative_to(work) or work.exists():
        raise ValueError("Choose a new isolated workspace directory with an existing parent")
    names = [fixture_path(path) for path in body.paths]
    if len({path.lower() for path in names}) != len(names):
        raise ValueError("List unique repository-relative file boundaries")
    if any(len(arg) > 400 or not arg.strip() or any(ord(c) < 32 for c in arg) for arg in body.validation_argv):
        raise ValueError("List bounded validation arguments separately")
    if (len(set(body.dependency_project_ids)) != len(body.dependency_project_ids)
            or any(not re.fullmatch(r"[a-z][a-z0-9-]{1,39}", key) for key in body.dependency_project_ids)):
        raise ValueError("List unique project dependency IDs")
    for ref in (body.baseline_branch, body.development_prefix):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*[A-Za-z0-9]|[A-Za-z0-9]", ref):
            raise ValueError("Use a local branch name or development branch prefix")
    if body.baseline_branch.startswith(body.development_prefix + "/") or body.baseline_branch == body.development_prefix:
        raise ValueError("The baseline must be outside the future task branch prefix")

    def git(*args):
        env = worktrees.fixture_env() | {"GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1"}
        try:
            result = subprocess.run([worktrees._git_executable, "--no-optional-locks", *args], cwd=source,
                                    env=env, capture_output=True, check=True, timeout=6)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("Could not verify the local Git repository and selected branch") from exc
        return result.stdout.decode("utf-8").strip()

    if Path(git("rev-parse", "--show-toplevel")).resolve() != source:
        raise ValueError("Select the root of a local Git worktree")
    git("check-ref-format", f"refs/heads/{body.development_prefix}/task")
    commit = git("rev-parse", "--verify", f"refs/heads/{body.baseline_branch}^{{commit}}")
    if not OID.fullmatch(commit):
        raise ValueError("Expected a full SHA-1 baseline commit")
    common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
    facts = body.model_dump() | {"repository": str(source), "workspace_root": str(work),
                                 "common_git": str(common), "baseline_commit": commit}
    return {"state": "authorization_required", "fingerprint": fingerprint(facts), "scope": facts}


class AutomationPolicy:
    def __init__(self, console):
        self.console = console
        self.ledger = console.ledger
        self.delivery = console.delivery
        with self.ledger._write() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS operator_project_modes (
                project TEXT PRIMARY KEY REFERENCES projects(id),
                mode TEXT NOT NULL CHECK(mode IN ('manual','assisted','autonomous'))
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS operator_fixture_reviews (
                attempt TEXT PRIMARY KEY REFERENCES attempts(id), task TEXT NOT NULL REFERENCES tasks(id),
                docket TEXT NOT NULL, fingerprint TEXT NOT NULL, reviewer TEXT NOT NULL,
                verdict TEXT NOT NULL, reviewed_at REAL NOT NULL, hold TEXT
            )""")

    def register(self, project, mode):
        with self.ledger._write() as db:
            db.execute("INSERT INTO operator_project_modes VALUES (?,?)", (project, mode))

    @staticmethod
    def mode(db, project):
        row = db.execute("SELECT mode FROM operator_project_modes WHERE project=?", (project,)).fetchone()
        return row[0] if row else "assisted"

    def mode_for_task(self, db, task):
        row = db.execute("SELECT project_id FROM tasks WHERE id=?", (task,)).fetchone()
        if row is None:
            raise ValueError("Unknown task")
        return self.mode(db, row[0])

    @staticmethod
    def batch(db, task):
        return db.execute("""SELECT b.* FROM operator_batches b JOIN operator_tasks s ON s.batch=b.id
                          WHERE s.task_id=?""", (task,)).fetchone()

    @staticmethod
    def spent(db, batch):
        result = db.execute("""SELECT
            (SELECT COUNT(*) FROM attempts a JOIN operator_tasks s ON s.task_id=a.task_id
              WHERE s.batch=? AND a.intent_at IS NOT NULL) +
            (SELECT COUNT(*) FROM operator_fixture_reviews r JOIN operator_tasks s ON s.task_id=r.task
              WHERE s.batch=?)""", (batch, batch)).fetchone()
        return result[0]

    def authorized(self, db, task):
        batch = self.batch(db, task["id"])
        if batch is None or task["project_id"] != batch["project"]:
            raise ValueError("Task has no approved project batch")
        scope = json.loads(batch["policy"])
        approval = f"operator-batch:{batch['fingerprint']}"
        if (approval != batch["approval"] or approval != task["approval_ref"]
                or fingerprint(scope) != batch["fingerprint"] or scope.get("mode") != "autonomous"
                or self.mode(db, task["project_id"]) != "autonomous"
                or scope.get("reviewer") != "deterministic-fixture"
                or task["project_id"] != scope["project"]):
            raise ValueError("Autonomous authorization no longer matches the batch")
        repo, _ = self.delivery._target(db, task["project_id"])
        if (repo.token, repo.base) != (scope["repository"], scope["base"]):
            raise ValueError("Autonomous repository identity changed")
        spec = next((s for s in scope["tasks"] if f"{task['project_id']}/{s['id']}" == task["id"]), None)
        paths = db.execute("SELECT paths,validation_id FROM fixture_scopes WHERE task_id=?", (task["id"],)).fetchone()
        dependencies = {r[0] for r in db.execute("SELECT prerequisite_id FROM dependencies WHERE task_id=?", (task["id"],))}
        scenario = db.execute("SELECT scenario FROM operator_tasks WHERE task_id=?", (task["id"],)).fetchone()
        if (spec is None or paths is None or scenario is None or scenario[0] != spec["fixture"]
                or task["objective"] != spec["objective"] or json.loads(task["criteria"]) != spec["criteria"]
                or task["priority"] != spec.get("priority", 0) or json.loads(paths[0]) != spec["paths"]
                or paths[1] != scope["validation"]
                or dependencies != {f"{task['project_id']}/{name}" for name in spec["dependencies"]}):
            raise ValueError("Task differs from its approved autonomous scope")
        return batch, scope

    def admit_task(self, db, task):
        mode = self.mode(db, task["project_id"])
        current = db.execute("SELECT project FROM operator_state WHERE id=1").fetchone()[0]
        if current is not None and task["project_id"] != current:
            return False
        if mode == "manual":
            if current != task["project_id"]:
                return False
            # Consume the one-step authorization in the same transaction as claiming the lease.
            db.execute("UPDATE operator_state SET running=0 WHERE id=1")
        if enrollment(db, task["project_id"]) is not None:
            worker = self.console.native
            if worker is None or not worker._release or worker._transport.execution_blockers:
                return False
            review = native_review.job(db, task["id"])
            if review is None:
                task_id = task["id"]
            else:
                _, producer = native_review.seal(self.ledger, db, review)
                task_id = producer["task_id"]
            _, policy = batch_authority(self.ledger, db, task_id, approved=worker._binding.approved_scope)
            return worker.dispatched_count(db) < policy["max_turns"]
        if mode == "autonomous":
            batch, scope = self.authorized(db, task)
            used = self.spent(db, batch["id"])
            if used >= scope["max_intents"]:
                self.ledger._task_state(db, task["id"], "blocked", "approved_dispatch_budget_exhausted")
                return False
        return True

    def status(self, db, project):
        batch = db.execute("""SELECT * FROM operator_batches WHERE project=? AND approval IS NOT NULL
                            ORDER BY rowid DESC LIMIT 1""", (project,)).fetchone()
        scope = json.loads(batch["policy"]) if batch else {}
        reviews = [dict(r) for r in db.execute("""SELECT r.task,r.attempt,r.fingerprint,r.reviewer,r.verdict,r.hold
                  FROM operator_fixture_reviews r JOIN tasks t ON t.id=r.task WHERE t.project_id=?""", (project,))]
        reviews.extend(dict(r) for r in db.execute("""SELECT producer.task_id AS task, n.producer_attempt AS attempt,
                  n.fingerprint, 'Devo native Codex reviewer' AS reviewer, n.verdict, n.findings,
                  CASE WHEN t.status IN ('blocked','failed','needs_reconciliation') THEN t.reason END AS hold
                  FROM native_reviews n JOIN tasks t ON t.id=n.task_id
                  JOIN attempts producer ON producer.id=n.producer_attempt WHERE t.project_id=?""", (project,)))
        return {"mode": self.mode(db, project), "max_intents": scope.get("max_intents"),
                "used_intents": self.spent(db, batch["id"]) if "max_intents" in scope else None,
                "reviews": reviews}

    def review_fixture(self, task, candidate):
        # Use the exact sealed content, separate from both the fixture worker and
        # the formal validator. This deterministic reviewer supports one criterion.
        attempt, digest = candidate["attempt"], candidate["digest"]
        with self.ledger._write() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task,)).fetchone()
            batch, scope = self.authorized(db, row)
            producing = self.ledger.managed._candidate(db, attempt)
            work = self.ledger.managed._binding(db, task)
            evidence = self.ledger.managed._evidence(work)
            passed = any(v["digest"] == digest and v["status"] == "passed" for v in candidate["validation"])
            if (producing["task_id"] != task or evidence.digest != digest or not passed or row["status"] != "validated"):
                raise ValueError("Review requires the exact formally validated candidate")
            docket = {"batch": batch["fingerprint"], "attempt": attempt, "task": task, "candidate": digest,
                      "base": candidate["base"], "workspace": work["token"], "repository": work["repository_token"],
                      "producer_session": producing["session_id"], "producer_turn": producing["turn_id"],
                      "diff": candidate["diff"], "criteria": json.loads(row["criteria"])}
            bound = fingerprint(docket)
            previous = db.execute("SELECT * FROM operator_fixture_reviews WHERE attempt=?", (attempt,)).fetchone()
            if previous:
                if previous["fingerprint"] != bound or previous["reviewer"] != FIXTURE_REVIEWER:
                    raise ValueError("Stored independent review does not match the candidate")
                return dict(previous)
            if self.spent(db, batch["id"]) >= scope["max_intents"]:
                self.ledger._task_state(db, task, "blocked", "approved_dispatch_budget_exhausted")
                return None
            changed = tuple(json.loads(work["paths"]))
            file = next((f for f in evidence.files if f.path in changed), None)
            accepted = (docket["criteria"] == [FIXTURE_CRITERION] and evidence.changed == changed
                        and len(changed) == 1 and file is not None and file.mode == "100644"
                        and file.content in (b"READY\n", b"READY\r\n"))
            verdict = "accepted" if accepted else "requires_operator"
            hold = None if accepted else "The fixture reviewer cannot verify these criteria and exact changes."
            db.execute("INSERT INTO operator_fixture_reviews VALUES (?,?,?,?,?,?,?,?)",
                       (attempt, task, json.dumps(docket), bound, FIXTURE_REVIEWER, verdict, self.ledger.now(), hold))
            self.ledger._history(db, task, attempt, "independent_fixture_review",
                                 {"reviewer": FIXTURE_REVIEWER, "fingerprint": bound, "verdict": verdict})
            return {"verdict": verdict, "hold": hold}

    def advance(self):
        from .operator_console import Publication, ReviewInput
        with closing(self.ledger._connect()) as db:
            active = db.execute("SELECT running,project FROM operator_state WHERE id=1").fetchone()
            if (not active["running"]
                    or db.execute("SELECT 1 FROM leases").fetchone()):
                return
            pending = db.execute("""SELECT t.id,t.project_id,w.candidate_attempt_id AS attempt
                FROM tasks t JOIN operator_project_modes p ON p.project=t.project_id
                JOIN task_workspaces w ON w.task_id=t.id
                LEFT JOIN operator_fixture_reviews r ON r.attempt=w.candidate_attempt_id
                LEFT JOIN task_deliveries d ON d.attempt_id=w.candidate_attempt_id
                WHERE p.mode='autonomous' AND t.status='validated' AND r.hold IS NULL AND d.integrated_at IS NULL
                AND (? IS NULL OR p.project=?)
                ORDER BY t.ordinal LIMIT 1""", (active["project"], active["project"])).fetchone()
        if pending:
            attempt = pending["attempt"]
            try:
                candidate = self.console.candidate(attempt)
                review = self.review_fixture(pending["id"], candidate)
                if review is not None and review["verdict"] == "accepted":
                    results = self.console.publish(ReviewInput(
                        candidates=[Publication(attempt=attempt, digest=candidate["digest"])], confirm=True),
                        authority=FIXTURE_REVIEWER)
                    if results[0]["state"] != "published":
                        raise ValueError(results[0]["last_error"] or "Publication requires reconciliation")
                    with closing(self.ledger._connect()) as db:
                        intent, = db.execute("SELECT id FROM task_deliveries WHERE attempt_id=?", (attempt,)).fetchone()
                    self.delivery.integrate_fixture(intent, authority=FIXTURE_REVIEWER)
            except (OSError, ValueError, WorkspaceError, TransitionError) as exc:
                with self.ledger._write() as db:
                    db.execute("UPDATE operator_fixture_reviews SET hold=? WHERE attempt=?", (str(exc)[:300], attempt))
                    db.execute("UPDATE operator_state SET running=0 WHERE id=1")
                    self.ledger._history(db, pending["id"], attempt, "automation_held", {"reason": str(exc)[:300]})
                return
        self.approve_ready_dependencies(active["project"])

    def advance_native(self):
        from .operator_console import Publication, ReviewInput
        worker = self.console.native
        if worker is None or not worker._release or worker._transport.execution_blockers:
            return
        project = worker._binding.project_id
        with closing(self.ledger._connect()) as db:
            queue_state = db.execute("SELECT running,project FROM operator_state WHERE id=1").fetchone()
            if (not queue_state["running"] or queue_state["project"] not in (None, project)
                    or db.execute("SELECT 1 FROM leases").fetchone() or self.mode(db, project) != "autonomous"):
                return
            hold = db.execute("""SELECT t.id,t.reason FROM tasks t WHERE project_id=? AND
                ((status='waiting_decision' AND reason<>'decision_answered') OR status='failed'
                 OR (status='blocked' AND COALESCE(reason,'')<>'waiting_capacity')
                 OR (status='candidate' AND EXISTS(SELECT 1 FROM task_validations v
                     JOIN attempts a ON a.id=v.attempt_id
                     JOIN task_workspaces w ON w.candidate_attempt_id=v.attempt_id
                     WHERE a.task_id=t.id AND v.status<>'passed'))) ORDER BY ordinal LIMIT 1""", (project,)).fetchone()
            pending = db.execute("""SELECT t.id,w.candidate_attempt_id AS attempt,r.verdict
                FROM tasks t JOIN task_workspaces w ON w.task_id=t.id
                LEFT JOIN native_reviews r ON r.producer_attempt=w.candidate_attempt_id
                LEFT JOIN task_deliveries d ON d.attempt_id=w.candidate_attempt_id
                WHERE t.project_id=? AND t.status='validated' AND d.integrated_at IS NULL
                AND (r.task_id IS NULL OR r.verdict='accept') ORDER BY t.ordinal LIMIT 1""", (project,)).fetchone()
        if hold:
            self._hold(hold["id"], None, hold["reason"] or "Inspect the stopped task or review")
            return
        if pending:
            attempt = pending["attempt"]
            try:
                if pending["verdict"] is None:
                    native_review.queue(self.ledger, attempt)
                else:
                    candidate = self.console.candidate(attempt)
                    results = self.console.publish(ReviewInput(
                        candidates=[Publication(attempt=attempt, digest=candidate["digest"])], confirm=True),
                        authority=REVIEW_AUTHORITY)
                    if results[0]["state"] != "published":
                        raise ValueError(results[0]["last_error"] or "Native publication requires reconciliation")
                    with closing(self.ledger._connect()) as db:
                        intent, = db.execute("SELECT id FROM task_deliveries WHERE attempt_id=?", (attempt,)).fetchone()
                    self.delivery.integrate_fixture(intent, authority=REVIEW_AUTHORITY,
                                                    combined_validate=self._check_native_tree(worker, pending["id"]))
            except (OSError, ValueError, WorkspaceError, TransitionError, subprocess.SubprocessError) as exc:
                self._hold(pending["id"], attempt, str(exc))
                return
        try:
            self.approve_ready_dependencies(project, authority=REVIEW_AUTHORITY, native=True)
        except (OSError, ValueError, WorkspaceError, TransitionError, subprocess.SubprocessError) as exc:
            with closing(self.ledger._connect()) as db:
                task = db.execute("SELECT id FROM tasks WHERE project_id=? ORDER BY ordinal LIMIT 1", (project,)).fetchone()
            if task:
                self._hold(task[0], None, str(exc))

    def _hold(self, task, attempt, reason):
        with self.ledger._write() as db:
            db.execute("UPDATE operator_state SET running=0 WHERE id=1")
            self.ledger._history(db, task, attempt, "automation_held", {"reason": reason[:300]})

    def _check_native_tree(self, worker, current_task):
        project = worker._binding.project_id
        def validate(remote, tree, base, _candidate):
            with closing(self.ledger._connect()) as db:
                integrated = db.execute("""SELECT task_id,commit_id FROM task_deliveries WHERE project_id=?
                                        AND state='published' AND integrated_at IS NOT NULL""", (project,)).fetchall()
            if any(not self.delivery.git.contains(remote, item["commit_id"], base) for item in integrated):
                raise WorkspaceError("Prior integrated content is missing from the validation baseline")
            keys = sorted({item["task_id"].split("/", 1)[1] for item in integrated} | {current_task.split("/", 1)[1]})
            files = tree_files(self.ledger.managed.worktrees, remote, tree)
            result = run_validation(worker, project, files, "combined:" + ",".join(keys), timeout=20)
            if result.returncode:
                raise WorkspaceError("Pinned combined validation failed")
        return validate

    def approve_ready_dependencies(self, project, *, authority=FIXTURE_REVIEWER, native=False):
        with closing(self.ledger._connect()) as db:
            pending = db.execute("""SELECT t.* FROM tasks t JOIN operator_project_modes p ON p.project=t.project_id
               JOIN fixture_scopes fs ON fs.task_id=t.id
               WHERE p.mode='autonomous' AND t.status='pending' AND t.approval_ref IS NOT NULL
               AND (? IS NULL OR p.project=?)
               AND fs.approved_base IS NULL AND EXISTS (SELECT 1 FROM dependencies WHERE task_id=t.id)
               AND NOT EXISTS (SELECT 1 FROM dependencies dep WHERE dep.task_id=t.id AND NOT EXISTS (
                   SELECT 1 FROM task_deliveries d WHERE d.task_id=dep.prerequisite_id
                   AND d.project_id=t.project_id AND d.integrated_at IS NOT NULL AND d.authority=?))""",
                                 (project, project, authority)).fetchall()
            for task in pending:
                if native:
                    batch, _ = batch_authority(self.ledger, db, task["id"],
                                               approved=self.console.native._binding.approved_scope)
                else:
                    batch, _ = self.authorized(db, task)
                repo, remote = self.delivery._target(db, task["project_id"])
                commit = self.delivery.git.ref(remote, f"refs/heads/{repo.integration}")
                self.delivery.approve_baseline(task["id"], commit,
                    approval_ref=f"operator-auto-baseline:{batch['fingerprint']}:{commit}", preserve_batch_approval=True)
