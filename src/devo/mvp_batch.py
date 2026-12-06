"""Exact first unattended batch. Enrollment provisions an isolated Git fixture only."""
import argparse
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path

PROJECT = "devo-personal-tasks"
MAX_TURNS = 26
ORDER_TASK = f"{PROJECT}/M13"
ORDER_CHOICES = {"Due date first": "due", "Priority first": "priority"}
VALIDATOR = Path(__file__).with_name("_mvp_validator.py")
FILES = {
    "README.md": "# Personal Task List\n",
}

# A task owns one file. Files referenced by its contract arrive through the
# existing reviewed integration and dependent baseline approval.
_PLAN = (
    ("Task model", "taskapp/models.py", (), (
        "Implement Task(id, title, category='inbox', priority='normal', due=None, done=False) as a dataclass.",
        "Provide to_record() and Task.from_record(record) for a lossless JSON-compatible round trip.",
        "Reject invalid IDs, titles and field types. Due dates are ISO date strings or None.",
    )),
    ("Category normalization", "taskapp/categories.py", (), (
        "Implement normalize_category(text). Lowercase and join trimmed words with hyphens.",
        "Blank input maps to inbox. Require text, and accept only ASCII letters, digits, spaces and hyphens.",
    )),
    ("Priority vocabulary and ranking", "taskapp/priorities.py", (), (
        "Implement normalize_priority(text) and priority_rank(text). Support low, normal and high, case-insensitively.",
        "Use ranks 0, 1 and 2 respectively. Reject unknown values.",
    )),
    ("Due-date input", "taskapp/due.py", (), (
        "Implement parse_due(text) returning YYYY-MM-DD or None for blank or None.",
        "Reject malformed or impossible calendar dates. Do not consult the current date.",
    )),
    ("Storage protocol and domain errors", "taskapp/storage.py", (1,), (
        "Provide Store as a typing.Protocol exposing all(), get(task_id), and put(task).",
        "Define StorageError and MissingTask(StorageError). MissingTask must retain the missing ID in its message.",
    )),
    ("In-memory storage", "taskapp/memory.py", (1, 5), (
        "Implement MemoryStore with the Store interface. Put inserts or replaces by task ID.",
        "All returns a fresh list of tasks in insertion order. Get raises MissingTask on an absent ID.",
    )),
    ("Atomic JSON persistence", "taskapp/json_store.py", (1, 5), (
        "Implement JsonStore(path) with the Store interface. A missing file starts empty and saved records round-trip.",
        "Use UTF-8 and atomic same-directory replacement. Leave malformed storage intact and raise StorageError.",
        "Get raises MissingTask on an absent ID. Do not silently discard unreadable records.",
    )),
    ("Task creation", "taskapp/create.py", (1, 2, 3, 4, 5), (
        "Implement create_task(store, title, *, category='inbox', priority='normal', due=None).",
        "Trim the title, reject blank or over-120-character titles, normalize inputs, assign a UUID4 hex ID and store the task.",
    )),
    ("Task editing", "taskapp/edit.py", (1, 2, 3, 4, 5), (
        "Implement edit_task(store, task_id, **changes) with title, category, priority and due as optional changes.",
        "Keep fields omitted by the caller, allow clearing due with None, and reject other fields or invalid values.",
        "Preserve ID and completion state, return the updated stored Task, and propagate MissingTask.",
    )),
    ("Complete and reopen", "taskapp/completion.py", (1, 5), (
        "Implement set_done(store, task_id, *, done=True). Validate that done is a bool and preserve every other field.",
        "Repeated completion is idempotent. Support reopening with done=False and propagate MissingTask.",
    )),
    ("Case-insensitive search", "taskapp/search.py", (1,), (
        "Implement search_tasks(tasks, query) matching all whitespace-separated terms across title and category.",
        "Return a new list in input order, with blank input matching every task. Do not mutate the input.",
    )),
    ("Category, priority and status filtering", "taskapp/filters.py", (1, 2, 3), (
        "Implement filter_tasks(tasks, *, category=None, priority=None, status='all').",
        "Combine filters, normalize supplied values, preserve input order, and support all, open and done.",
        "Reject an unknown status.",
    )),
    ("Default list order", "taskapp/ordering.py", (1, 3, 4), (
        "Before editing, send one native human-input request with the options Due date first and Priority first.",
        "Implement order_tasks(tasks) according to that answer. Keep open tasks before completed tasks.",
        "Use the other ordering field as the secondary key, put missing due dates last within a priority, and use ID as the final tie-breaker.",
    )),
    ("Status and overdue report", "taskapp/report.py", (1, 4), (
        "Implement summarize(tasks, *, today) using the supplied YYYY-MM-DD date.",
        "Return a dict with total, open, done, overdue and by_category counts; overdue includes open tasks due before today.",
        "Reject a malformed today and never use the wall clock inside summarize.",
    )),
    ("CSV export", "taskapp/export.py", (1,), (
        "Implement to_csv(tasks) returning CSV text with id,title,category,priority,due,done as the header.",
        "Use proper CSV quoting, preserve input order, represent missing due dates as blank and done as true or false.",
    )),
    ("Command-line arguments", "taskapp/arguments.py", (), (
        "Implement parse_args(argv) using argparse. Support --file PATH defaulting to tasks.json.",
        "Support add TITLE [--category/--priority/--due], edit ID with optional --title/--category/--priority/--due, and done/reopen ID.",
        "Support list [--status/--category/--priority/--search], report --today DATE, and export. Expose the subcommand as command.",
    )),
    ("Wire the CLI services", "taskapp/cli.py", (7, 8, 9, 10, 11, 12, 13, 14, 15, 16), (
        "Implement main(argv=None) returning 0 on success and 2 with a concise stderr message on invalid input or missing tasks.",
        "Use JsonStore and the approved services. For add/edit/done/reopen print the task ID; for list print one ID and title per line.",
        "For report emit JSON from summarize and for export write the CSV to stdout. A blank edit due flag clears the due date.",
    )),
    ("Application regressions", "tests/test_taskapp.py", (17,), (
        "Add at least four stdlib unittest tests covering persistence across instances, invalid input, filtering or search, and report or CSV.",
        "Use independent temporary files and deterministic inputs. The test module must pass unittest discovery.",
    )),
    ("Operator guide", "README.md", (17,), (
        "Document the personal task application's Python requirements, CLI help, --file storage behavior and sample commands.",
        "Show add, edit, list/search, done, reopen, report and export with valid syntax.",
        "Explain local JSON backup, including how to select a disposable file for examples.",
    )),
    ("Executable entry point and full application acceptance", "taskapp_cli.py", (18, 19), (
        "Add the Python module entry point so python -m taskapp_cli delegates to cli.main and propagates its exit code.",
        "Pass a real CLI journey covering add, edit, search, filtering, completion, reopening, report, export, persistence and input errors.",
        "Run the integrated unit tests without adding other files.",
    )),
)


