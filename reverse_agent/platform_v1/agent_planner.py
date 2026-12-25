"""Planner agent: decompose a Goal into difficulty-tagged tasks for the Agent team.

The planner role's agent (Claude Code, Codex, or OpenCode in read-only role
mode) runs in a disposable detached worktree and must answer with one JSON object.
That plan then goes through the ordinary GoalService validation, so a
malformed or out-of-policy plan is rejected exactly like a hand-written one.
Planning runs as a background job because it can take minutes; callers poll
its status. The job never launches anything: the Goal only becomes PLANNED,
and the Owner still reviews, edits and approves it.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
import inspect
from pathlib import Path
import tempfile
from typing import Any, Callable, Mapping

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .functional_validation import _CATALOG as _CHECK_CATALOG
from .model_router import task_traits
from .routing_inputs import requirements
from .opencode_executor import redact_secrets
from .run_store import TaskStoreError
from .task_runtime import ExecutorRuntimeError
from . import repository_preparation

LOG = logging.getLogger(__name__)

ROLE_GUIDE = {
    "planner": "decomposition and design only (expensive; avoid for implementation)",
    "complex": "architecture-level or multi-file changes that need strong reasoning",
    "coder": "ordinary feature work and bug fixes",
    "simple": "documentation, tests, small mechanical edits (cheapest)",
    "reviewer": ("review of another task's result (use for explicit review tasks only); it reads and runs "
                 "checks but never modifies files, and must take that task's result as artifact_input"),
}
MAX_PLAN_TASKS = 12
# Approved host-run functional check profiles a planner may attach (see functional_validation).
CHECK_PROFILES = ("python_pytest", "npm_test")
PLAN_TIMEOUT_SECONDS = 600


CHECK_TIMEOUT_SECONDS = min(profile["timeout_seconds"] for profile in _CHECK_CATALOG.values())


def build_planner_prompt(*, objective: str, repository: str) -> str:
    roles = "\n".join(f"- {name}: {purpose}" for name, purpose in ROLE_GUIDE.items())
    return (
        "You are the planner of a multi-agent software team. Read the repository in the current "
        "directory (read-only) and decompose the objective into a small set of concrete tasks. "
        "Assign every task difficulty (integer 1-5) and kind (code, analysis, writing, research_design, review). "
        "Also estimate context_need (input tokens for files/data) and needs (a subset of long_context, "
        "tool_use, vision, security_simulation, chinese, low_latency). security_simulation is only "
        "Owner-authorized local/open-model research in the Owner lab, never third-party systems. "
        "Difficulty: 1 trivial edit/format; 2 small single-file change or short summary; "
        "3 normal feature/bug fix or data analysis; 4 multi-file design, subtle bug or experiment design; "
        "5 hard reasoning, architecture or research judgement. "
        "Size the work so most tasks are difficulty 3 or lower and few are 4; use 5 only for one "
        "irreducible core step. Fewer models can take hard tasks, and a hard task waits whenever those "
        "models are out of quota, so split large work into smaller verifiable steps (for example state "
        "and interfaces first, then wiring, then integration) instead of one big task. Rate each task "
        "honestly: split the work rather than lowering a rating to fit.\n\n"
        f"Repository: {repository}\nObjective: {objective}\n\nLegacy roles (optional):\n{roles}\n\n"
        "Rules: at most " + str(MAX_PLAN_TASKS) + " tasks; ids T001, T002, ...; dependencies reference "
        "earlier ids only; each instruction is self-contained (the agent sees only its own task); do not "
        "plan commits, pushes, releases or dependency installs.\n"
        "Every task with kind=review or agent_role=reviewer must declare artifact_input. "
        "The reviewer returns a structured ModelReview verdict through the host and creates no repository files. "
        "The host checks remain separate evidence. To receive a verified review receipt, a verdict consumer must "
        "declare the reviewer in dependencies and set artifact_input to either the reviewer output or the reviewed "
        "implementation. Include the selected artifact producer in dependencies as well. "
        "Schedule all reviews of a produced artifact before any non-review task consumes that same artifact. "
        "List those reviews as prerequisites of the consumer. If a check is needed for review, put it in "
        "the producer's validation or the review's checks instead of a downstream consumer. "
        "Dependencies only order tasks; each task starts from the approved base and cannot see another "
        "task's changes. When a task must build on a predecessor's changes, set "
        '"artifact_input": {"plan_task_id": "<that dependency id>"} (exactly one, and it must be listed in '
        "dependencies), and give BOTH tasks \"validation_checks\" chosen from: "
        + ", ".join(CHECK_PROFILES) + ' as [{"profile_id": "...", "working_directory": "."}]. '
        "A python_pytest check without targets runs the whole suite under working_directory, which is "
        "usually too slow; list the test files that cover the task as \"targets\" (paths relative to "
        'working_directory, up to 16), e.g. {"profile_id": "python_pytest", "working_directory": ".", '
        '"targets": ["tests/test_feature.py"]}. A target must exist when the check runs, so a task that '
        "creates a test file may target it, but its predecessor must target tests that already exist. "
        "Each check must finish within " + str(CHECK_TIMEOUT_SECONDS) + " seconds, so choose a few fast, "
        "focused test files (unit tests for the modules the task changes), not large integration suites. "
        "Do not list slow existing suites or untargeted whole-suite checks. "
        "Name each task's validation targets. Run existing validation targets outside the approved write "
        "paths without editing them. Identify which targets inside allowed_paths may be edited or created. "
        "Only add allowed_paths to a task with capability \"execute_task\" and non-empty validation_checks; "
        "omit allowed_paths from any task without validation_checks. "
        "Each allowed_paths entry must be a relative file path or dir/** (never *.py globs, trailing /, or ./). "
        "When the objective explicitly limits changes, add allowed_paths only to the implementation task with checks, "
        "using repository-relative files or directory/** patterns for only the requested scope. "
        "Prefer independent tasks when they do not need each other's output.\n\n"
        "Answer with exactly one JSON object and nothing else:\n"
        '{"tasks": [{"id": "T001", "title": "...", "instruction": "...", "difficulty": 3, "kind": "code", '
        '"dependencies": [], "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", '
        '"targets": ["tests/test_existing.py"]}]}, '
        '{"id": "T002", "title": "...", "instruction": "...", "difficulty": 2, "kind": "code", "dependencies": ["T001"], '
        '"artifact_input": {"plan_task_id": "T001"}, '
        '"validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", '
        '"targets": ["tests/test_new_feature.py"]}]}], '
        '"acceptance_criteria": ["..."]}'
    )


def _parse_plan_object(text: str) -> Any:
    """Locate and parse the planner's single JSON object.

    Tolerates a fenced code block and leading/trailing prose. If the fenced-block
    regex or the first-'{'..last-'}' slice fails to parse (often because trailing
    prose added stray braces), scan each '{' that starts a line and raw_decode
    until one yields an object with a 'tasks' list.
    """
    candidate = text.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", candidate, re.DOTALL)
    if fenced:
        candidate = fenced.group(1)
    elif not candidate.startswith("{"):
        start, end = candidate.find("{"), candidate.rfind("}")
        if start < 0 or end <= start:
            raise TaskStoreError("agent_plan_not_json")
        candidate = candidate[start:end + 1]
    try:
        return json.loads(candidate)
    except (json.JSONDecodeError, RecursionError):
        pass
    # The slice captured stray braces from surrounding prose; decode from each
    # line-start '{' and keep the first object that looks like a plan.
    decoder = json.JSONDecoder()
    for match in re.finditer(r"(?m)^[ \t]*\{", text):
        try:
            obj, _ = decoder.raw_decode(text, match.end() - 1)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(obj, dict) and isinstance(obj.get("tasks"), list) and obj["tasks"]:
            return obj
    raise TaskStoreError("agent_plan_not_json")


class PlannerTaskSchema(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str | None = None
    title: str | None = None
    instruction: str | None = None
    agent_role: str | None = None
    difficulty: Any = None
    kind: str | None = None
    dependencies: list[str] | None = None
    validation_checks: list[dict[str, Any]] | None = None
    artifact_input: dict[str, Any] | None = None
    context_need: Any = None
    needs: Any = None
    allowed_paths: list[str] | None = None


# Native structured output requires every key. A nullable field represents
# omission for the host; the other fields still arrive as non-null wire values.
_NULLABLE_PLANNER_TASK_FIELDS = frozenset({
    "agent_role", "validation_checks", "artifact_input", "context_need", "needs", "allowed_paths",
})


class PlannerPlanSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")
    tasks: list[Any]
    acceptance_criteria: list[str] = Field(default_factory=list)


def planner_output_json_schema() -> dict[str, Any]:
    """Strict inline JSON Schema compatible with Codex --output-schema and Claude --json-schema."""
    check_schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["profile_id", "working_directory", "targets"],
        "properties": {
            "profile_id": {"type": "string", "enum": list(CHECK_PROFILES)},
            "working_directory": {"type": "string"},
            "targets": {"type": ["array", "null"], "items": {"type": "string"}},
        },
    }
    # Keep explicit wire overrides only where the host has a compatibility
    # type or validates these nested contracts later. Other types and the
    # required field names come from the same model the host parses.
    wire_overrides = {
        "difficulty": {"type": "integer", "minimum": 1, "maximum": 5},
        "kind": {"type": "string", "enum": ["code", "analysis", "writing", "research_design", "review"]},
        "validation_checks": {"type": ["array", "null"], "items": check_schema},
        "artifact_input": {
            "anyOf": [
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["plan_task_id"],
                    "properties": {"plan_task_id": {"type": "string"}},
                },
                {"type": "null"},
            ],
        },
        "context_need": {"type": ["integer", "null"], "minimum": 0},
        "needs": {"type": ["array", "null"], "items": {"type": "string"}},
    }
    properties = {}
    for name, schema in PlannerTaskSchema.model_json_schema()["properties"].items():
        if name in wire_overrides:
            properties[name] = wire_overrides[name]
            continue
        value_schema, = (item for item in schema["anyOf"] if item != {"type": "null"})
        if name in _NULLABLE_PLANNER_TASK_FIELDS:
            value_schema = {**value_schema, "type": [value_schema["type"], "null"]}
        properties[name] = value_schema
    task_schema = {"type": "object", "additionalProperties": False,
                   "required": list(properties), "properties": properties}
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["tasks", "acceptance_criteria"],
        "properties": {
            "tasks": {"type": "array", "minItems": 1, "maxItems": MAX_PLAN_TASKS, "items": task_schema},
            "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
        },
    }


def extract_plan(text: str) -> dict[str, Any]:
    """Parse the planner's single JSON object (tolerating a fenced code block)."""
    if not isinstance(text, str) or not text.strip():
        raise TaskStoreError("agent_plan_empty")
    plan = _parse_plan_object(text)
    if not isinstance(plan, dict) or not isinstance(plan.get("tasks"), list) or not plan["tasks"]:
        raise TaskStoreError("agent_plan_tasks_required")
    if len(plan["tasks"]) > MAX_PLAN_TASKS:
        raise TaskStoreError("agent_plan_too_many_tasks")
    criteria = plan.get("acceptance_criteria", [])
    if not isinstance(criteria, list) or not all(isinstance(item, str) for item in criteria):
        raise TaskStoreError("agent_plan_criteria_invalid")
    try:
        validated_plan = PlannerPlanSchema.model_validate(plan)
    except ValidationError as exc:
        raise TaskStoreError("agent_plan_tasks_required") from exc
    # Approved checks and predecessor artifacts let a chain build on earlier work; GoalService
    # validation still requires catalog profiles and an artifact from a declared dependency.
    tasks = []
    for raw in validated_plan.tasks:
        if not isinstance(raw, dict):
            raise TaskStoreError("agent_plan_task_invalid")
        try:
            PlannerTaskSchema.model_validate(raw)
        except ValidationError as exc:
            raise TaskStoreError("agent_plan_task_invalid") from exc
        # Capabilities and host validation commands are never taken from a planner. A review
        # validates its input artifact without changing it, so reviewer tasks are derived as
        # validate_task (the host rejects any tree change); everything else stays execute_task.
        task = {
            key: raw[key]
            for key in PlannerTaskSchema.model_fields
            if key in raw and not (key in _NULLABLE_PLANNER_TASK_FIELDS and raw[key] is None)
        }
        try:
            task["difficulty"], task["kind"] = task_traits(task)
            task["context_need"], task["needs"] = requirements(task)
        except ValueError as exc:
            raise TaskStoreError(str(exc)) from exc
        if task.get("agent_role") == "reviewer" or task["kind"] == "review":
            if task.get("artifact_input") is None:
                raise TaskStoreError("model_review_artifact_input_required")
            task["capability"] = "validate_task"
        tasks.append(task)
    return {"tasks": tasks, "acceptance_criteria": validated_plan.acceptance_criteria[:20]}


