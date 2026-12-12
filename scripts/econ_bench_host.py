"""Prepare an isolated Nerelan host arm and exercise it with provider-free adapters."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import time
from typing import Any, Callable, Mapping

from reverse_agent.platform_v1.cost_quality_benchmark import BenchmarkContract
from reverse_agent.platform_v1.functional_validation import git_output, repository_base
from reverse_agent.platform_v1.repository_workspace import git_identity_environment, resolve_repository_workspace
from scripts.econ_bench import ARMS, TIMEOUT_SECONDS, task_prompt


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
    source_tree: str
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
    tree = comparison["prepared_tree"]
    head = _frozen_head(source, tree)
    branch = git_output(source, "symbolic-ref", "--short", "HEAD", env=git_identity_environment())
    repository = f"local/e1-{task['id'].lower()}-{arm}"
    state_dir.mkdir(parents=True, exist_ok=False)
    registry = {repository: {"repo_dir": str(source), "mode": "local", "default_branch": branch}}
    (state_dir / "project_workspaces.json").write_text(json.dumps(registry), encoding="utf-8")
    return PreparedHostArm(task["id"], arm, mode, repository, source, head, tree, state_dir, prompt, contract)


def run_host_arm_fixture(
    arm: PreparedHostArm,
    *,
    plan_fixture: str,
    execute_fixture: Callable[..., Any],
    start_deadline: Callable[[], Any],
    confirm: Callable[..., bool],
    review_fixture: Callable[..., None],
) -> dict[str, Any]:
    """Exercise the isolated worker with explicitly supplied provider-free adapters.

    The benchmark CLI does not call this fixture entry. A live worker needs a
    verified account exclusion and evaluator custody handoff before engagement.
    """
    from reverse_agent.model_access.store import ModelProfileStore
    from reverse_agent.platform_v1.agent_planner import AgentPlanner
    from reverse_agent.platform_v1.autonomy import AutonomyService
    from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.goal_service import GoalService
    from reverse_agent.platform_v1.owner_window import OwnerWindowAdmission
    from reverse_agent.platform_v1.run_store import TaskStore
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter
    from reverse_agent.platform_v1.unattended_coordinator import UnattendedCoordinator

    if not isinstance(plan_fixture, str) or not all(callable(adapter) for adapter in (execute_fixture, review_fixture)):
        raise ValueError("benchmark_host_fixture_adapter_required")
    _require_frozen_source(arm)
    db_path = arm.state_dir / "tasks.sqlite3"
    with db_path.open("xb"):
        pass
    store = TaskStore(str(db_path))
    with closing(store._conn):
        control = PlatformControlStore(store)
        goals = GoalService(store=store, control_store=control)
        models = ModelProfileStore(vault=None)
        models.upsert_connection({"connection_id": "fixture-codex", "name": "Fixture Codex", "provider": "codex",
                                  "base_url": "https://fixture.invalid", "auth_method": "external_cli_session"})
        models.upsert_binding({"binding_id": "fixture-codex", "name": "Fixture Codex", "executor_id": "codex",
                               "connection_id": "fixture-codex", "model_id": "gpt-test"})
        models.set_native_readiness("codex", "managed_login_ready")
        admission = OwnerWindowAdmission(_OfflineOwnerHost(goals, models))
        workspace_root = arm.state_dir / "workspaces"
        planner = AgentPlanner(goal_service=goals, roster_resolver=lambda _: ("codex", "fixture-codex"),
                               binding_model=lambda _: "gpt-test", repo_dir_for=lambda _: str(arm.source),
                               runner=lambda **_: plan_fixture, workspace_root=workspace_root)
        coordinator = UnattendedCoordinator(
            store=store, control_store=control, router=ExecutorRouter(), workspace_root=workspace_root,
            autonomy=AutonomyService(control_store=control, capabilities=CapabilityRegistry()),
            task_executor=lambda task_id: execute_fixture(store, task_id), dispatch_permit=lambda: False,
        )
        return _run_fixture(arm, goals=goals, planner=planner, admission=admission, coordinator=coordinator,
                            start_deadline=start_deadline, confirm=confirm,
                            review_fixture=lambda goal_id: review_fixture(store, goal_id))


class _OfflineOwnerHost:
    """The existing admission service can read a synthetic catalog without a live host."""

    def __init__(self, goals: Any, models: Any) -> None:
        self._goal_service = goals
        self._task_store = goals.store
        self._control_store = goals.control_store
        self._store = models

    def _routing_bind_discovered(self) -> None:
        pass

    def _refresh_external_session_auth(self, _force: bool, _connection_id: str | None) -> None:
        pass


def _frozen_head(source: Path, expected_tree: str) -> str:
    env = git_identity_environment()
    head = git_output(source, "rev-parse", "--verify", "HEAD^{commit}", env=env)
    if (git_output(source, "rev-parse", "--verify", f"{head}^{{tree}}", env=env) != expected_tree
            or git_output(source, "-c", "core.fsmonitor=false", "status", "--porcelain", "--untracked-files=all", env=env)):
        raise ValueError("benchmark_host_source_changed")
    return head


def _require_frozen_source(arm: PreparedHostArm) -> None:
    # The planner's worktree subprocesses inherit the isolated worker's
    # environment. Refuse a worker that has not disabled Git redirection.
    env = git_identity_environment()
    guards = ("GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_NO_REPLACE_OBJECTS")
    if os.environ.keys() - env.keys() or any(os.environ.get(key) != env[key] for key in guards):
        raise ValueError("benchmark_host_git_environment_required")
    if (resolve_repository_workspace(arm.repository).repo_dir.resolve() != arm.source
            or _frozen_head(arm.source, arm.source_tree) != arm.source_head):
        raise ValueError("benchmark_host_source_changed")
    # Admission and materialization both resolve the configured base. A literal
    # commit in this isolated worker avoids moving HEAD or origin tracking refs.
    if os.environ.get("REVERSE_AGENT_BASE_REF") != arm.source_head or repository_base(arm.repository) != arm.source_head:
        raise ValueError("benchmark_host_frozen_base_required")


def _run_fixture(
    arm: PreparedHostArm,
    *,
    goals: Any,
    planner: Any,
    admission: Any,
    coordinator: Any,
    start_deadline: Callable[[], Any],
    confirm: Callable[..., bool],
    review_fixture: Callable[[str], None],
) -> dict[str, Any]:
    from reverse_agent.platform_v1.control_store import OWNER_WINDOW_MODE

    deadline = None

    def dispatch_allowed() -> bool:
        return deadline is not None and deadline.can_dispatch()

    coordinator.dispatch_permit = dispatch_allowed
    goal = goals.create({
        "repository": arm.repository, "objective": arm.prompt, "idempotency_key": f"e1-{arm.task}-{arm.arm}",
        "executor_kind": "codex", "orchestration_mode": arm.orchestration_mode, "binding_ref": "fixture-codex",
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
        if not allowed():
            return False
        _require_frozen_source(arm)
        if not confirm(*args, **kwargs):
            return False
        _require_frozen_source(arm)
        return allowed()

    if not allowed():
        return {"goal_id": goal.id, "status": "DEADLINE_EXPIRED", "phase": "admission", "window_id": None}
    _require_frozen_source(arm)
    window = admission.admit(
        [goal.id], hours=TIMEOUT_SECONDS / 3600, max_tasks=len(goal.tasks), max_concurrent=1, max_retries=0,
        capabilities=("execute_task", "validate_task"), confirm=confirm_before_cutoff,
    )
    try:
        if window.confirmation_mode != OWNER_WINDOW_MODE or window.repositories != (arm.repository,):
            raise ValueError("benchmark_host_window_scope_changed")
        links = goals.control_store.list_goal_tasks(goal.id)
        if not links or any(goals.store.get_task(link["task_id"], event_limit=0).branch != arm.source_head for link in links):
            raise ValueError("benchmark_host_materialized_base_changed")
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
