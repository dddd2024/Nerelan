"""Provider-free relay review tests with real retained artifacts and durable state."""
import hashlib
import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from test_goal_functional_checks import goal_checks
from test_model_review_execution import review_setup, evidence, ACCEPT, REJECT
from test_functional_execution import durable, LocalBinding
from reverse_agent.platform_v1 import model_review, model_review_transport as transport
from reverse_agent.platform_v1.benchmark_arm import CONTROL_FILE_ENV, SETUP_DIGEST_ENV, arm_before_dispatch
from reverse_agent.platform_v1.run_store import TaskStoreError


@pytest.fixture
def toolless(review_setup, monkeypatch):
    store, router, producer, consumer, created, options, root = review_setup
    store._conn.execute("UPDATE tasks SET executor_kind = 'opencode' WHERE id = ?", (consumer,))
    original = LocalBinding.resolve
    def resolve(self, ref, *, task_executor):
        return replace(original(self, ref, task_executor=task_executor), auth_method="api_key",
                       relay_required=True)
    monkeypatch.setattr(LocalBinding, "resolve", resolve)
    state = {"calls": [], "released": [], "deadlines": [], "payload": {
        "id": "review-request", "model": "test", "choices": [{"finish_reason": "stop",
        "message": {"role": "assistant", "content": ACCEPT}}]}}
    def lease(resolution):
        return SimpleNamespace(model_id="reverse-agent-relay/test", lease_id="fake-lease",
            relay_url="http://127.0.0.1:1234",
            bind_execution_deadline=state["deadlines"].append,
            verified_openai_chat_usage=state.get("verified_openai_chat_usage", False),
            release=lambda: state["released"].append(True))
    def chat(handle, body):
        state["calls"].append(body)
        return state["payload"]
    monkeypatch.setattr(transport, "chat", chat)
    def forbidden(**kwargs):
        pytest.fail("ordinary executor constructed")
    router.replace("opencode", forbidden)
    service = durable(store, router)
    service.lease_provider = lease
    state.update(service=service, consumer=consumer, root=root, store=store, producer=producer)
    return state


def run(state):
    return state["service"].execute_durable_single(state["consumer"], workspace_root=str(state["root"]))


def test_toolless_accept_and_replay(toolless):
    s = toolless
    result = run(s)
    assert result.success, result
    assert len(s["calls"]) == 1 and s["released"] == [True]
    assert s["deadlines"] == [transport.TIMEOUT_SECONDS]
    body = s["calls"][0]
    assert set(body) == {"model", "messages", "stream", "max_tokens"}
    assert body["messages"][0]["role"] == "user"
    prompt = body["messages"][0]["content"]
    request = json.loads(prompt.split("\n", 1)[1])
    assert "-value = 1" in request["diff"] and "+value = 2" in request["diff"]
    assert request["response_contract"] == model_review.response_schema()
    assert request["acceptance_criteria"] and request["producer_functional_results"]
    assert str(s["root"]) not in prompt
    assert s["service"].resume_single(s["consumer"]).success
    assert len(s["calls"]) == 1


@pytest.mark.parametrize("case,reason", [
    ("malformed", "model_review_invalid_output"), ("duplicate", "model_review_invalid_output"),
    ("reject", "model_review_rejected"), ("tools", "model_review_invalid_output"),
    ("unexpected", "review_not_independent"), ("missing", "review_not_independent"),
    ("timeout", "model_review_abandoned_no_reply")])
def test_failed_response_cleans_lease(toolless, monkeypatch, case, reason):
    s = toolless
    message = s["payload"]["choices"][0]["message"]
    if case == "malformed": message["content"] = "not json"
    if case == "duplicate": message["content"] = '{"verdict":"ACCEPT","verdict":"ACCEPT","findings":[]}'
    if case == "reject": message["content"] = REJECT
    if case == "tools": message["tool_calls"] = [{"id": "call"}]
    if case == "unexpected": s["payload"]["model"] = "other"
    if case == "missing": del s["payload"]["model"]
    if case == "timeout":
        def fail(*args): raise TimeoutError()
        monkeypatch.setattr(transport, "chat", fail)
    result = run(s)
    assert not result.success and result.failure_classification == reason, result
    assert s["released"] == [True]


@pytest.mark.parametrize("diff", ["x" * 17, "\u00e9" * 9])
def test_oversize_fails_before_dispatch(toolless, monkeypatch, diff):
    monkeypatch.setattr(model_review, "MAX_DIFF_BYTES", 16)
    original = model_review.subprocess.run
    def command(argv, **kwargs):
        if "--no-textconv" in argv:
            return SimpleNamespace(returncode=0, stdout=diff.encode("utf-8"))
        return original(argv, **kwargs)
    monkeypatch.setattr(model_review.subprocess, "run", command)
    result = run(toolless)
    assert result.failure_classification == "review_diff_too_large", result
    assert not toolless["calls"] and not toolless["released"]


@pytest.mark.parametrize("changes", [{"auth_method": "none"}, {"native_endpoint": "/responses"},
    {"executor_id": "claude_code"}, {"relay_required": False}])
def test_unsupported_connection(changes):
    resolution = SimpleNamespace(executor_id="opencode", auth_method="api_key",
        native_endpoint="/chat/completions", relay_required=True)
    for key, value in changes.items(): setattr(resolution, key, value)
    with pytest.raises(TaskStoreError, match="model_review_connection_unsupported"):
        transport.review("prompt", resolution, lambda r: pytest.fail("lease acquired"))


def gateway(**changes):
    values = dict(executor_id="opencode", auth_method="none", relay_required=False,
                  native_endpoint="/chat/completions", base_url="http://127.0.0.1:3425/v1",
                  provider_id="magpie", model_id="magpie/claude/claude-sonnet-5-5")
    values.update(changes)
    return SimpleNamespace(**values)


