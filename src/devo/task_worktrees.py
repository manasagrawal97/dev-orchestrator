"""Worktrees backed only by repositories created in a disposable fixture root."""

from dataclasses import dataclass
from hashlib import sha1, sha256
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from uuid import uuid4


_COMPONENT = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}\Z")
_OID = re.compile(r"[0-9a-f]{40}\Z")
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"{prefix}{i}" for prefix in ("COM", "LPT") for i in range(1, 10))}


class WorkspaceError(RuntimeError):
    pass


def fixture_path(name: str) -> str:
    parts = name.split("/")
    if not all(_COMPONENT.fullmatch(part) and not part.endswith(".")
               and part.split(".")[0].upper() not in _RESERVED for part in parts):
        raise WorkspaceError("Unsafe fixture path")
    return "/".join(parts)


def _plain(path: Path) -> os.stat_result:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise WorkspaceError(f"Link or reparse point in managed state: {path.name}")
    if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
        raise WorkspaceError(f"Linked file in managed state: {path.name}")
    return info


@dataclass(frozen=True)
class FixtureRepository:
    root: Path
    token: str
    base: str
    common: Path
    primary: Path
    integration: str = "main"
    development: str = "devo-task"


@dataclass(frozen=True)
class TaskWorkspace:
    path: Path
    branch: str
    token: str


@dataclass(frozen=True)
class CandidateFile:
    path: str
    mode: str
    content: bytes

    @property
    def blob_id(self) -> str:
        header = f"blob {len(self.content)}\0".encode()
        return sha1(header + self.content).hexdigest()


@dataclass(frozen=True)
class WorkspaceEvidence:
    digest: str
    changed: tuple[str, ...]
    validation_input: bytes | None
    files: tuple[CandidateFile, ...]


