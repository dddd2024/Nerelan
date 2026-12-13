"""One sentence -> planned Goals and an Owner window request (one-step start, steps 3-4).

The Owner writes one line in the input box, for example "修复 #1350、#1285，跑一天".
This module turns it into Goals ready for an Owner window and the window request a
preset describes. It creates and plans Goals only: approval, launch and activation
stay with the Owner window admission and its host-side confirmation.

Every Goal is an ``agent_team`` Goal with no pinned binding, so launch routes each
task inside the confirmed pool (a routed ``single`` Goal gets no binding; that was
the 2026-11-08 BLOCKED window). Issue text is data: it becomes the Goal objective
the executor reads, never an instruction to this host.

Presets follow the Owner decision of 2026-11-09 (ONE_STEP_START_PLAN section 4).
An optional ``owner_window_presets.json`` next to the task store may change the
numbers; the store's hard ceilings still apply at admission.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from fnmatch import fnmatchcase
from typing import Any

from .artifact_handoff import published_plan_tasks
from .landing_loop import R2_PATH_PATTERNS
from .control_store import OWNER_LANDING_CAPABILITY, OWNER_WINDOW_CAPABILITIES, OWNER_WINDOW_MAX_GOALS
from .model_router import task_traits
from .run_store import TaskStoreError

MAX_ISSUE_BODY_CHARS = 12_000
# A local project has no Issue to carry its spec, so typed text gets the same bound (#1926).
MAX_TEXT_CHARS = MAX_ISSUE_BODY_CHARS
CAPABILITIES = ("execute_task", "resume_task", "reconcile_task", "validate_task", "open_draft_pr")

PRESETS: dict[str, dict[str, Any]] = {
    "continuous": {"label": "持续运行", "hours": 0, "max_concurrent": 3, "max_retries": 2,
                   "max_token_units": 0, "continuous": True},
    "trial": {"label": "试跑", "hours": 2, "max_concurrent": 1, "max_retries": 1, "max_token_units": 300_000},
    "day": {"label": "一天", "hours": 24, "max_concurrent": 1, "max_retries": 2, "max_token_units": 2_000_000},
    "week": {"label": "一周", "hours": 168, "max_concurrent": 2, "max_retries": 2, "max_token_units": 10_000_000},
}
DEFAULT_PRESET = "continuous"
REVIEW_DIFFICULTY, _ = task_traits({"agent_role": "reviewer"})
_PRESET_KEYS = ("hours", "max_concurrent", "max_retries", "max_token_units")

_ISSUE_URL = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(\d{1,7})\b")
_ISSUE_NUMBER = re.compile(r"(?<![\w/&])#(\d{1,7})\b")
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# A local or directory project has no GitHub Issue to read, so its identity
# carries the project namespace (``project_workspaces.json`` uses it today).
_LOCAL_PROJECT_PREFIXES = ("local/", "dir/")
_LOCAL_PROJECT_MODES = frozenset({"local", "directory"})
_PYTEST_TARGET = re.compile(r"(?<![\w/.-])(tests/[A-Za-z0-9_./-]+\.py)\b")
_FRONTEND_TESTS = re.compile(r"npm (?:--prefix frontend )?test|vitest|frontend/tests?/", re.I)
_PYTHON_SOURCE = re.compile(r"(?<![\w/.-])((?:[A-Za-z0-9_]+/)+[A-Za-z0-9_]+\.py)\b")
_FRONTEND_SOURCE = re.compile(r"(?<![\w/.-])frontend/src/[A-Za-z0-9_./-]+\.tsx?\b")
_SCOPE_PATH = re.compile(r"(?:[A-Za-z0-9_.-]+/)*(?:\*\*|[A-Za-z0-9_-][A-Za-z0-9_.-]*\.[A-Za-z0-9]{1,8})")
_ONLY_TOUCH = re.compile(r"^Only (?:touch|change|modify) ((?:`[^`\n]+`(?:,\s*(?:and\s+)?|\s+and\s+)?)+)\.(?=\s|$)",
                         re.M | re.I)
UNPUBLISHABLE = "no_functional_checks"
MAX_TARGETS = 16
_PRESET_HINTS = (
    ("week", re.compile(r"一周|7\s*天|七天|week", re.I)),
    ("trial", re.compile(r"试跑|试一下|两小时|2\s*小时|trial", re.I)),
    ("day", re.compile(r"一天|24\s*小时|整天|day", re.I)),
)

ACCEPTANCE = (
    "The change resolves {subject} as its Acceptance/Ask section describes",
    "Focused tests cover the change and pass; git diff --check is clean",
    "No governance, workflow, landing_review.py or dependency file changes",
)


def presets(state_dir: str | Path | None = None) -> dict[str, dict[str, Any]]:
    merged = {name: dict(values) for name, values in PRESETS.items()}
    path = Path(state_dir) / "owner_window_presets.json" if state_dir else None
    if path is None or not path.is_file():
        return merged
    try:
        overrides = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TaskStoreError("owner_window_presets_invalid") from exc
    if not isinstance(overrides, dict):
        raise TaskStoreError("owner_window_presets_invalid")
    for name, values in overrides.items():
        if name not in merged or not isinstance(values, dict):
            raise TaskStoreError("owner_window_presets_invalid")
        for key, value in values.items():
            if key not in _PRESET_KEYS or isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise TaskStoreError("owner_window_presets_invalid")
            merged[name][key] = value
    return merged


def window_request(preset: Mapping[str, Any], goal_ids: list[str], *, tasks: int) -> dict[str, Any]:
    continuous = preset.get("continuous") is True
    capabilities = [c for c in CAPABILITIES if c in OWNER_WINDOW_CAPABILITIES]
    if continuous:
        capabilities.append(OWNER_LANDING_CAPABILITY)
    return {"goal_ids": goal_ids, "hours": float(preset["hours"]),
            **({"continuous": True} if continuous else {}),
            "max_tasks": 0 if continuous else max(tasks, 1) * (1 + int(preset["max_retries"])),
            "max_concurrent": int(preset["max_concurrent"]), "max_retries": int(preset["max_retries"]),
            "capabilities": capabilities,
            "max_token_units": int(preset["max_token_units"]), "max_cost_micro_units": 0}


def _registry_paths(state_dir: str | Path | None = None) -> list[Path]:
    """The project registries a host may own: the configured one, then the state dir."""
    paths: list[Path] = []
    configured = str(os.environ.get("REVERSE_AGENT_PROJECT_REGISTRY", "")).strip()
    if configured:
        paths.append(Path(configured))
    if state_dir:
        paths.append(Path(state_dir) / "project_workspaces.json")
    return paths


def registered_project_mode(repository: str, *, state_dir: str | Path | None = None) -> str:
    """The registered mode of a project workspace, or ``""`` when it is not registered."""
    from .repository_workspace import (
        RepositoryWorkspaceError,
        load_project_workspaces,
        normalize_repository_identity,
    )
    try:
        repo_id = normalize_repository_identity(repository)
    except ValueError:
        return ""
    for path in _registry_paths(state_dir):
        try:
            entries = load_project_workspaces(path)
        except (RepositoryWorkspaceError, OSError):
            continue
        entry = entries.get(repo_id)
        if entry is not None:
            return entry.mode
    return ""


def is_local_project(repository: str, *, state_dir: str | Path | None = None) -> bool:
    """True when the target is a local or directory project, not a GitHub repository (#1936).

    A registered project workspace is authoritative; an unregistered target falls back to
    the project namespace its name carries (``local/`` or ``dir/``).
    """
    mode = registered_project_mode(repository, state_dir=state_dir)
    if mode:
        return mode in _LOCAL_PROJECT_MODES
    return str(repository or "").lower().startswith(_LOCAL_PROJECT_PREFIXES)


def parse(text: str, repository: str, *, local_project: bool | None = None) -> dict[str, Any]:
    text = str(text or "").strip()
    if not text or len(text) > MAX_TEXT_CHARS:
        raise TaskStoreError("quick_start_text_invalid")
    if not _REPOSITORY.fullmatch(repository or ""):
        raise TaskStoreError("quick_start_repository_invalid")
    if local_project is None:
        local_project = is_local_project(repository)
    issues: list[tuple[str, int]] = []
    for repo, number in _ISSUE_URL.findall(text):
        issues.append((repo, int(number)))
    if not local_project:
        # A bare #N names an Issue of the target repository; a local project has none (#1936).
        for number in _ISSUE_NUMBER.findall(_ISSUE_URL.sub(" ", text)):
            issues.append((repository, int(number)))
    issues = list(dict.fromkeys(issues))
    if any(repo.lower() != repository.lower() for repo, _ in issues):
        raise TaskStoreError("quick_start_issue_outside_repository")
    if len(issues) > OWNER_WINDOW_MAX_GOALS:
        raise TaskStoreError("quick_start_too_many_issues")
    preset = next((name for name, hint in _PRESET_HINTS if hint.search(text)), DEFAULT_PRESET)
    return {"text": text, "repository": repository, "issues": [number for _, number in issues], "preset": preset}


def gh_issue_reader(repository: str, number: int) -> dict[str, Any]:
    result = subprocess.run(
        ["gh", "issue", "view", str(number), "--repo", repository, "--json", "number,title,body,state,url"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    if result.returncode != 0:
        raise TaskStoreError(f"quick_start_issue_unreadable:{number}")
    try:
        raw = json.loads(result.stdout)
    except ValueError as exc:
        raise TaskStoreError(f"quick_start_issue_unreadable:{number}") from exc
    return {"number": int(raw.get("number", number)), "title": str(raw.get("title", "")),
            "body": str(raw.get("body", "")), "state": str(raw.get("state", "")), "url": str(raw.get("url", ""))}


def _covering_tests(source: str) -> list[str]:
    parts = source.split("/")
    if parts[0] == "tests" or parts[-1].startswith("test_") or parts[-1] == "__init__.py" or len(parts) < 2:
        return []
    module, packages = parts[-1][:-3], parts[1:-1]
    folder = "/".join(["tests", *packages])
    names = [f"{folder}/test_{module}.py", f"tests/test_{module}.py"]
    if packages:
        names += [f"{folder}/test_{packages[-1]}.py", f"tests/test_{packages[-1]}.py"]
    return list(dict.fromkeys(names))


def _real_path(target: str) -> bool:
    """A placeholder such as tests/ + three dots + .py, or a .. segment, is never a check (#1926)."""
    parts = target.split("/")
    return not any(set(part) <= {"."} for part in [*parts[:-1], parts[-1][:-len(".py")]])


def checks_from_text(text: str, exists: Callable[[str], bool] | None = None) -> list[dict[str, Any]]:
    text = text or ""
    targets = list(dict.fromkeys(t for t in _PYTEST_TARGET.findall(text) if _real_path(t)))[:MAX_TARGETS]
    frontend = bool(_FRONTEND_TESTS.search(text))
    if not targets and not frontend and exists is not None:
        for source in dict.fromkeys(_PYTHON_SOURCE.findall(text)):
            found = next((name for name in _covering_tests(source) if exists(name)), None)
            if found and found not in targets:
                targets.append(found)
        targets = targets[:MAX_TARGETS]
        frontend = bool(_FRONTEND_SOURCE.search(text)) and exists("frontend/package.json")
    checks: list[dict[str, Any]] = []
    if targets:
        checks.append({"profile_id": "python_pytest", "working_directory": ".", "targets": targets})
    if frontend:
        checks.append({"profile_id": "npm_test", "working_directory": "frontend"})
    return checks


def allowed_paths_from_text(text: str) -> list[str]:
    from .functional_validation import normalize_allowed_paths
    found = _ONLY_TOUCH.findall(re.sub(r"^(```|~~~).*?(?:^\1|\Z)", "", text or "", flags=re.M | re.S))
    if len(found) != 1:
        return []
    paths = re.findall(r"`([^`\n]+)`", found[0])
    if not all(_SCOPE_PATH.fullmatch(path) for path in paths):
        return []
    try:
        return list(normalize_allowed_paths(paths))
    except TaskStoreError:
        return []


def workspace_files(repository: str) -> Callable[[str], bool] | None:
    from .repository_workspace import RepositoryWorkspaceError, resolve_repository_workspace
    try:
        root = resolve_repository_workspace(repository).repo_dir
    except (RepositoryWorkspaceError, ValueError, OSError):
        return None

    def exists(name: str) -> bool:
        path = (root / name).resolve()
        return path.is_relative_to(root) and path.is_file()
    return exists


def task_verifiability(
    checks: list[dict[str, Any]] | tuple[Mapping[str, Any], ...],
    allowed_paths: list[str] | tuple[str, ...] | None = None,
    *,
    risk_tier: str = "R1",
) -> str:
    """Explicitly classify how strongly automated checks & scope verify a task (#1507)."""
    has_checks = bool(checks)
    has_scope = bool(allowed_paths)
    tier = str(risk_tier or "R1").upper()
    if tier in {"R2", "R3"}:
        return "medium" if (has_checks and has_scope) else "low"
    if has_checks and has_scope:
        return "high"
    if has_checks:
        return "medium"
    return "low"


def estimate_difficulty(allowed_paths: list[str] | None, checks: list[dict[str, Any]], body: str = "") -> dict[str, Any]:
    paths = list(allowed_paths or [])
    body_text = body or ""
    body_paths = _SCOPE_PATH.findall(body_text)
    high_risk_paths = list(dict.fromkeys(paths + body_paths))
    high_risk = any(fnmatchcase(path, pattern) for path in high_risk_paths for pattern in R2_PATH_PATTERNS)
    check_file_count = sum(len(check.get("targets", [])) for check in checks)
    source_path_count = len(paths)
    signals = {"has_allowed_paths": bool(paths), "allowed_path_count": len(paths),
               "source_path_count": source_path_count, "check_file_count": check_file_count,
               "body_length": len(body_text), "high_risk": high_risk}
    if not paths:
        implement, review = 3, REVIEW_DIFFICULTY
    elif high_risk or source_path_count > 5:
        implement, review = 4, 4 if high_risk else max(3, 4)
    elif len(paths) <= 2 and check_file_count <= 2 and len(body_text) < 2500:
        implement, review = 2, 3
    else:
        implement = 3
        review = max(3, implement)
    return {"implement": implement, "review": review, "signals": signals}


def team_tasks(label: str, checks: list[dict[str, Any]], allowed_paths: list[str] | None = None,
               body: str = "", *, risk_tier: str = "R1") -> list[dict[str, Any]]:
    difficulty = estimate_difficulty(allowed_paths, checks, body)
    effective_tier = "R2" if (risk_tier == "R1" and difficulty["signals"]["high_risk"]) else risk_tier
    verifiability = task_verifiability(checks, allowed_paths, risk_tier=effective_tier)
    implement = {"id": "implement", "title": f"Implement {label}",
                 "instruction": "Follow the Goal objective and its scope rules.", "kind": "code",
                 "difficulty": difficulty["implement"], "difficulty_signals": difficulty["signals"],
                 "verifiability": verifiability, "change_risk": effective_tier}
    if not checks:
        return [implement]
    implement["validation_checks"] = checks
    if allowed_paths:
        implement["allowed_paths"] = allowed_paths
    review = {"id": "review", "title": f"Review {label}", "kind": "review", "agent_role": "reviewer",
              "difficulty": difficulty["review"], "difficulty_signals": difficulty["signals"], "dependencies": ["implement"],
              "artifact_input": {"plan_task_id": "implement"}, "validation_checks": checks,
              "verifiability": verifiability, "change_risk": effective_tier,
              "instruction": ("Review the implementation against the Goal objective: correctness, the "
                              "tests it names, and the scope rules. Do not modify files.")}
    return [implement, review]


class QuickStart:
    """Creates and plans the Goals one sentence asks for. Creates no window."""

    def __init__(self, goal_service: Any, *, issue_reader: Callable[[str, int], Mapping[str, Any]] = gh_issue_reader,
                 state_dir: str | Path | None = None,
                 files: Callable[[str], Callable[[str], bool] | None] = workspace_files) -> None:
        self._goals = goal_service
        self._read_issue = issue_reader
        self._state_dir = state_dir
        self._files = files

    def _local_project(self, repository: str) -> bool:
        """A local or directory project has no GitHub Issue, so #N stays plain text (#1936)."""
        return is_local_project(repository, state_dir=self._state_dir)

    def draft(self, text: str, repository: str, *, preset: str = "",
              pin: tuple[str, str] | None = None) -> dict[str, Any]:
        """Draft Goals from text or Issue numbers.

        ``pin`` is ``(executor_kind, binding_ref)``: every task of the drafted Goals then
        runs on that one binding (``GoalService._task_route``), e.g. to exercise one route.
        """
        request = parse(text, repository, local_project=self._local_project(repository))
        options = presets(self._state_dir)
        chosen = preset or request["preset"]
        if chosen not in options:
            raise TaskStoreError("quick_start_preset_invalid")
        exists = self._files(repository)
        specs = ([self._issue_spec(repository, number, exists) for number in request["issues"]]
                 or [self._text_spec(request["text"], exists)])
        goals = [self._planned(repository, spec, pin) for spec in specs]
        tasks = sum(len(goal.tasks) for goal in goals)
        drafted = []
        for goal in goals:
            publishes = bool(published_plan_tasks(goal.tasks))
            drafted.append({"id": goal.id, "title": goal.title, "status": goal.status, "tasks": list(goal.tasks),
                            "publishes_draft_pr": publishes, "publication_blocked": "" if publishes else UNPUBLISHABLE})
        warnings = [f"{UNPUBLISHABLE}:{goal['id']}" for goal in drafted if not goal["publishes_draft_pr"]]
        return {"goals": drafted, "warnings": warnings, "preset": chosen, "presets": options,
                "request": window_request(options[chosen], [goal.id for goal in goals], tasks=tasks)}

    def _issue_spec(self, repository: str, number: int, exists: Callable[[str], bool] | None = None) -> dict[str, Any]:
        issue = self._read_issue(repository, number)
        if str(issue.get("state", "")).upper() != "OPEN":
            raise TaskStoreError(f"quick_start_issue_not_open:{number}")
        url = issue.get("url") or f"https://github.com/{repository}/issues/{number}"
        title = f"#{number} {issue.get('title', '')}".strip()
        body = str(issue.get("body", ""))[:MAX_ISSUE_BODY_CHARS]
        return {"key": f"issue-{number}", "title": title[:200], "subject": url,
                "objective": f"Resolve {url}\n\n# {issue.get('title', '')}\n\n{body}".strip(),
                "checks": checks_from_text(body, exists), "allowed_paths": allowed_paths_from_text(body), "body": body}

    @staticmethod
    def _text_spec(text: str, exists: Callable[[str], bool] | None = None) -> dict[str, Any]:
        """Typed text is the spec of a request with no Issue, e.g. a local project (#1926)."""
        checks = checks_from_text(text, exists)
        if exists is not None:
            # Only a test that is really in the workspace is a check for a typed request.
            for check in checks:
                if "targets" in check:
                    check["targets"] = [target for target in check["targets"] if exists(target)]
            checks = [check for check in checks if check.get("targets", True)]
        return {"key": "text", "title": text.splitlines()[0][:200], "subject": "the request", "objective": text,
                "checks": checks, "allowed_paths": allowed_paths_from_text(text), "body": text}

    def _planned(self, repository: str, spec: Mapping[str, str], pin: tuple[str, str] | None = None) -> Any:
        executor_kind, binding_ref = pin or ("opencode", "")
        # A pinned draft is its own Goal; an unpinned one keeps its existing idempotency key.
        keyed = spec["objective"] + ("|" + binding_ref if binding_ref else "")
        digest = hashlib.sha256(keyed.encode("utf-8")).hexdigest()[:16]
        for attempt in range(1, 21):
            goal = self._goals.create({"title": spec["title"], "objective": spec["objective"], "repository": repository,
                                       "idempotency_key": f"quick-start:{repository}:{spec['key']}:{digest}:{attempt}",
                                       "executor_kind": executor_kind, "binding_ref": binding_ref,
                                       "orchestration_mode": "agent_team"})
            if goal.status in {"DRAFT", "PLANNED"} and not goal.window_id:
                break
        else:
            raise TaskStoreError("quick_start_too_many_attempts")
        if goal.status == "PLANNED":
            return goal
        label = spec["title"].split(" ", 1)[0] if spec["key"].startswith("issue-") else "the request"
        return self._goals.plan(goal.id, expected_revision=goal.revision,
                                acceptance_criteria=[line.format(subject=spec["subject"]) for line in ACCEPTANCE],
                                tasks=team_tasks(label, spec.get("checks") or [], spec.get("allowed_paths") or [],
                                                  spec.get("body", ""))).goal
