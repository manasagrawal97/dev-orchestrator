"""Exact Git objects and create-only publication for the trusted fixture runner."""

from hashlib import sha1, sha256
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import TemporaryDirectory

from .task_worktrees import CandidateFile, FixtureRepository, FixtureWorktrees, WorkspaceError, _plain


ZERO = "0" * 40
MAIN = "refs/heads/main"
TASK_REF = re.compile(r"refs/heads/[A-Za-z0-9][A-Za-z0-9._/-]{0,119}/[0-9a-f]{32}\Z")
_HEAD_REF = re.compile(r"refs/heads/[A-Za-z0-9][A-Za-z0-9._/-]{0,159}\Z")
OID = re.compile(r"[0-9a-f]{40}\Z")

_RECEIVER = f"""#!/bin/sh
set -eu
IFS=' ' read -r old new ref || exit 1
if [ "$old" != "{ZERO}" ] || [ "$new" = "{ZERO}" ]; then
    echo "fixture create-only receiver rejected an existing ref update or deletion" >&2
    exit 1
fi
case "$ref" in refs/heads/devo-task/*) ;; *) exit 1 ;; esac
if IFS= read -r extra; then exit 1; fi
exit 0
""".encode("ascii")


def _object_id(kind: str, content: bytes) -> str:
    return sha1(f"{kind} {len(content)}\0".encode() + content).hexdigest()


