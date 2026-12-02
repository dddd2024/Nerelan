"""Focused tests for #1664, #1533, #1429: dynamic resource discovery, expiring plans, and group_sync apply."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path

from reverse_agent.model_access.magpie import parse_quotas
from reverse_agent.model_access.store import ModelProfileStore
from reverse_agent.platform_v1 import group_sync, resource_allowances as ra


NOW = datetime(2026, 12, 1, 14, 0, 0, tzinfo=timezone.utc)
NOW_TS = NOW.timestamp()


def _zcode_raw_quotas() -> dict:
    return {
        "object": "list",
        "data": [
            {
                "provider": "zcode",
                "name": "ZCode",
                "kind": "subscription",
                "plan": "ZCODE GLOBAL BUILD",
                "user": "old@example.com",
                "windows": [],
                "error": "Your login session has expired",
            },
            {
                "provider": "zcode",
                "name": "ZCode",
                "kind": "subscription",
                "plan": "ZCode Start Plan",
                "user": "new-user",
                "windows": [
                    {
                        "name": "GLM-5.4",
                        "used": 0,
                        "remaining": 100,
                        "resetsAt": "2026-12-01T15:59:59Z",
                        "limit": 3000000,
                    },
                    {
                        "name": "GLM-5.3-Flash",
                        "used": 0,
                        "remaining": 100,
                        "resetsAt": "2026-12-01T15:59:59Z",
                        "limit": 5000000,
                    },
                ],
                "readAt": "2026-12-01T13:58:00Z",
                "until": "2026-12-05T15:59:59Z",
                "renew": "off",
            },
        ]
    }


def test_parse_quotas_preserves_plan_until_and_renew() -> None:
    parsed = parse_quotas(_zcode_raw_quotas(), NOW)
    assert len(parsed) == 2
    expired, active = parsed
    assert expired["state"] == "UNKNOWN" and expired["reason"] == "quota_error"
    assert "plan_until" not in expired
    assert active["state"] == "FRESH"
    assert active["plan_until"] == "2026-12-05T15:59:59+00:00"
    assert active["renew"] == "off"


def test_read_allowances_disambiguates_single_fresh_with_quota_error_sibling_and_reads_plan_expiry() -> None:
    parsed = parse_quotas(_zcode_raw_quotas(), NOW)
    found = ra.read_allowances({"status": "available", "accounts": parsed}, now=NOW_TS)
    assert "zcode" not in found["ambiguous"]
    assert "zcode/glm-5.4" in found["models"]
    assert found["models"]["zcode/glm-5.4"]["limit"] == 3000000.0
    assert "zcode/glm-5.3-flash" in found["models"]
    assert found["plan_expiries"]["zcode"]["renew"] == "off"

    # Effective cost on a group/<id> binding resolves through its primary member.
    owner = {
        "groups": {
            "group/nerelan-glm-5-4": {"identity": "glm-5-4", "members": ["zcode/GLM-5.4"]},
        }
    }
    binding = {"binding_id": "magpie-group-nerelan-glm-5-4", "model_id": "group/nerelan-glm-5-4", "connection_id": "magpie"}
    conn = {"connection_id": "magpie", "base_url": "http://127.0.0.1:3425/v1"}
    cost_class, resources = ra.effective_cost(binding, conn, owner, found, now=NOW_TS)
    assert cost_class == "free"
    assert "allowance" in resources
    assert "plan_expiry" in resources
    u = ra.urgency(resources, now=NOW_TS)
    assert u > 0.35


def test_group_sync_filters_uncovered_models_rescues_single_healthy_and_prioritizes_expiring() -> None:
    parsed = parse_quotas(_zcode_raw_quotas(), NOW)
    # Add an exhausted workbuddy and a non-expiring healthy provider for glm-5.3-flash
    quotas = {
        "accounts": [
            *parsed,
            {
                "provider": "workbuddy",
                "state": "FRESH",
                "reason": None,
                "windows": [{"name": "Credits", "remaining_percent": 0}],
            },
            {
                "provider": "minimax-peer",
                "state": "FRESH",
                "reason": None,
                "windows": [{"name": "Credits", "remaining_percent": 100}],
            },
        ]
    }
    models = {
        "data": [
            {"id": "zcode/GLM-5.4"},
            {"id": "workbuddy/glm-5.4"},
            {"id": "zcode/GLM-5.3"},  # NOT covered by ZCode Start Plan windows
            {"id": "zcode/GLM-5.3-Flash"},
            {"id": "minimax-peer/glm-5.3-flash"},
        ]
    }
    plan = group_sync.plan_group_sync(models, quotas, now=NOW)
    groups = plan["groups"]
    # 1. glm-5-4 is rescued despite workbuddy being exhausted (catalog had 2 providers)
    assert groups["group/nerelan-glm-5-4"]["members"] == ["zcode/GLM-5.4"]
    # 2. zcode/GLM-5.3 is excluded as quota_window_not_covered
    assert "group/nerelan-glm-5-3" not in groups
    assert any(
        e["member"] == "zcode/GLM-5.3" and e["reason"] == "quota_window_not_covered"
        for e in plan["diff"]["confirmed_unavailable"]
    )
    # 3. Expiring ZCode Start Plan ranks ahead of non-expiring peer with equal telemetry
    assert groups["group/nerelan-glm-5-3-flash"]["members"][0] == "zcode/GLM-5.3-Flash"


def test_apply_group_sync_updates_magpie_overrides_and_native_bindings(tmp_path: Path) -> None:
    state_path = tmp_path / "model_setup_state.json"
    store = ModelProfileStore(state_path=state_path)
    store.upsert_connection({
        "connection_id": "magpie",
        "name": "Magpie gateway",
        "executor_provider_id": "openai-compatible",
        "protocol_family": "openai",
        "base_url": "http://127.0.0.1:3425/v1",
        "auth_method": "none",
        "enabled": True,
    })

    plan = {
        "groups": {
            "group/nerelan-glm-5-4": {"identity": "glm-5-4", "members": ["zcode/GLM-5.4"]},
        },
        "diff": {
            "added": ["group/nerelan-glm-5-4"],
            "updated": [],
            "unchanged": [],
        },
    }
    calls: list[list[str]] = []

    def fake_runner(args):
        calls.append(list(args))
        return 0, "ok", ""

    receipt = group_sync.apply_group_sync(plan, state_path=state_path, magpie_runner=fake_runner)
    assert receipt["applied_magpie_groups"] == ["group/nerelan-glm-5-4"]
    assert receipt["magpie_errors"] == []
    assert receipt["overrides_updated"] == ["group/nerelan-glm-5-4"]
    assert calls == [["group", "add", "nerelan-glm-5-4", "models=zcode/GLM-5.4", "routing=order", "stays=session"]]
    assert set(receipt["bindings_created"].keys()) == {"opencode", "codex", "claude_code"}

    overrides = json.loads((tmp_path / "model_routing_overrides.json").read_text(encoding="utf-8"))
    assert overrides["groups"]["group/nerelan-glm-5-4"]["members"] == ["zcode/GLM-5.4"]

    # Idempotent second run creates zero duplicate bindings
    receipt2 = group_sync.apply_group_sync(plan, state_path=state_path, magpie_runner=fake_runner)
    assert receipt2["bindings_created"] == {}
