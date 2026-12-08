"""Agent profiles learned from real task outcomes (provider-free)."""
from __future__ import annotations

import json

import pytest

from reverse_agent.platform_v1 import durable_execution as de
from reverse_agent.platform_v1.model_profiles import compute_agent_profiles, recommended_timeout_seconds
from reverse_agent.platform_v1.run_store import TaskStore


def _task(store, binding, status, classification="", *, start=None, end=None, tokens=None, kind="opencode",
          start_event="EXECUTOR_RUNNING"):
    task = store.create_task(title="t", executor_kind=kind, binding_ref=binding, repository="o/r")
    store._conn.execute("UPDATE tasks SET status = ?, failure_classification = ? WHERE id = ?",
                        (status, classification, task.id))
    for seq, (kind_, stamp) in enumerate(((start_event, start), ("EXECUTOR_FINISHED", end))):
        if stamp:
            store._conn.execute("INSERT INTO task_events (id, task_id, type, timestamp, title, description, raw_log, metadata) "
                                "VALUES (?, ?, ?, ?, '', '', '', '{}')", (f"ev-{task.id}-{seq}", task.id, kind_, stamp))
    if tokens is not None:
        store._conn.execute(
            "INSERT INTO task_usage_observations (id, task_id, window_id, claim_epoch, execution_id, role, model_id, "
            "provider_id, source_kind, source_id, status, input_units, output_units, payload_digest, created_at) "
            "VALUES (?, ?, '', 0, 'e', 'executor', 'm', 'p', 's', ?, 'OBSERVED', ?, 0, '', '')",
            (f"u-{task.id}", task.id, f"src-{task.id}", tokens))
    store._conn.commit()
    return task


def test_profile_reports_rates_durations_tokens_and_failure_kinds():
    store = TaskStore(":memory:")
    _task(store, "glm", "READY_FOR_REVIEW", start="2026-10-13T06:00:00Z", end="2026-10-13T06:14:00Z", tokens=1000)
    _task(store, "glm", "READY_FOR_REVIEW", start="2026-10-13T07:00:00Z", end="2026-10-13T07:12:00Z", tokens=3000)
    _task(store, "glm", "FAILED", "timeout", start="2026-10-13T08:00:00Z", end="2026-10-13T08:10:00Z")
    _task(store, "glm", "FAILED", "provider_rate_limited:429")
    _task(store, "glm", "QUEUED")  # not finished: not an attempt
    profile = compute_agent_profiles(store)["glm"]
    # A rate limit is the account's answer: shown, but neither an attempt nor a failure.
    assert (profile["attempts"], profile["ok"], profile["failed"], profile["timeouts"], profile["rate_limited"]) == (3, 2, 1, 1, 1)
    assert profile["success_rate"] == 0.67
    assert profile["median_ok_seconds"] == 780 and profile["p90_ok_seconds"] == 840
    assert profile["median_ok_tokens"] == 2000
    assert profile["failure_kinds"] == {"timeout": 1}
    assert profile["neutral_failures"] == {"quota_or_rate_limit": 1}


def test_observed_tokens_total_every_finished_attempt_that_reported_them():
    store = TaskStore(":memory:")
    _task(store, "glm", "READY_FOR_REVIEW", tokens=1000)
    _task(store, "glm", "FAILED", "timeout", tokens=500)  # a failed turn still spent tokens
    _task(store, "glm", "FAILED", "timeout")  # nothing reported: adds nothing, not a guess
    _task(store, "glm", "QUEUED", tokens=9999)  # not finished: not an attempt
    assert compute_agent_profiles(store)["glm"]["observed_tokens"] == 1500


def test_native_runs_are_timed_from_workspace_ready():
    store = TaskStore(":memory:")
    for minute in (1, 2):
        _task(store, "sonnet", "READY_FOR_REVIEW", kind="claude_code", start_event="WORKSPACE_READY",
              start=f"2026-10-13T06:0{minute}:00Z", end=f"2026-10-13T06:0{minute}:50Z")
    profile = compute_agent_profiles(store)["sonnet"]
    assert profile["median_ok_seconds"] == 50 and profile["executor_kind"] == "claude_code"


def _fresh_recommendation(store, binding):
    store._agent_profile_cache = None  # profiles are cached for a minute; these steps add rows in between
    return recommended_timeout_seconds(store, binding)


def test_recommended_timeout_fits_slow_productive_agents_within_bounds():
    store = TaskStore(":memory:")
    assert _fresh_recommendation(store, "glm") is None  # no evidence yet
    _task(store, "cutoff", "FAILED", "timeout", start="2026-10-13T06:00:00Z", end="2026-10-13T06:10:00Z")
    assert _fresh_recommendation(store, "cutoff") == de.MAX_EXECUTOR_TIMEOUT_SECONDS  # only ever cut off
    for hour in (6, 7):
        _task(store, "fast", "READY_FOR_REVIEW", start=f"2026-10-13T0{hour}:00:00Z", end=f"2026-10-13T0{hour}:01:00Z")
    assert _fresh_recommendation(store, "fast") == de.DEFAULT_EXECUTOR_TIMEOUT_SECONDS  # never below the default
    for hour in (6, 7):
        _task(store, "slow", "READY_FOR_REVIEW", start=f"2026-10-13T0{hour}:00:00Z", end=f"2026-10-13T0{hour}:09:00Z")
    assert _fresh_recommendation(store, "slow") == 756  # p90 9 min x 1.4


@pytest.mark.parametrize("binding,expected", [("slow", 756), ("fresh", 600)])
def test_execution_uses_the_learned_turn_limit(monkeypatch, binding, expected):
    monkeypatch.delenv("REVERSE_AGENT_EXECUTOR_TIMEOUT_SECONDS", raising=False)
    store = TaskStore(":memory:")
    for hour in (6, 7):
        _task(store, "slow", "READY_FOR_REVIEW", start=f"2026-10-13T0{hour}:00:00Z", end=f"2026-10-13T0{hour}:09:00Z")
    task = store.create_task(title="next", executor_kind="opencode", binding_ref=binding, repository="o/r")
    service = de.DurableExecutionService.__new__(de.DurableExecutionService)
    service.store, service.binding_resolver, service.lease_provider = store, None, None
    assert service._build_executor_kwargs(task)["timeout"] == expected


def test_an_explicit_host_timeout_is_not_raised_by_learning(monkeypatch):
    monkeypatch.setenv("REVERSE_AGENT_EXECUTOR_TIMEOUT_SECONDS", "300")
    store = TaskStore(":memory:")
    for hour in (6, 7):
        _task(store, "slow", "READY_FOR_REVIEW", start=f"2026-10-13T0{hour}:00:00Z", end=f"2026-10-13T0{hour}:09:00Z")
    task = store.create_task(title="next", executor_kind="opencode", binding_ref="slow", repository="o/r")
    service = de.DurableExecutionService.__new__(de.DurableExecutionService)
    service.store, service.binding_resolver, service.lease_provider = store, None, None
    assert service._build_executor_kwargs(task)["timeout"] == 300


def test_profiles_are_cached_for_a_minute():
    store = TaskStore(":memory:")
    assert recommended_timeout_seconds(store, "cutoff") is None
    _task(store, "cutoff", "FAILED", "timeout", start="2026-10-13T06:00:00Z", end="2026-10-13T06:10:00Z")
    assert recommended_timeout_seconds(store, "cutoff") is None  # cached profile, no new scan
    assert _fresh_recommendation(store, "cutoff") == de.MAX_EXECUTOR_TIMEOUT_SECONDS


