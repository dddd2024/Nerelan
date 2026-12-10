"""Run the scheduled native research launcher without creating a console."""

import os
from pathlib import Path
import subprocess
import sys


def main(launcher: Path) -> int:
    cmd = Path(os.environ["SystemRoot"], "System32", "cmd.exe")
    try:
        # A fixed relative path avoids both command-string path expansion and PATH lookup.
        result = subprocess.run(
            [str(cmd), "/d", "/c", r".\start-driver.cmd"],
            cwd=launcher.parent,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW,
            check=False,
        )
        output, exit_code = result.stdout, result.returncode
    except OSError as exc:
        output, exit_code = f"Unable to start the native research launcher: {exc}\n".encode("utf-8"), 1

    # The launcher owns the driver's redirection. Append launcher diagnostics
    # after it exits, and keep the silent STOP path independent of the log.
    if output:
        with launcher.with_name("driver.out.log").open("ab") as log:
            log.write(output)
    return exit_code


if __name__ == "__main__":
    if len(sys.argv) != 2 or Path(sys.argv[1]).name.lower() != "start-driver.cmd":
        sys.exit(2)
    sys.exit(main(Path(sys.argv[1])))
