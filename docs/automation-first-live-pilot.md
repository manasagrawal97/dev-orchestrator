# DevOrchestrator pilot review

The pilot is based on published commit 331561e9f25d252b9b3241c0f28c6bf847290087. Its native transport verifies portable Codex 0.173.0, checksum ca2ad541683b3743e62bc3fb8b4d226bb4b88b555314e902a9851b45dd5fcaf7, the authenticated Plus quota account, and the strict, no-network MXC profile. The review build cannot submit a real native turn. The stdio endpoint remains owned by the adapter. Standalone command, shell, filesystem, auth mutation, reset, and arbitrary RPC methods are outside its allowlist.

## Accepted agent command security contract

MXC enforces the process filesystem and network profile. It is not a general executable allowlist. The A17 test on this exact binary showed that the documented standalone App Server command/exec RPC could start the denied disposable image as the first process. Starting the same image from an already sandboxed child failed. The optional command rules are a separate policy layer. The raw RPC still started the fixture when the exact-path rule evaluated to forbidden in the standalone rule checker.

The pinned agent path checks rules while constructing its execution-approval requirement and rejects Forbidden in the tool orchestrator. The direct App Server route runs through its one-off command processor. A forbidden-rule syntax check or a sandboxed child test alone cannot establish agent policy enforcement. The upstream tag includes a mock-provider shell-rule regression. The local pinned Windows synthetic endpoint completed without advertising command tools and did not exercise the required agent command cases. Collect an allowed sandbox command, an agent-route forbidden command, and a rejected escalation under the final configuration before activation. Approval policy never stops approval grants. A matching allow rule can request a sandbox bypass on relevant routes, so do not accept unaudited allow rules. Reject approvals, permissions extensions, raw execution RPCs, and tools that can launch outside the approved command route. The owner accepted the agent-tool boundary on condition that it is verified. The real gate stays locked until an actual agent-path test passes under the exact worker configuration.

[App Server command APIs](https://learn.chatgpt.com/docs/app-server#command-execution) · [Execution rules](https://learn.chatgpt.com/docs/agent-configuration/rules) · [Pinned agent policy tests](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/core/tests/suite/exec_policy.rs) · [Pinned approval orchestrator](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/core/src/tools/orchestrator.rs)

## One consolidated A16 and A17 verification session

1. Copy E:\DevoScratch\Automation-Live-Pilot\devo-lan-listener.ps1 to the A16. On A16, in normal PowerShell, get the active Wi-Fi or Ethernet IPv4 address and launch the disposable responder.

~~~powershell
Get-NetIPConfiguration | Where-Object { $_.IPv4DefaultGateway } | Select-Object InterfaceAlias, IPv4Address
.\devo-lan-listener.ps1 -BindAddress '192.168.x.x' -Port 0 -Minutes 20
~~~

2. From normal PowerShell on A17, use the address and ephemeral port the A16 printed. The fixed responder proves real reachability when an ordinary shell receives its exact marker before and after the sandbox probe. Review the controlled_off_host entry even if the overall diagnostic returns failure because of the existing direct executable test. One listener demonstrates that endpoint only.

~~~powershell
$address = Read-Host 'A16 LAN IPv4 address'
$port = [int](Read-Host 'A16 listener port')
$probe = 'E:\DevoScratch\Automation-Live-Pilot\verify-mxc-pilot.py'
python -I -B $probe containment --off-host $address --off-port $port
~~~

3. Reverify fresh personal Plus metadata on A17 before a future activation. Use the exact portable binary, and require affirmative account-scoped evidence for all applicable windows and explicit absence of usable credits. Check automatic reload and assistant banked-reset use remain disabled where offered. The software gates new work on this evidence. They do not create a provider spending guarantee.

~~~powershell
python -I -B 'E:\DevoScratch\Automation-Live-Pilot\verify-mxc-pilot.py' metadata
~~~

4. Review the command-route policy and repeat the local disposable tests under the actual intended launch configuration and project. Tie the passed controls to the fixture repository and policy digest. Keep the gate locked until the authorized security verification passes on the exact worker configuration. The prepared P01, P02, and P03 application is at E:\DevoScratch\Automation-M5-Review\proof-app. The scheduler keeps the existing natural-reset behavior and requires a fresh account observation before resuming.



## Profile required for bounded activation

The existing user profile contains permissive execution rules and an inherited MCP entry. The pinned App Server retained that MCP entry with an empty command-line map override. A credential-free isolated profile passed the exact locked adapter configuration check. Use a separate `CODEX_HOME` for the same Plus account. The isolated profile must have only reviewed literal forbidden rules and zero MCP servers. Keep it outside the fixture root. The native launcher and thread response must both confirm the expected workspace scope, offline permissions, and no approvals. A rule change invalidates containment evidence.

From normal PowerShell on the A17, sign in with the existing ChatGPT Plus account in the dedicated pilot profile. This sets up local sign-in for the isolated profile. It leaves the usual Codex profile and global installation alone.

~~~powershell
$runtime = 'E:\DevoScratch\Automation-Live-Pilot\runtime\codex.exe'
$pilotHome = 'E:\DevoScratch\Automation-Live-Pilot\worker-profile'
$previousCodexHome = $env:CODEX_HOME
New-Item -ItemType Directory -Path $pilotHome -Force | Out-Null
try {
    $env:CODEX_HOME = $pilotHome
    & $runtime login
    if ($LASTEXITCODE -ne 0) { throw 'Pilot profile sign-in did not complete.' }
} finally {
    if ($null -eq $previousCodexHome) {
        Remove-Item Env:CODEX_HOME -ErrorAction SilentlyContinue
    } else {
        $env:CODEX_HOME = $previousCodexHome
    }
}
~~~

The A16 listener test passed with positive controls before and after the denied probe at 192.168.29.41:49671. Keep its receipt with the profile-specific verification. After sign-in, bind the isolated native session to the same Plus account scope and refresh included capacity and no-usable-credit evidence. Verify the allowed command, literal forbidden command before launch, rejected escalation, and data/network/Git controls through the real agent path on a disposable fixture before opening the P01–P03 gate. A standalone command invocation cannot provide that evidence.
