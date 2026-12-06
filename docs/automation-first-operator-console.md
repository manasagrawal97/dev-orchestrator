# M6 Operator Console

## Start on the A17

Double-click **Start-Devo.bat** in the checkout, then open http://127.0.0.1:8765/console. The first launch uses Python 3.11 or later on PATH to create a dedicated `.venv`, installs Devo there, installs the locked Node dependencies and builds the React bundle. Later launches reuse that setup. Changes to the Python dependency declaration or UI build inputs refresh the relevant setup automatically.

If that ledger already has a healthy runner with the same settings, Start-Devo opens its existing dashboard and skips setup. Use -NoBrowser when you only need the URL from a terminal.

Keep the console window open while the runner works. Closing all browser tabs leaves the runner running. Press Ctrl+C in the console window to stop it. The database defaults to the Devo Operator folder under LOCALAPPDATA. The same data directory restores projects, queue controls, decisions, attempts and publication receipts after restart.

To choose a different local data directory or port from PowerShell, run:

    .\Start-Devo.bat -Data 'E:\DevoScratch\My Devo Fixture' -Port 8767

The PowerShell launcher remains available for a preconfigured interpreter and a prebuilt UI through `scripts/start-operator.ps1`, with `-Python` and `-Data` as needed. Uvicorn writes its normal startup log to the console. A failed launch still exits with an error.

## Disposable workflow

Register a project to provision a local primary checkout, managed task worktrees and a create-only fixture receiver. The console fixture binds writes to result.txt and validation to the fixed fixture-result check. Batch intake accepts one to twenty tasks in a project. Review task objectives, criteria, dependencies, the fixed validation, allowed path and correction allowance before approving the saved fingerprint.

Start or pause future claims. An active turn may finish after pausing. Open Decisions to respond to a parked task. The response is bound to its attempt, workspace and digest. Independent tasks remain eligible. Open Delivery, inspect candidate bytes and select each exact passing candidate before consolidated approval. The trusted runner creates and verifies the individual task refs. Operator integration remains separate. A task with dependencies needs an exact already-integrated fixture baseline approved through the task details panel. The Activity tab shows attempts and any reconciliation hold.

The fixed-validation correction allowance is zero or one. A recorded failed check can trigger the one approved correction in the same native workspace. An uncertain turn or validation stays blocked. After a native deadline, Devo attempts a bounded interruption while the exact turn still owns the lease. The acknowledgement alone leaves the lease held. With the queue paused, Verify stop can recover a clean native completion into normal validation when the exact scope and workspace still match. An unloaded interrupted turn requires stronger stop evidence. The console uses the original scheduler's bounded natural-reset rechecks.

## Dedicated Plus worker

Fixture mode uses deterministic executions and clearly labeled simulated quota. To display real metadata, start with PilotSettings pointing at an owner-held JSON settings file and Data pointing at the existing enrolled pilot fixture root. The settings fields are executable, profile_home, repository_token and account_scope. Use the verified portable package entry point and existing dedicated Plus profile. Keep settings outside Git. The runtime, profile, and enrolled repository are verified before connecting.

Real dispatch stays locked by default. The EnablePilot switch requires an explicit trusted containment record in the settings file and is scoped to the existing P01–P03 enrollment and reviewed worker limits. A new browser-registered fixture uses simulation. The M6 review does not authorize a 20-task live enrollment.

## M7 review boundary

Before a live unattended acceptance run, enroll its exact disposable repository, approved file/validator policy, task scope and turn budget. Verify that scope against the pinned package, current MXC policy, dedicated account and quota gate. Review how fixture task branches will be integrated and how uncertain operations will be handled. No production project scheduling or delivery authority is exposed by the console.
