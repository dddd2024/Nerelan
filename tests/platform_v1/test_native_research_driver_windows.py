from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.skipif(sys.platform != "win32", reason="Windows scheduled launcher")
def test_native_research_driver_preserves_output_and_exit_status(tmp_path, monkeypatch):
    runner = Path(__file__).resolve().parents[2] / "scripts" / "windows" / "run_native_research_driver.py"
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    assert pythonw.is_file()
    workdir = tmp_path / "native driver & state"
    workdir.mkdir()
    launcher = workdir / "start-driver.cmd"
    launcher.write_bytes(
        b"@echo off\r\n"
        b"if not exist marker.txt exit /b 91\r\n"
        b"cmd.exe /d /c echo driver output>>driver.out.log 2>&1\r\n"
        b"echo launcher stdout\r\n"
        b"echo launcher stderr>&2\r\n"
        b"exit /b 17\r\n"
    )
    (workdir / "marker.txt").touch()
    log = workdir / "driver.out.log"
    log.write_bytes(b"previous run\r\n")
    monkeypatch.setenv("NoDefaultCurrentDirectoryInExePath", "1")

    result = subprocess.run([str(pythonw), str(runner), str(launcher)], timeout=10, check=False)

    assert result.returncode == 17
    assert log.read_bytes().splitlines() == [
        b"previous run", b"driver output", b"launcher stdout", b"launcher stderr"
    ]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows scheduled launcher")
def test_native_research_driver_honors_stop_without_opening_log(tmp_path):
    runner = Path(__file__).resolve().parents[2] / "scripts" / "windows" / "run_native_research_driver.py"
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    launcher = tmp_path / "start-driver.cmd"
    launcher.write_bytes(b"@echo off\r\nif exist STOP exit /b 0\r\nexit /b 91\r\n")
    (tmp_path / "STOP").touch()
    (tmp_path / "driver.out.log").mkdir()

    result = subprocess.run([str(pythonw), str(runner), str(launcher)], timeout=10, check=False)

    assert result.returncode == 0
