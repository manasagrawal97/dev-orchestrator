"""Trusted acceptance checks executed inside the MXC validator, never on the host."""
import argparse
import contextlib
import csv
from dataclasses import is_dataclass
import importlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import unittest


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def raises(types, action):
    try:
        action()
    except types:
        return
    raise AssertionError("Expected an input or domain error")


def module(name):
    return importlib.import_module("taskapp." + name)


def task(identifier="sample", title="Work item", **fields):
    return module("models").Task(identifier, title, **fields)


class FixtureStore:
    """Minimal trusted store for exercising individual service modules."""
    def __init__(self, *tasks):
        self.tasks = {item.id: item for item in tasks}

    def all(self):
        return list(self.tasks.values())

    def put(self, item):
        self.tasks[item.id] = item

    def get(self, identifier):
        if identifier not in self.tasks:
            raise module("storage").MissingTask(identifier)
        return self.tasks[identifier]


def models(_):
    value = task()
    check(is_dataclass(value), "Use a dataclass")
    expected = {"id": "sample", "title": "Work item", "category": "inbox", "priority": "normal", "due": None, "done": False}
    check(value.to_record() == expected and type(value).from_record(expected) == value, "Task round trip")
    for fields in (("", "Title"), ("id", ""), (9, "Title")):
        raises((ValueError, TypeError), lambda: task(*fields))
    raises((ValueError, TypeError), lambda: task(done="yes"))


def categories(_):
    normalize = module("categories").normalize_category
    check(normalize(" Work  Item-2 ") == "work-item-2" and normalize(" ") == "inbox", "Category normalization")
    raises((ValueError, TypeError), lambda: normalize("work/other"))
    raises((ValueError, TypeError), lambda: normalize(None))


def priorities(_):
    api = module("priorities")
    check(api.normalize_priority(" High ") == "high", "Case-insensitive priority")
    check([api.priority_rank(value) for value in ("low", "normal", "high")] == [0, 1, 2], "Priority ranks")
    raises((ValueError, TypeError), lambda: api.normalize_priority("urgent"))


def due(_):
    parse = module("due").parse_due
    check(parse(" 2028-02-29 ") == "2028-02-29" and parse("") is None and parse(None) is None, "Date parsing")
    for value in ("2026-02-29", "2026-2-09", "tomorrow", "20260102"):
        raises((ValueError, TypeError), lambda: parse(value))


def storage(_):
    api = module("storage")
    check(all(callable(getattr(api.Store, name)) for name in ("get", "put", "all")), "Store methods")
    check(getattr(api.Store, "_is_protocol", False), "Store is a protocol")
    missing = api.MissingTask("unknown")
    check(isinstance(missing, api.StorageError) and "unknown" in str(missing), "Missing ID error")


def memory(_):
    store = module("memory").MemoryStore()
    one, two = task("one"), task("two")
    check(store.all() == [], "Start empty")
    store.put(one)
    store.put(two)
    changed = task("one", "Edited")
    store.put(changed)
    copy = store.all()
    check(copy == [changed, two] and store.get("one") == changed, "Replace without reordering")
    copy.clear()
    check(store.all() == [changed, two], "All returns a separate list")
    raises(module("storage").MissingTask, lambda: store.get("absent"))


def json_store(data):
    path = data / "persistence.json"
    store = module("json_store").JsonStore
    check(store(path).all() == [], "Missing file starts empty")
    original = task(title="Review café")
    store(path).put(original)
    check(store(path).get(original.id) == original and "Review" in path.read_text(encoding="utf-8"), "Persist across instances")
    raises(module("storage").MissingTask, lambda: store(path).get("absent"))
    path.write_bytes(b"{malformed")
    raises(module("storage").StorageError, lambda: store(path).put(original))
    check(path.read_bytes() == b"{malformed", "Preserve a malformed file")


