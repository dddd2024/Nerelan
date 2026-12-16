"""Unit and host-wiring tests for #1944 refusal limit-kind classification and holds."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from reverse_agent.model_access.resources import build_resource_view
from reverse_agent.model_access.store import ModelProfileStore
from reverse_agent.platform_v1.model_availability import provider_rate_limit_reply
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
    limit_hit_until,
    refusal_hold_from_history,
)
from reverse_agent.platform_v1.run_read_model import _model_selection_description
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
        {"status": "FAILED", "failure_classification": "api_error_429", "failure_detail": "请求频率超限", "at": now - 5},
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "failure_detail": "", "at": now - 8},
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
    assert excluded["until"] == verdict["until"]
    assert excluded["retry_at"] is not None

    # Timeline routing summary includes limit_kind, until, and owner_notice.
    summary = _model_selection_description({"model_id": "glm-5.3", "excluded_candidates": decision["excluded_candidates"]})
    assert "account_restricted" in summary
    assert verdict["until"] in summary
    assert "notice=account_restricted" in summary


def test_short_window_and_account_restricted_ignore_periodic_quota_windows_but_honor_stated_reset():
    now = 1_800_000_000.0
    five_hour_quota = {"windows": [{"resets_at": now + 4 * 3600}]}
    short_reset_quota = {"windows": [{"resets_at": now + 1800}]}

    # Short-window 429 must NOT be inflated to a 4h periodic quota window.
    sw_rows = [{"status": "FAILED", "failure_classification": "api_error_429",
                "failure_detail": "inference exceeds tpm/rpm limit", "at": now - 10}]
    sw_hold = refusal_hold_from_history(sw_rows, now=now, quota=five_hour_quota)
    assert sw_hold["kind"] == "short_window"
    assert sw_hold["until"] == (now - 10) + SHORT_WINDOW_HOLD_SECONDS
    assert limit_hit_until(now - 10, five_hour_quota, SHORT_WINDOW_HOLD_SECONDS, limit_kind="short_window") == (
        now - 10) + SHORT_WINDOW_HOLD_SECONDS

    # Account restriction (24h) must NOT be shortened by a 30m/5h periodic quota window.
    ar_rows = [{"status": "FAILED", "failure_classification": "api_error_429",
                "failure_detail": "调用功能已暂时受限", "at": now - 10}]
    ar_hold = refusal_hold_from_history(ar_rows, now=now, quota=short_reset_quota)
    assert ar_hold["kind"] == "account_restricted"
    assert ar_hold["owner_notice"] == "account_restricted"
    assert ar_hold["until"] == (now - 10) + ACCOUNT_RESTRICTED_HOLD_SECONDS

    # Explicit stated_reset_at still overrides fallback for every kind.
    stated_sw = [{**sw_rows[0], "stated_reset_at": now + 45}]
    assert refusal_hold_from_history(stated_sw, now=now, quota=five_hour_quota)["until"] == now + 45
    stated_ar = [{**ar_rows[0], "stated_reset_at": now + 48 * 3600}]
    assert refusal_hold_from_history(stated_ar, now=now, quota=short_reset_quota)["until"] == now + 48 * 3600


def test_refusal_hold_from_history_sorts_out_of_order_and_ignores_stale_or_released_rows():
    now = 1_800_000_000.0
    # Stale >24h rows and released rows must NOT inflate today's consecutive streak.
    rows = [
        {"status": "FAILED", "failure_classification": "api_error_429",
         "failure_detail": "请求频率超限", "at": now - 3 * 86400},
        {"status": "FAILED", "failure_classification": "api_error_429",
         "failure_detail": "请求频率超限", "at": now - 600, "released": True},
        {"status": "FAILED", "failure_classification": "api_error_429",
         "failure_detail": "请求频率超限", "at": now - 10},
    ]
    hold = refusal_hold_from_history(rows, now=now)
    assert hold["kind"] == "short_window"
    assert hold["consecutive_hits"] == 1
    assert hold["hold_seconds"] == SHORT_WINDOW_HOLD_SECONDS

    # Out-of-order READY_FOR_REVIEW newer than failure clears the hold completely.
    cleared = [
        {"status": "FAILED", "failure_classification": "api_error_429",
         "failure_detail": "请求频率超限", "at": now - 60},
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "failure_detail": "", "at": now - 10},
    ]
    assert refusal_hold_from_history(cleared, now=now) is None

    # Shared _PROVIDER_RATE_LIMIT_REPLY_RE patterns align with refusal classifier.
    for sample in ("inference exceeds tpm/rpm limit", "请求频率超限", "并发数超限",
                   "Your requests have exceeded the quota", "调用功能已暂时受限", "账号存在异常调用"):
        assert provider_rate_limit_reply(sample)
        assert classify_account_refusal("api_error_429", sample) in {"short_window", "quota", "account_restricted"}


def test_host_limit_hit_chronological_clearing_doubling_probe_gate_and_guard_log(tmp_path):
    host = object.__new__(CombinedTrustedHost)
    host._task_store = store = TaskStore(tmp_path / "tasks.sqlite3")
    host._store = profiles = ModelProfileStore(state_path=tmp_path / "profiles.json")
    host._account_quota = lambda conn: {}
    released_hits: set[float] = set()
    host._quota_reset_released = lambda binding_ref, hit_at, stated=None: any(
        abs(hit_at - ts) < 1.0 for ts in released_hits
    )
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
        "binding_id": "b-sw", "name": "SW", "connection_id": "magpie",
        "executor_id": "opencode", "model_id": "sensenova/kimi",
    })
    profiles.upsert_binding({
        "binding_id": "b-q", "name": "Q", "connection_id": "magpie",
        "executor_id": "opencode", "model_id": "trae-cn/glm-5.3",
    })
    profiles.upsert_binding({
        "binding_id": "b-ar", "name": "AR", "connection_id": "magpie",
        "executor_id": "opencode", "model_id": "raccoon/raccoon-090dd3",
    })

    now_dt = datetime.now(timezone.utc)

    def record(binding_ref, status, cls, detail, *, fail_age_s, updated_age_s=None):
        t = store.create_task(title=binding_ref, repository="o/r", executor_kind="opencode", binding_ref=binding_ref)
        f_ts = (now_dt - timedelta(seconds=fail_age_s)).strftime("%Y-%m-%dT%H:%M:%SZ")
        u_ts = (now_dt - timedelta(seconds=fail_age_s if updated_age_s is None else updated_age_s)).strftime("%Y-%m-%dT%H:%M:%SZ")
        store._conn.execute(
            "UPDATE tasks SET status=?, failure_classification=?, failure_detail=?, failure_at=?, updated_at=? WHERE id=?",
            (status, cls, detail, "" if status == "READY_FOR_REVIEW" else f_ts, u_ts, t.id),
        )
        store._conn.commit()
        return datetime.fromisoformat(f_ts.replace("Z", "+00:00")).timestamp()

    # 1. Two consecutive short_window hits -> doubled to 240s, so still held at 150s ago!
    record("b-sw", "FAILED", "api_error_429", "inference exceeds tpm/rpm limit", fail_age_s=200)
    record("b-sw", "FAILED", "api_error_429", "请求频率超限", fail_age_s=150)
    b_sw = profiles.get_binding_public("b-sw")
    v_sw = host._quota_check(b_sw, task_specific=True)
    assert v_sw["reason"] == "limit_hit" and v_sw["limit_kind"] == "short_window"

    # 2. A READY_FOR_REVIEW newer than failure_at (even if older failure row was updated_at later) clears the hold!
    record("b-sw", "FAILED", "api_error_429", "并发超限", fail_age_s=140, updated_age_s=5)
    record("b-sw", "READY_FOR_REVIEW", "", "", fail_age_s=30, updated_age_s=30)
    assert host._quota_check(b_sw, task_specific=True) is None

    # 3. Released quota hit does NOT inflate streak for a subsequent quota hit (stays 5h, not 10h).
    rel_ts = record("b-q", "FAILED", "api_error_429", "Your requests have exceeded the quota", fail_age_s=6 * 3600)
    released_hits.add(rel_ts)
    record("b-q", "FAILED", "api_error_429", "Your requests have exceeded the quota", fail_age_s=30)
    b_q = profiles.get_binding_public("b-q")
    detail_q = host._resolve_limit_hit(profiles.get_connection_public("magpie"), b_q)
    assert detail_q["kind"] == "quota" and detail_q["consecutive_hits"] == 1

    # 4. account_restricted is NOT cleared by quota reset readings, holds probes for 24h, and shows in guard log/resources.
    ar_ts = record("b-ar", "FAILED", "api_error_429", "账号存在异常调用，模型调用功能已暂时受限", fail_age_s=3600)
    released_hits.add(ar_ts)
    b_ar = profiles.get_binding_public("b-ar")
    v_ar = host._quota_check(b_ar, task_specific=True)
    assert v_ar["limit_kind"] == "account_restricted" and v_ar["owner_notice"] == "account_restricted"
    assert host._probe_quota_hold(b_ar) == "limit_hit"
    # Guard log + build_resource_view expose limit_kind, until, and owner_notice.
    host._runnable_bindings = lambda: {"b-ar"}
    with pytest.raises(Exception, match="quota_exhausted:limit_hit:no_alternative"):
        host._quota_guarded("coder", "opencode", "b-ar", {})
    view = build_resource_view(profiles, dict, guard_log=host._quota_guard_entries)
    guard_entry = view["summary"]["quota_guard"][0]
    assert guard_entry["limit_kind"] == "account_restricted"
    assert guard_entry["owner_notice"] == "account_restricted"
    assert guard_entry["until"] == v_ar["until"]
    assert not hasattr(host, "_last_limit_hit")
