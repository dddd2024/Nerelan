"""Provider-free end-to-end tests for bounded autonomous DIRTY-PR conflict repair."""
from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1.autonomy import AutonomyService, CapabilityRegistry
from reverse_agent.platform_v1.conflict_repair import (
    MergeConflictRepairer,
    is_protected_conflict_path,
)
from reverse_agent.platform_v1.control_store import PlatformControlStore
from reverse_agent.platform_v1.goal_service import GoalService
from reverse_agent.platform_v1.landing_loop import LandingLoopController
from reverse_agent.platform_v1.run_store import TaskStore, TaskStoreError


def _git(args: list[str], cwd: Path) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _make_conflicting_repo(tmp_path: Path, *, conflict_file: str = "calc.py") -> tuple[Path, Path, str, str, str]:
    """Create a bare origin + local clone with a real 2-way conflict between main and feat/pr."""
    bare = tmp_path / "origin.git"
    bare.mkdir(parents=True, exist_ok=True)
    _git(["init", "--bare", "-b", "main"], cwd=bare)

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-b", "main"], cwd=repo)
    _git(["config", "user.email", "test@nerelan.local"], cwd=repo)
    _git(["config", "user.name", "Nerelan Test"], cwd=repo)
    _git(["remote", "add", "origin", str(bare)], cwd=repo)

    target = repo / conflict_file
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("def compute(x):\n    return x + 1\n", encoding="utf-8")
    (repo / "test_calc.py").write_text(
        "from calc import compute\ndef test_compute():\n    assert compute(2) == 3\n",
        encoding="utf-8",
    )
    _git(["add", "."], cwd=repo)
    _git(["commit", "-m", "base"], cwd=repo)
    _git(["push", "-u", "origin", "main"], cwd=repo)

    # Feature PR branch edits the same line
    _git(["checkout", "-b", "feat/pr"], cwd=repo)
    target.write_text("def compute(x):\n    return x + 10\n", encoding="utf-8")
    (repo / "test_calc.py").write_text(
        "from calc import compute\ndef test_compute():\n    assert compute(2) == 12\n",
        encoding="utf-8",
    )
    _git(["add", "."], cwd=repo)
    _git(["commit", "-m", "feat: add 10"], cwd=repo)
    pr_head = _git(["rev-parse", "HEAD"], cwd=repo)
    _git(["push", "-u", "origin", "feat/pr"], cwd=repo)

    # Main advances on the same line -> real conflict!
    _git(["checkout", "main"], cwd=repo)
    target.write_text("def compute(x, bonus=0):\n    return x + 1 + bonus\n", encoding="utf-8")
    _git(["add", "."], cwd=repo)
    _git(["commit", "-m", "main: add bonus param"], cwd=repo)
    main_sha = _git(["rev-parse", "HEAD"], cwd=repo)
    _git(["push", "origin", "main"], cwd=repo)

    return bare, repo, pr_head, main_sha, "feat/pr"


def _setup_conflict_landing(tmp_path: Path, pr_head: str) -> tuple[PlatformControlStore, dict]:
    store = TaskStore(tmp_path / "control.db")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    now = datetime.now(timezone.utc)
    win = autonomy.activate({
        "policy_id": "conflict-test-v1",
        "owner_identity": "dddd2024",
        "policy_revision": 1,
        "starts_at": (now - timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
        "expires_at": (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        "repositories": ["dddd2024/Nerelan"],
        "capabilities": ["execute_task", "validate_task", "land_reviewed_pr"],
        "max_tasks": 5,
        "max_retries": 2,
        "confirmation": "ACTIVATE",
        "idempotency_key": "win-conflict-test",
    })
    goals = GoalService(store=store, control_store=control)
    goal = goals.create({
        "title": "Conflict repair test goal",
        "objective": "Resolve merge conflict",
        "repository": "dddd2024/Nerelan",
        "window_id": win.id,
        "idempotency_key": "goal-conflict-test",
    })

    landing = control.ensure_landing(
        repository="dddd2024/Nerelan",
        goal_id=goal.id,
        pr_number=42,
        head_sha=pr_head,
        review_round=1,
    )
    control.lease_landing_tick(landing["identity"], 1000)
    blocked = control.finish_landing_tick(
        landing["identity"], "BLOCKED", "pull_request_merge_conflict", 0, lease=1000 + 300000
    )
    return control, blocked


def _live_loop(control, bare: Path, branch: str, *, source_closed=None, require_source_open=None):
    def observe(state):
        head = _git(["rev-parse", f"refs/heads/{branch}"], cwd=bare)
        return {
            "state": "OPEN", "repository": state["repository"], "head_repository": state["repository"],
            "base_branch": "main", "head_branch": branch, "head_sha": head,
            "main_sha": _git(["rev-parse", "refs/heads/main"], cwd=bare),
            "conflicting": head == state["head_sha"],
        }

    def commit(_state, sha):
        row = _git(["show", "-s", "--format=%H %T %P", sha], cwd=bare).split()
        return {"sha": row[0], "tree": row[1], "parents": row[2:]}

    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    return LandingLoopController(control_store=control, autonomy=autonomy,
        github=SimpleNamespace(observe_pr=observe, observe_conflict_commit=commit),
        source_issue_closed=source_closed, require_conflict_source_open=require_source_open)


def test_conflict_push_intent_is_durable_and_bounded_to_conflict(tmp_path: Path):
    control, blocked = _setup_conflict_landing(tmp_path, "a" * 40)
    identity = blocked["identity"]
    window = control.active_window()
    assert window is not None
    intent = {
        "head_sha": blocked["head_sha"],
        "main_sha": "b" * 40,
        "new_head_sha": "c" * 40,
        "tree_sha": "d" * 40,
        "head_branch": "feat/pr",
        "worktree": str(tmp_path / "retained-conflict"),
    }
    assert control.claim_landing_operation(identity, "merge", window_id=window.id) is None
    with pytest.raises(TaskStoreError, match="conflict_push_state_changed"):
        control.claim_landing_operation(
            identity, "conflict_push", window_id=window.id, conflict_intent={**intent, "head_sha": "e" * 40},
        )
    claim = control.claim_landing_operation(
        identity, "conflict_push", window_id=window.id, conflict_intent=intent,
    )
    assert claim is not None
    after_restart = PlatformControlStore(TaskStore(tmp_path / "control.db"))
    assert after_restart.conflict_push_intent(identity, claim) == intent
    assert after_restart.pending_landing_operations(identity) == ("conflict_push",)
    assert after_restart.claim_landing_operation(
        identity, "conflict_push", window_id=window.id, conflict_intent=intent,
    ) is None
    after_restart.record_landing_outcome(
        identity, "conflict_push", claim, outcome="UNKNOWN", evidence={"reason": "reply_missing"},
    )
    assert after_restart.claim_landing_operation(
        identity, "conflict_push", window_id=window.id, conflict_intent=intent,
    ) is None


def test_real_git_conflict_repaired_validated_pushed_and_superseded(tmp_path: Path):
    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)

    def resolver(wt: Path, conflicted: tuple[str, ...], ctx: dict) -> bool:
        assert conflicted == ("calc.py",)
        (wt / "calc.py").write_text("def compute(x, bonus=0):\n    return x + 10 + bonus\n", encoding="utf-8")
        (wt / "test_calc.py").write_text(
            "from calc import compute\ndef test_compute():\n    assert compute(2) == 12\n    assert compute(2, 3) == 15\n",
            encoding="utf-8",
        )
        return True

    repairer = MergeConflictRepairer(
        control_store=control,
        repo_dir=repo,
        worktree_root=tmp_path / "wt",
        resolver=resolver,
        validation_commands=[[sys.executable, "-m", "pytest", "-q"]],
        landing_loop=_live_loop(control, bare, pr_branch),
    )
    res = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=True)

    assert res.status == "REPAIRED"
    assert res.conflicted_files == ("calc.py",)
    assert res.new_head_sha and res.new_head_sha != pr_head

    # Remote branch advanced cleanly (no force push) to exact 2-parent merge commit
    remote_head = _git(["rev-parse", f"refs/heads/{pr_branch}"], cwd=bare)
    assert remote_head == res.new_head_sha
    parents = _git(["rev-list", "--parents", "-n", "1", res.new_head_sha], cwd=bare).split()
    assert parents == [res.new_head_sha, pr_head, main_sha]

    # Old landing SUPERSEDED, new landing created at review_round=2 for fresh CI & review
    old_row = control.get_landing(blocked["identity"])
    new_row = control.get_landing(res.new_landing_identity)
    assert old_row["phase"] == "SUPERSEDED"
    assert new_row["head_sha"] == res.new_head_sha
    assert new_row["review_round"] == 2
    assert new_row["phase"] == "PENDING"
    # The exact worktree remains available for review.
    operation = control.landing_operation(blocked["identity"], "conflict_push")
    assert operation["status"] == "SUCCEEDED"
    intent = control.conflict_push_intent(blocked["identity"], operation["claim_id"])
    assert _git(["rev-parse", "HEAD"], cwd=Path(intent["worktree"])) == remote_head


def test_conflict_repair_fails_closed_on_leftover_markers(tmp_path: Path):
    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)

    # Bad resolver claims True without removing conflict markers
    repairer = MergeConflictRepairer(
        control_store=control,
        repo_dir=repo,
        worktree_root=tmp_path / "wt",
        resolver=lambda wt, files, ctx: True,
    )
    res = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=True)
    assert res.status == "FAILED"
    assert res.reason == "conflict_repair_markers_remain"
    assert _git(["rev-parse", f"refs/heads/{pr_branch}"], cwd=bare) == pr_head
    assert control.get_landing(blocked["identity"])["parking_reason"] == "conflict_repair_markers_remain"


