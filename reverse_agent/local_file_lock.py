"""Portable nonblocking exclusive ownership of an open local file."""

from __future__ import annotations

import os
from typing import BinaryIO


def acquire_exclusive(handle: BinaryIO) -> None:
    """Hold the OS lock until the caller closes this non-inheritable handle."""
    if os.name == "nt":
        import msvcrt

        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
