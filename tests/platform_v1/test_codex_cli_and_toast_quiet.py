from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from reverse_agent.platform_v1 import codex_executor
from reverse_agent.platform_v1.task_runtime import ExecutorRuntimeError
from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost


def _make_npm_codex(root: Path, arch: str = "x64") -> tuple[Path, Path]:
    shim = root / "codex.cmd"
    shim.write_text("@echo off\n", encoding="utf-8")
    native = (
        root
        / "node_modules"
        / "@openai"
        / "codex"
        / "node_modules"
        / "@openai"
        / f"codex-win32-{arch}"
        / "vendor"
        / "x86_64-pc-windows-msvc"
        / "bin"
        / "codex.exe"
    )
    native.parent.mkdir(parents=True, exist_ok=True)
    native.write_bytes(b"")
    return shim, native


def _make_standalone_codex(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    exe = root / "codex.exe"
    exe.write_bytes(b"")
    return exe


@pytest.mark.skipif(os.name != "nt", reason="Windows PATH resolution test")
def test_resolve_codex_cli_respects_path_order_npm_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    npm_dir = tmp_path / "npm"
    standalone_dir = tmp_path / "standalone"
    npm_dir.mkdir()
    _, npm_native = _make_npm_codex(npm_dir)
    _make_standalone_codex(standalone_dir)

    monkeypatch.delenv("REVERSE_AGENT_CODEX_EXE", raising=False)
    monkeypatch.setenv("PATH", f"{npm_dir}{os.pathsep}{standalone_dir}")

    assert codex_executor.resolve_codex_cli() == str(npm_native.resolve())


@pytest.mark.skipif(os.name != "nt", reason="Windows PATH resolution test")
def test_resolve_codex_cli_respects_path_order_standalone_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    npm_dir = tmp_path / "npm"
    standalone_dir = tmp_path / "standalone"
    npm_dir.mkdir()
    _make_npm_codex(npm_dir)
    standalone_exe = _make_standalone_codex(standalone_dir)

    monkeypatch.delenv("REVERSE_AGENT_CODEX_EXE", raising=False)
    monkeypatch.setenv("PATH", f"{standalone_dir}{os.pathsep}{npm_dir}")

    assert codex_executor.resolve_codex_cli() == str(standalone_exe.resolve())


@pytest.mark.skipif(os.name != "nt", reason="Windows PATH resolution test")
def test_resolve_codex_cli_skips_non_npm_cmd_shim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_dir = tmp_path / "fake"
    standalone_dir = tmp_path / "standalone"
    fake_dir.mkdir()
    (fake_dir / "codex.cmd").write_text("@echo off\n", encoding="utf-8")
    standalone_exe = _make_standalone_codex(standalone_dir)

    monkeypatch.delenv("REVERSE_AGENT_CODEX_EXE", raising=False)
    monkeypatch.setenv("PATH", f"{fake_dir}{os.pathsep}{standalone_dir}")

    assert codex_executor.resolve_codex_cli() == str(standalone_exe.resolve())


@pytest.mark.skipif(os.name != "nt", reason="Windows explicit native exe check")
def test_resolve_codex_cli_explicit_cmd_still_rejected(tmp_path: Path) -> None:
    shim, _ = _make_npm_codex(tmp_path)
    with pytest.raises(ExecutorRuntimeError, match="codex_cli_requires_native_executable"):
        codex_executor.resolve_codex_cli(str(shim))


def test_build_pool_monitor_disables_alert_notify_toast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REVERSE_AGENT_MULTI_ACCOUNT_ALERT_NOTIFY", "toast")
    monkeypatch.delenv("REVERSE_AGENT_MULTI_ACCOUNT_ENABLED", raising=False)
    host = object.__new__(CombinedTrustedHost)
    host._pool_snapshot = lambda: {}
    host._goal_account_status_provider = lambda: []
    host._pool_runtime_status = lambda: {}
    host._weekly_pace_policy = lambda: {}
    host._routing_reset_signal = lambda: None
    host._recent_quota_resets = lambda: []
    host._run_health_audit = lambda: None

    with patch("reverse_agent.platform_v1.multi_account.pool_monitor.PoolMonitor") as mock_pm:
        host._build_pool_monitor()
        kwargs = mock_pm.call_args.kwargs
        assert kwargs["config"].alert_notify == ""
