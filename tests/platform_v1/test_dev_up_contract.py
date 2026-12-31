from __future__ import annotations

import json
import ntpath
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DEV_UP = ROOT / "dev-up.ps1"
DEV_DOWN = ROOT / "dev-down.ps1"
_WINDOWS_PS_HOST = os.environ.get("NERELAN_TEST_POWERSHELL", "powershell")
COMPOSER = ROOT / "frontend/src/components/new-task-composer.tsx"
FRONTEND_TEST = ROOT / "frontend/tests/real-executor-task-plane.test.tsx"
LAUNCHER = ROOT / "launch_nerelan.bat"

_PWSH = shutil.which(_WINDOWS_PS_HOST) or shutil.which("pwsh")
requires_powershell = pytest.mark.skipif(
    _PWSH is None, reason="requires powershell or pwsh"
)
requires_windows_powershell = pytest.mark.skipif(
    sys.platform != "win32" or shutil.which("powershell") is None,
    reason="requires Windows powershell",
)


def _run_ps(script: str, timeout: int = 15, *, encoding: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [_PWSH or "powershell", "-NoProfile", "-Command", script],
        capture_output=True, text=True, timeout=timeout, encoding=encoding,
    )


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig")


_DEV_UP = _text(DEV_UP)
_DEV_DOWN = _text(DEV_DOWN)
_COMPOSER = _text(COMPOSER)
_FRONTEND_TEST = _text(FRONTEND_TEST)
_LAUNCHER = _text(LAUNCHER)


def test_dev_up_uses_loopback_ports_only() -> None:
    for port in ("4173", "8765", "8766"):
        assert f"127.0.0.1:{port}" in _DEV_UP
    assert "0.0.0.0" not in _DEV_UP


def test_model_control_origin_is_frontend() -> None:
    assert '"REVERSE_AGENT_MODEL_CONTROL_ORIGIN"' in _DEV_UP
    assert "http://127.0.0.1:4173" in _DEV_UP


def test_task_api_origin_is_frontend() -> None:
    assert '"REVERSE_AGENT_TASK_SERVICE_ORIGIN"' in _DEV_UP


@requires_powershell
def test_trusted_client_metadata_path_matches_host_owned_task_db_dir() -> None:
    # Execute only the actual resolver AST; the test does not start services.
    # The path must be anchored to an existing host temp drive (CI has no F:).
    source_path = str(DEV_UP).replace("'", "''")
    script = r"""
$errors = $null; $tokens = $null
$tree = [System.Management.Automation.Language.Parser]::ParseFile('__SOURCE__', [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw 'dev-up parse failed' }
$functions = @($tree.FindAll({ param($node)
  $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
  $node.Name -eq 'Resolve-TrustedClientMetadataPath'
}, $true))
if ($functions.Count -ne 1) { throw 'expected exact resolver function' }
. ([scriptblock]::Create($functions[0].Extent.Text))
$base = [System.IO.Path]::GetTempPath()
Set-Location $base  # caller cwd intentionally differs from child repo cwd
$repoDir = [System.IO.Path]::GetFullPath((Join-Path $base '..'))
$script:runtimeDir = Join-Path $base 'check-runtime'
$ambientCwd = [Environment]::CurrentDirectory
$env:REVERSE_AGENT_TASK_DB_DIR = Join-Path $base 'check-isolated-db'
$override = Resolve-TrustedClientMetadataPath
$env:REVERSE_AGENT_TASK_DB_DIR = 'relative-store'
$relative = Resolve-TrustedClientMetadataPath
$onWindows = [System.IO.Path]::DirectorySeparatorChar -eq ([char]92)
$rootRelative = $null
$driveRelative = $null
if ($onWindows) {
  $env:REVERSE_AGENT_TASK_DB_DIR = ([char]92) + 'root-relative-store'
  $rootRelative = Resolve-TrustedClientMetadataPath
  $drive = [System.IO.Path]::GetPathRoot($repoDir).Substring(0, 2)
  $env:REVERSE_AGENT_TASK_DB_DIR = $drive + 'drive-relative-store'
  $driveRelative = Resolve-TrustedClientMetadataPath
}
$env:REVERSE_AGENT_TASK_DB_DIR = ''
$default = Resolve-TrustedClientMetadataPath
$env:REVERSE_AGENT_TASK_DB_PATH = ''
$runtimeState = @{ client_reopen_id='a'*32; client_metadata_external=$true }
$reopen = Resolve-TrustedClientMetadataPath ('a'*32)
if ((Resolve-TrustedClientMetadataPath ('b'*32)) -ne $default) { throw 'wrong launch' }
if ((Resolve-TrustedClientMetadataPath) -ne $default) { throw 'fresh start used previous launch' }
$env:REVERSE_AGENT_TASK_DB_PATH = 'configured.db'
if ((Resolve-TrustedClientMetadataPath ('a'*32)) -ne $default) { throw 'overrode explicit file' }
$env:REVERSE_AGENT_TASK_DB_DIR = Join-Path $base 'check-isolated-db'
if ((Resolve-TrustedClientMetadataPath ('a'*32)) -ne $override) { throw 'overrode explicit directory' }
$cwdUnchanged = [Environment]::CurrentDirectory -eq $ambientCwd
ConvertTo-Json -Compress -InputObject @{ base = $base; repo = $repoDir; isolated = $override; relative = $relative; rootRelative = $rootRelative; driveRelative = $driveRelative; fallback = $default; reopen = $reopen; cwdUnchanged = $cwdUnchanged; onWindows = $onWindows }
""".replace("__SOURCE__", source_path)
    result = _run_ps(script)
    assert result.returncode == 0, result.stdout + result.stderr
    data = json.loads(result.stdout)
    root = ntpath.normpath(data["base"])
    assert ntpath.normpath(data["isolated"]) == ntpath.join(
        root, "check-isolated-db", "trusted_host_meta.json"
    )
    assert ntpath.normpath(data["relative"]) == ntpath.join(
        ntpath.normpath(data["repo"]), "relative-store", "trusted_host_meta.json"
    )
    # Root- and drive-relative paths follow Windows-only semantics. On Linux,
    # pwsh runs this contract too, but backslash is an ordinary filename char.
    if data["onWindows"]:
        assert ntpath.normpath(data["rootRelative"]) == ntpath.join(
            ntpath.splitdrive(root)[0] + chr(92), "root-relative-store", "trusted_host_meta.json"
        )
        assert ntpath.normpath(data["driveRelative"]) == ntpath.join(
            ntpath.normpath(data["repo"]), "drive-relative-store", "trusted_host_meta.json"
        )
    else:
        assert data["rootRelative"] is None
        assert data["driveRelative"] is None
    assert ntpath.normpath(data["fallback"]) == ntpath.join(
        root, "check-runtime", "trusted_host_meta.json"
    )
    assert data["cwdUnchanged"] is True
    assert ntpath.normpath(data["reopen"]) == ntpath.join(root, "check-runtime", "Nerelan-client-status.json")
    assert _DEV_UP.count("Get-Content -LiteralPath (Resolve-TrustedClientMetadataPath $launchId)") == 2


def test_launcher_uses_public_health_and_owned_private_browser_bootstrap() -> None:
    assert '/api/health' in _DEV_UP
    assert 'Start-Process $FrontendUrl' not in _DEV_UP
    assert 'Test-TrustedClientReady' in _DEV_UP
    assert 'client_process_start_filetime' in _DEV_UP
    assert 'client_process_executable' in _DEV_UP
    assert 'client_transport_revision' in _DEV_UP
    assert '"REVERSE_AGENT_TRUSTED_CLIENT_UI"' in _DEV_UP