def test_conflict_repair_fails_closed_on_validation_failure(tmp_path: Path):
    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)

    def broken_resolver(wt: Path, conflicted: tuple[str, ...], ctx: dict) -> bool:
        # Removes markers cleanly, but breaks compute() so pytest fails
        (wt / "calc.py").write_text("def compute(x, bonus=0):\n    return 999\n", encoding="utf-8")
        return True

    repairer = MergeConflictRepairer(
        control_store=control,
        repo_dir=repo,
        worktree_root=tmp_path / "wt",
        resolver=broken_resolver,
        validation_commands=[[sys.executable, "-m", "pytest", "-q"]],
    )
    res = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=True)
    assert res.status == "FAILED"
    assert res.reason == "conflict_repair_validation_failed"
    assert _git(["rev-parse", f"refs/heads/{pr_branch}"], cwd=bare) == pr_head


def test_conflict_repair_refuses_r2_and_r3_protected_paths(tmp_path: Path):
    assert is_protected_conflict_path("AGENTS.md") is True
    assert is_protected_conflict_path(".github/workflows/ci.yml") is True
    assert is_protected_conflict_path("reverse_agent/landing_review.py") is True
    assert is_protected_conflict_path("secrets/api.key") is True
    assert is_protected_conflict_path("reverse_agent/platform_v1/control_store.py") is False

    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path, conflict_file="AGENTS.md")
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)

    called = []
    repairer = MergeConflictRepairer(
        control_store=control,
        repo_dir=repo,
        worktree_root=tmp_path / "wt",
        resolver=lambda wt, files, ctx: called.append(files) or True,
    )
    res = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=True)
    assert res.status == "FAILED"
    assert res.reason == "conflict_repair_refused_protected_path"
    assert called == []  # resolver was never invoked
    assert _git(["rev-parse", f"refs/heads/{pr_branch}"], cwd=bare) == pr_head


def test_conflict_repair_fails_closed_if_remote_branch_moved_no_force_push(tmp_path: Path):
    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)

    def racing_resolver(wt: Path, conflicted: tuple[str, ...], ctx: dict) -> bool:
        # Simulate another push moving origin/feat/pr while repair is in flight
        _git(["checkout", pr_branch], cwd=repo)
        (repo / "extra.txt").write_text("concurrent push\n", encoding="utf-8")
        _git(["add", "extra.txt"], cwd=repo)
        _git(["commit", "-m", "concurrent push"], cwd=repo)
        _git(["push", "origin", pr_branch], cwd=repo)
        (wt / "calc.py").write_text("def compute(x, bonus=0):\n    return x + 10 + bonus\n", encoding="utf-8")
        return True

    repairer = MergeConflictRepairer(
        control_store=control,
        repo_dir=repo,
        worktree_root=tmp_path / "wt",
        resolver=racing_resolver,
        landing_loop=_live_loop(control, bare, pr_branch),
    )
    res = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=True)
    assert res.status == "FAILED"
    assert res.reason == "conflict_push_scope_changed"


@pytest.mark.parametrize("changed", ["window", "source", "source_unknown", "main"])
def test_conflict_repair_rechecks_changed_authority_and_main(tmp_path: Path, changed: str):
    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)
    window = control.active_window()
    assert window is not None
    def require_source_open(_goal_id: str) -> None:
        if changed == "source":
            raise TaskStoreError("goal_source_issue_closed")
        if changed == "source_unknown":
            raise TaskStoreError("goal_source_issue_state_unknown")

    loop = _live_loop(control, bare, pr_branch, require_source_open=require_source_open)

    def resolver(wt: Path, _files: tuple[str, ...], _context: dict) -> bool:
        (wt / "calc.py").write_text("def compute(x, bonus=0):\n    return x + 10 + bonus\n", encoding="utf8")
        if changed == "window":
            control.stop_window(window.id, reason="test: revoked")
        elif changed == "main":
            _git(["commit", "--allow-empty", "-m", "advance main"], cwd=repo)
            _git(["push", "origin", "main"], cwd=repo)
        return True

    res = MergeConflictRepairer(
        control_store=control, repo_dir=repo, worktree_root=tmp_path / "wt",
        resolver=resolver, landing_loop=loop,
    ).repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch)
    assert res.status == "FAILED"
    assert _git(["rev-parse", f"refs/heads/{pr_branch}"], cwd=bare) == pr_head
    operation = control.landing_operation(blocked["identity"], "conflict_push")
    if changed == "window":
        assert operation is None
    else:
        assert operation is not None and operation["status"] == "ABSENT"
    if changed == "source_unknown":
        assert res.reason == "goal_source_issue_state_unknown"


def test_conflict_repair_fails_closed_on_untracked_files_and_mutated_merge_state(tmp_path: Path):
    assert is_protected_conflict_path("pyproject.toml") is True
    assert is_protected_conflict_path("requirements.txt") is True
    assert is_protected_conflict_path("frontend/package-lock.json") is True

    # 1. Untracked file left by resolver -> fail closed
    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path / "case1")
    control, blocked = _setup_conflict_landing(tmp_path / "case1", pr_head)

    def untracked_resolver(wt: Path, conflicted: tuple[str, ...], ctx: dict) -> bool:
        (wt / "calc.py").write_text("def compute(x, bonus=0):\n    return x + 10 + bonus\n", encoding="utf-8")
        (wt / "helper_untracked.py").write_text("X = 1\n", encoding="utf-8")
        return True

    res1 = MergeConflictRepairer(
        control_store=control, repo_dir=repo, worktree_root=tmp_path / "case1" / "wt", resolver=untracked_resolver
    ).repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=True)
    assert res1.status == "FAILED"
    assert res1.reason == "conflict_repair_untracked_files_not_allowed"

    # 2. Resolver commits directly (mutates HEAD / clears MERGE_HEAD) -> fail closed
    bare2, repo2, pr_head2, main_sha2, pr_branch2 = _make_conflicting_repo(tmp_path / "case2")
    control2, blocked2 = _setup_conflict_landing(tmp_path / "case2", pr_head2)

    def committing_resolver(wt: Path, conflicted: tuple[str, ...], ctx: dict) -> bool:
        (wt / "calc.py").write_text("def compute(x, bonus=0):\n    return x + 10 + bonus\n", encoding="utf-8")
        _git(["add", "calc.py"], cwd=wt)
        _git(["commit", "-m", "resolver committed directly"], cwd=wt)
        return True

    res2 = MergeConflictRepairer(
        control_store=control2, repo_dir=repo2, worktree_root=tmp_path / "case2" / "wt", resolver=committing_resolver
    ).repair_landing(blocked2, main_sha=main_sha2, pr_branch=pr_branch2, push=True)
    assert res2.status == "FAILED"
    assert res2.reason == "conflict_repair_merge_state_mutated"
    assert _git(["rev-parse", f"refs/heads/{pr_branch2}"], cwd=bare2) == pr_head2


def test_coordinator_advance_landing_triggers_conflict_repair(tmp_path: Path):
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter
    from reverse_agent.platform_v1.unattended_coordinator import UnattendedCoordinator

    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)
    loop = _live_loop(control, bare, pr_branch)

    def resolver(wt: Path, conflicted: tuple[str, ...], ctx: dict) -> bool:
        (wt / "calc.py").write_text("def compute(x, bonus=0):\n    return x + 10 + bonus\n", encoding="utf-8")
        return True

    repairer = MergeConflictRepairer(
        control_store=control,
        repo_dir=repo,
        worktree_root=tmp_path / "wt",
        resolver=resolver,
        landing_loop=loop,
    )
    coord = UnattendedCoordinator(
        store=control.task_store,
        control_store=control,
        autonomy=loop.autonomy,
        router=ExecutorRouter(),
        workspace_root=tmp_path / "ws",
        landing_loop=loop,
        conflict_repairer=repairer,
    )
    win = control.active_window()
    coord._advance_landing(win)
    assert control.get_landing(blocked["identity"])["phase"] == "SUPERSEDED"
    assert _git(["rev-parse", f"refs/heads/{pr_branch}"], cwd=bare) != pr_head


