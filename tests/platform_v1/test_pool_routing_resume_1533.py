"""Tests for #1533: shared-group no_credits propagation across executors in inherit_group_availability."""

from __future__ import annotations

from reverse_agent.platform_v1.model_availability import (
    GROUP_NO_CREDITS_TTL_SECONDS,
    NO_CREDITS,
    NO_CREDITS_TTL_SECONDS,
    canonical_group_model,
    no_credits_ttl,
)
from reverse_agent.platform_v1.routing_inputs import inherit_group_availability


def test_canonical_group_model_and_no_credits_ttl():
    assert canonical_group_model("openai-compatible/group/nerelan-glm-5-3") == "group/nerelan-glm-5-3"
    assert canonical_group_model("group/nerelan-glm-5-3") == "group/nerelan-glm-5-3"
    assert no_credits_ttl("group/nerelan-glm-5-3") == GROUP_NO_CREDITS_TTL_SECONDS
    assert no_credits_ttl("openai-compatible/group/nerelan-glm-5-3") == GROUP_NO_CREDITS_TTL_SECONDS
    assert no_credits_ttl("openai-compatible/raccoon/sn-glm-5-3") == NO_CREDITS_TTL_SECONDS


def test_inherit_group_availability_propagates_no_credits_across_same_connection_siblings():
    candidates = [
        {"binding_id": "magpie-claude_code-group-nerelan-glm-5-3", "connection_id": "c1",
         "model_id": "group/nerelan-glm-5-3",
         "availability": {"state": "UNAVAILABLE", "reason": NO_CREDITS, "observed_at": 200.0}},
        {"binding_id": "magpie-codex-group-nerelan-glm-5-3", "connection_id": "c1",
         "model_id": "group/nerelan-glm-5-3",
         "availability": {"state": "AVAILABLE", "reason": "verified_request", "observed_at": 100.0}},
        {"binding_id": "magpie-group-nerelan-glm-5-3", "connection_id": "c1",
         "model_id": "openai-compatible/group/nerelan-glm-5-3",
         "availability": {"state": "UNKNOWN"}},
    ]
    inherit_group_availability(candidates, groups={})
    assert candidates[1]["availability"]["state"] == "UNAVAILABLE"
    assert candidates[1]["availability"]["reason"] == NO_CREDITS
    assert candidates[1]["availability"]["propagated_from"] == "magpie-claude_code-group-nerelan-glm-5-3"
    assert candidates[2]["availability"]["state"] == "UNAVAILABLE"
    assert candidates[2]["availability"]["reason"] == NO_CREDITS


def test_inherit_group_availability_scopes_to_same_connection_and_group_models_only():
    candidates = [
        {"binding_id": "g-c1", "connection_id": "c1", "model_id": "group/nerelan-glm-5-3",
         "availability": {"state": "UNAVAILABLE", "reason": NO_CREDITS, "observed_at": 200.0}},
        {"binding_id": "g-c2", "connection_id": "c2", "model_id": "group/nerelan-glm-5-3",
         "availability": {"state": "AVAILABLE", "reason": "verified_request", "observed_at": 100.0}},
        {"binding_id": "s1", "connection_id": "c1", "model_id": "sonnet",
         "availability": {"state": "UNAVAILABLE", "reason": NO_CREDITS, "observed_at": 200.0}},
        {"binding_id": "s2", "connection_id": "c1", "model_id": "sonnet",
         "availability": {"state": "AVAILABLE", "reason": "verified_request", "observed_at": 100.0}},
        # Non-credit UNAVAILABLE on sibling must NOT be overwritten
        {"binding_id": "g-refused", "connection_id": "c1", "model_id": "group/nerelan-glm-5-3",
         "availability": {"state": "UNAVAILABLE", "reason": "model_not_found", "observed_at": 150.0}},
    ]
    inherit_group_availability(candidates, groups={})
    assert candidates[1]["availability"]["state"] == "AVAILABLE"
    assert candidates[3]["availability"]["state"] == "AVAILABLE"
    assert candidates[4]["availability"]["reason"] == "model_not_found"


def test_newer_sibling_success_supersedes_propagated_no_credits():
    candidates = [
        {"binding_id": "g-claude", "connection_id": "c1", "model_id": "group/nerelan-glm-5-3",
         "availability": {"state": "UNAVAILABLE", "reason": NO_CREDITS, "observed_at": 200.0}},
        {"binding_id": "g-codex", "connection_id": "c1", "model_id": "group/nerelan-glm-5-3",
         "availability": {"state": "AVAILABLE", "reason": "verified_request", "observed_at": 300.0}},
        {"binding_id": "g-open", "connection_id": "c1", "model_id": "openai-compatible/group/nerelan-glm-5-3",
         "availability": {"state": "UNKNOWN"}},
    ]
    inherit_group_availability(candidates, groups={})
    assert candidates[1]["availability"]["state"] == "AVAILABLE"
    assert candidates[2]["availability"]["state"] == "UNKNOWN"