def _opencode_planner_final_text(stdout: str) -> str:
    """Extract the latest valid plan JSON (or final text) from OpenCode JSONL stdout."""
    final_parts: list[str] = []
    for line in (stdout or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            event = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(event, Mapping):
            continue
        part = event.get("part")
        if (event.get("type") == "text" and isinstance(part, Mapping)
                and part.get("type") == "text" and isinstance(part.get("text"), str)):
            final_parts.append(part["text"])
    for candidate in reversed(final_parts):
        try:
            parsed = _parse_plan_object(candidate)
            if isinstance(parsed, dict) and isinstance(parsed.get("tasks"), list) and parsed["tasks"]:
                return candidate
        except TaskStoreError:
            continue
    return final_parts[-1] if final_parts else ""


def _opencode_planner_usage(stdout: str, model_for_cli: str) -> dict[str, int] | None:
    from . import opencode_executor as oe

    observations = oe._extract_usage_observations(
        stdout,
        task_id="plan",
        execution_id="plan",
        role="planner",
        fallback_model_id=model_for_cli,
    )
    input_total, output_total, seen = 0, 0, False
    for row in observations:
        if row.get("status") not in {"OBSERVED", "PARTIAL"}:
            continue
        in_units, out_units = row.get("input_units"), row.get("output_units")
        if type(in_units) is int and in_units >= 0:
            input_total += in_units
            seen = True
        if type(out_units) is int and out_units >= 0:
            output_total += out_units
            seen = True
    return {"input_tokens": input_total, "output_tokens": output_total} if seen else None


def _run_opencode_planner(*, model_id: str, repo_dir: str, prompt: str,
                          timeout: float = PLAN_TIMEOUT_SECONDS,
                          executor_factory: Callable[..., Any] | None = None,
                          binding_resolution: Any = None,
                          lease_provider: Any = None) -> "PlannerOutput":
    from . import opencode_executor as oe

    factory = executor_factory or oe.OpenCodeExecutor
    executor = factory(
        model_id=model_id,
        binding_resolution=binding_resolution,
        lease_provider=lease_provider,
        repo_dir=repo_dir,
        timeout=min(timeout, 600),
        use_auto=False,
    )
    cli_path, is_cmd = oe.resolve_opencode_cli(executor._opencode_exe)
    workspace = Path(repo_dir).resolve()
    prompt_file = oe._write_prompt_file(prompt)
    lease_handle = None
    try:
        if executor._binding_resolution is not None and executor._binding_resolution.relay_required:
            lease_handle = executor._lease_provider(executor._binding_resolution)
            lease_handle.bind_execution_deadline(executor._timeout)
        model_for_cli = lease_handle.model_id if lease_handle is not None else executor._model_id
        if executor._binding_resolution is not None:
            config_content = oe.build_binding_config_content(
                executor._binding_resolution,
                lease=lease_handle,
                context_window=executor._context_window,
                max_output_tokens=executor._max_output_tokens,
            )
            child_env = oe.build_role_child_env(
                executor._parent_env, config_content, "planner",
                isolate_data_home=oe.binding_uses_isolated_data_home(executor._binding_resolution))
        else:
            child_env = oe.build_role_child_env(executor._parent_env, None, "planner")
        cli_argv, _ = oe.build_opencode_argv(
            cli_path,
            is_cmd=is_cmd,
            model_id=model_for_cli,
            worktree=str(workspace),
            prompt_file=str(prompt_file),
            use_auto=executor._use_auto,
        )
        owned = oe._run_owned_cli_process(
            cli_argv,
            cwd=str(workspace),
            env=child_env,
            timeout=executor._timeout,
        )
    finally:
        if lease_handle is not None:
            try:
                lease_handle.release()
            except Exception:
                pass
        try:
            prompt_file.unlink(missing_ok=True)
        except OSError:
            pass
    if not owned.cleanup_confirmed:
        raise TaskStoreError("opencode_cleanup_unconfirmed")
    if owned.timed_out:
        raise TaskStoreError("opencode_execution_timeout")
    if owned.stalled:
        raise TaskStoreError("executor_stalled")
    events_raw, _ = executor._parse_json_lines(owned.stdout)
    if owned.returncode != 0:
        raise TaskStoreError(executor._classify_exit(owned.returncode, events_raw) or "opencode_planner_failed")
    # Use raw JSONL text extraction rather than redacted executor evidence so plans longer
    # than MAX_EVIDENCE_STRING_LEN are never truncated before extract_plan() parses them.
    return PlannerOutput(_opencode_planner_final_text(owned.stdout), _opencode_planner_usage(owned.stdout, model_for_cli))


def run_planner_cli(*, executor_kind: str, model_id: str, repo_dir: str, prompt: str,
                    timeout: float = PLAN_TIMEOUT_SECONDS, executor_factory: Callable[..., Any] | None = None,
                    binding_resolution: Any = None, lease_provider: Any = None) -> "PlannerOutput":
    """Run the planner read-only in its isolated workspace; return its final text."""
    if executor_kind == "opencode":
        return _run_opencode_planner(
            model_id=model_id,
            repo_dir=repo_dir,
            prompt=prompt,
            timeout=timeout,
            executor_factory=executor_factory,
            binding_resolution=binding_resolution,
            lease_provider=lease_provider,
        )
    from .codex_executor import CodexExecutor, CodexPreparedContext
    from .claude_executor import ClaudeCodeExecutor, RELAY_MODEL_VARIABLES
    classes = {"claude_code": ClaudeCodeExecutor, "codex": CodexExecutor}
    if executor_kind not in classes:
        raise TaskStoreError("agent_planner_requires_native_executor")
    factory = executor_factory or classes[executor_kind]
    factory_kwargs: dict[str, Any] = {
        "model_id": model_id,
        "repo_dir": repo_dir,
        "timeout": min(timeout, 600),
        "sandbox": "read-only",
    }
    if binding_resolution is not None or lease_provider is not None:
        sig = inspect.signature(factory)
        accepts_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if binding_resolution is not None and (accepts_varkw or "binding_resolution" in sig.parameters):
            factory_kwargs["binding_resolution"] = binding_resolution
        if lease_provider is not None and (accepts_varkw or "lease_provider" in sig.parameters):
            factory_kwargs["lease_provider"] = lease_provider
    executor = factory(**factory_kwargs)
    cli = executor._resolve_cli()
    if hasattr(executor, "_require_ready"):
        executor._require_ready(cli)
    elif executor._readiness_probe(cli) != "managed_login_ready":
        raise TaskStoreError(f"{executor_kind}_managed_login_unavailable")
    # AgentPlanner owns the disposable worktree; native tools remain read-only.
    prepared = CodexPreparedContext(Path(repo_dir).resolve(), "", f"plan-{int(time.time())}", cli, executor.KIND)
    parser = executor._parser(None)
    schema_path = ""
    relay_lease = None
    gateway_base = getattr(executor, "gateway_base", None)
    relay_mode = bool(getattr(executor, "relay_mode", False))
    try:
        if executor_kind == "claude_code":
            if gateway_base is not None:
                executor._relay_env = executor._gateway_env()
            elif relay_mode:
                from ..model_access.credential_relay import CredentialRelayError
                try:
                    relay_lease = executor._lease_provider(executor._binding_resolution)
                    relay_lease.bind_execution_deadline(executor._timeout)
                except (CredentialRelayError, KeyError, RuntimeError, ValueError):
                    raise ExecutorRuntimeError("claude_code_relay_lease_unavailable") from None
                executor._relay_env = {
                    "ANTHROPIC_BASE_URL": relay_lease.relay_url,
                    "ANTHROPIC_AUTH_TOKEN": relay_lease.lease_id,
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                    **{name: executor._model_id for name in RELAY_MODEL_VARIABLES},
                }
            elif not relay_mode and (isinstance(executor, ClaudeCodeExecutor) or hasattr(executor, "_json_schema")):
                executor._json_schema = json.dumps(planner_output_json_schema(), separators=(",", ":"))
        elif executor_kind == "codex" and gateway_base is None:
            with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as handle:
                json.dump(planner_output_json_schema(), handle, separators=(",", ":"))
                schema_path = handle.name
            executor._output_schema = schema_path
        code = executor._stream(prepared, prompt, parser)
    finally:
        if hasattr(executor, "_output_schema"):
            executor._output_schema = ""
        if hasattr(executor, "_json_schema"):
            executor._json_schema = ""
        if hasattr(executor, "_relay_env"):
            executor._relay_env = {}
        if relay_lease is not None:
            try:
                relay_lease.release()
            except Exception:
                pass
        if schema_path:
            try:
                Path(schema_path).unlink(missing_ok=True)
            except OSError:
                pass
    turn = parser.finish()
    if code != 0 or turn.failed:
        raise TaskStoreError(turn.failure_classification or f"{executor_kind}_planner_failed")
    # Usage is reported with the job (tokens when the CLI reports them, otherwise unknown).
    return PlannerOutput(turn.final_text, dict(turn.usage) if turn.usage is not None else None)


@dataclass(frozen=True)
class PlannerOutput:
    text: str
    usage: dict[str, int] | None = None


_RAW_EXCERPT_LIMIT = 2000


def _raw_excerpt(text: str) -> str:
    """First and last 2000 chars of the planner's final text, secret-redacted."""
    redacted = redact_secrets(text or "")
    if len(redacted) <= _RAW_EXCERPT_LIMIT * 2:
        return redacted
    return (redacted[:_RAW_EXCERPT_LIMIT] + "\n...[truncated]...\n"
            + redacted[-_RAW_EXCERPT_LIMIT:])


@dataclass
class PlanJob:
    goal_id: str
    status: str = "RUNNING"  # RUNNING | PLANNED | FAILED
    error: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    planner: dict[str, str] = field(default_factory=dict)
    usage: dict[str, int] | None = None
    raw_excerpt: str = ""
    transient: bool = False
    usage_status: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = {"goal_id": self.goal_id, "status": self.status, "error": self.error,
                "started_at": self.started_at, "finished_at": self.finished_at, "planner": dict(self.planner),
                # A planner run is a model call: unknown usage is reported as unknown, never as zero.
                "usage_status": self.usage_status or ("observed_tokens" if self.usage is not None else "unknown"),
                "token_usage": dict(self.usage) if self.usage is not None else None}
        # Only a failed parse keeps the raw excerpt, so the cause can be diagnosed.
        if self.status == "FAILED" and self.raw_excerpt:
            data["raw_excerpt"] = self.raw_excerpt
        if self.status == "FAILED" and self.transient:
            data["transient"] = True
        return data


_RUNTIME_CODES = frozenset({
    "native_task_temp_unavailable", "planner_path_invalid", "planner_base_invalid",
    "planner_git_failed", "planner_preparation_failed", "planner_identity_invalid",
    "planner_busy", "planner_destination_exists", "planner_head_mismatch",
    "repository_preparation_failed", "repo_dir_required", "repo_dir_invalid",
    "repo_dir_not_a_git_repository", "repo_dir_has_no_HEAD", "base_ref_unresolved",
    "worktree_add_failed", "worktree_head_mismatch", "worktree_must_be_outside_repo_dir",
    "worktree_not_registered",
} | {f"{kind}_{suffix}" for kind in ("codex", "claude_code") for suffix in (
    "cli_missing", "cli_requires_native_executable", "cli_unavailable", "model_id_invalid",
    "sandbox_invalid", "timeout_invalid", "managed_login_unavailable", "process_start_failed",
    "requires_managed_session_binding", "session_unavailable", "relay_requires_lease_provider",
)} | {
    "opencode_cli_missing", "opencode_cli_not_found", "opencode_cli_unavailable",
    "opencode_execution_timeout", "invalid_execution_timeout",
    "opencode_model_id_invalid", "model_id_must_be_string", "model_id_required",
    "model_id_must_not_have_leading_trailing_whitespace", "model_id_too_long",
    "model_id_contains_control_characters", "model_id_contains_invalid_characters",
    "model_id_must_be_provider_model_form", "model_id_contains_whitespace",
    "opencode_transport_kind_invalid", "binding_executor_mismatch",
    "api_key_requires_relay", "lease_provider_required", "lease_id_required", "relay_url_required",
    "api_key_lease_required", "external_session_unavailable", "magpie_unreachable", "opencode_nonzero",
    "binding_disabled", "binding_not_found", "binding_fetch_failed", "binding_identity_mismatch",
    "connection_disabled", "connection_not_found", "connection_fetch_failed", "connection_identity_mismatch",
    "executor_not_operational", "executor_not_found", "executor_fetch_failed", "executor_identity_mismatch",
    "model_control_unavailable", "model_control_url_invalid", "model_control_not_loopback",
    "model_control_invalid_json", "model_control_response_too_large", "subscription_through_gateway_forbidden",
    "auth_method_unsupported", "binding_requires_opencode_executor",
})

_TRANSIENT_PLANNER_CODES = frozenset({
    "no_runnable_model", "pinned_model_unavailable", "api_error_429", "quota_exhausted",
    "provider_quota_limit", "provider_overloaded", "network_provider_failure",
    "upstream_connection", "executor_stalled", "opencode_execution_timeout", "timeout",
    "magpie_unreachable", "model_control_unavailable", "executor_terminated",
    "rate_limit", "transient_overload", "research_campaign_dispatch_busy", "research_dispatch_scope_changed",
})
_TRANSIENT_PLANNER_RE = re.compile(r"(?:429|502|503|529|rate[_ ]limit|quota|overload|timed?[_ ]?out|stalled)", re.IGNORECASE)


def is_transient_planner_error(error: str) -> bool:
    """True when a planner failure reflects transient capacity, network or control unavailability."""
    if not isinstance(error, str) or not error:
        return False
    code = error.removeprefix("agent_planner_error:").split(":", 1)[0].strip()
    if code.lower() in _TRANSIENT_PLANNER_CODES:
        return True
    if error.startswith(("agent_plan_", "unsupported_", "goal_", "artifact_input_")) or code in {
        "planner_base_invalid", "binding_disabled", "subscription_through_gateway_forbidden",
    }:
        return False
    return bool(_TRANSIENT_PLANNER_RE.search(error))


def _runtime_error_code(exc: ExecutorRuntimeError) -> str:
    # Runtime errors have no code attribute: args[0] is a string, sometimes with
    # diagnostic output appended after a colon. Never publish that diagnostic.
    value = exc.args[0] if exc.args and isinstance(exc.args[0], str) else ""
    code = value.split(":", 1)[0]
    return code if code in _RUNTIME_CODES else "ExecutorRuntimeError"


class AgentPlanner:
    """Process-local registry of background planning jobs (one per Goal)."""

    def __init__(self, *, goal_service: Any, roster_resolver: Callable[[str], tuple[str, str]],
                 binding_model: Callable[[str], str], repo_dir_for: Callable[[str], str],
                 runner: Callable[..., Any] = run_planner_cli,
                 workspace_root: str | Path | None = None,
                 binding_context: Callable[[str], tuple[Any, Any]] | None = None,
                 planner_for_goal: Callable[[Any], tuple[str, str]] | None = None) -> None:
        self._goals = goal_service
        self._roster = roster_resolver
        self._planner_for_goal = planner_for_goal
        self._binding_model = binding_model
        self._repo_dir_for = repo_dir_for
        self._runner = runner
        from .run_store import memory_task_workspace_root
        memory_root = memory_task_workspace_root(goal_service.store.db_path)
        self._workspace_root = workspace_root or (
            Path(memory_root) if memory_root
            else Path(goal_service.store.db_path).absolute().parent / "task_workspaces")
        self._binding_context = binding_context
        self._jobs: dict[str, PlanJob] = {}
        self._lock = threading.Lock()

    def status(self, goal_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(goal_id)
            return job.to_dict() if job else {"goal_id": goal_id, "status": "NONE", "error": ""}

    def start(self, goal_id: str, *, expected_revision: int, background: bool = True,
              base_commit: str | None = None,
              fast_path_spec: Mapping[str, Any] | None = None,
              can_dispatch: Callable[[], bool] | None = None) -> dict[str, Any]:
        with ExitStack() as admission:
            admission.enter_context(self._goals.control_store.planning_admission())
            return self._start(goal_id, expected_revision, background, base_commit,
                               fast_path_spec, can_dispatch, admission)

    def _start(self, goal_id: str, expected_revision: int, background: bool, base_commit: str | None,
               fast_path_spec: Mapping[str, Any] | None,
               can_dispatch: Callable[[], bool] | None, admission: ExitStack) -> dict[str, Any]:
        if can_dispatch is not None:
            # Planning records usage separately. A guarded invocation cannot
            # start inside a caller transaction it does not own.
            store = self._goals.store
            with store._lock:
                if store._conn.in_transaction:
                    raise TaskStoreError("guarded_planning_transaction_nested")
            if not can_dispatch():
                raise TaskStoreError("research_campaign_dispatch_closed")
        goal = self._goals.control_store.get_goal(goal_id)
        if goal.revision != expected_revision:
            raise TaskStoreError("goal_revision_mismatch")
        if goal.status not in {"DRAFT", "PLANNED"}:
            raise TaskStoreError("goal_not_plannable")
        if goal.orchestration_mode != "agent_team":
            raise TaskStoreError("agent_planner_requires_agent_team_goal")
        research_base = self._goals.research_source_base(goal)
        if research_base and base_commit is not None and base_commit != research_base:
            raise TaskStoreError("research_goal_source_conflict")
        base_commit = research_base or base_commit
        if fast_path_spec is None and goal.status == "DRAFT" and not research_base:
            resolved_repo: str | None = None
            try:
                resolved_repo = self._repo_dir_for(goal.repository)
            except Exception:
                resolved_repo = None
            fast_path_spec = infer_fast_path_spec(goal, repo_dir=resolved_repo)
        fast_plan = build_fast_path_plan(goal, fast_path_spec=fast_path_spec)
        if fast_plan is not None:
            with self._lock:
                current = self._jobs.get(goal_id)
                if current is not None and current.status == "RUNNING":
                    return current.to_dict()
                now = time.time()
                self._goals.plan(
                    goal.id,
                    expected_revision=goal.revision,
                    expected_artifact_digest=goal.artifact_digest,
                    tasks=fast_plan["tasks"],
                    acceptance_criteria=fast_plan["acceptance_criteria"],
                    can_dispatch=can_dispatch,
                )
                job = PlanJob(
                    goal_id,
                    status="PLANNED",
                    started_at=now,
                    finished_at=now,
                    planner={"executor_kind": "host_fast_path", "binding_ref": "deterministic"},
                    usage={"input_tokens": 0, "output_tokens": 0},
                    usage_status="confirmed_zero",
                )
                self._jobs[goal_id] = job
            self._persist_planning_usage(job, goal, executor_kind="host_fast_path", binding_ref="deterministic")
            return self.status(goal_id)
        executor_kind, binding_ref = (self._planner_for_goal(goal) if self._planner_for_goal is not None
                                      else self._roster("planner"))
        if executor_kind not in {"claude_code", "codex", "opencode"}:
            raise TaskStoreError("agent_planner_requires_native_executor")
        with self._lock:
            current = self._jobs.get(goal_id)
            if current is not None and current.status == "RUNNING":
                return current.to_dict()
            job = PlanJob(goal_id, planner={"executor_kind": executor_kind, "binding_ref": binding_ref})
            self._jobs[goal_id] = job
        # No frozen-goal-base contract is exposed by this GoalRecord. Callers
        # can supply an explicit base without adding a persistent goal field.
        # Pin before dispatch: the source HEAD may move while this job is queued.
        try:
            source = repository_preparation._planner_path(self._repo_dir_for(goal.repository))
            base = "HEAD" if base_commit is None else base_commit
            if not isinstance(base, str) or not base or base.startswith("-"):
                raise ExecutorRuntimeError("planner_base_invalid")
            pinned = repository_preparation._planner_git(source, "rev-parse", "--verify", base + "^{commit}")
        except Exception as exc:
            code = _runtime_error_code(exc) if isinstance(exc, ExecutorRuntimeError) else type(exc).__name__
            with self._lock:
                job.status, job.error, job.finished_at = "FAILED", f"agent_planner_error:{code}", time.time()
            return self.status(goal_id)
        # Keep the reservation through settlement and release of the research
        # dispatch lock, even after the background start call returns.
        def work():
            with worker_stack:
                self._run(job, goal, executor_kind, binding_ref, source, pinned, can_dispatch, worker_stack)

        worker_stack = admission.pop_all()
        if background:
            try:
                threading.Thread(target=work, name=f"agent-plan-{goal_id}", daemon=True).start()
            except BaseException:
                with self._lock:
                    if current is None:
                        self._jobs.pop(goal_id, None)
                    else:
                        self._jobs[goal_id] = current
                worker_stack.close()
                raise
        else:
            work()
        return self.status(goal_id)

    def _run(self, job: PlanJob, goal: Any, executor_kind: str, binding_ref: str,
             source: Path, base_commit: str, can_dispatch: Callable[[], bool] | None,
             dispatch_stack: ExitStack) -> None:
        attempt_id: int | None = None
        try:
            extra: dict[str, Any] = {}
            if executor_kind in {"opencode", "codex", "claude_code"} and self._binding_context is not None:
                params = inspect.signature(self._binding_context).parameters
                resolution, lease_provider = (
                    self._binding_context(binding_ref, executor_kind)
                    if len(params) >= 2 else self._binding_context(binding_ref)
                )
                if resolution is not None:
                    extra["binding_resolution"] = resolution
                if lease_provider is not None:
                    extra["lease_provider"] = lease_provider
            with repository_preparation.planner_worktree(
                    source, self._workspace_root, goal.id, goal.revision, base_commit) as (workspace, _):
                if can_dispatch is not None and not can_dispatch():
                    raise TaskStoreError("research_campaign_dispatch_closed")
                dispatch_lock = getattr(self._goals.control_store, "research_planning_dispatch_lock", None)
                lock_ref = dispatch_stack.enter_context(dispatch_lock(goal.id)) if callable(dispatch_lock) else ""
                # Persist an unknown attempt before calling the model so write/settlement
                # failures never drop a paid planning call from lifecycle coverage.
                attempt_id = self._begin_planning_usage(
                    goal, executor_kind=executor_kind, binding_ref=binding_ref, dispatch_lock_ref=lock_ref,
                )
                model_id = self._binding_model(binding_ref)
                prompt = build_planner_prompt(objective=goal.objective, repository=goal.repository)
                if can_dispatch is not None and not can_dispatch():
                    raise TaskStoreError("research_campaign_dispatch_closed")
                output = self._runner(
                    executor_kind=executor_kind, model_id=model_id, repo_dir=str(workspace), prompt=prompt, **extra)
            if isinstance(output, PlannerOutput):
                text, job.usage = output.text, output.usage
            else:
                text = output
            try:
                plan = extract_plan(text)
            except TaskStoreError:
                # The expensive planner run produced unparseable text; keep a bounded
                # excerpt so the cause can be diagnosed instead of being lost.
                job.raw_excerpt = _raw_excerpt(text)
                raise
            current = self._goals.control_store.get_goal(goal.id)
            # DRAFT -> PLANNED keeps the revision, so also compare status and plan digest:
            # a plan the Owner saved while the planner ran is never overwritten.
            if (current.revision, current.status, current.artifact_digest) != (
                    goal.revision, goal.status, goal.artifact_digest):
                raise TaskStoreError("goal_changed_during_planning")
            self._goals.plan(goal.id, expected_revision=goal.revision, tasks=plan["tasks"],
                             acceptance_criteria=plan["acceptance_criteria"],
                             expected_artifact_digest=goal.artifact_digest, can_dispatch=can_dispatch)
            outcome, error = "PLANNED", ""
        except ExecutorRuntimeError as exc:
            outcome, error = "FAILED", f"agent_planner_error:{_runtime_error_code(exc)}"
        except TaskStoreError as exc:
            outcome, error = "FAILED", redact_secrets(str(exc))[:200]
        except Exception as exc:  # noqa: BLE001 - surface any planner failure as a finite code
            outcome, error = "FAILED", f"agent_planner_error:{type(exc).__name__}"
        transient = outcome == "FAILED" and is_transient_planner_error(error)
        if outcome == "FAILED":
            LOG.warning("agent_planner failed goal=%s binding=%s error=%s transient=%s",
                        goal.id, binding_ref, error, transient)
        with self._lock:
            job.status, job.error, job.finished_at, job.transient = outcome, error, time.time(), transient
        if attempt_id is not None:
            self._finish_planning_usage(attempt_id, job, executor_kind=executor_kind)

    def _begin_planning_usage(
        self, goal: Any, *, executor_kind: str, binding_ref: str, dispatch_lock_ref: str
    ) -> int | None:
        recorder = getattr(getattr(self._goals, "control_store", None), "record_planning_usage", None)
        if not callable(recorder):
            return None
        try:
            attempt_id = recorder(
                goal.id,
                goal_revision=int(getattr(goal, "revision", 1) or 1),
                executor_kind=executor_kind,
                binding_ref=binding_ref,
                status="RUNNING",
                usage_status="unknown",
                usage=None,
                error="",
                wall_seconds=None,
                **({"dispatch_lock_ref": dispatch_lock_ref} if dispatch_lock_ref else {}),
            )
            return int(attempt_id) if attempt_id is not None else None
        except Exception as exc:
            if isinstance(exc, TaskStoreError):
                if str(exc) in {"research_campaign_dispatch_busy", "research_dispatch_scope_changed",
                                "research_planning_outcome_unconfirmed"}:
                    raise
            raise TaskStoreError("planning_usage_persist_failed") from exc

    def _finish_planning_usage(
        self, attempt_id: int, job: PlanJob, *, executor_kind: str
    ) -> None:
        settler = getattr(getattr(self._goals, "control_store", None), "settle_planning_usage", None)
        if not callable(settler):
            return
        usage_status = job.usage_status or ("observed_tokens" if job.usage is not None else "unknown")
        wall = max(0.0, float(job.finished_at - job.started_at)) if job.finished_at >= job.started_at else None
        try:
            settler(
                attempt_id,
                executor_kind=executor_kind,
                status=job.status,
                usage_status=usage_status,
                usage=job.usage,
                error=job.error,
                wall_seconds=wall,
            )
        except Exception as exc:  # noqa: BLE001 - pre-recorded RUNNING/unknown row preserves incomplete coverage
            LOG.warning("failed to settle planning usage attempt=%s goal=%s: %s", attempt_id, job.goal_id, exc)

    def _persist_planning_usage(
        self, job: PlanJob, goal: Any, *, executor_kind: str, binding_ref: str
    ) -> None:
        recorder = getattr(getattr(self._goals, "control_store", None), "record_planning_usage", None)
        if not callable(recorder):
            return
        usage_status = job.usage_status or ("observed_tokens" if job.usage is not None else "unknown")
        wall = max(0.0, float(job.finished_at - job.started_at)) if job.finished_at >= job.started_at else None
        recorder(
            goal.id,
            goal_revision=int(getattr(goal, "revision", 1) or 1),
            executor_kind=executor_kind,
            binding_ref=binding_ref,
            status=job.status,
            usage_status=usage_status,
            usage=job.usage,
            error=job.error,
            wall_seconds=wall,
        )


def infer_fast_path_spec(goal: Any, *, repo_dir: str | Path | None = None) -> dict[str, Any] | None:
    """Infer a deterministic fast-path spec from a clearly scoped DRAFT R1 Goal objective."""
    from fnmatch import fnmatchcase
    from .quick_start import allowed_paths_from_text, checks_from_text, estimate_difficulty
    from .orchestration_selector import fast_path_eligible

    objective = str(getattr(goal, "objective", "") or "").strip()
    if not objective or len(objective) > 4000:
        return None
    allowed_paths = allowed_paths_from_text(objective)
    if not allowed_paths or len(allowed_paths) > 4:
        return None
    root: Path | None = None
    exists: Callable[[str], bool] | None = None
    if repo_dir:
        cand = Path(repo_dir)
        if cand.is_dir():
            root = cand.resolve()

            def _exists(rel: str) -> bool:
                try:
                    target = (root / rel).resolve()
                    return target.is_relative_to(root) and target.is_file()
                except (OSError, ValueError):
                    return False

            exists = _exists
    checks = checks_from_text(objective, exists)
    if not checks:
        return None
    if root is not None and exists is not None:
        for check in checks:
            if check.get("profile_id") == "npm_test":
                if not exists("frontend/package.json"):
                    return None
                continue
            if check.get("profile_id") != "python_pytest":
                continue
            targets = check.get("targets") or ()
            if not targets:
                return None
            wd = str(check.get("working_directory") or ".").strip().strip("/")
            for target in targets:
                rel = f"{wd}/{target}" if wd and wd != "." else str(target)
                rel = rel.replace("\\", "/")
                if not exists(rel) and not any(fnmatchcase(rel, pat) for pat in allowed_paths):
                    return None
    difficulty_info = estimate_difficulty(allowed_paths, checks, objective)
    impl_difficulty = int(difficulty_info["implement"])
    if impl_difficulty > 3 or difficulty_info["signals"]["high_risk"]:
        return None
    eligibility = fast_path_eligible(
        {"difficulty": impl_difficulty},
        changed_paths=allowed_paths,
        difficulty=impl_difficulty,
    )
    if not eligibility["eligible"]:
        return None
    title = str(getattr(goal, "title", "") or "").strip()[:160] or "Scoped R1 task"
    return {
        "title": title,
        "allowed_paths": allowed_paths,
        "validation_checks": checks,
        "difficulty": impl_difficulty,
        "acceptance_criteria": [
            f"{title} passes host functional checks and independent review",
            "Focused tests cover the change and pass; git diff --check is clean",
        ],
    }


def build_fast_path_plan(
    goal: Any,
    *,
    fast_path_spec: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Build a deterministic 2-task implement + review plan for scoped R1 goals (#1267)."""
    import posixpath

    if not isinstance(fast_path_spec, Mapping):
        return None
    raw_paths = fast_path_spec.get("allowed_paths")
    raw_checks = fast_path_spec.get("validation_checks")
    raw_diff = fast_path_spec.get("difficulty")
    if not isinstance(raw_paths, (list, tuple)) or not isinstance(raw_checks, (list, tuple)) or not raw_checks:
        return None
    paths: list[str] = []
    for item in raw_paths:
        if not isinstance(item, str) or not item.strip():
            return None
        cleaned = item.strip().replace("\\", "/")
        if cleaned.startswith("/"):
            return None
        normed = posixpath.normpath(cleaned)
        if normed in {"", "."} or normed.startswith(".."):
            return None
        paths.append(normed)
    if not paths:
        return None
    from .orchestration_selector import fast_path_eligible
    eligibility = fast_path_eligible(
        {"difficulty": raw_diff},
        changed_paths=paths,
        difficulty=raw_diff if type(raw_diff) is int else None,
    )
    if not eligibility["eligible"]:
        return None
    checks = [dict(item) for item in raw_checks if isinstance(item, Mapping)]
    if not checks:
        return None
    title = str(getattr(goal, "title", "") or fast_path_spec.get("title") or "Scoped R1 task").strip()[:160]
    objective = str(getattr(goal, "objective", "") or title).strip()
    kind = str(fast_path_spec.get("kind") or "code")
    criteria = [str(c) for c in (fast_path_spec.get("acceptance_criteria") or (f"{title} passes host functional checks and independent review",))]
    review_difficulty, _ = task_traits({"agent_role": "reviewer"})
    for task in getattr(goal, "tasks", ()):
        difficulty, task_kind = task_traits(task)
        if task_kind == "review" or task.get("agent_role") == "reviewer":
            review_difficulty = max(review_difficulty, difficulty)
    return {
        "plan_source": "fast_path_deterministic",
        "fast_path": eligibility,
        "tasks": [
            {
                "id": "T001",
                "title": f"Implement {title}",
                "instruction": f"{objective}\n\nScoped allowed_paths: {', '.join(paths)}",
                "difficulty": int(raw_diff),
                "kind": kind,
                "dependencies": [],
                "allowed_paths": paths,
                "validation_checks": checks,
            },
            {
                "id": "T002",
                "title": f"Review {title}",
                "instruction": "Perform independent review of T001 against the repository diff and host functional check evidence.",
                "agent_role": "reviewer",
                "difficulty": review_difficulty,
                "kind": "review",
                "dependencies": ["T001"],
                "artifact_input": {"plan_task_id": "T001"},
                "validation_checks": checks,
            },
        ],
        "acceptance_criteria": criteria,
    }


def planner_status_payload(planner: AgentPlanner | None, goal_id: str) -> Mapping[str, Any]:
    if planner is None:
        return {"goal_id": goal_id, "status": "UNAVAILABLE", "error": "agent_planner_unavailable"}
    return planner.status(goal_id)
