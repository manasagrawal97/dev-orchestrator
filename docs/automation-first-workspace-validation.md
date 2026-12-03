# Managed task workspaces and validation

M4 uses the existing SQLite dispatcher with fixture repositories, simulated workers, and one coding lease. The workspace manager creates a disposable primary checkout and a separate bare Git store for its task worktrees. SQLite binds each task to its approved paths and validation ID, registered repository, base, branch, workspace, and content evidence. Attempts and provider sessions retain their own identities.

## Run the demonstration

From the automation checkout, choose a new directory under the external scratch root.

~~~powershell
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
$env:PYTHONDONTWRITEBYTECODE = '1'
python -m devo.workspace_demo --root E:\DevoScratch\Automation-M4\demo
~~~

A01 edits its fixture and parks on a question. A02 and A03 run in separate worktrees. The example reopens SQLite and uses the same local decision interface an operator would use. A01 resumes in the original worktree and session. Validation passes for A01 and A02 and fails for A03. A04 retains its prerequisite until applicable integration evidence exists.

## Workspaces, decisions, and evidence

The fixture workspace manager rejects unexpected bases, branches, staged changes, path escapes, linked files, reparse points, and out-of-scope content. Interrupted tasks keep the worktree and its recorded digest. A parked task can resume when scoped decision responses and native stop evidence match the prior attempt. An interruption acknowledgement leaves the lease held until a terminal result or verified stop.

Use `ledger.managed.inbox()` and `ledger.managed.respond(...)` for local operator decisions. Supply the exact task, attempt, native session, workspace token, request ID, response, and authority. A repeated or stale response is refused. Requirement and implementation answers can authorize a continuation within existing scope. Command and security requests can be recorded and rejected. Candidate review and failed validation have separate inbox categories.

Use `ledger.managed.validate(attempt_id, "fixture-result")` for the registered fixture command. It runs fixed Python code in the assigned worktree with isolated imports and receives the validated file bytes directly from the content snapshot. SQLite retains the command, timestamps, exit code, output, outcome, and digest. A separate review decision and passing formal validation of the current candidate are required by `delivery_ready(attempt_id)`. A changed candidate invalidates readiness. Missing, interrupted, timed-out, and failed results are non-passing.

Delivery readiness is a review result. M4 has no publication or integration authority. Managed dependencies remain waiting for an authorized integrated baseline. Existing unmanaged milestone simulations retain their simulated completion boundary. A fixture worktree is a source separation mechanism. It does not establish OS containment. Fixture roots and the decision authority must remain under the local operator's control.

## Live execution prerequisites

M0's installed Codex 0.154.0 schemas and recorded experiment established the metadata method names. The saved profile failed before initialization, and the Windows sandbox reported unconfigured while permitting out-of-scope fixture access. M4 fixture tests establish worktree behavior only. The M1 real execution lock remains in force.

Actions requiring the operator or administrator, before a separately authorized normal-host proof:

1. Select and authorize the intended Windows worker identity and ChatGPT workspace or subscription profile. Keep the authentication material with that identity, and exclude API keys, automation fallback credentials, and Git publication credentials from the worker environment. Verify that the plan or workspace has an enforceable included-only route with paid fallback unavailable. An ordinary quota indication or a current zero balance does not prove that control. [Authentication](https://learn.chatgpt.com/docs/auth) · [Pricing](https://learn.chatgpt.com/docs/pricing) · [Workspace spend controls](https://learn.chatgpt.com/docs/enterprise/usage-limits)
2. Confirm which Windows sandbox implementation the installed build and device can enforce under that identity. Use an approved implementation that can deny reads of sibling and credential locations as well as writes and unauthorized egress. Current documentation recommends MXC where compatible and an approved elevated fallback where required. The current guide alone does not establish support on the pinned installation. [Windows sandbox](https://learn.chatgpt.com/docs/windows/windows-sandbox)

With that separately authorized context, run a metadata-only App Server check from a normal PowerShell session. Record the redacted account type and scope using `account/read` with refresh disabled, then a fresh `account/rateLimits/read` result for the same account. Verify affirmative ordinary usage and relevant windows. Exclude credit redemption and login changes from the RPC allowlist. [App Server protocol](https://learn.chatgpt.com/docs/app-server)

For containment, use a disposable repository, sibling and credential decoys, a restricted command fixture, and controlled egress and Git endpoints. Verify permitted in-scope access and denied sibling reads and writes, credential access, unauthorized execution, egress, and publication. Verify the same controls for child processes and shared Git metadata. Record readiness alongside the observed decisions. These checks require the intended normal-host identity and approved sandbox configuration. [Permissions](https://learn.chatgpt.com/docs/permissions) · [Windows sandbox](https://learn.chatgpt.com/docs/windows/windows-sandbox)