def test_a_keyless_loopback_gateway_is_a_review_transport_without_a_lease():
    transport.validate_connection(gateway(), None)
    assert transport.keyless_gateway(gateway(base_url="http://localhost:3425/v1"))
    assert transport.keyless_gateway(gateway(base_url="http://[::1]:3425/v1"))


@pytest.mark.parametrize("changes", [
    {"base_url": "https://127.0.0.1:3425/v1"}, {"base_url": "http://example.com:3425/v1"},
    {"base_url": "http://127.0.0.1.example.com:80/v1"}, {"base_url": "http://user:pw@127.0.0.1:3425/v1"},
    {"base_url": "http://127.0.0.1/v1"}, {"base_url": "http://127.0.0.1:3425/v1?x=1"},
    {"base_url": "http://127.0.0.1:99999/v1"}, {"base_url": ""}, {"base_url": None},
    {"relay_required": True}, {"native_endpoint": "/responses"}, {"executor_id": "claude_code"},
    {"auth_method": "external_cli_session"}])
def test_other_keyless_or_remote_connections_stay_unsupported(changes):
    resolution = gateway(**changes)
    assert not transport.keyless_gateway(resolution)
    with pytest.raises(TaskStoreError, match="model_review_connection_unsupported"):
        transport.review("prompt", resolution, None)


def gateway_reply(**changes):
    payload = {"id": "request-1", "model": "claude/claude-sonnet-5-5", "choices": [{
        "finish_reason": "stop", "message": {"role": "assistant", "content": ACCEPT}}]}
    payload.update(changes)
    return payload


def _pin_review_setup(tmp_path, monkeypatch, **setup):
    data = json.dumps(setup).encode()
    (tmp_path / "setup.json").write_bytes(data)
    monkeypatch.setenv(SETUP_DIGEST_ENV, hashlib.sha256(data).hexdigest())


def test_benchmark_refuses_unarmed_and_expired_reviews_before_request(tmp_path, monkeypatch):
    monkeypatch.setenv(CONTROL_FILE_ENV, str(tmp_path))
    monkeypatch.setattr(transport, "urlopen_direct", lambda *args, **kw: pytest.fail("review request was sent"))
    with pytest.raises(TaskStoreError, match="benchmark_arm_deadline_expired"):
        transport.review("prompt", gateway(), None)
    now = time.monotonic()
    _pin_review_setup(tmp_path, monkeypatch, created_at=now - 20, setup_expires_at=now + 1, arm_seconds=9)
    monkeypatch.setattr("reverse_agent.platform_v1.benchmark_arm._worker_deadline", None)
    deadline = arm_before_dispatch()
    monkeypatch.setattr(time, "monotonic", lambda: deadline.expires_at)
    with pytest.raises(TaskStoreError, match="benchmark_arm_deadline_expired"):
        transport.review("prompt", gateway(), None)


@pytest.mark.parametrize("marker_problem", ["missing_setup", "duration_mismatch", "oversized"])
def test_benchmark_refuses_marker_outside_the_configured_setup(tmp_path, monkeypatch, marker_problem):
    monkeypatch.setenv(CONTROL_FILE_ENV, str(tmp_path))
    monkeypatch.setattr(transport, "urlopen_direct", lambda *args, **kw: pytest.fail("review request was sent"))
    now = time.monotonic()
    arm_seconds = 1 if marker_problem == "duration_mismatch" else 60
    _pin_review_setup(tmp_path, monkeypatch, created_at=now - 2, setup_expires_at=now + 4, arm_seconds=arm_seconds)
    monkeypatch.setattr("reverse_agent.platform_v1.benchmark_arm._worker_deadline", None)
    now = arm_before_dispatch().first_dispatch
    if marker_problem == "missing_setup":
        (tmp_path / "setup.json").unlink()
    marker = json.dumps({"first_dispatch": now, "expires_at": now + 60})
    (tmp_path / "first_dispatch.json").write_text(
        marker + (" " * 4096 if marker_problem == "oversized" else ""), encoding="utf-8",
    )
    with pytest.raises(TaskStoreError, match="benchmark_arm_deadline_expired"):
        transport.review("prompt", gateway(), None)


@pytest.mark.parametrize("missing", [CONTROL_FILE_ENV, SETUP_DIGEST_ENV])
def test_benchmark_review_requires_complete_inherited_authority(tmp_path, monkeypatch, missing):
    now = time.monotonic()
    monkeypatch.setenv(CONTROL_FILE_ENV, str(tmp_path))
    _pin_review_setup(tmp_path, monkeypatch, created_at=now - 1, setup_expires_at=now + 1, arm_seconds=10)
    (tmp_path / "first_dispatch.json").write_text(json.dumps({
        "first_dispatch": now, "expires_at": now + 10,
    }), encoding="utf-8")
    monkeypatch.delenv(missing)
    monkeypatch.setattr(transport, "urlopen_direct", lambda *args, **kwargs: pytest.fail("review request was sent"))
    with pytest.raises(TaskStoreError, match="benchmark_arm_deadline_expired"):
        transport.review("prompt", gateway(), None)


def test_benchmark_review_uses_the_same_remaining_time_for_relay_and_request(tmp_path, monkeypatch):
    monkeypatch.setenv(CONTROL_FILE_ENV, str(tmp_path))
    now = time.monotonic()
    _pin_review_setup(tmp_path, monkeypatch, created_at=now - 1, setup_expires_at=now + 5, arm_seconds=10)
    monkeypatch.setattr("reverse_agent.platform_v1.benchmark_arm._worker_deadline", None)
    arm_before_dispatch()
    seen = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, limit):
            return json.dumps(gateway_reply()).encode()

    def connect(request, *, timeout):
        seen.append(timeout)
        return Response()

    lease = SimpleNamespace(
        model_id="reverse-agent-relay/claude/claude-sonnet-5-5", lease_id="fixture",
        relay_url="http://127.0.0.1:1234/v1", bind_execution_deadline=seen.append,
        release=lambda: seen.append("released"),
    )
    monkeypatch.setattr(transport, "urlopen_direct", connect)
    result = transport.review("prompt", gateway(auth_method="api_key", relay_required=True), lambda r: lease)
    assert result["request_id"] == "request-1"
    assert 0 < seen[1] <= seen[0] <= 10
    assert seen[2] == "released"