def test_best_pairing_needs_evidence_and_prefers_success_then_speed():
    from reverse_agent.platform_v1.model_profiles import best_pairing
    profiles = {
        "glm@opencode": {"attempts": 10, "success_rate": 0.5, "median_ok_seconds": 840},
        "glm@claude": {"attempts": 4, "success_rate": 0.75, "median_ok_seconds": 120},
        "glm@thin": {"attempts": 2, "success_rate": 1.0, "median_ok_seconds": 10},  # too little evidence
        "glm@same": {"attempts": 5, "success_rate": 0.5, "median_ok_seconds": 300},
    }
    assert best_pairing(profiles, "glm@opencode", ["glm@claude", "glm@thin"]) == "glm@claude"
    assert best_pairing(profiles, "glm@opencode", ["glm@thin"]) == "glm@opencode"
    assert best_pairing(profiles, "glm@opencode", ["glm@same"]) == "glm@same"  # same rate, faster
    assert best_pairing({}, "glm@opencode", ["glm@claude"]) == "glm@opencode"  # no evidence: keep the choice
    # A sibling never displaces a configured route that has no comparable record yet,
    # least of all one already known to fail every task.
    failing = {"glm@claude": {"attempts": 3, "success_rate": 0.0, "median_ok_seconds": None},
               "glm@opencode": {"attempts": 1, "success_rate": 1.0, "median_ok_seconds": 60}}
    assert best_pairing(failing, "glm@opencode", ["glm@claude"]) == "glm@opencode"
    assert best_pairing({"glm@claude": profiles["glm@claude"]}, "glm@opencode", ["glm@claude"]) == "glm@opencode"


def test_a_planner_is_never_swapped_to_an_executor_that_cannot_plan():
    from types import SimpleNamespace
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost
    assert {"claude_code", "codex", "opencode"} <= CombinedTrustedHost.ROLE_EXECUTORS["planner"]
    store = TaskStore(":memory:")
    for hour in (1, 2, 3):  # siblings are measured better than the Claude Code binding
        _task(store, "glm-opencode", "READY_FOR_REVIEW", start=f"2026-10-13T0{hour}:00:00Z", end=f"2026-10-13T0{hour}:01:00Z")
        _task(store, "glm-codex", "READY_FOR_REVIEW", kind="codex", start=f"2026-10-13T0{hour}:00:00Z", end=f"2026-10-13T0{hour}:01:00Z")
        _task(store, "glm-claude", "FAILED", "deterministic_validation_failure", kind="claude_code")
    bindings = [{"binding_id": "glm-claude", "executor_id": "claude_code", "connection_id": "c", "model_id": "glm", "enabled": True},
                {"binding_id": "glm-opencode", "executor_id": "opencode", "connection_id": "c", "model_id": "glm", "enabled": True},
                {"binding_id": "glm-codex", "executor_id": "codex", "connection_id": "c", "model_id": "glm", "enabled": True}]
    model_store = SimpleNamespace(list_bindings_public=lambda: bindings,
                                  list_executors_public=lambda: [{"executor_id": e, "operational": True} for e in ("claude_code", "opencode", "codex")])
    host = SimpleNamespace(_store=model_store, _task_store=store, ROLE_EXECUTORS={"planner": frozenset({"claude_code", "opencode"})})
    pick = lambda role: CombinedTrustedHost._prefer_measured_pairing(host, role, "claude_code", "glm-claude")
    assert pick("planner") == ("opencode", "glm-opencode")  # codex excluded under restricted ROLE_EXECUTORS; opencode allowed
    assert pick("coder") == ("opencode", "glm-opencode")  # other roles follow the measurements


def test_native_token_counts_come_from_the_completion_event():
    store = TaskStore(":memory:")
    task = _task(store, "sonnet", "READY_FOR_REVIEW", kind="claude_code", start_event="WORKSPACE_READY",
                 start="2026-10-13T06:00:00Z", end="2026-10-13T06:00:50Z")
    store._conn.execute("INSERT INTO task_events (id, task_id, type, timestamp, title, description, raw_log, metadata) "
                        "VALUES (?, ?, 'EXECUTOR_COMPLETED', '2026-10-13T06:00:50Z', '', '', '', ?)",
                        (f"done-{task.id}", task.id, '{"token_usage": {"input_tokens": 1200, "cached_input_tokens": 900, "output_tokens": 300}}'))
    store._conn.commit()
    assert compute_agent_profiles(store)["sonnet"]["median_ok_tokens"] == 1500


def test_MODEL_UNAVAILABLE_classification_is_not_capability_evidence():
    store = TaskStore(":memory:")
    _task(store, "glm", "READY_FOR_REVIEW", start="2026-10-13T06:00:00Z", end="2026-10-13T06:10:00Z")
    _task(store, "glm", "FAILED", "MODEL_UNAVAILABLE:model_not_supported")
    _task(store, "glm", "FAILED", "MODEL_UNAVAILABLE:model_not_found")
    _task(store, "glm", "FAILED", "MODEL_UNAVAILABLE:not_allowed")
    _task(store, "glm", "FAILED", "MODEL_UNAVAILABLE:invalid_api_key")
    profile = compute_agent_profiles(store)["glm"]
    assert profile["attempts"] == 1
    assert profile["ok"] == 1
    assert profile["failed"] == 0
    assert profile["failure_kinds"] == {}


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize(("code", "message", "reason"), [
    ("invalid_api_key", "Request failed", "invalid_api_key"),
    ("authentication_error", "Request failed", "authentication_error"),
    ("not_allowed", "not allowed for user type", "not_allowed_for_user_type"),
])
def test_real_error_classification_preserves_entitlement_exclusion(nested, code, message, reason):
    from reverse_agent.platform_v1.opencode_executor import OpenCodeExecutor
    payload = {"code": code, "message": message, "statusCode": 403}
    event = {"type": "error", "error": {"data": payload} if nested else payload}
    classification = OpenCodeExecutor(model_id="fixture/model")._classify_exit(1, [event])
    assert classification == "MODEL_UNAVAILABLE:" + reason
    store = TaskStore(":memory:")
    try:
        _task(store, "fixture", "READY_FOR_REVIEW")
        _task(store, "fixture", "FAILED", classification)
        profile = compute_agent_profiles(store)["fixture"]
        assert (profile["attempts"], profile["ok"], profile["failed"]) == (1, 1, 0)
        assert profile["success_rate"] == 1.0
        assert profile["failure_kinds"] == {}
    finally:
        store._conn.close()


def test_PROVIDER_QUOTA_LIMIT_classification_is_not_capability_evidence():
    store = TaskStore(":memory:")
    # The successful attempt and the quota-limited attempt were routed different content
    # classes, so an attempt-count of one proves only the success was counted.
    done = _task(store, "glm", "READY_FOR_REVIEW", start="2026-10-13T06:00:00Z", end="2026-10-13T06:10:00Z")
    store._conn.execute("INSERT INTO task_events (id, task_id, type, timestamp, title, description, raw_log, metadata) "
                        "VALUES (?, ?, 'MODEL_SELECTED', '2026-10-13T06:00:01Z', '', '', '', ?)",
                        (f"sel-{done.id}", done.id, '{"content_class": "docs"}'))
    limited = _task(store, "glm", "FAILED", "provider_quota_limit", tokens=400)
    # The attempt was routed a content class and a task trait before it was cut off.
    store._conn.execute("INSERT INTO task_events (id, task_id, type, timestamp, title, description, raw_log, metadata) "
                        "VALUES (?, ?, 'MODEL_SELECTED', '2026-10-13T06:11:00Z', '', '', '', ?)",
                        (f"sel-{limited.id}", limited.id, '{"kind": "code", "difficulty": 3, "content_class": "code"}'))
    store._conn.commit()
    _task(store, "glm", "FAILED", "provider_quota_limit")  # nothing reported: adds nothing, not a guess
    profile = compute_agent_profiles(store)["glm"]
    # Provider capacity is excluded before any content, task-bucket or capability counting.
    assert (profile["attempts"], profile["ok"], profile["failed"]) == (1, 1, 0)
    assert profile["rate_limited"] == 0 and profile["failure_kinds"] == {}
    assert profile["content_attempts"] == {"docs": {"attempts": 1, "refusals": 0}}
    assert "task_buckets" not in profile and "overloaded" not in profile
    assert profile["provider_quota_limited"] == 2
    assert profile["observed_tokens"] == 400  # the tokens the attempt did spend
    assert profile["success_rate"] == 1.0
    store._conn.close()