def test_conflict_repair_reconciles_after_crash_between_push_and_local_update(tmp_path: Path, monkeypatch):
    """If git push succeeds remotely but the host crashes before updating local
    platform_landing_state, the next coordinator tick must reconcile the moved
    head_sha atomically without re-running the resolver or pushing again."""
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter
    from reverse_agent.platform_v1.unattended_coordinator import UnattendedCoordinator

    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)
    loop = _live_loop(control, bare, pr_branch)

    resolver_calls = []

    def resolver(wt: Path, conflicted: tuple[str, ...], ctx: dict) -> bool:
        resolver_calls.append(conflicted)
        (wt / "calc.py").write_text("def compute(x, bonus=0):\n    return x + 10 + bonus\n", encoding="utf-8")
        return True

    repairer = MergeConflictRepairer(
        control_store=control,
        repo_dir=repo,
        worktree_root=tmp_path / "wt",
        resolver=resolver,
        landing_loop=loop,
    )

    # The response is lost after the remote update but before the local outcome is recorded.
    def crashing_reconcile(*args, **kwargs):
        raise RuntimeError("simulated_host_crash_after_push")

    with monkeypatch.context() as seam:
        seam.setattr(loop, "reconcile_conflict_push", crashing_reconcile)
        with pytest.raises(RuntimeError, match="simulated_host_crash_after_push"):
            repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=True)

    # Remote branch HAS advanced, while local DB row is STILL BLOCKED/pull_request_merge_conflict
    pushed_head = _git(["rev-parse", f"refs/heads/{pr_branch}"], cwd=bare)
    assert pushed_head != pr_head
    assert control.get_landing(blocked["identity"])["phase"] == "BLOCKED"
    assert len(resolver_calls) == 1

    assert control.pending_landing_operations(blocked["identity"]) == ("conflict_push",)
    control = PlatformControlStore(TaskStore(tmp_path / "control.db"))
    loop = _live_loop(control, bare, pr_branch)
    coord = UnattendedCoordinator(
        store=control.task_store,
        control_store=control,
        autonomy=loop.autonomy,
        router=ExecutorRouter(),
        workspace_root=tmp_path / "ws",
        landing_loop=loop,
        conflict_repairer=repairer,
    )
    coord._advance_landing(control.active_window())

    # Reconciled cleanly without re-running resolver or pushing again!
    assert len(resolver_calls) == 1
    assert control.get_landing(blocked["identity"])["phase"] == "SUPERSEDED"
    new_row = control.landing_progress(blocked["goal_id"])
    assert new_row is not None
    assert new_row["head_sha"] == pushed_head
    assert new_row["phase"] == "PENDING"
    assert new_row["review_round"] == 2


def test_trusted_host_wires_durable_conflict_repairer_by_default(tmp_path: Path):
    from reverse_agent.platform_v1.conflict_repair import DurableConflictResolver
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    db_path = tmp_path / "runtime" / "tasks.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    host = CombinedTrustedHost(
        task_db_path=str(db_path),
        model_control_port=0,
        task_api_port=0,
        vault=None,
    )
    host.start(coordinator_paused=True)
    try:
        assert host._coordinator is not None
        repairer = host._coordinator.conflict_repairer
        assert isinstance(repairer, MergeConflictRepairer)
        assert isinstance(repairer.resolver, DurableConflictResolver)
        assert repairer.repo_dir_resolver is not None
        assert repairer.validation_commands_resolver is not None
        cmds = repairer.validation_commands_resolver("dddd2024/Nerelan", ("a.py", "b.txt"))
        assert len(cmds) == 1 and cmds[0][1:3] == ["-m", "py_compile"] and "a.py" in cmds[0]
    finally:
        host.stop()


def test_durable_conflict_resolver_end_to_end_reuses_durable_execution_quota_and_usage(tmp_path: Path, monkeypatch):
    from threading import Event
    from reverse_agent.platform_v1.conflict_repair import DurableConflictResolver

    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)
    store = control.task_store

    from tests.platform_v1.test_magpie_account_quota_wiring import _account
    from tests.platform_v1.test_weekly_quota_pacing import TestGatewayAccounts

    _, routing_host = TestGatewayAccounts.gateway_host(
        monkeypatch, [_account("claude-acct", 10.0, weekly=10.0, provider="claude")],
    )
    routing_host.host._task_store = store
    routing_host.host._control_store = control
    events_seen: list[str] = []
    renewed = Event()
    original_renewal = control.renew_claim

    def record_renewal(**kwargs):
        result = original_renewal(**kwargs)
        if result:
            renewed.set()
        return result

    monkeypatch.setattr(control, "renew_claim", record_renewal)

    class FakeDurableService:
        def execute_durable_single(self, task_id: str, *, workspace_root: str, lease_owner: str = "task-api", preprepared_worktree=None):
            assert lease_owner == "conflict-repair"
            assert renewed.wait(5), "ordinary claim heartbeat did not renew the repair"
            assert preprepared_worktree is not None
            wt = Path(preprepared_worktree)
            assert wt.name == task_id
            assert _git(["rev-parse", "HEAD"], cwd=wt) == pr_head
            task = store.get_task(task_id)
            assert task.binding_ref == "magpie-model"
            assert task.branch == pr_head
            assert task.policy_ref == "conflict-test-v1"
            assert task.permission_profile == "AUTONOMOUS_WINDOW"
            assert any(event.type == "MODEL_SELECTED" for event in store.get_events(task_id))
            events_seen.append(f"exec:{task_id}")
            # Resolve the conflict cleanly in the task-named worktree (and drop an unrelated file to prove filtering!)
            (wt / "calc.py").write_text("def compute(x, bonus=0):\n    return x + 10 + bonus\n", encoding="utf-8")
            (wt / "unrelated_junk.txt").write_text("should not be copied\n", encoding="utf-8")
            return SimpleNamespace(task_id=task_id, success=True)

    def reconcile_usage(task):
        active = store._conn.execute(
            "SELECT state FROM platform_budget_reservations WHERE task_id=?", (task.id,),
        ).fetchone()
        if active is not None:
            events_seen.append(f"usage:{task.id}:{active['state']}")

    resolver = DurableConflictResolver(
        store=store,
        control_store=control,
        durable_service_factory=FakeDurableService,
        model_resolver=routing_host.host._resolve_task_model,
        workspace_root=tmp_path / "task_ws",
        repo_dir_resolver=lambda repo_id: repo if repo_id == "dddd2024/Nerelan" else None,
        quota_preparer=lambda task: (events_seen.append(f"quota:{task.id}"), {"status": "OK"})[1],
        dispatch_settler=lambda tid, claimed: events_seen.append(f"settle:{tid}:{claimed}"),
        usage_reconciler=reconcile_usage,
        claim_lease_ms=1_500,
    )
    repairer = MergeConflictRepairer(
        control_store=control,
        worktree_root=tmp_path / "conflict_ws",
        resolver=resolver,
        landing_loop=_live_loop(control, bare, pr_branch),
        repo_dir_resolver=lambda repo_id: repo if repo_id == "dddd2024/Nerelan" else None,
        validation_commands=[[sys.executable, "-c", "import calc; assert calc.compute(2, 3) == 15"]],
    )

    res = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=True)
    assert res.status == "REPAIRED", (res, events_seen)
    assert res.new_head_sha and res.new_head_sha != pr_head
    assert _git(["rev-parse", f"refs/heads/{pr_branch}"], cwd=bare) == res.new_head_sha
    assert any(e.startswith("quota:") for e in events_seen)
    assert any(e.startswith("settle:") and e.endswith(":True") for e in events_seen)
    assert any(e.startswith("exec:") for e in events_seen)
    assert any(e.startswith("usage:") and e.endswith(":ACTIVE") for e in events_seen)
    # Retain the attempt and its worktree without exposing it to normal dispatch.
    attempt = store.find_by_idempotency_key(f"conflict-repair:{blocked['identity']}")
    assert attempt is not None and (tmp_path / "task_ws" / attempt.id).is_dir()
    assert control.goal_id_for_task(attempt.id) == blocked["goal_id"]
    assert control.list_goal_tasks(blocked["goal_id"]) == ()
    assert any(item["category"] == "ConflictRepairResolution" for item in attempt.evidence_refs)
    # Real budget reservation was created via claim_task and reconciled on completion
    rows = store._conn.execute("SELECT state FROM platform_budget_reservations").fetchall()
    assert rows and all(r["state"] != "ACTIVE" for r in rows)


def test_conflict_repair_marks_failed_when_resolver_raises(tmp_path: Path):
    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)

    def exploding_resolver(wt, conflicted, ctx):
        raise RuntimeError("boom")

    repairer = MergeConflictRepairer(
        control_store=control,
        repo_dir=repo,
        worktree_root=tmp_path / "wt",
        resolver=exploding_resolver,
    )
    res = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=True)
    assert res.status == "FAILED" and res.reason == "conflict_repair_resolver_exception"
    assert control.get_landing(blocked["identity"])["parking_reason"] == "conflict_repair_resolver_exception"