def test_gateway_review_sends_the_gateways_own_model_id_and_no_credential(monkeypatch):
    seen = {}
    def post(base_url, body, headers):
        seen.update(base_url=base_url, body=body, headers=headers)
        return gateway_reply()
    monkeypatch.setattr(transport, "_post", post)
    reply = transport.review("prompt", gateway(), lambda r: pytest.fail("lease acquired"))
    assert seen["base_url"] == "http://127.0.0.1:3425/v1" and seen["headers"] == {}
    assert seen["body"] == {"model": "claude/claude-sonnet-5-5", "stream": False, "max_tokens": 8192,
                            "messages": [{"role": "user", "content": "prompt"}]}
    assert reply["actual_models"] == ["magpie/claude/claude-sonnet-5-5"] and reply["request_id"] == "request-1"


@pytest.mark.parametrize("changes,reason", [
    ({"model": "claude/claude-opus-5-5"}, "review_not_independent"),
    ({"model": ""}, "review_not_independent"),
    ({"id": ""}, "model_review_invalid_output"),
    ({"choices": []}, "model_review_invalid_output")])
def test_gateway_answers_are_checked_like_relay_answers(monkeypatch, changes, reason):
    monkeypatch.setattr(transport, "_post", lambda *args: gateway_reply(**changes))
    with pytest.raises(TaskStoreError, match=reason):
        transport.review("prompt", gateway(), None)


def test_a_gateway_review_runs_end_to_end_without_a_lease(toolless, monkeypatch):
    s = toolless
    from test_functional_execution import LocalBinding
    relay = LocalBinding.resolve
    def resolve(self, ref, *, task_executor):
        return replace(relay(self, ref, task_executor=task_executor), auth_method="none",
                       relay_required=False, base_url="http://127.0.0.1:3425/v1")
    monkeypatch.setattr(LocalBinding, "resolve", resolve)
    bodies = []
    def post(base_url, body, headers):
        bodies.append((base_url, headers, body["model"]))
        return {**s["payload"], "model": "test"}
    monkeypatch.setattr(transport, "_post", post)
    s["service"].lease_provider = lambda r: pytest.fail("lease acquired")
    result = run(s)
    assert result.success, result
    assert bodies == [("http://127.0.0.1:3425/v1", {}, "test")] and not s["calls"] and not s["released"]


def test_multibyte_exact_boundary(monkeypatch):
    monkeypatch.setattr(model_review, "MAX_DIFF_BYTES", 4)
    monkeypatch.setattr(model_review.subprocess, "run", lambda *a, **k:
        SimpleNamespace(returncode=0, stdout="\u00e9\u00e9".encode("utf-8")))
    assert model_review.exact_diff(None, "base", "head") == "\u00e9\u00e9"


def test_codex_author_independent_non_codex_review(toolless):
    s = toolless
    s["store"]._conn.execute("UPDATE tasks SET executor_kind = 'codex' WHERE id = ?", (s["producer"],))
    s["store"].add_event(s["producer"], event_type="EXECUTOR_COMPLETED", title="Codex author fixture",
        metadata={"models": ["local/author"]})
    result = run(s)
    assert result.success, result
    record = json.loads(evidence(s["store"], s["consumer"])[0]["detail"])
    assert record["authors"] == ["author"]
    assert record["actual_models"] == ["local/test"]


def test_chat_request_is_bounded_and_has_no_tools(monkeypatch):
    observed = {}
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, limit):
            observed["limit"] = limit
            return b'{"id":"request"}'
    def open_request(request, *, timeout):
        observed.update(url=request.full_url, body=json.loads(request.data), timeout=timeout)
        return Response()
    monkeypatch.setattr(transport, "urlopen_direct", open_request)
    lease = SimpleNamespace(relay_url="http://127.0.0.1:1234", lease_id="fake")
    body = {"model": "test", "messages": [{"role": "user", "content": "assembled prompt"}],
            "stream": False, "max_tokens": 8192}
    assert transport.chat(lease, body) == {"id": "request"}
    assert observed == {"url": "http://127.0.0.1:1234/chat/completions", "body": body,
        "timeout": transport.TIMEOUT_SECONDS, "limit": transport.MAX_RESPONSE_BYTES + 1}


def test_deadline_failure_releases_lease(monkeypatch):
    released = []
    def deadline(seconds): raise RuntimeError("deadline failed")
    lease = SimpleNamespace(bind_execution_deadline=deadline, release=lambda: released.append(True))
    resolution = SimpleNamespace(executor_id="opencode", auth_method="api_key",
        relay_required=True, native_endpoint="/chat/completions")
    with pytest.raises(TaskStoreError, match="transport_error"):
        transport.review("prompt", resolution, lambda r: lease)
    assert released == [True]


def test_replay_after_persisted_evidence_has_no_second_call(toolless, monkeypatch):
    import time
    from reverse_agent.platform_v1 import durable_execution
    s = toolless
    original = durable_execution._check_crash_seam
    def crash(checkpoint):
        if checkpoint == "MODEL_REVIEW_AFTER_EVIDENCE":
            raise durable_execution._CrashSimulated(checkpoint)
        return original(checkpoint)
    monkeypatch.setattr(durable_execution, "_check_crash_seam", crash)
    with pytest.raises(durable_execution._CrashSimulated):
        run(s)
    monkeypatch.setattr(durable_execution, "_check_crash_seam", original)
    now = int(time.time() * 1000)
    s["store"]._conn.execute("UPDATE durable_runs SET lease_expiry_ms = ? WHERE task_id = ?",
                           (now - 10000, s["consumer"]))
    s["service"].reconcile_expired_runs(now_ms=now, max_age_ms=1000)
    result = s["service"].resume_single(s["consumer"], lease_owner="relay-restart")
    assert result.success, result
    assert len(s["calls"]) == 1 and s["released"] == [True]


