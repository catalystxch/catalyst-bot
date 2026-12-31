"""A release must really be virus scanned: a skipped scan exits 0 (v1.4.42)."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "defender_scan.ps1"
WORKFLOWS = ROOT / ".github" / "workflows"
SHELL = shutil.which("pwsh") or shutil.which("powershell")


def _scan(tmp_path, message, code=0):
    target = tmp_path / "Catalyst-Setup.exe"
    target.write_bytes(b"installer")
    if os.name == "nt":
        scanner = tmp_path / "scanner.cmd"
        scanner.write_text(f"@echo {message}\r\n@exit /b {code}\r\n", encoding="ascii")
    else:
        scanner = tmp_path / "scanner.sh"
        scanner.write_text(f"#!/bin/sh\necho '{message}'\nexit {code}\n")
        scanner.chmod(0o755)
    command = [SHELL, "-NoProfile"]
    if os.name == "nt":
        command += ["-ExecutionPolicy", "Bypass"]
    command += ["-File", str(SCRIPT), "-Path", str(target), "-Scanner", str(scanner)]
    return subprocess.run(command, capture_output=True, text=True, timeout=120)


@pytest.mark.skipif(SHELL is None, reason="PowerShell is not installed")
@pytest.mark.parametrize(
    ("message", "code", "passes"),
    [
        ("Scanning Catalyst-Setup.exe found no threats.", 0, True),
        ("Scanning Catalyst-Setup.exe was skipped.", 0, False),
        ("Scan finished.", 0, False),
        ("Scanning Catalyst-Setup.exe found 1 threats.", 2, False),
    ],
)
def test_only_a_real_clean_scan_passes(tmp_path, message, code, passes):
    result = _scan(tmp_path, message, code)
    assert (result.returncode == 0) is passes, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("name", "scans"),
    [("publish-unsigned-windows-beta.yml", 2), ("build-release.yml", 3)],
)
def test_release_workflows_only_scan_through_the_checked_script(name, scans):
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    assert text.count("defender_scan.ps1 -Path $") == scans
    assert "MpCmdRun" not in text


def test_unsigned_release_keeps_the_scan_script_before_checking_out_an_older_tag():
    text = (WORKFLOWS / "publish-unsigned-windows-beta.yml").read_text(encoding="utf-8")
    kept = text.index("Copy-Item scripts/defender_scan.ps1 $env:RUNNER_TEMP")
    assert kept < text.index("git checkout --detach $tagCommit")
    assert text.count("& $env:RUNNER_TEMP/defender_scan.ps1 -Path $") == 2


def test_defender_settings_change_only_on_github_build_machines():
    text = SCRIPT.read_text(encoding="utf-8")
    guard = text.index('$env:RUNNER_ENVIRONMENT -eq "github-hosted"')
    for command in ("Remove-MpPreference", "Set-MpPreference", "Set-Service"):
        assert text.index(command) > guard