class FixtureGit:
    def __init__(self, worktrees: FixtureWorktrees) -> None:
        self.worktrees = worktrees

    def _run(
        self, cwd: Path, *args: str, data: bytes | None = None,
        index: Path | None = None, allowed: tuple[int, ...] = (0,),
    ) -> subprocess.CompletedProcess[bytes]:
        self.worktrees._inside(cwd)
        env = self.worktrees.fixture_env()
        env.update(GIT_ALLOW_PROTOCOL="file", GIT_LITERAL_PATHSPECS="1")
        if index is not None:
            self.worktrees._inside(index.parent)
            env["GIT_INDEX_FILE"] = str(index)
        try:
            result = subprocess.run(
                [self.worktrees._git_executable, "-c", "core.autocrlf=false", *args],
                cwd=cwd, env=env, input=data, capture_output=True, timeout=12,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WorkspaceError("Trusted fixture Git operation did not finish") from exc
        if result.returncode not in allowed:
            raise WorkspaceError(result.stderr.decode("utf-8", errors="replace")[:600]
                                 or f"Trusted fixture Git exited {result.returncode}")
        return result

    @staticmethod
    def _oid(data: bytes) -> str:
        oid = data.decode("ascii").strip()
        if not OID.fullmatch(oid):
            raise WorkspaceError("Expected a full fixture Git object ID")
        return oid

    @staticmethod
    def receiver_hook(repo):
        return _RECEIVER.replace(b"refs/heads/devo-task/", f"refs/heads/{repo.development}/".encode("ascii"))

    def create_remote(self, repo: FixtureRepository) -> tuple[Path, str]:
        remote = repo.common.parent / "published.git"
        if os.path.lexists(remote):
            raise WorkspaceError("Fixture publication store already exists")
        self.worktrees._git(repo.common.parent, "clone", "--bare", "--no-local", str(repo.primary), str(remote))
        self.worktrees._git(remote, "config", "--remove-section", "remote.origin")
        for key in ("denyDeletes", "denyNonFastForwards", "fsckObjects"):
            self.worktrees._git(remote, "config", f"receive.{key}", "true")
        hook = self.worktrees._inside(remote / "hooks") / "pre-receive"
        with hook.open("xb") as target:
            target.write(self.receiver_hook(repo))
        hook.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
        (remote / "devo-fixture-owner").write_text(repo.token, encoding="ascii")
        config_hash = sha256(self.worktrees._inside(remote / "config").read_bytes()).hexdigest()
        self.remote(repo, config_hash)
        if self.ref(remote, f"refs/heads/{repo.integration}") != repo.base:
            raise WorkspaceError("Fixture receiver baseline differs from the enrolled project")
        return remote, config_hash

    def remote(self, repo: FixtureRepository, config_hash: str) -> Path:
        remote = self.worktrees._inside(repo.common.parent / "published.git")
        for folder in ("objects", "refs", "hooks"):
            start = self.worktrees._inside(remote / folder)
            for directory, folders, files in os.walk(start):
                for child in folders + files:
                    _plain(Path(directory) / child)
        if any(os.path.lexists(remote / name) for name in (
            "objects/info/alternates", "objects/info/http-alternates", "config.worktree",
        )):
            raise WorkspaceError("Unexpected receiver object store or configuration")
        for name in ("packed-refs", "HEAD"):
            path = remote / name
            if os.path.lexists(path):
                self.worktrees._inside(path)
        hooks = self.worktrees._inside(remote / "hooks")
        if (self.worktrees._inside(remote / "devo-fixture-owner").read_text(encoding="ascii") != repo.token
                or sha256(self.worktrees._inside(remote / "config").read_bytes()).hexdigest() != config_hash
                or self.worktrees._inside(hooks / "pre-receive").read_bytes() != self.receiver_hook(repo)
                or any(p.name != "pre-receive" and not p.name.endswith(".sample") for p in hooks.iterdir())):
            raise WorkspaceError("Receiver identity or create-only policy changed")
        return remote

    def ref(self, repo: Path, ref: str) -> str | None:
        if not _HEAD_REF.fullmatch(ref):
            raise WorkspaceError("Ref is outside the fixture publication namespace")
        result = self._run(repo, "show-ref", "--exists", ref, allowed=(0, 2))
        if result.returncode == 2:
            return None
        return self._oid(self._run(repo, "show-ref", "--verify", "--hash", ref).stdout)

    def tree(self, repo: FixtureRepository, files: tuple[CandidateFile, ...]) -> str:
        with TemporaryDirectory(prefix="trusted-index-", dir=self.worktrees.root) as temp:
            index = Path(temp) / "index"
            self._run(repo.common, "read-tree", "--empty", index=index)
            entries = []
            for file in files:
                oid = self._oid(self._run(repo.common, "hash-object", "-w", "--stdin", data=file.content).stdout)
                if oid != file.blob_id:
                    raise WorkspaceError("Git stored a blob other than the reviewed bytes")
                entries.append(f"{file.mode} {oid}\t{file.path}\0".encode())
            self._run(repo.common, "update-index", "-z", "--index-info", data=b"".join(entries), index=index)
            tree = self._oid(self._run(repo.common, "write-tree", index=index).stdout)
        expected = {file.path: (file.mode, file.blob_id) for file in files}
        if self.worktrees.tree_entries(repo.common, tree) != expected:
            raise WorkspaceError("Trusted tree differs from the validated candidate")
        return tree

    @staticmethod
    def commit_bytes(tree: str, base: str, intent: str, stamp: float) -> bytes:
        identity = f"Devo Trusted Fixture <fixture@example.invalid> {int(stamp)} +0000"
        return (f"tree {tree}\nparent {base}\nauthor {identity}\ncommitter {identity}\n\n"
                f"Publish reviewed fixture intent {intent}\n").encode()

    @staticmethod
    def commit_id(raw: bytes) -> str:
        return _object_id("commit", raw)

    def write_commit(self, repo: Path, oid: str, raw: bytes) -> str:
        exists = self._run(repo, "cat-file", "-t", oid, allowed=(0, 128))
        if exists.returncode == 0:
            self.verify_commit(repo, oid, raw)
            return "reused"
        stored = self._oid(self._run(repo, "hash-object", "-t", "commit", "-w", "--stdin", data=raw).stdout)
        if stored != oid:
            raise WorkspaceError("Git constructed an unexpected commit")
        self.verify_commit(repo, oid, raw)
        return "created"

    def verify_commit(self, repo: Path, oid: str, raw: bytes) -> None:
        if self.commit_id(raw) != oid or self._run(repo, "cat-file", "commit", oid).stdout != raw:
            raise WorkspaceError("Stored commit differs from the exact trusted tree and parent")

    @staticmethod
    def is_task_ref(repo, ref):
        return bool(TASK_REF.fullmatch(ref) and ref.rsplit("/", 1)[0] == f"refs/heads/{repo.development}")

    def push(self, repo: FixtureRepository, remote: Path, oid: str, ref: str) -> None:
        if not OID.fullmatch(oid) or not self.is_task_ref(repo, ref):
            raise WorkspaceError("Invalid trusted fixture publication binding")
        hooks = self.worktrees._inside(repo.common / "hooks")
        if any(not entry.name.endswith(".sample") for entry in hooks.iterdir()):
            raise WorkspaceError("Unexpected sender hooks")
        self._run(repo.common, "push", "--porcelain", "--no-follow-tags",
                  f"--force-with-lease={ref}:", "--", str(remote), f"{oid}:{ref}")

    def contains(self, repo: Path, ancestor: str, tip: str) -> bool:
        return self._run(repo, "merge-base", "--is-ancestor", ancestor, tip, allowed=(0, 1)).returncode == 0

    def fixture_merge(self, remote: Path, base: str, task: str, *, check_fixture_results=True) -> str:
        merged = self._run(remote, "merge-tree", "--write-tree", "--no-messages", base, task, allowed=(0, 1))
        if merged.returncode != 0:
            raise WorkspaceError("Published candidate conflicts with the current fixture baseline")
        tree = self._oid(merged.stdout)
        if not check_fixture_results:
            return tree
        for path, (_, blob) in self.worktrees.tree_entries(remote, tree).items():
            if path.startswith("result-") and path.endswith(".txt"):
                result = self._run(remote, "cat-file", "blob", blob).stdout
                if result not in (b"READY\n", b"READY\r\n"):
                    raise WorkspaceError("Combined fixture validation failed")
        return tree

    def advance_fixture_main(self, remote: Path, *, old: str, new: str, integration="main"):
        if not self.contains(remote, old, new):
            raise WorkspaceError("Trusted fixture integration must advance the existing base")
        ref = f"refs/heads/{integration}"
        head = self._run(remote, "symbolic-ref", "HEAD").stdout.decode("ascii").strip()
        if not _HEAD_REF.fullmatch(ref) or head != ref:
            raise WorkspaceError("Trusted integration requires the exact enrolled local branch")
        self._run(remote, "update-ref", ref, new, old)

    def fetch_base(self, repo: FixtureRepository, remote: Path, base: str) -> None:
        self._run(repo.common, "fetch", "--no-tags", "--no-write-fetch-head", "--", str(remote), base)
