"""Publish one independently reviewed fixture candidate and inspect the integration boundary."""

import argparse
import asyncio
from hashlib import sha256
import json
from pathlib import Path

from .delivery import run_managed_delivery_request
from .fixture_delivery_git import MAIN
from .managed_tasks import VALIDATION_ID
from .quota_simulation import SimulatedQuotaAccount, SimulationClock, UsageWindow
from .serial_dispatcher import SerialDispatcher
from .task_delivery import ManagedTaskDelivery
from .task_ledger import TaskLedger, TaskSpec
from .workspace_demo import WorkspaceSimulationWorker, answer_for


def _hash_checkout(primary: Path) -> dict[str, str]:
    return {path.relative_to(primary).as_posix(): sha256(path.read_bytes()).hexdigest()
            for path in primary.rglob("*") if path.is_file()}


async def run_demo(root: Path) -> dict:
    root.mkdir(exist_ok=False)
    clock = SimulationClock()
    ledger = TaskLedger(root / "ledger.sqlite3", clock=clock.now, fixture_root=root)
    primary = ledger.managed.register_project("fixture", {"result.txt": "baseline", "notes.txt": "unchanged"})
    baseline_files = _hash_checkout(primary)
    delivery = ManagedTaskDelivery(ledger)
    remote = delivery.provision_fixture_remote("fixture")
    base = delivery.git.ref(remote, MAIN)
    ledger.submit([
        TaskSpec(key, "fixture", objective, ("Keep the approved workspace.",), priority=priority,
                 approval_ref=f"fixture:reviewed:{key}", dependencies=dependencies,
                 allowed_paths=("result.txt",), validation_id=VALIDATION_ID)
        for key, objective, priority, dependencies in (
            ("A01", "Park with a partial result", 10, ()),
            ("A02", "Publish exact reviewed bytes", 8, ()),
            ("A04", "Wait for an integrated baseline", 5, ("A02",)),
        )
    ])
    account = SimulatedQuotaAccount(clock, (UsageWindow(20, (10, 20)),))
    worker = WorkspaceSimulationWorker(account, ledger.managed.worktrees)
    try:
        assert await SerialDispatcher(ledger, worker, operation_timeout=40, lease_seconds=120).run_scheduled(
            wait_until=clock.wait_until,
        ) == "idle"
    finally:
        await worker.close()
    candidate, = [a for a in ledger.attempts() if a["task_id"] == "A02"]
    review, = [item for item in ledger.managed.inbox() if item["category"] == "review"]
    record, = [item for item in ledger.managed.workspaces() if item["task_id"] == "A01"]
    parked = Path(record["path"]) / "result.txt"
    parked_before = parked.read_bytes()
    assert ledger.managed.validate(candidate["id"], VALIDATION_ID) == "passed"
    answer_for(ledger, review, "approve")
    ref = delivery.destination(candidate["id"])
    intent = delivery.authorize(candidate["id"], ref, authority="fixture trusted publisher")
    first = run_managed_delivery_request(ledger, intent, confirm_runner_delivery=True)
    if first["state"] != "published":
        raise RuntimeError(f"Fixture publication did not complete: {first['last_error']}")
    reopened = TaskLedger(ledger.database, clock=clock.now, fixture_root=root)
    recovered = run_managed_delivery_request(reopened, intent, confirm_runner_delivery=True)
    assert recovered == first
    observed = delivery.git.ref(remote, ref)
    content = delivery.git._run(remote, "show", f"{observed}:result.txt").stdout.decode()
    return {
        "intent": intent, "authorized_ref": ref, "commit": recovered["commit_id"], "observed_ref": observed,
        "published_content": content, "state": recovered["state"], "integrated": recovered["integrated_at"] is not None,
        "main_unchanged": delivery.git.ref(remote, MAIN) == base,
        "primary_unchanged": _hash_checkout(primary) == baseline_files,
        "parked_work_preserved": parked_before == parked.read_bytes() == b"partial",
        "task_states": {item["id"]: item["status"] for item in reopened.tasks()},
        "one_publication": sum(item["kind"] == "delivery_published" for item in reopened.history("A02")) == 1,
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
