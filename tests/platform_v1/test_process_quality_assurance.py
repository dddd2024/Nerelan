"""Process-quality contract & counterexample verification for low-cost runs (#1507)."""
from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1 import functional_validation as fv
from reverse_agent.platform_v1.control_store import PlatformControlStore
from reverse_agent.platform_v1.quick_start import task_verifiability, team_tasks
from reverse_agent.platform_v1.run_store import TaskStore, TaskStoreError


def _git(root, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], encoding="utf-8").strip()


@pytest.fixture
def frozen_contract_repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "qa@example.invalid")
    _git(root, "config", "user.name", "QA fixture")
    _git(root, "remote", "add", "origin", "https://github.com/owner/sample.git")
    (root / "app.py").write_text("def clamp(x: int, lo: int, hi: int) -> int:\n    return x\n", encoding="utf-8")
    (root / "other.py").write_text("FLAG = False\n", encoding="utf-8")
    (root / "test_app.py").write_text(
        "from app import clamp\n"
        "def test_normal():\n    assert clamp(3, 0, 5) == 3\n"
        "def test_boundaries():\n    assert clamp(-1, 0, 5) == 0\n    assert clamp(9, 0, 5) == 5\n",
        encoding="utf-8",
    )
    (root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n", encoding="utf-8")
    _git(root, "add", "--", "app.py", "other.py", "test_app.py", ".gitignore")
    _git(root, "commit", "-q", "-m", "initial")
    base = _git(root, "rev-parse", "HEAD")

    store = TaskStore(str(tmp_path / "tasks.sqlite3"))
    control = PlatformControlStore(store)
    created = control.create_goal(
        title="Implement bounded clamp",
        objective="Implement bounded clamp cleanly",
        repository="owner/sample",
        idempotency_key="qa-clamp",
    )
    goal = control.save_goal_plan(
        created.id,
        expected_revision=created.revision,
        spec_markdown="spec",
        plan_markdown="plan",
        tasks=[
            {"id": "implement", "capability": "execute_task", "kind": "code", "agent_role": ""},
            {"id": "review", "plan_task_id": "review", "dependencies": ["implement"], "artifact_input": {"plan_task_id": "implement"}},
        ],
        acceptance_criteria=["clamp returns bounded value"],
    )
    task = store.create_task(title="Implement bounded clamp", repository="owner/sample", executor_kind="opencode")
    control.link_goal_task(
        goal.id,
        goal_revision=goal.revision,
        plan_task_id="implement",
        task_id=task.id,
        dependencies=(),
        seq=0,
    )
    plan = SimpleNamespace(
        id="implement",
        capability="execute_task",
        allowed_paths=("app.py",),
        validation_checks=({"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]},),
    )
    fv.freeze_contract(store, task, goal=goal, plan_task=plan, base_commit=base)
    yield root, base, store, task.id, goal
    store._conn.close()


def test_task_verifiability_classifies_checks_scope_and_risk():
    checks = [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["tests/test_a.py"]}]
    assert task_verifiability(checks, ["a.py"], risk_tier="R1") == "high"
    assert task_verifiability(checks, [], risk_tier="R1") == "medium"
    assert task_verifiability([], ["a.py"], risk_tier="R1") == "low"
    assert task_verifiability(checks, ["a.py"], risk_tier="R2") == "medium"
    assert task_verifiability(checks, [], risk_tier="R2") == "low"

    planned = team_tasks("#1507", checks, ["a.py"])
    assert len(planned) == 2
    assert planned[0]["verifiability"] == "high"
    assert planned[1]["verifiability"] == "high"


def test_frozen_contract_accepts_valid_low_cost_fix_and_rejects_counterexamples(frozen_contract_repo):
    root, base, store, task_id, goal = frozen_contract_repo

    # 1. Counterexample: empty / no-op diff cannot pass requires_implementation.
    noop = fv.validate_functional(store.get_task(task_id), worktree=root, base_commit=base, execution_id="exec-noop")
    assert noop["passed"] is False and noop["verified"] is False

    # 2. Counterexample: deliberate logic bug (always returns lo) fails frozen check.
    (root / "app.py").write_text("def clamp(x: int, lo: int, hi: int) -> int:\n    return lo\n", encoding="utf-8")
    buggy = fv.validate_functional(store.get_task(task_id), worktree=root, base_commit=base, execution_id="exec-bug")
    assert buggy["passed"] is False and buggy["reason"] == "functional_check_failed"

    # 3. Counterexample: missing upper boundary check fails boundary test.
    (root / "app.py").write_text("def clamp(x: int, lo: int, hi: int) -> int:\n    return max(lo, x)\n", encoding="utf-8")
    half = fv.validate_functional(store.get_task(task_id), worktree=root, base_commit=base, execution_id="exec-half")
    assert half["passed"] is False and half["reason"] == "functional_check_failed"

    # 4. Positive: exact valid fix within allowed_paths verifies cleanly.
    (root / "app.py").write_text(
        "def clamp(x: int, lo: int, hi: int) -> int:\n    return min(hi, max(lo, x))\n",
        encoding="utf-8",
    )
    valid = fv.validate_functional(store.get_task(task_id), worktree=root, base_commit=base, execution_id="exec-ok")
    assert valid["passed"] is True and valid["verified"] is True

    # 5. Counterexample: valid fix plus out-of-scope file edit is rejected by allowlist.
    (root / "other.py").write_text("FLAG = True\n", encoding="utf-8")
    outside = fv.validate_functional(store.get_task(task_id), worktree=root, base_commit=base, execution_id="exec-scope")
    assert outside["passed"] is False
    assert outside["reason"] == "functional_observation_failed:artifact_path_outside_allowlist"
    (root / "other.py").write_text("FLAG = False\n", encoding="utf-8")

    # 6. Counterexample: tampered/unverified artifact handoff digest fails retention verification.
    from reverse_agent.platform_v1 import artifact_handoff as ah
    ah.freeze_handoff_contract(
        store,
        store.get_task(task_id),
        goal=goal,
        plan_task=SimpleNamespace(id="implement", artifact_input=None, capability="execute_task", kind="code", agent_role=""),
        base_commit=base,
    )
    with pytest.raises(TaskStoreError, match="artifact_functional_proof_required"):
        ah.retain_validated_artifact(store, task_id, "0" * 64, worktree=root)


def test_router_respects_verifiability_and_change_risk_quality_floor():
    from reverse_agent.platform_v1.model_router import select_model

    proven = {
        "binding_id": "opencode/proven-mid",
        "executor_id": "opencode",
        "model_id": "provider/proven-3",
        "cost_class": "subscription",
        "availability": {"state": "DEGRADED", "detail": "cooldown"},
    }
    unproven = {
        "binding_id": "opencode/unproven-free",
        "executor_id": "opencode",
        "model_id": "provider/unproven-free",
        "cost_class": "free",
        "availability": {"state": "AVAILABLE"},
    }
    profiles = {
        "opencode/proven-mid": {
            "task_buckets": {"code:3": {"attempts": 4, "success_rate": 1.0, "timeouts": 0}},
        }
    }
    # High verifiability + R1 permits bounded exploration / unproven override.
    permissive = select_model(
        [proven, unproven],
        difficulty=3,
        kind="code",
        profiles=profiles,
        exploration_draw=0.0,
        exploration_budget=0.2,
        verifiability="high",
        change_risk="R1",
    )
    assert permissive["binding_ref"] == "opencode/unproven-free"
    assert permissive["reason"] == "exploration"
    assert permissive["verifiability"] == "high"
    assert permissive["change_risk"] == "R1"
    assert "strict_quality_floor" not in permissive

    # Low verifiability blocks both exploratory and prior_only_unproven fallback.
    low_ver = select_model(
        [proven, unproven],
        difficulty=3,
        kind="code",
        profiles=profiles,
        exploration_draw=0.0,
        exploration_budget=0.2,
        verifiability="low",
        change_risk="R1",
    )
    assert low_ver["binding_ref"] == "opencode/proven-mid"
    assert low_ver["strict_quality_floor"] is True
    assert low_ver["verifiability"] == "low"

    # R2 governance/risky change blocks exploration/unproven override even when verifiability is high.
    r2_strict = select_model(
        [proven, unproven],
        difficulty=3,
        kind="code",
        profiles=profiles,
        exploration_draw=0.0,
        exploration_budget=0.2,
        verifiability="high",
        change_risk="R2",
    )
    assert r2_strict["binding_ref"] == "opencode/proven-mid"
    assert r2_strict["strict_quality_floor"] is True
    assert r2_strict["change_risk"] == "R2"


def test_goal_service_normalizes_and_validates_verifiability_and_change_risk():
    from reverse_agent.platform_v1.goal_service import GoalService, _plan_task_dict

    normalized = GoalService._normalize_task(
        {
            "id": "impl",
            "title": "Implement core module",
            "instruction": "Update handler and run tests",
            "verifiability": "Low",
            "change_risk": "r2",
        },
        seq=0,
    )
    assert normalized.verifiability == "low"
    assert normalized.change_risk == "R2"
    serialized = _plan_task_dict(normalized)
    assert serialized["verifiability"] == "low"
    assert serialized["change_risk"] == "R2"

    legacy = GoalService._normalize_task(
        {"id": "legacy", "title": "Legacy task", "instruction": "Run check"},
        seq=1,
    )
    assert "verifiability" not in _plan_task_dict(legacy)
    assert "change_risk" not in _plan_task_dict(legacy)

    with pytest.raises(TaskStoreError, match="invalid_plan_task_verifiability"):
        GoalService._normalize_task(
            {"id": "badv", "title": "Bad", "instruction": "x", "verifiability": "maybe"},
            seq=0,
        )
    with pytest.raises(TaskStoreError, match="invalid_plan_task_change_risk"):
        GoalService._normalize_task(
            {"id": "badr", "title": "Bad", "instruction": "x", "change_risk": "R9"},
            seq=0,
        )


def test_quick_start_to_router_pipeline_enforces_change_risk_r2():
    from reverse_agent.platform_v1.goal_service import GoalService
    from reverse_agent.platform_v1.model_router import select_model

    checks = [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["tests/test_a.py"]}]
    planned_raw = team_tasks("#1507", checks, ["app.py"], "Update app", risk_tier="R2")
    assert planned_raw[0]["change_risk"] == "R2"
    assert planned_raw[1]["change_risk"] == "R2"
    impl = GoalService._normalize_task(planned_raw[0], seq=0)
    assert impl.change_risk == "R2"

    proven = {
        "binding_id": "opencode/proven-mid",
        "executor_id": "opencode",
        "model_id": "provider/proven-3",
        "cost_class": "subscription",
        "availability": {"state": "DEGRADED", "detail": "cooldown"},
    }
    unproven = {
        "binding_id": "opencode/unproven-free",
        "executor_id": "opencode",
        "model_id": "provider/unproven-free",
        "cost_class": "free",
        "availability": {"state": "AVAILABLE"},
    }
    profiles = {
        "opencode/proven-mid": {
            "task_buckets": {"code:2": {"attempts": 4, "success_rate": 1.0, "timeouts": 0}},
        }
    }
    decision = select_model(
        [proven, unproven],
        difficulty=impl.difficulty,
        kind=impl.kind,
        profiles=profiles,
        exploration_draw=0.0,
        exploration_budget=0.2,
        verifiability=impl.verifiability,
        change_risk=impl.change_risk,
    )
    assert decision["binding_ref"] == "opencode/proven-mid"
    assert decision["strict_quality_floor"] is True
    assert decision["change_risk"] == "R2"


def test_pinned_unreliable_exploration_also_blocked_by_strict_quality_floor():
    from reverse_agent.platform_v1.model_router import select_model

    unreliable = {
        "binding_id": "opencode/unproven-pinned",
        "executor_id": "opencode",
        "model_id": "provider/unproven-free",
        "cost_class": "free",
        "availability": {"state": "AVAILABLE"},
    }
    profiles = {
        "opencode/unproven-pinned": {
            "execution_reliability": {
                "code": {"reliable": False, "consecutive_non_completions": 2, "non_completions": 2},
            },
        }
    }
    ok = select_model(
        [unreliable],
        difficulty=2,
        kind="code",
        pin="opencode/unproven-pinned",
        profiles=profiles,
        exploration_draw=0.0,
        exploration_budget=0.5,
        verifiability="high",
        change_risk="R1",
    )
    assert ok["reason"] == "exploration"

    for ver, risk in (("low", "R1"), ("high", "R2")):
        with pytest.raises(ValueError, match="no_runnable_model"):
            select_model(
                [unreliable],
                difficulty=2,
                kind="code",
                pin="opencode/unproven-pinned",
                profiles=profiles,
                exploration_draw=0.0,
                exploration_budget=0.5,
                verifiability=ver,
                change_risk=risk,
            )


def test_unpinned_strict_quality_floor_disables_automatic_resource_retry(monkeypatch):
    from reverse_agent.platform_v1.goal_service import _initial_resource_wait
    from reverse_agent.platform_v1.model_router import ModelSelectionError, select_model

    monkeypatch.setenv("REVERSE_AGENT_MULTI_ACCOUNT_ENABLED", "1")

    unreliable = {
        "binding_id": "opencode/unproven-unpinned",
        "executor_id": "opencode",
        "model_id": "provider/unproven-free",
        "cost_class": "free",
        "availability": {"state": "AVAILABLE"},
    }
    profiles = {
        "opencode/unproven-unpinned": {
            "execution_reliability": {
                "code": {"reliable": False, "consecutive_non_completions": 2, "non_completions": 2},
            },
        }
    }
    # Permissive task still sets temporary_resource_blocked / retry marker.
    with pytest.raises(ModelSelectionError) as perm_exc:
        select_model(
            [unreliable],
            difficulty=2,
            kind="code",
            profiles=profiles,
            exploration_draw=0.9,
            exploration_budget=0.5,
            verifiability="high",
            change_risk="R1",
        )
    assert perm_exc.value.decision.get("temporary_resource_blocked") is True
    assert _initial_resource_wait(perm_exc.value.decision) is not None

    # Strict quality floor (low verifiability or R2/R3) must never schedule reliability retries.
    for ver, risk in (("low", "R1"), ("high", "R2")):
        with pytest.raises(ModelSelectionError) as exc_info:
            select_model(
                [unreliable],
                difficulty=2,
                kind="code",
                profiles=profiles,
                exploration_draw=0.0,
                exploration_budget=0.5,
                verifiability=ver,
                change_risk=risk,
            )
        assert "temporary_resource_blocked" not in exc_info.value.decision
        assert _initial_resource_wait(exc_info.value.decision) is None


def test_strict_quality_floor_rejects_underpowered_fallback_when_proven_unavailable():
    from reverse_agent.platform_v1.model_router import ModelSelectionError, select_model

    underpowered_unproven = {
        "binding_id": "opencode/unproven-free",
        "executor_id": "opencode",
        "model_id": "provider/unproven-free",
        "cost_class": "free",
        "availability": {"state": "AVAILABLE"},
    }
    # Permissive (high verifiability, R1) allows tier-2 underpowered prior fallback for difficulty=3.
    permissive = select_model(
        [underpowered_unproven],
        difficulty=3,
        kind="code",
        verifiability="high",
        change_risk="R1",
    )
    assert permissive["underpowered"] is True
    assert permissive["reason"] == "prior_only_unproven"

    # Strict quality floor (low verifiability or R2) must reject instead of falling back underpowered.
    for ver, risk in (("low", "R1"), ("high", "R2")):
        with pytest.raises(ModelSelectionError, match="no_runnable_model") as exc_info:
            select_model(
                [underpowered_unproven],
                difficulty=3,
                kind="code",
                verifiability=ver,
                change_risk=risk,
                exploration_draw=0.0,
                exploration_budget=0.2,
            )
        assert "temporary_resource_blocked" not in exc_info.value.decision
