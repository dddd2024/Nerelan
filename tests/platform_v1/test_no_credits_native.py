"""An upstream out of credits is quota evidence for native CLIs, and rests a routing group briefly."""
import json

import pytest

from reverse_agent.platform_v1.claude_protocol import ClaudeStreamJson
from reverse_agent.platform_v1.codex_protocol import CodexJsonl
from reverse_agent.platform_v1.model_availability import (
    GROUP_NO_CREDITS_TTL_SECONDS, NO_CREDITS, NO_CREDITS_TTL_SECONDS, no_credits_error, no_credits_ttl,
)

# Production 2026-11-30, Claude Code on group/nerelan-glm-5-3 through Magpie (SenseTime Raccoon member).
RACCOON = "API Error: 400 商汤小浣熊: 积分余额不足，请充值后重试 (HTTP 400, 1000007)"


@pytest.mark.parametrize("text", [RACCOON, "余额不足", "账户额度不足", "点数不足，请先充值", "Insufficient credits"])
def test_billing_wording_is_recognised(text):
    assert no_credits_error(text) == NO_CREDITS


@pytest.mark.parametrize("text", ["模型不存在", "请求过于频繁，请稍后再试", "参数不足", "context window exceeded"])
def test_other_errors_are_not_billing(text):
    assert no_credits_error(text) is None


def test_claude_turn_out_of_credits_is_quota_not_capability():
    parser = ClaudeStreamJson()
    parser.feed((json.dumps({"type": "system", "subtype": "init", "session_id": "s"}) + "\n"
                 + json.dumps({"type": "result", "subtype": "success", "is_error": True,
                               "api_error_status": 400, "result": RACCOON}, ensure_ascii=False) + "\n").encode())
    assert parser.finish().failure_classification == "quota_exhausted"


def test_codex_turn_out_of_credits_is_quota_not_capability():
    parser = CodexJsonl()
    stream = [{"type": "thread.started", "thread_id": "t"}, {"type": "turn.started"},
              {"type": "turn.failed", "error": {"message": RACCOON}}]
    parser.feed(("\n".join(json.dumps(e, ensure_ascii=False) for e in stream) + "\n").encode())
    turn = parser.finish()
    assert turn.failed and turn.failure_classification == "quota_exhausted"


def test_a_routing_group_rests_an_hour_and_a_single_upstream_a_week():
    assert no_credits_ttl("group/nerelan-glm-5-3") == GROUP_NO_CREDITS_TTL_SECONDS == 3600
    assert no_credits_ttl("raccoon/sn-glm-5-3") == NO_CREDITS_TTL_SECONDS
    assert no_credits_ttl(None) == NO_CREDITS_TTL_SECONDS


@pytest.mark.parametrize("result,expected", [
    ({"result": "permission denied writing authentication_error.md"}, "claude_code_turn_failed:api_error"),
    ({"result": "permission denied writing model_not_supported.md"}, "claude_code_turn_failed:api_error"),
    ({"result": r"permission denied writing C:\docs\model_not_supported"}, "claude_code_turn_failed:api_error"),
    ({"result": "Not logged in · Please run /login"}, "claude_code_managed_login_unavailable"),
    ({"api_error_status": 401}, "auth_provider_route_failure"),
    ({"result": "API Error: 400 The requested model is not supported."}, "MODEL_UNAVAILABLE:model_is_not_supported"),
])
def test_claude_terminal_access_error(result, expected):
    parser = ClaudeStreamJson()
    parser.feed((json.dumps({"type": "system", "subtype": "init", "session_id": "s"}) + "\n"
                 + json.dumps({"type": "result", "subtype": "success", "is_error": True, **result}) + "\n").encode())
    assert parser.finish().failure_classification == expected