def test_durable_conflict_resolver_works_in_continuous_owner_window(tmp_path: Path):
    from types import SimpleNamespace
    from reverse_agent.platform_v1.conflict_repair import DurableConflictResolver
    from reverse_agent.platform_v1.run_store import TaskStore
    from reverse_agent.platform_v1.control_store import (
        OWNER_WINDOW_MODE,
        OWNER_WINDOW_RECEIPT,
        PlatformControlStore,
    )

    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    store = TaskStore(tmp_path / "cont.db")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "conflict-cont-v1",
        "owner_identity": "dddd2024",
        "policy_revision": 1,
        "starts_at": (now - timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
        "expires_at": (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        "repositories": ["dddd2024/Nerelan"],
        "capabilities": ["execute_task", "validate_task", "land_reviewed_pr"],
        "max_retries": 2,
        "confirmation": "ACTIVATE",
        "idempotency_key": "win-conflict-cont",
    })
    # Convert to continuous OWNER_WINDOW (expires_at="", confirmation_mode=OWNER_WINDOW) like production
    store._conn.execute(
        "UPDATE platform_autonomous_windows SET confirmation_mode=?, expires_at='' WHERE id=?",
        (OWNER_WINDOW_MODE, window.id),
    )
    goals = GoalService(store=store, control_store=control)
    goal = goals.create({
        "title": "Continuous conflict goal",
        "objective": "Resolve merge conflict in continuous OWNER_WINDOW",
        "repository": "dddd2024/Nerelan",
        "window_id": window.id,
        "idempotency_key": "goal-conflict-cont",
    })
    store._conn.execute(
        "UPDATE platform_goals SET status='RUNNING', window_id=? WHERE id=?",
        (window.id, goal.id),
    )
    store._conn.execute(
        "INSERT INTO platform_operation_receipts "
        "(id, window_id, operation_type, capability, repository, subject_id, decision, reason, "
        "input_digest, external_id, result, remaining_tasks, created_at, policy_revision, policy_digest, actor, "
        "confirmation_mode, preconditions_digest, budget_json, evidence_json) "
        "VALUES (?, ?, ?, 'execute_task', 'dddd2024/Nerelan', ?, 'allowed', 'owner_confirmed', "
        "'', '', '{}', 0, ?, 1, '', 'dddd2024', ?, '', '{}', ?)",
        (
            "rcpt-cont-1",
            window.id,
            OWNER_WINDOW_RECEIPT,
            goal.id,
            now.isoformat().replace("+00:00", "Z"),
            OWNER_WINDOW_MODE,
            json.dumps({
                "goal_id": goal.id, "goal_revision": goal.revision,
                "artifact_digest": goal.artifact_digest,
                "envelope": {"capabilities": ["execute_task", "land_reviewed_pr"]},
            }),
        ),
    )
    store._conn.commit()
    landing = control.ensure_landing(
        repository="dddd2024/Nerelan",
        goal_id=goal.id,
        pr_number=99,
        head_sha=pr_head,
        review_round=1,
    )
    store._conn.execute(
        "UPDATE platform_landing_state SET phase='BLOCKED', parking_reason='pull_request_merge_conflict' WHERE identity=?",
        (landing["identity"],),
    )
    store._conn.commit()
    blocked = control.get_landing(landing["identity"])

    class FakeDurable:
        def execute_durable_single(self, task_id: str, *, workspace_root: str, lease_owner: str = "task-api", preprepared_worktree=None):
            wt = Path(preprepared_worktree)
            # Verify an ACTIVE reservation exists during execution!
            active = store._conn.execute(
                "SELECT state FROM platform_budget_reservations WHERE task_id = ? AND state = 'ACTIVE'",
                (task_id,),
            ).fetchall()
            assert len(active) == 1
            (wt / "calc.py").write_text("def compute(x, bonus=0):\n    return x + 10 + bonus\n", encoding="utf-8")
            return SimpleNamespace(task_id=task_id, success=True)

    resolver = DurableConflictResolver(
        store=store,
        control_store=control,
        durable_service_factory=FakeDurable,
        model_resolver=lambda probe, goal=None, **_kwargs: {"executor_kind": "codex", "binding_ref": "b1"},
        workspace_root=tmp_path / "ws_cont",
        repo_dir_resolver=lambda repo_id: repo,
    )
    repairer = MergeConflictRepairer(
        control_store=control,
        worktree_root=tmp_path / "cws_cont",
        resolver=resolver,
        landing_loop=_live_loop(control, bare, pr_branch),
        repo_dir_resolver=lambda repo_id: repo,
    )
    res = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=True)
    assert res.status == "REPAIRED", res
    assert _git(["rev-parse", f"refs/heads/{pr_branch}"], cwd=bare) == res.new_head_sha
    # After completion, reservation is reconciled (no longer ACTIVE)
    still_active = store._conn.execute(
        "SELECT state FROM platform_budget_reservations WHERE state = 'ACTIVE'"
    ).fetchall()
    assert still_active == []
    # The durable link stays for recovery, while normal dispatch ignores it.
    assert not control.runnable_tasks(window.id)
    task = store.find_by_idempotency_key(f"conflict-repair:{blocked['identity']}")
    assert task is not None and control.goal_id_for_task(task.id) == goal.id
    assert control.list_goal_tasks(goal.id) == ()


@pytest.mark.parametrize("tampered", [False, True])
def test_completed_conflict_attempt_survives_restart(tmp_path: Path, tampered: bool):
    from reverse_agent.platform_v1.conflict_repair import DurableConflictResolver

    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)
    executions = []

    class FakeDurable:
        def execute_durable_single(self, task_id, *, preprepared_worktree, **_kwargs):
            executions.append(task_id)
            for status in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
                control.task_store.transition_to(task_id, status)
            (preprepared_worktree / "calc.py").write_text(
                "def compute(x, bonus=0):\n    return x + 10 + bonus\n", encoding="utf8",
            )
            return SimpleNamespace(success=True)

    def build(active, route):
        return MergeConflictRepairer(
            control_store=active, repo_dir=repo, worktree_root=tmp_path / "merge-worktrees",
            resolver=DurableConflictResolver(
                store=active.task_store, control_store=active, durable_service_factory=FakeDurable,
                model_resolver=route, workspace_root=tmp_path / "task-worktrees",
                repo_dir_resolver=lambda _repository: repo,
            ),
            landing_loop=_live_loop(active, bare, pr_branch),
        )

    first = build(control, lambda *_a, **_k: {"executor_kind": "codex", "binding_ref": "native"})
    assert first.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=False).status == "REPAIRED"
    assert len(executions) == 1
    restarted = PlatformControlStore(TaskStore(tmp_path / "control.db"))
    task_ws = tmp_path / "task-worktrees" / executions[0]
    if tampered:
        (task_ws / "calc.py").write_text("def compute(x, bonus=0):\n    return 0\n", encoding="utf8")

    def no_route(*_args, **_kwargs):
        pytest.fail("a restarted conflict repair routed a second model")

    result = build(restarted, no_route).repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch)
    assert len(executions) == 1
    assert result.status == ("FAILED" if tampered else "REPAIRED")
    assert _git(["rev-parse", f"refs/heads/{pr_branch}"], cwd=bare) == (pr_head if tampered else result.new_head_sha)


def test_durable_conflict_resolver_respects_quota_hold_without_dispatching(tmp_path: Path):
    from reverse_agent.platform_v1.conflict_repair import DurableConflictResolver

    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)
    store = control.task_store
    dispatched: list[str] = []
    settled: list[tuple[str, bool]] = []

    class FailIfCalledDurable:
        def execute_durable_single(self, *args, **kwargs):
            dispatched.append("called")
            raise AssertionError("must not dispatch when quota_preparer holds")

    resolver = DurableConflictResolver(
        store=store,
        control_store=control,
        durable_service_factory=FailIfCalledDurable,
        model_resolver=lambda probe, goal=None, **_kwargs: {"executor_kind": "codex", "binding_ref": "b1"},
        workspace_root=tmp_path / "task_ws",
        repo_dir_resolver=lambda repo_id: repo,
        quota_preparer=lambda task: {"status": "QUOTA_WAIT", "hold": True},
        dispatch_settler=lambda tid, claimed: settled.append((tid, claimed)),
    )
    repairer = MergeConflictRepairer(
        control_store=control,
        worktree_root=tmp_path / "conflict_ws",
        resolver=resolver,
        repo_dir_resolver=lambda repo_id: repo,
    )
    res = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=True)
    # A quota hold is temporary: the landing stays parked on its conflict, so the
    # repair scheduler picks it up again when capacity returns.
    assert res.status == "PENDING" and res.reason == "conflict_repair_quota_wait"
    assert dispatched == []
    assert len(settled) == 1 and settled[0][1] is False
    assert _git(["rev-parse", f"refs/heads/{pr_branch}"], cwd=bare) == pr_head
    after = control.get_landing(blocked["identity"])
    assert (after["phase"], after["parking_reason"]) == ("BLOCKED", "pull_request_merge_conflict")
    assert blocked["identity"] in {row["identity"] for row in control.list_conflict_blocked_landings()}


@pytest.mark.parametrize("remap_before_claim", [False, True])
def test_catalog_conflict_repair_fences_the_account_after_worktree_preparation(tmp_path, monkeypatch, remap_before_claim):
    from reverse_agent.model_access.service import discover_connection_models
    from reverse_agent.model_access.store import ModelProfileStore
    from reverse_agent.platform_v1 import conflict_repair
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    _, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)
    window = control.active_window()
    host = object.__new__(CombinedTrustedHost)
    host._control_store, host._task_store = control, control.task_store
    host._store = profiles = ModelProfileStore(state_path=tmp_path / "profiles.json")
    account = {"connection_id": "native", "name": "Native", "provider": "codex",
               "base_url": "https://example.invalid", "auth_method": "external_cli_session", "account_ref": "old"}
    profiles.upsert_connection(account)
    assert discover_connection_models(store=profiles, connection_id="native", live_enabled=True,
                                      native_codex_listing=lambda: ["gpt-6.3-astra"])["status"] == "discovered"
    profiles.bind_discovered_catalog("native")
    ref = profiles.list_bindings_public()[0]["binding_id"]
    now = time.time()
    readings = {"old": {"account_ref": "old", "source": "official", "observed_at": now,
                        "windows": [{"window": name, "used_percent": 5, "resets_at": now + 3600,
                                     "capacity_units": {"low": 100_000_000}} for name in ("five_hour", "weekly")]}}
    monkeypatch.setattr(host, "_subscription_quotas", lambda: readings)
    task_ws = tmp_path / "task_ws"
    remapped = []
    dispatched = []
    real_git = conflict_repair._run_git

    def git(*args, **kwargs):
        result = real_git(*args, **kwargs)
        command = args[0]
        if remap_before_claim and command[:2] == ["worktree", "add"] and Path(command[-2]).parent == task_ws:
            profiles.upsert_connection(dict(account, account_ref="new"))
            remapped.append(True)
        return result

    monkeypatch.setattr(conflict_repair, "_run_git", git)

    class FixtureExecutor:
        def execute_durable_single(self, task_id, *, preprepared_worktree, **kwargs):
            assert not remap_before_claim, "a stale account must never reach the executor"
            row = control.quota_reservations("old")[0]
            assert (row["task_id"], row["binding_ref"], row["quota_state"], row["state"]) == (
                task_id, ref, "OBSERVED", "ACTIVE")
            dispatched.append(task_id)
            (Path(preprepared_worktree) / "calc.py").write_text("def compute(x, bonus=0):\n    return x + 10 + bonus\n")
            return SimpleNamespace(task_id=task_id, success=True)

    resolver = conflict_repair.DurableConflictResolver(
        store=control.task_store, control_store=control, durable_service_factory=FixtureExecutor,
        model_resolver=lambda *_a, **_kw: {"executor_kind": "codex", "binding_ref": ref},
        workspace_root=task_ws, repo_dir_resolver=lambda *_a: repo, quota_preparer=host._prepare_task_quota,
        dispatch_settler=host._settle_task_dispatch,
    )
    repairer = MergeConflictRepairer(control_store=control, worktree_root=tmp_path / "conflict_ws",
                                     resolver=resolver, repo_dir_resolver=lambda *_a: repo)
    outcome = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=False)
    assert control.get_window(window.id).tasks_started == window.tasks_started + int(not remap_before_claim)
    if remap_before_claim:
        assert remapped == [True] and dispatched == []
        assert outcome.status != "REPAIRED"
        assert control.quota_reservations("old") == [] and host._forecast_evidence() == {}
    else:
        assert outcome.status == "REPAIRED" and len(dispatched) == 1


