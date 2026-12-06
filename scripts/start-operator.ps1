param(
    [string]$Data = (Join-Path $env:LOCALAPPDATA 'Devo\Operator'),
    [string]$Python = 'python',
    [ValidateRange(1, 65535)]
    [int]$Port = 8765,
    [string]$PilotSettings,
    [switch]$EnablePilot,
    [switch]$Bootstrap,
    [switch]$NoBrowser
)
$ErrorActionPreference = 'Stop'
Import-Module (Join-Path $PSHOME 'Modules\Microsoft.PowerShell.Utility')
$source = Split-Path -Parent $PSScriptRoot
$ui = Join-Path $source 'ui'
$assets = Join-Path $ui 'dist'

function Invoke-SetupCommand ($program, [string[]]$arguments) {
    # Windows PowerShell can turn captured native stderr into error records.
    # Evaluate the exit code explicitly for these installer commands.
    $ErrorActionPreference = 'Continue'
    $PSNativeCommandUseErrorActionPreference = $false
    & $program @arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$program $($arguments[0]) exited with code $LASTEXITCODE."
    }
}

function Test-SetupStamp ($stamp, $expected) {
    (Test-Path -LiteralPath $stamp -PathType Leaf) -and
        (([string](Get-Content -LiteralPath $stamp -Raw)).Trim() -ceq $expected)
}

function Get-AssetFingerprint ($paths) {
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $inputs = foreach ($path in ($paths | Sort-Object)) {
            "$($path.Substring($ui.Length)) $((Get-FileHash -LiteralPath $path).Hash)"
        }
        [Convert]::ToBase64String($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes(($inputs -join "`n"))))
    } finally {
        $sha.Dispose()
    }
}

function Get-AbsoluteLauncherPath ([string]$path) {
    if ($path) {
        $absolute = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($path)
        return [IO.Path]::GetFullPath($absolute).TrimEnd([char[]]'\/')
    }
}

function Get-RunnerOption ([string]$line, [string]$name) {
    # The launcher writes each token as a Windows-quoted argument. Existing
    # runners launched directly can also have unquoted flag names and paths.
    $pattern = '(?:^|\s)"?--' + [regex]::Escape($name) + '"?\s+(?:"([^"]+)"|(\S+))'
    $match = [regex]::Match($line, $pattern)
    if ($match.Success) { return $match.Groups[1].Value + $match.Groups[2].Value }
}

function Get-LedgerRunner {
    $processes = Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'" -ErrorAction Stop
    foreach ($process in $processes) {
        $line = $process.CommandLine
        if ($line -notmatch '(?:^|\s)"?-m"?\s+"?devo\.operator_runner"?(?=\s|$)') { continue }
        $directory = Get-RunnerOption $line 'data'
        if (!$directory -or ![IO.Path]::IsPathRooted($directory) -or
            (Get-AbsoluteLauncherPath $directory) -ne $Data) { continue }

        $settings = Get-RunnerOption $line 'pilot-settings'
        if ([bool]$settings -ne [bool]$PilotSettings) { continue }
        $enabled = $line -match '(?:^|\s)"?--enable-pilot"?(?=\s|$)'
        $portValue = Get-RunnerOption $line 'port'
        $ownerPort = if ($portValue) { [int]$portValue } else { 8765 }
        $listening = Get-NetTCPConnection -State Listen -LocalAddress '127.0.0.1' -LocalPort $ownerPort -ErrorAction SilentlyContinue |
            Where-Object OwningProcess -EQ $process.ProcessId
        $sameSettings = !$settings -or
            ([IO.Path]::IsPathRooted($settings) -and (Get-AbsoluteLauncherPath $settings) -eq $PilotSettings)
        [pscustomobject]@{
            PID = $process.ProcessId
            Port = $ownerPort
            Listening = [bool]$listening
            Compatible = $sameSettings -and ($enabled -eq [bool]$EnablePilot)
        }
    }
}

function Use-LedgerRunner {
    $owners = @(Get-LedgerRunner)
    if (!$owners) { return $false }
    $expectedMode = if ($PilotSettings) { 'codex' } else { 'fixture' }
    $deadline = [DateTime]::UtcNow.AddSeconds(7)
    do {
        $listening = $owners | Where-Object Listening | Select-Object -First 1
        if ($listening) {
            if (!$listening.Compatible) {
                throw "Devo PID $($listening.PID) owns this ledger with different worker settings. Its dashboard is http://127.0.0.1:$($listening.Port)/console."
            }
            $base = "http://127.0.0.1:$($listening.Port)"
            try {
                $state = Invoke-RestMethod -Uri "$base/api/automation/state" -TimeoutSec 2 -MaximumRedirection 0
                $page = Invoke-WebRequest -Uri "$base/console" -UseBasicParsing -TimeoutSec 2 -MaximumRedirection 0
                $healthy = $page.StatusCode -eq 200 -and $state.mode -eq $expectedMode -and
                    $null -ne $state.running
            } catch {
                $healthy = $false
            }
            if ($healthy) {
                Write-Host "Existing Devo runner PID $($listening.PID) at $base/console"
                if (!$NoBrowser) { Start-Process "$base/console" }
                return $true
            }
        }
        Start-Sleep -Milliseconds 300
        $owners = @(Get-LedgerRunner)
        if (!$owners) { return $false }
    } while ([DateTime]::UtcNow -lt $deadline)
    throw "Devo PID $($owners[0].PID) is using this ledger but the dashboard is not responding. The runner and ledger were left open."
}

