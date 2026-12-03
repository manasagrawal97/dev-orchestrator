"""Demonstrate disposable worktrees, scoped decisions and formal fixture validation."""

import argparse
import asyncio
from hashlib import sha256
import json
from pathlib import Path

from .managed_tasks import VALIDATION_ID
from .quota_simulation import QuotaSimulationWorker, SimulatedQuotaAccount, SimulationClock, UsageWindow
from .serial_dispatcher import SerialDispatcher
from .simulated_worker import Scenario
from .task_ledger import TaskLedger, TaskSpec
from .worker import NativeSession, TaskRequest


class WorkspaceSimulationWorker(QuotaSimulationWorker):
    """Writes the fixture result only within its assigned worktree."""

    def __init__(self, account, worktrees):
        super().__init__(account, {"A01": Scenario.INPUT})
        self.worktrees = worktrees
        self.continued = set()

    async def resume(self, task: TaskRequest, session: NativeSession, *, record_session):
        path = self.worktrees.fixture_file(task.workspace, "result.txt")
        if "Scoped operator answers\nUse READY" not in task.instructions or path.read_text(encoding="utf-8") != "partial":
            raise RuntimeError("The fixture answer and original unfinished file are required")
        self.continued.add(session)
        return await super().resume(task, session, record_session=record_session)

    def _script(self, turn, scenario):
        assigned = self.account.sessions[turn.session].workspace
        scenario = Scenario.SUCCESS if turn.session in self.continued else scenario
        task_id = self.started[-1][0]
        text = "partial" if scenario is Scenario.INPUT else "BAD" if task_id == "A03" else "READY"
        path = self.worktrees.fixture_file(assigned, "result.txt")
        path.write_text(text, encoding="utf-8")
        super()._script(turn, scenario)


def answer_for(ledger: TaskLedger, decision: dict, response: str, *, reject: bool = False) -> None:
    ledger.managed.respond(
        task_id=decision["task_id"], attempt_id=decision["attempt_id"], request_id=decision["request_id"],
        session=NativeSession(decision["provider"], decision["thread_id"], decision["session"]),
        workspace_token=decision["workspace_token"], authority="fixture operator", response=response, reject=reject,
    )


async def run_demo(root: Path) -> dict:
    root.mkdir(exist_ok=False)
    clock = SimulationClock()
    ledger = TaskLedger(root / "ledger.sqlite3", clock=clock.now, fixture_root=root)
    primary = ledger.managed.register_project("fixture", {"result.txt": "baseline", "notes.txt": "preserve"})
    baseline = {
        str(path.relative_to(primary)): sha256(path.read_bytes()).hexdigest()
        for path in primary.rglob("*") if path.is_file()
    }
    tasks = [
        TaskSpec("A01", "fixture", "Choose result text", ("Preserve partial work.",), priority=10,
                 approval_ref="fixture:approval:A01", allowed_paths=("result.txt",), validation_id=VALIDATION_ID),
        TaskSpec("A02", "fixture", "Prepare independent result", ("Result says READY.",), priority=8,
                 approval_ref="fixture:approval:A02", allowed_paths=("result.txt",), validation_id=VALIDATION_ID),
        TaskSpec("A03", "fixture", "Exercise a failed candidate", ("Result says READY.",), priority=7,
                 approval_ref="fixture:approval:A03", allowed_paths=("result.txt",), validation_id=VALIDATION_ID),
        TaskSpec("A04", "fixture", "Wait for integrated predecessor", ("Use reviewed baseline.",),
                 approval_ref="fixture:approval:A04", dependencies=("A02",),
                 allowed_paths=("result.txt",), validation_id=VALIDATION_ID),
    ]
    ledger.submit(tasks)
    account = SimulatedQuotaAccount(clock, (UsageWindow(20, (10, 20)),))
    worker = WorkspaceSimulationWorker(account, ledger.managed.worktrees)
    try:
        first = await SerialDispatcher(ledger, worker, operation_timeout=30, lease_seconds=120).run_scheduled(
            wait_until=clock.wait_until,
        )
        states_before_answer = {task["id"]: task["status"] for task in ledger.tasks()}
        decision, = [row for row in ledger.managed.inbox() if row["category"] == "requirement"]
        parked_path = Path(decision["workspace"])
        partial = (parked_path / "result.txt").read_text(encoding="utf-8")
    finally:
        await worker.close()
    ledger = TaskLedger(ledger.database, clock=clock.now, fixture_root=root)
    answer_for(ledger, decision, "Use READY")
    second = WorkspaceSimulationWorker(account, ledger.managed.worktrees)
    try:
        stop = await SerialDispatcher(ledger, second, operation_timeout=30, lease_seconds=120).run_scheduled(
            wait_until=clock.wait_until,
        )
    finally:
        await second.close()
    statuses = {row["task_id"]: ledger.managed.validate(row["id"], VALIDATION_ID)
                for row in ledger.attempts() if row["provider_outcome"] == "completed"}
    for review in [row for row in ledger.managed.inbox() if row["category"] == "review"]:
        if statuses.get(review["task_id"]) == "passed":
            answer_for(ledger, review, "approve")
    ready = [row["task_id"] for row in ledger.attempts() if ledger.managed.delivery_ready(row["id"])]
    final = {
        str(path.relative_to(primary)): sha256(path.read_bytes()).hexdigest()
        for path in primary.rglob("*") if path.is_file()
    }
    return {
        "states_before_answer": states_before_answer,
        "parked_file": partial,
        "states": {task["id"]: task["status"] for task in ledger.tasks()},
        "workspaces": {row["task_id"]: row["path"] for row in ledger.managed.workspaces()},
        "validation": statuses, "delivery_ready": ready, "primary_unchanged": baseline == final,
        "initial_stop": first, "resume_stop": stop, "workspace_reused": ledger.attempts()[-1]["workspace"] == str(parked_path),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path, help="new disposable directory under scratch")
    args = parser.parse_args()
    if not args.root.is_absolute():
        parser.error("--root must be absolute")
    print(json.dumps(asyncio.run(run_demo(args.root)), indent=2))


if __name__ == "__main__":
    main()
