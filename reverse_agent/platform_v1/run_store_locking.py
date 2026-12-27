"""Shared TaskStore locking primitive; independent of the store and its mixins."""

from functools import wraps


def _with_store_lock(method):
    """Serialize one shared SQLite connection without covering executors.

    Durable helpers are private entry points called directly by
    ``DurableExecutionService``. They must obey the same TaskStore-owned
    connection boundary as public methods. The lock is re-entrant because
    fenced helpers intentionally call other locked store methods after their
    transaction commits.
    """

    @wraps(method)
    def locked(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return locked
