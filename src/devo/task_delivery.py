"""SQLite-backed trusted publication mode for managed disposable worktrees."""

from contextlib import closing, nullcontext
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

from . import mvp_batch as mvp
from .fixture_delivery_git import FixtureGit, OID, TASK_REF
from .git_delivery import MAX_SECRET_SCAN_BYTES, _is_forbidden_path, secret_signal_types
from .task_worktrees import WorkspaceError


def _stable_digest(mapping: dict) -> str:
    return sha256(json.dumps(mapping, sort_keys=True).encode()).hexdigest()


class ManagedTaskDelivery:
    def __init__(self, ledger) -> None:
        if ledger.managed is None:
            raise ValueError("Trusted task delivery requires the disposable fixture ledger")
        self.ledger = ledger
        self.managed = ledger.managed
        self.git = FixtureGit(self.managed.worktrees)

    @staticmethod
    def _project(db, project_id):
        row = db.execute("""
            SELECT p.workspace AS primary_path, f.root, f.token AS repository_token,
                   f.base AS repository_base, f.base AS authorized_base, f.project_id
            FROM fixture_projects f JOIN projects p ON p.id = f.project_id WHERE f.project_id = ?
        """, (project_id,)).fetchone()
        if row is None:
            raise ValueError("An enrolled disposable project is required")
        return row

    def provision_fixture_remote(self, project_id: str, *, transaction=None) -> Path:
        with (self.ledger._write() if transaction is None else nullcontext(transaction)) as db:
            repo = self.managed._repository(self._project(db, project_id))
            if db.execute("SELECT 1 FROM fixture_delivery_targets WHERE project_id = ?", (project_id,)).fetchone():
                raise ValueError("Fixture receiver is already enrolled")
            remote, config_hash = self.git.create_remote(repo)
            identity = remote.stat()
            db.execute("INSERT INTO fixture_delivery_targets VALUES (?, ?, ?, ?)",
                       (project_id, identity.st_dev, identity.st_ino, config_hash))
            return remote

    def _target(self, db, project_id):
        repo = self.managed._repository(self._project(db, project_id))
        target = db.execute("SELECT * FROM fixture_delivery_targets WHERE project_id = ?", (project_id,)).fetchone()
        if target is None:
            raise ValueError("Fixture receiver is not enrolled")
        remote = self.git.remote(repo, target["config_hash"])
        identity = remote.stat()
        if (identity.st_dev, identity.st_ino) != (target["remote_device"], target["remote_inode"]):
            raise WorkspaceError("Fixture receiver directory identity changed")
        head = self.git._run(remote, "symbolic-ref", "HEAD").stdout.decode("ascii").strip()
        if head != f"refs/heads/{repo.integration}":
            raise WorkspaceError("Receiver integration branch changed")
        from .native_enrollment import enrollment
        entry = enrollment(db, project_id)
        if entry is not None:
            plan = json.loads(entry["policy"])
            if (plan["development_prefix"], plan["integration_branch"], Path(plan["workspace_root"])) != (
                    repo.development, repo.integration, repo.common.parent):
                raise WorkspaceError("Managed branches or workspace differ from approved enrollment")
        return repo, remote

    def destination(self, attempt_id: str) -> str:
        with closing(self.ledger._connect()) as db:
            attempt = self.managed._candidate(db, attempt_id)
            return "refs/heads/" + self.managed._binding(db, attempt["task_id"])["branch"]

    def _snapshot(self, db, attempt_id):
        attempt = self.managed._candidate(db, attempt_id)
        work = self.managed._binding(db, attempt["task_id"])
        if work["approved_base"] is not None:
            self.verify_baseline(db, attempt["task_id"], work["approved_base"])
        material = self.managed._evidence(work)
        if material.digest != attempt["candidate_fingerprint"] or not material.changed:
            raise WorkspaceError("Candidate bytes differ from the reviewed workspace")
        proof = self.managed._approved_evidence(db, attempt)
        if proof is None or proof["finished_at"] is None or proof["responded_at"] is None:
            raise ValueError("Exact semantic review and passing formal validation are required")
        project_id, = db.execute("SELECT project_id FROM tasks WHERE id = ?", (attempt["task_id"],)).fetchone()
        changed = set(material.changed)
        if any(_is_forbidden_path(path) for path in changed):
            raise WorkspaceError("Candidate includes a path forbidden by trusted delivery")
        for file in material.files:
            if file.path not in changed:
                continue
            if len(file.content) > MAX_SECRET_SCAN_BYTES or b"\0" in file.content:
                raise WorkspaceError("Changed candidate is outside the trusted fixture scan limits")
            try:
                file.content.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise WorkspaceError("Trusted fixture delivery requires UTF-8 changed content") from exc
            if secret_signal_types(file.content):
                raise WorkspaceError("Trusted delivery rejected a secret signal in reviewed bytes")
        bindings = {
            "task_id": attempt["task_id"], "attempt_id": attempt_id, "project_id": project_id,
            "repository_token": work["repository_token"], "workspace_token": work["token"],
            "workspace_path": work["path"], "session_id": attempt["session_id"], "turn_id": attempt["turn_id"],
            "scope_digest": attempt["scope_digest"], "base": work["base"], "candidate_digest": material.digest,
            "approval_ref": attempt["approval_ref"], "evidence_digest": _stable_digest(dict(proof)),
            "destination": "refs/heads/" + work["branch"],
        }
        return bindings, material

    def authorize(self, attempt_id: str, destination: str, *, authority: str) -> str:
        if not authority.strip() or len(authority) > 200 or not TASK_REF.fullmatch(destination):
            raise ValueError("Explicit trusted fixture authority and task destination are required")
        with self.ledger._write() as db:
            binding, _ = self._snapshot(db, attempt_id)
            if binding["destination"] != destination:
                raise ValueError("Destination is not the enrolled task branch")
            repo, remote = self._target(db, binding["project_id"])
            if repo.token != binding["repository_token"]:
                raise WorkspaceError("Publication repository differs from the candidate")
            previous = db.execute("SELECT * FROM task_deliveries WHERE attempt_id = ?", (attempt_id,)).fetchone()
            if previous is not None:
                if any(previous[key] != value for key, value in binding.items()) or previous["authority"] != authority:
                    raise ValueError("Conflicting prior delivery authorization")
                return previous["id"]
            if self.git.ref(remote, destination) is not None:
                raise ValueError("A new delivery requires an absent destination")
            intent = uuid4().hex
            request = binding | {"id": intent, "authority": authority, "authorized_at": self.ledger.now()}
            columns = ", ".join(request)
            values = ", ".join("?" for _ in request)
            db.execute(f"INSERT INTO task_deliveries ({columns}, state) VALUES ({values}, 'authorized')",
                       tuple(request.values()))
            self._history(db, request, "authorized")
            return intent

    @staticmethod
    def _request(db, intent):
        row = db.execute("SELECT * FROM task_deliveries WHERE id = ?", (intent,)).fetchone()
        if row is None:
            raise ValueError("Trusted task delivery request does not exist")
        return dict(row)

    def get(self, intent: str) -> dict:
        with closing(self.ledger._connect()) as db:
            return self._request(db, intent)

    def _history(self, db, request, action, **info):
        self.ledger._history(db, request["task_id"], request["attempt_id"],
                             f"delivery_{action}", {"intent": request["id"], **info})

    def _state(self, db, row, state, *, error=None):
        db.execute("UPDATE task_deliveries SET state = ?, last_error = ? WHERE id = ?",
                   (state, error, row["id"]))
        self._history(db, row, state if not error else "reconciliation", state=state, error=error)

    def _raw_commit(self, row) -> bytes:
        raw = self.git.commit_bytes(row["tree_id"], row["base"], row["id"], row["authorized_at"])
        if self.git.commit_id(raw) != row["commit_id"]:
            raise WorkspaceError("Persisted commit identity is inconsistent")
        return raw

    def _reconcile(self, db, row, remote, observed):
        if observed is None:
            if row["state"] == "published":
                raise WorkspaceError("Previously published destination disappeared")
            return False
        if row["committed_at"] is None or observed != row["commit_id"]:
            raise WorkspaceError("Destination points to a different or unauthorized commit")
        self.git.verify_commit(remote, observed, self._raw_commit(row))
        if row["state"] != "published":
            db.execute("UPDATE task_deliveries SET published_at = ? WHERE id = ?",
                       (self.ledger.now(), row["id"]))
            self._state(db, row, "published")
        return True

    def _step(self, db, row) -> bool:
        if row["state"] == "blocked":
            return True
        repo, remote = self._target(db, row["project_id"])
        if repo.token != row["repository_token"] or not self.git.is_task_ref(repo, row["destination"]):
            raise WorkspaceError("Stored authorization differs from the enrolled repository or ref")
        try:
            observed = self.git.ref(remote, row["destination"])
        except WorkspaceError as exc:
            self._state(db, row, row["state"], error=f"Destination read uncertain: {exc}")
            return True
        if self._reconcile(db, row, remote, observed):
            return True

        binding, material = self._snapshot(db, row["attempt_id"])
        if any(row[key] != value for key, value in binding.items()):
            raise WorkspaceError("Attempt, scope, evidence or worktree drifted from delivery authorization")
        if row["state"] == "authorized":
            tree = self.git.tree(repo, material.files)
            raw = self.git.commit_bytes(tree, row["base"], row["id"], row["authorized_at"])
            db.execute("UPDATE task_deliveries SET tree_id = ?, commit_id = ? WHERE id = ?",
                       (tree, self.git.commit_id(raw), row["id"]))
            self._state(db, row, "planned")
            return False
        raw = self._raw_commit(row)
        if row["state"] == "planned":
            how = self.git.write_commit(repo.common, row["commit_id"], raw)
            db.execute("UPDATE task_deliveries SET committed_at = ? WHERE id = ?",
                       (self.ledger.now(), row["id"]))
            self._history(db, row, f"commit_{how}", commit=row["commit_id"])
            self._state(db, row, "committed")
            return False

        self.git.verify_commit(repo.common, row["commit_id"], raw)
        error = None
        try:
            self.git.push(repo, remote, row["commit_id"], row["destination"])
        except WorkspaceError as exc:
            error = str(exc)
        try:
            observed = self.git.ref(remote, row["destination"])
        except WorkspaceError as exc:
            self._state(db, row, "committed", error=f"Publication requires reconciliation: {exc}")
            return True
        if not self._reconcile(db, row, remote, observed):
            self._state(db, row, "committed", error=error or "Receiver did not retain the authorized publication")
        return True

    def _run(self, intent: str) -> dict:
        """Called by the trusted runner after explicit confirmation."""
        for _ in range(3):
            with self.ledger._write() as db:
                row = self._request(db, intent)
                try:
                    done = self._step(db, row)
                except (OSError, ValueError, WorkspaceError) as exc:
                    self._state(db, row, "blocked", error=str(exc))
                    done = True
            if done:
                break
        return self.get(intent)

    def _integrated(self, db, row, tip=None):
        repo, remote = self._target(db, row["project_id"])
        if row["state"] != "published" or self.git.ref(remote, row["destination"]) != row["commit_id"]:
            raise ValueError("An exact prior fixture publication is required")
        self.git.verify_commit(remote, row["commit_id"], self._raw_commit(row))
        current = self.git.ref(remote, f"refs/heads/{repo.integration}")
        if current is None or (tip is not None and tip != current) or not self.git.contains(remote, row["commit_id"], current):
            raise ValueError("Published commit is absent from the authorized integration baseline")
        return repo, remote, current

    def record_integration(self, intent: str, *, authority: str) -> str:
        if not authority.strip():
            raise ValueError("Record the authority verifying fixture integration")
        with self.ledger._write() as db:
            row = self._request(db, intent)
            _, _, tip = self._integrated(db, row)
            if row["integrated_tip"] != tip:
                db.execute("UPDATE task_deliveries SET integrated_tip = ?, integrated_at = ? WHERE id = ?",
                           (tip, self.ledger.now(), intent))
                self._history(db, row, "integrated", base=tip, authority=authority)
            return tip

    def integrate_fixture(self, intent: str, *, authority: str, combined_validate=None) -> str:
        """Validate and fast-forward only an enrolled local fixture receiver."""
        ledger = self.ledger
        with ledger._write() as db:
            from .native_enrollment import REVIEW_AUTHORITY, enrollment
            row = self._request(db, intent)
            native = enrollment(db, row["project_id"])
            validation_policy = None
            if native is not None:
                if authority != REVIEW_AUTHORITY or combined_validate is None:
                    raise ValueError("Native autonomous integration requires its pinned combined validator")
                validation_policy = native["fingerprint"]
            if row["state"] != "published" or row["authority"] != authority or not authority.strip():
                raise ValueError("Integration requires the exact trusted fixture publication authority")
            repo, remote = self._target(db, row["project_id"])
            if repo.token != row["repository_token"] or self.git.ref(remote, row["destination"]) != row["commit_id"]:
                raise WorkspaceError("Published fixture candidate changed before integration")
            self.git.verify_commit(remote, row["commit_id"], self._raw_commit(row))
            if row["integrated_tip"] is not None:
                self._integrated(db, row)
                return row["integrated_tip"]
            prior = db.execute("""SELECT detail FROM history WHERE attempt_id=? AND kind='delivery_integration_planned'""",
                               (row["attempt_id"],)).fetchone()
            if prior is None:
                base = self.git.ref(remote, f"refs/heads/{repo.integration}")
                if base is None or not self.git.contains(remote, row["base"], base):
                    raise WorkspaceError("Current integration base does not descend from the reviewed candidate base")
                if self.git.contains(remote, row["commit_id"], base):
                    raise WorkspaceError("Publication was integrated without a recorded combined validation")
                current = self.managed.worktrees.tree_entries(remote, base)
                candidate = self.managed.worktrees.tree_entries(remote, row["commit_id"])
                reviewed_base = self.managed.worktrees.tree_entries(remote, row["base"])
                changed = {name for name in candidate.keys() | reviewed_base.keys()
                           if candidate.get(name) != reviewed_base.get(name)}
                if not changed or any(current.get(name) != reviewed_base.get(name) for name in changed):
                    raise WorkspaceError("Integration requires disjoint changes or a verified dependent baseline")
                expected = {name: current[name] for name in current.keys() - changed}
                expected.update((name, candidate[name]) for name in changed if name in candidate)
                tree = self.git.fixture_merge(remote, base, row["commit_id"], check_fixture_results=combined_validate is None)
                if self.managed.worktrees.tree_entries(remote, tree) != expected:
                    raise WorkspaceError("Combined tree differs from the exact reviewed changes")
                if combined_validate is not None:
                    combined_validate(remote, tree, base, row["commit_id"])
                stamp = int(ledger.now())
                raw = self._integration_commit(base, row["commit_id"], tree, intent, stamp)
                commit = self.git.commit_id(raw)
                self.git.write_commit(remote, commit, raw)
                self._history(db, row, "integration_planned", base=base, tree=tree, commit=commit,
                              stamp=stamp, combined_validation="passed", validation_policy=validation_policy)
            else:
                plan = json.loads(prior["detail"])
                if plan["combined_validation"] != "passed" or plan.get("validation_policy") != validation_policy:
                    raise WorkspaceError("The recorded combined validation no longer matches its authorized policy")
                base, tree, commit, stamp = (plan[key] for key in ("base", "tree", "commit", "stamp"))
                raw = self._integration_commit(base, row["commit_id"], tree, intent, stamp)
        # The validated plan must be durable before moving the local branch.
        with ledger._write() as db:
            current = self._request(db, intent)
            _, current_remote = self._target(db, row["project_id"])
            if (current != row or current_remote != remote or self.git.ref(remote, row["destination"]) != row["commit_id"]
                    or db.execute("SELECT 1 FROM leases").fetchone()):
                raise WorkspaceError("Publication or runner ownership changed during integration")
            self.git.verify_commit(remote, commit, raw)
            head = self.git.ref(remote, f"refs/heads/{repo.integration}")
            if head == base:
                if repo.integration == "main":
                    self.git.advance_fixture_main(remote, old=base, new=commit)
                else:
                    self.git.advance_fixture_main(remote, old=base, new=commit, integration=repo.integration)
            elif head != commit:
                raise WorkspaceError("Integration branch moved outside the exact validated plan")
            self._integrated(db, row, tip=commit)
            db.execute("UPDATE task_deliveries SET integrated_tip=?,integrated_at=? WHERE id=?",
                       (commit, ledger.now(), intent))
            self._history(db, row, "integrated", base=commit, authority=authority, combined_validation="passed")
            return commit

    @staticmethod
    def _integration_commit(base, task_commit, tree, intent, stamp):
        identity = f"Devo Trusted Fixture <fixture@example.invalid> {stamp} +0000"
        return (f"tree {tree}\nparent {base}\nparent {task_commit}\nauthor {identity}\n"
                f"committer {identity}\n\nIntegrate validated fixture intent {intent}\n").encode()

    def verify_baseline(self, db, task_id: str, base: str) -> None:
        dependencies = db.execute("""
            SELECT d.prerequisite_id, b.base AS binding_base, p.*
            FROM dependencies d LEFT JOIN dependency_baselines b
              ON b.task_id = d.task_id AND b.prerequisite_id = d.prerequisite_id
            LEFT JOIN task_deliveries p ON p.id = b.delivery_id
            JOIN tasks t ON t.id = d.task_id
            WHERE d.task_id = ? AND (p.project_id = t.project_id OR p.id IS NULL)
        """, (task_id,)).fetchall()
        required, = db.execute("SELECT COUNT(*) FROM dependencies WHERE task_id = ?", (task_id,)).fetchone()
        if not dependencies or len(dependencies) != required:
            raise WorkspaceError("Approved baseline is missing prerequisite evidence")
        for publication in dependencies:
            if (publication["id"] is None or publication["binding_base"] != base
                    or publication["task_id"] != publication["prerequisite_id"]
                    or publication["integrated_at"] is None):
                raise WorkspaceError("Approved baseline has a different prerequisite binding")
            try:
                _, remote, current = self._integrated(db, publication)
            except ValueError as exc:
                raise WorkspaceError("Approved prerequisite is no longer integrated") from exc
            if (not self.git.contains(remote, publication["commit_id"], base)
                    or not self.git.contains(remote, base, current)):
                raise WorkspaceError("Approved base is no longer on the fixture integration branch")

    def approve_baseline(self, task_id: str, base: str, *, approval_ref: str, preserve_batch_approval=False) -> None:
        if not OID.fullmatch(base) or not approval_ref.strip():
            raise ValueError("Explicit base and replacement approval evidence are required")
        with self.ledger._write() as db:
            task = db.execute("""
                SELECT t.* FROM tasks t JOIN fixture_scopes s ON s.task_id = t.id
                WHERE t.id = ? AND t.status = 'pending'
                  AND NOT EXISTS (SELECT 1 FROM attempts a WHERE a.task_id = t.id)
            """, (task_id,)).fetchone()
            if task is None or task["approval_ref"] is None or task["approval_ref"] == approval_ref:
                raise ValueError("A pending fixture task and new approval evidence are required")
            prerequisites = db.execute("""
                SELECT d.prerequisite_id, p.* FROM dependencies d LEFT JOIN task_deliveries p
                    ON p.task_id = d.prerequisite_id AND p.project_id = ?
                       AND p.integrated_at IS NOT NULL AND p.state = 'published'
                WHERE d.task_id = ? ORDER BY d.prerequisite_id
            """, (task["project_id"], task_id)).fetchall()
            if not prerequisites or any(row["id"] is None for row in prerequisites):
                raise ValueError("Every prerequisite needs recorded same-project integration")
            for publication in prerequisites:
                repo, remote, _ = self._integrated(db, publication, tip=base)
            self.git.fetch_base(repo, remote, base)
            db.execute("DELETE FROM dependency_baselines WHERE task_id = ?", (task_id,))
            db.executemany("INSERT INTO dependency_baselines VALUES (?, ?, ?, ?)",
                           ((task_id, row["prerequisite_id"], row["id"], base) for row in prerequisites))
            db.execute("UPDATE fixture_scopes SET approved_base = ? WHERE task_id = ?", (base, task_id))
            # The native enrollment and its correction policy retain the batch
            # approval. The exact integration base and its approval are separate.
            task_approval = task["approval_ref"] if task["project_id"] == mvp.PROJECT or preserve_batch_approval else approval_ref
            db.execute("UPDATE tasks SET approval_ref = ?, updated_at = ? WHERE id = ?",
                       (task_approval, self.ledger.now(), task_id))
            self.ledger._history(db, task_id, None, "approved_integration_baseline",
                                 {"base": base, "approval_ref": approval_ref})
