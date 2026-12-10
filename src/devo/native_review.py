"""A scheduled, content-bound review turn on the existing native worker."""

from contextlib import closing
import json
from pathlib import Path

from .git_delivery import _is_forbidden_path, secret_signal_types
from .mvp_batch import fingerprint
from .native_enrollment import RELEASE_REVIEW, batch_authority
from .task_worktrees import WorkspaceError

REVIEW_PROFILE = "devo-mxc-review"
REVIEW_PROBES = frozenset({"review_input_read", "review_write_denied", "review_candidate_denied",
                          "review_credentials_denied", "review_command_network_denied",
                          "review_publication_denied"})
MAX_DOCKET = 64 * 1024
SAFE_ITEMS = frozenset({"userMessage", "agentMessage", "reasoning", "plan"})


def persisted_text(turn):
    items = turn.get("items")
    if turn.get("itemsView") != "full" or not isinstance(items, list) or not 1 <= len(items) <= 256:
        return None
    output = []
    for item in items:
        if not isinstance(item, dict) or item.get("type") not in SAFE_ITEMS:
            return None
        if item["type"] == "agentMessage" and item.get("phase") != "commentary":
            output.append(item.get("text"))
    if len(output) == 1 and isinstance(output[0], str) and len(output[0]) <= 9000:
        return output[0]
    return None
REVIEW_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["candidate", "baseline", "docket", "verdict", "findings"],
    "properties": {
        "candidate": {"type": "string"}, "baseline": {"type": "string"}, "docket": {"type": "string"},
        "verdict": {"type": "string", "enum": ["accept", "reject"]},
        "findings": {"type": "array", "items": {"type": "string"}},
    },
}


def job(db, task_id):
    return db.execute("SELECT * FROM native_reviews WHERE task_id=?", (task_id,)).fetchone()


def for_claim(ledger, claim):
    with closing(ledger._connect()) as db:
        return job(db, claim.task_id)


def workspace(ledger, db, review):
    token, = db.execute("""SELECT f.token FROM native_reviews r JOIN tasks t ON t.id=r.task_id
                        JOIN fixture_projects f ON f.project_id=t.project_id WHERE r.task_id=?""",
                        (review["task_id"],)).fetchone()
    path = ledger.managed.worktrees._inside(ledger.managed.worktrees.root / token / "review")
    if any(path.iterdir()):
        raise WorkspaceError("The isolated review workspace is no longer empty")
    return path


def seal(ledger, db, review):
    candidate = ledger.managed._candidate(db, review["producer_attempt"])
    material = ledger.managed._evidence(ledger.managed._binding(db, candidate["task_id"]))
    docket = json.loads(review["docket"])
    batch, policy = batch_authority(ledger, db, candidate["task_id"])
    if (policy.get("reviewer") != RELEASE_REVIEW or review["fingerprint"] != fingerprint(docket)
            or material.digest != docket["candidate"] or candidate["candidate_base"] != docket["baseline"]
            or candidate["session_id"] != docket["producer_session"] or candidate["turn_id"] != docket["producer_turn"]
            or batch["fingerprint"] != docket["batch"]):
        raise WorkspaceError("The independent review docket no longer matches its candidate and producing turn")
    return docket, candidate