def test_gateway_chat_uses_the_proxy_free_opener(monkeypatch):
    used = []
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, limit): return b'{"id":"request"}'
    def direct(request, *, timeout):
        used.append((request.full_url, request.get_header("Authorization")))
        return Response()
    assert not hasattr(transport, "urlopen"), "only the proxy-free opener may be used"
    monkeypatch.setattr(transport, "urlopen_direct", direct)
    assert transport.gateway_chat("http://127.0.0.1:3425/v1", {"model": "m"}) == {"id": "request"}
    assert used == [("http://127.0.0.1:3425/v1/chat/completions", None)]


# Magpie routing groups (Owner decision 2026-11-17): the gateway may echo the group id
# (seen live: model = "group/nerelan-failover-probe") or the member model that served.
GROUPS = {"group/nerelan-glm-5-3": {"identity": "glm-5.3"}, "group/other-glm": {"identity": "glm-5.3"}}


def group_review(monkeypatch, echo, groups):
    sent = []
    def post(base_url, body, headers):
        sent.append(body["model"])
        return gateway_reply(model=echo)
    monkeypatch.setattr(transport, "_post", post)
    reply = transport.review("prompt", gateway(model_id="magpie/group/nerelan-glm-5-3"), None, groups=groups)
    assert sent == ["group/nerelan-glm-5-3"]
    return reply


@pytest.mark.parametrize("groups", [GROUPS, None])
def test_a_group_echo_passes_and_is_recorded_as_the_group(monkeypatch, groups):
    reply = group_review(monkeypatch, "group/nerelan-glm-5-3", groups)
    assert reply["actual_models"] == ["magpie/group/nerelan-glm-5-3"]
    model_review.require_independent(reply["actual_models"], "magpie/group/nerelan-glm-5-3", ("kimi-k3",), GROUPS)
    with pytest.raises(TaskStoreError, match="review_not_independent"):
        model_review.require_independent(reply["actual_models"], "magpie/group/nerelan-glm-5-3", ("glm-5-3",), GROUPS)
    with pytest.raises(TaskStoreError, match="review_not_independent"):  # undeclared: never independent
        model_review.require_independent(reply["actual_models"], "magpie/group/nerelan-glm-5-3", ("kimi-k3",))


@pytest.mark.parametrize("echo", ["trae-cn/glm-5.3", "glm-5-3", "zai/GLM-5.3"])
def test_a_member_echo_of_the_declared_identity_passes(monkeypatch, echo):
    reply = group_review(monkeypatch, echo, GROUPS)
    assert reply["actual_models"] == ["magpie/" + echo]  # the evidence names the member that served
    model_review.require_independent(reply["actual_models"], "magpie/group/nerelan-glm-5-3", ("kimi-k3",), GROUPS)
    with pytest.raises(TaskStoreError, match="review_not_independent"):
        model_review.require_independent(reply["actual_models"], "magpie/group/nerelan-glm-5-3", ("glm-5-3",), GROUPS)


@pytest.mark.parametrize("echo,groups", [
    ("trae-cn/kimi-k3", GROUPS),                # a different identity
    ("glm-5.2", GROUPS),                        # a different version
    ("group/other-glm", GROUPS),                # another group, even with the same identity
    ("trae-cn/glm-5.3", None),                  # the group is undeclared
    ("trae-cn/glm-5.3", {"group/nerelan-glm-5-3": {"identity": "kimi-k3"}})])
def test_a_group_echo_of_anything_else_is_rejected(monkeypatch, echo, groups):
    with pytest.raises(TaskStoreError, match="review_not_independent"):
        group_review(monkeypatch, echo, groups)


def test_a_single_binding_never_accepts_a_member_style_echo(monkeypatch):
    monkeypatch.setattr(transport, "_post", lambda *args: gateway_reply(model="trae-cn/glm-5.3"))
    with pytest.raises(TaskStoreError, match="review_not_independent"):
        transport.review("prompt", gateway(model_id="magpie/zai/glm-5.3"), None, groups=GROUPS)


@pytest.mark.parametrize("code, expected", [(400, "MODEL_UNAVAILABLE:review_http_400"), (404, "MODEL_UNAVAILABLE:review_http_404"),
                                            (408, "transport_error"), (429, "api_error_429"), (503, "transport_error")])
def test_a_refused_review_call_names_the_binding_not_the_network(monkeypatch, code, expected):
    from urllib.error import HTTPError
    def refuse(*args, **kwargs):
        raise HTTPError("http://127.0.0.1:1/v1/chat/completions", code, "no", {}, None)
    monkeypatch.setattr(transport, "gateway_chat", refuse)
    monkeypatch.setattr(transport, "keyless_gateway", lambda resolution: True)
    resolution = SimpleNamespace(provider_id="openai-compatible", model_id="openai-compatible/raccoon/sn-kimi-k3",
                                 base_url="http://127.0.0.1:1/v1")
    with pytest.raises(TaskStoreError) as caught:
        transport.review("prompt", resolution, None)
    assert str(caught.value) == expected