def test_a_pool_hold_raised_by_the_preparer_is_a_quota_wait_not_a_failure(tmp_path: Path):
    from reverse_agent.platform_v1.conflict_repair import DurableConflictResolver
    from reverse_agent.platform_v1.run_store import TaskStoreError

    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)

    def held(task):
        raise TaskStoreError("QUOTA_WAIT:pool_full:pool-a:3/3")

    resolver = DurableConflictResolver(
        store=control.task_store, control_store=control, durable_service_factory=lambda: None,
        model_resolver=lambda probe, goal=None, **_kwargs: {"executor_kind": "codex", "binding_ref": "b1"},
        workspace_root=tmp_path / "task_ws", repo_dir_resolver=lambda repo_id: repo, quota_preparer=held,
    )
    repairer = MergeConflictRepairer(control_store=control, worktree_root=tmp_path / "conflict_ws",
                                     resolver=resolver, repo_dir_resolver=lambda repo_id: repo)
    res = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=True)
    assert res.status == "PENDING" and res.reason == "conflict_repair_quota_wait"
    assert control.get_landing(blocked["identity"])["parking_reason"] == "pull_request_merge_conflict"


def test_a_completed_attempt_left_unsealed_with_an_active_claim_recovers_after_restart(tmp_path: Path):
    from reverse_agent.platform_v1.conflict_repair import DurableConflictResolver

    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)
    executions, reconciled = [], []

    class FakeDurable:
        def execute_durable_single(self, task_id, *, preprepared_worktree, **_kwargs):
            executions.append(task_id)
            for status in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
                control.task_store.transition_to(task_id, status)
            (preprepared_worktree / "calc.py").write_text(
                "def compute(x, bonus=0):\n    return x + 10 + bonus\n", encoding="utf8",
            )
            return SimpleNamespace(success=True)

    def build(active, route):
        return MergeConflictRepairer(
            control_store=active, repo_dir=repo, worktree_root=tmp_path / "merge-worktrees",
            resolver=DurableConflictResolver(
                store=active.task_store, control_store=active, durable_service_factory=FakeDurable,
                model_resolver=route, workspace_root=tmp_path / "task-worktrees",
                repo_dir_resolver=lambda _repository: repo,
                usage_reconciler=lambda task: reconciled.append(task.id),
            ),
            landing_loop=_live_loop(active, bare, pr_branch),
        )

    first = build(control, lambda *_a, **_k: {"executor_kind": "codex", "binding_ref": "native"})
    assert first.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=False).status == "REPAIRED"
    task_id = executions[0]
    # Simulate a process stop after durable completion, before sealing and settling.
    conn = control.task_store._conn
    conn.execute("DELETE FROM task_evidence WHERE task_id=? AND category='ConflictRepairResolution'", (task_id,))
    conn.execute("UPDATE platform_coordinator_claims SET status='ACTIVE' WHERE task_id=?", (task_id,))
    conn.execute("UPDATE platform_budget_reservations SET state='ACTIVE' WHERE task_id=?", (task_id,))
    conn.commit()
    reconciled.clear()

    restarted = PlatformControlStore(TaskStore(tmp_path / "control.db"))

    def no_route(*_args, **_kwargs):
        pytest.fail("a restarted conflict repair routed a second model")

    result = build(restarted, no_route).repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch)
    assert result.status == "REPAIRED" and len(executions) == 1
    task = restarted.task_store.get_task(task_id)
    assert any(ref["category"] == "ConflictRepairResolution" for ref in task.evidence_refs)
    status = restarted.task_store._conn.execute(
        "SELECT status FROM platform_coordinator_claims WHERE task_id=?", (task_id,)).fetchone()[0]
    assert status != "ACTIVE" and reconciled == [task_id]


def test_a_native_quota_pause_waits_then_resumes_the_same_checkpoint(tmp_path: Path):
    from reverse_agent.platform_v1.conflict_repair import DurableConflictResolver

    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)
    store = control.task_store
    window = control.active_window()
    store._conn.execute("UPDATE platform_autonomous_windows SET capabilities_json=? WHERE id=?",
                        (json.dumps([*window.capabilities, "resume_task"]), window.id))
    store._conn.commit()
    calls = []

    class PausingDurable:
        def execute_durable_single(self, task_id, *, preprepared_worktree, **_kwargs):
            calls.append(("execute", task_id))
            for status in ("PREPARING_WORKSPACE", "RUNNING"):
                store.transition_to(task_id, status)
            task = store.get_task(task_id)
            # What interrupt_for_quota leaves behind: a durable run and a QUOTA_WAIT task.
            store._conn.execute(
                "INSERT INTO durable_runs (run_id, task_id, execution_id, worktree_path, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, '2026-12-04T00:00:00Z', '2026-12-04T00:00:00Z')",
                ("run-" + task_id, task_id, task.execution_id, str(preprepared_worktree)))
            claim = store._conn.execute("SELECT window_id, owner, epoch FROM platform_coordinator_claims "
                                        "WHERE task_id=?", (task_id,)).fetchone()
            control._finalize_task_claim(window_id=claim["window_id"], task_id=task_id, owner=claim["owner"],
                epoch=claim["epoch"], claim_status="FAILED", count_completion=False,
                receipt_reason="native_quota_paused", receipt_result="quota_forecast_wait")
            store._conn.execute("UPDATE tasks SET status='QUOTA_WAIT', failure_classification='quota_paused' "
                                "WHERE id=?", (task_id,))
            store._conn.commit()
            return SimpleNamespace(success=False, failure_classification="quota_paused")

        def resume_single(self, *, task_id, lease_owner):
            calls.append(("resume", task_id))
            worktree = Path(store._conn.execute(
                "SELECT worktree_path FROM durable_runs WHERE task_id=?", (task_id,)).fetchone()[0])
            (worktree / "calc.py").write_text("def compute(x, bonus=0):\n    return x + 10 + bonus\n",
                                              encoding="utf-8")
            store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW', failure_classification='' "
                                "WHERE id=?", (task_id,))
            store._conn.commit()
            return SimpleNamespace(success=True)

    repairer = MergeConflictRepairer(
        control_store=control, repo_dir=repo, worktree_root=tmp_path / "merge-worktrees",
        resolver=DurableConflictResolver(
            store=store, control_store=control, durable_service_factory=PausingDurable,
            model_resolver=lambda *_a, **_k: {"executor_kind": "codex", "binding_ref": "native"},
            workspace_root=tmp_path / "task-worktrees", repo_dir_resolver=lambda _repository: repo,
        ),
        landing_loop=_live_loop(control, bare, pr_branch),
    )
    paused = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=False)
    assert paused.status == "PENDING" and paused.reason == "conflict_repair_quota_wait"
    after = control.get_landing(blocked["identity"])
    assert (after["phase"], after["parking_reason"]) == ("BLOCKED", "pull_request_merge_conflict")
    assert blocked["identity"] in {row["identity"] for row in control.list_conflict_blocked_landings()}

    # Without a fresh quota reservation the claim is refused: still a wait, not a failure.
    waiting = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=False)
    assert waiting.status == "PENDING" and waiting.reason == "conflict_repair_quota_wait"
    assert control.get_landing(blocked["identity"])["parking_reason"] == "pull_request_merge_conflict"

    # Once the ordinary quota admission grants the claim (its pause-proof checks are
    # covered by the coordinator's own tests), the same checkpoint is resumed.
    def granted(*, window_id, task_id, owner, lease_ms, **_kwargs):
        store._conn.execute("UPDATE platform_coordinator_claims SET status='ACTIVE', epoch=epoch+1, "
                            "expires_at_ms=? WHERE task_id=?", (2**62, task_id))
        store._conn.commit()
        epoch = store._conn.execute("SELECT epoch FROM platform_coordinator_claims WHERE task_id=?",
                                    (task_id,)).fetchone()[0]
        return epoch, control.get_window(window_id)

    control.claim_task = granted
    resumed = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=False)
    assert resumed.status == "REPAIRED", resumed
    task_id = calls[0][1]
    assert calls == [("execute", task_id), ("resume", task_id)]


