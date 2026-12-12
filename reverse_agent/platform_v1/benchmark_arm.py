"""One owned local process tree and one measured deadline per benchmark arm."""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import time
from typing import TYPE_CHECKING, Mapping

if TYPE_CHECKING:
    from .opencode_executor import OwnedCliProcessResult

BENCHMARK_ARM_SECONDS = 45 * 60
BOOTSTRAP_SECONDS = 300
CONTROL_FILE_ENV = "REVERSE_AGENT_BENCHMARK_CONTROL"


@dataclass(frozen=True)
class ArmDeadline:
    first_dispatch: float
    expires_at: float

    def can_dispatch(self) -> bool:
        return time.monotonic() < self.expires_at


def arm_before_dispatch(control_dir: Path | None = None) -> ArmDeadline:
    """Claim the one measured deadline from within the trusted isolated worker."""
    control_dir = control_dir if control_dir is not None else Path(os.environ[CONTROL_FILE_ENV])
    config = json.loads((control_dir / "setup.json").read_bytes())
    started = time.monotonic()
    if not config["created_at"] <= started < config["setup_expires_at"]:
        raise TimeoutError("benchmark_arm_setup_expired")
    deadline = ArmDeadline(started, started + config["arm_seconds"])
    # Exclusive creation means a second planner/executor cannot restart time.
    with (control_dir / "first_dispatch.json").open("x", encoding="utf-8") as stream:
        json.dump({"first_dispatch": deadline.first_dispatch, "expires_at": deadline.expires_at}, stream)
    if not deadline.can_dispatch():
        raise TimeoutError("benchmark_arm_deadline_expired")
    return deadline


def remaining_arm_seconds() -> float | None:
    """None for ordinary hosts, and no allowance for an invalid or unarmed host."""
    control = os.environ.get(CONTROL_FILE_ENV)
    if control is None:
        return None
    directory = Path(control)
    if not directory.is_absolute():
        return 0.0
    try:
        with (directory / "first_dispatch.json").open("rb") as stream:
            value = json.loads(stream.read(4096))
        start, cutoff = value["first_dispatch"], value["expires_at"]
    except (OSError, ValueError, KeyError, TypeError):
        return 0.0
    now = time.monotonic()
    if (type(start) not in (float, int) or type(cutoff) not in (float, int)
            or not start <= now < cutoff or cutoff - start > BENCHMARK_ARM_SECONDS):
        return 0.0
    return cutoff - now


def run_owned_arm(
    argv: list[str],
    *,
    cwd: Path,
    control_dir: Path,
    env: Mapping[str, str],
    arm_seconds: float = BENCHMARK_ARM_SECONDS,
    setup_seconds: float = BOOTSTRAP_SECONDS,
) -> tuple[OwnedCliProcessResult, ArmDeadline | None]:
    """Own setup and all descendants without charging setup to the measured arm.

    The caller supplies the trusted worker program. Account isolation and remote
    request settlement are separate from a confirmed empty local process tree.
    """
    from .opencode_executor import _run_owned_cli_process

    if os.name != "nt":
        raise RuntimeError("benchmark_arm_requires_windows_job")
    if (not math.isfinite(arm_seconds) or not 0 < arm_seconds <= BENCHMARK_ARM_SECONDS
            or not math.isfinite(setup_seconds) or setup_seconds <= 0):
        raise ValueError("invalid_benchmark_arm_deadline")
    control_dir = control_dir.resolve()
    control_dir.mkdir(exist_ok=False)
    created = time.monotonic()
    setup_expires = created + setup_seconds
    (control_dir / "setup.json").write_text(json.dumps({
        "created_at": created, "setup_expires_at": setup_expires, "arm_seconds": arm_seconds,
    }), encoding="utf-8")
    marker = control_dir / "first_dispatch.json"
    arm: ArmDeadline | None = None

    def read_deadline() -> float | None:
        nonlocal arm
        try:
            with marker.open("rb") as stream:
                value = json.loads(stream.read(4096))
            started, expires = value["first_dispatch"], value["expires_at"]
        except (OSError, ValueError, TypeError, KeyError):
            return None
        if (type(started) not in (float, int) or type(expires) not in (float, int)
                or not created <= started < setup_expires
                or started > time.monotonic()
                or expires != started + arm_seconds):
            return None
        arm = ArmDeadline(started, expires)
        return expires

    result = _run_owned_cli_process(
        argv, cwd=str(cwd), env={**env, CONTROL_FILE_ENV: str(control_dir)},
        timeout=max(0, setup_expires - time.monotonic()), stall_seconds=None,
        poll_seconds=.05, armed_deadline=read_deadline,
    )
    # A small fast worker may finish between the last poll and process exit.
    if arm is None:
        read_deadline()
    with (control_dir / "local_outcome.json").open("x", encoding="utf-8") as stream:
        json.dump({
            "first_dispatch": None if arm is None else arm.first_dispatch,
            "expires_at": None if arm is None else arm.expires_at,
            "returncode": result.returncode,
            "timed_out": result.timed_out,
            "local_cleanup_confirmed": result.cleanup_confirmed,
            "upstream_cleanup_confirmed": None,
        }, stream)
    return result, arm
