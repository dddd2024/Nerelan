"""Prepare an isolated Nerelan host arm and exercise it with provider-free adapters."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import time
from typing import Any, Callable, Mapping

from reverse_agent.platform_v1.cost_quality_benchmark import BenchmarkContract
from scripts.econ_bench import ARMS, TIMEOUT_SECONDS, git, task_prompt


_HOST_ARMS = {
    "nerelan-single": {"nerelan-single", "nerelan-single-r1"},
    "nerelan-multi": {"nerelan-multi", "nerelan"},
}


@dataclass(frozen=True)
class PreparedHostArm:
    task: str
    arm: str
    orchestration_mode: str
    repository: str
    source: Path
    source_head: str
    state_dir: Path
    prompt: str
    comparison: BenchmarkContract


def prepare_isolated_host_arm(
    task: Mapping[str, Any],
    *,
    arm: str,
    prepared_dir: Path,
    state_dir: Path,
    comparison_file: Path,
    comparison_sha256: str,
) -> PreparedHostArm:
    """Verify the held input and give the arm a fresh local-project registry."""
    if arm not in _HOST_ARMS:
        raise ValueError("benchmark_host_arm_invalid")
    raw = comparison_file.read_bytes()
    if sha256(raw).hexdigest() != comparison_sha256:
        raise ValueError("benchmark_host_comparison_changed")
    comparison = json.loads(raw)
    contract = BenchmarkContract(**comparison["measurement_contract"])
    resources = comparison["resources"]
    if (comparison["contract_identity"] != contract.identity or comparison["task"] != task["id"]
            or arm not in comparison["arms"] or resources["deadline_seconds"] != TIMEOUT_SECONDS
            or resources["max_concurrent_tasks_per_host_arm"] != 1):
        raise ValueError("benchmark_host_comparison_scope_changed")
    source = (prepared_dir / "repo").resolve(strict=True)
    state_dir = state_dir.resolve()
    if state_dir == source or source in state_dir.parents or state_dir in source.parents:
        raise ValueError("benchmark_host_state_overlaps_source")
    metadata = json.loads((prepared_dir / "meta.json").read_text(encoding="utf-8-sig"))
    mode = ARMS[arm]["orchestration_mode"]
    prompt = task_prompt(task)
    if (metadata.get("task") != task["id"] or metadata.get("arm") not in _HOST_ARMS[arm]
            or metadata.get("orchestration_mode", mode) != mode or metadata.get("base") != contract.base_commit
            or metadata.get("prompt") != prompt or sha256(prompt.encode()).hexdigest() != contract.requirements_digest):
        raise ValueError("benchmark_host_input_changed")
    if git("rev-parse", "HEAD^{tree}", cwd=source).decode().strip() != comparison["prepared_tree"] or git(
        "status", "--porcelain", "--untracked-files=all", cwd=source
    ):
        raise ValueError("benchmark_host_source_changed")
    head = git("rev-parse", "HEAD", cwd=source).decode().strip()
    branch = git("symbolic-ref", "--short", "HEAD", cwd=source).decode().strip()
    repository = f"local/e1-{task['id'].lower()}-{arm}"
    state_dir.mkdir(parents=True, exist_ok=False)
    registry = {repository: {"repo_dir": str(source), "mode": "local", "default_branch": branch}}
    (state_dir / "project_workspaces.json").write_text(json.dumps(registry), encoding="utf-8")
    return PreparedHostArm(task["id"], arm, mode, repository, source, head, state_dir, prompt, contract)


def run_host_arm_fixture(
    arm: PreparedHostArm,
    *,
    goals: Any,
    planner: Any,
    owner_window: Any,
    coordinator: Any,
    start_deadline: Callable[[], Any],
    confirm: Callable[..., bool],
    review_fixture: Callable[[str], None],
    executor_kind: str,
    binding_ref: str,
) -> dict[str, Any]:
    """Exercise the isolated worker with explicitly supplied provider-free adapters.

    The benchmark CLI does not call this fixture entry. A live worker needs a
    verified account exclusion and evaluator custody handoff before engagement.
    """
    from reverse_agent.platform_v1.agent_planner import run_planner_cli
    from reverse_agent.platform_v1.control_store import OWNER_WINDOW_MODE
    from reverse_agent.platform_v1.repository_workspace import resolve_repository_workspace

    if (not callable(coordinator.task_executor) or not hasattr(coordinator, "dispatch_permit")
            or planner._runner is run_planner_cli
            or goals.store is not coordinator.store or goals.store is not owner_window._host._task_store
            or goals.control_store is not coordinator.control_store
            or coordinator._thread is not None
            or Path(goals.store.db_path).resolve().parent != arm.state_dir):
        raise ValueError("benchmark_host_fixture_adapter_required")
    if goals.control_store.list_windows() or goals.store.count_tasks() or goals.control_store.list_goals(limit=1):
        raise ValueError("benchmark_host_state_already_used")
    if (resolve_repository_workspace(arm.repository).repo_dir.resolve() != arm.source
            or git("rev-parse", "HEAD", cwd=arm.source).decode().strip() != arm.source_head
            or git("status", "--porcelain", "--untracked-files=all", cwd=arm.source)):
        raise ValueError("benchmark_host_source_changed")
    deadline = None

    def dispatch_allowed() -> bool:
        return deadline is not None and deadline.can_dispatch()

    coordinator.dispatch_permit = dispatch_allowed
    goal = goals.create({
        "repository": arm.repository, "objective": arm.prompt, "idempotency_key": f"e1-{arm.task}-{arm.arm}",
        "executor_kind": executor_kind, "orchestration_mode": arm.orchestration_mode, "binding_ref": binding_ref,
    })
    if arm.orchestration_mode == "agent_team":
        deadline = start_deadline()
        planned = planner.start(goal.id, expected_revision=goal.revision, background=False,
                                base_commit=arm.source_head, can_dispatch=deadline.can_dispatch)
        if planned["status"] != "PLANNED":
            return {"goal_id": goal.id, "status": planned["status"], "phase": "planning",
                    "reason": planned.get("error"), "window_id": None}
        goal = goals.control_store.get_goal(goal.id)
        if len(goal.tasks) < 2:
            raise ValueError("benchmark_host_team_plan_not_substantive")
    else:
        goal = goals.plan(goal.id, expected_revision=goal.revision).goal
        if len(goal.tasks) != 1:
            raise ValueError("benchmark_host_single_plan_not_one_task")

    def allowed() -> bool:
        return deadline is None or deadline.can_dispatch()

    def confirm_before_cutoff(*args, **kwargs) -> bool:
        return allowed() and confirm(*args, **kwargs) and allowed()

    if not allowed():
        return {"goal_id": goal.id, "status": "DEADLINE_EXPIRED", "phase": "admission", "window_id": None}
    window = owner_window.admit(
        [goal.id], hours=TIMEOUT_SECONDS / 3600, max_tasks=len(goal.tasks), max_concurrent=1, max_retries=0,
        capabilities=("execute_task", "validate_task"), confirm=confirm_before_cutoff,
    )
    try:
        if window.confirmation_mode != OWNER_WINDOW_MODE or window.repositories != (arm.repository,):
            raise ValueError("benchmark_host_window_scope_changed")
        if deadline is None:
            deadline = start_deadline()
        while allowed():
            status = goals.control_store.get_goal(goal.id).status
            if status == "COMPLETED":
                review_fixture(goal.id)
                return {"goal_id": goal.id, "status": status if allowed() else "DEADLINE_EXPIRED",
                        "phase": "review", "window_id": window.id}
            if status in {"BLOCKED", "FAILED"}:
                return {"goal_id": goal.id, "status": status, "phase": "execution", "window_id": window.id}
            if coordinator.tick() == 0:
                time.sleep(min(.05, max(0, deadline.expires_at - time.monotonic())))
        return {"goal_id": goal.id, "status": "DEADLINE_EXPIRED", "phase": "execution", "window_id": window.id}
    finally:
        if goals.control_store.get_window(window.id).status == "ACTIVE":
            goals.control_store.stop_window(window.id, reason="benchmark_fixture_finished")
