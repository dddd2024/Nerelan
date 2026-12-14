"""Provider-free usage metering for tool-less HTTP model reviews.

Covers the transport usage extractor, end-to-end persistence through
``model_review.execute_review``, and ``usage_ledger`` / ``run_store``
compatibility. No network or model calls: the transport is faked exactly like
``test_model_review_toolless.py``.
"""
from types import SimpleNamespace

import pytest

from test_goal_functional_checks import goal_checks  # noqa: F401  (fixture dependency)
from test_model_review_execution import review_setup  # noqa: F401  (fixture dependency)
from test_model_review_toolless import gateway, gateway_reply, toolless

from reverse_agent.model_access.credential_relay import CredentialRelayManager
from reverse_agent.model_access.store import ModelProfileStore
from reverse_agent.platform_v1 import model_review_transport as transport
from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost
from reverse_agent.platform_v1.run_store import TaskStoreError
from reverse_agent.platform_v1.usage_ledger import binding_token_totals, task_token_records

ACCEPT = '{"verdict":"ACCEPT","findings":[]}'

# The gateway's own full usage block, as an OpenAI-compatible endpoint returns it.
FULL_USAGE = {
    "prompt_tokens": 123,
    "completion_tokens": 45,
    "prompt_tokens_details": {"cached_tokens": 100, "cache_write_tokens": 7},
    "completion_tokens_details": {"reasoning_tokens": 9},
}
UNKNOWN_USAGE = {"input_units": None, "output_units": None, "reasoning_units": None,
                 "cache_read_units": None, "cache_write_units": None}
OPENAI_USAGE = {
    **FULL_USAGE,
    "prompt_tokens_details": {"cached_tokens": 100, "cache_write_tokens": 0},
    "total_tokens": 168,
}
OBSERVED_COUNTERS = (23, 36, 9, 100, 0)
ALL_COUNTER_FIELDS = ("input_units", "output_units", "reasoning_units",
                      "cache_read_units", "cache_write_units")


# --- (1) transport usage extractor -----------------------------------------


def test_extract_usage_full_payload_normalizes_every_counter():
    assert transport._extract_usage({"usage": FULL_USAGE}) == {
        "input_units": 123, "output_units": 45, "reasoning_units": 9,
        "cache_read_units": 100, "cache_write_units": 7}


def test_extract_usage_partial_only_prompt_tokens_keeps_the_rest_unknown():
    assert transport._extract_usage({"usage": {"prompt_tokens": 10}}) == {
        "input_units": 10, "output_units": None, "reasoning_units": None,
        "cache_read_units": None, "cache_write_units": None}


def test_extract_usage_absent_key_is_explicitly_unknown():
    assert transport._extract_usage({}) == UNKNOWN_USAGE
    assert transport._extract_usage({"usage": None}) == UNKNOWN_USAGE


@pytest.mark.parametrize("usage", [[], "bad", 5, True])
def test_extract_usage_non_dict_is_explicitly_unknown(usage):
    assert transport._extract_usage({"usage": usage}) == UNKNOWN_USAGE


@pytest.mark.parametrize("usage", [
    {"prompt_tokens": -1, "completion_tokens": -5},
    {"prompt_tokens": "10", "completion_tokens": "5"},
    {"prompt_tokens": True, "completion_tokens": False},
    {"prompt_tokens": 1.5, "completion_tokens": 3.0},
])
def test_extract_usage_malformed_counters_stay_unknown_never_zero(usage):
    assert transport._extract_usage({"usage": usage}) == UNKNOWN_USAGE


def test_extract_usage_malformed_details_do_not_poison_known_counters():
    usage = {"prompt_tokens": 10, "completion_tokens": 5,
             "prompt_tokens_details": {"cached_tokens": False, "cache_write_tokens": "7"},
             "completion_tokens_details": {"reasoning_tokens": 1.5}}
    assert transport._extract_usage({"usage": usage}) == {
        "input_units": 10, "output_units": 5, "reasoning_units": None,
        "cache_read_units": None, "cache_write_units": None}


def test_gateway_usage_cannot_attest_its_own_accounting_basis(monkeypatch):
    monkeypatch.setattr(transport, "_post", lambda *args: gateway_reply(
        usage=OPENAI_USAGE, verified_openai_chat_usage=True))
    reply = transport.review("prompt", gateway(), None)
    assert reply["usage"] == UNKNOWN_USAGE
    assert reply["response"] == ACCEPT