@pytest.mark.parametrize("detail", ["", "message=quota exhausted; previous status=402",
                                         "status=4020 message=quota exhausted"])
def test_account_quota_and_provider_quota_are_not_interchangeable(detail):
    from reverse_agent.platform_v1.quota_guard import ACCOUNT_LIMIT, LIMIT_HIT
    store = TaskStore(":memory:")
    _task(store, "glm", "READY_FOR_REVIEW", start="2026-10-13T06:00:00Z", end="2026-10-13T06:10:00Z")
    _task(store, "glm", "FAILED", "provider_quota_limit", tokens=300)
    exhausted = _task(store, "glm", "FAILED", "quota_exhausted")
    store._conn.execute("UPDATE tasks SET failure_detail=? WHERE id=?", (detail, exhausted.id))
    store._conn.commit()
    profile = compute_agent_profiles(store)["glm"]
    # Only the account's own answer counts as a rate limit; like every quota answer it
    # is availability evidence, never an attempt or a failure of the model.
    assert (profile["attempts"], profile["failed"], profile["rate_limited"]) == (1, 0, 1)
    assert profile["failure_kinds"] == {} and profile["neutral_failures"] == {"quota_or_rate_limit": 1}
    assert profile["provider_quota_limited"] == 1
    assert not ACCOUNT_LIMIT.search("provider_quota_limit") and not LIMIT_HIT.search("provider_quota_limit")
    store._conn.close()


@pytest.mark.parametrize("status,message", [
    (402, "OpenRouter: Insufficient credits. This account never purchased credits"),
    (429, "WorkBuddy AI: Credits exhausted. Please purchase add-on packs"),
    (402, "Payment required"),
])
def test_billing_error_is_not_counted_as_a_model_failure(status, message):
    from reverse_agent.platform_v1.opencode_executor import OpenCodeExecutor, _bounded_error_diagnostic

    events = [{"type": "error", "error": {"name": "APIError", "data": {
        "statusCode": status, "message": message}}}]
    classification = OpenCodeExecutor(model_id="fixture/model")._classify_exit(1, events)
    assert classification == "quota_exhausted"
    detail = "opencode_nonzero:exit=1:quota_exhausted " + _bounded_error_diagnostic(events)
    store = TaskStore(":memory:")
    try:
        _task(store, "billing", "READY_FOR_REVIEW", tokens=100)
        for tokens in (40, None):
            refused = _task(store, "billing", "FAILED", classification, tokens=tokens)
            store._conn.execute("UPDATE tasks SET failure_detail=? WHERE id=?", (detail, refused.id))
            store._conn.execute(
                "INSERT INTO task_events (id, task_id, type, timestamp, title, description, raw_log, metadata) "
                "VALUES (?, ?, 'MODEL_SELECTED', '2026-11-16T08:00:00Z', '', '', '', ?)",
                (f"sel-{refused.id}", refused.id,
                 '{"kind":"code","difficulty":3,"content_class":"private"}'))
        store._conn.commit()
        profile = compute_agent_profiles(store)["billing"]
        assert (profile["attempts"], profile["ok"], profile["failed"]) == (1, 1, 0)
        assert profile["success_rate"] == 1.0
        assert profile["failure_kinds"] == {} and profile["rate_limited"] == 0
        assert profile["content_attempts"] == {"code": {"attempts": 1, "refusals": 0}}
        assert "task_buckets" not in profile
        assert profile["observed_tokens"] == 140  # missing usage is not guessed
        assert profile["billing_refused"] == 2
        assert store._conn.execute("SELECT COUNT(*) FROM tasks WHERE status='FAILED'").fetchone()[0] == 2
    finally:
        store._conn.close()


@pytest.mark.parametrize("classification,detail,cause", [
    ("codex_tool_launch_failed", "", "codex_tool_launch_failed"),
    ("claude_code_tool_launch_failed", "", "claude_code_tool_launch_failed"),
    ("auth_provider_route_failure", "", "auth_provider_route_failure"),
    ("deterministic_validation_failure", "functional_dependencies_unavailable\nlock timeout", "functional_dependencies_unavailable"),
    ("deterministic_validation_failure", "model_review_input_mutation\nchanged input", "model_review_input_mutation"),
    ("executor_stalled", "opencode_stalled:900", "executor_stalled"),
    ("executor_terminated", "", None),  # already skipped before any counting
    ("host_version_changed", "", None),
    ("orphaned_preparation", "interrupted before anything was dispatched", "orphaned_preparation"),
    ("api_error_429", "", "quota_or_rate_limit"),
    ("quota_exhausted:limit_hit", "", "quota_or_rate_limit"),
    ("codex_usage_limit", "", "quota_or_rate_limit"),
    ("model_review_abandoned_no_reply", "model_review_abandoned_no_reply:timeout: reviewer call op-1 ended with no reply",
     "model_review_abandoned_no_reply"),
    ("review_not_independent", "review_not_independent", "review_not_independent"),
    ("ambiguous_external_operation", "external operation already recorded", "ambiguous_external_operation"),
    ("executor_dispatch_failed", "executor_dispatch_failed", "executor_dispatch_failed"),
    ("cleanup_unconfirmed", "opencode_cleanup_unconfirmed", "cleanup_unconfirmed"),
    ("review_diff_too_large", "review_diff_too_large", "review_diff_too_large"),
    ("codex_frame_limit_exceeded", "codex_frame_limit_exceeded", "codex_frame_limit_exceeded"),
    ("claude_code_frame_limit_exceeded", "", "claude_code_frame_limit_exceeded"),
    ("deterministic_validation_failure", "functional_base_mismatch", "functional_base_mismatch"),
    ("deterministic_validation_failure", "functional_worktree_root_required", "functional_worktree_root_required"),
    ("deterministic_validation_failure", "functional_contract_invalid_or_stale", "functional_contract_invalid_or_stale"),
    ("deterministic_validation_failure", "functional_observation_failed:OSError", "functional_observation_failed"),
    # 2026-11-19 live (#1551): host-side failures that had spent the goal's max_retries.
    ("executor_nonzero", 'opencode_nonzero:exit=1:executor_nonzero name=UnknownError message={"message":"x: rpm '
     'exhausted (429: you can retry your request)","type":"api_error"', "quota_or_rate_limit"),
    ("executor_nonzero", 'opencode_nonzero:exit=1:executor_nonzero name=UnknownError message={"message":"x: '
     'inference exceeds tpm/rpm limit (429: you can retry your request)"', "quota_or_rate_limit"),
    ("executor_nonzero", "opencode_nonzero:exit=1:executor_nonzero name=APIError status=429 message=slow down",
     "quota_or_rate_limit"),
    ("executor_nonzero", "opencode_nonzero:exit=1:executor_nonzero message=OpenCode Zen Free: Free usage limit reached",
     "quota_or_rate_limit"),
    ("executor_nonzero", "opencode_nonzero:exit=1:executor_nonzero message=(out of its allowance: not asked again before 07:06 UTC-4)",
     "quota_or_rate_limit"),
    ("executor_nonzero", "opencode_nonzero:exit=1073807364:executor_nonzero", "executor_terminated"),
    ("owner_window_binding_outside_confirmed_pool", "owner_window_binding_outside_confirmed_pool",
     "owner_window_binding_outside_confirmed_pool"),
    ("stream_budget_abort_confirmed", "stream_budget_abort_confirmed", "stream_budget_abort_confirmed"),
    ("stream_budget_abort_unknown", "stream_budget_abort_unknown", "stream_budget_abort_unknown"),
    ("stream_budget_usage_unknown_before_dispatch", "stream_budget_usage_unknown_before_dispatch",
     "stream_budget_usage_unknown_before_dispatch"),
    ("stream_budget_exhausted_before_dispatch", "stream_budget_exhausted_before_dispatch",
     "stream_budget_exhausted_before_dispatch"),
    ("server_budget_snapshot_unavailable", "server_budget_snapshot_unavailable",
     "server_budget_snapshot_unavailable"),
    ("server_budget_snapshot_invalid", "server_budget_snapshot_invalid", "server_budget_snapshot_invalid"),
    ("server_transport_failed", "server_transport_failed", "server_transport_failed"),
    ("server_transport_internal_failure", "server_transport_internal_failure", "server_transport_internal_failure"),
    ("server_stream_stalled", "server_stream_stalled", "server_stream_stalled"),
    ("server_event_too_large", "server_event_too_large", "server_event_too_large"),
    ("server_event_disconnected", "server_event_disconnected", "server_event_disconnected"),
    ("server_http_request_failed", "server_http_request_failed", "server_http_request_failed"),
    ("server_process_exited_before_health", "server_process_exited_before_health",
     "server_process_exited_before_health"),
    ("server_health_timeout", "server_health_timeout", "server_health_timeout"),
])
def test_host_and_quota_failures_are_neither_attempts_nor_failures(classification, detail, cause):
    """Live 2026-11-17: stalls and the #1526 base mismatch demoted GLM-5.3 from tier 4 to 2."""
    store = TaskStore(":memory:")
    for _ in range(3):
        _task(store, "glm", "READY_FOR_REVIEW")
    for _ in range(3):
        failed = _task(store, "glm", "FAILED", classification, tokens=200)
        store._conn.execute("UPDATE tasks SET failure_detail=? WHERE id=?", (detail, failed.id))
    store._conn.execute("INSERT INTO task_events (id, task_id, type, timestamp, title, description, raw_log, metadata) "
                        "SELECT 'sel-' || id, id, 'MODEL_SELECTED', '', '', '', '', "
                        "'{\"kind\": \"code\", \"difficulty\": 3}' FROM tasks")
    store._conn.commit()
    profile = compute_agent_profiles(store)["glm"]
    assert (profile["attempts"], profile["ok"], profile["failed"]) == (3, 3, 0)
    assert profile["failure_kinds"] == {} and profile["success_rate"] == 1.0
    assert profile["task_buckets"]["code:3"]["attempts"] == 3
    assert profile["content_attempts"] == {"code": {"attempts": 3, "refusals": 0}}
    if cause is not None:
        assert profile["neutral_failures"] == {cause: 3}
        assert profile["failure_attribution"]["executor" if cause not in {"quota_or_rate_limit"} else "upstream"] == 3
        assert profile["observed_tokens"] == 600  # tokens spent are still counted
    store._conn.close()


