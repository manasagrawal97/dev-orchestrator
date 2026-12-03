# Usage-aware scheduling and native session recovery

M3 extends the local serial dispatcher with a persisted capacity schedule. Its runnable example uses a simulated worker and clock. The M1 real-transport execution lock remains in force.

## Run the accelerated demonstration

From the automation checkout, supply a new file in the external scratch directory.

~~~powershell
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
$env:PYTHONDONTWRITEBYTECODE = '1'
python -m devo.quota_demo --database E:\DevoScratch\Automation-M3\demo.sqlite3
~~~

Add `--json` for the full timeline. The command submits 20 tasks across two projects, crosses three usage windows and reopens the database during the first quota wait. It resumes the interrupted tasks on their existing native threads. Human-blocked tasks stay parked. An ambiguous final turn stays in reconciliation with its lease held.

## Capacity and wake-ups

Schema v3 migrates the new-work ledger in one transaction. It retains coverage discovered in partial exhaustion reports separately from fresh account observations. A migrated v2 group whose partial exhaustion evidence was discarded stays parked for review. It binds each capacity group to one provider and opaque account scope, and stores the latest accepted snapshot, its source timestamp, wait deadline, reset floor, and recheck count. Capacity observations retain earlier snapshots and decisions, and new scheduled attempts reference their affirmative admission observation.

`SerialDispatcher.run_scheduled` uses read-only metadata on the existing worker. It sleeps until the persisted wake time. Its optional `wait_until` callback receives an absolute timestamp. `TaskLedger` accepts an injectable clock for fixtures.

The scheduler uses the latest applicable exhausted reset plus two seconds. A missing, expired, or contradictory signal keeps the group blocked. The scheduler can attempt up to three rechecks, with 15-, 30-, and 60-second backoff when a usable reset is missing. A known later reset remains a lower bound. Eligibility requires a matching account scope, a complete observation covering previously known windows, and affirmative ordinary usage observed after the applicable reset. Authentication and spend-control blockers require separate review. Temporary metadata unavailability uses the bounded rechecks.

## Session recovery

A correlated quota terminal event records the interruption, releases the global slot, and schedules the capacity check. The dispatcher creates a linked attempt, checks the original task scope and workspace, and verifies that the exact previous provider turn stopped before asking the worker to resume. The worker records that same native session before submitting a new turn. Each confirmed quota interruption can lead to one automatic resume, up to two per task. The earlier attempt, turn, approval reference, and quota evidence stay intact.

An unavailable or contradictory native inspection enters reconciliation. Disconnect, lease expiry after intent, and interruption acknowledgement cannot establish that execution stopped. The caller can use the existing verified-stop transition to release the held slot while preserving the ambiguous task. Positive provider completion still goes through the existing simulated validation and completion boundaries.

The M3 loop supports simulation only. The single-active guarantee covers dispatchers on the same local database. Independent Windows containment and included-only funding verification remain prerequisites for a separately authorized live proof.

## Focused tests

~~~powershell
$env:TEMP = 'E:\DevoScratch\Automation-M3'
$env:TMP = $env:TEMP
python -m pytest -q -p no:cacheprovider --basetemp E:\DevoScratch\Automation-M3\pytest-local tests/test_codex_adapter.py tests/test_serial_dispatcher.py tests/test_quota_scheduling.py
~~~
