"""Owner-authorized import of an existing local Git baseline into Devo."""

from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys

from .mvp_batch import fingerprint
from .task_worktrees import CandidateFile, WorkspaceError, fixture_path, _plain

RELEASE_VALIDATION = "native-enrolled-validation"
RELEASE_REVIEW = "native-codex-review"
REVIEW_AUTHORITY = "Devo native Codex reviewer"


def enrollment(db, project):
    return db.execute("SELECT * FROM native_enrollments WHERE project_id=?", (project,)).fetchone()


def source_git(trees, source, *args):
    return subprocess.run([trees._git_executable, "--no-optional-locks", *args], cwd=source,
                          env=trees.fixture_env() | {"GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1"},
                          capture_output=True, timeout=12, check=True).stdout


def reject_links(path):
    for parent in [*reversed(path.parents), path]:
        _plain(parent)


def prepare_scope(trees, body):
    from .operator_policy import enrollment_preview

    plan = enrollment_preview(trees, body)["scope"]
    source, common = Path(plan["repository"]), Path(plan["common_git"])
    if source.is_relative_to(trees.root) or trees.root.is_relative_to(source):
        raise ValueError("Source and managed storage must be independent")
    if Path(plan["workspace_root"]).parent != trees.root:
        raise ValueError("Choose a new direct child of the configured managed workspace root")
    if len(Path(plan["workspace_root"]).name) != 32 or any(c not in "0123456789abcdef" for c in Path(plan["workspace_root"]).name):
        raise ValueError("Use the preassigned 32-character managed workspace directory name")
    if source != Path(body.repository) or common != Path(source_git(
        trees, source, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()):
        raise ValueError("Use canonical source and Git metadata paths")
    reject_links(source)
    reject_links(common)
    if os.path.lexists(common / "objects/info/alternates") or os.path.lexists(common / "objects/info/http-alternates"):
        raise ValueError("Source uses an external Git object store")
    # Restrict the first release to one owner-pinned, isolated Python entry point.
    argv = body.validation_argv
    if len(argv) != 4 or argv[:3] != ["python", "-I", "-B"]:
        raise ValueError("Use python -I -B with a committed validation script")
    script = fixture_path(argv[3])
    if script.casefold() in {p.casefold() for p in body.paths} or not script.endswith(".py"):
        raise ValueError("The pinned validator must be outside every editable path")
    source_git(trees, source, "check-ref-format", f"refs/heads/{body.integration_branch}")
    if body.integration_branch.startswith(body.development_prefix + "/") or body.integration_branch == body.development_prefix:
        raise ValueError("Choose an isolated integration branch outside the development namespace")
    base = plan["baseline_commit"]
    raw = source_git(trees, source, "show", f"{base}:{script}")
    if not raw or len(raw) > 65536:
        raise ValueError("Use a bounded committed validation script")
    plan["source_identity"] = [common.stat().st_dev, common.stat().st_ino]
    plan["validator_sha256"] = sha256(raw).hexdigest()
    return plan


def verify_source(trees, plan):
    source, common = Path(plan["repository"]), Path(plan["common_git"])
    reject_links(source)
    reject_links(common)
    if (any(os.path.lexists(common / name) for name in ("objects/info/alternates", "objects/info/http-alternates"))
            or [common.stat().st_dev, common.stat().st_ino] != plan["source_identity"]
            or Path(source_git(trees, source, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()) != common
            or source_git(trees, source, "rev-parse", "--verify",
                          f"refs/heads/{plan['baseline_branch']}^{{commit}}").decode().strip() != plan["baseline_commit"]):
        raise WorkspaceError("The authorized source repository identity or branch changed")


def activate(console, body, digest):
    trees = console.ledger.managed.worktrees
    scope = prepare_scope(trees, body)
    if (fingerprint(scope) != digest or body.dependency_project_ids
            or (body.mode == "manual" and body.correction_retries)):
        raise ValueError("Reverify the exact enrollment preview. Cross-project dependencies are outside this release.")
    if body.project == "devo-personal-tasks":
        raise ValueError("Choose an independent project ID")
    with console.ledger._write() as db:
        if (db.execute("SELECT 1 FROM projects WHERE id=?", (body.project,)).fetchone()
                or db.execute("SELECT 1 FROM projects WHERE capacity_group='codex-pilot'").fetchone()):
            raise ValueError("Use a separate ledger for each native enrollment")
        token = Path(scope["workspace_root"]).name
        repo = trees.import_repository(Path(scope["repository"]), scope["baseline_commit"], token,
                                       workspace=Path(scope["workspace_root"]), branch=body.integration_branch,
                                       development_prefix=body.development_prefix)
        verify_source(trees, scope)
        db.execute("INSERT INTO projects VALUES (?,?,?,?)",
                   (body.project, str(repo.primary), "codex-pilot", console.ledger.now()))
        db.execute("INSERT INTO fixture_projects VALUES (?,?,?,?)", (body.project, str(trees.root), token, repo.base))
        db.execute("INSERT INTO native_enrollments VALUES (?,?,?)", (body.project, digest, json.dumps(scope)))
        db.execute("INSERT INTO operator_project_modes VALUES (?,?)", (body.project, body.mode))
        console.delivery.provision_fixture_remote(body.project, transaction=db)
    return {"project": body.project, "repository_token": token, "enrollment": digest,
            "workspace": str(repo.primary), "state": "active_live_locked"}


def run_validation(worker, project, files, selector, *, timeout):
    """Fixed standalone interpreter under offline MXC on sealed copies."""
    from tempfile import TemporaryDirectory
    from .codex_pilot import verify_portable_binary

    ledger = worker._ledger
    verify_portable_binary(worker._binding.executable)
    with closing(ledger._connect()) as db:
        row = enrollment(db, project)
        if row is None:
            raise ValueError("Missing validation enrollment")
        plan = json.loads(row["policy"])
        if fingerprint(plan) != row["fingerprint"]:
            raise ValueError("Validation enrollment changed")
    verify_source(ledger.managed.worktrees, plan)
    relative = plan["validation_argv"][3]
    script = next((f for f in files if f.path == relative), None)
    if script is None or sha256(script.content).hexdigest() != plan["validator_sha256"]:
        raise WorkspaceError("Pinned validator differs from the approved baseline")
    trees = ledger.managed.worktrees
    with TemporaryDirectory(prefix="native-validation-", dir=trees.root) as temp:
        root = Path(temp)
        sealed, profile = root / "source", root / "profile"
        sealed.mkdir()
        profile.mkdir()
        for file in files:
            path = sealed / fixture_path(file.path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(file.content)
        interpreter = Path(sys.base_prefix) / "python.exe"
        filesystem = {":minimal": "read", str(interpreter.parent): "read",
                      str(worker._binding.profile_home): "deny", str(worker._repo.common.parent): "deny"}
        for suffix in ("", "-wal", "-shm", "-journal"):
            filesystem[str(ledger.database) + suffix] = "deny"
        entries = ", ".join(f"{json.dumps(path)}={json.dumps(mode)}" for path, mode in filesystem.items())
        config = ('permissions.devo-enrolled-validator={filesystem={' + entries
                  + ', ":workspace_roots"={"."="read"}}, network={enabled=false}}')
        env = trees.fixture_env() | {"CODEX_HOME": str(profile)}
        for name in ("USERPROFILE", "LOCALAPPDATA", "APPDATA", "COMSPEC"):
            if name in os.environ:
                env[name] = os.environ[name]
        result = subprocess.run((str(worker._binding.executable), "-c", "windows.sandbox=mxc", "-c", config,
                                 "sandbox", "--include-managed-config", "--permission-profile",
                                 "devo-enrolled-validator", "--cd", str(sealed), "--", str(interpreter),
                                 "-I", "-B", str(sealed / relative), selector),
                                cwd=sealed, env=env, capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout)
        if result.returncode == 0 and f"PASS {selector}".encode() not in result.stdout.splitlines():
            raise WorkspaceError("Pinned validator did not emit its exact passing receipt")
        return result


def tree_files(trees, repo, tree):
    return tuple(CandidateFile(name, mode, trees._git(repo, "cat-file", "blob", blob))
                 for name, (mode, blob) in trees.tree_entries(repo, tree).items())

def batch_authority(ledger, db, task_id, *, approved=None):
    row = db.execute("""SELECT t.*,b.id AS batch_id,b.fingerprint,b.policy,b.approval,s.paths,s.validation_id,
                        e.policy AS enrollment_policy,e.fingerprint AS enrollment_fingerprint,
                        f.token,f.base FROM tasks t JOIN operator_tasks ot ON ot.task_id=t.id
                        JOIN operator_batches b ON b.id=ot.batch AND b.project=t.project_id
                        JOIN native_enrollments e ON e.project_id=t.project_id
                        JOIN fixture_projects f ON f.project_id=t.project_id
                        JOIN fixture_scopes s ON s.task_id=t.id WHERE t.id=?""", (task_id,)).fetchone()
    if row is None:
        raise ValueError("Task lacks a native enrollment and approved batch")
    plan, policy = json.loads(row["enrollment_policy"]), json.loads(row["policy"])
    digest = fingerprint(policy)
    spec = next((item for item in policy["tasks"] if task_id == f"{policy['project']}/{item['id']}"), None)
    actual_deps = {x[0] for x in db.execute("SELECT prerequisite_id FROM dependencies WHERE task_id=?", (task_id,))}
    if (digest != row["fingerprint"] or (approved is not None and digest != approved)
            or row["approval"] != "operator-batch:" + digest or row["approval_ref"] != row["approval"]
            or fingerprint(plan) != row["enrollment_fingerprint"] or policy["enrollment"] != row["enrollment_fingerprint"]
            or (policy["project"], policy["repository"], policy["base"], policy["mode"]) !=
               (row["project_id"], row["token"], row["base"], plan["mode"])
            or not 1 <= len(policy["tasks"]) <= plan["max_tasks"]
            or not 1 <= policy["max_turns"] <= plan["max_intents"]
            or not 0 <= policy["correction_retries"] <= plan["correction_retries"]
            or spec is None or row["objective"] != spec["objective"] or json.loads(row["criteria"]) != spec["criteria"]
            or row["priority"] != spec.get("priority", 0) or json.loads(row["paths"]) != spec["paths"]
            or not set(spec["paths"]) <= set(plan["paths"]) or row["validation_id"] != RELEASE_VALIDATION
            or actual_deps != {f"{policy['project']}/{d}" for d in spec["dependencies"]}):
        raise ValueError("Native task authorization drifted from the exact owner scope")
    verify_source(ledger.managed.worktrees, plan)
    return row, policy
