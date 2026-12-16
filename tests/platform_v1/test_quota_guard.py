"""Unit and host-wiring tests for #1944 refusal limit-kind classification and holds."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from reverse_agent.model_access.store import ModelProfileStore
from reverse_agent.platform_v1.model_router import select_model
from reverse_agent.platform_v1.quota_guard import (
    ACCOUNT_RESTRICTED_HOLD_SECONDS,
    LIMIT_HIT_HOLD_SECONDS,
    QUOTA_EXHAUSTED_HOLD_MAX_SECONDS,
    QUOTA_EXHAUSTED_HOLD_SECONDS,
    SHORT_WINDOW_HOLD_MAX_SECONDS,
    SHORT_WINDOW_HOLD_SECONDS,
    account_refusal_hold,
    classify_account_refusal,
    refusal_hold_from_history,
)
from reverse_agent.platform_v1.run_store import TaskStore
from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost


@pytest.mark.parametrize("classification,detail,expected_kind,expected_hold", [
    ("api_error_429", "inference exceeds tpm/rpm limit", "short_window", SHORT_WINDOW_HOLD_SECONDS),
    ("api_error_429", "请求频率超限", "short_window", SHORT_WINDOW_HOLD_SECONDS),
    ("api_error_429", "并发数超限", "short_window", SHORT_WINDOW_HOLD_SECONDS),
    ("api_error_429", "Your requests have exceeded the quota. (HTTP 429)", "quota", QUOTA_EXHAUSTED_HOLD_SECONDS),
    ("quota_exhausted", "codex_nonzero:exit=1:quota_exhausted", "quota", QUOTA_EXHAUSTED_HOLD_SECONDS),
    ("api_error_429", "系统检测到当前账号存在异常调用，模型调用功能已暂时受限", "account_restricted", ACCOUNT_RESTRICTED_HOLD_SECONDS),
    ("api_error_429", "upstream generic 429", "unknown", LIMIT_HIT_HOLD_SECONDS),
    ("quota_exhausted:limit_hit", "host refusal", None, None),
])
def test_classify_account_refusal_and_initial_hold(classification, detail, expected_kind, expected_hold):
    assert classify_account_refusal(classification, detail) == expected_kind
    assert account_refusal_hold(classification, detail) == expected_hold


def test_short_window_and_quota_holds_double_to_cap_and_reset_on_success():
    now = 1_800_000_000.0
    # Short window: 120 -> 240 -> 480 -> ... capped at 1800s.
    rows = [
        {"status": "FAILED", "failure_classification": "api_error_429", "failure_detail": "inference exceeds tpm/rpm limit", "at": now - 10},
        {"status": "FAILED", "failure_classification": "api_error_429", "failure_detail": "请求频率超限", "at": now - 50},
    ]
    hold = refusal_hold_from_history(rows, now=now)
    assert hold["kind"] == "short_window"
    assert hold["consecutive_hits"] == 2
    assert hold["hold_seconds"] == 240
    assert hold["until"] == (now - 10) + 240

    # Cap at SHORT_WINDOW_HOLD_MAX_SECONDS (30 min).
    many = [{"status": "FAILED", "failure_classification": "api_error_429", "failure_detail": "频率超限", "at": now - 10 - i}
            for i in range(8)]
    assert refusal_hold_from_history(many, now=now)["hold_seconds"] == SHORT_WINDOW_HOLD_MAX_SECONDS

    # A newer READY_FOR_REVIEW resets the streak to 1.
    after_ok = [
        {"status": "FAILED", "failure_classification": "api_error_429", "failure_detail": "请求频率超限", "at": now - 10},
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "failure_detail": "", "at": now - 20},
        *rows,
    ]
    reset_hold = refusal_hold_from_history(after_ok, now=now)
    assert reset_hold["consecutive_hits"] == 1
    assert reset_hold["hold_seconds"] == SHORT_WINDOW_HOLD_SECONDS

    # Periodic quota: 5h -> 10h -> 20h -> 24h cap.
    quota_rows = [
        {"status": "FAILED", "failure_classification": "api_error_429", "failure_detail": "Your requests have exceeded the quota", "at": now - 10},
        {"status": "FAILED", "failure_classification": "api_error_429", "failure_detail": "Your requests have exceeded the quota", "at": now - 100},
    ]
    qhold = refusal_hold_from_history(quota_rows, now=now)
    assert qhold["kind"] == "quota" and qhold["hold_seconds"] == 10 * 3600
    many_quota = [
        {"status": "FAILED", "failure_classification": "api_error_429", "failure_detail": "Your requests have exceeded the quota", "at": now - 10 - i}
        for i in range(4)
    ]
    assert refusal_hold_from_history(many_quota, now=now)["hold_seconds"] == QUOTA_EXHAUSTED_HOLD_MAX_SECONDS


def test_known_resets_at_overrides_fallback_hold():
    now = 1_800_000_000.0
    rows = [{"status": "FAILED", "failure_classification": "api_error_429",
             "failure_detail": "Your requests have exceeded the quota", "at": now - 10}]
    known_reset = now + 900
    hold = refusal_hold_from_history(rows, now=now, quota={"windows": [{"resets_at": known_reset}]})
    assert hold["kind"] == "quota"
    assert hold["until"] == known_reset


def test_host_quota_check_and_router_expose_limit_kind_and_owner_notice(tmp_path):
    host = object.__new__(CombinedTrustedHost)
    host._task_store = store = TaskStore(tmp_path / "tasks.sqlite3")
    host._store = profiles = ModelProfileStore(state_path=tmp_path / "profiles.json")
    host._account_quota = lambda conn: {}
    host._quota_reset_released = lambda *a, **kw: False
    host._account_reset_released = lambda *a, **kw: False
    host._gateway_upstream_exhausted = lambda *a, **kw: None
    host._liveness_cooldown = lambda *a, **kw: None
    host._bindings_snapshot = lambda: profiles.list_bindings_public()
    host._routing_groups = lambda: {}
    host._resource_allowances = lambda: {}
    profiles.upsert_connection({
        "connection_id": "magpie", "name": "Magpie", "provider": "openai-compatible",
        "base_url": "http://127.0.0.1:3425/v1", "auth_method": "none",
    })
    profiles.upsert_binding({
        "binding_id": "b-short", "name": "Short", "connection_id": "magpie",
        "executor_id": "opencode", "model_id": "token-sensenova/kimi-k3",
    })
    profiles.upsert_binding({
        "binding_id": "b-rest", "name": "Restricted", "connection_id": "magpie",
        "executor_id": "opencode", "model_id": "raccoon/raccoon-090dd3",
    })

    now_dt = datetime.now(timezone.utc)
    # Short-window 429 3 minutes ago -> 120s hold already expired!
    t_old = store.create_task(title="old-short", repository="o/r", executor_kind="opencode", binding_ref="b-short")
    ts_old = (now_dt - timedelta(seconds=180)).strftime("%Y-%m-%dT%H:%M:%SZ")
    store._conn.execute("UPDATE tasks SET status='FAILED', failure_classification='api_error_429', failure_detail='inference exceeds tpm/rpm limit', updated_at=?, failure_at=? WHERE id=?", (ts_old, ts_old, t_old.id))
    store._conn.commit()
    assert host._quota_check(profiles.get_binding_public("b-short"), task_specific=True) is None

    # Account restriction 1 hour ago -> still held for 24h with limit_kind + owner_notice.
    t_rest = store.create_task(title="rest", repository="o/r", executor_kind="opencode", binding_ref="b-rest")
    ts_rest = (now_dt - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    store._conn.execute("UPDATE tasks SET status='FAILED', failure_classification='api_error_429', failure_detail='账号存在异常调用，模型调用功能已暂时受限', updated_at=?, failure_at=? WHERE id=?", (ts_rest, ts_rest, t_rest.id))
    store._conn.commit()
    verdict = host._quota_check(profiles.get_binding_public("b-rest"), task_specific=True)
    assert verdict["decision"] == "switch"
    assert verdict["reason"] == "limit_hit"
    assert verdict["limit_kind"] == "account_restricted"
    assert verdict["owner_notice"] == "account_restricted"

    from tests.platform_v1.test_model_router import candidate, choose
    pool = [
        candidate("b-rest", "glm-5.3", "free", quota={
            "decision": "switch", "reason": "limit_hit", "limit_kind": "account_restricted",
            "owner_notice": "account_restricted", "until": verdict["until"],
        }),
        candidate("clean", "glm-5.3", "subscription"),
    ]
    decision = choose(pool, difficulty=3, kind="code")
    assert decision["binding_ref"] == "clean"
    [excluded] = decision["excluded_candidates"]
    assert excluded["filter"] == "quota_exhausted"
    assert excluded["limit_kind"] == "account_restricted"
    assert excluded["owner_notice"] == "account_restricted"
    assert excluded["retry_at"] is not None