def test_a_repaired_head_that_conflicts_again_is_parked_without_a_second_repair(tmp_path: Path):
    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)
    resolved = []

    def resolver(wt: Path, conflicted: tuple[str, ...], ctx: dict) -> bool:
        resolved.append(ctx["head_sha"])
        (wt / "calc.py").write_text("def compute(x, bonus=0):\n    return x + 10 + bonus\n", encoding="utf-8")
        return True

    repairer = MergeConflictRepairer(control_store=control, repo_dir=repo, worktree_root=tmp_path / "wt",
                                     resolver=resolver, landing_loop=_live_loop(control, bare, pr_branch))
    first = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=True)
    assert first.status == "REPAIRED"
    # Main conflicts again with the repaired head: its review provenance needs the
    # producer's accepted commit as the merge's first parent, so no second repair.
    control.task_store._conn.execute(
        "UPDATE platform_landing_state SET phase='BLOCKED', parking_reason='pull_request_merge_conflict' "
        "WHERE identity=?", (first.new_landing_identity,))
    control.task_store._conn.commit()
    again = control.get_landing(first.new_landing_identity)
    second = repairer.repair_landing(again, main_sha=main_sha, pr_branch=pr_branch, push=True)
    assert (second.status, second.reason) == ("SKIPPED", "conflict_repair_round_limit")
    assert resolved == [pr_head]
    assert _git(["rev-parse", f"refs/heads/{pr_branch}"], cwd=bare) == first.new_head_sha


def test_a_failed_attempt_does_not_use_up_the_repair_round_of_a_later_head(tmp_path: Path):
    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)
    failed = MergeConflictRepairer(control_store=control, repo_dir=repo, worktree_root=tmp_path / "wt",
                                   resolver=lambda *_args: False)
    first = failed.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=False)
    assert (first.status, first.reason) == ("FAILED", "conflict_repair_resolver_returned_false")

    # The author pushes a new head that still conflicts with main.
    _git(["checkout", pr_branch], cwd=repo)
    (repo / "notes.txt").write_text("follow-up\n", encoding="utf-8")
    _git(["add", "."], cwd=repo)
    _git(["commit", "-m", "follow-up"], cwd=repo)
    new_head = _git(["rev-parse", "HEAD"], cwd=repo)
    _git(["push", "origin", pr_branch], cwd=repo)
    landing = control.ensure_landing(repository="dddd2024/Nerelan", goal_id=blocked["goal_id"], pr_number=42,
                                     head_sha=new_head, review_round=1)
    control.lease_landing_tick(landing["identity"], 1000)
    later = control.finish_landing_tick(landing["identity"], "BLOCKED", "pull_request_merge_conflict", 0,
                                        lease=1000 + 300000)
    assert control.count_conflict_repairs(blocked["goal_id"], 42) == 0

    def resolver(wt: Path, conflicted: tuple[str, ...], ctx: dict) -> bool:
        (wt / "calc.py").write_text("def compute(x, bonus=0):\n    return x + 10 + bonus\n", encoding="utf-8")
        return True

    repaired = MergeConflictRepairer(control_store=control, repo_dir=repo, worktree_root=tmp_path / "wt",
                                     resolver=resolver, landing_loop=_live_loop(control, bare, pr_branch))
    second = repaired.repair_landing(later, main_sha=main_sha, pr_branch=pr_branch, push=True)
    assert second.status == "REPAIRED", second
    assert control.count_conflict_repairs(blocked["goal_id"], 42) == 1


def _main_changes_governance(repo: Path) -> str:
    _git(["checkout", "main"], cwd=repo)
    (repo / "AGENTS.md").write_text("# Governance updated on main\n", encoding="utf-8")
    _git(["add", "."], cwd=repo)
    _git(["commit", "-m", "main: governance update"], cwd=repo)
    _git(["push", "origin", "main"], cwd=repo)
    return _git(["rev-parse", "HEAD"], cwd=repo)


def test_main_changes_to_protected_paths_are_not_attributed_to_the_resolver(tmp_path: Path):
    bare, repo, pr_head, _main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    main_sha = _main_changes_governance(repo)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)

    def resolver(wt: Path, conflicted: tuple[str, ...], ctx: dict) -> bool:
        assert conflicted == ("calc.py",)
        (wt / "calc.py").write_text("def compute(x, bonus=0):\n    return x + 10 + bonus\n", encoding="utf-8")
        return True

    repairer = MergeConflictRepairer(control_store=control, repo_dir=repo, worktree_root=tmp_path / "wt",
                                     resolver=resolver, landing_loop=_live_loop(control, bare, pr_branch))
    res = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=True)
    assert res.status == "REPAIRED", res
    assert _git(["show", f"{res.new_head_sha}:AGENTS.md"], cwd=bare) == "# Governance updated on main"


def test_a_resolver_edit_to_a_protected_path_is_still_refused(tmp_path: Path):
    bare, repo, pr_head, _main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    main_sha = _main_changes_governance(repo)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)

    def resolver(wt: Path, conflicted: tuple[str, ...], ctx: dict) -> bool:
        (wt / "calc.py").write_text("def compute(x, bonus=0):\n    return x + 10 + bonus\n", encoding="utf-8")
        (wt / "AGENTS.md").write_text("# Rewritten by the resolver\n", encoding="utf-8")
        return True

    repairer = MergeConflictRepairer(control_store=control, repo_dir=repo, worktree_root=tmp_path / "wt",
                                     resolver=resolver, landing_loop=_live_loop(control, bare, pr_branch))
    res = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=True)
    assert (res.status, res.reason) == ("FAILED", "conflict_repair_refused_protected_path")
    assert _git(["rev-parse", f"refs/heads/{pr_branch}"], cwd=bare) == pr_head


@pytest.mark.parametrize("reason", [
    "conflict_repair_resolver_returned_false", "conflict_repair_markers_remain",
    "conflict_repair_validation_failed", "conflict_repair_refused_protected_path",
    "conflict_repair_merge_state_mutated",
])
def test_model_failures_are_not_rearmed_after_authority_change(tmp_path: Path, reason: str):
    control, blocked = _setup_conflict_landing(tmp_path, "a" * 40)
    identity = blocked["identity"]
    control.prepare_conflict_repair(identity, "old-host")
    control.transition_conflict_landing(identity, phase="BLOCKED", parking_reason=reason)
    assert control.prepare_conflict_repair(identity, "new-host")["parking_reason"] == reason
    assert control.count_conflict_repairs(blocked["goal_id"], 42) == 0


@pytest.mark.parametrize("suffix,rearmed", [
    ("executor_dispatch_failed", True),
    ("cleanup_unconfirmed", False), ("ambiguous_external_operation", False),
    ("stream_budget_abort_unknown", False), ("server_transport_internal_failure", False),
    ("not_a_host_class", False),
])
def test_persisted_host_failure_reason_rearms_only_for_a_settled_host_class(
        tmp_path: Path, suffix: str, rearmed: bool):
    """Both re-arm entry points validate the reason's class, not only its prefix."""
    reason = "conflict_repair_host_failure:" + suffix
    for entry in ("prepare", "scan"):
        (tmp_path / entry).mkdir()
        control, blocked = _setup_conflict_landing(tmp_path / entry, "a" * 40)
        identity = blocked["identity"]
        control.prepare_conflict_repair(identity, "old-host")
        control.transition_conflict_landing(identity, phase="BLOCKED", parking_reason=reason)
        if entry == "prepare":
            control.prepare_conflict_repair(identity, "new-host")
        else:
            control.rearm_host_conflict_repairs(control.active_window().id, "new-host")
        expected = "pull_request_merge_conflict" if rearmed else reason
        assert control.get_landing(identity)["parking_reason"] == expected, entry


def test_host_failure_rearms_once_per_authority_and_preserves_evidence(tmp_path: Path):
    control, blocked = _setup_conflict_landing(tmp_path, "a" * 40)
    identity = blocked["identity"]
    reason = "conflict_repair_repo_unavailable"
    control.prepare_conflict_repair(identity, "old-host")
    control.transition_conflict_landing(identity, phase="BLOCKED", parking_reason=reason)
    assert control.prepare_conflict_repair(identity, "old-host")["parking_reason"] == reason
    assert control.prepare_conflict_repair(identity, "")["parking_reason"] == reason
    restarted = PlatformControlStore(TaskStore(tmp_path / "control.db"))
    assert restarted.prepare_conflict_repair(identity, "new-host")["parking_reason"] == "pull_request_merge_conflict"
    row = restarted._conn.execute(
        "SELECT rearmed_from FROM platform_conflict_repair_attempts WHERE identity=? AND authority=?",
        (identity, "new-host")).fetchone()
    assert json.loads(row[0]) == {"authority": "old-host", "reason": reason}
    restarted.transition_conflict_landing(identity, phase="BLOCKED", parking_reason=reason)
    assert restarted.prepare_conflict_repair(identity, "new-host")["parking_reason"] == reason
    restarted.finish_landing_tick(identity, "SUPERSEDED", reason, 0)
    assert restarted.prepare_conflict_repair(identity, "third-host")["phase"] == "SUPERSEDED"


