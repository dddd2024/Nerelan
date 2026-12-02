"""Provider-free end-to-end tests for bounded autonomous DIRTY-PR conflict repair."""
from __future__ import annotations

import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from reverse_agent.platform_v1.autonomy import AutonomyService, CapabilityRegistry
from reverse_agent.platform_v1.conflict_repair import (
    MergeConflictRepairer,
    is_protected_conflict_path,
)
from reverse_agent.platform_v1.control_store import PlatformControlStore
from reverse_agent.platform_v1.goal_service import GoalService
from reverse_agent.platform_v1.run_store import TaskStore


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
    # Temporary worktree cleaned up
    assert list((tmp_path / "wt").iterdir()) == []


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
    )
    res = repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=True)
    assert res.status == "FAILED"
    assert res.reason == "conflict_repair_push_failed"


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
    from types import SimpleNamespace
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter
    from reverse_agent.platform_v1.unattended_coordinator import UnattendedCoordinator

    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())

    def resolver(wt: Path, conflicted: tuple[str, ...], ctx: dict) -> bool:
        (wt / "calc.py").write_text("def compute(x, bonus=0):\n    return x + 10 + bonus\n", encoding="utf-8")
        return True

    repairer = MergeConflictRepairer(
        control_store=control,
        repo_dir=repo,
        worktree_root=tmp_path / "wt",
        resolver=resolver,
    )
    fake_github = SimpleNamespace(
        observe_pr=lambda st: {
            "state": "OPEN",
            "head_sha": pr_head,
            "main_sha": main_sha,
            "head_branch": pr_branch,
        }
    )
    fake_loop = SimpleNamespace(github=fake_github, tick=lambda *a, **k: None)
    coord = UnattendedCoordinator(
        store=control.task_store,
        control_store=control,
        autonomy=autonomy,
        router=ExecutorRouter(),
        workspace_root=tmp_path / "ws",
        landing_loop=fake_loop,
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
    from types import SimpleNamespace
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter
    from reverse_agent.platform_v1.unattended_coordinator import UnattendedCoordinator

    bare, repo, pr_head, main_sha, pr_branch = _make_conflicting_repo(tmp_path)
    control, blocked = _setup_conflict_landing(tmp_path, pr_head)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())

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
    )

    # Simulate crash right after git push succeeds, before local DB commit
    orig_complete = control.complete_conflict_repair_landing

    def crashing_complete(**kwargs):
        raise RuntimeError("simulated_host_crash_after_push")

    monkeypatch.setattr(control, "complete_conflict_repair_landing", crashing_complete)
    try:
        repairer.repair_landing(blocked, main_sha=main_sha, pr_branch=pr_branch, push=True)
    except RuntimeError as exc:
        assert "simulated_host_crash_after_push" in str(exc)

    # Remote branch HAS advanced, while local DB row is STILL BLOCKED/pull_request_merge_conflict
    pushed_head = _git(["rev-parse", f"refs/heads/{pr_branch}"], cwd=bare)
    assert pushed_head != pr_head
    assert control.get_landing(blocked["identity"])["phase"] == "BLOCKED"
    assert len(resolver_calls) == 1

    # Host restarts: restore DB method and run next coordinator tick
    monkeypatch.setattr(control, "complete_conflict_repair_landing", orig_complete)
    fake_github = SimpleNamespace(
        observe_pr=lambda st: {
            "state": "OPEN",
            "head_sha": pushed_head,
            "main_sha": main_sha,
            "head_branch": pr_branch,
        }
    )
    fake_loop = SimpleNamespace(github=fake_github, tick=lambda *a, **k: None)
    coord = UnattendedCoordinator(
        store=control.task_store,
        control_store=control,
        autonomy=autonomy,
        router=ExecutorRouter(),
        workspace_root=tmp_path / "ws",
        landing_loop=fake_loop,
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
    from types import SimpleNamespace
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

    class FakeDurableService:
        def execute_durable_single(self, task_id: str, *, workspace_root: str, lease_owner: str = "task-api", preprepared_worktree=None):
            assert lease_owner == "conflict-repair"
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
    )
    repairer = MergeConflictRepairer(
        control_store=control,
        worktree_root=tmp_path / "conflict_ws",
        resolver=resolver,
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
    # Task worktree was cleaned up
    assert not list((tmp_path / "task_ws").glob("task-*"))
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
        "'', '', '{}', 0, ?, 1, '', 'dddd2024', ?, '', '{}', '{}')",
        (
            "rcpt-cont-1",
            window.id,
            OWNER_WINDOW_RECEIPT,
            goal.id,
            now.isoformat().replace("+00:00", "Z"),
            OWNER_WINDOW_MODE,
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
        model_resolver=lambda probe, goal=None: {"executor_kind": "codex", "binding_ref": "b1"},
        workspace_root=tmp_path / "ws_cont",
        repo_dir_resolver=lambda repo_id: repo,
    )
    repairer = MergeConflictRepairer(
        control_store=control,
        worktree_root=tmp_path / "cws_cont",
        resolver=resolver,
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
    # Ephemeral goal link was removed so runnable_tasks() never sees the conflict-repair task
    assert not control.runnable_tasks(window.id)
    assert store._conn.execute("SELECT 1 FROM platform_goal_task_links").fetchall() == []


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
        model_resolver=lambda probe, goal=None: {"executor_kind": "codex", "binding_ref": "b1"},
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
    assert res.status == "FAILED" and res.reason == "conflict_repair_resolver_returned_false"
    assert dispatched == []
    assert len(settled) == 1 and settled[0][1] is False
    assert _git(["rev-parse", f"refs/heads/{pr_branch}"], cwd=bare) == pr_head
