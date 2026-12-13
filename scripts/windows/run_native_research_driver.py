"""Run the scheduled native research launcher without creating a console."""

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryFile


def main(launcher: Path) -> int:
    cmd = Path(os.environ["SystemRoot"], "System32", "cmd.exe")
    # START /B can pass an inherited output handle to the live research process.
    # A temporary file lets the task return when cmd exits even if the handle survives.
    with TemporaryFile() as capture:
        try:
            # A fixed relative path avoids command-string expansion and PATH lookup.
            result = subprocess.run(
                [str(cmd), "/d", "/c", r".\start-driver.cmd"],
                cwd=launcher.parent,
                stdin=subprocess.DEVNULL,
                stdout=capture,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW,
                check=False,
            )
            capture.seek(0)
            output, exit_code = capture.read(), result.returncode
        except OSError as exc:
            output, exit_code = f"Unable to start the native research launcher: {exc}\n".encode("utf-8"), 1

    # The launcher owns the driver's redirection. Append launcher diagnostics
    # after it exits, and keep the silent STOP path independent of the log.
    if output:
        try:
            with launcher.with_name("driver.out.log").open("ab") as log:
                log.write(output)
        except OSError as exc:
            if sys.stderr is not None:
                print(f"Unable to append native research launcher output: {exc}", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    if len(sys.argv) != 2 or Path(sys.argv[1]).name.lower() != "start-driver.cmd":
        sys.exit(2)
    sys.exit(main(Path(sys.argv[1])))
