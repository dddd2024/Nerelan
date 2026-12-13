"""One owned local process tree and one measured deadline per benchmark arm."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import threading
import time
from typing import TYPE_CHECKING, Mapping

if TYPE_CHECKING:
    from .opencode_executor import OwnedCliProcessResult

BENCHMARK_ARM_SECONDS = 45 * 60
BOOTSTRAP_SECONDS = 300
CONTROL_FILE_ENV = "REVERSE_AGENT_BENCHMARK_CONTROL"
SETUP_DIGEST_ENV = "REVERSE_AGENT_BENCHMARK_SETUP_SHA256"
_CONTROL_FILE_LIMIT = 4096


@dataclass(frozen=True)
class ArmDeadline:
    first_dispatch: float
    expires_at: float

    def can_dispatch(self) -> bool:
        return time.monotonic() < self.expires_at


@dataclass(frozen=True)
class _WorkerArmDeadline(ArmDeadline):
    control_dir: Path
    setup_digest: str

    def can_dispatch(self) -> bool:
        recorded = _read_arm_deadline(self.control_dir, self.setup_digest)
        return recorded == ArmDeadline(self.first_dispatch, self.expires_at) and super().can_dispatch()


@dataclass(frozen=True)
class _ArmSetup:
    created_at: float
    setup_expires_at: float
    arm_seconds: float


def _read_clock_values(path: Path, *fields: str, digest: str | None = None) -> tuple[float, ...] | None:
    try:
        with path.open("rb") as stream:
            raw = stream.read(_CONTROL_FILE_LIMIT + 1)
        if len(raw) > _CONTROL_FILE_LIMIT or (digest is not None and hashlib.sha256(raw).hexdigest() != digest):
            return None
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.keys() != set(fields):
            return None
        values = tuple(payload[field] for field in fields)
        if any(type(value) not in (int, float) or not math.isfinite(value) for value in values):
            return None
        return values
    except (OSError, ValueError, OverflowError, RecursionError):
        return None


def _read_setup(control_dir: Path, setup_digest: str) -> _ArmSetup | None:
    values = _read_clock_values(control_dir / "setup.json", "created_at", "setup_expires_at", "arm_seconds",
                                digest=setup_digest)
    if values is None:
        return None
    created, setup_expires, duration = values
    if not 0 <= created < setup_expires or not 0 < duration <= BENCHMARK_ARM_SECONDS:
        return None
    return _ArmSetup(created, setup_expires, duration)


def _read_arm_deadline(control_dir: Path, setup_digest: str) -> ArmDeadline | None:
    setup = _read_setup(control_dir, setup_digest)
    if setup is None:
        return None
    values = _read_clock_values(control_dir / "first_dispatch.json", "first_dispatch", "expires_at")
    if values is None:
        return None
    started, expires = values
    if (not setup.created_at <= started < setup.setup_expires_at or started > time.monotonic()
            or expires <= started or expires != started + setup.arm_seconds):
        return None
    return ArmDeadline(started, expires)


# One isolated worker owns one arm. All its review threads must use the
# original permit. A process with only copied files cannot establish a start.
_worker_deadline: _WorkerArmDeadline | None = None
_arm_lock = threading.Lock()


def arm_before_dispatch(control_dir: Path | None = None) -> ArmDeadline:
    """Claim the one measured deadline from within the trusted isolated worker."""
    global _worker_deadline
    with _arm_lock:
        if _worker_deadline is not None:
            raise FileExistsError("benchmark_arm_already_armed")
        _worker_deadline = _claim_deadline(control_dir)
        return _worker_deadline


def _claim_deadline(control_dir: Path | None) -> _WorkerArmDeadline:
    owner_control = os.environ.get(CONTROL_FILE_ENV)
    setup_digest = os.environ.get(SETUP_DIGEST_ENV)
    if owner_control is None or not setup_digest:
        raise ValueError("invalid_benchmark_arm_setup")
    directory = Path(owner_control)
    if not directory.is_absolute() or (control_dir is not None and control_dir.resolve() != directory.resolve()):
        raise ValueError("invalid_benchmark_arm_setup")
    setup = _read_setup(directory, setup_digest)
    if setup is None:
        raise ValueError("invalid_benchmark_arm_setup")
    started = time.monotonic()
    if not setup.created_at <= started < setup.setup_expires_at:
        raise TimeoutError("benchmark_arm_setup_expired")
    deadline = ArmDeadline(started, started + setup.arm_seconds)
    # Exclusive creation means a second planner/executor cannot restart time.
    with (directory / "first_dispatch.json").open("x", encoding="utf-8") as stream:
        json.dump(asdict(deadline), stream)
    recorded = _read_arm_deadline(directory, setup_digest)
    if recorded != deadline:
        raise ValueError("invalid_benchmark_arm_deadline")
    if not deadline.can_dispatch():
        raise TimeoutError("benchmark_arm_deadline_expired")
    return _WorkerArmDeadline(deadline.first_dispatch, deadline.expires_at, directory, setup_digest)


def remaining_arm_seconds() -> float | None:
    """None for ordinary hosts, and no allowance for an invalid or unarmed host."""
    control = os.environ.get(CONTROL_FILE_ENV)
    setup_digest = os.environ.get(SETUP_DIGEST_ENV)
    deadline = _worker_deadline
    if deadline is None:
        return None if control is None and setup_digest is None else 0.0
    if (control != str(deadline.control_dir) or setup_digest != deadline.setup_digest
            or not deadline.can_dispatch()):
        return 0.0
    return max(0.0, deadline.expires_at - time.monotonic())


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
    setup = _ArmSetup(created, created + setup_seconds, arm_seconds)
    setup_bytes = json.dumps(asdict(setup)).encode("utf-8")
    setup_digest = hashlib.sha256(setup_bytes).hexdigest()
    (control_dir / "setup.json").write_bytes(setup_bytes)
    arm: ArmDeadline | None = None

    def read_deadline() -> float | None:
        nonlocal arm
        if arm is None:
            arm = _read_arm_deadline(control_dir, setup_digest)
        return None if arm is None else arm.expires_at

    def write_outcome(result: OwnedCliProcessResult | None) -> None:
        # A small fast worker may finish between the last poll and process exit.
        read_deadline()
        receipt = {
            "first_dispatch": None if arm is None else arm.first_dispatch,
            "expires_at": None if arm is None else arm.expires_at,
            "returncode": None if result is None else result.returncode,
            "timed_out": None if result is None else result.timed_out,
            "local_cleanup_confirmed": None if result is None else result.cleanup_confirmed,
            "upstream_cleanup_confirmed": None,
        }
        if result is None:
            receipt["failure_kind"] = "launch_or_supervision_error"
        with (control_dir / "local_outcome.json").open("x", encoding="utf-8") as stream:
            json.dump(receipt, stream)

    try:
        result = _run_owned_cli_process(
            argv, cwd=str(cwd), env={**env, CONTROL_FILE_ENV: str(control_dir), SETUP_DIGEST_ENV: setup_digest},
            timeout=max(0, setup.setup_expires_at - time.monotonic()), stall_seconds=None,
            poll_seconds=.05, armed_deadline=read_deadline,
        )
    except BaseException as exc:
        try:
            write_outcome(None)
        except OSError:
            exc.add_note("benchmark_arm_outcome_receipt_not_saved")
        raise
    write_outcome(result)
    return result, arm
