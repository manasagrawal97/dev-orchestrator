# Persistent task ledger and serial dispatcher

M2 accepts batches of 1–20 tasks into a local SQLite ledger. It drives the M1 worker contract with an in-process simulator. Each submitted task retains its objective, acceptance criteria, priority, prerequisites and optional approval evidence reference. The submitting caller supplies previously reviewed approval references and project bindings. The simulator treats workspace paths as inert.

## Run the demonstration

From the automation checkout, use Python 3.11 or later. Supply a new database path in an existing directory.

~~~powershell
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
$env:PYTHONDONTWRITEBYTECODE = '1'
python -m devo.dispatcher_demo --database E:\DevoScratch\Automation-M2\demo.sqlite3
~~~

The command submits 20 reviewed fixtures across two projects and drains eligible tasks automatically. It closes the first simulator after an ambiguous turn, reopens the ledger, records the simulator’s stop receipt and continues with a fresh worker. It prints counts for task states, unique starts and recorded human decisions.

## Use the ledger

Use `TaskLedger.register_project` to bind a project to an absolute workspace and capacity group. Pass a sequence of `TaskSpec` values to `TaskLedger.submit` in one call. Intake rejects duplicate IDs, unknown projects, missing prerequisites, dependency cycles and oversized batches atomically. Unapproved tasks are visible and ineligible. The dispatcher selects approved tasks by descending priority and submission order after their prerequisites complete.

The version 1 database uses WAL, foreign keys and short write transactions. It stores projects, immutable task specifications, dependencies, attempts, native sessions and turn identifiers, a singleton execution lease, capacity observations, human decisions and lifecycle history. `tasks()`, `attempts()`, `decisions()` and `history(task_id)` return the durable state. Use SQLite’s backup API for a consistent snapshot.

## Execution and recovery

1. The dispatcher requires affirmative, fresh worker capacity. It claims the global slot and creates an attempt in one transaction. A separate durable dispatch intent precedes worker submission. The worker records its native session through the M1 callback before submitting a turn. The ledger then records the turn acknowledgement.
2. Only events matching the acknowledged session and turn affect the attempt. The dispatcher records input and approval requests and requests interruption. It waits for a correlated terminal event before releasing the worker slot.
3. A clean provider completion creates a candidate. Call `record_simulated_validation` and then `record_simulated_completion` for that attempt to satisfy dependencies. The demo supplies both fixture boundaries automatically.
4. An expired pre-intent claim can be replaced because the old owner is fenced before it can record dispatch intent. An expired or ambiguous post-intent attempt enters reconciliation and holds the slot. `confirm_stopped` records a separately verified stop reference and releases the lease while preserving the unresolved task. An expiry or interrupt acknowledgement alone cannot release it.

The simulator is the only worker used by the demo. M1’s real execution lock remains in force. Approval and stop references are trusted evidence supplied by the caller. M2 provides no automatic attempt retry, decision replies, quota wake-up, worktree isolation or trusted publication. The single-active guarantee applies to dispatchers sharing the same local database.

## Focused tests

~~~powershell
$env:TEMP = 'E:\DevoScratch\Automation-M2'
$env:TMP = $env:TEMP
python -m pytest -q -p no:cacheprovider --basetemp E:\DevoScratch\Automation-M2\pytest-local tests/test_serial_dispatcher.py tests/test_codex_adapter.py
~~~