class FixtureWorktrees:
    def __init__(self, root: Path) -> None:
        if not root.is_absolute() or ".." in root.parts:
            raise WorkspaceError("Fixture root must be absolute and canonical")
        self.root = root
        self._inside(root)
        git = shutil.which("git")
        if git is None:
            raise WorkspaceError("Git is required for fixture worktrees")
        self._git_executable = git

    def _inside(self, path: Path) -> Path:
        if not path.is_absolute() or ".." in path.parts or not path.is_relative_to(self.root):
            raise WorkspaceError("Path is outside the disposable fixture root")
        for component in [*reversed(path.parents), path]:
            _plain(component)
        return path

    def fixture_env(self) -> dict[str, str]:
        env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE") if key in os.environ}
        env.update(TEMP=str(self.root), TMP=str(self.root), HOME=str(self.root), USERPROFILE=str(self.root),
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
                   GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1")
        return env

    def _git(self, cwd: Path, *args: str) -> bytes:
        self._inside(cwd)
        try:
            result = subprocess.run(
                [self._git_executable, "-c", f"core.hooksPath={os.devnull}", "-c", "core.autocrlf=false",
                 *args], cwd=cwd, env=self.fixture_env(), capture_output=True, timeout=12,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WorkspaceError("Disposable fixture Git failed to finish") from exc
        if result.returncode:
            raise WorkspaceError(result.stderr.decode(errors="replace")[:600])
        return result.stdout

    def create_repository(self, files: dict[str, str]) -> FixtureRepository:
        if not files:
            raise WorkspaceError("A disposable repository needs a fixture file")
        for name in files:
            fixture_path(name)
        self._inside(self.root)
        token = uuid4().hex
        folder = self.root / token
        folder.mkdir()
        primary, common = folder / "primary", folder / "common.git"
        primary.mkdir()
        self._git(primary, "init", "--initial-branch=main")
        for name, content in files.items():
            file = primary.joinpath(*name.split("/"))
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(content, encoding="utf-8")
        self._git(primary, "add", "--all")
        self._git(primary, "-c", "user.name=Devo Fixture", "-c", "user.email=fixture@example.invalid",
                  "commit", "-m", "Disposable fixture baseline")
        base = self._git(primary, "rev-parse", "HEAD").decode().strip()
        self._git(folder, "clone", "--bare", "--no-local", str(primary), str(common))
        self._git(common, "config", "--remove-section", "remote.origin")
        configuration = sha256((common / "config").read_bytes()).hexdigest()
        (folder / "owner.json").write_text(
            json.dumps({"token": token, "base": base, "configuration": configuration}), encoding="utf-8",
        )
        (folder / "tasks").mkdir()
        return self.repository(token, base)

    def import_repository(self, source, base, token, *, workspace, branch, development_prefix):
        folder = self.root / token
        if workspace != folder:
            raise WorkspaceError(f"Set the managed workspace to {folder.parent} / the directory supplied in the enrollment")
        folder.mkdir()
        primary, common = folder / "primary", folder / "common.git"
        primary.mkdir()
        self._git(primary, "init", "--initial-branch=" + branch)
        self._git(primary, "-c", "protocol.file.allow=always", "fetch", "--no-tags",
                  "--no-write-fetch-head", "--", str(source), base)
        if self._git(primary, "update-ref", f"refs/heads/{branch}", base):
            raise WorkspaceError("Could not create the isolated baseline")
        self._git(primary, "reset", "--hard", base)
        self._git(folder, "clone", "--bare", "--no-local", str(primary), str(common))
        self._git(common, "config", "--remove-section", "remote.origin")
        config = sha256((common / "config").read_bytes()).hexdigest()
        (folder / "owner.json").write_text(json.dumps({"token": token, "base": base, "configuration": config,
                                        "integration": branch, "development": development_prefix}), encoding="utf-8")
        (folder / "tasks").mkdir()
        (folder / "review").mkdir()
        repo = self.repository(token, base)
        self.tree_entries(common, base)
        return repo

    def repository(self, token: str, base: str) -> FixtureRepository:
        if not re.fullmatch(r"[0-9a-f]{32}", token) or not _OID.fullmatch(base):
            raise WorkspaceError("Invalid repository identity")
        folder = self._inside(self.root / token)
        marker = self._inside(folder / "owner.json")
        common = self._inside(folder / "common.git")
        primary = self._inside(folder / "primary")
        expected = {
            "token": token, "base": base,
            "configuration": sha256(self._inside(common / "config").read_bytes()).hexdigest(),
        }
        identity = json.loads(marker.read_text(encoding="utf-8"))
        integration = identity.get("integration", "main")
        development = identity.get("development", "devo-task")
        if "integration" in identity or "development" in identity:
            for ref in (integration, development):
                if not isinstance(ref, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,119}", ref):
                    raise WorkspaceError("Invalid managed branch namespace")
                self._git(common, "check-ref-format", f"refs/heads/{ref}")
            expected.update(integration=integration, development=development)
        if identity != expected:
            raise WorkspaceError("Disposable repository identity or configuration changed")
        if any(os.path.lexists(common / name) for name in (
            "objects/info/alternates", "objects/info/http-alternates", "config.worktree",
        )):
            raise WorkspaceError("Unexpected Git configuration or alternate object store")
        for name in ("HEAD", "objects", "refs"):
            self._inside(common / name)
        for name in ("objects", "refs"):
            for directory, folders, files in os.walk(common / name):
                for entry in folders + files:
                    _plain(Path(directory) / entry)
        return FixtureRepository(self.root, token, base, common, primary, integration, development)

    def workspace(self, repo: FixtureRepository, token: str) -> TaskWorkspace:
        if not re.fullmatch(r"[0-9a-f]{32}", token):
            raise WorkspaceError("Invalid workspace identity")
        parent = self._inside(self.root / repo.token / "tasks")
        return TaskWorkspace(parent / token, f"{repo.development}/{token}", token)

    def fixture_file(self, workspace: Path, name: str) -> Path:
        file = workspace.joinpath(*fixture_path(name).split("/"))
        if not workspace.is_relative_to(self.root) or workspace.parent.name != "tasks":
            raise WorkspaceError("Simulation writes require a managed task workspace")
        self._inside(file)
        return file

    def allocate(self, repo: FixtureRepository, workspace: TaskWorkspace) -> None:
        if workspace != self.workspace(repo, workspace.token):
            raise WorkspaceError("Invalid workspace assignment")
        if os.path.lexists(workspace.path):
            raise WorkspaceError("Workspace path already exists")
        self._git(repo.common, "worktree", "add", "-b", workspace.branch, str(workspace.path), repo.base)

    def tree_entries(self, cwd: Path, revision: str) -> dict[str, tuple[str, str]]:
        entries = self._git(cwd, "ls-tree", "-r", "-z", revision).decode("utf-8").split("\0")
        files = {}
        for entry in entries:
            if entry:
                descriptor, name = entry.split("\t", 1)
                mode, kind, oid = descriptor.split()
                if kind != "blob" or mode not in ("100644", "100755") or not _OID.fullmatch(oid):
                    raise WorkspaceError("Only ordinary fixture blobs are supported")
                files[fixture_path(name)] = (mode, oid)
        return files

    def _verify_index(self, cwd: Path, baseline: dict[str, tuple[str, str]]) -> None:
        tracked = self._git(cwd, "ls-files", "-v", "-z").decode("utf-8").split("\0")
        if any(entry and not entry.startswith("H ") for entry in tracked):
            raise WorkspaceError("Unexpected task index flags")
        entries = self._git(cwd, "ls-files", "--stage", "-z").decode("utf-8").split("\0")
        staged = {}
        for entry in entries:
            if entry:
                descriptor, name = entry.split("\t", 1)
                mode, oid, stage = descriptor.split()
                if stage != "0":
                    raise WorkspaceError("Unmerged task index")
                staged[fixture_path(name)] = (mode, oid)
        if staged != baseline:
            raise WorkspaceError("Task index differs from the authorized base")

    def evidence(
        self, repo: FixtureRepository, workspace: TaskWorkspace, allowed_paths: tuple[str, ...],
    ) -> WorkspaceEvidence:
        if workspace != self.workspace(repo, workspace.token):
            raise WorkspaceError("Workspace assignment changed")
        root = self._inside(workspace.path)
        private = self._inside(repo.common / "worktrees" / workspace.token)
        dotgit = self._inside(root / ".git")
        target = dotgit.read_text(encoding="utf-8").strip()
        if not target.startswith("gitdir: ") or Path(target.removeprefix("gitdir: ")) != private:
            raise WorkspaceError("Worktree Git directory changed")
        for name in ("HEAD", "commondir", "gitdir", "index"):
            self._inside(private / name)
        if os.path.lexists(private / "config.worktree"):
            raise WorkspaceError("Unexpected worktree-specific Git configuration")
        if ((private / "commondir").read_text(encoding="utf-8").strip() != "../.."
                or Path((private / "gitdir").read_text(encoding="utf-8").strip()) != dotgit):
            raise WorkspaceError("Git common directory or reverse binding changed")
        baseline = self.tree_entries(repo.common, repo.base)
        self._verify_index(root, baseline)
        digest = sha256()
        materials = []
        size = 0
        validation_input = None
        for directory, folders, files in os.walk(root):
            parent = Path(directory)
            for name in sorted(folders + files):
                file = parent / name
                if file == dotgit:
                    continue
                info = _plain(file)
                rel = fixture_path(file.relative_to(root).as_posix())
                if stat.S_ISDIR(info.st_mode):
                    continue
                if not stat.S_ISREG(info.st_mode):
                    raise WorkspaceError("Non-regular fixture file")
                size += info.st_size
                if size > 4 * 1024 * 1024:
                    raise WorkspaceError("Fixture content exceeds the evidence limit")
                with file.open("rb") as stream:
                    content = stream.read(info.st_size + 1)
                if len(content) != info.st_size:
                    raise WorkspaceError("Fixture content changed during evidence collection")
                if rel == "result.txt":
                    validation_input = content
                mode = (baseline.get(rel, ("100644", ""))[0] if os.name == "nt"
                        else "100755" if info.st_mode & stat.S_IXUSR else "100644")
                materials.append(CandidateFile(rel, mode, content))
                digest.update(json.dumps([rel, stat.S_IMODE(info.st_mode), sha256(content).hexdigest()]).encode())
            folders.sort()
        symbolic = self._git(root, "symbolic-ref", "--short", "HEAD").decode().strip()
        base = self._git(root, "rev-parse", "HEAD").decode().strip()
        git_common = Path(self._git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip())
        if symbolic != workspace.branch or base != repo.base or git_common != repo.common:
            raise WorkspaceError("Worktree branch, base or repository changed")
        status = self._git(root, "-c", "status.renames=false", "status", "--porcelain=v1", "-z",
                           "--untracked-files=all", "--ignored")
        changed = []
        for entry in status.decode("utf-8").split("\0"):
            if not entry:
                continue
            name = fixture_path(entry[3:])
            if entry[:3] not in (" M ", " D ", "?? ") or name not in allowed_paths:
                raise WorkspaceError(f"Unexpected Git state or out-of-scope path: {name}")
            changed.append(name)
        actual = {file.path: (file.mode, file.blob_id) for file in materials}
        changed_by_bytes = {path for path in baseline.keys() | actual.keys()
                            if baseline.get(path) != actual.get(path)}
        if changed_by_bytes != set(changed) or not changed_by_bytes.issubset(allowed_paths):
            raise WorkspaceError("Candidate content and Git path evidence disagree")
        digest.update(status)
        digest.update(json.dumps([repo.token, repo.base, workspace.token]).encode())
        return WorkspaceEvidence(digest.hexdigest(), tuple(changed), validation_input, tuple(materials))