def task_id(index: int) -> str:
    return f"M{index:02d}"


def task_spec(identifier: str) -> dict | None:
    for index, (objective, path, deps, criteria) in enumerate(_PLAN, 1):
        local_id = task_id(index)
        if identifier == f"{PROJECT}/{local_id}":
            return {
                "id": local_id, "objective": objective,
                "criteria": [*criteria,
                             f"Change only {path}. Keep generated artifacts out of Git and let Devo validate and publish."],
                "dependencies": [task_id(dep) for dep in deps],
                "paths": [path], "validation": "mvp-" + local_id.lower(),
                "priority": 50 if local_id == "M13" else len(_PLAN) - index, "fixture": "native",
            }
    return None


def plan(repository: str, base: str) -> dict:
    return {
        "project": PROJECT, "repository": repository, "base": base,
        "correction_retries": 1, "max_turns": MAX_TURNS,
        "validation": "fixed MXC task-app harness", "validator_sha256": sha256(VALIDATOR.read_bytes()).hexdigest(),
        "delivery": "local enrolled receiver, create-only refs/heads/devo-task/<workspace-token>",
        "integration_ref": "refs/heads/main on the disposable receiver",
        "tasks": [task_spec(f"{PROJECT}/{task_id(index)}") for index in range(1, len(_PLAN) + 1)],
    }


def fingerprint(value: dict) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def prepare(data: Path) -> dict:
    """Create an explicit, paused fixture. There is no worker or task approval."""
    from .codex_pilot import PILOT_GROUP
    from .task_delivery import ManagedTaskDelivery
    from .task_ledger import TaskLedger

    data = data.resolve()
    if data.exists():
        raise ValueError("Choose a fresh disposable MVP data directory")
    data.mkdir(parents=True)
    ledger = TaskLedger(data / "pilot.sqlite3", fixture_root=data)
    primary = ledger.managed.register_project(PROJECT, FILES, group=PILOT_GROUP)
    delivery = ManagedTaskDelivery(ledger)
    remote = delivery.provision_fixture_remote(PROJECT)
    with closing(ledger._connect()) as db:
        repository, _ = delivery._target(db, PROJECT)
    scope = plan(repository.token, repository.base)
    return scope | {"fingerprint": fingerprint(scope), "workspace": str(primary), "receiver": str(remote)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    arguments = parser.parse_args()
    print(json.dumps(prepare(arguments.data), indent=2))


if __name__ == "__main__":
    main()