if ($Bootstrap) {
    $Data = Get-AbsoluteLauncherPath $Data
    $PilotSettings = Get-AbsoluteLauncherPath $PilotSettings
    if (Use-LedgerRunner) { return }

    $venv = Join-Path $source '.venv'
    $venvPython = Join-Path $venv 'Scripts\python.exe'
    $pythonStamp = Join-Path $venv 'devo-pyproject.sha256'
    $projectHash = (Get-FileHash -LiteralPath (Join-Path $source 'pyproject.toml')).Hash
    if (!(Test-Path -LiteralPath $venvPython -PathType Leaf)) {
        $basePython = (Get-Command -Name $Python -CommandType Application -TotalCount 1 -ErrorAction Stop).Source
        Write-Host 'Creating the Devo Python environment...'
        Invoke-SetupCommand $basePython @('-m', 'venv', $venv)
    }
    if (!(Test-SetupStamp $pythonStamp $projectHash)) {
        Write-Host 'Installing Devo into its Python environment...'
        Invoke-SetupCommand $venvPython @('-m', 'pip', 'install', '-e', $source)
        Set-Content -LiteralPath $pythonStamp -Value $projectHash -Encoding Ascii
    }
    $Python = $venvPython

    $manifests = @((Join-Path $ui 'package.json'), (Join-Path $ui 'package-lock.json'))
    $config = @(Get-ChildItem -LiteralPath $ui -File |
        Where-Object Name -Match '^(index\.html|tsconfig.*\.json|vite\.config\..+)$' |
        ForEach-Object FullName)
    $inputs = @(foreach ($folder in 'src', 'public') {
        $path = Join-Path $ui $folder
        if (Test-Path -LiteralPath $path -PathType Container) {
            Get-ChildItem -LiteralPath $path -File -Recurse | ForEach-Object FullName
        }
    })
    $assetStamp = Join-Path $assets '.devo-build.sha256'
    $assetHash = Get-AssetFingerprint ($manifests + $config + $inputs)
    if (!(Test-Path -LiteralPath (Join-Path $assets 'index.html') -PathType Leaf) -or
        !(Test-SetupStamp $assetStamp $assetHash)) {
        $npm = (Get-Command -Name 'npm.cmd' -CommandType Application -TotalCount 1 -ErrorAction Stop).Source
        Write-Host 'Installing the locked UI dependencies and building the console...'
        Invoke-SetupCommand $npm @('--prefix', $ui, 'ci')
        Invoke-SetupCommand $npm @('--prefix', $ui, 'run', 'build')
        Set-Content -LiteralPath $assetStamp -Value $assetHash -Encoding Ascii
    }
}

if (!(Test-Path -LiteralPath (Join-Path $assets 'index.html') -PathType Leaf)) {
    throw 'The console build is missing. Run Start-Devo.bat to prepare it.'
}
$arguments = @('-B', '-m', 'devo.operator_runner', '--data', $Data, '--assets', $assets, '--port', [string]$Port)
if ($PilotSettings) { $arguments += @('--pilot-settings', $PilotSettings) }
if ($EnablePilot) { $arguments += '--enable-pilot' }
$executable = (Get-Command -Name $Python -CommandType Application -TotalCount 1 -ErrorAction Stop).Source
# Start-Process takes one Windows command line. Escape quotes and trailing
# backslashes so spaces and directory arguments survive intact.
$commandLine = ($arguments | ForEach-Object {
    '"' + ($_ -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"'
}) -join ' '

$original = $env:PYTHONPATH
try {
    $env:PYTHONPATH = Join-Path $source 'src'
    Write-Host "Operator Console at http://127.0.0.1:$Port/console"
    # Keep Python attached to the console, without PowerShell stderr translation.
    $process = Start-Process -FilePath $executable -ArgumentList $commandLine -NoNewWindow -Wait -PassThru
    if ($process.ExitCode -ne 0) {
        throw "Operator runner exited with code $($process.ExitCode)."
    }
} finally {
    $env:PYTHONPATH = $original
}
