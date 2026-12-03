# Automation-first worker adapter

DevOrchestrator M1 adds a local worker interface for future reviewed task submissions. The Codex adapter provides the control-plane connection. The existing queue, supervisor, validation and trusted delivery paths continue to govern legacy work.

## Interface and protocol

- `Worker` describes readiness, supported capabilities, quota, native session identity, task start and resume, events, interruption and shutdown. The caller records the native session through an awaited callback after the adapter verifies the workspace and idle thread state. A terminal event belongs to the matching thread and turn. A provider-reported completion still requires Devo's result and validation checks before delivery.
- `CodexWorker` targets the stable Codex App Server 0.154.0 schema over local JSONL stdio. It checks the initialization response and bounds frame size, outstanding requests, queued events and RPC waits. Shutdown sends stdin EOF with a bounded termination fallback. A timeout or disconnect after submission leaves the result uncertain. The adapter makes no automatic retries.
- Capacity snapshots hold each bucket's primary and secondary windows, including separate UTC reset times. A missing ordinary-usage verdict is unknown. A bucket notification is advisory and calls for a fresh snapshot. The adapter omits account identifiers and reset-credit details from its capacity model.
- Approval requests and user questions are observable with native request IDs. No reply API is available in M1. Unrecognized messages and ambiguous terminal statuses cannot establish successful execution.

## Live execution boundary

The real transport admits only initialization and account, rate-limit and Windows sandbox metadata calls. Start, resume and interruption fail before any execution RPC. There is no runtime option to unlock the transport. The preflight factory uses a disposable profile, an ephemeral credential-store setting and a restricted child environment. Use it only from a credential-isolated host identity. The metadata transport rejects an unexpectedly signed-in profile. M1 tests use a fake App Server for every session and turn.

Live execution requires a separately reviewed change and independent verification of both prerequisites.

1. Establish fresh, account-bound ordinary-use eligibility and enforce included-only funding with paid fallback disabled. A ChatGPT sign-in, quota percentage or future reset does not establish the funding control.
2. Verify effective Windows containment under the intended worker identity with a disposable repository and decoys. Demonstrate authorized in-workspace writes and denial of sibling access, unauthorized commands, credential access, unauthorized egress and worker Git publication. A readiness response alone does not establish these controls.

The saved profile failed initialization during M0, and the M0 Windows sandbox failed filesystem containment. This milestone does not attempt to repeat either check on the saved profile.

## Tests

From the independent checkout, use a dedicated Python 3.11+ environment. Keep fixture files outside the repository.

~~~powershell
py -m venv E:\DevoScratch\Automation-M1\venv
$python = 'E:\DevoScratch\Automation-M1\venv\Scripts\python.exe'
& $python -m pip install '.[dev]'
$env:TEMP = 'E:\DevoScratch\Automation-M1'
$env:TMP = $env:TEMP
$env:PYTHONDONTWRITEBYTECODE = '1'
& $python -m pytest -q -p no:cacheprovider --basetemp 'E:\DevoScratch\Automation-M1\adapter-pytest' tests/test_codex_adapter.py
~~~

Protocol reference and authentication isolation settings. [Codex App Server](https://learn.chatgpt.com/docs/app-server) · [Codex authentication](https://learn.chatgpt.com/docs/auth?surface=cli)
