"""Run a twenty-task backlog across accelerated usage windows."""

import argparse
import asyncio
from collections import Counter
from dataclasses import replace
import json
from pathlib import Path

from .dispatcher_demo import _settle_completed_turns, demo_tasks
from .quota_simulation import QuotaSimulationWorker, SimulatedQuotaAccount, SimulationClock, UsageWindow
from .serial_dispatcher import SerialDispatcher
from .simulated_worker import Scenario
from .task_ledger import Project, TaskLedger


class _RestartWhileWaiting(Exception):
    pass


async def run_demo(database: Path) -> dict[str, object]:
    with database.open("xb"):
        pass
    clock = SimulationClock()
    started_at = clock.now()
    account = SimulatedQuotaAccount(clock, (
        UsageWindow(4, (20, 45)), UsageWindow(6, (10, 90), hide_second_reset_once=True),
        UsageWindow(100, (20, 60)),
    ))
    ledger = TaskLedger(database, clock=clock.now)
    root = database.resolve().parent
    ledger.register_project(Project("catalog", root / "quota-catalog"))
    ledger.register_project(Project("reporting", root / "quota-reporting"))
    tasks = demo_tasks()
    expected_success = tuple(task.id for task in tasks if task.id not in {
        "A03", "A04", "B03", "B04", "B05", "B10",
    })
    tasks[-1] = replace(tasks[-1], dependencies=expected_success)
    ledger.submit(tasks)

    fixtures = {"A03": Scenario.INPUT, "A04": Scenario.FAILURE,
                "B03": Scenario.APPROVAL, "B10": Scenario.UNCERTAIN}

    async def drain(db: TaskLedger, worker: QuotaSimulationWorker, *, restart: bool) -> str:
        dispatcher = SerialDispatcher(db, worker)

        async def wait_until(when: float) -> None:
            if restart:
                account.note("dispatcher_stopped", wake=when)
                raise _RestartWhileWaiting
            account.note("wait", wake=when)
            await clock.wait_until(when)

        while True:
            reason = await dispatcher.run_scheduled(wait_until=wait_until)
            progressed = _settle_completed_turns(db)
            if reason != "idle" or not progressed:
                return reason

    first = QuotaSimulationWorker(account, fixtures)
    try:
        await drain(ledger, first, restart=True)
    except _RestartWhileWaiting:
        saved = ledger.capacity_schedule("simulated", account.identity)
    else:
        raise RuntimeError("The first capacity wait was not reached")
    finally:
        await first.close()

    reopened = TaskLedger(database, clock=clock.now)
    if saved is None or saved != reopened.capacity_schedule("simulated", account.identity):
        raise RuntimeError("Scheduled wake did not survive reopening")
    account.note("dispatcher_reopened", wake=saved.next_check_at)
    second = QuotaSimulationWorker(account, fixtures)
    try:
        stop = await drain(reopened, second, restart=False)
    finally:
        await second.close()

    statuses = Counter(task["status"] for task in reopened.tasks())
    attempts = reopened.attempts()
    executed = [event for event in account.timeline if event["event"] in ("start", "resume")]
    return {
        "submitted": len(tasks),
        "windows_used": sorted({event["window"] for event in executed}),
        "starts": sum(event["event"] == "start" for event in executed),
        "unique_tasks_started": len({event["task"] for event in executed}),
        "resumes": sum(event["event"] == "resume" for event in executed),
        "wake_survived_reopen": True,
        "status": dict(sorted(statuses.items())),
        "decisions": len(reopened.decisions()),
        "stop": stop,
        "slot_held": reopened.active_attempt() is not None,
        "turns_recorded": sum(attempt["turn_id"] is not None for attempt in attempts),
        "clock_started_at": started_at,
        "timeline": account.timeline,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True, help="new local SQLite file")
    parser.add_argument("--json", action="store_true", help="print the full timeline as JSON")
    args = parser.parse_args()
    if not args.database.is_absolute():
        parser.error("--database must be an absolute path")
    try:
        result = asyncio.run(run_demo(args.database))
    except FileExistsError:
        parser.error("database already exists; choose an unused path")
    if args.json:
        print(json.dumps(result, indent=2))
        return
    for event in result["timeline"]:
        elapsed = event["at"] - result["clock_started_at"]
        details = " ".join(
            f"{name}={value - result['clock_started_at']:.0f}s" if name == "wake"
            else f"{name}={value}"
            for name, value in event.items() if name in ("task", "window", "wake")
        )
        if event["event"] == "exhausted":
            resets = ", ".join(f"+{stamp - result['clock_started_at']:.0f}s" for stamp in event["resets"])
            details += f" quota resets {resets}"
        print(f"+{elapsed:3.0f}s {event['event']} {details}".rstrip())
    print(f"{result['submitted']} submitted, {result['starts']} unique starts, {result['resumes']} resumes")
    print(", ".join(f"{count} {state}" for state, count in result["status"].items()))


if __name__ == "__main__":
    main()
