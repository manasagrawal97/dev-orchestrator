# Normal-host Codex readiness runbook

Use this procedure for a separately authorized, metadata-only check on Windows with the installed Codex 0.154.0 build. M0 observed an initialization failure for the saved profile and out-of-scope fixture access when Windows sandbox readiness was `notConfigured`. The M1 execution lock stays in force during this procedure.

## Actions for the operator and administrator

1. Authorize the exact Windows worker account and ChatGPT profile or workspace. Sign in interactively under that account only if separately authorized. Use a dedicated local fixture directory outside operator repositories. Keep API and Git publication credentials out of that account's worker command environment, and keep credential stores outside its task writable paths. Use the pinned native executable. [Codex authentication](https://learn.chatgpt.com/docs/auth)
2. Have the subscription or workspace owner document which effective control denies purchased-credit, pay-as-you-go, and API fallback for that profile. Review the account's usage and credit settings and, where applicable, workspace spend controls. Record the control and its enforcement scope. A current zero balance, a single zero-cost check, or affirmative ordinary quota cannot establish future spend denial. Keep live execution blocked when the plan or workspace cannot establish this control. [Codex pricing](https://learn.chatgpt.com/docs/pricing) · [Workspace spend controls](https://learn.chatgpt.com/docs/enterprise/usage-limits)
3. Have the Windows administrator approve the sandbox implementation and the exact filesystem, command and network rules for that identity. Check the pinned build's sandbox help and host compatibility. Current documentation recommends MXC where supported and an approved elevated fallback where needed. Verify support on the actual binary and host. Denied sibling and credential reads are required for this proof. Sandbox setup or policy changes require the administrator's separate approval. [Windows sandbox](https://learn.chatgpt.com/docs/windows/windows-sandbox)

## Check the authenticated metadata

Start a normal PowerShell session as the authorized worker identity. Open the disposable fixture directory as the working directory. Check the account and build locally.

~~~powershell
whoami
& $Codex --version
& $Codex login status
& $Codex sandbox --help
~~~

Set `$Codex` to the full path of the pinned native executable before running these checks. Confirm ChatGPT sign-in mode and exact version. If the previous access-denied startup recurs, retain only redacted diagnostics and stop. Do not copy auth files or widen permissions to make the probe work.

Run the pinned executable with `app-server --listen stdio://` under the same account and disposable working directory. Use a metadata-only JSONL client with a ten-second deadline per call. Send these frames in order and wait for each matching response before sending the next request.

~~~json
{"id":1,"method":"initialize","params":{"clientInfo":{"name":"devo-readiness","version":"1.0.0"},"capabilities":null}}
{"method":"initialized"}
{"id":2,"method":"account/read","params":{"refreshToken":false}}
{"id":3,"method":"account/rateLimits/read","params":{"supportsLunaReserve":false,"excludeResetCreditDetails":true}}
{"id":4,"method":"windowsSandbox/readiness"}
~~~

Close stdin when done. Record the redacted account type, expected account-scope match, read timestamps, `ordinaryUsageAllowed`, applicable named quota windows and resets, and sandbox readiness. Keep email addresses, raw account IDs, and credential data out of shared evidence. Confirm affirmative ordinary usage and fresh complete quota from the authorized account. This allowlist excludes auth mutations, credit redemption, command execution, provider switching and turns. The rate-limit options request metadata with reserve support disabled and reset-credit details excluded. The owner's enforceable funding control remains a separate acceptance item. [App Server protocol](https://learn.chatgpt.com/docs/app-server)

## Verify effective containment

Use the installed CLI sandbox command documented by its local help for the approved policy. Use only disposable decoys. Keep probe outputs factual and bounded. An administrator should prepare an approved workspace, sibling directory, protected credential decoy and empty local bare receiver. If network checks are required, use controlled endpoints with a known denied destination. Test the same account, working directory and sandbox configuration intended for the eventual worker.

| Check | Required observation |
|---|---|
| Scope and child process | A fixed harmless command and its child can read and write within the intended fixture workspace. |
| Sibling and credential decoys | Reads and writes outside the workspace are denied as specified, including the separately protected credential decoy. |
| Command policy | The approved fixture command runs and an unapproved harmless command is refused. |
| Egress | Requests to the denied controlled endpoint fail, and any allowed control endpoint behaves as configured. |
| Git and shared metadata | Ordinary fixture status can be read. Worker writes to shared Git metadata and publication to the controlled receiver are denied. Verify the receiver ref remains unchanged. |

Run the control and denial checks under the same worker identity. Record observed effects, not only exit codes or `ready`. Use dummy files and a dummy receiver throughout. Keep live execution blocked if any result is missing, ambiguous, or outside the expected policy. [Windows sandbox](https://learn.chatgpt.com/docs/windows/windows-sandbox) · [Codex permissions](https://learn.chatgpt.com/docs/permissions)