@pytest.mark.parametrize("changes,code", [
    ({"model": "claude/claude-opus-5-5"}, "review_not_independent"),
    ({"choices": [{"finish_reason": "length",
                   "message": {"role": "assistant", "content": ACCEPT}}]},
     "model_review_invalid_output:finish_reason_length"),
    ({"choices": [{"finish_reason": "stop", "message": {
        "role": "assistant", "content": ACCEPT, "tool_calls": [{"id": "call"}]}}]},
     "model_review_invalid_output:not_plain_assistant_reply"),
    ({"id": ""}, "model_review_invalid_output:request_id_missing"),
])
def test_full_usage_never_relaxes_the_existing_answer_checks(monkeypatch, changes, code):
    monkeypatch.setattr(transport, "_post", lambda *args: gateway_reply(usage=FULL_USAGE, **changes))
    with pytest.raises(TaskStoreError) as error:
        transport.review("prompt", gateway(), None)
    assert str(error.value) == code


# --- end-to-end through model_review.execute_review -------------------------


def run(state):
    return state["service"].execute_durable_single(state["consumer"], workspace_root=str(state["root"]))


def observation(state):
    (row,) = state["store"].list_usage_observations(state["consumer"])
    return row


def test_full_usage_is_persisted_observed_and_ledgered(toolless):
    state = toolless
    state["verified_openai_chat_usage"] = True
    state["payload"]["usage"] = OPENAI_USAGE
    result = run(state)
    assert result.success, result

    row = observation(state)
    assert row.role == "reviewer" and row.status == "OBSERVED"
    assert (row.input_units, row.output_units, row.reasoning_units,
            row.cache_read_units, row.cache_write_units) == OBSERVED_COUNTERS
    # Unknown dollar cost is never treated as free/$0.
    assert row.cost_micro_units is None
    stored_cost = state["store"]._conn.execute(
        "SELECT cost_micro_units FROM task_usage_observations WHERE task_id = ?",
        (state["consumer"],)).fetchone()[0]
    assert stored_cost is None

    # run_store.usage_summary includes the OBSERVED reviewer counters.
    summary = state["store"].usage_summary(state["consumer"])
    assert summary["status"] == "OBSERVED" and summary["cost_coverage"] == "unknown"
    assert (summary["input_units"], summary["output_units"], summary["reasoning_units"],
            summary["cache_read_units"], summary["cache_write_units"]) == OBSERVED_COUNTERS
    assert summary["total_token_units"] == OPENAI_USAGE["total_tokens"]

    # usage_ledger treats the reviewer row like any other OBSERVED row.
    record = next(r for r in task_token_records(state["store"]) if r["task_id"] == state["consumer"])
    assert record["source"] == "usage_observation"
    assert record["tokens"] == {"input": 23, "cache_read": 100, "cache_write": 0,
                                "output": 45, "reasoning": 9}
    totals = binding_token_totals(task_token_records(state["store"]))[record["binding_ref"]]
    assert (totals["input"], totals["output"], totals["reasoning"],
            totals["cache_read"], totals["cache_write"]) == (23, 45, 9, 100, 0)


def test_partial_usage_is_persisted_partial_with_unknowns(toolless):
    state = toolless
    state["verified_openai_chat_usage"] = True
    state["payload"]["usage"] = {
        "prompt_tokens": 11, "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}
    }
    result = run(state)
    assert result.success, result

    row = observation(state)
    assert row.status == "PARTIAL"
    assert row.input_units == 11
    assert (row.output_units, row.reasoning_units, row.cache_read_units,
            row.cache_write_units) == (None, None, 0, 0)
    assert row.cost_micro_units is None


@pytest.mark.parametrize("usage", [
    None,  # absent key
    [],  # non-dict
    "bad",  # non-dict
    {"prompt_tokens": -1, "completion_tokens": True},  # malformed counters
])
def test_absent_or_malformed_usage_completes_as_unknown_and_stays_excluded(toolless, usage):
    state = toolless
    state["verified_openai_chat_usage"] = True
    if usage is not None:
        state["payload"]["usage"] = usage
    result = run(state)
    assert result.success, result

    row = observation(state)
    assert row.status == "UNKNOWN"
    assert tuple(getattr(row, field) for field in ALL_COUNTER_FIELDS) == (None,) * 5
    assert row.cost_micro_units is None

    # run_store totals add nothing for the UNKNOWN reviewer observation.
    summary = state["store"].usage_summary(state["consumer"])
    assert summary["status"] == "USAGE_UNKNOWN"
    assert summary["unknown_observation_count"] == 1
    assert (summary["input_units"], summary["output_units"], summary["reasoning_units"],
            summary["cache_read_units"], summary["cache_write_units"]) == (0,) * 5

    # usage_ledger keeps the UNKNOWN row out of known totals.
    record = next(r for r in task_token_records(state["store"]) if r["task_id"] == state["consumer"])
    assert record["tokens"] is None and record["source"] is None
    totals = binding_token_totals(task_token_records(state["store"]))[record["binding_ref"]]
    assert totals["tasks_with_tokens"] == 0
    assert (totals["input"], totals["output"], totals["reasoning"],
            totals["cache_read"], totals["cache_write"]) == (0,) * 5


