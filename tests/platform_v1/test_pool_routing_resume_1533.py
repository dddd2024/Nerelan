"""Tests for #1533: shared-group no_credits propagation and warm-resume routing cost."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from reverse_agent.platform_v1.model_availability import (
    GROUP_NO_CREDITS_TTL_SECONDS,
    NO_CREDITS,
    NO_CREDITS_TTL_SECONDS,
    canonical_group_model,
    no_credits_ttl,
)
from reverse_agent.platform_v1.model_router import select_model
from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost


def test_canonical_group_model_and_no_credits_ttl():
    assert canonical_group_model("openai-compatible/group/nerelan-glm-5-3") == "group/nerelan-glm-5-3"
    assert canonical_group_model("group/nerelan-glm-5-3") == "group/nerelan-glm-5-3"
    assert no_credits_ttl("group/nerelan-glm-5-3") == GROUP_NO_CREDITS_TTL_SECONDS
    assert no_credits_ttl("openai-compatible/group/nerelan-glm-5-3") == GROUP_NO_CREDITS_TTL_SECONDS
    assert no_credits_ttl("openai-compatible/raccoon/sn-glm-5-3") == NO_CREDITS_TTL_SECONDS


def test_sibling_group_no_credits_propagates_across_executors():
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    older_iso = "2026-11-29T00:00:00Z"

    b_claude = {"binding_id": "magpie-claude_code-group-nerelan-glm-5-3", "executor_id": "claude_code",
                "model_id": "group/nerelan-glm-5-3", "connection_id": "c1", "enabled": True}
    b_codex = {"binding_id": "magpie-codex-group-nerelan-glm-5-3", "executor_id": "codex",
               "model_id": "group/nerelan-glm-5-3", "connection_id": "c1", "enabled": True}
    b_open = {"binding_id": "magpie-group-nerelan-glm-5-3", "executor_id": "opencode",
              "model_id": "openai-compatible/group/nerelan-glm-5-3", "connection_id": "c1", "enabled": True}
    conn = {"connection_id": "c1", "base_url": "http://127.0.0.1:3425", "auth_method": "none", "enabled": True}

    fake_store = SimpleNamespace(
        _state_path=None,
        list_bindings_public=lambda: [b_claude, b_codex, b_open],
        list_connections_public=lambda: [conn],
    )
    fake_history = {
        b_claude["binding_id"]: [{
            "binding_ref": b_claude["binding_id"],
            "status": "FAILED",
            "failure_classification": "claude_code_turn_failed:api_error_400",
            "failure_detail": "API Error: 400 商汤小浣熊: 积分余额不足，请充值后重试",
            "updated_at": now_iso,
        }],
        b_codex["binding_id"]: [{
            "binding_ref": b_codex["binding_id"],
            "status": "COMPLETED",
            "failure_classification": "",
            "failure_detail": "",
            "updated_at": older_iso,
        }],
        b_open["binding_id"]: [],
    }
    svc = CombinedTrustedHost.__new__(CombinedTrustedHost)
    svc._store = fake_store
    svc._routing_availability_history = lambda: fake_history
    svc._availability_invalidation = lambda b, c, cached_entry=None: (None, None, "v1")
    svc._probe_routing_binding = lambda *a, **kw: None

    # Both codex and opencode siblings immediately see UNAVAILABLE: no_credits
    res_codex = svc._routing_availability(b_codex, conn, allow_paid=False, cost_class="free", probe_allowed=False)
    assert res_codex["state"] == "UNAVAILABLE"
    assert res_codex["reason"] == NO_CREDITS

    res_open = svc._routing_availability(b_open, conn, allow_paid=False, cost_class="free", probe_allowed=False)
    assert res_open["state"] == "UNAVAILABLE"
    assert res_open["reason"] == NO_CREDITS


def test_sibling_no_credits_does_not_cross_connections_or_non_group_models():
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Different connections on same group/ model must NOT share no_credits
    b_g1 = {"binding_id": "g-c1", "executor_id": "claude_code", "model_id": "group/nerelan-glm-5-3", "connection_id": "c1", "enabled": True}
    b_g2 = {"binding_id": "g-c2", "executor_id": "codex", "model_id": "group/nerelan-glm-5-3", "connection_id": "c2", "enabled": True}
    # Non-group models on same connection must NOT share no_credits
    b_s1 = {"binding_id": "s1", "executor_id": "claude_code", "model_id": "sonnet", "connection_id": "c1", "enabled": True}
    b_s2 = {"binding_id": "s2", "executor_id": "claude_code", "model_id": "sonnet", "connection_id": "c1", "enabled": True}
    c1 = {"connection_id": "c1", "base_url": "http://127.0.0.1:3425", "auth_method": "none", "enabled": True}
    c2 = {"connection_id": "c2", "base_url": "http://127.0.0.1:3426", "auth_method": "none", "enabled": True}

    fake_store = SimpleNamespace(
        _state_path=None,
        list_bindings_public=lambda: [b_g1, b_g2, b_s1, b_s2],
        list_connections_public=lambda: [c1, c2],
        get_executor_public=lambda eid: {"readiness": "managed_login_ready"},
    )
    fail_row = {
        "status": "FAILED",
        "failure_classification": "provider_no_credits",
        "failure_detail": "Insufficient credits",
        "updated_at": now_iso,
    }
    fake_history = {
        "g-c1": [{**fail_row, "binding_ref": "g-c1"}],
        "g-c2": [],
        "s1": [{**fail_row, "binding_ref": "s1"}],
        "s2": [],
    }
    svc = CombinedTrustedHost.__new__(CombinedTrustedHost)
    svc._store = fake_store
    svc._routing_availability_history = lambda: fake_history
    svc._availability_invalidation = lambda b, c, cached_entry=None: (None, None, "v1")
    svc._probe_routing_binding = lambda *a, **kw: None

    assert svc._routing_availability(b_g2, c2, allow_paid=False, cost_class="free", probe_allowed=False, runnable=True)["state"] != "UNAVAILABLE"
    assert svc._routing_availability(b_s2, c1, allow_paid=False, cost_class="subscription", probe_allowed=False, runnable=True)["state"] != "UNAVAILABLE"


def test_sibling_newer_success_supersedes_propagated_no_credits():
    t1 = "2026-12-01T08:00:00Z"
    t2 = "2026-12-01T08:10:00Z"
    b_claude = {"binding_id": "m-claude", "executor_id": "claude_code", "model_id": "group/nerelan-glm-5-3", "connection_id": "c1", "enabled": True}
    b_codex = {"binding_id": "m-codex", "executor_id": "codex", "model_id": "group/nerelan-glm-5-3", "connection_id": "c1", "enabled": True}
    conn = {"connection_id": "c1", "base_url": "http://127.0.0.1:3425", "auth_method": "none", "enabled": True}
    fake_store = SimpleNamespace(_state_path=None, list_bindings_public=lambda: [b_claude, b_codex], list_connections_public=lambda: [conn])
    fake_history = {
        "m-claude": [
            {"binding_ref": "m-claude", "status": "FAILED", "failure_classification": "provider_no_credits", "failure_detail": "Insufficient credits", "updated_at": t1},
            {"binding_ref": "m-claude", "status": "COMPLETED", "failure_classification": "", "failure_detail": "", "updated_at": t2},
        ],
        "m-codex": [],
    }
    svc = CombinedTrustedHost.__new__(CombinedTrustedHost)
    svc._store = fake_store
    svc._routing_availability_history = lambda: fake_history
    svc._availability_invalidation = lambda b, c, cached_entry=None: (None, None, "v1")
    svc._probe_routing_binding = lambda *a, **kw: None

    res = svc._routing_availability(b_codex, conn, allow_paid=False, cost_class="free", probe_allowed=False)
    assert res["state"] == "AVAILABLE"


def test_select_model_prefers_warm_resumable_session_and_falls_back_to_subscription_on_no_credits():
    def _cand(bid, model, *, cost_class="free", executor_id="codex", tier=4, avail="AVAILABLE", avail_reason="verified_request", resumable=False):
        return {
            "binding_id": bid,
            "model_id": model,
            "executor_id": executor_id,
            "cost_class": cost_class,
            "enabled": True,
            "runnable": True,
            "availability": {"state": avail, "reason": avail_reason},
            "metadata": {"context_window": 200_000, "tool_use": True},
            "tier": tier,
            "resumable_session": {"thread_id": "t-1"} if resumable else None,
        }

    # 1) Between two equal free candidates, the warm resumable one wins via resume_session_bonus.
    c_cold = _cand("a-cold", "group/nerelan-deepseek-v4-1-flash", resumable=False)
    c_warm = _cand("z-warm", "group/nerelan-glm-5-3", resumable=True)
    decision = select_model(
        [c_cold, c_warm],
        difficulty=4,
        kind="code",
        context_need=10_000,
        profiles={},
        overrides={"a-cold": {"tier": 4}, "z-warm": {"tier": 4}},
        now=1_800_000_000.0,
    )
    assert decision["binding_ref"] == "z-warm"
    assert decision["score_breakdown"]["resume_session_bonus"] == 0.35

    # 2) When free groups are UNAVAILABLE: no_credits, routing falls back to an idle subscription.
    c_free_dead = _cand("free-glm", "group/nerelan-glm-5-3", avail="UNAVAILABLE", avail_reason="no_credits", resumable=True)
    c_sub = _cand("claude-sonnet", "sonnet", cost_class="subscription", executor_id="claude_code", tier=4)
    decision2 = select_model(
        [c_free_dead, c_sub],
        difficulty=4,
        kind="code",
        context_need=10_000,
        profiles={},
        overrides={"free-glm": {"tier": 4}, "claude-sonnet": {"tier": 4}},
        now=1_800_000_000.0,
    )
    assert decision2["binding_ref"] == "claude-sonnet"
