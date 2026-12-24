from __future__ import annotations

import subprocess
import sys

from reverse_agent.platform_v1 import claude_protocol, codex_protocol, opencode_evidence, opencode_executor
from reverse_agent.platform_v1 import executor_output_redaction as redaction


def test_existing_adapter_imports_still_use_the_same_redaction() -> None:
    assert opencode_executor.redact_secrets is codex_protocol.redact_secrets is redaction.redact_secrets
    assert opencode_executor.redact_event is opencode_evidence.redact_event is redaction.redact_event
    assert codex_protocol.redact_event is claude_protocol.redact_event is redaction.redact_event
    assert codex_protocol.public_text is claude_protocol.public_text is redaction.public_text
    assert opencode_executor.MAX_EVIDENCE_STRING_LEN == redaction.MAX_EVIDENCE_STRING_LEN
    assert opencode_executor.MAX_EVIDENCE_DEPTH == redaction.MAX_EVIDENCE_DEPTH
    assert opencode_executor.MAX_EVIDENCE_TOTAL_BYTES == redaction.MAX_EVIDENCE_TOTAL_BYTES


def test_output_boundaries_remain_specific_to_each_format() -> None:
    raw = {"output": "x" * 300, "cookie": "fixture", "nested": {"password": "fixture"}}
    assert redaction.redact_event(raw) == {
        "output": "x" * 236 + "...[TRUNCATED]",
        "cookie": "[REDACTED]",
        "nested": {"password": "[REDACTED]"},
    }
    assert raw["nested"]["password"] == "fixture"
    assert redaction.public_text("是名\x00", limit=4) == "是"
    assert redaction.public_text("Contact sample@example.test", limit=10) == "Contact [R"


def test_shared_redaction_import_does_not_load_any_provider_adapter() -> None:
    code = """
import sys
from reverse_agent.platform_v1.executor_output_redaction import public_text, redact_event, redact_secrets
assert public_text("hello") == "hello"
assert redact_event({"status": "ok"}) == {"status": "ok"}
assert redact_secrets("ready") == "ready"
prefix = "reverse_agent.platform_v1."
for adapter in ("opencode_executor", "opencode_server_transport", "codex_protocol",
                "codex_executor", "claude_protocol", "claude_executor"):
    assert prefix + adapter not in sys.modules, adapter
"""
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


def test_protocol_redaction_does_not_import_opencode() -> None:
    code = """
import sys
from reverse_agent.platform_v1 import claude_protocol, codex_protocol, opencode_evidence
for source in (claude_protocol, codex_protocol, opencode_evidence):
    assert source.redact_event({"cookie": "fixture"}) == {"cookie": "[REDACTED]"}
for name in ("opencode_executor", "opencode_server_transport"):
    assert "reverse_agent.platform_v1." + name not in sys.modules
"""
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