def test_unproved_relay_does_not_persist_apparent_usage(toolless):
    state = toolless
    state["payload"].update(usage=OPENAI_USAGE, verified_openai_chat_usage=True)
    assert run(state).success
    row = observation(state)
    assert row.status == "UNKNOWN"
    assert tuple(getattr(row, field) for field in ALL_COUNTER_FIELDS) == (None,) * 5
    assert row.cost_micro_units is None


@pytest.mark.parametrize("details,expected", [
    ({"cached_tokens": 100}, (None, 36, 9, None, None)),
    ({"cached_tokens": 100, "cache_write_tokens": 7}, (None, 36, 9, None, None)),
    ({"cached_tokens": 124, "cache_write_tokens": 0}, (None, 36, 9, None, None)),
    ({"cached_tokens": True, "cache_write_tokens": 0}, (None, 36, 9, None, None)),
])
def test_uncertain_prompt_split_stays_partial_at_the_durable_entry(toolless, details, expected):
    state = toolless
    state["verified_openai_chat_usage"] = True
    state["payload"]["usage"] = {**OPENAI_USAGE, "prompt_tokens_details": details}
    assert run(state).success
    row = observation(state)
    assert row.status == "PARTIAL"
    assert tuple(getattr(row, field) for field in ALL_COUNTER_FIELDS) == expected
    assert row.cost_micro_units is None


@pytest.mark.parametrize("limit,reasoning,expected", [
    (45, 46, (23, None, None, 100, 0)),
    (45, None, (23, None, None, 100, 0)),
    (0, 0, (23, 0, 0, 100, 0)),
])
def test_reasoning_split_requires_proven_subset_at_the_durable_entry(toolless, limit, reasoning, expected):
    state = toolless
    state["verified_openai_chat_usage"] = True
    state["payload"]["usage"] = {**OPENAI_USAGE, "completion_tokens": limit,
        "completion_tokens_details": {"reasoning_tokens": reasoning}}
    assert run(state).success
    row = observation(state)
    assert row.status == ("OBSERVED" if reasoning == 0 else "PARTIAL")
    assert tuple(getattr(row, field) for field in ALL_COUNTER_FIELDS) == expected
    assert row.cost_micro_units is None


@pytest.mark.parametrize("provider,upstream,protocol,base_url,verified", [
    ("openai", "openai", "openai", "https://api.openai.com/v1", True),
    ("openai", "openai", "openai", "https://api.openai.com.example.invalid/v1", False),
    ("openai", "openai", "openai", "http://api.openai.com/v1", False),
    ("openai", "openai", "openai", "https://api.openai.com/v1/proxy", False),
    ("openai-compatible", "openai-compatible", "openai", "https://api.openai.com/v1", False),
])
def test_review_transport_uses_lease_bound_store_not_reply_assertion(
        monkeypatch, provider, upstream, protocol, base_url, verified):
    store = ModelProfileStore()
    store.upsert_connection({
        "connection_id": "usage-connection", "name": "Offline usage test",
        "provider": provider, "upstream_provider_id": upstream,
        "protocol_family": protocol, "executor_provider_id": provider,
        "base_url": base_url, "auth_method": "api_key", "api_key": "synthetic-test-key",
    })
    store.upsert_binding({
        "binding_id": "usage-binding", "name": "Offline usage test",
        "connection_id": "usage-connection", "executor_id": "opencode", "model_id": "fixture",
    })
    manager = CredentialRelayManager()
    relay = "http://127.0.0.1:1234"
    host = SimpleNamespace(_store=store, _relay_manager=manager, relay_url=relay)
    lease_provider = CombinedTrustedHost._lease_provider_factory(host)
    resolution = gateway(
        binding_ref="usage-binding", connection_id="usage-connection", relay_required=True,
        provider_id=provider, model_id=provider + "/fixture", auth_method="api_key", base_url=base_url,
    )

    def post(url, body, headers):
        assert url == relay and body["model"] == "fixture"
        assert body["stream"] is False and "tools" not in body
        assert manager.has_active_lease(headers["Authorization"].removeprefix("Bearer "))
        return gateway_reply(model="fixture", usage=OPENAI_USAGE, verified_openai_chat_usage=True)

    monkeypatch.setattr(transport, "_post", post)
    reply = transport.review("prompt", resolution, lease_provider)
    assert reply["response"] == ACCEPT
    expected = dict(zip(ALL_COUNTER_FIELDS, OBSERVED_COUNTERS, strict=True)) if verified else UNKNOWN_USAGE
    assert reply["usage"] == expected
    assert manager.lease_count() == 0  # replaced transport still releases the real lease
    with pytest.raises(RuntimeError, match="base_url_drift_before_lease"):
        lease_provider(SimpleNamespace(**{**vars(resolution), "base_url": "https://mismatch.invalid/v1"}))
    assert manager.lease_count() == 0