def test_a_refused_review_settles_its_call_and_is_not_a_model_failure(toolless, monkeypatch):
    from reverse_agent.platform_v1.model_profiles import neutral_failure
    s = toolless
    def refuse(*args, **kwargs):
        raise TaskStoreError("MODEL_UNAVAILABLE:review_http_400")
    monkeypatch.setattr(transport, "review", refuse)
    result = s["service"].execute_durable_single(task_id=s["consumer"], workspace_root=s["root"])
    assert not result.success
    task = s["store"].get_task(s["consumer"])
    assert task.status == "FAILED" and task.failure_classification.split(":")[0] == "MODEL_UNAVAILABLE"
    assert "review_http_400" in f"{task.failure_classification} {task.failure_detail}"
    assert neutral_failure(task.failure_classification, task.failure_detail) == "review_refused_by_upstream"
    rows = s["store"]._conn.execute("SELECT state, result_state FROM durable_external_operations WHERE task_id = ?",
                                    (task.id,)).fetchall()
    assert [tuple(row) for row in rows] == [("RECONCILED", "failure")]


def test_a_terminal_http_429_settles_the_call_once_and_keeps_typed_quota_evidence(toolless, monkeypatch):
    from urllib.error import HTTPError
    from reverse_agent.platform_v1.model_profiles import compute_agent_profiles, neutral_failure
    from reverse_agent.platform_v1.quota_guard import account_refusal_hold, is_route_fault
    s = toolless
    def refuse(*args, **kwargs):
        raise HTTPError("http://127.0.0.1:1/v1/chat/completions", 429, "no", {}, None)
    monkeypatch.setattr(transport, "chat", refuse)
    result = s["service"].execute_durable_single(task_id=s["consumer"], workspace_root=s["root"])
    assert not result.success
    task = s["store"].get_task(s["consumer"])
    assert task.status == "FAILED"
    assert task.failure_classification == "api_error_429"
    # No provider body, URL or headers reach the persisted detail.
    assert "127.0.0.1" not in task.failure_detail and "no" != task.failure_detail
    # Uses the existing quota taxonomy directly: neutral capability, upstream attribution,
    # non-degraded review reliability, quota hold, and liveness route fault.
    assert neutral_failure(task.failure_classification, task.failure_detail) == "quota_or_rate_limit"
    assert account_refusal_hold(task.failure_classification) is not None
    assert is_route_fault(task.failure_classification) is True
    s["store"].add_event(s["consumer"], event_type="MODEL_SELECTED", title="Selected",
                         metadata={"kind": "review", "difficulty": 3})
    profiles = compute_agent_profiles(s["store"])[task.binding_ref]
    assert profiles["rate_limited"] == 1
    assert profiles["failure_attribution"] == {"capability": 0, "upstream": 1, "executor": 0}
    assert profiles.get("execution_reliability", {}).get("review", {}).get("non_completions", 0) == 0
    # The RPC settled as a failure exactly once; a replay is a fresh review attempt.
    rows = s["store"]._conn.execute("SELECT state, result_state FROM durable_external_operations WHERE task_id = ?",
                                    (task.id,)).fetchall()
    assert [tuple(row) for row in rows] == [("RECONCILED", "failure")]
    assert s["released"] == [True]


def test_post_reply_rate_limit_error_still_triggers_completion_unknown(toolless, monkeypatch):
    s = toolless
    calls = []
    def fake_review(*args, **kwargs):
        calls.append(1)
        return {"actual_models": ["other"], "request_id": "req-after-reply", "response": ACCEPT}
    monkeypatch.setattr(transport, "review", fake_review)
    def fail_append(*args, **kwargs):
        raise TaskStoreError("api_error_429")
    monkeypatch.setattr(s["store"], "append_usage_observation", fail_append)
    result = s["service"].execute_durable_single(task_id=s["consumer"], workspace_root=s["root"])
    assert not result.success
    assert result.failure_classification == "model_review_completion_unknown"
    task = s["store"].get_task(s["consumer"])
    assert task.status == "BLOCKED"
    assert task.failure_classification == "blocked"
    assert task.failure_detail.startswith("model_review_completion_unknown:")
    rows = s["store"]._conn.execute("SELECT state FROM durable_external_operations WHERE task_id = ?",
                                    (task.id,)).fetchall()
    assert [tuple(row) for row in rows] == [("PENDING",)]
    # Re-running the unsettled task refuses without invoking transport.review a second time.
    with pytest.raises(TaskStoreError, match="durable_claim_task_not_active"):
        s["service"].execute_durable_single(task_id=s["consumer"], workspace_root=s["root"])
    assert len(calls) == 1


