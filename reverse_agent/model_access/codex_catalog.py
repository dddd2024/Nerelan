"""List the models offered by the installed Codex client's ChatGPT account."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from typing import Any

from ..platform_v1.codex_executor import _new_job, codex_child_env, resolve_codex_cli, validate_codex_model
from ..platform_v1.native_quota import stop_and_confirm
from ..platform_v1.task_runtime import ExecutorRuntimeError

MAX_FRAME = 256 * 1024


def list_chatgpt_models(*, timeout: float = 8, exe: str | None = None, prefer_default: bool = False) -> list[str] | None:
    """Read through the native app-server. An unusable observation returns None."""
    deadline = time.monotonic() + timeout
    job = proc = reader = None
    owns_tree = cleanup_confirmed = False
    models = None
    try:
        cli = resolve_codex_cli(exe)
        job = _new_job()
        proc = subprocess.Popen(
            [cli, "app-server", "--stdio"], env=codex_child_env(os.environ),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=job is None,
            creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW | 4) if job else 0,
        )
        if job is not None:
            job.attach_and_resume(proc)
        owns_tree = True
        lines: queue.Queue[bytes | None] = queue.Queue(maxsize=64)
        reader = threading.Thread(target=_read_frames, args=(proc, lines),
                                  name="nerelan-codex-catalog-read", daemon=True)
        reader.start()
        models = _list_models(proc, deadline, lines, prefer_default=prefer_default)
    except (ExecutorRuntimeError, OSError, ValueError, queue.Empty):
        pass
    finally:
        try:
            if proc is not None:
                if owns_tree:
                    cleanup_confirmed = stop_and_confirm(proc, job)
                else:
                    # Windows attachment failed before the suspended child
                    # could start. Kill the direct child and discard the read.
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            pass
        finally:
            if job is not None:
                job.close()
            if reader is not None and reader.ident is not None:
                reader.join(timeout=1)
            if proc is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
                # Buffered close can wait for the read lock indefinitely.
                if reader is None or not reader.is_alive():
                    proc.stdout.close()
                else:
                    cleanup_confirmed = False
    return models if cleanup_confirmed else None


def _read_frames(proc: subprocess.Popen[bytes], lines: queue.Queue[bytes | None]) -> None:
    try:
        while True:
            line = proc.stdout.readline(MAX_FRAME + 1)
            if len(line) > MAX_FRAME:
                break
            lines.put_nowait(line or None)
            if not line:
                return
    except (OSError, queue.Full):
        pass
    try:
        lines.put_nowait(None)
    except queue.Full:
        pass


def _list_models(proc: subprocess.Popen[bytes], deadline: float,
                 lines: queue.Queue[bytes | None], *, prefer_default: bool = False) -> list[str] | None:
    def send(message: dict) -> None:
        proc.stdin.write(json.dumps(message).encode() + b"\n")
        proc.stdin.flush()

    def request(identity: int, method: str, params: dict) -> dict[str, Any]:
        if time.monotonic() >= deadline:
            raise ValueError("codex_catalog_response_unavailable")
        send({"id": identity, "method": method, "params": params})
        while time.monotonic() < deadline:
            line = lines.get(timeout=max(0, deadline - time.monotonic()))
            if line is None:
                break
            message = json.loads(line)
            if isinstance(message, dict) and message.get("id") == identity:
                result = message.get("result")
                if isinstance(result, dict):
                    return result
                break
        raise ValueError("codex_catalog_response_unavailable")

    request(0, "initialize", {"clientInfo": {"name": "nerelan_model_inventory", "version": "1"}})
    send({"method": "initialized"})
    account = request(1, "account/read", {"refreshToken": False}).get("account")
    if not isinstance(account, dict) or account.get("type") != "chatgpt":
        return None
    ids = []
    preferred = None
    cursor = None
    for identity in range(2, 5):
        params = {"limit": 100, "includeHidden": False}
        if cursor:
            params["cursor"] = cursor
        result = request(identity, "model/list", params)
        rows, cursor = result.get("data"), result.get("nextCursor")
        if not isinstance(rows, list) or len(rows) > 100:
            return None
        for row in rows:
            if not isinstance(row, dict) or row.get("hidden") is True:
                continue
            try:
                ids.append(validate_codex_model(row.get("model")))
                if prefer_default and row.get("isDefault") is True and preferred is None:
                    preferred = ids[-1]
            except ExecutorRuntimeError:
                continue
        if not cursor:
            return list(dict.fromkeys(([preferred] if preferred else []) + ids))
        if not isinstance(cursor, str) or len(cursor) > 200:
            return None
    return None
