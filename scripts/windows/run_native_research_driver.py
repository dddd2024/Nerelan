"""Run the scheduled native research launcher without creating a console."""

import os
from pathlib import Path
import subprocess
import sys


def main(launcher: Path) -> int:
    launcher = launcher.resolve()
    cmd = Path(os.environ["SystemRoot"], "System32", "cmd.exe")
    with launcher.with_name("driver.out.log").open("ab", buffering=0) as log:
        try:
            # The fixed filename is relative to cwd, so directory characters
            # never enter cmd's command string.
            result = subprocess.run(
                [str(cmd), "/d", "/c", "start-driver.cmd"],
                cwd=launcher.parent,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW,
                check=False,
            )
        except OSError as exc:
            log.write(f"Unable to start the native research launcher: {exc}\n".encode("utf-8"))
            return 1
    return result.returncode


if __name__ == "__main__":
    if len(sys.argv) != 2 or Path(sys.argv[1]).name.lower() != "start-driver.cmd":
        sys.exit(2)
    sys.exit(main(Path(sys.argv[1])))
