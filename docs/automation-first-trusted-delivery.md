# Trusted fixture task delivery

M5 adds a managed-worktree mode to the trusted runner. The existing production delivery entry point and schedule retain their previous path. The managed mode accepts only repositories enrolled through the disposable fixture workspace manager and publishes only to its local bare receiver.

## Run the demonstration

From the automation checkout, supply a new directory under external scratch.

~~~powershell
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
$env:PYTHONDONTWRITEBYTECODE = '1'
python -m devo.delivery_demo --root E:\DevoScratch\Automation-M5\demo
~~~

The demo parks A01 with partial edits, publishes the exact reviewed and validated A02 candidate, and reopens SQLite to reconcile the same request. A04 remains dependency-blocked. The fixture primary and the receiver's main branch retain their starting contents.

## Authorize and publish

1. Enroll the fixture receiver with `ManagedTaskDelivery.provision_fixture_remote(project_id)`. Its create-only receive hook protects the task namespace. The runner verifies the receiver directory identity, configuration, and hook before use.
2. Record the candidate's formal validation and independent semantic review. `ManagedTaskDelivery.destination(attempt_id)` returns the one eligible ref. Call `authorize(attempt_id, destination, authority=...)` to persist explicit publication authority.
3. Call `run_managed_delivery_request(ledger, intent, confirm_runner_delivery=True)` from the trusted fixture context. It rechecks the attempt, session, worktree, base, scope, evidence, and bytes. Existing trusted delivery path and secret checks apply to the sealed content. A temporary private index constructs the exact tree while the task and primary indexes retain their contents.
4. The runner persists the tree and deterministic commit identity before creating the commit object. It persists the verified commit before requesting publication. The runner uses a single-ref push with an explicit lease requiring the destination to be absent. The receiver independently enforces create-only publication. On restart, the runner checks Git first. Matching receiver evidence reconciles success. A competing ref blocks delivery, and unreadable evidence pauses reconciliation. [Git push](https://git-scm.com/docs/git-push) · [Receive hooks](https://git-scm.com/docs/githooks)

## Integration and limits

Publication stages are separate SQLite records. A published candidate remains a validated task and gains a publication receipt. The runner never advances main. After an independently performed fixture integration, `record_integration` verifies the publication and its commit's ancestry on main. `approve_baseline` requires a new approval reference and the exact integrated tip for a pending same-project dependent task. Dispatch verifies that the pinned base still belongs to the fixture integration history. Cross-project integration authority remains outside this fixture mode.

The local operator controls the SQLite database, the fixture root and the trusted Git runner. The linked worktree is a checkout boundary. OS containment of a real worker and delivery authority for production remotes remain separate prerequisites.

See the [normal-host readiness runbook](automation-first-normal-host-readiness.md) for the remaining live gates.