@pytest.mark.parametrize("classification,detail,kind", [
    ("deterministic_validation_failure", "functional_check_failed", "deterministic_validation_failure"),
    ("deterministic_validation_failure", "functional_implementation_missing", "deterministic_validation_failure"),
    # The patch the model left broke hygiene (e.g. test artifacts in the tree): its work.
    ("deterministic_validation_failure", "functional_patch_hygiene_failed", "deterministic_validation_failure"),
    # The model ended its turn without changing the product: its work.
    ("codex_no_product_changes", "", "codex_no_product_changes"),
    ("timeout", "opencode_timeout:3600", "timeout"),
    ("executor_nonzero", "opencode_nonzero:exit=1:executor_nonzero", "executor_nonzero"),
    # A message that only mentions a number is not a rate limit; other API errors stay the model's.
    ("executor_nonzero", "opencode_nonzero:exit=1:executor_nonzero name=APIError status=500 message=line 1429",
     "executor_nonzero"),
    ("codex_event_limit_exceeded", "", "codex_event_limit_exceeded"),
    ("model_review_invalid_output", "", "model_review_invalid_output"),
])
def test_real_model_failures_still_count(classification, detail, kind):
    store = TaskStore(":memory:")
    _task(store, "glm", "READY_FOR_REVIEW")
    failed = _task(store, "glm", "FAILED", classification)
    store._conn.execute("UPDATE tasks SET failure_detail=? WHERE id=?", (detail, failed.id))
    store._conn.commit()
    profile = compute_agent_profiles(store)["glm"]
    assert (profile["attempts"], profile["ok"], profile["failed"]) == (2, 1, 1)
    assert profile["failure_kinds"] == {kind: 1} and "neutral_failures" not in profile
    store._conn.close()


def test_neutral_classes_reuse_the_host_definitions():
    from reverse_agent.platform_v1 import goal_service, model_profiles, model_review
    assert goal_service.HOST_RETRY_CLASSES is model_profiles.HOST_RETRY_CLASSES
    assert model_review.ABANDONED_NO_REPLY in model_profiles.HOST_PLUMBING_CLASSES


def test_provider_rate_limit_reply_recognizes_free_usage_limit_and_allowance():
    from reverse_agent.platform_v1.model_availability import no_credits_error, provider_rate_limit_reply
    magpie_msg = (
        "AI_APICallError: OpenCode Zen Free: Free usage limit reached. Free models work in OpenCode "
        "(https://opencode.ai); subscribe to OpenCode Go to keep going: https://opencode.ai/go "
        "(out of its allowance: not asked again before 07:06 UTC-4)"
    )
    assert provider_rate_limit_reply("Free usage limit reached") is True
    assert provider_rate_limit_reply("out of its allowance") is True
    assert provider_rate_limit_reply(magpie_msg) is True
    assert no_credits_error(magpie_msg) is None
    assert provider_rate_limit_reply("HTTP 429 Credits exhausted") is False
    assert provider_rate_limit_reply("status=429 insufficient credits") is False
    assert provider_rate_limit_reply("Internal server error 500") is False


def test_provider_rate_limit_reply_recognizes_prod_stall_wordings():
    # #1937: each wording sat behind a 35-minute "stall" because OpenCode retried it silently.
    from reverse_agent.platform_v1.model_availability import no_credits_error, provider_rate_limit_reply
    for text in (
        "Trae CN: Trae CN: Your requests have exceeded the quota. (HTTP 429, rate_limit_error)",
        "Trae CN: Your requests have exceeded the quota.",
        "AI_APICallError: upstream busy (HTTP 429, rate_limit_error)",
        "浣熊小浣: 系统检测到当前账号存在异常调用，模型调用功能已暂时受限。请稍后再试",
        "429 使用量已超出频率限制，将在 2026-11-14 23:21:27 UTC+8 重置",
    ):
        assert provider_rate_limit_reply(text) is True, text
        assert no_credits_error(text) is None, text
    assert provider_rate_limit_reply("the quota file was exceeded by the test (HTTP 500)") is False
    assert provider_rate_limit_reply("HTTP 4290 bytes") is False


def test_server_budget_and_transport_classes_remain_non_agent_failures():
    from reverse_agent.platform_v1 import goal_service
    server_plumbing = (
        "stream_budget_abort_confirmed",
        "stream_budget_abort_unknown",
        "stream_budget_usage_unknown_before_dispatch",
        "stream_budget_exhausted_before_dispatch",
        "server_budget_snapshot_unavailable",
        "server_budget_snapshot_invalid",
        "server_transport_failed",
        "server_transport_internal_failure",
    )
    for cls in server_plumbing:
        assert goal_service._NON_AGENT_FAILURE.search(cls), cls


def test_leaving_the_approved_scope_is_the_attempts_own_failure():
    from reverse_agent.platform_v1.model_profiles import neutral_failure
    failed = "deterministic_validation_failure"
    assert neutral_failure(failed, "functional_observation_failed:artifact_path_outside_allowlist") == ""
    assert neutral_failure(failed, "functional_observation_failed:OSError") == "functional_observation_failed"


@pytest.mark.parametrize("classification, detail, neutral", [
    ("network_provider_failure", "", True),
    ("executor_nonzero", "opencode_nonzero:exit=1:executor_nonzero name=APIError status=502 message=Bad Gateway", True),
    ("executor_nonzero", 'opencode_nonzero:exit=1:executor_nonzero name=UnknownError message={"message":"x '
                         '(504: you can retry your request)"}', True),
    ("claude_code_turn_failed:api_error_502", "", True),
    # A 500 can be the request's own doing, and quoted text is no upstream evidence.
    ("executor_nonzero", "opencode_nonzero:exit=1:executor_nonzero name=APIError status=500 message=boom", False),
    ("executor_nonzero", "opencode_nonzero:exit=1:executor_nonzero name=APIError status=400 message=status=502", False),
    ("executor_nonzero", "opencode_nonzero:exit=1:executor_nonzero", False),
    ("claude_code_turn_failed:api_error", "", False),
    ("deterministic_validation_failure", "test says status=502 (502: you can retry your request)", False),
])
def test_only_structured_upstream_connection_failures_are_neutral(classification, detail, neutral):
    from reverse_agent.platform_v1.model_profiles import neutral_failure
    assert neutral_failure(classification, detail) == ("network_provider_failure" if neutral else "")


