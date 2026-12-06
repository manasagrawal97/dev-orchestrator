"""Regression coverage for Windows PowerShell's native stderr handling."""
import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell 5.1 launcher")
@pytest.mark.parametrize("worker_exit", [0, 3])
def test_start_operator_checks_native_exit_without_treating_stderr_as_failure(tmp_path, worker_exit):
    powershell = shutil.which("powershell.exe")
    if not powershell:
        pytest.skip("Windows PowerShell is unavailable")
    checkout = tmp_path / "checkout with spaces"
    scripts = checkout / "scripts"
    scripts.mkdir(parents=True)
    launcher = scripts / "start-operator.ps1"
    shutil.copyfile(Path(__file__).resolve().parents[1] / "scripts" / launcher.name, launcher)
    assets = checkout / "ui" / "dist"
    assets.mkdir(parents=True)
    (assets / "index.html").touch()
    worker = checkout / "src" / "devo"
    worker.mkdir(parents=True)
    (worker / "__init__.py").touch()
    (worker / "operator_runner.py").write_text(
        "import json, os, sys\n"
        "with open(os.environ['TEST_DEVO_ARGS'], 'w', encoding='utf-8') as receipt:\n"
        "    json.dump(sys.argv[1:], receipt)\n"
        "print('INFO: startup log', file=sys.stderr)\n"
        f"raise SystemExit({worker_exit})\n",
        encoding="utf-8",
    )
    receipt = tmp_path / "runner-args.json"
    data = str(tmp_path / "fixture data") + "\\"
    command = r"""
$ErrorActionPreference = 'Stop'
try {
    & $env:TEST_DEVO_LAUNCHER -Python $env:TEST_DEVO_PYTHON -Data $env:TEST_DEVO_DATA 2>&1
    exit 0
} catch {
    [Console]::Error.WriteLine($_.FullyQualifiedErrorId)
    exit 1
}
"""
    result = subprocess.run(
        [powershell, "-NoProfile", "-EncodedCommand", base64.b64encode(command.encode("utf-16le")).decode()],
        env=os.environ | {
            "TEST_DEVO_LAUNCHER": str(launcher),
            "TEST_DEVO_PYTHON": sys.executable,
            "TEST_DEVO_DATA": data,
            "TEST_DEVO_ARGS": str(receipt),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert json.loads(receipt.read_text(encoding="utf-8")) == [
        "--data", data, "--assets", str(assets), "--port", "8765",
    ]
    assert "INFO: startup log" in result.stderr
    assert "NativeCommandError" not in result.stderr
    assert result.returncode == (1 if worker_exit else 0)
    assert ("Operator runner exited with code 3." in result.stderr) == (worker_exit == 3)
