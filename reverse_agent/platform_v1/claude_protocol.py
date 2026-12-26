"""Bounded, secret-free normalization of ``claude -p --output-format stream-json``.

Claude Code emits one JSON object per line: a ``system``/``init`` event, then
``assistant`` and ``user`` messages whose ``content`` blocks carry text and
tool activity, and a final ``result`` event with the final text and usage.
Only an allowlisted projection is relayed. As with Codex, a completed turn
proves neither functional correctness nor independent review, and
subscription usage is never converted into an invented dollar cost.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Callable

from .codex_protocol import (
    CodexProtocolError, CodexTurn, usage_limit_hit, parse_reset_time, local_now,
)
from .executor_output_redaction import public_text as public_text, redact_event as redact_event


class ClaudeProtocolError(CodexProtocolError):
    """Finite classification; raw provider output is never part of the error."""


_USAGE_KEYS = ("input_tokens", "cache_read_input_tokens", "output_tokens")
_MAX_RATE_LIMITS = 8
# `system` notices that only report progress and never count toward the event bound.
_PROGRESS_SUBTYPES = frozenset({"thinking_tokens"})


def _rate_limit(info: Any) -> dict[str, Any] | None:
    """Allowlisted projection of a ``rate_limit_event``'s ``rate_limit_info``."""
    if not isinstance(info, dict) or not isinstance(info.get("status"), str):
        return None
    public: dict[str, Any] = {"status": public_text(info["status"], 40)}
    if isinstance(info.get("rateLimitType"), str):
        public["window"] = public_text(info["rateLimitType"], 40)
    resets_at = info.get("resetsAt")
    if type(resets_at) is int and 0 < resets_at < 10**11:
        public["resets_at"] = resets_at
    utilization = info.get("utilization")
    if type(utilization) in (int, float) and 0 <= utilization <= 100:
        public["utilization"] = utilization
    elif utilization is not None:
        public["utilization"] = None  # stated but unreadable: never the same as not stated
    if isinstance(info.get("isUsingOverage"), bool):
        public["using_overage"] = info["isUsingOverage"]
    return public