def test_server_session_and_deadline_attribution_and_recency_decay():
    from datetime import datetime, timedelta, timezone
    store = TaskStore(":memory:")
    now = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
    iso = lambda dt: dt.isoformat().replace("+00:00", "Z")

    t_sess = _task(store, "srv", "FAILED", "server_session_error")
    t_dl = _task(store, "srv", "FAILED", "server_role_deadline_exceeded")
    t_429 = _task(store, "srv", "FAILED", "api_error_429")
    t_old_fail = _task(store, "srv", "FAILED", "deterministic_validation_failure")
    t_new_ok = _task(store, "srv", "READY_FOR_REVIEW")
    old_stamp = iso(now - timedelta(days=9))  # 3 half-lives -> 0.125 weight
    new_stamp = iso(now)
    for task in (t_sess, t_dl, t_429, t_new_ok):
        store._conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (new_stamp, task.id))
    store._conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (old_stamp, t_old_fail.id))
    store._conn.commit()

    profile = compute_agent_profiles(store, now=now.timestamp())["srv"]
    assert profile["attempts"] == 2 and profile["ok"] == 1 and profile["failed"] == 1
    assert profile["failure_attribution"] == {"capability": 1, "upstream": 1, "executor": 2}
    assert profile["neutral_failures"]["server_session_error"] == 1
    assert profile["neutral_failures"]["server_role_deadline_exceeded"] == 1
    assert profile["recent_attempts"] == pytest.approx(1.125, abs=1e-4)
    assert profile["recent_ok"] == pytest.approx(1.0, abs=1e-4)
    assert profile["recent_success_rate"] == pytest.approx(1.0 / 1.125, abs=1e-4)


def test_codex_frame_limit_preserves_usage_without_changing_capability_buckets():
    store = TaskStore(":memory:")
    try:
        done = _task(store, "codex-main", "READY_FOR_REVIEW", tokens=100, kind="codex")

        def select(task, difficulty):
            store._conn.execute(
                "INSERT INTO task_events (id, task_id, type, timestamp, title, description, raw_log, metadata) "
                "VALUES (?, ?, 'MODEL_SELECTED', '', '', '', '', ?)",
                (f"sel-{task.id}", task.id, '{"kind":"code","difficulty":%d}' % difficulty))
            store._conn.commit()

        select(done, 3)
        before = compute_agent_profiles(store, now=0)["codex-main"]
        for difficulty in (3, 5):
            failed = _task(store, "codex-main", "FAILED", "codex_frame_limit_exceeded",
                           tokens=200, kind="codex")
            select(failed, difficulty)
        after = compute_agent_profiles(store, now=0)["codex-main"]

        assert after["neutral_failures"] == {"codex_frame_limit_exceeded": 2}
        assert after["observed_tokens"] == before["observed_tokens"] + 400
        for counter in ("attempts", "ok", "failed"):
            assert after[counter] == before[counter]
        assert after["task_buckets"] == before["task_buckets"]
        assert after["content_attempts"] == before["content_attempts"]
        assert after["failure_kinds"] == {}
        assert after["failure_attribution"] == {"capability": 0, "upstream": 0, "executor": 2}
    finally:
        store._conn.close()


def test_stream_limit_exceeded_is_neutral_executor_plumbing():
    from reverse_agent.platform_v1.model_profiles import HOST_PLUMBING_CLASSES, neutral_failure
    store = TaskStore(":memory:")
    t_claude = _task(store, "claude-opus", "FAILED", "claude_code_stream_limit_exceeded", kind="claude_code")
    t_codex = _task(store, "codex-main", "FAILED", "codex_stream_limit_exceeded", kind="codex")
    assert {"claude_code_stream_limit_exceeded", "codex_stream_limit_exceeded"} <= HOST_PLUMBING_CLASSES
    assert neutral_failure("claude_code_stream_limit_exceeded", "") == "claude_code_stream_limit_exceeded"
    assert neutral_failure("codex_stream_limit_exceeded", "") == "codex_stream_limit_exceeded"
    profiles = compute_agent_profiles(store)
    for task, cls in ((t_claude, "claude_code_stream_limit_exceeded"), (t_codex, "codex_stream_limit_exceeded")):
        p = profiles[task.binding_ref]
        assert p["attempts"] == 0 and p["failed"] == 0
        assert p["failure_attribution"] == {"capability": 0, "upstream": 0, "executor": 1}
        assert p["neutral_failures"][cls] == 1


def test_functional_check_not_run_is_neutral_host_validation_detail():
    from reverse_agent.platform_v1.model_profiles import HOST_VALIDATION_DETAILS, neutral_failure
    store = TaskStore(":memory:")
    t_env = _task(store, "opencode-env", "FAILED", "deterministic_validation_failure")
    store._conn.execute("UPDATE tasks SET failure_detail = ? WHERE id = ?", ("functional_check_not_run", t_env.id))
    store._conn.commit()
    assert "functional_check_not_run" in HOST_VALIDATION_DETAILS
    assert neutral_failure("deterministic_validation_failure", "functional_check_not_run") == "functional_check_not_run"
    assert neutral_failure("functional_check_not_run", "") == "functional_check_not_run"
    p = compute_agent_profiles(store)[t_env.binding_ref]
    assert p["attempts"] == 0 and p["failed"] == 0
    assert p["failure_attribution"] == {"capability": 0, "upstream": 0, "executor": 1}
    assert p["neutral_failures"]["functional_check_not_run"] == 1


@pytest.mark.parametrize("kind", ["review", "code", None])
def test_rejected_verdict_is_success_only_for_review_tasks(kind):
    store = TaskStore(":memory:")
    try:
        task = _task(store, "reviewer", "FAILED", "model_review_rejected", tokens=123)
        if kind is not None:
            store._conn.execute(
                "INSERT INTO task_events (id, task_id, type, timestamp, title, description, raw_log, metadata) "
                "VALUES (?, ?, 'MODEL_SELECTED', '', '', '', '', ?)",
                (f"sel-{task.id}", task.id, '{"kind":"%s","difficulty":4}' % kind))
            store._conn.commit()
        profile = compute_agent_profiles(store)["reviewer"]
        ok = int(kind == "review")
        assert (profile["attempts"], profile["ok"], profile["failed"]) == (1, ok, 1 - ok)
        assert profile["failure_attribution"]["capability"] == 1 - ok
        assert profile["observed_tokens"] == 123
        if kind:
            bucket = profile["task_buckets"][f"{kind}:4"]
            assert (bucket["attempts"], bucket["ok"], bucket["recent_success_rate"]) == (1, ok, ok)
        assert store._conn.execute("SELECT status FROM tasks WHERE id=?", (task.id,)).fetchone()[0] == "FAILED"
    finally:
        store._conn.close()


def _select_kind(store, task, kind, difficulty=4):
    store._conn.execute(
        "INSERT INTO task_events (id, task_id, type, timestamp, title, description, raw_log, metadata) "
        "VALUES (?, ?, 'MODEL_SELECTED', '', '', '', '', ?)",
        (f"sel-{task.id}", task.id, '{"kind":"%s","difficulty":%d}' % (kind, difficulty)))
    store._conn.commit()


