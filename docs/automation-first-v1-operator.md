# Devo v1 Windows operator guide

## Start Devo

Install Git for Windows, Python 3.11 or newer and Node 22.12 or newer. Open the v1 review checkout and double-click **Start-Devo.bat**. The first launch creates its own Python virtual environment, installs locked UI dependencies and builds the console. Later launches reuse the setup and open a compatible runner if one already owns the ledger. The default console is http://127.0.0.1:8765/console.

To keep a review ledger separate, use a fresh data directory and port.

```powershell
.\Start-Devo.bat -Data 'E:\DevoScratch\Devo-v1-Review' -Port 8781
```

The default launcher is locked for native execution. Closing the browser leaves the runner active. Ctrl+C in its console requests a stop. Reopen with the same data directory to continue using the same ledger.

## Modes

- **Manual** claims one explicitly approved task step at a time. The operator starts formal validation and handles review, publication, integration and dependent baseline approval.
- **Assisted** runs the approved queue and bounded validation corrections. The operator handles semantic review and delivery decisions.
- **Autonomous** runs approved implementation, validation, independent review, trusted local publication, combined validation and dependent baseline approval. Unknown native execution, a rejected review, an unresolved task question, an ineligible correction or a Git conflict holds the workflow.

An independent native review uses its own thread and a read-only, offline MXC profile with shell and input tools disabled. The trusted runner provides a bounded, exact text snapshot rather than direct access to the coding workspace. The ledger records the producing attempt, candidate fingerprint, baseline, docket fingerprint, reviewer thread and turn, and structured verdict. An independently verified complete native transcript can recover a stopped review without another turn. Partial or mismatched history holds the lease.

## Enroll an existing repository

1. Open **Enroll a local repo**. Select the local Git worktree root and the source baseline branch. Use the suggested new directory under the configured managed root. Enter the private task branch prefix and local integration branch.
2. Set file boundaries, the mode, task cap, total dispatch intent cap and correction allowance. The current validator form supports a committed standalone Python script declared as four arguments, `python`, `-I`, `-B` and the script's repository-relative path. Keep the script outside all writable paths. It receives the task ID or a sorted `combined:ID1,ID2` selector as its single argument and emits `PASS <selector>` only after its assertions succeed.
3. Select **Verify local scope** and check the baseline and complete fingerprint. **Authorize this local enrollment** imports only that pinned Git baseline into Devo's managed copy. Existing dirty files, branches and remotes stay in the source checkout. The approved task prefix and integration destination are local refs in Devo's separate receiver. No source or production ref is updated by enrollment or autonomous delivery.
4. Draft an exact batch with per-task scopes and dependencies. Keep the ledger, managed workspace and enrollment together. A native runner requires the exact owner-approved batch fingerprint in its settings, the pinned portable runtime and dedicated Plus profile, and matching network and filesystem containment evidence for both profiles. Once those prerequisites are satisfied, the owner can approve the exact scope and start the queue. Routine task review and integration follow the approved Autonomous scope.

This release supports one independently enrolled native project and one native batch per ledger, ordinary UTF-8 reviewable snapshots, and within-batch dependencies. Approval covers only the selected project and receiver. An oversized review docket, unsupported Git file type, source branch movement, validator change or scope drift holds execution. Existing source working-tree edits are preserved and excluded from import.

## Release checks

The M6 legacy planning regression expects the empty-scope explanation and currently reports a missing `POL-0001`. The archived reproduction shows it on the published M6 checkpoint. The automation-first release leaves that legacy path in place.

The disposable duration smoke uses one required parser task and one dependent CLI task. The proposal includes the exact repository, branch bindings, acceptance criteria, validator hash, batch fingerprint and a six-intent cap. Four intents are the normal path, with up to two remaining for already authorized, eligible contingencies. Start the smoke only after the owner authorizes that exact proposal and confirms the remaining review prerequisites.

Before native dispatch, Devo checks fresh account-bound included capacity and explicit evidence of no usable additional credits. Both implementation and review count against the same native intent budget. The provider telemetry offers no provider-side spending guarantee. Devo waits for natural resets when the scheduler can establish eligibility. Live unattended natural-reset recovery remains unproven.