def create(_):
    store = FixtureStore()
    create_task = module("create").create_task
    value = create_task(store, "  Write report ", category=" Home  Office ", priority="HIGH", due="2028-02-29")
    check(bool(re.fullmatch(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}", value.id)), "Use a UUID4 hex ID")
    check((value.title, value.category, value.priority, value.due, value.done) ==
          ("Write report", "home-office", "high", "2028-02-29", False), "Normalize creation fields")
    check(store.get(value.id) == value, "Store the task")
    for title in (" ", "a" * 121):
        raises((ValueError, TypeError), lambda: create_task(store, title))


def edit(_):
    initial = task(due="2028-02-29", done=True)
    store = FixtureStore(initial)
    update = module("edit").edit_task
    edited = update(store, initial.id, title=" Edited ", due=None, priority="LOW")
    check(edited == task(title="Edited", priority="low", done=True), "Set supplied fields and retain the rest")
    check(store.get(initial.id) == edited, "Persist the edit")
    raises((ValueError, TypeError), lambda: update(store, initial.id, done=False))
    raises(module("storage").MissingTask, lambda: update(store, "absent", title="New"))


def completion(_):
    original = task(priority="high", due="2028-02-29")
    store = FixtureStore(original)
    set_done = module("completion").set_done
    finished = task(priority="high", due="2028-02-29", done=True)
    check(set_done(store, original.id) == finished and set_done(store, original.id) == finished, "Idempotent complete")
    check(set_done(store, original.id, done=False) == original and store.get(original.id) == original, "Reopen")
    raises((ValueError, TypeError), lambda: set_done(store, original.id, done=1))


def search(_):
    find = module("search").search_tasks
    values = [task("yes", "Prepare report", category="home-office"), task("no", "Other report", category="work")]
    check(find(values, " REPORT Home ") == [values[0]], "Match all terms across title and category")
    check(find(values, " ") == values and find(values, "") is not values, "Return a new list for blank input")


def filters(_):
    select = module("filters").filter_tasks
    first = task("first", category="home-office", priority="high")
    second = task("second", category="home-office", priority="high", done=True)
    third = task("third", category="home-office", priority="low")
    values = [first, second, third]
    check(select(values, category="HOME Office", priority="HIGH", status="open") == [first], "Combine all filters")
    check(select(values, status="done") == [second] and select(values) == values, "Status filters")
    raises((ValueError, TypeError), lambda: select(values, status="waiting"))


def ordering(_):
    order = module("ordering").order_tasks
    early = task("early", due="2028-01-01", priority="low")
    important = task("important", due="2028-03-03", priority="high")
    missing = task("missing", priority="low")
    done = task("done", due="2028-01-01", priority="high", done=True)
    tied = task("a-tie", due="2028-01-01", priority="low")
    expected = {
        "due": ["a-tie", "early", "important", "missing", "done"],
        "priority": ["important", "a-tie", "early", "missing", "done"],
    }
    check(args.order_choice in expected, "The native design decision must be available")
    check([item.id for item in order([done, missing, early, important, tied])] == expected[args.order_choice],
          "Honor the operator's exact sort choice and stable ties")


def report(_):
    summarize = module("report").summarize
    values = [task("today", due="2028-02-29"), task("overdue", due="2028-02-28", category="work"),
              task("done", due="2027-12-31", done=True)]
    check(summarize(values, today="2028-02-29") ==
          {"total": 3, "open": 2, "done": 1, "overdue": 1, "by_category": {"inbox": 2, "work": 1}}, "Use supplied date and group")
    raises((ValueError, TypeError), lambda: summarize(values, today="yesterday"))


def export(_):
    dump = module("export").to_csv
    rows = list(csv.DictReader(io.StringIO(dump([task(title='Check, "quote"'), task("done", done=True)]))))
    check(rows == [
        {"id": "sample", "title": 'Check, "quote"', "category": "inbox", "priority": "normal", "due": "", "done": "false"},
        {"id": "done", "title": "Work item", "category": "inbox", "priority": "normal", "due": "", "done": "true"},
    ], "CSV schema, quoting and order")


def arguments(_):
    parse = module("arguments").parse_args
    calls = (("add", "Title", "--category", "Test"), ("edit", "id", "--title", "New"),
             ("done", "id"), ("reopen", "id"), ("list", "--search", "part", "--status", "open"),
             ("report", "--today", "2028-02-29"), ("export",))
    for args in calls:
        flags = parse(["--file", "fixture.json", *args])
        check(flags.command == args[0] and str(flags.file) == "fixture.json", "Parse " + args[0])
    check(str(parse(["list"]).file) == "tasks.json", "Default storage file")


def call_main(argv):
    output, error = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
        status = module("cli").main(argv)
    return status, output.getvalue(), error.getvalue()


def cli(data):
    application_journey(lambda argv: call_main(argv), data / "cli-service.json")


def application_journey(call, path):
    def invoke(*args):
        return call(["--file", str(path), *args])

    status, stdout, error = invoke("add", "Plan launch", "--category", "Work", "--priority", "high", "--due", "2028-02-28")
    identifier = stdout.strip()
    check(status == 0 and re.fullmatch(r"[0-9a-f]{32}", identifier) and not error, "CLI add")
    status, stdout, _ = invoke("edit", identifier, "--title", "Plan pilot launch")
    check(status == 0 and stdout.strip() == identifier, "CLI edit")
    status, stdout, _ = invoke("list", "--search", "pilot", "--category", "work", "--priority", "high", "--status", "open")
    check(status == 0 and identifier in stdout and "Plan pilot launch" in stdout, "CLI list")
    check(invoke("done", identifier)[0] == 0 and identifier not in invoke("list", "--status", "open")[1], "CLI complete")
    check(invoke("reopen", identifier)[0] == 0 and identifier in invoke("list", "--status", "open")[1], "CLI reopen")
    status, stdout, _ = invoke("report", "--today", "2028-02-29")
    check(status == 0 and json.loads(stdout)["overdue"] == 1, "CLI report")
    status, stdout, _ = invoke("export")
    check(status == 0 and list(csv.DictReader(io.StringIO(stdout)))[0]["id"] == identifier, "CLI export")
    status, stdout, error = invoke("add", " ")
    check(status == 2 and not stdout and 0 < len(error.strip()) <= 400, "CLI invalid input")
    check(path.is_file(), "Persist to the selected file")


def tests(_):
    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"), pattern="test_taskapp.py")
    check(suite.countTestCases() >= 4, "At least four application regression tests")
    check(unittest.TextTestRunner(stream=sys.stderr).run(suite).wasSuccessful(), "Application test suite")


def guide(_):
    readme = (ROOT / "README.md").read_text(encoding="utf-8").lower()
    for text in ("python", "taskapp", "--file", "json", "backup", "add", "edit", "list", "search", "done", "reopen", "report", "export"):
        check(text in readme, "Missing operator guide topic " + text)


def entry_point(data):
    def command(argv):
        # The parent is isolated too. The child imports the sealed package via an explicit path.
        run = subprocess.run([sys.executable, "-I", "-B", "-c",
                              "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); runpy.run_module('taskapp_cli', run_name='__main__')",
                              str(ROOT), *argv], cwd=ROOT, capture_output=True, text=True, timeout=3)
        return run.returncode, run.stdout, run.stderr

    application_journey(command, data / "integrated.json")
    tests(data)


CHECKS = (models, categories, priorities, due, storage, memory, json_store, create, edit, completion,
          search, filters, ordering, report, export, arguments, cli, tests, guide, entry_point)
parser = argparse.ArgumentParser()
parser.add_argument("task", choices=[f"M{index:02d}" for index in range(1, len(CHECKS) + 1)])
parser.add_argument("root", type=Path)
parser.add_argument("scratch", type=Path)
parser.add_argument("--order-choice", choices=["due", "priority"])
args = parser.parse_args()
ROOT = args.root.resolve()
sys.path.insert(0, str(ROOT))
CHECKS[int(args.task[1:]) - 1](args.scratch)
print("PASS " + args.task)