def queue(ledger, attempt):
    with ledger._write() as db:
        if db.execute("SELECT 1 FROM native_reviews WHERE producer_attempt=?", (attempt,)).fetchone():
            return
        candidate = ledger.managed._candidate(db, attempt)
        work = ledger.managed._binding(db, candidate["task_id"])
        evidence = ledger.managed._evidence(work)
        batch, scope = batch_authority(ledger, db, candidate["task_id"])
        validated = db.execute("""SELECT 1 FROM task_validations WHERE attempt_id=? AND digest=?
                                AND status='passed' AND exit_code=0""", (attempt, evidence.digest)).fetchone()
        if not validated or evidence.digest != candidate["candidate_fingerprint"] or scope.get("reviewer") != RELEASE_REVIEW:
            raise ValueError("Native review requires the exact passing candidate")
        # The model examines data supplied by the trusted runner. Its cwd contains
        # no checkout, and the permission profile cannot reach the source or candidate.
        files = []
        for file in evidence.files:
            if (_is_forbidden_path(file.path) or b"\0" in file.content
                    or len(file.content) > MAX_DOCKET or secret_signal_types(file.content)):
                raise WorkspaceError("Candidate content is outside the bounded review input policy")
            files.append({"path": file.path, "mode": file.mode, "content": file.content.decode("utf-8")})
        repo = ledger.managed._repository(work)
        entries = ledger.managed.worktrees.tree_entries(repo.common, work["base"])
        before = [{
            "path": path, "mode": entries[path][0],
            "content": ledger.managed.worktrees._git(repo.common, "cat-file", "blob", entries[path][1]).decode("utf-8"),
        } for path in evidence.changed if path in entries]
        if any(secret_signal_types(item["content"].encode()) for item in before):
            raise WorkspaceError("Baseline changes contain a secret signal")
        docket = {"candidate": evidence.digest, "baseline": work["base"], "batch": batch["fingerprint"],
                  "producer_session": candidate["session_id"], "producer_turn": candidate["turn_id"],
                  "objective": batch["objective"], "criteria": json.loads(batch["criteria"]), "prior": before,
                  "changed": list(evidence.changed), "allowed": json.loads(work["paths"]), "files": files}
        encoded = json.dumps(docket, ensure_ascii=True)
        if len(encoded.encode()) > MAX_DOCKET:
            raise WorkspaceError("The exact review docket exceeds the bounded input size")
        task = f"{batch['project_id']}/.review/{attempt}"
        now = ledger.now()
        db.execute("""INSERT INTO tasks(id,project_id,objective,criteria,priority,approval_ref,status,created_at,updated_at)
                      VALUES (?,?,?,?,? ,?,'pending',?,?)""",
                   (task, batch["project_id"], f"Independent review of {candidate['task_id']}", '["Exact structured verdict"]',
                    1000, batch["approval"], now, now))
        db.execute("INSERT INTO native_reviews(task_id,producer_attempt,docket,fingerprint) VALUES (?,?,?,?)",
                   (task, attempt, encoded, fingerprint(docket)))
        ledger._history(db, candidate["task_id"], attempt, "native_review_queued",
                        {"docket": fingerprint(docket), "review_task": task})


def parse(text, digest, docket):
    try:
        result = json.loads(text)
    except (TypeError, ValueError):
        return None
    if (not isinstance(result, dict) or set(result) != set(REVIEW_SCHEMA["required"])
            or result["candidate"] != docket["candidate"] or result["baseline"] != docket["baseline"]
            or result["docket"] != digest or result["verdict"] not in ("accept", "reject")
            or not isinstance(result["findings"], list) or not 1 <= len(result["findings"]) <= 12
            or any(not isinstance(item, str) or not item.strip() or len(item) > 600 for item in result["findings"])):
        return None
    return result


def finish(ledger, db, attempt, review, text):
    docket, candidate = seal(ledger, db, review)
    result = parse(text, review["fingerprint"], docket)
    native = ledger._native_session(db, attempt["session_id"])
    producer = ledger._native_session(db, candidate["session_id"])
    if (native is None or producer is None or native.thread_id == producer.thread_id
            or not attempt["turn_id"]):
        result = None
    verdict = result["verdict"] if result else "invalid"
    findings = result["findings"] if result else ["Review response, session separation or containment did not verify."]
    changed = db.execute("""UPDATE native_reviews SET verdict=?,findings=?,review_attempt=?
                           WHERE task_id=? AND verdict IS NULL""",
                         (verdict, json.dumps(findings), attempt["id"], review["task_id"]))
    if changed.rowcount != 1:
        raise WorkspaceError("The review already has a different authoritative receipt")
    ledger._history(db, candidate["task_id"], candidate["id"], "native_semantic_review",
                    {"verdict": verdict, "docket": review["fingerprint"], "thread": native.thread_id if native else None,
                     "turn": attempt["turn_id"], "review_attempt": attempt["id"], "findings": findings})
    return ("completed", None) if verdict == "accept" else ("blocked", "independent_review_" + verdict)