def test_coordinator_repairs_host_failure_after_deploy(tmp_path: Path):
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter
    from reverse_agent.platform_v1.unattended_coordinator import UnattendedCoordinator

    bare, repo, head, main, branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, head)
    loop = _live_loop(control, bare, branch)

    def resolve(wt, files, context):
        (wt / "calc.py").write_text("def compute(x, bonus=0):\n    return x + 10 + bonus\n", encoding="utf-8")
        return True

    repairer = MergeConflictRepairer(control_store=control, repo_dir=tmp_path / "missing",
        worktree_root=tmp_path / "wt", resolver=resolve, landing_loop=loop)
    assert repairer.repair_landing(blocked, main_sha=main, pr_branch=branch,
        execution_authority_sha="old-host").reason == "conflict_repair_repo_unavailable"
    repairer.repo_dir = repo
    coord = UnattendedCoordinator(store=control.task_store, control_store=control,
        autonomy=loop.autonomy, router=ExecutorRouter(), workspace_root=tmp_path / "ws",
        landing_loop=loop, conflict_repairer=repairer, execution_authority_sha="new-host")
    coord._advance_landing(control.active_window())
    assert control.get_landing(blocked["identity"])["phase"] == "SUPERSEDED"
    assert control.count_conflict_repairs(blocked["goal_id"], 42) == 1
    coord._advance_landing(control.active_window())
    assert control.count_conflict_repairs(blocked["goal_id"], 42) == 1


@pytest.mark.parametrize("stale", ["main", "head", "merge_head", "missing"])
def test_stale_conflict_attempt_uses_a_new_task(tmp_path: Path, stale: str):
    from reverse_agent.platform_v1.conflict_repair import DurableConflictResolver

    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)
    executions = []

    class FakeDurable:
        def execute_durable_single(self, task_id, *, preprepared_worktree, **_kwargs):
            executions.append(task_id)
            for status in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
                control.task_store.transition_to(task_id, status)
            (preprepared_worktree / "calc.py").write_text(
                "def compute(x, bonus=0):\n    return x + 10 + bonus\n", encoding="utf8",
            )
            return SimpleNamespace(success=True)

    def build(active, route):
        return MergeConflictRepairer(
            control_store=active, repo_dir=repo, worktree_root=tmp_path / "merge-worktrees",
            resolver=DurableConflictResolver(
                store=active.task_store, control_store=active, durable_service_factory=FakeDurable,
                model_resolver=route, workspace_root=tmp_path / "task-worktrees",
                repo_dir_resolver=lambda _repository: repo,
            ),
            landing_loop=_live_loop(active, bare, pr_branch),
        )

    first = build(control, lambda *_a, **_k: {"executor_kind": "codex", "binding_ref": "native"})
    assert first.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=False).status == "REPAIRED"
    assert len(executions) == 1
    restarted = PlatformControlStore(TaskStore(tmp_path / "control.db"))
    task_ws = tmp_path / "task-worktrees" / executions[0]
    if stale == "main":
        (repo / "extra.txt").write_text("main advanced", encoding="utf-8")
        _git(["add", "extra.txt"], cwd=repo)
        _git(["commit", "-m", "advance main"], cwd=repo)
        main_sha = _git(["rev-parse", "HEAD"], cwd=repo)
        _git(["push", "origin", "main"], cwd=repo)
    elif stale == "head":
        _git(["update-ref", "HEAD", main_sha], cwd=task_ws)
    elif stale == "missing":
        task_ws.rename(task_ws.with_name(task_ws.name + "-preserved"))
    else:
        merge_head_path = Path(_git(["rev-parse", "--git-path", "MERGE_HEAD"], cwd=task_ws))
        if not merge_head_path.is_absolute():
            merge_head_path = task_ws / merge_head_path
        merge_head_path.write_text(pr_head + "\n", encoding="utf-8")
    result = build(restarted, lambda *_a, **_k: {
        "executor_kind": "codex", "binding_ref": "native",
    }).repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch)
    assert len(executions) == 2
    assert executions[0] != executions[1]
    assert result.status == "REPAIRED"
    assert _git(["rev-parse", f"refs/heads/{pr_branch}"], cwd=bare) == result.new_head_sha


@pytest.mark.parametrize("started", ["", "run", "claim"])
@pytest.mark.parametrize("raised_hold", [False, True])
def test_quota_held_conflict_attempt_reroutes_once_only_before_start(tmp_path: Path, started, raised_hold):
    from reverse_agent.platform_v1.conflict_repair import DurableConflictResolver
    from reverse_agent.platform_v1.run_store import TaskStoreError

    _, repo, head, main_sha, branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, head)
    store = control.task_store
    routes = []
    prepared = []

    def route(probe, **kwargs):
        routes.append((probe, kwargs))
        binding = "b2" if kwargs.get("quota_held_binding") == "b1" else "b1"
        return {"executor_kind": "codex", "binding_ref": binding, "model_id": binding, "tier": 3}

    def prepare(task):
        prepared.append(task.binding_ref)
        if len(prepared) == 1 and started == "claim":
            control.claim_task(window_id=control.get_goal(blocked["goal_id"]).window_id,
                               task_id=task.id, owner="other", lease_ms=60000,
                               expected_binding=task.binding_ref)
        if len(prepared) == 1 and started == "run":
            store._conn.execute(
                "INSERT INTO durable_runs (run_id, task_id, execution_id, worktree_path, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, '2026-12-04T00:00:00Z', '2026-12-04T00:00:00Z')",
                ("run-test", task.id, task.execution_id, str(tmp_path / "checkpoint")))
            store._conn.commit()
        control.note_dispatch_hold(task.id, binding_ref=task.binding_ref,
                                   verdict={"decision": "quota_wait", "reason": "quota_capacity"})
        if raised_hold:
            raise TaskStoreError("QUOTA_WAIT:pool_full")
        return {"status": "QUOTA_WAIT", "hold": True}

    resolver = DurableConflictResolver(
        store=store, control_store=control, durable_service_factory=lambda: pytest.fail("must not execute"),
        model_resolver=route, workspace_root=tmp_path / "tasks", repo_dir_resolver=lambda _: repo,
        quota_preparer=prepare,
    )
    repairer = MergeConflictRepairer(control_store=control, worktree_root=tmp_path / "repairs",
                                     resolver=resolver, repo_dir_resolver=lambda _: repo)
    for _ in range(2):
        result = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=branch, push=True)
        assert (result.status, result.reason) == ("PENDING", "conflict_repair_quota_wait")
    task = store.find_by_idempotency_key("conflict-repair:" + blocked["identity"])
    assert task.binding_ref == ("b1" if started else "b2")
    assert prepared == ["b1", "b1" if started else "b2"]
    reroutes = [e for e in store.get_events(task.id) if e.metadata.get("reroute_reason")]
    assert len(reroutes) == (0 if started else 1)
    if not started:
        assert reroutes[0].type == "MODEL_SELECTED"
        assert reroutes[0].metadata["reroute_reason"] == "quota_hold"
        assert routes[0][0] == routes[1][0]
        assert routes[1][1]["quota_held_binding"] == "b1"
        assert len(routes) == 2
    assert blocked["identity"] in {row["identity"] for row in control.list_conflict_blocked_landings()}


