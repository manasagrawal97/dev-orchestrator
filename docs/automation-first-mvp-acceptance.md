# M7 disposable development acceptance

The M7 acceptance project is a personal task-list CLI. The batch combines independent modules with reviewed integration of their dependencies. Run the prepared project through the existing Operator Console. The local receiver is disposable and only the trusted delivery runner can publish task refs.

## Prepare and preview

From the independent M7 checkout, use an installed project interpreter to run:

    python -m devo.mvp_batch --data E:\DevoScratch\Automation-M7\disposable-task-app

Use a new data directory when repeating preparation. The command provisions an empty fixture ledger, a baseline with only the README, and a local Git receiver. Preserve its emitted plan and fingerprint. The 20 tasks are submitted from the console through **Submit prepared batch**. The preparation command leaves the queue paused and creates no approval.

Start the console with the existing Start-Devo launcher and owner-side PilotSettings pointing to the metadata-only settings for that ledger. The settings bind the checksum-verified portable runtime, the dedicated Plus profile, the enrolled project, the repository token, and the opaque account fingerprint. Keep these settings outside Git. The preview can connect to read quota and verify the strict profile without launching inference.

The separate execution authorization binds the exact batch fingerprint through approved_scope and the exact portable binary, runtime manifest, permission policy, repository token and active rules through containment. Only after both are verified does the operator start the runner with EnablePilot and approve that same draft and queue in the console. The runner admits at most 26 native dispatch intents across the batch, including the design answer, correction and quota-resume turns. Each task can use at most one fixed-validation correction within that total. The quota gate requires fresh included capacity for the enrolled account and no usable additional credits.

## Review, integrate and approve dependent baselines

Review the exact candidate bytes and validation in Delivery. Select eligible candidates and approve their disposable task refs together. Inspect the verified commits, then integrate the selected refs as the fixture owner into the disposable receiver's main. Record each integrated delivery using ManagedTaskDelivery.record_integration, which verifies the exact published commit is an ancestor of the current disposable integration tip. In the task details, approve that verified commit for each newly eligible dependent task. Devo keeps tasks with missing integration evidence or baseline approval blocked.

M13 asks which list sort to use. Answer with Due date first or Priority first in Decisions. The answer is bound to the original native session and workspace, and the fixed validator checks that exact choice. Approve M13 and the other tasks unblocked by the same integration together so independent eligible work is available while M13 waits.

The final task adds the taskapp_cli module entry point. Run the integrated application and stdlib tests in an ordinary disposable integration checkout:

    python -m taskapp_cli --help
    python -m unittest discover -s tests

Natural quota waits, restart behavior, exact content review, local publication and the final working application are acceptance results to collect during the authorized run. The preparation uses synthetic peer tests and live account metadata only.
