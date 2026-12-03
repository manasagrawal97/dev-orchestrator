"""Run the twenty-task M2 demonstration against a new SQLite file."""

import argparse
import asyncio
from collections import Counter
import json
from pathlib import Path

from .serial_dispatcher import SerialDispatcher
from .simulated_worker import Scenario, SimulatedWorker
from .task_ledger import Project, TaskLedger, TaskSpec


_SCENARIOS = {
    "A03": Scenario.INPUT,
    "A04": Scenario.FAILURE,
    "A05": Scenario.UNCERTAIN,
    "B03": Scenario.APPROVAL,
}
_CATALOG = (
    ("Normalize catalog IDs", "Preserve identifiers with leading zeros."),
    ("Add catalog pagination", "Return stable ordering across pages."),
    ("Choose a default export format", "Record the product owner's format decision."),
    ("Update catalog cache rules", "Invalidate the entry after an item changes."),
    ("Refresh catalog search fields", "Keep indexed fields synchronized with item updates."),
    ("Document paginated reads", "Show a working example with a continuation token."),
    ("Reject duplicate labels", "Identify the conflicting name in the response."),
    ("Summarize item counts", "Return counts grouped by status."),
    ("Clarify search errors", "Distinguish an empty result from an invalid query."),
    ("Improve catalog fixtures", "Cover an item with several labels."),
)
_REPORTING = (
    ("Add a report filter", "Filter dates in UTC."),
    ("Normalize export filenames", "Use the same filename for the same report date."),
    ("Review export path permissions", "Use an explicitly approved export directory."),
    ("Report cache freshness", "Show freshness from the catalog cache timestamp."),
    ("Add the catalog format to exports", "Use the approved default export format."),
    ("Add report pagination guidance", "Describe pagination using the catalog contract."),
    ("Handle empty report sections", "Display a clear empty state."),
    ("Document scheduled report inputs", "Provide one valid input example."),
    ("Validate date ranges", "Reject an end date earlier than its start date."),
    ("Add report fixtures", "Include a report with more than one section."),
)
_DEPENDENCIES = {
    "A06": ("A02",),
    "B04": ("A04",),
    "B05": ("A03",),
    "B06": ("A06", "B01"),
}


def demo_tasks() -> list[TaskSpec]:
    tasks = []
    for prefix, project, descriptions in (("A", "catalog", _CATALOG), ("B", "reporting", _REPORTING)):
        for ordinal, (objective, criterion) in enumerate(descriptions, 1):
            key = f"{prefix}{ordinal:02}"
            tasks.append(TaskSpec(
                key, project, objective, (criterion,), priority=21 - ordinal,
                approval_ref=f"simulation:reviewed:{key}", dependencies=_DEPENDENCIES.get(key, ()),
            ))
    return tasks


def _settle_completed_turns(ledger: TaskLedger) -> bool:
    changed = False
    for task in ledger.tasks():
        attempt = task["attempt_id"]
        if task["status"] == "candidate":
            ledger.record_simulated_validation(attempt, passed=True, evidence_ref=f"fixture:validation:{attempt}")
        elif task["status"] != "validated":
            continue
        ledger.record_simulated_completion(attempt, evidence_ref=f"fixture:completion:{attempt}")
        changed = True
    return changed


async def _process(ledger: TaskLedger, worker: SimulatedWorker) -> str:
    _settle_completed_turns(ledger)
    dispatcher = SerialDispatcher(ledger, worker)
    while True:
        stop = await dispatcher.run_until_idle()
        progressed = _settle_completed_turns(ledger)
        if stop != "idle" or not progressed:
            return stop


async def run_demo(database: Path) -> dict[str, object]:
    # Exclusive create protects existing ledgers and makes the fixture reproducible.
    with database.open("xb"):
        pass
    ledger = TaskLedger(database)
    root = database.resolve().parent
    ledger.register_project(Project("catalog", root / "fixture-catalog"))
    ledger.register_project(Project("reporting", root / "fixture-reporting"))
    ledger.submit(demo_tasks())
    first = SimulatedWorker(_SCENARIOS)
    try:
        first_stop = await _process(ledger, first)
    finally:
        await first.close()
    receipt = first.stop_receipt
    if first_stop != "needs_reconciliation" or receipt is None:
        raise RuntimeError("Simulation did not reach the expected uncertain turn")

    reopened = TaskLedger(database)
    retained_lease = reopened.active_attempt() == receipt.attempt_id
    if not retained_lease:
        raise RuntimeError("Held attempt did not survive reopening")
    reopened.confirm_stopped(receipt.attempt_id, evidence_ref=receipt.reference)
    second = SimulatedWorker(_SCENARIOS)
    try:
        second_stop = await _process(reopened, second)
    finally:
        await second.close()
    tasks = reopened.tasks()
    starts = [label for label, _ in [*first.started, *second.started]]
    return {
        "submitted": len(tasks),
        "projects": sorted({task["project_id"] for task in tasks}),
        "started": len(starts),
        "unique_starts": len(set(starts)),
        "status": dict(sorted(Counter(task["status"] for task in tasks).items())),
        "decisions": len(reopened.decisions()),
        "stop_before_reopen": first_stop,
        "lease_survived_reopen": retained_lease,
        "stop_after_reopen": second_stop,
        "slot_held_at_end": reopened.active_attempt() is not None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True, help="new local SQLite file")
    args = parser.parse_args()
    if not args.database.is_absolute():
        parser.error("--database must be an absolute path")
    try:
        summary = asyncio.run(run_demo(args.database))
    except FileExistsError:
        parser.error("database already exists; choose an unused path")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