def test_no_reply_rows_stay_capability_neutral_but_count_as_non_completions():
    store = TaskStore(":memory:")
    try:
        for _ in range(5):
            task = _task(store, "flaky", "FAILED", "model_review_abandoned_no_reply")
            _select_kind(store, task, "review")
        profile = compute_agent_profiles(store)["flaky"]
        # Capability buckets stay unchanged by no-reply rows: the model was never judged.
        assert (profile["attempts"], profile["ok"], profile["failed"]) == (0, 0, 0)
        assert profile["success_rate"] is None and "task_buckets" not in profile
        assert profile["failure_kinds"] == {}
        assert profile["neutral_failures"] == {"model_review_abandoned_no_reply": 5}
        # Execution reliability records them as non-completions of the review kind.
        reliability = profile["execution_reliability"]["review"]
        assert reliability["non_completions"] == 5 and reliability["completed"] == 0
        assert reliability["consecutive_non_completions"] == 5
        assert reliability["recent_non_completion_ratio"] == 1.0
        assert reliability["reliable"] is False
        store._conn.close()
    finally:
        store._conn.close()


def test_a_completed_execution_restores_reliability_and_a_reject_counts_as_completed():
    store = TaskStore(":memory:")
    try:
        for _ in range(5):
            _select_kind(store, _task(store, "flaky", "FAILED", "model_review_abandoned_no_reply"), "review")
        # A REJECT is a completed execution: the reviewer answered and judged (#1886).
        _select_kind(store, _task(store, "flaky", "FAILED", "model_review_rejected"), "review")
        profile = compute_agent_profiles(store)["flaky"]
        reliability = profile["execution_reliability"]["review"]
        assert reliability["completed"] == 1 and reliability["non_completions"] == 5
        assert reliability["consecutive_non_completions"] == 0
        assert reliability["reliable"] is True
        # The REJECT was reclassified as a completed review for capability too.
        assert profile["task_buckets"]["review:4"]["ok"] == 1
        # A clean success also restores reliability.
        for _ in range(4):
            _select_kind(store, _task(store, "flaky2", "FAILED", "model_review_abandoned_no_reply"), "review")
        _select_kind(store, _task(store, "flaky2", "COMPLETED"), "review")
        reliability = compute_agent_profiles(store)["flaky2"]["execution_reliability"]["review"]
        assert reliability["reliable"] is True and reliability["consecutive_non_completions"] == 0
        # Reliability is per kind: review non-completions do not mark the code kind.
        _select_kind(store, _task(store, "flaky2", "COMPLETED"), "code", difficulty=3)
        profile = compute_agent_profiles(store)["flaky2"]
        assert "code" in profile["execution_reliability"]
        assert profile["execution_reliability"]["code"]["reliable"] is True
        store._conn.close()
    finally:
        store._conn.close()


def test_quota_and_overload_rows_are_neither_completions_nor_non_completions():
    store = TaskStore(":memory:")
    try:
        for _ in range(3):
            _select_kind(store, _task(store, "acct", "FAILED", "api_error_429"), "review")
        _select_kind(store, _task(store, "acct", "FAILED", "provider_quota_limit"), "review")
        task = _task(store, "acct", "FAILED", "executor_nonzero")
        store._conn.execute("UPDATE tasks SET failure_detail=? WHERE id=?",
                            ("opencode_nonzero:exit=1:executor_nonzero message=at capacity", task.id))
        store._conn.commit()
        _select_kind(store, task, "review")
        profile = compute_agent_profiles(store)["acct"]
        # Provider capacity answers say nothing about whether the route answers:
        # no reliability evidence is recorded for them at all.
        assert profile.get("execution_reliability", {}).get("review") is None
        store._conn.close()
    finally:
        store._conn.close()


def test_transport_failures_count_as_non_completions_and_updated_at_orders_recovery():
    store = TaskStore(":memory:")
    try:
        # An earlier-created task that completes later restores reliability.
        recovered = _task(store, "srv", "COMPLETED",
                          start="2026-12-01T00:00:00Z", end="2026-12-01T00:10:00Z")
        for idx, cls in enumerate(("server_transport_failed", "server_event_disconnected",
                                   "server_process_start_failed", "server_transport_failed")):
            fail = _task(store, "srv", "FAILED", cls)
            store._conn.execute("UPDATE tasks SET updated_at=? WHERE id=?",
                                (f"2026-12-01T00:0{idx + 1}:00Z", fail.id))
            _select_kind(store, fail, "review")
        store._conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", ("2026-12-01T00:08:00Z", recovered.id))
        store._conn.commit()
        _select_kind(store, recovered, "review")
        rel = compute_agent_profiles(store)["srv"]["execution_reliability"]["review"]
        assert rel["non_completions"] == 4 and rel["completed"] == 1
        assert rel["consecutive_non_completions"] == 0 and rel["reliable"] is True
        store._conn.close()
    finally:
        store._conn.close()


def test_tier_report_compares_reclassification_without_writes():
    from reverse_agent.platform_v1.model_profiles import tier_report

    store = TaskStore(":memory:")
    try:
        for _ in range(3):
            _task(store, "reviewer", "FAILED", "model_review_rejected")
            _task(store, "coder", "COMPLETED")
            _task(store, "coder", "FAILED", "codex_tool_launch_failed")
        store._conn.execute(
            "INSERT INTO task_events (id, task_id, type, timestamp, title, description, raw_log, metadata) "
            "SELECT 'sel-' || id, id, 'MODEL_SELECTED', '', '', '', '', "
            "CASE WHEN binding_ref='reviewer' THEN '{\"kind\":\"review\",\"difficulty\":4}' "
            "ELSE '{\"kind\":\"code\",\"difficulty\":3}' END FROM tasks")
        store._conn.commit()
        snapshot = list(store._conn.iterdump())
        changes = store._conn.total_changes
        store._conn.execute("PRAGMA query_only=ON")
        report = tier_report(store)
        assert report["reviewer"]["review:4"] == {
            "before": {
                "attempts": 3, "ok": 0, "tier": 2,
                "reliability": {"attempts": 3, "ok": 0, "rate": 0.0},
                "quality": {"adjudicated": 0, "agreed": 0, "true_accept": 0, "false_accept": 0,
                            "true_reject": 0, "false_reject": 0, "accuracy": None, "false_accept_rate": None},
            },
            "after": {
                "attempts": 3, "ok": 3, "tier": 2,
                "reliability": {"attempts": 3, "ok": 3, "rate": 1.0},
                "quality": {"adjudicated": 0, "agreed": 0, "true_accept": 0, "false_accept": 0,
                            "true_reject": 0, "false_reject": 0, "accuracy": None, "false_accept_rate": None},
            },
        }
        assert report["coder"]["code:3"] == {
            "before": {"attempts": 6, "ok": 3, "tier": 2},
            "after": {"attempts": 3, "ok": 3, "tier": 3}}
        assert set(tier_report(store, kinds=("review",))["coder"]) == {f"review:{i}" for i in range(1, 6)}
        assert store._conn.total_changes == changes
        assert list(store._conn.iterdump()) == snapshot
    finally:
        store._conn.close()


def _select_review(store, task, *, difficulty=4):
    store._conn.execute(
        "INSERT INTO task_events (id, task_id, type, timestamp, title, description, raw_log, metadata) "
        "VALUES (?, ?, 'MODEL_SELECTED', '2026-12-06T00:00:00Z', '', '', '', ?)",
        (f"sel-{task.id}", task.id, json.dumps({"kind": "review", "difficulty": difficulty})),
    )


def test_always_accept_reviewer_with_ten_valid_replies_and_zero_adjudications_stays_unproven():
    from reverse_agent.platform_v1.model_profiles import tier_report
    from reverse_agent.platform_v1.routing_capabilities import tier_detail

    store = TaskStore(":memory:")
    try:
        for _ in range(10):
            t = _task(store, "yes-man", "READY_FOR_REVIEW")
            _select_review(store, t, difficulty=4)
        store._conn.commit()
        profile = compute_agent_profiles(store)["yes-man"]
        assert profile["review_reliability"] == {"attempts": 10, "ok": 10, "rate": 1.0}
        assert profile["review_quality"]["adjudicated"] == 0
        detail = tier_detail("unmeasured-reviewer", profile, "review", 4)
        assert detail["unproven"] is True
        assert detail["tier"] == 2
        assert detail["review_evidence_basis"] == "reliability_only"
        cell = tier_report(store, kinds=("review",))["yes-man"]["review:4"]["after"]
        assert cell["reliability"] == {"attempts": 10, "ok": 10, "rate": 1.0}
        assert cell["quality"]["adjudicated"] == 0
        assert cell["tier"] == 2
    finally:
        store._conn.close()


