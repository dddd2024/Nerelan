from pathlib import Path
import subprocess
import sys
import time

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
@pytest.mark.parametrize(
    ("batch", "expected_code"),
    [
        (b"if exist STOP exit /b 0\r\nexit /b 91\r\n", 0),
        (b"echo launcher diagnostic>&2\r\nexit /b 17\r\n", 17),
    ],
)
def test_native_research_driver_preserves_exit_when_log_is_unavailable(tmp_path, batch, expected_code):
    runner = Path(__file__).resolve().parents[2] / "scripts" / "windows" / "run_native_research_driver.py"
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    launcher = tmp_path / "start-driver.cmd"
    launcher.write_bytes(b"@echo off\r\n" + batch)
    (tmp_path / "STOP").touch()
    (tmp_path / "driver.out.log").mkdir()

    result = subprocess.run([str(pythonw), str(runner), str(launcher)], timeout=10, check=False)

    assert result.returncode == expected_code


@pytest.mark.skipif(sys.platform != "win32", reason="Windows scheduled launcher")
def test_native_research_launcher_exits_while_driver_keeps_running(tmp_path, monkeypatch):
    runner = Path(__file__).resolve().parents[2] / "scripts" / "windows" / "run_native_research_driver.py"
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    monkeypatch.setenv("NERELAN_TEST_PYTHONW", str(pythonw))
    launcher = tmp_path / "start-driver.cmd"
    launcher.write_bytes(
        b"@echo off\r\n"
        b'start "" /b "%NERELAN_TEST_PYTHONW%" driver.py >> driver.out.log 2>&1\r\n'
    )
    (tmp_path / "driver.py").write_text(
        "from pathlib import Path\n"
        "import time\n"
        "for _ in range(100):\n"
        "    if Path('release').exists():\n"
        "        Path('finished').touch()\n"
        "        break\n"
        "    time.sleep(0.1)\n",
        encoding="utf-8",
    )
    finished = tmp_path / "finished"
    try:
        result = subprocess.run([str(pythonw), str(runner), str(launcher)], timeout=6, check=False)
        assert result.returncode == 0
        assert not finished.exists()
    finally:
        (tmp_path / "release").touch()
    deadline = time.monotonic() + 6
    while not finished.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert finished.exists()
