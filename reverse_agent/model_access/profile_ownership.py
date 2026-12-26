"""Single writer for the durable model configuration files in one directory."""

from __future__ import annotations

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import stat
from threading import Lock, local

from ..local_file_lock import acquire_exclusive


class ProfileWriterUnavailable(ValueError):
    """The configuration cannot safely be written by this instance."""


class ProfileDirectoryWriter:
    """Sealing refuses new writes; active writes keep the OS lock while draining."""

    def __init__(self, state_path: str | Path) -> None:
        self.root = Path(state_path).resolve().parent
        self.root.mkdir(parents=True, exist_ok=True)
        marker = self.root / ".model-setup-writer.lock"
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        # On Windows, where O_NOFOLLOW is absent, reject existing reparse points.
        try:
            before = marker.lstat()
        except FileNotFoundError:
            before = None
        if before is not None and (not stat.S_ISREG(before.st_mode)
                                   or getattr(before, "st_file_attributes", 0) & 0x400):
            raise ProfileWriterUnavailable("model_configuration_lock_unsafe")
        try:
            fd = os.open(marker, flags, 0o600)
        except OSError as exc:
            raise ProfileWriterUnavailable("model_configuration_lock_unavailable") from exc
        self._handle = os.fdopen(fd, "r+b")
        try:
            info = os.fstat(self._handle.fileno())
            current = marker.lstat()
            if (not stat.S_ISREG(info.st_mode) or not os.path.samestat(info, current)
                    or getattr(current, "st_file_attributes", 0) & 0x400
                    or (os.name != "nt" and (info.st_mode & 0o077 or info.st_uid != os.geteuid()))):
                raise ProfileWriterUnavailable("model_configuration_lock_unsafe")
            acquire_exclusive(self._handle)
        except BaseException as exc:
            self._handle.close()
            if not isinstance(exc, OSError):
                raise
            reason = ("model_configuration_in_use"
                      if exc.errno in {errno.EACCES, errno.EAGAIN} else "model_configuration_lock_unavailable")
            raise ProfileWriterUnavailable(reason) from exc
        self._lock = Lock()
        self._nested = local()
        self._writes = 0
        self._sealed = False
        self._released = False

    def __enter__(self) -> ProfileDirectoryWriter:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @contextmanager
    def activity(self):
        """Track a producer's lifetime separately from an admitted mutation."""
        with self._lock:
            if self._sealed:
                raise ProfileWriterUnavailable("model_configuration_writer_stopped")
            self._writes += 1
        try:
            yield
        finally:
            with self._lock:
                self._writes -= 1
                self._close_if_drained()

    @contextmanager
    def write(self):
        # Nested mutations on the same thread may finish after sealing, but a
        # request that has not reached its first mutation cannot start one.
        if getattr(self._nested, "writing", False):
            yield
            return
        with self.activity():
            self._nested.writing = True
            try:
                yield
            finally:
                self._nested.writing = False

    @property
    def sealed(self) -> bool:
        with self._lock:
            return self._sealed

    @property
    def drained(self) -> bool:
        with self._lock:
            return self._handle.closed

    def seal(self) -> None:
        """Refuse new writes immediately, but retain ownership during shutdown."""
        with self._lock:
            self._sealed = True

    def close(self) -> None:
        with self._lock:
            self._sealed = self._released = True
            self._close_if_drained()

    def _close_if_drained(self) -> None:
        if self._released and not self._writes:
            self._handle.close()


def track_profile_handler(handler, writer: ProfileDirectoryWriter | None):
    """A handler is attached to its server's writer generation, never a successor."""
    if writer is None:
        return handler

    class OwnedHandler(handler):
        def handle(self):
            try:
                with writer.activity():
                    super().handle()
            except ProfileWriterUnavailable:
                # The old socket was selected after its owner was sealed.
                # No request data, profile mutation or session work ran.
                return

    return OwnedHandler