def test_reviewer_with_five_adjudicated_true_verdicts_becomes_demonstrated():
    from reverse_agent.platform_v1.model_profiles import tier_report
    from reverse_agent.platform_v1.routing_capabilities import tier_detail

    store = TaskStore(":memory:")
    try:
        for i in range(5):
            rev = _task(store, "good-rev", "READY_FOR_REVIEW" if i < 3 else "FAILED",
                        "" if i < 3 else "model_review_rejected")
            _select_review(store, rev, difficulty=4)
            outcome = "true_accept" if i < 3 else "true_reject"
            store._conn.execute(
                "INSERT INTO task_evidence (id, task_id, category, label, value, status, detail, raw_json_digest) "
                "VALUES (?, ?, 'ReviewAdjudication', 'adj', 'v', 'BOUND', ?, 'd')",
                (f"adj-{i}", rev.id, json.dumps({"outcome": outcome})),
            )
        store._conn.commit()
        profile = compute_agent_profiles(store)["good-rev"]
        assert profile["review_quality"]["adjudicated"] == 5
        assert profile["review_quality"]["agreed"] == 5
        assert profile["review_quality"]["false_accept_rate"] == 0.0
        detail = tier_detail("unmeasured-reviewer", profile, "review", 4)
        assert detail["unproven"] is False
        assert detail["tier"] == 4
        assert detail["source"] == "measured"
        assert detail["review_evidence_basis"] == "adjudicated_quality"
        cell = tier_report(store, kinds=("review",))["good-rev"]["review:4"]["after"]
        assert cell["tier"] == 4
        assert cell["quality"]["agreed"] == 5
    finally:
        store._conn.close()


def test_false_accept_from_failed_required_check_and_repair_adjudication_count_against_quality():
    from reverse_agent.platform_v1.routing_capabilities import tier_detail

    store = TaskStore(":memory:")
    try:
        # Producer run-1 accepted by rev-a, yet FunctionalValidation failed on run-1 -> false_accept!
        prod = _task(store, "impl", "READY_FOR_REVIEW")
        rev_bad = _task(store, "rev-a", "READY_FOR_REVIEW")
        _select_review(store, rev_bad, difficulty=4)
        store._conn.execute(
            "INSERT INTO task_evidence (id, task_id, category, label, value, status, detail, raw_json_digest) VALUES "
            "(?, ?, 'ArtifactInput', 'in', 'v', 'BOUND', ?, 'd1'), "
            "(?, ?, 'FunctionalValidation', 'fv', 'v', 'BOUND', ?, 'd2')",
            (
                "ai-1", rev_bad.id, json.dumps({"producer_task_id": prod.id, "producer_execution_id": "run-1"}),
                "fv-1", prod.id, json.dumps({"execution_id": "run-1", "passed": False}),
            ),
        )
        # Producer run-2 rejected by rev-b (true_reject after repair on finding path & run-3 accept)
        # while peer rev-false-rej rejected run-3 even though run-3 was already accepted with no code change (false_reject).
        rev_good = _task(store, "rev-b", "FAILED", "model_review_rejected")
        rev_accept_3 = _task(store, "rev-b", "READY_FOR_REVIEW")
        rev_false_rej = _task(store, "rev-c", "FAILED", "model_review_rejected")
        for r in (rev_good, rev_accept_3, rev_false_rej):
            _select_review(store, r, difficulty=4)
        store._conn.execute(
            "INSERT INTO task_evidence (id, task_id, category, label, value, status, detail, raw_json_digest) VALUES "
            "(?, ?, 'ArtifactInput', 'in', 'v', 'BOUND', ?, 'd3'), "
            "(?, ?, 'ArtifactInput', 'in', 'v', 'BOUND', ?, 'd4'), "
            "(?, ?, 'ArtifactInput', 'in', 'v', 'BOUND', ?, 'd5'), "
            "(?, ?, 'ReviewRepair', 'rep', 'v', 'BOUND', ?, 'd6')",
            (
                "ai-2", rev_good.id, json.dumps({"producer_task_id": prod.id, "producer_execution_id": "run-2"}),
                "ai-3", rev_accept_3.id, json.dumps({"producer_task_id": prod.id, "producer_execution_id": "run-3"}),
                "ai-4", rev_false_rej.id, json.dumps({"producer_task_id": prod.id, "producer_execution_id": "run-3"}),
                "rr-1", prod.id, json.dumps({"findings": [{"path": "app.py"}]}),
            ),
        )
        store._conn.execute(
            "INSERT INTO task_changed_files (task_id, path, status, additions, deletions, diff_digest) "
            "VALUES (?, 'app.py', 'M', 1, 1, 'd')",
            (prod.id,),
        )
        # Add explicit true_accept adjudication for rev_accept_3 so rev_false_rej contradicts an adjudicated accept;
        # without explicit adjudication, sibling replies must never manufacture false_reject.
        store._conn.execute(
            "INSERT INTO task_evidence (id, task_id, category, label, value, status, detail, raw_json_digest) "
            "VALUES ('ta-acc3', ?, 'ReviewAdjudication', 'adj', 'v', 'BOUND', ?, 'd7')",
            (rev_accept_3.id, json.dumps({"outcome": "true_accept"})),
        )
        # Add 4 more true_accepts for rev-a so total adjudicated = 5 with 1 false_accept (rate=0.2, accuracy=0.8),
        # plus one more false_accept to push false_accept_rate above 0.2 -> demoted to tier 3.
        for i in range(4):
            t = _task(store, "rev-a", "READY_FOR_REVIEW")
            _select_review(store, t, difficulty=4)
            store._conn.execute(
                "INSERT INTO task_evidence (id, task_id, category, label, value, status, detail, raw_json_digest) "
                "VALUES (?, ?, 'ReviewAdjudication', 'adj', 'v', 'BOUND', ?, 'da')",
                (f"ta-{i}", t.id, json.dumps({"outcome": "true_accept"})),
            )
        t_extra_fa = _task(store, "rev-a", "READY_FOR_REVIEW")
        _select_review(store, t_extra_fa, difficulty=4)
        store._conn.execute(
            "INSERT INTO task_evidence (id, task_id, category, label, value, status, detail, raw_json_digest) "
            "VALUES (?, ?, 'ReviewAdjudication', 'adj', 'v', 'BOUND', ?, 'db')",
            ("fa-2", t_extra_fa.id, json.dumps({"outcome": "false_accept"})),
        )
        store._conn.commit()
        profiles = compute_agent_profiles(store)
        pa = profiles["rev-a"]
        assert pa["review_quality"]["false_accept"] == 2
        assert pa["review_quality"]["adjudicated"] == 6
        assert tier_detail("unmeasured", pa, "review", 4)["tier"] == 3  # demoted below 4 due to false ACCEPTs
        assert profiles["rev-b"]["review_quality"]["true_reject"] == 1
        assert profiles["rev-c"]["review_quality"]["false_reject"] == 1
    finally:
        store._conn.close()