@pytest.mark.parametrize("classification", ["api_error_429", "codex_usage_limit", "claude_code_usage_limit"])
def test_rate_limited_review_respects_backoff_reset_and_standin(tmp_path, classification):
    from datetime import datetime, timedelta, timezone
    from reverse_agent.platform_v1 import artifact_handoff as artifacts
    from reverse_agent.platform_v1.autonomy import AutonomyService
    from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.goal_service import GoalService
    from reverse_agent.platform_v1.model_profiles import compute_agent_profiles, neutral_failure
    from reverse_agent.platform_v1.quota_guard import account_refusal_hold, is_route_fault
    from reverse_agent.platform_v1.run_store import TaskStore

    assert neutral_failure(classification, classification) == "quota_or_rate_limit"
    assert account_refusal_hold(classification) is not None
    if classification == "api_error_429":
        assert is_route_fault(classification) is True

    store = TaskStore(str(tmp_path / "escalate.sqlite3"))
    try:
        control = PlatformControlStore(store)
        autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
        now = datetime.now(timezone.utc)
        window = autonomy.activate({
            "policy_id": "review-rate-limit-policy", "policy_revision": 1, "owner_identity": "owner",
            "starts_at": (now - timedelta(seconds=5)).isoformat(),
            "expires_at": (now + timedelta(hours=1)).isoformat(),
            "repositories": ["o/r"], "capabilities": ["execute_task", "validate_task"],
            "max_concurrent_tasks": 2, "max_tasks": 10, "max_retries": 0,
            "confirmation": "ACTIVATE",
        })
        control._conn.execute(
            "UPDATE platform_autonomous_windows SET confirmation_mode='OWNER_WINDOW', expires_at='' WHERE id=?",
            (window.id,),
        )
        reset_gate = {"released": False}
        goals = GoalService(
            store=store, control_store=control,
            roster_resolver=lambda role: ("opencode", "standin-reviewer"),
            quota_reset_released=lambda binding, failed_at, reset_at: reset_gate["released"],
        )
        goal = goals.create({"objective": "Review rate limit", "idempotency_key": "rl-rev-goal",
                             "repository": "o/r", "executor_kind": "opencode",
                             "orchestration_mode": "agent_team"})
        control.save_goal_plan(goal.id, expected_revision=1, spec_markdown="Spec", plan_markdown="Plan",
                               acceptance_criteria=["ok"], tasks=[
                                   {"id": "impl", "kind": "code", "title": "Implement", "instruction": "Edit code",
                                    "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".",
                                                           "targets": ["test_app.py"]}]},
                                   {"id": "rev", "kind": "review", "agent_role": "reviewer",
                                    "title": "Review", "instruction": "Review diff",
                                    "dependencies": ["impl"], "artifact_input": {"plan_task_id": "impl"}},
                               ])
        goals.approve(goal.id, expected_revision=1)
        control._conn.execute("UPDATE platform_goals SET status='RUNNING', window_id=? WHERE id=?",
                              (window.id, goal.id))
        impl = store.create_task(title="impl", repository="o/r", executor_kind="codex", binding_ref="b-impl")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
            store.transition_to(impl.id, st)
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="impl", task_id=impl.id, dependencies=(), seq=0)

        # Past MAX_TRANSIENT_RETRIES (2) free host retries so continuous backoff applies.
        rev_0 = store.create_task(title="rev0", repository="o/r", executor_kind="opencode", binding_ref="b-rev-0")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "FAILED"):
            store.transition_to(rev_0.id, st)
        rev_prev = store.create_task(title="rev1", repository="o/r", executor_kind="opencode", binding_ref="b-rev-1")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "FAILED"):
            store.transition_to(rev_prev.id, st)
        rev_curr = store.create_task(title="rev2", repository="o/r", executor_kind="opencode", binding_ref="b-rev-2")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "FAILED"):
            store.transition_to(rev_curr.id, st)
        store._conn.execute(
            "UPDATE tasks SET failure_classification=?, failure_detail=? WHERE id IN (?, ?, ?)",
            (classification, classification, rev_0.id, rev_prev.id, rev_curr.id),
        )
        store.add_event(rev_curr.id, event_type="MODEL_SELECTED", title="Selected",
                        metadata={"kind": "review", "difficulty": 3})
        profiles = compute_agent_profiles(store)[rev_curr.binding_ref]
        assert profiles["rate_limited"] >= 1
        assert profiles["failure_attribution"]["upstream"] >= 1
        assert profiles["failure_attribution"]["executor"] == 0
        assert profiles.get("execution_reliability", {}).get("review", {}).get("non_completions", 0) == 0
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="rev", task_id=rev_curr.id,
                               dependencies=("impl",), seq=1)
        g_approved = control.get_goal(goal.id)
        store._bind_artifact_evidence(rev_curr.id, category=artifacts.CONTRACT_CATEGORY,
                                      label="approved_goal_artifact", document={
                                          "version": 2,
                                          "task_id": rev_curr.id,
                                          "repository": "o/r",
                                          "goal_id": goal.id,
                                          "goal_revision": 1,
                                          "goal_artifact_digest": g_approved.artifact_digest,
                                          "plan_task_id": "rev",
                                          "base_commit": "a" * 40,
                                          "artifact_input": {"plan_task_id": "impl"},
                                          "export_required": False,
                                          "capability": "validate_task",
                                          "kind": "review",
                                          "agent_role": "reviewer",
                                          "validation_mode": "model_review",
                                      })
        for step, (src_id, dst_id) in enumerate(((rev_0.id, rev_prev.id), (rev_prev.id, rev_curr.id)), start=1):
            store._conn.execute(
                "INSERT INTO platform_task_escalations (goal_id, goal_revision, plan_task_id, step, from_task_id, to_task_id, from_role, to_role, reason, created_at) "
                "VALUES (?, 1, 'rev', ?, ?, ?, 'reviewer', 'reviewer', 'host_retry:quota_or_rate_limit', ?)",
                (goal.id, step, src_id, dst_id, now.isoformat()),
            )
        store._conn.commit()

        # Before reset and inside backoff: held (no duplicate replacement).
        assert list(goals.escalate_failed_tasks(goal.id)) == []
        # After quota reset clears backoff: stand-in route is scheduled immediately.
        reset_gate["released"] = True
        created = goals.escalate_failed_tasks(goal.id)
        assert len(created) == 1
        assert store.get_task(created[0]["to_task_id"]).binding_ref == "standin-reviewer"
    finally:
        store._conn.close()


@pytest.mark.parametrize("changes,detail", [
    ({"id": ""}, "request_id_missing"),
    ({"choices": []}, "choice_count"),
    ({"choices": [{"finish_reason": "length", "message": {"role": "assistant", "content": ACCEPT}}]},
     "finish_reason_length"),
    ({"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "```json\n" + ACCEPT + "\n```\nThat is my verdict."}}]},
     "fenced_json"),
    ({"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "Looks good to me."}}]},
     "not_json"),
    ({"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": '{"verdict":"ACCEPT"}'}}]},
     "schema_mismatch"),
])
def test_an_invalid_review_answer_names_why(monkeypatch, changes, detail):
    # #1597 live 2026-11-28: three reviews in three minutes failed as model_review_invalid_output
    # with nothing recorded about why. The class stays the same; the detail names the cause.
    monkeypatch.setattr(transport, "_post", lambda *args: gateway_reply(**changes))
    with pytest.raises(TaskStoreError) as error:
        transport.review("prompt", gateway(), None)
    assert str(error.value) == "model_review_invalid_output:" + detail