class ClaudeStreamJson:
    """Incremental UTF-8 framing with independent line, progress-noise and event bounds."""

    def __init__(
        self,
        callback: Callable[[dict[str, Any]], None] | None = None,
        *,
        max_frame_bytes: int = 4 * 1024 * 1024,
        max_stream_bytes: int | None = None,
        # Progress notices are never stored; this only stops a CLI that floods them. A real
        # one-hour GLM turn with Bash passed 8 MB (#1584, 2026-11-30), so allow the maximum.
        max_progress_bytes: int = 64 * 1024 * 1024,
        max_events: int = 4000,
    ) -> None:
        if not 0 < max_frame_bytes <= 64 * 1024 * 1024:
            raise ValueError("claude_protocol_limits_invalid")
        if max_stream_bytes is not None and not (max_frame_bytes <= max_stream_bytes <= 64 * 1024 * 1024):
            raise ValueError("claude_protocol_limits_invalid")
        if not 0 < max_progress_bytes <= 64 * 1024 * 1024:
            raise ValueError("claude_protocol_limits_invalid")
        if not 0 < max_events <= 10000:
            raise ValueError("claude_protocol_limits_invalid")
        self.turn = CodexTurn()
        self._callback = callback
        self._frame_limit = max_frame_bytes
        self._stream_limit = max_stream_bytes
        self._progress_limit = max_progress_bytes
        self._event_limit = max_events
        self._buffer = bytearray()
        self._bytes = 0
        self._progress_bytes = 0
        # Counts real forward-progress events (never rate_limit_event, blank lines,
        # or stderr noise) for stall detection (#1551).
        self.progress_seq = 0
        self._events = 0

    def feed(self, chunk: bytes) -> None:
        if not isinstance(chunk, bytes):
            raise TypeError("claude_protocol_requires_bytes")
        step = self._frame_limit + 1
        view = memoryview(chunk)
        for offset in range(0, len(view), step):
            part = view[offset:offset + step]
            self._bytes += len(part)
            if self._stream_limit is not None and self._bytes > self._stream_limit:
                raise ClaudeProtocolError("claude_code_stream_limit_exceeded")
            self._buffer.extend(part)
            while b"\n" in self._buffer:
                end = self._buffer.index(b"\n")
                line = bytes(self._buffer[:end])
                del self._buffer[:end + 1]
                self._line(line)
            if len(self._buffer) > self._frame_limit:
                raise ClaudeProtocolError("claude_code_frame_limit_exceeded")

    def finish(self) -> CodexTurn:
        if self._buffer:
            self._line(bytes(self._buffer))
            self._buffer.clear()
        if not (self.turn.completed or self.turn.failed):
            raise ClaudeProtocolError("claude_code_turn_incomplete")
        if self.turn.completed and not self.turn.final_text:
            raise ClaudeProtocolError("claude_code_final_message_missing")
        return self.turn

    def _publish(self, public: dict[str, Any]) -> None:
        public = redact_event(public)
        if len(self.turn.items) < 100:
            self.turn.items.append(public)
        if self._callback:
            self._callback(public)

    def _account_uncounted_bytes(self, nbytes: int) -> None:
        self._progress_bytes += nbytes
        if self._progress_bytes > self._progress_limit:
            raise ClaudeProtocolError("claude_code_stream_limit_exceeded")

    def _line(self, line: bytes) -> None:
        if len(line) > self._frame_limit:
            raise ClaudeProtocolError("claude_code_frame_limit_exceeded")
        if not line.strip():
            self._account_uncounted_bytes(len(line) + 1)
            return
        try:
            event = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
            raise ClaudeProtocolError("claude_code_invalid_jsonl") from exc
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            raise ClaudeProtocolError("claude_code_invalid_event")
        kind = event["type"]
        if kind == "system" and event.get("subtype") in _PROGRESS_SUBTYPES:
            # Reasoning models (e.g. GLM via the relay) emit one notice per few thinking tokens,
            # thousands per turn. They do not advance _events, so bound their total bytes instead.
            self._account_uncounted_bytes(len(line) + 1)
            self.progress_seq += 1
            return
        self._events += 1
        if self._events > self._event_limit:
            raise ClaudeProtocolError("claude_code_event_limit_exceeded")
        if kind == "rate_limit_event":
            # Account quota notices can arrive at any point; keep the latest per window.
            limit = _rate_limit(event.get("rate_limit_info"))
            if limit is not None:
                kept = [item for item in self.turn.rate_limits if item.get("window") != limit.get("window")]
                self.turn.rate_limits = (kept + [limit])[-_MAX_RATE_LIMITS:]
                self._publish({"type": "quota.signal", "rate_limit": limit})
            return
        if self.turn.completed or self.turn.failed:
            raise ClaudeProtocolError("claude_code_event_after_terminal")
        if kind == "system":
            if event.get("subtype") == "init":
                identity = event.get("session_id")
                if not isinstance(identity, str) or not identity or len(identity) > 200:
                    raise ClaudeProtocolError("claude_code_session_identity_invalid")
                if self.turn.thread_id:
                    raise ClaudeProtocolError("claude_code_duplicate_session")
                self.turn.thread_id = public_text(identity, 200)
                self.progress_seq += 1
                on_session = getattr(self, "on_session", None)
                if callable(on_session):
                    # Announced at once: an attempt that later times out still leaves a resumable id.
                    on_session(self.turn.thread_id)
            return
        if not self.turn.thread_id:
            raise ClaudeProtocolError("claude_code_session_identity_invalid")
        if kind == "assistant":
            message = event.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, list):
                raise ClaudeProtocolError("claude_code_invalid_message")
            self.progress_seq += 1
            for block in content[:50]:
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                if block_type == "text":
                    self._publish({"type": "assistant", "item_type": "agent_message",
                                   "text": public_text(block.get("text"), 64 * 1024)})
                elif block_type == "tool_use":
                    name = public_text(block.get("name"), 80)
                    public: dict[str, Any] = {"type": "assistant", "item_type": "tool_use", "tool": name}
                    arguments = block.get("input")
                    if name == "Bash" and isinstance(arguments, dict):
                        public["command"] = public_text(arguments.get("command"), 512)
                    elif isinstance(arguments, dict) and isinstance(arguments.get("file_path"), str):
                        public["path"] = public_text(arguments["file_path"], 512)
                    self._publish(public)
            return
        if kind == "user":
            # Tool results can echo file contents or command output; never relay them.
            self.progress_seq += 1
            return
        if kind == "result":
            self.progress_seq += 1
            subtype = event.get("subtype")
            is_error = event.get("is_error") is True
            self.turn.completed = subtype == "success" and not is_error
            self.turn.failed = not self.turn.completed
            if self.turn.completed:
                raw_result = event.get("result")
                if not raw_result and isinstance(event.get("structured_output"), (dict, list)):
                    raw_result = json.dumps(event["structured_output"])
                redacted_plus = public_text(raw_result, 64 * 1024 + 4)
                redacted_bytes = redacted_plus.encode("utf-8")
                was_truncated = len(redacted_bytes) > 64 * 1024
                self.turn.final_text = (redacted_bytes[:64 * 1024].decode("utf-8", errors="ignore")
                                        if was_truncated else redacted_plus)
                self.turn.final_text_truncated = was_truncated
                if isinstance(raw_result, str):
                    raw_bytes = raw_result.encode("utf-8", errors="replace")
                    self.turn.final_text_raw_bytes = len(raw_bytes)
                    self.turn.final_text_raw_digest = hashlib.sha256(raw_bytes).hexdigest()
                else:
                    self.turn.final_text_raw_bytes = None
                    self.turn.final_text_raw_digest = ""
            else:
                reason = subtype if isinstance(subtype, str) and subtype.replace("_", "").isalnum() else "error"
                if reason == "success":
                    # A "successful" turn flagged is_error is an API-side error (auth, quota, overload).
                    status = event.get("api_error_status")
                    reason = f"api_error_{status}" if type(status) is int and 100 <= status <= 599 else "api_error"
                detail = public_text(event.get("error"), 500) if isinstance(event.get("error"), str) else ""
                result_text = public_text(event.get("result"), 500)
                failure_texts = (detail, result_text)
                detail = public_text("\n".join(text for text in failure_texts if text), 500)
                from .model_availability import availability_error, no_credits_error, provider_access_failure, provider_overloaded
                access = (provider_access_failure(event.get("error"), native="claude_code")
                          or provider_access_failure({"status": event.get("api_error_status"), "message": result_text},
                                                     native="claude_code"))
                unavailable = availability_error(detail)
                if any(usage_limit_hit(text) for text in failure_texts):
                    self.turn.failure_classification = "claude_code_usage_limit"
                elif any(no_credits_error(text) for text in failure_texts):
                    # An upstream out of credits is quota evidence, never a capability failure.
                    self.turn.failure_classification = "quota_exhausted"
                elif access:
                    self.turn.failure_classification = access
                elif unavailable:
                    self.turn.failure_classification = "MODEL_UNAVAILABLE:" + unavailable
                elif provider_overloaded(detail) or provider_overloaded(reason):
                    from .model_availability import OVERLOADED
                    self.turn.failure_classification = OVERLOADED
                elif subtype in {"policy_refusal", "content_policy_violation"}:
                    self.turn.failure_classification = "policy_refusal"
                else:
                    self.turn.failure_classification = f"claude_code_turn_failed:{reason[:60]}"
                self.turn.failure_detail = detail
                now = local_now()
                self.turn.failure_reset_at = next(
                    (reset for text in failure_texts if (reset := parse_reset_time(text, now))), "")
                if detail:
                    self._publish({"type": "turn.error",
                                   "failure_classification": self.turn.failure_classification,
                                   "detail": detail})
            usage = event.get("usage")
            if isinstance(usage, dict) and all(type(usage.get(k)) is int and usage[k] >= 0 for k in _USAGE_KEYS):
                self.turn.usage = {
                    "input_tokens": usage["input_tokens"],
                    "cached_input_tokens": usage["cache_read_input_tokens"],
                    "output_tokens": usage["output_tokens"],
                }
                if type(usage.get("cache_creation_input_tokens")) is int and usage["cache_creation_input_tokens"] >= 0:
                    self.turn.usage["cache_write_input_tokens"] = usage["cache_creation_input_tokens"]
            # The concrete models behind an alias such as "sonnet", and the CLI's own API-price figure.
            model_usage = event.get("modelUsage")
            if isinstance(model_usage, dict):
                self.turn.models = [public_text(name, 120) for name in list(model_usage)[:8] if isinstance(name, str)]
            cost = event.get("total_cost_usd")
            if type(cost) in (int, float) and 0 <= cost < 10**6:
                self.turn.reported_cost_usd = float(cost)
            return
        # Unknown event kinds (e.g. stream_event, rate_limit notices) are ignored.