def test_production_nested_artifact_input_and_repair_task_correlation():
    store = TaskStore(":memory:")
    try:
        prod = _task(store, "impl", "READY_FOR_REVIEW")
        rev_fa = _task(store, "rev-nested", "READY_FOR_REVIEW")
        rev_tr = _task(store, "rev-tr", "FAILED", "model_review_rejected")
        repair = _task(store, "impl", "READY_FOR_REVIEW")
        for r in (rev_fa, rev_tr):
            _select_review(store, r, difficulty=4)
        store._conn.execute(
            "INSERT INTO task_evidence (id, task_id, category, label, value, status, detail, raw_json_digest) VALUES "
            "(?, ?, 'ArtifactInput', 'in', 'v', 'BOUND', ?, 'n1'), "
            "(?, ?, 'FunctionalValidation', 'fv', 'v', 'BOUND', ?, 'n2'), "
            "(?, ?, 'ArtifactInput', 'in', 'v', 'BOUND', ?, 'n3'), "
            "(?, ?, 'ReviewRepair', 'rep', 'v', 'BOUND', ?, 'n4')",
            (
                "ai-n1", rev_fa.id, json.dumps({"producer": {"task_id": prod.id, "execution_id": "exec-1"}}),
                "fv-n1", prod.id, json.dumps({"execution_id": "exec-1", "passed": False}),
                "ai-n2", rev_tr.id, json.dumps({"producer": {"task_id": prod.id, "execution_id": "exec-2"}}),
                "rr-n1", repair.id, json.dumps({
                    "review_task_id": rev_tr.id,
                    "producer": {"task_id": prod.id, "execution_id": "exec-2"},
                    "findings": [{"path": "mod.py"}],
                }),
            ),
        )
        store._conn.execute(
            "INSERT INTO task_changed_files (task_id, path, status, additions, deletions, diff_digest) "
            "VALUES (?, 'mod.py', 'M', 2, 1, 'd')",
            (repair.id,),
        )
        store._conn.commit()
        profiles = compute_agent_profiles(store)
        assert profiles["rev-nested"]["review_quality"]["false_accept"] == 1
        assert profiles["rev-tr"]["review_quality"]["true_reject"] == 1
    finally:
        store._conn.close()


def test_unadjudicated_sibling_replies_and_empty_repairs_never_manufacture_quality():
    store = TaskStore(":memory:")
    try:
        prod = _task(store, "impl", "READY_FOR_REVIEW")
        rev_rej = _task(store, "rev-x", "FAILED", "model_review_rejected")
        rev_acc_same = _task(store, "rev-y", "READY_FOR_REVIEW")
        rev_acc_later = _task(store, "rev-z", "READY_FOR_REVIEW")
        for r in (rev_rej, rev_acc_same, rev_acc_later):
            _select_review(store, r, difficulty=4)
        store._conn.execute(
            "INSERT INTO task_evidence (id, task_id, category, label, value, status, detail, raw_json_digest) VALUES "
            "(?, ?, 'ArtifactInput', 'in', 'v', 'BOUND', ?, 'u1'), "
            "(?, ?, 'ArtifactInput', 'in', 'v', 'BOUND', ?, 'u2'), "
            "(?, ?, 'ArtifactInput', 'in', 'v', 'BOUND', ?, 'u3')",
            (
                "ai-u1", rev_rej.id, json.dumps({"producer": {"task_id": prod.id, "execution_id": "exec-a"}}),
                "ai-u2", rev_acc_same.id, json.dumps({"producer": {"task_id": prod.id, "execution_id": "exec-a"}}),
                "ai-u3", rev_acc_later.id, json.dumps({"producer": {"task_id": prod.id, "execution_id": "exec-b"}}),
            ),
        )
        store._conn.commit()
        profiles = compute_agent_profiles(store)
        assert profiles["rev-x"]["review_quality"]["adjudicated"] == 0
        assert profiles["rev-y"]["review_quality"]["adjudicated"] == 0
        assert profiles["rev-z"]["review_quality"]["adjudicated"] == 0
    finally:
        store._conn.close()


def test_executionless_failed_validation_does_not_poison_later_execution_accept():
    store = TaskStore(":memory:")
    try:
        prod = _task(store, "impl", "READY_FOR_REVIEW")
        rev_run2 = _task(store, "rev-clean", "READY_FOR_REVIEW")
        _select_review(store, rev_run2, difficulty=4)
        store._conn.execute(
            "INSERT INTO task_evidence (id, task_id, category, label, value, status, detail, raw_json_digest) VALUES "
            "('fv-noexec', ?, 'FunctionalValidation', 'fv', 'v', 'BOUND', ?, 'e1'), "
            "('ai-run2', ?, 'ArtifactInput', 'in', 'v', 'BOUND', ?, 'e2')",
            (
                prod.id, json.dumps({"passed": False}),
                rev_run2.id, json.dumps({"producer": {"task_id": prod.id, "execution_id": "run-2"}}),
            ),
        )
        store._conn.commit()
        profiles = compute_agent_profiles(store)
        assert profiles["rev-clean"]["review_quality"]["adjudicated"] == 0
        assert profiles["rev-clean"]["review_quality"]["false_accept"] == 0
    finally:
        store._conn.close()


def test_review_high_confidence_benchmark_cannot_bypass_adjudication_floor_and_priors_do_not_distort_quality():
    from reverse_agent.platform_v1 import capability_benchmarks as cb
    from reverse_agent.platform_v1.routing_capabilities import tier_detail
    from tests.platform_v1.test_capability_benchmarks import five_models

    bench = cb.BenchmarkPriors(five_models())
    # 0 adjudications + 10 valid replies + high-confidence m5 benchmark prior -> must remain unproven=True.
    store = TaskStore(":memory:")
    try:
        for _ in range(10):
            rev = _task(store, "yes-man", "READY_FOR_REVIEW")
            _select_review(store, rev, difficulty=4)
        store._conn.commit()
        profile_unadj = compute_agent_profiles(store)["yes-man"]
        detail_unadj = tier_detail("m5", profile_unadj, "review", 4, benchmarks=bench)
        assert detail_unadj["unproven"] is True
        assert detail_unadj["review_evidence_basis"] == "reliability_only"
    finally:
        store._conn.close()

    # 5/5 adjudicated true verdicts + weak m1 benchmark prior + 3 non-verdict timeouts -> tier 4, unproven=False.
    store2 = TaskStore(":memory:")
    try:
        for i in range(5):
            rev = _task(store2, "pure-rev", "READY_FOR_REVIEW")
            _select_review(store2, rev, difficulty=4)
            store2._conn.execute(
                "INSERT INTO task_evidence (id, task_id, category, label, value, status, detail, raw_json_digest) "
                "VALUES (?, ?, 'ReviewAdjudication', 'adj', 'v', 'BOUND', ?, 'pq')",
                (f"pq-{i}", rev.id, json.dumps({"outcome": "true_accept"})),
            )
        for _ in range(3):
            to_rev = _task(store2, "pure-rev", "FAILED", "executor_timeout")
            _select_review(store2, to_rev, difficulty=4)
        store2._conn.commit()
        profile_adj = compute_agent_profiles(store2)["pure-rev"]
        detail_adj = tier_detail("m1", profile_adj, "review", 4, benchmarks=bench)
        assert detail_adj["tier"] == 4
        assert detail_adj["unproven"] is False
        assert detail_adj["source"] == "measured"
        assert detail_adj["review_evidence_basis"] == "adjudicated_quality"
    finally:
        store2._conn.close()


def test_model_review_rejected_verdicts_count_as_valid_review_reliability():
    from reverse_agent.platform_v1.model_profiles import tier_report

    store = TaskStore(":memory:")
    try:
        for i in range(5):
            rev = _task(store, "strict-rev", "FAILED", "model_review_rejected")
            _select_review(store, rev, difficulty=4)
            store._conn.execute(
                "INSERT INTO task_evidence (id, task_id, category, label, value, status, detail, raw_json_digest) "
                "VALUES (?, ?, 'ReviewAdjudication', 'adj', 'v', 'BOUND', ?, 'tr')",
                (f"tr-{i}", rev.id, json.dumps({"outcome": "true_reject"})),
            )
        store._conn.commit()
        profiles = compute_agent_profiles(store)
        prof = profiles["strict-rev"]
        assert prof["review_reliability"] == {"attempts": 5, "ok": 5, "rate": 1.0}
        assert prof["task_buckets"]["review:4"]["reliability"] == {"attempts": 5, "ok": 5, "rate": 1.0}
        assert prof["review_quality"]["adjudicated"] == 5
        assert prof["review_quality"]["true_reject"] == 5
        assert prof["review_quality"]["accuracy"] == 1.0
        report_after = tier_report(store)["strict-rev"]["review:4"]["after"]
        assert report_after["reliability"] == {"attempts": 5, "ok": 5, "rate": 1.0}
    finally:
        store._conn.close()