@pytest.mark.parametrize("candidate,guard_skip", [
    ({"tier": 2}, False),
    ({"liveness": {"fallback": True}}, False),
    ({"model_id": "a"}, False),
    ({}, True),
])
def test_conflict_quota_reroute_keeps_model_floor_identity_and_account_guard(candidate, guard_skip, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from reverse_agent.platform_v1.conflict_repair import DurableConflictResolver
    from reverse_agent.platform_v1 import goal_service

    route = dict(executor_kind="codex", binding_ref="b", model_id="b", tier=3)
    route.update(candidate)
    store = SimpleNamespace(get_events=lambda _: [SimpleNamespace(
        type="MODEL_SELECTED", metadata={"binding_ref": "a", "model_id": "a", "tier": 3})])
    monkeypatch.setattr("reverse_agent.platform_v1.model_router.store_groups", lambda _: ())
    monkeypatch.setattr(goal_service, "_reroute_guard_skip", lambda *_: (guard_skip, "account"))
    resolver = DurableConflictResolver(
        store=store, control_store=SimpleNamespace(), durable_service_factory=lambda: None,
        model_resolver=lambda *_a, **_k: route, workspace_root=tmp_path,
        repo_dir_resolver=lambda _: None,
    )
    monkeypatch.setattr(resolver, "_has_durable_run", lambda _: False)
    # Any attempt to use the absent ControlStore reroute method fails this test.
    resolver._reroute_quota_held(SimpleNamespace(id="task", status="QUEUED", binding_ref="a"),
                                SimpleNamespace(), 42, "a" * 40)


# --- #1912: host/executor failures of a repair attempt are re-armable ---------------------

_RESOLVED_CALC = "def compute(x, bonus=0):\n    return x + 10 + bonus\n"


class _ScriptedDurable:
    """Durable execution whose attempts follow a script: a failure class, or '' for success."""

    def __init__(self, store, script: list[str], executions: list[str]):
        self.store, self.script, self.executions = store, script, executions

    def __call__(self):
        return self

    def execute_durable_single(self, task_id, *, preprepared_worktree, **_kwargs):
        self.executions.append(task_id)
        failure = self.script.pop(0)
        for status in ("PREPARING_WORKSPACE", "RUNNING"):
            self.store.transition_to(task_id, status)
        if failure:
            self.store._conn.execute(
                "UPDATE tasks SET status='FAILED', failure_classification=? WHERE id=?", (failure, task_id))
            self.store._conn.commit()
            return SimpleNamespace(success=False, failure_classification=failure)
        (preprepared_worktree / "calc.py").write_text(_RESOLVED_CALC, encoding="utf-8")
        for status in ("VALIDATING", "READY_FOR_REVIEW"):
            self.store.transition_to(task_id, status)
        return SimpleNamespace(success=True)


def _durable_repairer(tmp_path, control, repo, bare, pr_branch, durable, *, preparer=None):
    from reverse_agent.platform_v1.conflict_repair import DurableConflictResolver

    return MergeConflictRepairer(
        control_store=control, repo_dir=repo, worktree_root=tmp_path / "merge-worktrees",
        resolver=DurableConflictResolver(
            store=control.task_store, control_store=control, durable_service_factory=durable,
            model_resolver=lambda *_a, **_k: {"executor_kind": "codex", "binding_ref": "native"},
            workspace_root=tmp_path / "task-worktrees", repo_dir_resolver=lambda _repository: repo,
            quota_preparer=preparer,
        ),
        landing_loop=_live_loop(control, bare, pr_branch),
    )


def test_executor_launch_failure_parks_as_host_failure_and_a_new_authority_runs_a_fresh_attempt(tmp_path: Path):
    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)
    identity, window_id = blocked["identity"], control.active_window().id
    executions: list[str] = []
    durable = _ScriptedDurable(control.task_store, ["codex_tool_launch_failed", ""], executions)
    repairer = _durable_repairer(tmp_path, control, repo, bare, pr_branch, durable)

    first = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=False,
                                    execution_authority_sha="old-host")
    reason = "conflict_repair_host_failure:codex_tool_launch_failed"
    assert (first.status, first.reason) == ("FAILED", reason)
    assert control.get_landing(identity)["parking_reason"] == reason

    # The same authority never retries it; a newer host re-arms it exactly once.
    control.rearm_host_conflict_repairs(window_id, "old-host")
    assert control.get_landing(identity)["parking_reason"] == reason
    control.rearm_host_conflict_repairs(window_id, "new-host")
    rearmed = control.get_landing(identity)
    assert (rearmed["phase"], rearmed["parking_reason"]) == ("BLOCKED", "pull_request_merge_conflict")

    # The failed task (same key, retained worktree) is not reused: a fresh attempt runs.
    second = repairer.repair_landing(rearmed, main_sha=main_sha, pr_branch=pr_branch, push=False,
                                     execution_authority_sha="new-host")
    assert second.status == "REPAIRED", second
    assert len(executions) == 2 and executions[0] != executions[1]
    assert control.task_store.get_task(executions[0]).status == "FAILED"
    assert (tmp_path / "task-worktrees" / executions[0]).is_dir()


@pytest.mark.parametrize("unsettled", [
    "cleanup_unconfirmed", "ambiguous_external_operation", "stream_budget_abort_unknown",
    "server_transport_internal_failure"])
def test_unsettled_attempt_is_held_and_never_replaced(tmp_path: Path, unsettled: str):
    """An attempt whose execution may still be live (process tree not confirmed stopped,
    an existing external operation, an unconfirmed abort) must not get a sibling."""
    from reverse_agent.platform_v1.conflict_repair import is_host_failure_class
    from reverse_agent.platform_v1.model_profiles import HOST_PLUMBING_CLASSES
    from reverse_agent.platform_v1.model_availability import HOST_RETRY_CLASSES
    assert unsettled in HOST_PLUMBING_CLASSES | HOST_RETRY_CLASSES
    assert not is_host_failure_class(unsettled)
    assert unsettled not in PlatformControlStore._host_failure_classes()
    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)
    identity, window_id = blocked["identity"], control.active_window().id
    executions: list[str] = []
    durable = _ScriptedDurable(control.task_store, [unsettled, ""], executions)
    repairer = _durable_repairer(tmp_path, control, repo, bare, pr_branch, durable)

    first = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=False,
                                    execution_authority_sha="old-host")
    assert (first.status, first.reason) == ("FAILED", "conflict_repair_resolver_returned_false")
    # Neither a newer authority's re-arm nor a direct retry replaces the uncertain attempt.
    control.rearm_host_conflict_repairs(window_id, "new-host")
    landing = control.get_landing(identity)
    assert landing["parking_reason"] == "conflict_repair_resolver_returned_false"
    again = repairer.repair_landing(dict(landing, parking_reason="pull_request_merge_conflict"),
                                    main_sha=main_sha, pr_branch=pr_branch, push=False,
                                    execution_authority_sha="new-host")
    assert again.status in {"FAILED", "SKIPPED"}, again
    assert len(executions) == 1


def test_logical_failure_of_an_attempt_is_never_rearmed(tmp_path: Path):
    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)
    identity, window_id = blocked["identity"], control.active_window().id
    executions: list[str] = []
    durable = _ScriptedDurable(control.task_store, ["model_refused"], executions)
    repairer = _durable_repairer(tmp_path, control, repo, bare, pr_branch, durable)

    first = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=False,
                                    execution_authority_sha="old-host")
    assert (first.status, first.reason) == ("FAILED", "conflict_repair_resolver_returned_false")
    control.rearm_host_conflict_repairs(window_id, "new-host")
    control.prepare_conflict_repair(identity, "third-host")
    assert control.get_landing(identity)["parking_reason"] == "conflict_repair_resolver_returned_false"
    assert len(executions) == 1


def test_legacy_resolver_false_after_a_host_launch_failure_is_rearmed_and_repaired(tmp_path: Path):
    """A landing parked before #1912 with the collapsed reason, and no attempt rows at all."""
    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)
    identity, window_id = blocked["identity"], control.active_window().id
    executions: list[str] = []
    durable = _ScriptedDurable(control.task_store, ["codex_tool_launch_failed", ""], executions)
    repairer = _durable_repairer(tmp_path, control, repo, bare, pr_branch, durable)
    repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=False)
    # Reproduce the legacy production row: the real collapsed reason and no attempt rows.
    conn = control.task_store._conn
    conn.execute("UPDATE platform_landing_state SET parking_reason=? WHERE identity=?",
                 ("conflict_repair_resolver_returned_false", identity))
    conn.execute("DELETE FROM platform_conflict_repair_attempts WHERE identity=?", (identity,))
    conn.commit()

    control.rearm_host_conflict_repairs(window_id, "new-host")
    rearmed = control.get_landing(identity)
    assert rearmed["parking_reason"] == "pull_request_merge_conflict"
    row = conn.execute("SELECT rearmed_from FROM platform_conflict_repair_attempts WHERE identity=? "
                       "AND authority='new-host'", (identity,)).fetchone()
    assert json.loads(row[0]) == {"authority": "", "reason": "conflict_repair_resolver_returned_false",
                                  "legacy": True}
    result = repairer.repair_landing(rearmed, main_sha=main_sha, pr_branch=pr_branch, push=False,
                                     execution_authority_sha="new-host")
    assert result.status == "REPAIRED", result
    assert len(executions) == 2 and executions[0] != executions[1]


def test_legacy_resolver_false_before_execution_is_rearmed_once_per_authority(tmp_path: Path):
    """#1876's shape: the resolver gave up during host-side admission; the task stayed QUEUED."""
    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)
    identity, window_id = blocked["identity"], control.active_window().id
    executions: list[str] = []
    admission = {"status": "BLOCKED"}
    durable = _ScriptedDurable(control.task_store, [""], executions)
    repairer = _durable_repairer(tmp_path, control, repo, bare, pr_branch, durable,
                                 preparer=lambda _task: dict(admission))

    first = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=False,
                                    execution_authority_sha="old-host")
    assert (first.status, first.reason) == ("FAILED", "conflict_repair_resolver_returned_false")
    assert executions == []
    control.rearm_host_conflict_repairs(window_id, "old-host")
    assert control.get_landing(identity)["parking_reason"] == "conflict_repair_resolver_returned_false"

    admission["status"] = "ADMITTED"
    control.rearm_host_conflict_repairs(window_id, "new-host")
    rearmed = control.get_landing(identity)
    assert rearmed["parking_reason"] == "pull_request_merge_conflict"
    result = repairer.repair_landing(rearmed, main_sha=main_sha, pr_branch=pr_branch, push=False,
                                     execution_authority_sha="new-host")
    assert result.status == "REPAIRED", result
    assert len(executions) == 1


@pytest.mark.parametrize("failure", ["model_refused", "validation_failed", "model_review_rejected"])
def test_legacy_resolver_false_after_a_logical_task_failure_stays_parked(tmp_path: Path, failure: str):
    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)
    identity, window_id = blocked["identity"], control.active_window().id
    durable = _ScriptedDurable(control.task_store, [failure], [])
    repairer = _durable_repairer(tmp_path, control, repo, bare, pr_branch, durable)
    repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=False)
    conn = control.task_store._conn
    conn.execute("DELETE FROM platform_conflict_repair_attempts WHERE identity=?", (identity,))
    conn.commit()
    control.rearm_host_conflict_repairs(window_id, "new-host")
    assert control.prepare_conflict_repair(identity, "new-host")["parking_reason"] == \
        "conflict_repair_resolver_returned_false"
