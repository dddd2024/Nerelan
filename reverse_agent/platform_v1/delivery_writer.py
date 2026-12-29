"""Host-local exclusion for cooperating Save and explicit recovery writers."""
from contextlib import contextmanager
import errno
import hashlib
import os
from pathlib import Path
import sqlite3
import stat

from ..local_file_lock import acquire_exclusive
from .run_store import TaskStoreError


def _marker(store, task_id):
    # Only host-owned, stable on-disk TaskStore databases. SQLite resolves
    # relative paths when opened, even if the process subsequently changes cwd.
    with store._lock:
        db = next((r["file"] for r in store._conn.execute("PRAGMA database_list")
                   if r["name"] == "main"), "")
        if not store._conn.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone():
            raise TaskStoreError(f"task_not_found:{task_id}")
    if not db or not Path(db).is_absolute():
        raise ValueError("no durable database")
    path = Path(db).resolve(strict=True)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino:
        raise ValueError("ambiguous database")
    key = hashlib.sha256(f"{info.st_dev}:{info.st_ino}:{task_id}".encode()).hexdigest()
    return path.with_name(f".delivery-{key}.lock")


def _regular(info):
    return (stat.S_ISREG(info.st_mode) and info.st_ino and info.st_nlink == 1
            and not getattr(info, "st_file_attributes", 0) & 0x400
            and (os.name == "nt" or (not info.st_mode & 0o077 and info.st_uid == os.geteuid())))


def _open_marker(marker, create):
    try:
        before = marker.lstat()
    except FileNotFoundError:
        before = None
    if before is not None and not _regular(before):
        raise ValueError("unsafe lock")
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    if before is None and create:
        flags |= os.O_CREAT | os.O_EXCL
    fd = os.open(marker, flags, 0o600)
    try:
        current = marker.lstat()
        if (os.get_inheritable(fd) or not _regular(current)
                or not os.path.samestat(os.fstat(fd), current)
                or (before is not None and not os.path.samestat(before, current))):
            raise ValueError("unsafe lock")
        # Never initialize an existing marker, including on a recovery open.
        if flags & os.O_EXCL:
            if os.write(fd, os.urandom(32)) != 32:
                raise ValueError("incomplete marker")
            os.fsync(fd)
        if os.fstat(fd).st_size != 32:
            raise ValueError("invalid marker")
        return os.fdopen(fd, "r+b")
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def delivery_writer(store, task_id, *, create=True):
    """Yield (refusal, binding). Never unlink, even after a crash."""
    unavailable = "local_delivery_lock_unavailable"
    try:
        marker = _marker(store, task_id)
        handle = _open_marker(marker, create)
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        yield unavailable, None
        return
    with handle:
        try:
            acquire_exclusive(handle)
        except OSError as exc:
            yield ("local_delivery_in_progress" if exc.errno in (errno.EACCES, errno.EAGAIN)
                   else unavailable), None
            return
        try:
            info = marker.lstat()
            handle.seek(0)
            nonce = handle.read(33)
            if (not _regular(info) or not os.path.samestat(os.fstat(handle.fileno()), info)
                    or len(nonce) != 32):
                raise ValueError("changed marker")
            identity = hashlib.sha256(f"{info.st_dev}:{info.st_ino}:".encode() + nonce).hexdigest()
            binding = f"v1:{marker.stem.removeprefix('.delivery-')}:{identity}"
        except (OSError, ValueError):
            yield unavailable, None
            return
        yield "", binding


@contextmanager
def pending_writer(store, task_id, *, recovery=False):
    """Read-only prerequisite, never authorization. Keep held throughout inspection."""
    from .delivery_intent import inspect_publication

    with delivery_writer(store, task_id, create=False) as (error, binding):
        if error:
            yield error
            return
        stage, doc = inspect_publication(store, store.get_task(task_id))
        allowed = {"HEAD_PUBLISHED", "RECORDED"} if recovery else {"HEAD_PUBLISHED"}
        if stage not in allowed or not doc or doc.get("writer") != binding:
            yield "delivery_writer_unverified"
            return
        yield ""