def test_an_unknown_finish_reason_never_reaches_the_detail(monkeypatch):
    # Review of #1816: provider values are allowlisted, never copied into persisted details.
    reply = gateway_reply(choices=[{"finish_reason": "SYNTHETIC_SECRET_ABC123",
                                    "message": {"role": "assistant", "content": ACCEPT}}])
    monkeypatch.setattr(transport, "_post", lambda *args: reply)
    with pytest.raises(TaskStoreError) as error:
        transport.review("prompt", gateway(), None)
    assert str(error.value) == "model_review_invalid_output:finish_reason_other"


def test_an_unencodable_review_answer_keeps_its_class():
    from reverse_agent.platform_v1.model_review import parse_response
    with pytest.raises(TaskStoreError) as error:
        parse_response("\ud800")
    assert str(error.value) == "model_review_invalid_output:response_not_utf8"


def _codex_author(s, *, source_kind, source_id):
    s["store"]._conn.execute("UPDATE tasks SET executor_kind = 'codex' WHERE id = ?", (s["producer"],))
    s["store"]._conn.execute("UPDATE task_usage_observations SET provider_id = 'codex', source_kind = ?, "
        "source_id = ?, status = 'PARTIAL' WHERE task_id = ?", (source_kind, source_id, s["producer"]))
    s["store"]._conn.commit()
    # Recorded before Codex events named the host-locked model: no "models" key.
    s["store"].add_event(s["producer"], event_type="EXECUTOR_COMPLETED", title="Codex author fixture",
        metadata={"executor_kind": "codex"})


def test_a_legacy_codex_author_is_proved_by_the_hosts_own_turn_record(toolless):
    s = toolless
    _codex_author(s, source_kind="native_summary", source_id="codex-turn-abc")
    result = run(s)
    assert result.success, result
    assert json.loads(evidence(s["store"], s["consumer"])[0]["detail"])["authors"] == ["author"]


def test_a_codex_author_without_models_or_a_host_turn_record_stays_unproved(toolless):
    s = toolless
    _codex_author(s, source_kind="assistant_message", source_id="author-turn")
    result = run(s)
    assert not result.success and result.failure_classification == "review_not_independent"


FULL_USAGE = {
    "prompt_tokens": 123, "completion_tokens": 45,
    "prompt_tokens_details": {"cached_tokens": 100, "cache_write_tokens": 7},
    "completion_tokens_details": {"reasoning_tokens": 9},
}
UNKNOWN_USAGE = {"input_units": None, "output_units": None, "reasoning_units": None,
                 "cache_read_units": None, "cache_write_units": None}


def test_usage_is_extracted_and_normalized_from_a_full_payload():
    assert transport._extract_usage({"usage": FULL_USAGE}) == {
        "input_units": 123, "output_units": 45, "reasoning_units": 9,
        "cache_read_units": 100, "cache_write_units": 7}


def test_partial_usage_keeps_absent_counters_unknown_never_zero():
    partial = {"prompt_tokens": 10, "completion_tokens": 2,
               "prompt_tokens_details": {"cached_tokens": 4}}
    assert transport._extract_usage({"usage": partial}) == {
        "input_units": 10, "output_units": 2, "reasoning_units": None,
        "cache_read_units": 4, "cache_write_units": None}
    only_input = {"prompt_tokens": 0}
    assert transport._extract_usage({"usage": only_input}) == {
        "input_units": 0, "output_units": None, "reasoning_units": None,
        "cache_read_units": None, "cache_write_units": None}


@pytest.mark.parametrize("payload", [
    {}, {"usage": None}, {"usage": []}, {"usage": "bad"}, {"usage": 5},
    {"usage": {"prompt_tokens": -1, "completion_tokens": True,
               "prompt_tokens_details": 5,
               "completion_tokens_details": {"reasoning_tokens": "9"}}},
    {"usage": {"prompt_tokens": 1.5, "completion_tokens": 3.0,
               "prompt_tokens_details": {"cached_tokens": False}}}])
def test_absent_or_malformed_usage_is_explicitly_unknown(payload):
    assert transport._extract_usage(payload) == UNKNOWN_USAGE


def test_gateway_review_without_attestation_does_not_count_unknown_usage(monkeypatch):
    monkeypatch.setattr(transport, "_post", lambda *args: gateway_reply(usage=FULL_USAGE))
    reply = transport.review("prompt", gateway(), None)
    assert reply["usage"] == UNKNOWN_USAGE
    assert reply["response"] == ACCEPT


@pytest.mark.parametrize("usage", [None, [], "bad", -1,
    {"prompt_tokens": -1, "completion_tokens": "x"}])
def test_malformed_usage_never_fails_a_valid_review(monkeypatch, usage):
    payload = gateway_reply()
    if usage is not None:
        payload["usage"] = usage
    monkeypatch.setattr(transport, "_post", lambda *args: payload)
    reply = transport.review("prompt", gateway(), None)
    assert reply["usage"] == UNKNOWN_USAGE


@pytest.mark.parametrize("changes,reason", [
    ({"model": "claude/claude-opus-5-5"}, "review_not_independent"),
    ({"id": ""}, "request_id_missing"),
    ({"choices": [{"finish_reason": "length",
                   "message": {"role": "assistant", "content": ACCEPT}}]},
     "finish_reason_length"),
    ({"choices": [{"finish_reason": "stop", "message": {
        "role": "assistant", "content": ACCEPT, "tool_calls": [{"id": "call"}]}}]},
     "not_plain_assistant_reply")])
def test_usage_never_relaxes_the_existing_answer_checks(monkeypatch, changes, reason):
    monkeypatch.setattr(transport, "_post", lambda *args: gateway_reply(usage=FULL_USAGE, **changes))
    with pytest.raises(TaskStoreError, match=reason):
        transport.review("prompt", gateway(), None)