@requires_windows_powershell
def test_loopback_listener_identifies_the_process_even_with_a_foreign_address_column() -> None:
    script = r"""
$ErrorActionPreference = 'Stop'
$tree = [Management.Automation.Language.Parser]::ParseFile('__FILE__', [ref]$null, [ref]$null)
$fn = $tree.Find({ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and
                   $n.Name -eq 'Get-PortProcess' }, $true)
. ([scriptblock]::Create($fn.Extent.Text))
Get-PortProcess __PORT__
""".replace("__FILE__", str(DEV_UP).replace("'", "''"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        result = _run_ps(script.replace("__PORT__", str(listener.getsockname()[1])), timeout=30)
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == str(os.getpid())


@requires_windows_powershell
def test_native_listener_snapshot_checks_exact_owner_port_and_wildcard():
    script = r"""
$ErrorActionPreference = 'Stop'
. '__DOWN__' -FunctionsOnly
Initialize-OwnedJobType
$tree = [Management.Automation.Language.Parser]::ParseFile('__UP__', [ref]$null, [ref]$null)
foreach($name in 'Is-PortInUse','Get-PortProcess') {
  $fn = $tree.Find({ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and
                   $n.Name -eq $name }, $true)
  . ([scriptblock]::Create($fn.Extent.Text))
}
function Get-NetTCPConnection { throw 'must use the native table when available' }
$local = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback,0)
$wild = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Any,0)
try {
  $local.Start()
  $wild.Start()
  $port = $local.LocalEndpoint.Port
  if (!(Is-PortInUse $port) -or (Get-PortProcess $port) -ne $PID) { throw 'self not recognized' }
  if (!(Is-PortInUse $wild.LocalEndpoint.Port) -or (Get-PortProcess $wild.LocalEndpoint.Port)) {
    throw 'wildcard must block startup without proving loopback identity'
  }
  if ((Get-PortProcess __FOREIGN__) -ne __PID__) { throw 'wrong foreign owner' }
  $local.Stop()
  if ([NerelanOwnedJob]::LoopbackPid($port) -ne 0) { throw 'stale owner' }
} finally { $local.Stop(); $wild.Stop() }
""".replace("__DOWN__", str(DEV_DOWN).replace("'", "''")).replace("__UP__", str(DEV_UP).replace("'", "''"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        result = _run_ps(script.replace("__FOREIGN__", str(listener.getsockname()[1]))
                         .replace("__PID__", str(os.getpid())), timeout=30)
        assert result.returncode == 0, result.stdout + result.stderr


@requires_windows_powershell
def test_reopen_signals_only_matching_host_and_checkout(tmp_path: Path) -> None:
    import _winapi
    import uuid
    from reverse_agent.platform_v1.trusted_client import TrustedClient

    launch = uuid.uuid4().hex
    client = TrustedClient(node_executable="node", frontend_url="http://127.0.0.1:4173",
                           task_api_url="http://127.0.0.1:8766")
    assert not client.enable_reopen("bad/name")
    assert client.enable_reopen(launch)
    meta = tmp_path / "trusted_host_meta.json"
    meta.write_text(json.dumps({"client_ui_enabled": True, "client_reopen_id": launch,
                                "task_api_url": "task", "model_control_url": "model"}))
    script = r"""
$ErrorActionPreference = 'Stop'
$tree = [Management.Automation.Language.Parser]::ParseFile('__FILE__', [ref]$null, [ref]$null)
$fn = $tree.Find({ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and
                   $n.Name -eq 'Request-TrustedClientReopen' }, $true)
. ([scriptblock]::Create($fn.Extent.Text))
$FrontendUrl = 'front'; $TaskApiUrl = 'task'; $ModelControlUrl = 'model'
$runtimeState = @{checkout_tracked_clean_at_start=$true; checkout_revision_at_start='a'*40
                  metadata=@{frontend_url=$FrontendUrl}}
function Resolve-TrustedClientMetadataPath { '__META__' }
function Get-HostCheckout { @{clean=$true; head='a'*40} }
function Get-PortProcess($port) { return __PID__ }
function Get-OwnedListener($port,$service) {
  if ($service -eq 'frontend-vite' -and !$frontOwned) { return $null }
  return __PID__
}
function Test-TrustedClientReady($id) { return $id -eq '__ID__' }
$frontOwned=$false
if (Request-TrustedClientReopen '__ID__') { throw 'unowned frontend' }
$frontOwned=$true
if (Request-TrustedClientReopen ('b'*32)) { throw 'wrong launch' }
$runtimeState.checkout_revision_at_start='b'*40
if (Request-TrustedClientReopen '__ID__') { throw 'different checkout' }
if (__VALID__) {
  $runtimeState.checkout_revision_at_start='a'*40
  if (-not (Request-TrustedClientReopen '__ID__')) { throw 'no acknowledgement' }
}
""".replace("__FILE__", str(DEV_UP).replace("'", "''")).replace("__META__", str(meta).replace("'", "''"))
    script = script.replace("__PID__", str(os.getpid())).replace("__ID__", launch)
    try:
        for valid in (False, True):
            result = _run_ps(script.replace("__VALID__", "$true" if valid else "$false"))
            assert result.returncode == 0, result.stdout + result.stderr
            expected = _winapi.WAIT_OBJECT_0 if valid else _winapi.WAIT_TIMEOUT
            assert _winapi.WaitForSingleObject(client._reopen_event, 0) == expected
            assert _winapi.WaitForSingleObject(client._reopen_event, 0) == _winapi.WAIT_TIMEOUT
    finally:
        client.stop()


@requires_powershell
def test_actual_frontend_invocation_forwards_selected_strict_loopback_port() -> None:
    # Evaluate only the actual frontend command AST against a capture stub;
    # never run dev-up, npm, a service or a browser.
    source_path = str(DEV_UP).replace("'", "''")
    script = """
$errors = $null; $tokens = $null
$tree = [System.Management.Automation.Language.Parser]::ParseFile('__SOURCE__', [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw 'launcher parse failed' }
$commands = @($tree.FindAll({ param($node)
  $node -is [System.Management.Automation.Language.CommandAst] -and
  $node.GetCommandName() -eq 'Start-ServiceProcess' -and
  $node.Extent.Text.Contains('"frontend-vite"')
}, $true))
if ($commands.Count -ne 1) { throw 'expected one frontend invocation' }
function Start-ServiceProcess { param($name, $cmd, [object[]]$serviceArgs, $env, $cwd, $logDir)
  return $serviceArgs
}
$npm = 'capture-only'; $repoDir = 'capture-only'; $runtimeDir = 'capture-only'; $frontendEnv = @{}
$FrontendPort = 18879
$arguments = @(& ([scriptblock]::Create($commands[0].Extent.Text)))
ConvertTo-Json -InputObject $arguments -Compress
""".replace("__SOURCE__", source_path)
    result = _run_ps(script)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == [
        "--prefix", "frontend", "run", "dev", "--", "--host", "127.0.0.1",
        "--port", "18879", "--strictPort", "--configLoader", "runner",
    ]


def test_repo_dir_is_provided() -> None:
    assert '"REVERSE_AGENT_REPO_DIR"' in _DEV_UP


def test_opencode_model_is_provided() -> None:
    assert '"REVERSE_AGENT_OPENCODE_MODEL"' in _DEV_UP


def test_unattended_coordinator_is_enabled_but_requires_runtime_window() -> None:
    assert '"REVERSE_AGENT_AUTONOMOUS" = "1"' in _DEV_UP
    assert "owner-activated window" in _DEV_UP


def test_desktop_launcher_starts_platform_stack_not_legacy_solver() -> None:
    lowered = _LAUNCHER.lower()
    assert "dev-up.ps1" in lowered
    assert "app.py" not in lowered


def test_desktop_launcher_delegates_path_resolution_and_forwards_options() -> None:
    """The thin batch adapter must leave script-root resolution to dev-up."""
    assert '-repodir "%~dp0"' not in _LAUNCHER.lower()
    assert '-sourcedir "%~dp0"' not in _LAUNCHER.lower()
    assert "%*" in _LAUNCHER, "developer-supplied dev-up options must be forwarded"
    assert "-nobrowser" not in _LAUNCHER.lower(), \
        "the default desktop launch must retain dev-up's browser behavior"


def test_frontend_api_bases_are_set() -> None:
    assert '"VITE_TASK_API_BASE"' in _DEV_UP
    assert '"VITE_MODEL_CONTROL_API_BASE"' in _DEV_UP
    assert "http://127.0.0.1:8766" in _DEV_UP
    assert "${ModelControlPort}/api" in _DEV_UP


def test_dev_up_has_no_package_install_commands() -> None:
    forbidden = [
        "pip install",
        "pip3 install",
        "python -m pip",
        "npx --yes",
        "npx -y",
        "winget",
        "choco",
        "scoop",
        "npm -g",
        "install -g",
        "npm ci ",
    ]
    lowered = _DEV_UP.lower()
    for cmd in forbidden:
        assert cmd not in lowered, f"forbidden package install command: {cmd}"
    assert "--prefix" in _DEV_UP and "run" in _DEV_UP and '"dev"' in _DEV_UP


def test_dev_up_has_no_credential_dump() -> None:
    sensitive = [
        "SECRET",
        "TOKEN",
        "api_key",
        "apiKey",
        "password",
        "Authorization",
    ]
    for tok in sensitive:
        assert tok not in _DEV_UP, f"possible credential exposure: {tok}"


def test_dev_down_has_no_blanket_process_kill() -> None:
    forbidden = [
        "Get-Process python | Stop-Process",
        "Get-Process node | Stop-Process",
        "Get-Process cmd | Stop-Process",
        "taskkill /IM python.exe",
        "taskkill /IM node.exe",
        "taskkill /IM opencode",
        "Stop-Process -Force",
        "Get-Process | Stop-Process",
    ]
    for pattern in forbidden:
        assert pattern not in _DEV_DOWN, f"blanket kill present: {pattern}"


def test_dev_down_reads_its_own_pid_file() -> None:
    assert "devup_pids.json" in _DEV_DOWN
    assert "Get-Process -Id" in _DEV_DOWN


def test_dev_up_runtime_state_is_under_platform_v1_runtime() -> None:
    assert ".platform_v1_runtime" in _DEV_UP
    assert "devup_pids.json" in _DEV_UP


def test_dev_up_checks_all_supported_cli_prerequisites_without_inference() -> None:
    for cli in ("opencode", "codex", "claude"):
        assert f'Executables = @("{cli}")' in _DEV_UP
    assert 'Find-Executable $executable' in _DEV_UP
    assert 'if (-not $opencode) { Fail-Closed' not in _DEV_UP
    assert "opencode run" not in _DEV_UP
    assert "opencode.exe" not in _DEV_UP


@requires_powershell
@pytest.mark.parametrize("installed", [
    [], ["opencode"], ["codex"], ["claude"],
    ["opencode", "codex"], ["opencode", "claude"],
    ["codex", "claude"], ["opencode", "codex", "claude"],
])
def test_dev_up_cli_detection_environment_and_summary(installed: list[str]) -> None:
    # Execute only prerequisite/configuration ASTs with lookup stubs. No CLI,
    # service, login probe, browser, network request or process cleanup runs.
    source_path = str(DEV_UP).replace("'", "''")
    script = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
$runtimeDir = [System.IO.Path]::GetTempPath()
$sourceDir = $runtimeDir; $repoDir = $runtimeDir
$errors = $null; $tokens = $null
$tree = [System.Management.Automation.Language.Parser]::ParseFile('__SOURCE__', [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw 'launcher parse failed' }
$source = $tree.Extent.Text
$installed = @(__INSTALLED__)
function Find-Executable([string]$name) {
  if ($installed -contains $name) { return "C:\CLI tools\$name.exe" }
  return $null
}
function Fail-Closed([string]$msg) { throw $msg }
$OpenCodeModel = 'test/model'
$start = $source.IndexOf('$agentCliTools = @(')
$end = $source.IndexOf('$stackReused = $false', $start)
try {
  $messages = @(. ([scriptblock]::Create($source.Substring($start, $end - $start))))
} catch {
  ConvertTo-Json -Compress @{ failure = $_.Exception.Message }
  exit 0
}
# Parse the actual environment, record, reuse comparison and summary, never
# the top-level launcher that starts services and inspects runtime processes.
foreach ($name in @('combinedTrustedHostEnv', 'record')) {
  $assignment = @($tree.FindAll({ param($n)
    $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $n.Left.Extent.Text -eq ('$' + $name)
  }, $true))
  if ($assignment.Count -ne 1) { throw "expected one assignment: $name" }
  . ([scriptblock]::Create($assignment[0].Extent.Text))
}
$summaryFunction = $tree.FindAll({ param($n)
  $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
  $n.Name -eq 'Write-StackSummary'
}, $true)[0]
. ([scriptblock]::Create($summaryFunction.Extent.Text))
$summary = @(Write-StackSummary)
$comparison = $tree.FindAll({ param($n)
  $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and
  $n.Left.Extent.Text -eq '$configMatches'
}, $true)[0].Extent.Text
$runtimeState = [pscustomobject]$record
. ([scriptblock]::Create($comparison))
$sameConfig = $configMatches
$runtimeState.agent_cli_signature = 'changed-cli-path'
. ([scriptblock]::Create($comparison))
ConvertTo-Json -Depth 8 -Compress @{
  paths = $agentCliPaths; messages = $messages; summary = $summary
  hostEnv = $combinedTrustedHostEnv; record = $record
  sameConfig = $sameConfig; changedConfig = $configMatches
}
""".replace("__SOURCE__", source_path).replace(
        "__INSTALLED__", ", ".join(f"'{cli}'" for cli in installed)
    )
    result = _run_ps(script, timeout=30, encoding="utf-8")
    assert result.returncode == 0, result.stdout + result.stderr
    data = json.loads(result.stdout)
    if not installed:
        for option in ("OpenCode (opencode)", "Codex CLI (codex)", "Claude Code CLI (claude)"):
            assert option in data["failure"]
        return
    expected = {
        "claude_code" if cli == "claude" else cli: f"C:\\CLI tools\\{cli}.exe"
        for cli in installed
    }
    assert data["paths"] == expected
    for name, path in expected.items():
        assert any(name in line and path in line for line in data["messages"])
        assert any(name in line and path in line for line in data["summary"])
    model = "test/model" if "opencode" in installed else ""
    assert data["hostEnv"]["REVERSE_AGENT_OPENCODE_MODEL"] == model
    assert data["hostEnv"]["REVERSE_AGENT_CODEX_ENABLED"] == "1"
    assert data["hostEnv"]["REVERSE_AGENT_CLAUDE_CODE_ENABLED"] == "1"
    assert data["record"]["open_code_model"] == model
    assert data["record"]["metadata"]["installed_agent_clis"] == expected
    assert data["record"]["metadata"]["open_code_model"] == model
    assert data["sameConfig"] is True
    assert data["changedConfig"] is False
    if "opencode" not in installed:
        assert all("opencode" not in line.lower() for line in data["summary"])


def test_dev_up_starts_only_existing_service_entrypoints() -> None:
    assert "reverse_agent.platform_v1.trusted_host" in _DEV_UP
    assert (
        "npm" in _DEV_UP
        and "--prefix" in _DEV_UP
        and '"frontend"' in _DEV_UP
        and '"run"' in _DEV_UP
        and '"dev"' in _DEV_UP
    )


def test_dev_up_reports_open_code_model() -> None:
    assert "sensetime/sensenova-6.7-flash-lite" in _DEV_UP


def test_dev_down_only_stops_owned_pids() -> None:
    assert "expectedPid" in _DEV_DOWN
    assert "refusing to kill" in _DEV_DOWN


def test_dev_up_fails_closed_on_occupied_ports() -> None:
    assert "Is-PortInUse" in _DEV_UP
    assert "occupi" in _DEV_UP
    assert "Get-PortProcess" in _DEV_UP


def test_dev_up_records_pid_metadata() -> None:
    assert "pid" in _DEV_UP
    assert "children" in _DEV_UP
    assert "ConvertTo-Json" in _DEV_UP


def test_no_secret_references_anywhere() -> None:
    for text, name in ((_DEV_UP, "dev-up"), (_DEV_DOWN, "dev-down")):
        lowered = text.lower()
        for forbidden in ("bearer ", "token=", "api_key=", "secret="):
            assert forbidden not in lowered, f"{name}: {forbidden}"


# ── V3 deterministic regression coverage ─────────────────────────────

def test_blank_source_dir_falls_back_to_repo_dir() -> None:
    """V3-F2: blank/absent SourceDir must become resolved RepoDir, not CWD."""
    lines = _DEV_UP.splitlines()
    resolved_source_idx = None
    blank_check_idx = None
    for i, line in enumerate(lines):
        if "IsNullOrWhiteSpace($SourceDir)" in line and resolved_source_idx is None:
            blank_check_idx = i
        if "$sourceDir = Resolve-InputPath" in line:
            resolved_source_idx = i

    assert blank_check_idx is not None, "no SourceDir blank check found"
    assert resolved_source_idx is not None, "no SourceDir resolve found"
    assert (
        blank_check_idx < resolved_source_idx
    ), "blank check must precede Resolve-InputPath so blank never reaches CWD"

    fallback_block = "\n".join(lines[blank_check_idx: blank_check_idx + 8])
    assert "$repoDir" in fallback_block, "blank SourceDir must fall back to repoDir"
    assert "Resolve-InputPath" in fallback_block, "explicit SourceDir must still be resolved"


def test_explicit_source_dir_remains_separate_from_repo_dir() -> None:
    """V3-F1: REVERSE_AGENT_REPO_DIR must be SourceDir, not RepoDir."""
    assert '"REVERSE_AGENT_REPO_DIR"' in _DEV_UP
    repo_line = None
    for line in _DEV_UP.splitlines():
        stripped = line.strip()
        if stripped.startswith('"REVERSE_AGENT_REPO_DIR"') and "=" in stripped:
            repo_line = line
            break
    assert repo_line is not None, "REVERSE_AGENT_REPO_DIR assignment not found"
    assert "$sourceDir" in repo_line, "REVERSE_AGENT_REPO_DIR must receive SourceDir"
    assert "$repoDir" not in repo_line, "REVERSE_AGENT_REPO_DIR must NOT receive RepoDir"


def test_repo_dir_used_for_node_modules_and_runtime() -> None:
    """RepoDir is the trusted host: frontend/node_modules and runtime metadata."""
    assert "Join-Path $repoDir" in _DEV_UP
    assert "frontend\\node_modules" in _DEV_UP
    assert ".platform_v1_runtime" in _DEV_UP
    assert "$runtimeDir = Join-Path $repoDir" in _DEV_UP


def test_exact_pid_process_tree_ownership_exists() -> None:
    """V3-F3: exact-PID tree ownership must exist; no name-wide kill."""
    assert "AssignProcessToJobObject" in _DEV_DOWN
    assert "TerminateJobObject" in _DEV_DOWN
    assert "IsProcessInJob" in _DEV_DOWN
    assert "taskkill" not in _DEV_DOWN
    assert "expected_exe" in _DEV_UP
    assert "start_time" in _DEV_UP
    assert "wrapped" in _DEV_UP


def test_no_name_wide_kill_anywhere() -> None:
    """V3-F3: absolutely no image-wide or name-wide termination."""
    for text, name in ((_DEV_UP, "dev-up"), (_DEV_DOWN, "dev-down")):
        forbidden_patterns = [
            "taskkill /IM",
            "Get-Process python | Stop-Process",
            "Get-Process node | Stop-Process",
            "Get-Process cmd | Stop-Process",
            "Get-Process | Stop-Process",
            "Stop-Process -Force",
        ]
        for pat in forbidden_patterns:
            assert pat not in text, f"{name}: name-wide kill present: {pat}"


def test_partial_startup_has_centralized_cleanup() -> None:
    """V3-F4: centralized cleanup must exist; Stop-Owned-Children called before Fail-Closed."""
    assert "Stop-Owned-Children" in _DEV_UP
    assert "startedChildren" in _DEV_UP
    fail_closed_block = _DEV_UP[
        _DEV_UP.index("function Fail-Closed"): _DEV_UP.index("}", _DEV_UP.index("function Fail-Closed")) + 1
    ]
    assert "Stop-Owned-Children" in fail_closed_block, "Fail-Closed must invoke centralized cleanup"
    start_service_block = _DEV_UP[
        _DEV_UP.index("function Start-ServiceProcess"): _DEV_UP.index(
            "function Wait-ServiceReady", _DEV_UP.index("function Start-ServiceProcess")
        )
    ]
    assert "startedChildren.Add" in start_service_block, "started children must be tracked"
    assert "Stop-Owned-Children" in start_service_block, "start failure must trigger cleanup"


def test_dev_down_truthful_outcome_states() -> None:
    """V3-F5: shutdown outcome must not be blanket stopped=true."""
    assert "stopped" in _DEV_DOWN
    assert "already_exited" in _DEV_DOWN
    assert "refused_identity_mismatch" in _DEV_DOWN
    assert "stop_failed" in _DEV_DOWN
    assert "outcome" in _DEV_DOWN
    for line in _DEV_DOWN.splitlines():
        assert "stopped = `$true" not in line, "no blanket stopped=true"
        assert 'stopped = $true' not in line, "no blanket stopped=true"


def test_dev_down_cmd_exe_wrapped_frontend_accepted() -> None:
    """V3-F3: cmd.exe-wrapped frontend-vite must be accepted for shutdown."""
    assert "cmd.exe" in _DEV_DOWN
    assert "wrapped" in _DEV_DOWN
    assert "Invoke-OwnedTreeStop $proc $child" in _DEV_DOWN


def test_single_opencode_model_note_in_frontend() -> None:
    """V3-F6: exactly one opencode-model-note in the composer."""
    count = _COMPOSER.count('data-testid="opencode-model-note"')
    assert count == 1, f"expected exactly 1 opencode-model-note, found {count}"


def test_single_opencode_model_note_regression_test_exists() -> None:
    """V3-F6: frontend regression must assert exactly one note."""
    assert "opencode-model-note" in _FRONTEND_TEST
    assert "notes.length" in _FRONTEND_TEST or "getByTestId" in _FRONTEND_TEST
    assert "toBe(1)" in _FRONTEND_TEST


# ── V4-F2 deterministic regression coverage ──────────────────────────

def test_dev_down_has_process_start_time_comparison() -> None:
    """V4-F2: dev-down must contain a start_time comparison helper."""
    assert "Compare-ProcessStartTime" in _DEV_DOWN
    assert "ToUniversalTime" in _DEV_DOWN
    assert "TotalMilliseconds" in _DEV_DOWN
    assert "100" in _DEV_DOWN


def test_dev_down_checks_start_time_before_kill() -> None:
    """V4-F2: start_time must be validated before any Kill()/taskkill call."""
    try_stop = _DEV_DOWN[_DEV_DOWN.index("function Try-Stop-Child"):]
    kill_idx = try_stop.index("Invoke-OwnedTreeStop $proc $child")
    compare_idx = try_stop.index("Compare-ProcessStartTime")
    assert compare_idx < kill_idx, "start_time comparison must precede any taskkill call"
    assert "refused_identity_mismatch" in try_stop[compare_idx:kill_idx], \
        "refused_identity_mismatch must be set between comparison and kill"


def test_dev_down_reads_start_time_from_record() -> None:
    """V4-F2: dev-down must extract start_time from the recorded child entry."""
    assert "start_time" in _DEV_DOWN
    assert "recordedStartTime" in _DEV_DOWN


def _actual_start_time_function() -> str:
    start = _DEV_DOWN.index("function Compare-ProcessStartTime")
    end = _DEV_DOWN.index("\nfunction ", start + 1)
    return _DEV_DOWN[start:end]


@requires_powershell
def test_dev_down_refuses_missing_start_time() -> None:
    """V4-F2: missing start_time must produce refused_identity_mismatch, not a kill."""
    ps1 = r'''
Compare-ProcessStartTime "" (Get-Date)
'''
    result = _run_ps(_actual_start_time_function() + "\n" + ps1)
    assert result.returncode == 0, f"powershell exit={result.returncode}: {result.stderr}"
    assert "False" in result.stdout.strip(), f"expected False for missing start_time, got: {result.stdout}"


@requires_powershell
def test_dev_down_refuses_unreadable_start_time() -> None:
    """V4-F2: unparseable start_time must produce refused_identity_mismatch, not a kill."""
    ps1 = r'''
Compare-ProcessStartTime "not-a-real-timestamp" (Get-Date)
'''
    result = _run_ps(_actual_start_time_function() + "\n" + ps1)
    assert result.returncode == 0, f"powershell exit={result.returncode}: {result.stderr}"
    assert "False" in result.stdout.strip(), \
        f"expected False for unparseable start_time, got: {result.stdout}"


@requires_powershell
def test_dev_down_accepts_matching_start_time() -> None:
    """V4-F2: same process instance (matching start_time) must be accepted."""
    ps1 = r'''
$now = (Get-Date)
$record = @{ start_time = $now.ToString("o") } | ConvertTo-Json | ConvertFrom-Json
Compare-ProcessStartTime $record.start_time $now
'''
    result = _run_ps(_actual_start_time_function() + "\n" + ps1)
    assert result.returncode == 0, f"powershell exit={result.returncode}: {result.stderr}"
    assert "True" in result.stdout.strip(), \
        f"expected True for matching start_time, got: {result.stdout}"


@requires_powershell
def test_dev_down_refuses_recycled_pid_with_different_start_time() -> None:
    """V4-F2: recycled PID with same exe but different start_time must be refused."""
    ps1 = r'''
$old = (Get-Date).AddDays(-1)
$new = (Get-Date)
Compare-ProcessStartTime ($old.ToString("o")) $new
'''
    result = _run_ps(_actual_start_time_function() + "\n" + ps1)
    assert result.returncode == 0, f"powershell exit={result.returncode}: {result.stderr}"
    assert "False" in result.stdout.strip(), \
        f"expected False for recycled PID (different start_time), got: {result.stdout}"


def test_dev_down_output_includes_start_time_validation_fields() -> None:
    """V4-F2: the truthful outcome must signal start_time identity mismatch."""
    assert "refused_identity_mismatch" in _DEV_DOWN
    for word in ("refused", "start_time", "recorded", "identity"):
        assert word in _DEV_DOWN, f"missing keyword in dev-down: {word}"
    for forbidden in ("taskkill /IM", "Get-Process | Stop-Process", "Stop-Process -Force"):
        assert forbidden not in _DEV_DOWN, f"name-wide kill still present: {forbidden}"


# ── V8 entrypoint contract ──────────────────────────────────────────

def test_combined_trusted_host_module_entrypoint_contract() -> None:
    """V8: trusted_host.py must have an executable __main__ guard that calls run_combined_trusted_host()."""
    import ast
    from reverse_agent.platform_v1 import trusted_host

    source = _text(Path(trusted_host.__file__))
    tree = ast.parse(source, filename="trusted_host.py")

    guard_found = False
    for node in tree.body:
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if not isinstance(test, ast.Compare):
            continue
        if not (isinstance(test.left, ast.Name) and test.left.id == "__name__"):
            continue
        if not (len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq)):
            continue
        if not (isinstance(test.comparators[0], ast.Constant) and test.comparators[0].value == "__main__"):
            continue
        guard_found = True
        assert len(node.body) >= 1, "guard body must contain at least one statement"
        call = node.body[0]
        assert isinstance(call, ast.Expr), "guard body first stmt must be an expression"
        assert isinstance(call.value, ast.Call), "guard body first expr must be a Call"
        func = call.value.func
        assert isinstance(func, ast.Name), "call target must be a Name"
        assert func.id == "run_combined_trusted_host", \
            f"guard must call run_combined_trusted_host, got {func.id}"
        assert call.value.args == [], "call must take no positional arguments"
        assert call.value.keywords == [], "call must take no keyword arguments"
        break

    assert guard_found, (
        "trusted_host.py is missing a conventional "
        'if __name__ == "__main__": guard that invokes run_combined_trusted_host()'
    )


# ── Idempotent dev-up startup coverage (#317 / #355) ────────────────

def test_dev_up_blank_repo_dir_resolves_to_script_location() -> None:
    """Blank RepoDir must resolve to the script directory, never the caller's CWD."""
    lines = _DEV_UP.splitlines()
    blank_idx = None
    for i, line in enumerate(lines):
        if "IsNullOrWhiteSpace($RepoDir)" in line:
            blank_idx = i
            break
    assert blank_idx is not None, "no RepoDir blank check found"
    block = "\n".join(lines[blank_idx: blank_idx + 8])
    assert "$repoDir = $PSScriptRoot" in block, \
        "blank RepoDir must deterministically resolve to the script directory"
    assert "Resolve-InputPath $RepoDir" in block, \
        "explicit RepoDir must still resolve through Resolve-InputPath"


def test_dev_up_validates_dirs_before_creating_runtime_directory() -> None:
    """Path validation must run before any runtime directory mutation."""
    first_validation = _DEV_UP.index("Get-InvalidDirReason -candidate")
    mkdir_runtime = _DEV_UP.index("New-Item -ItemType Directory -Path $runtimeDir")
    assert first_validation < mkdir_runtime, \
        "directory validation must precede New-Item on the runtime directory"


def test_dev_up_reconciles_record_before_starting_services() -> None:
    """The recorded runtime state must be read and reconciled before any service start."""
    record_read = _DEV_UP.index("Get-Content -LiteralPath $pidFile")
    first_service_start = _DEV_UP.index('-name "combined-trusted-host"')
    assert record_read < first_service_start, \
        "runtime record must be reconciled before starting services"
    assert "Test-RecordedChildOwned" in _DEV_UP
    assert "reusing recorded runtime" in _DEV_UP
    assert "repair: stopping recorded child" in _DEV_UP


def test_dev_up_reports_invalid_runtime_state_with_diagnostic() -> None:
    """A corrupt record must produce an explicit diagnostic naming the record file."""
    assert "invalid runtime state at ${pidFile}" in _DEV_UP
    assert "unparseable record" in _DEV_UP
    assert "empty record" in _DEV_UP


def test_dev_up_refuses_foreign_runtime_records() -> None:
    """A record from a different repo_dir must never be reused or stopped."""
    assert "belongs to a different repo_dir" in _DEV_UP


def test_dev_up_never_assigns_parent_environment() -> None:
    """dev-up must not poison the caller's session with $env: assignments."""
    assert re.search(r"\$env:[A-Za-z_][A-Za-z0-9_]*\s*=", _DEV_UP) is None, \
        "dev-up must not assign $env: in the parent session"


def test_dev_up_fail_log_derives_from_runtime_dir() -> None:
    """The fail-closed log must not depend on the caller's working directory."""
    fail_block = _DEV_UP[
        _DEV_UP.index("function Fail-Closed"): _DEV_UP.index("}", _DEV_UP.index("function Fail-Closed")) + 1
    ]
    assert "(Get-Location)" not in fail_block, \
        "Fail-Closed must not derive its log path from the current location"
    assert "$script:runtimeDir" in fail_block, \
        "Fail-Closed must prefer the validated runtime directory"
    assert "devup.fail.log" in _DEV_UP


def test_dev_up_ports_are_parameterized_with_stable_defaults() -> None:
    """Ports must be parameterizable for hermetic regression runs with unchanged defaults."""
    assert "[int]$FrontendPort = 4173" in _DEV_UP
    assert "[int]$TaskApiPort = 8766" in _DEV_UP
    assert "[int]$ModelControlPort = 8765" in _DEV_UP
    assert "0.0.0.0" not in _DEV_UP


def test_dev_up_service_children_do_not_inherit_parent_stdio() -> None:
    """Service children must not hold dev-up's stdout/stderr pipe handles.

    A long-lived child that inherits the caller's pipe write end blocks any
    orchestrator (pytest, CI) reading dev-up output until EOF — even after
    dev-up exits, and even after a subprocess timeout kills dev-up itself.
    Native creation with bInheritHandles=false avoids this, with
    per-child environment variables carried by `set` commands inside the
    cmd.exe wrapper.
    """
    start_block = _DEV_UP[
        _DEV_UP.index("function Start-ServiceProcess"): _DEV_UP.index(
            "function Wait-ServiceReady", _DEV_UP.index("function Start-ServiceProcess")
        )
    ]
    assert "[NerelanOwnedJob]::Start" in start_block
    assert "IntPtr.Zero,IntPtr.Zero,false,0x08000004" in _DEV_DOWN, \
        "native creation must disable inheritance and suspend before job assignment"
    assert "/s /c" in start_block, \
        "every service must run behind a cmd.exe /s /c wrapper"
    assert "2>&1" in start_block, \
        "the wrapper must redirect the service's stdio into a per-service log file"
    assert 'Join-Path $logDir "${name}.log"' in start_block, \
        "per-service log files must derive from the runtime log directory"
    assert 'set `"' in start_block, \
        "per-child environment variables must travel as cmd.exe set commands"


@requires_powershell
def test_dev_up_dir_validator_rejects_invalid_values() -> None:
    """The real validator from dev-up.ps1 must reject invalid directory inputs."""
    start = _DEV_UP.index("function Get-InvalidDirReason")
    end = _DEV_UP.index("\nfunction ", start + 1)
    function_source = _DEV_UP[start:end]

    cases = [
        ("", "REJECT"),
        ("   ", "REJECT"),
        ('"F:\\re po"', "REJECT"),
        ("F:\\repo|.platform", "REJECT"),
        ("F:\\repo\\.platform_v1_runtime", "REJECT"),
        ("F:\\repo\\.platform_v1_runtime\\sub", "REJECT"),
        ("F:\\repo", "ACCEPT"),
        ("F:\\my repo", "ACCEPT"),
        ("C:\\Program Files\\app", "ACCEPT"),
    ]
    ps_lines = [function_source, "$results = @()"]
    for value, _ in cases:
        escaped = value.replace("'", "''")
        ps_lines.append(
            "if (Get-InvalidDirReason '" + escaped + "' 'RepoDir') "
            "{ $results += 'REJECT' } else { $results += 'ACCEPT' }"
        )
    ps_lines.append("$results -join ','")

    result = _run_ps("\n".join(ps_lines), timeout=30)
    assert result.returncode == 0, f"powershell exit={result.returncode}: {result.stderr}"
    got = result.stdout.strip().split(",")
    expected = [expected_outcome for _, expected_outcome in cases]
    assert got == expected, f"validator decisions mismatch: got {got}, expected {expected}"


_STUB_HOST_PS = r'''
param(
  [int]$FrontendPort = 0,
  [int]$TaskApiPort = 0,
  [int]$ModelControlPort = 0
)
$ports = @()
if ($FrontendPort -gt 0) { $ports += $FrontendPort }
if ($TaskApiPort -gt 0) { $ports += $TaskApiPort }
if ($ModelControlPort -gt 0) { $ports += $ModelControlPort }
$loop = {
  param([int]$listenPort)
  $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $listenPort)
  $listener.Start()
  try {
    while ($true) {
      $client = $listener.AcceptTcpClient()
      try {
        $stream = $client.GetStream()
        $buffer = New-Object byte[] 4096
        $null = $stream.Read($buffer, 0, $buffer.Length)
        $status = "HTTP/1.1 200 OK"
        if ($env:NERELAN_TEST_UNREADY_PATH -and (Test-Path -LiteralPath $env:NERELAN_TEST_UNREADY_PATH)) {
          $status = "HTTP/1.1 503 Service Unavailable"
        }
        $head = [System.Text.Encoding]::ASCII.GetBytes("$status`r`nContent-Length: 2`r`nConnection: close`r`n`r`n")
        $body = [System.Text.Encoding]::ASCII.GetBytes("ok")
        $stream.Write($head, 0, $head.Length)
        $stream.Write($body, 0, $body.Length)
        $stream.Flush()
      } catch {
      } finally {
        try { $client.Close() } catch {}
      }
    }
  } finally {
    try { $listener.Stop() } catch {}
  }
}
foreach ($listenPort in $ports) {
  $worker = [powershell]::Create().AddScript($loop).AddArgument($listenPort)
  $null = $worker.BeginInvoke()
}
while ($true) { Start-Sleep -Seconds 30 }
'''


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _setup_stub_stack(
    tmp_path: Path, *, repo_name: str = "repo"
) -> tuple[Path, dict, dict]:
    repo = tmp_path / repo_name
    (repo / "frontend" / "node_modules").mkdir(parents=True)
    stub_dir = tmp_path / "stubbin"
    stub_dir.mkdir()
    (stub_dir / "stub-host.ps1").write_text(_STUB_HOST_PS, encoding="ascii")
    (stub_dir / "python.cmd").write_text(
        "@echo off\r\n"
        "powershell -NoProfile -ExecutionPolicy Bypass -File \"%~dp0stub-host.ps1\" "
        "-TaskApiPort %REVERSE_AGENT_TASK_SERVICE_PORT% "
        "-ModelControlPort %REVERSE_AGENT_MODEL_CONTROL_PORT% >nul 2>&1\r\n",
        encoding="ascii",
    )
    (stub_dir / "npm.cmd").write_text(
        "@echo off\r\n"
        "powershell -NoProfile -ExecutionPolicy Bypass -File \"%~dp0stub-host.ps1\" "
        "-FrontendPort %VITE_PORT% >nul 2>&1\r\n",
        encoding="ascii",
    )
    (stub_dir / "node.cmd").write_text("@echo off\r\n", encoding="ascii")
    (stub_dir / "opencode.cmd").write_text("@echo off\r\n", encoding="ascii")

    ports = {"frontend": _free_port(), "task": _free_port(), "model": _free_port()}
    env = os.environ.copy()
    env["PATH"] = str(stub_dir) + os.pathsep + env.get("PATH", "")
    env["NERELAN_TEST_UNREADY_PATH"] = str(stub_dir / "unready")
    return repo, env, ports


def _run_dev_up(
    repo: Path, env: dict, ports: dict, timeout: int = 180, *,
    source: Path | None = None, no_browser: bool = True, open_only: bool = False,
) -> subprocess.CompletedProcess:
    arguments = [
        _WINDOWS_PS_HOST, "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-File", str(DEV_UP),
        "-RepoDir", str(repo), "-SourceDir", str(source or repo),
        "-FrontendPort", str(ports["frontend"]),
        "-TaskApiPort", str(ports["task"]),
        "-ModelControlPort", str(ports["model"]),
    ]
    if no_browser:
        arguments.append("-NoBrowser")
    else:
        arguments.extend(("-TrustedClientReadySeconds", "30"))
    if open_only:
        arguments.append("-OpenOnly")
    return subprocess.run(
        arguments, capture_output=True, text=True, timeout=timeout, env=env, cwd=str(repo),
    )


def _run_launcher(repo: Path, env: dict, ports: dict, timeout: int = 180) -> subprocess.CompletedProcess:
    launcher = repo / LAUNCHER.name
    return subprocess.run(
        [
            "cmd.exe", "/d", "/c", str(launcher),
            "-FrontendPort", str(ports["frontend"]),
            "-TaskApiPort", str(ports["task"]),
            "-ModelControlPort", str(ports["model"]),
            "-NoBrowser",
        ],
        capture_output=True, text=True, encoding="oem",
        timeout=timeout, env=env, cwd=str(repo),
    )


def _run_dev_down(repo: Path, env: dict, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            _WINDOWS_PS_HOST, "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", str(DEV_DOWN), "-RepoDir", str(repo),
        ],
        capture_output=True, text=True, timeout=timeout, env=env, cwd=str(repo),
    )


def _assert_ports_free(ports: dict) -> None:
    # Closed loopback connections may time out on Windows. That result alone
    # proves neither a free port nor a listener. Observe LISTEN and an exclusive
    # kernel bind separately, with a bounded wait for accepted sockets to drain.
    deadline = time.monotonic() + 10
    remaining = set(ports.values())
    last_errors = {}
    while remaining and time.monotonic() < deadline:
        observed = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"], capture_output=True, text=True, timeout=5,
        )
        assert observed.returncode == 0, observed.stderr
        listening = {
            int(fields[1].rsplit(":", 1)[1])
            for line in observed.stdout.splitlines()
            if (fields := line.split()) and len(fields) >= 4 and fields[3] == "LISTENING"
        }
        for port in tuple(remaining):
            if port in listening:
                last_errors[port] = "LISTEN still present"
                continue
            try:
                with socket.socket() as sock:
                    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    sock.bind(("127.0.0.1", port))
                    sock.listen(1)
                remaining.remove(port)
            except OSError as exc:
                last_errors[port] = repr(exc)
        if remaining:
            time.sleep(0.1)
    assert not remaining, f"LISTEN/bind observations did not establish free ports: {last_errors}"


def _assert_ports_reachable(ports: dict) -> None:
    for port in ports.values():
        with socket.create_connection(("127.0.0.1", port), timeout=3):
            pass


@requires_windows_powershell
def test_checkout_revision_blocks_stale_reuse_and_config_repair(tmp_path: Path) -> None:
    repo, env, ports = _setup_stub_stack(tmp_path)
    source = tmp_path / "external"
    source.mkdir()
    env["REVERSE_AGENT_MODEL_CONTROL_LIVE"] = "0"
    env["REVERSE_AGENT_TASK_DB_DIR"] = str(tmp_path / "task-db")
    env["GIT_CONFIG_GLOBAL"] = str(tmp_path / "empty.gitconfig")
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    # A second PATH match must not turn git.exe into an array of command paths.
    later_git = tmp_path / "later-git"
    later_git.mkdir()
    (later_git / "git.exe").touch()
    env["PATH"] += os.pathsep + str(later_git)
    pid_file = repo / ".platform_v1_runtime" / "devup_pids.json"

    def commit(root: Path, value: str) -> str:
        def git(*args: str) -> str:
            return subprocess.check_output(
                ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
                cwd=root, env=env, text=True,
            ).strip()

        if not (root / ".git").exists():
            git("init", "-q")
        (root / "version.txt").write_text(value, encoding="ascii")
        git("add", "version.txt")
        git("commit", "-qm", value)
        return git("rev-parse", "HEAD")

    def up():
        return _run_dev_up(repo, env, ports, source=source)

    a = commit(repo, "A")
    commit(source, "external-A")
    try:
        first = up()
        assert first.returncode == 0, first
        initial = pid_file.read_bytes()
        for version in ("external-B", "external-C"):
            commit(source, version)
            reused = up()
            assert reused.returncode == 0 and "reusing recorded runtime" in reused.stdout
            assert pid_file.read_bytes() == initial

        b = commit(repo, "B")
        for changed_config in (False, True):
            if changed_config:
                (tmp_path / "stubbin" / "codex.cmd").write_text("@exit /b 1", encoding="ascii")
            blocked = up()
            assert blocked.returncode != 0, blocked.stdout
            assert "checkout changed" in blocked.stdout + blocked.stderr
            assert "reusing recorded runtime" not in blocked.stdout
            assert pid_file.read_bytes() == initial
            _assert_ports_reachable(ports)
        desktop = _run_dev_up(repo, env, ports, source=source, open_only=True)
        assert desktop.returncode != 0, desktop.stdout + desktop.stderr
        assert "checkout changed" in desktop.stdout + desktop.stderr
        assert pid_file.read_bytes() == initial
        _assert_ports_reachable(ports)
        assert json.loads(initial)["checkout_revision_at_start"] == a
        assert json.loads(initial)["checkout_tracked_clean_at_start"] is True
    finally:
        assert _run_dev_down(repo, env).returncode == 0
    _assert_ports_free(ports)
    try:
        fresh = up()
        assert fresh.returncode == 0 and fresh.stdout.count("started pid=") == 2
        record = json.loads(pid_file.read_bytes())
        assert record["checkout_revision_at_start"] == b
        # Simulate a healthy pre-upgrade stack without a revision receipt.
        del record["checkout_revision_at_start"], record["checkout_tracked_clean_at_start"]
        pid_file.write_text(json.dumps(record), encoding="utf-8")
        legacy_bytes = pid_file.read_bytes()
        legacy = up()
        assert legacy.returncode == 0 and "reusing recorded runtime" in legacy.stdout
        assert "revision UNKNOWN" in legacy.stdout and pid_file.read_bytes() == legacy_bytes
    finally:
        assert _run_dev_down(repo, env).returncode == 0
    _assert_ports_free(ports)


@requires_windows_powershell
def test_desktop_open_only_preserves_owned_stack(tmp_path: Path) -> None:
    repo, env, ports = _setup_stub_stack(tmp_path)
    env["REVERSE_AGENT_MODEL_CONTROL_LIVE"] = "0"
    db_dir = tmp_path / "isolated-db"
    db_dir.mkdir()
    env["REVERSE_AGENT_TASK_DB_DIR"] = str(db_dir)
    pid_file = repo / ".platform_v1_runtime" / "devup_pids.json"
    unready = Path(env["NERELAN_TEST_UNREADY_PATH"])

    def task_health(expected: int) -> None:
        from http.client import HTTPConnection

        connection = HTTPConnection("127.0.0.1", ports["task"], timeout=3)
        try:
            connection.request("GET", "/api/health")
            assert connection.getresponse().status == expected
        finally:
            connection.close()

    def assert_process_births(before: bytes) -> None:
        # Check the kernel's actual process birth independently of the unchanged
        # receipt. A replacement process with a recycled PID must fail.
        checks = ["$ErrorActionPreference = 'Stop'"]
        for child in json.loads(before)["children"]:
            for pid_key, birth_key in (("pid", "start_time"), ("keeper_pid", "keeper_start_time")):
                birth = child[birth_key].replace("'", "''")
                checks.extend([
                    f"$p = Get-Process -Id {int(child[pid_key])}",
                    f"$birth = [datetime]::Parse('{birth}', [cultureinfo]::InvariantCulture, "
                    "[System.Globalization.DateTimeStyles]::RoundtripKind)",
                    "if ($p.StartTime.ToUniversalTime().ToFileTimeUtc() -ne "
                    "$birth.ToUniversalTime().ToFileTimeUtc()) { throw 'fixture process birth changed' }",
                ])
        result = _run_ps("\n".join(checks))
        assert result.returncode == 0, result.stdout + result.stderr

    def protected(before: bytes) -> None:
        result = _run_dev_up(repo, env, ports, no_browser=False, open_only=True)
        output = result.stdout + result.stderr
        assert result.returncode != 0, output
        assert "desktop open could not reuse the existing runtime" in output
        assert "repair: stopping recorded child" not in output
        assert pid_file.read_bytes() == before
        _assert_ports_reachable(ports)
        assert_process_births(before)

    try:
        # The fixture does not open a browser. First establish actual owned
        # service processes and exercise fresh start/reuse in open-only mode.
        first = _run_dev_up(repo, env, ports, open_only=True)
        assert first.returncode == 0 and first.stdout.count("started pid=") == 2, first
        initial = pid_file.read_bytes()
        reused = _run_dev_up(repo, env, ports, open_only=True)
        assert reused.returncode == 0 and "reusing recorded runtime" in reused.stdout, reused
        assert pid_file.read_bytes() == initial
        assert_process_births(initial)
        task_health(200)

        # Opening the desktop must not replace a running headless host either.
        protected(initial)

        # Model the closed private client of a prior browser-enabled launch.
        # The actual host/Vite job identities and ports stay unchanged.
        record = json.loads(initial)
        record["client_ui_enabled"] = True
        pid_file.write_text(json.dumps(record), encoding="utf-8")
        (db_dir / "trusted_host_meta.json").write_text(json.dumps({
            "client_ui_enabled": True, "client_ui_ready": False,
            "client_process_pid": None,
        }), encoding="utf-8")
        closed = pid_file.read_bytes()
        protected(closed)

        # A live process whose health request returns 503 is not proof of idle
        # or death. The same open-only request must still preserve both jobs.
        unready.touch()
        try:
            task_health(503)
            protected(closed)
        finally:
            unready.unlink()
    finally:
        assert _run_dev_down(repo, env).returncode == 0
    _assert_ports_free(ports)

    # Once explicitly stopped, a stale record and free ports allow a new start.
    try:
        fresh = _run_dev_up(repo, env, ports, open_only=True)
        assert fresh.returncode == 0 and fresh.stdout.count("started pid=") == 2, fresh
    finally:
        assert _run_dev_down(repo, env).returncode == 0
    _assert_ports_free(ports)


@requires_windows_powershell
def test_dev_up_five_consecutive_runs_are_idempotent(tmp_path: Path) -> None:
    """Five consecutive dev-up runs: fresh start once, pure reuse four times."""
    repo, env, ports = _setup_stub_stack(tmp_path)
    pid_file = repo / ".platform_v1_runtime" / "devup_pids.json"
    runtime_state_paths: list[str] = []
    first_record: str | None = None

    for run_index in range(1, 6):
        result = _run_dev_up(repo, env, ports)
        assert result.returncode == 0, (
            f"run {run_index} failed:\nstdout={result.stdout}\nstderr={result.stderr}"
        )
        for line in result.stdout.splitlines():
            if line.startswith("Runtime state:"):
                runtime_state_paths.append(line.split(":", 1)[1].strip())
        if run_index == 1:
            assert result.stdout.count("started pid=") == 2, result.stdout
            first_record = pid_file.read_text(encoding="utf-8-sig")
            record = json.loads(first_record)
            assert len(record["children"]) == 2
            for child in record["children"]:
                assert child["pid"]
                assert child["start_time"]
        else:
            assert "reusing recorded runtime" in result.stdout, (
                f"run {run_index} did not reuse the recorded stack:\n{result.stdout}"
            )
            assert "started pid=" not in result.stdout, (
                f"run {run_index} started new services:\n{result.stdout}"
            )
            assert pid_file.read_text(encoding="utf-8-sig") == first_record, (
                f"run {run_index} rewrote the runtime record during pure reuse"
            )

    assert len(runtime_state_paths) == 5
    assert len(set(runtime_state_paths)) == 1, "runtime state path differed across runs"
    assert runtime_state_paths[0].lower() == str(pid_file).lower()
    assert list((repo / ".platform_v1_runtime").glob(".platform_v1_runtime")) == [], \
        "a nested .platform_v1_runtime directory was created"

    _assert_ports_reachable(ports)

    down = _run_dev_down(repo, env)
    assert down.returncode == 0, f"dev-down failed:\n{down.stdout}\n{down.stderr}"
    _assert_ports_free(ports)


@requires_windows_powershell
@pytest.mark.parametrize("trailing_separator", [False, True])
def test_desktop_shortcut_passes_spaced_unicode_checkout_to_dev_up(
    tmp_path: Path, trailing_separator: bool,
) -> None:
    # Run the shortcut's real process invocation, without its WinForms startup.
    starter = ROOT / "scripts/windows/Start-Nerelan.ps1"
    repo = tmp_path / "Nerelan repo 启动"
    repo.mkdir()
    dev_up = repo / "dev-up.ps1"
    dev_up.write_text(
        "param([Parameter(Mandatory=$true)][string]$RepoDir,[switch]$OpenOnly)\n"
        "@{script_path=$PSCommandPath; repo_dir=$RepoDir; open_only=[bool]$OpenOnly} | ConvertTo-Json -Compress | "
        "Set-Content -LiteralPath (Join-Path $PSScriptRoot 'received.json') -Encoding UTF8\n",
        encoding="ascii",
    )
    harness = tmp_path / "shortcut-process.ps1"
    harness.write_text(
        r"""
param([string]$Starter, [string]$RepoDir)
$ErrorActionPreference = 'Stop'
$tokens = $null; $errors = $null
$tree = [System.Management.Automation.Language.Parser]::ParseFile(
    $Starter, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw 'Start-Nerelan parse failed' }
$assignment = @($tree.EndBlock.Statements | Where-Object {
    $_ -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $_.Left.Extent.Text -eq '$process' -and
    $_.Right.PipelineElements.Count -eq 1 -and
    $_.Right.PipelineElements[0].GetCommandName() -eq 'Start-Process'
})
if ($assignment.Count -ne 1) { throw 'expected one launcher child invocation' }
$devUp = Join-Path $RepoDir 'dev-up.ps1'
$log = Join-Path $RepoDir 'launcher.log'
. ([scriptblock]::Create($assignment[0].Extent.Text))
$null = $process.Handle
if (-not $process.WaitForExit(15000)) {
    $process.Kill()
    throw 'launcher child timed out'
}
if ($process.ExitCode -ne 0) {
    Get-Content -LiteralPath "$log.err" -ErrorAction SilentlyContinue | Write-Output
    throw "launcher child exited $($process.ExitCode)"
}
""",
        encoding="ascii",
    )
    repo_arg = str(repo) + ("\\" if trailing_separator else "")
    result = subprocess.run(
        [
            _WINDOWS_PS_HOST, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-File", str(harness), str(starter), repo_arg,
        ],
        capture_output=True, text=True, encoding="oem", errors="replace", timeout=30,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    assert json.loads((repo / "received.json").read_text(encoding="utf-8-sig")) == {
        "script_path": str(dev_up), "repo_dir": repo_arg, "open_only": True,
    }


@requires_windows_powershell
def test_desktop_launcher_five_runs_from_spaced_unicode_path(tmp_path: Path) -> None:
    """The real .bat entrypoint must work repeatedly from a realistic Windows path."""
    repo, env, ports = _setup_stub_stack(tmp_path, repo_name="repo space 启动")
    shutil.copy2(DEV_UP, repo / DEV_UP.name)
    shutil.copy2(DEV_DOWN, repo / DEV_DOWN.name)
    shutil.copy2(LAUNCHER, repo / LAUNCHER.name)
    runtime_dir = repo / ".platform_v1_runtime"
    pid_file = runtime_dir / "devup_pids.json"
    first_record: str | None = None

    try:
        for run_index in range(1, 6):
            result = _run_launcher(repo, env, ports)
            combined = result.stdout + result.stderr
            assert result.returncode == 0, (
                f"launcher run {run_index} failed:\nstdout={result.stdout}\n"
                f"stderr={result.stderr}"
            )
            assert "路径中具有非法字符" not in combined
            assert "Illegal characters in path" not in combined

            if run_index == 1:
                assert result.stdout.count("started pid=") == 2, result.stdout
                first_record = pid_file.read_text(encoding="utf-8-sig")
                record = json.loads(first_record)
                assert len(record["children"]) == 2
                assert Path(record["repo_dir"]) == repo.resolve()
                assert Path(record["source_dir"]) == repo.resolve()
                assert "%~dp0" not in record["repo_dir"]
                assert "%~dp0" not in record["source_dir"]
            else:
                assert "reusing recorded runtime" in result.stdout, result.stdout
                assert "started pid=" not in result.stdout, result.stdout
                assert pid_file.read_text(encoding="utf-8-sig") == first_record

        assert runtime_dir.is_dir()
        assert not (runtime_dir / ".platform_v1_runtime").exists()
        _assert_ports_reachable(ports)
    finally:
        if pid_file.exists():
            down = _run_dev_down(repo, env)
            assert down.returncode == 0, (
                f"dev-down failed:\nstdout={down.stdout}\nstderr={down.stderr}"
            )
            _assert_ports_free(ports)


@requires_windows_powershell
def test_dev_up_repairs_partial_stack_by_restarting_it(tmp_path: Path) -> None:
    """One dead owned child must be repaired on the next run with exit 0."""
    repo, env, ports = _setup_stub_stack(tmp_path)
    pid_file = repo / ".platform_v1_runtime" / "devup_pids.json"

    first = _run_dev_up(repo, env, ports)
    assert first.returncode == 0, f"{first.stdout}\n{first.stderr}"
    record_before = json.loads(pid_file.read_text(encoding="utf-8-sig"))
    frontend_entry = next(
        child for child in record_before["children"] if child["name"] == "frontend-vite"
    )
    # Stop only the selected verified fixture tree through the actual script.
    # Preserve the full record and the actual stop result for the dead group.
    pid_file.write_text(json.dumps({**record_before, "children": [frontend_entry]}), encoding="utf-8")
    try:
        stopped = _run_dev_down(repo, env)
        assert stopped.returncode == 0, f"{stopped.stdout}\\n{stopped.stderr}"
        stop_record = json.loads(pid_file.read_text(encoding="utf-8-sig"))
        assert stop_record["children"][0]["outcome"] == "stopped", stop_record
        _assert_ports_free({"frontend": ports["frontend"]})
    finally:
        repaired_record = {**record_before, "children": [
            stop_record["children"][0] if child["name"] == "frontend-vite" else child
            for child in record_before["children"]
        ]}
        pid_file.write_text(json.dumps(repaired_record), encoding="utf-8")

    # Restoring a stale pre-stop record destroys proof; absence alone must refuse.
    pid_file.write_text(json.dumps(record_before), encoding="utf-8")
    try:
        stale = _run_dev_up(repo, env, ports)
        assert stale.returncode == 1, (stale.stdout, stale.stderr)
        assert "root absence does not prove descendants exited" in stale.stderr
        assert json.loads(pid_file.read_text(encoding="utf-8-sig")) == record_before
        desktop = _run_dev_up(repo, env, ports, open_only=True)
        assert desktop.returncode != 0, desktop.stdout + desktop.stderr
        assert "root absence does not prove descendants exited" in desktop.stderr
        assert json.loads(pid_file.read_text(encoding="utf-8-sig")) == record_before
    finally:
        pid_file.write_text(json.dumps(repaired_record), encoding="utf-8")

    second = _run_dev_up(repo, env, ports)
    assert second.returncode == 0, (
        f"repair run failed:\nstdout={second.stdout}\nstderr={second.stderr}"
    )
    assert "repair: stopping recorded child" in second.stdout, second.stdout
    record_after = json.loads(pid_file.read_text(encoding="utf-8-sig"))
    assert record_after != record_before, "runtime record was not rewritten by the repair run"
    assert len(record_after["children"]) == 2

    _assert_ports_reachable(ports)

    down = _run_dev_down(repo, env)
    assert down.returncode == 0, down.stderr
    _assert_ports_free(ports)


@requires_windows_powershell
def test_dev_up_persists_each_group_stop_before_later_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real A shutdown, injected B failure, then actual entrypoint retry."""
    repo, env, ports = _setup_stub_stack(tmp_path)
    pid_file = repo / ".platform_v1_runtime" / "devup_pids.json"
    first = _run_dev_up(repo, env, ports)
    assert first.returncode == 0, (first.stdout, first.stderr)
    before = json.loads(pid_file.read_text(encoding="utf-8-sig"))
    assert [c["name"] for c in before["children"]] == ["combined-trusted-host", "frontend-vite"]

    # Deterministic API failure after A genuinely completes. The production
    # Stop-VerifiedChild, reconciliation and JSON persistence remain unchanged.
    seam = r'''
$script:fixtureStopAttempts = 0
function Stop-OwnedJob([IntPtr]$job) {
  $script:fixtureStopAttempts++
  if ($script:fixtureStopAttempts -eq 2) { throw "fixture second-group stop failure" }
  [NerelanOwnedJob]::Terminate($job)
}
'''
    source = _text(DEV_UP)
    marker = "# Startup state reconciliation:"
    assert source.count(marker) == 1
    injected = repo / "dev-up.ps1"
    injected.write_text(source.replace(marker, seam + "\n" + marker), encoding="utf-8-sig")
    shutil.copy2(DEV_DOWN, repo / DEV_DOWN.name)
    monkeypatch.setattr(sys.modules[__name__], "DEV_UP", injected)
    before["open_code_model"] = "fixture/old-configuration"
    pid_file.write_text(json.dumps(before), encoding="utf-8")
    failed = None
    try:
        failed = _run_dev_up(repo, env, ports)
        assert failed.returncode == 1, (failed.stdout, failed.stderr)
        assert "fixture second-group stop failure" in failed.stderr
        saved = json.loads(pid_file.read_text(encoding="utf-8-sig"))
        # Retain the untouched on-disk failure for baseline/repair evidence.
        (tmp_path / "failed-repair.json").write_text(json.dumps(saved), encoding="utf-8")
        (tmp_path / "failed-repair-output.txt").write_text(failed.stdout + failed.stderr, encoding="utf-8")
        a, b = saved["children"]
        _assert_ports_free({"task": ports["task"], "model": ports["model"]})
        _assert_ports_reachable({"frontend": ports["frontend"]})
        retry = _run_dev_up(repo, env, ports)
        (tmp_path / "retry-output.txt").write_text(retry.stdout + retry.stderr, encoding="utf-8")
        (tmp_path / "retry-result.json").write_text(json.dumps({"exit": retry.returncode}), encoding="utf-8")
        assert a["pid"] == before["children"][0]["pid"] and a["start_time"] == before["children"][0]["start_time"]
        assert a.get("stop_diagnostics", {}).get("completed") is True, saved
        assert a["stop_diagnostics"]["active_remaining"] == 0, saved
        assert b["stop_diagnostics"]["completed"] is False, saved
        assert b["job_name"] == before["children"][1]["job_name"], saved
        assert b["start_time"] == before["children"][1]["start_time"], saved
        # On retry only B remains: its first stop succeeds, then both restart.
        assert retry.returncode == 0, (retry.stdout, retry.stderr)
        assert retry.stdout.count("repair: stopping recorded child") == 1, retry.stdout
        assert retry.stdout.count("started pid=") == 2, retry.stdout
        after = json.loads(pid_file.read_text(encoding="utf-8-sig"))
        assert len(after["children"]) == 2 and after["open_code_model"] != before["open_code_model"], after
        _assert_ports_reachable(ports)
    finally:
        if pid_file.exists():
            current = json.loads(pid_file.read_text(encoding="utf-8-sig"))
            if failed and "stop method=windows_job active_remaining=0" in failed.stdout:
                # In the old failing baseline A was genuinely stopped but lost
                # its receipt. Keep that immutable evidence above; cleanup
                # targets only B or the two new groups, never invents A proof.
                original_a = before["children"][0]
                current["children"] = [c for c in current["children"] if any(
                    c[key] != original_a[key] for key in ("pid", "start_time", "job_name")
                )]
                pid_file.write_text(json.dumps(current), encoding="utf-8")
            cleanup = _run_dev_down(repo, env)
            assert cleanup.returncode == 0, (cleanup.stdout, cleanup.stderr)
        _assert_ports_free(ports)


@requires_windows_powershell
def test_dev_up_invalid_runtime_state_produces_diagnostic_and_fresh_start(tmp_path: Path) -> None:
    """A corrupt record with free ports must warn explicitly and start fresh."""
    repo, env, ports = _setup_stub_stack(tmp_path)
    pid_file = repo / ".platform_v1_runtime" / "devup_pids.json"

    first = _run_dev_up(repo, env, ports)
    assert first.returncode == 0, f"{first.stdout}\n{first.stderr}"
    down = _run_dev_down(repo, env)
    assert down.returncode == 0, down.stderr

    pid_file.write_text("{ this is not a valid devup record", encoding="utf-8")

    second = _run_dev_up(repo, env, ports)
    assert second.returncode == 0, (
        f"fresh start after corrupt record failed:\nstdout={second.stdout}\nstderr={second.stderr}"
    )
    combined = second.stdout + second.stderr
    assert "invalid runtime state" in combined, combined
    assert second.stdout.count("started pid=") == 2, second.stdout

    record = json.loads(pid_file.read_text(encoding="utf-8-sig"))
    assert len(record["children"]) == 2

    _assert_ports_reachable(ports)

    down2 = _run_dev_down(repo, env)
    assert down2.returncode == 0, down2.stderr
    _assert_ports_free(ports)


@requires_windows_powershell
def test_dev_down_rejects_identity_changes_without_stopping_fixture(tmp_path: Path) -> None:
    """Actual script: wrong executable, missing/malformed/old birth time refuse."""
    repo = tmp_path / "identity-repo"
    runtime = repo / ".platform_v1_runtime"
    runtime.mkdir(parents=True)
    pid_file = runtime / "devup_pids.json"
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    try:
        observed = _run_ps(
            f"$p = Get-Process -Id {child.pid}; "
            '@{ exe = [System.IO.Path]::GetFileName($p.MainModule.FileName); '
            'start_time = $p.StartTime.ToString("o") } | ConvertTo-Json -Compress'
        )
        assert observed.returncode == 0, observed.stderr
        identity = json.loads(observed.stdout)
        valid = {"name": "identity-fixture", "pid": child.pid, "wrapped": False,
                 "expected_exe": identity["exe"], "start_time": identity["start_time"]}
        for changes in (
            {"expected_exe": "incorrect-fixture.exe"},
            {"start_time": None},
            {"start_time": "not-a-timestamp"},
            {"start_time": "2000-01-01T00:00:00Z"},
        ):
            entry = {**valid, **changes}
            pid_file.write_text(
                json.dumps({"repo_dir": str(repo), "source_dir": str(repo), "children": [entry]}),
                encoding="utf-8",
            )
            result = _run_dev_down(repo, os.environ.copy())
            assert result.returncode == 1, (changes, result.stdout, result.stderr)
            record = json.loads(pid_file.read_text(encoding="utf-8-sig"))
            assert record["children"][0]["outcome"] == "refused_identity_mismatch", record
            assert record["children"][0]["pid"] == child.pid, record
            assert child.poll() is None, f"refused identity was terminated: {changes}"
        # A separate process is not owned by either recorded wrapper tree.
        stack_dir = tmp_path / "owned-stack"
        stack_dir.mkdir()
        stack_repo, env, ports = _setup_stub_stack(stack_dir)
        try:
            started = _run_dev_up(stack_repo, env, ports)
            assert started.returncode == 0, (started.stdout, started.stderr)
            stopped = _run_dev_down(stack_repo, env)
            assert stopped.returncode == 0, (stopped.stdout, stopped.stderr)
            assert child.poll() is None, "unrelated fixture process was stopped"
            shutdown = json.loads((stack_repo / ".platform_v1_runtime" / "devup_pids.json").read_text(encoding="utf-8-sig"))
            assert all(entry["outcome"] == "stopped" for entry in shutdown["children"]), shutdown
            for entry in shutdown["children"]:
                assert entry["start_time"] and entry["wrapped"], entry
                assert entry["job_name"] and entry["stop_diagnostics"]["completed"], entry
                assert entry["stop_diagnostics"]["active_remaining"] == 0, entry
            _assert_ports_free(ports)
        finally:
            if (stack_repo / ".platform_v1_runtime" / "devup_pids.json").exists():
                cleanup = _run_dev_down(stack_repo, env)
                assert cleanup.returncode == 0, (cleanup.stdout, cleanup.stderr)
    finally:
        # Popen retains the handle of the test-created process; no PID-only kill.
        child.terminate()
        child.wait(timeout=10)


@requires_windows_powershell
@pytest.mark.parametrize("scenario", ["late_child", "root_exited_failure", "legacy", "query_after_termination"])
def test_birth_bound_job_owns_late_children_and_retains_failed_stop(
    tmp_path: Path, scenario: str,
) -> None:
    """Actual native launch/stop, controlled scheduling, no unknown process kills."""
    port = _free_port()
    signal = tmp_path / "spawn"
    child_pid = tmp_path / "child-pid"
    root_exit = tmp_path / "exit-root"
    worker = tmp_path / "worker.py"
    worker.write_text(
        "import pathlib, subprocess, sys, time\n"
        "signal, pid_file, leave = map(pathlib.Path, sys.argv[1:4])\n"
        "while not signal.exists(): time.sleep(.01)\n"
        "p = subprocess.Popen([sys.executable, '-c', "
        "\"import socket,time; s=socket.socket(); s.bind(('127.0.0.1',int(__import__('sys').argv[1]))); s.listen(); time.sleep(90)\", "
        "sys.argv[4]])\n"
        "pid_file.write_text(str(p.pid))\n"
        "while not leave.exists(): time.sleep(.01)\n",
        encoding="utf-8",
    )
    # Single quotes in PS literals must be doubled even in fixture paths.
    def ps(value: object) -> str:
        return "'" + str(value).replace("'", "''") + "'"

    repo = tmp_path / "record"
    runtime = repo / ".platform_v1_runtime"
    runtime.mkdir(parents=True)
    script = tmp_path / "job-case.ps1"
    report = tmp_path / "report.json"
    down_literal = ps(DEV_DOWN)
    failure_runner = tmp_path / "failure-runner.ps1"
    failure_runner.write_text(
        f". {down_literal} -RepoDir {ps(repo)} -FunctionsOnly\n"
        "function Stop-OwnedJob([IntPtr]$job) { throw 'injected terminate failure after root exit' }\n"
        f"$body = Get-Content -LiteralPath {down_literal} -Raw -Encoding UTF8\n"
        "$tail = $body.Substring($body.IndexOf('if (-not (Test-Path -LiteralPath $pidFile))'))\n"
        "Invoke-Expression $tail\n",
        encoding="utf-8-sig",
    )
    common = f"""
$ErrorActionPreference = 'Stop'
. {down_literal} -RepoDir {ps(repo)} -FunctionsOnly
Initialize-OwnedJobType
$launch = [NerelanOwnedJob]::Start({ps(sys.executable)}, ('"' + {ps(worker)} + '" "' + {ps(signal)} + '" "' + {ps(child_pid)} + '" "' + {ps(root_exit)} + '" {port}'), {ps(tmp_path)})
$root = $launch.Process
$record = [pscustomobject]@{{ name='job-fixture'; pid=$root.Id; expected_exe='python.exe'; wrapped=$true; start_time=$root.StartTime.ToString('o'); job_name=$launch.JobName }}
$proof = [ordered]@{{ scenario={ps(scenario)}; job_name=$launch.JobName; root_pid=$root.Id }}
function Spawn-FixtureChild {{
  Set-Content -LiteralPath {ps(signal)} -Value spawn
  $deadline = [datetime]::UtcNow.AddSeconds(10)
  while (-not (Test-Path -LiteralPath {ps(child_pid)})) {{
    if ([datetime]::UtcNow -gt $deadline) {{ throw 'Fixture spawn timeout' }}
    Start-Sleep -Milliseconds 20
  }}
  $script:fixtureChild = Get-Process -Id ([int](Get-Content -LiteralPath {ps(child_pid)}))
  $null = $script:fixtureChild.Handle
  $job = [NerelanOwnedJob]::Open($launch.JobName)
  try {{
    if (-not [NerelanOwnedJob]::Contains($job,$script:fixtureChild)) {{ throw 'Fixture child not job-owned' }}
  }} finally {{ [NerelanOwnedJob]::Close($job) }}
  $tcp = [Net.Sockets.TcpClient]::new()
  try {{
    while (-not $tcp.Connected) {{
      try {{ $tcp.Connect('127.0.0.1',{port}) }} catch {{
        if ([datetime]::UtcNow -gt $deadline) {{ throw }}
        Start-Sleep -Milliseconds 20
      }}
    }}
  }} finally {{ $tcp.Dispose() }}
}}
try {{
"""
    if scenario == "late_child":
        case = """
  function Stop-OwnedJob([IntPtr]$job) {
    # Called after the real Members evidence snapshot: spawn a real late listener.
    Spawn-FixtureChild
    $proof.child_pid = $script:fixtureChild.Id
    $proof.late_was_listening = $true
    [NerelanOwnedJob]::Terminate($job)
  }
  $proof.result = Invoke-OwnedTreeStop $root $record
  $proof.child_exited = $script:fixtureChild.WaitForExit(5000)
"""
    elif scenario == "root_exited_failure":
        case = f"""
  Spawn-FixtureChild
  $proof.child_pid = $script:fixtureChild.Id
  Set-Content -LiteralPath {ps(root_exit)} -Value exit
  if (-not $root.WaitForExit(5000)) {{ throw 'Fixture root did not exit' }}
  [ordered]@{{repo_dir={ps(repo)};source_dir={ps(repo)};children=@($record)}} | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $pidFile -Encoding UTF8
  & {ps(_WINDOWS_PS_HOST)} -NoProfile -ExecutionPolicy Bypass -File {ps(failure_runner)} > {ps(tmp_path / 'failure.log')} 2>&1
  $proof.failed_exit = $LASTEXITCODE
  $saved = Get-Content -LiteralPath $pidFile -Raw -Encoding UTF8 | ConvertFrom-Json
  $proof.failed = $saved.children[0].stop_diagnostics
  $proof.failed_outcome = $saved.children[0].outcome
  $proof.retained_start_time = $saved.children[0].start_time
  $proof.retained_job = $saved.children[0].job_name
  $proof.child_alive_after_failure = -not $script:fixtureChild.HasExited
  & {ps(_WINDOWS_PS_HOST)} -NoProfile -ExecutionPolicy Bypass -File {down_literal} -RepoDir {ps(repo)} > {ps(tmp_path / 'retry.log')} 2>&1
  $proof.retry_exit = $LASTEXITCODE
  $saved = Get-Content -LiteralPath $pidFile -Raw -Encoding UTF8 | ConvertFrom-Json
  $proof.retried = $saved.children[0].stop_diagnostics
  $proof.child_exited = $script:fixtureChild.WaitForExit(5000)
"""
    elif scenario == "query_after_termination":
        case = """
  $script:queries = 0
  function Get-OwnedJobActiveCount([IntPtr]$job) {
    $script:queries++
    if ($script:queries -gt 1) { throw 'injected query failure after termination' }
    return [NerelanOwnedJob]::Active($job)
  }
  $proof.failed = Invoke-OwnedTreeStop $root $record
  $proof.root_exited = $root.WaitForExit(5000)
  $record | Add-Member -NotePropertyName stop_diagnostics -NotePropertyValue $proof.failed
  function Get-OwnedJobActiveCount([IntPtr]$job) { [NerelanOwnedJob]::Active($job) }
  $proof.retried = Invoke-OwnedTreeStop $null $record
"""
    else:
        case = """
  $unbound = $record.PSObject.Copy()
  $unbound.job_name = $null
  $proof.legacy = Invoke-OwnedTreeStop $root $unbound
  $proof.root_alive_after_refusal = -not $root.HasExited
  # A stale snapshot injection must never establish kill authority.
  Add-Type 'public static class NerelanProcessParents { public static System.Collections.Generic.Dictionary<int,int> Snapshot() { throw new System.Exception("snapshot must not be used"); } }'
  try { $null = Get-OwnedProcessTree $root; throw 'unsafe ancestry accepted' }
  catch { $proof.snapshot_refusal = $_.Exception.Message }
  $wrong = $record.PSObject.Copy()
  $wrong.job_name = $wrong.job_name -replace '-[0-9]+-', '-1-'
  $proof.wrong_binding = Invoke-OwnedTreeStop $root $wrong
  $proof.root_alive_after_wrong_binding = -not $root.HasExited
  $proof.result = Invoke-OwnedTreeStop $root $record
"""
    final = f"""
}} finally {{
  # Cleanup is the launcher's exact birth-bound job, never a raw PID tree.
  $completed = if ($proof.retried) {{ $proof.retried }} else {{ $proof.result }}
  if ($completed -and $completed.completed) {{ $record | Add-Member -NotePropertyName stop_diagnostics -NotePropertyValue $completed -Force }}
  $cleanup = Invoke-OwnedTreeStop $null $record
  $proof.cleanup = $cleanup
  $proof | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath {ps(report)} -Encoding UTF8
  if ($script:fixtureChild) {{ $script:fixtureChild.Dispose() }}
  $root.Dispose()
}}
"""
    script.write_text(common + case + final, encoding="utf-8-sig")
    result = subprocess.run(
        [_WINDOWS_PS_HOST, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        capture_output=True, text=True, timeout=45,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    observed = json.loads(report.read_text(encoding="utf-8-sig"))
    if scenario != "query_after_termination":
        assert observed["cleanup"]["completed"], observed
    if scenario == "late_child":
        assert observed["late_was_listening"] and observed["child_exited"], observed
        assert observed["result"]["completed"], observed
        assert observed["result"]["active_remaining"] == 0, observed
        assert observed["child_pid"] not in {m["pid"] for m in observed["result"]["members_before"]}, observed
    elif scenario == "root_exited_failure":
        assert observed["failed_exit"] == 1 and observed["failed_outcome"] == "stop_failed", observed
        assert observed["retained_start_time"] and observed["retained_job"] == observed["job_name"], observed
        assert not observed["failed"]["completed"], observed
        assert "injected terminate failure" in observed["failed"]["error"], observed
        assert observed["failed"]["job_name"] == observed["job_name"], observed
        assert observed["failed"]["root_start_time"], observed
        assert observed["child_pid"] in {m["pid"] for m in observed["failed"]["members_before"]}, observed
        assert observed["failed"]["active_remaining"] > 0 and observed["child_alive_after_failure"], observed
        assert observed["retry_exit"] == 0 and observed["retried"]["completed"] and observed["child_exited"], observed
    elif scenario == "query_after_termination":
        assert observed["root_exited"] and not observed["failed"]["completed"], observed
        assert observed["failed"]["termination_requested"] and observed["failed"]["members_before"], observed
        assert "query failure" in observed["failed"]["error"], observed
        assert not observed["retried"]["completed"] and observed["retried"]["error"], observed
    else:
        assert not observed["legacy"]["completed"] and not observed["legacy"]["termination_requested"], observed
        assert observed["root_alive_after_refusal"] and observed["root_alive_after_wrong_binding"], observed
        assert "do not establish" in observed["snapshot_refusal"], observed
        assert not observed["wrong_binding"]["completed"], observed
        assert observed["result"]["completed"], observed
    _assert_ports_free({"fixture": port})


_KEEPER_REUSE_PS = r'''
param([string]$DownScript,[string]$UpScript,[string]$Repo,[string]$HostExe,[int]$FrontendPort,[int]$TaskPort,[int]$ModelPort)
$ErrorActionPreference='Stop'
. $DownScript -RepoDir $Repo -FunctionsOnly
Initialize-OwnedJobType
$originalRaw=Get-Content -Raw -Encoding UTF8 $pidFile
$original=$originalRaw|ConvertFrom-Json
$original|ConvertTo-Json -Depth 10|Set-Content (Join-Path $Repo 'original-record.json') -Encoding utf8
$a=$original.children[0];$b=$original.children[1]
$job=[NerelanOwnedJob]::Open($a.job_name)
$guards=[Collections.Generic.List[Diagnostics.Process]]::new()
$proof=[ordered]@{host=$PSVersionTable.PSVersion.ToString();fixture=$Repo;original=$original;members=@()}
try{
 foreach($m in [NerelanOwnedJob]::Members($job)){
  $p=Get-Process -Id $m.pid -ErrorAction Stop
  $null=$p.Handle
  if(-not [NerelanOwnedJob]::Contains($job,$p) -or $p.MainModule.FileName -ne $m.executable -or [NerelanOwnedJob]::Creation($p) -ne ([datetime]::Parse($m.start_time)).ToUniversalTime().ToFileTimeUtc()){throw 'Ambiguous member'}
  $guards.Add($p);$proof.members+=@{pid=$p.Id;exe=$m.executable;start_time=$m.start_time;job_member=$true}
 }
 # The dedicated keeper is a launcher's direct child, not a child of the cmd root.
 Add-Type -TypeDefinition @'
using System;using System.Runtime.InteropServices;
public static class ParentForKeeper {
 [StructLayout(LayoutKind.Sequential)] struct B{public IntPtr a,b,c,d,pid,parent;}
 [DllImport("ntdll.dll")]static extern int NtQueryInformationProcess(IntPtr p,int c,out B b,int n,out int r);
 public static long Parent(IntPtr p){B b;int r;if(NtQueryInformationProcess(p,0,out b,Marshal.SizeOf(typeof(B)),out r)!=0)throw new Exception("Parent unreadable");return b.parent.ToInt64();}
}
'@
 $keepers=@($guards|Where-Object {$_.MainModule.FileName -ieq (Join-Path $env:SystemRoot 'System32/WindowsPowerShell/v1.0/powershell.exe') -and [ParentForKeeper]::Parent($_.Handle) -ne $a.pid})
 if($keepers.Count -ne 1){throw 'Keeper not unique'}
 $proof.keeper_pid=$keepers[0].Id
 $proof.keeper_parent=[ParentForKeeper]::Parent($keepers[0].Handle)
 $keepers[0].Kill();if(-not $keepers[0].WaitForExit(5000)){throw 'Keeper not exited'}
 [NerelanOwnedJob]::Close($job);$job=[IntPtr]::Zero
 $probe=[NerelanOwnedJob]::Open($a.job_name);$proof.native_job_missing=($probe -eq [IntPtr]::Zero)
 if($probe -ne [IntPtr]::Zero){[NerelanOwnedJob]::Close($probe);throw 'Missing job fixture not established'}
 # No runtime record injection: invoke the actual entrypoint against unchanged state.
 $ErrorActionPreference='Continue'
 $output=& $HostExe -NoProfile -File $UpScript -RepoDir $Repo -SourceDir $Repo -FrontendPort $FrontendPort -TaskApiPort $TaskPort -ModelControlPort $ModelPort -NoBrowser 2>&1
 $ErrorActionPreference='Stop'
 $proof.rc=$LASTEXITCODE;$proof.output=@($output|ForEach-Object {$_.ToString()})
 $after=Get-Content -Raw -Encoding UTF8 $pidFile|ConvertFrom-Json
 $proof.record_job_unchanged=((Get-Content -Raw -Encoding UTF8 $pidFile) -ceq $originalRaw)
 $proof.failclosed=($proof.rc -ne 0 -and (@($proof.output|Where-Object {$_ -match 'reusing recorded runtime'}).Count -eq 0))
}finally{
 if($job -ne [IntPtr]::Zero){[NerelanOwnedJob]::Close($job)}
 # A has lost its job; cleanup uses only exact handles verified before the fault.
 foreach($p in $guards){if(-not $p.HasExited){$p.Kill();if(-not $p.WaitForExit(5000)){throw 'A cleanup incomplete'}}}
 $proof.A_cleanup=@($guards|ForEach-Object {@{pid=$_.Id;exited=$_.HasExited}})
 foreach($p in $guards){$p.Dispose()}
 # A evidence is preserved above. B still has its original exact job binding.
 $cleanupState=[ordered]@{repo_dir=$original.repo_dir;source_dir=$original.source_dir;children=@($b)}
 $cleanupState|ConvertTo-Json -Depth 10|Set-Content -LiteralPath $pidFile -Encoding utf8
 $out=& $HostExe -NoProfile -File $DownScript -RepoDir $Repo 2>&1
 $proof.B_cleanup_rc=$LASTEXITCODE
 if($proof.B_cleanup_rc -ne 0){throw 'B cleanup failed'}
 $proof|ConvertTo-Json -Depth 12|Set-Content (Join-Path $Repo 'keeper-reuse-report.json') -Encoding utf8
}
$proof|ConvertTo-Json -Depth 12
if(-not $proof.failclosed){exit 1}

'''


@requires_windows_powershell
def test_dev_up_refuses_reuse_after_real_keeper_exit(tmp_path: Path) -> None:
    """Keep the runtime record unchanged; remove the actual known keeper."""
    repo, env, ports = _setup_stub_stack(tmp_path)
    started = _run_dev_up(repo, env, ports)
    assert started.returncode == 0, (started.stdout, started.stderr)
    harness = tmp_path / "keeper-reuse.ps1"
    harness.write_text(_KEEPER_REUSE_PS, encoding="utf-8-sig")
    result = subprocess.run(
        [_WINDOWS_PS_HOST, "-NoProfile", "-File", str(harness),
         "-DownScript", str(DEV_DOWN), "-UpScript", str(DEV_UP),
         "-Repo", str(repo), "-HostExe", _WINDOWS_PS_HOST,
         "-FrontendPort", str(ports["frontend"]),
         "-TaskPort", str(ports["task"]), "-ModelPort", str(ports["model"])],
        env=env, capture_output=True, text=True, timeout=60,
    )
    proof = json.loads((repo / "keeper-reuse-report.json").read_text(encoding="utf-8-sig"))
    assert proof["native_job_missing"] and proof["record_job_unchanged"], proof
    assert proof["rc"] != 0 and proof["failclosed"], proof
    assert proof["B_cleanup_rc"] == 0, proof
    assert all(member["exited"] for member in proof["A_cleanup"]), proof
    assert result.returncode == 0, (result.stdout, result.stderr)
    _assert_ports_free(ports)


def test_trusted_client_wait_outlasts_a_slow_startup_sweep_but_not_a_dead_host() -> None:
    # 2026-11-19: the host opened the client ~70 s after start (startup sweep repaired a
    # parked review); a fixed 30 s wait failed closed and left no host at all.
    assert "[int]$TrustedClientReadySeconds = 240" in _DEV_UP
    assert "[ValidateRange(30, 1800)]" in _DEV_UP
    assert "$clientAttempt -lt 120" not in _DEV_UP
    loop = _DEV_UP[_DEV_UP.index("$clientDeadline = "):_DEV_UP.index("trusted client did not become ready within")]
    assert "AddSeconds($TrustedClientReadySeconds)" in loop
    assert "Test-TrustedClientReady" in loop
    # A host that died is reported at once instead of after the whole wait.
    assert "if ($combinedProc.HasExited)" in loop


@requires_windows_powershell
def test_initial_daily_client_exit_does_not_break_warm_reuse():
    script = r"""
$ErrorActionPreference = 'Stop'
$tree = [Management.Automation.Language.Parser]::ParseFile('__FILE__', [ref]$null, [ref]$null)
$fn = $tree.Find({ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and
                   $n.Name -eq 'Test-TrustedClientReady' }, $true)
. ([scriptblock]::Create($fn.Extent.Text))
function Resolve-TrustedClientMetadataPath($id) { return 'local-test' }
function Get-Content { return ($script:meta | ConvertTo-Json) }
$env:VITE_NERELAN_DAILY_SHA = 'a' * 40
$meta = @{ client_reopen_id='this'; client_ui_enabled=$true; client_ui_ready=$false }
$state = @{ exited=$false }
if (Test-TrustedClientReady 'this' $state) { throw 'missing is not ready' }
if ($state.exited) { throw 'incomplete receipt' }
$meta.client_process_pid = $null
if (Test-TrustedClientReady 'other' $state) { throw 'foreign receipt' }
if ($state.exited) { throw 'another launch' }
if (Test-TrustedClientReady 'this') { throw 'warm reuse still needs a live client' }
if (Test-TrustedClientReady 'this' $state) { throw 'no process' }
if (!$state.exited) { throw 'this launch closed' }
""".replace("__FILE__", str(DEV_UP).replace("'", "''"))
    result = _run_ps(script, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
