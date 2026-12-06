param(
    [string]$Data = (Join-Path $env:LOCALAPPDATA 'Devo\Operator'),
    [string]$Python = 'python',
    [ValidateRange(1, 65535)]
    [int]$Port = 8765,
    [string]$PilotSettings,
    [switch]$EnablePilot,
    [switch]$Bootstrap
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

if ($Bootstrap) {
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