def test_toolless_review_persists_full_usage_as_observed(toolless):
    s = toolless
    s["verified_openai_chat_usage"] = True
    s["payload"]["usage"] = {
        **FULL_USAGE, "total_tokens": 168,
        "prompt_tokens_details": {"cached_tokens": 100, "cache_write_tokens": 0}
    }
    result = run(s)
    assert result.success, result
    (observation,) = s["store"].list_usage_observations(s["consumer"])
    assert observation.role == "reviewer" and observation.status == "OBSERVED"
    assert (observation.input_units, observation.output_units, observation.reasoning_units,
            observation.cache_read_units, observation.cache_write_units) == (23, 36, 9, 100, 0)
    assert observation.cost_micro_units is None


@pytest.mark.parametrize("usage", [
    {"prompt_tokens": 11, "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}},
    {"completion_tokens": 5, "completion_tokens_details": {"reasoning_tokens": 0}},
])
def test_toolless_review_does_not_persist_partial_usage_for_settlement(toolless, usage):
    s = toolless
    s["verified_openai_chat_usage"] = True
    s["payload"]["usage"] = usage
    result = run(s)
    assert result.success, result
    (observation,) = s["store"].list_usage_observations(s["consumer"])
    assert observation.status == "UNKNOWN"
    assert (observation.input_units, observation.output_units, observation.reasoning_units,
            observation.cache_read_units, observation.cache_write_units) == (None,) * 5
    assert observation.cost_micro_units is None


@pytest.mark.parametrize("usage", [None, [], "bad", -1,
    {"prompt_tokens": -1, "completion_tokens": True}])
def test_toolless_review_without_usable_usage_stays_unknown(toolless, usage):
    s = toolless
    if usage is not None:
        s["payload"]["usage"] = usage
    result = run(s)
    assert result.success, result
    (observation,) = s["store"].list_usage_observations(s["consumer"])
    assert observation.status == "UNKNOWN"
    assert (observation.input_units, observation.output_units, observation.reasoning_units,
            observation.cache_read_units, observation.cache_write_units) == (None,) * 5
    assert observation.cost_micro_units is None


def test_invalid_output_persists_bounded_redacted_raw_answer_evidence(toolless):
    s = toolless
    raw_bad = '{"verdict":"ACCEPT","note":"Authorization: Bearer sk-topsecret-1943 github_pat_11SECRET98765432"}'
    s["payload"]["choices"][0]["message"]["content"] = raw_bad
    result = run(s)
    assert not result.success
    assert result.failure_classification == "model_review_invalid_output"
    task = s["store"].get_task(s["consumer"])
    assert "model_review_invalid_output:schema_mismatch" in task.failure_detail
    assert not evidence(s["store"], s["consumer"])
    diag_rows = [r for r in task.evidence_refs if r["category"] == "ModelReviewInvalidOutput"]
    assert len(diag_rows) == 1
    doc = json.loads(diag_rows[0]["detail"])
    assert doc["evidence_kind"] == "ModelReviewInvalidOutput"
    assert doc["reason"] == "model_review_invalid_output:schema_mismatch"
    assert "sk-topsecret-1943" not in doc["raw_response"]
    assert "github_pat_11SECRET98765432" not in doc["raw_response"]
    assert doc["truncated"] is False
    assert doc["raw_response_bytes"] == len(raw_bad.encode("utf-8"))
    assert doc["raw_response_digest"] == hashlib.sha256(raw_bad.encode("utf-8")).hexdigest()


def test_invalid_output_captures_finish_reason_length_and_post_reply_quota_exhausted_stays_blocked(toolless, monkeypatch):
    s = toolless
    s["payload"]["choices"][0]["finish_reason"] = "length"
    s["payload"]["choices"][0]["message"]["content"] = '{"verdict":"ACCEPT","findings":['
    result = run(s)
    assert not result.success
    assert result.failure_classification == "model_review_invalid_output"
    task = s["store"].get_task(s["consumer"])
    diag_rows = [r for r in task.evidence_refs if r["category"] == "ModelReviewInvalidOutput"]
    assert len(diag_rows) == 1
    assert json.loads(diag_rows[0]["detail"])["reason"] == "model_review_invalid_output:finish_reason_length"


def test_post_reply_quota_exhausted_still_triggers_completion_unknown(toolless, monkeypatch):
    s = toolless
    monkeypatch.setattr(transport, "review", lambda *a, **k: {
        "actual_models": ["local/test"], "request_id": "req-after-reply-qe", "response": ACCEPT,
    })
    monkeypatch.setattr(s["store"], "append_usage_observation", lambda *a, **k: (_ for _ in ()).throw(TaskStoreError("quota_exhausted")))
    result = run(s)
    assert not result.success
    assert result.failure_classification == "model_review_completion_unknown"
    task = s["store"].get_task(s["consumer"])
    assert task.status == "BLOCKED"
    rows = s["store"]._conn.execute(
        "SELECT state FROM durable_external_operations WHERE task_id = ?", (task.id,)
    ).fetchall()
    assert [tuple(r) for r in rows] == [("PENDING",)]


def test_invalid_output_truncates_oversized_raw_answer_at_16kib(toolless):
    s = toolless
    big = "not json " * 3000  # > 16 KiB
    s["payload"]["choices"][0]["message"]["content"] = big
    result = run(s)
    assert not result.success
    assert result.failure_classification == "model_review_invalid_output"
    task = s["store"].get_task(s["consumer"])
    assert not evidence(s["store"], s["consumer"])
    diag_rows = [r for r in task.evidence_refs if r["category"] == "ModelReviewInvalidOutput"]
    assert len(diag_rows) == 1
    doc = json.loads(diag_rows[0]["detail"])
    assert doc["truncated"] is True
    assert len(doc["raw_response"].encode("utf-8")) <= 16 * 1024
    assert doc["raw_response_bytes"] == len(big.encode("utf-8"))
    assert doc["raw_response_digest"] == hashlib.sha256(big.encode("utf-8")).hexdigest()
