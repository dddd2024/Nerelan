"""Structured GitHub adapter for Platform V1 live-evidence collection.

F22: Replaces unsupported ``gh pr checks --json ... detail`` with
``gh run list --commit <exact-head> --json ...`` which provides structured
exact-head workflow run data including ``workflowName``, ``event``,
``headSha``, ``status``, and ``conclusion``.

F23: Required runs are modeled as canonical ``(workflowName, event)`` keys.
The job ``name`` (e.g. ``baseline``) is never confused with the workflow
name (e.g. ``CI``). Push and pull_request State Gate runs remain distinct.

F24: Strict success — ``status=completed`` AND ``conclusion=success``.
Empty conclusion never passes. Pending, queued, in_progress, skipped,
cancelled, neutral, stale, timed_out, action_required, unknown, and
failure all block.

The adapter is injectable so provider-free tests can use
:class:`FakeGitHubAdapter` without network access.
"""

from __future__ import annotations

import json
import subprocess
from typing import Any, Protocol, Sequence


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class GitHubAdapterError(Exception):
    """Raised when GitHub API/CLI collection fails."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}:{detail}" if detail else code)


# ---------------------------------------------------------------------------
# Canonical workflow/event key mapping
# ---------------------------------------------------------------------------

# Maps (workflowName, event) to the composite name used in required_workflows.
# F23: Do not manufacture composite names inside observed GitHub facts;
# this mapping is only used to bridge observed runs to the required_workflows
# list format used by ExecutionEvidence.
_KEY_TO_COMPOSITE_NAME: dict[tuple[str, str], str] = {
    ("CI", "pull_request"): "CI",
    ("Decision Preflight", "pull_request"): "Decision Preflight",
    ("State Gate", "pull_request"): "State Gate (pull_request)",
    ("State Gate", "push"): "State Gate (push)",
}

# Reverse mapping: composite name → (workflowName, event)
_COMPOSITE_NAME_TO_KEY: dict[str, tuple[str, str]] = {
    v: k for k, v in _KEY_TO_COMPOSITE_NAME.items()
}

# Non-success conclusions that fail closed. F24.
_REJECTED_CONCLUSIONS = frozenset({
    "PENDING",
    "QUEUED",
    "IN_PROGRESS",
    "SKIPPED",
    "CANCELLED",
    "UNKNOWN",
    "FAILURE",
    "TIMED_OUT",
    "ACTION_REQUIRED",
    "STALE",
    "NEUTRAL",
    "",  # empty conclusion never passes
})

# Non-completed statuses that fail closed.
_REJECTED_STATUSES = frozenset({
    "PENDING",
    "QUEUED",
    "IN_PROGRESS",
    "SKIPPED",
    "CANCELLED",
    "UNKNOWN",
    "STALE",
    "TIMED_OUT",
    "ACTION_REQUIRED",
    "NEUTRAL",
})


def composite_name(workflow_name: str, event: str) -> str:
    """Map (workflowName, event) to composite name for required_workflows."""

    return _KEY_TO_COMPOSITE_NAME.get(
        (workflow_name, event),
        f"{workflow_name} ({event})",
    )


# ---------------------------------------------------------------------------
# WorkflowRun — observed GitHub Actions run
# ---------------------------------------------------------------------------

class WorkflowRun:
    """A single GitHub Actions workflow run observation.

    F22/F23: Preserves the real ``workflow_name`` (e.g. ``CI``,
    ``Decision Preflight``, ``State Gate``) and ``event`` (e.g.
    ``pull_request``, ``push``) from ``gh run list``. The job ``name``
    (e.g. ``baseline``) is NOT used as the workflow identifier.
    """

    __slots__ = (
        "workflow_name",
        "event",
        "run_id",
        "head_sha",
        "head_branch",
        "status",
        "conclusion",
        "workflow_id",
        "attempt",
    )

    def __init__(
        self,
        *,
        workflow_name: str,
        event: str,
        run_id: str,
        head_sha: str,
        head_branch: str = "",
        status: str = "",
        conclusion: str = "",
        workflow_id: str = "",
        attempt: int = 0,
    ) -> None:
        self.workflow_name = workflow_name
        self.event = event
        self.run_id = str(run_id)
        self.head_sha = head_sha
        self.head_branch = head_branch
        self.status = status.upper()
        self.conclusion = conclusion.upper()
        self.workflow_id = str(workflow_id)
        self.attempt = int(attempt)

    @property
    def composite_name(self) -> str:
        """Composite name for comparison with required_workflows."""

        return composite_name(self.workflow_name, self.event)

    @property
    def key(self) -> tuple[str, str]:
        """Canonical (workflowName, event) key."""

        return (self.workflow_name, self.event)

    @property
    def is_success(self) -> bool:
        """F24: True only when status=completed AND conclusion=success."""

        return self.status == "COMPLETED" and self.conclusion == "SUCCESS"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.composite_name,
            "workflow_name": self.workflow_name,
            "event": self.event,
            "run_id": self.run_id,
            "head_sha": self.head_sha,
            "head_branch": self.head_branch,
            "status": self.status,
            "conclusion": self.conclusion,
            "workflow_id": self.workflow_id,
            "attempt": self.attempt,
        }

    def __repr__(self) -> str:
        return (
            f"WorkflowRun(workflow_name={self.workflow_name!r}, "
            f"event={self.event!r}, run_id={self.run_id!r}, "
            f"head_sha={self.head_sha!r}, status={self.status!r}, "
            f"conclusion={self.conclusion!r})"
        )


class Repository:
    """Sanitized GitHub repository metadata for display/selection.

    Contains ONLY product-need fields. No token, credential, auth header,
    environment variable, or raw ``gh auth`` output may enter this structure.
    """

    __slots__ = ("full_name", "html_url", "is_private", "default_branch")

    def __init__(
        self,
        *,
        full_name: str,
        html_url: str,
        is_private: bool = False,
        default_branch: str = "",
    ) -> None:
        self.full_name = full_name
        self.html_url = html_url
        self.is_private = bool(is_private)
        self.default_branch = default_branch

    @property
    def visibility(self) -> str:
        return "private" if self.is_private else "public"

    def to_dict(self) -> dict[str, Any]:
        return {
            "full_name": self.full_name,
            "html_url": self.html_url,
            "is_private": self.is_private,
            "visibility": self.visibility,
            "default_branch": self.default_branch,
        }

    def __repr__(self) -> str:
        return (
            f"Repository(full_name={self.full_name!r}, "
            f"html_url={self.html_url!r}, "
            f"is_private={self.is_private!r}, "
            f"default_branch={self.default_branch!r})"
        )


# Backward-compatible alias
WorkflowCheck = WorkflowRun


# ---------------------------------------------------------------------------
# Adapter protocol
# ---------------------------------------------------------------------------

class GitHubAdapter(Protocol):
    """Injectable GitHub adapter protocol."""

    def get_workflow_runs(
        self,
        repository: str,
        exact_head_sha: str,
    ) -> tuple[WorkflowRun, ...]:
        """Return workflow runs for the exact head SHA.

        Raises :class:`GitHubAdapterError` on any failure.
        """
        ...

    def discover_repositories(self) -> tuple[Repository, ...]:
        """Return sanitized repository metadata for the authenticated user.

        Raises :class:`GitHubAdapterError` on any failure.
        """
        ...


# ---------------------------------------------------------------------------
# Live adapter — uses ``gh run list --commit``
# ---------------------------------------------------------------------------

class LiveGitHubAdapter:
    """Production GitHub adapter using ``gh run list --commit``.

    F22: Uses structured JSON output from ``gh run list`` which provides
    ``workflowName``, ``event``, ``headSha``, ``status``, ``conclusion``,
    ``databaseId``, and ``workflowDatabaseId`` — all structured fields.

    F23: Does NOT use ``gh pr checks`` (which has unsupported fields and
    confuses job name with workflow name).
    """

    # Fields requested from gh run list — all supported structured fields.
    _JSON_FIELDS = (
        "attempt,conclusion,databaseId,event,headBranch,headSha,"
        "name,status,workflowDatabaseId,workflowName"
    )

    def get_workflow_runs(
        self,
        repository: str,
        exact_head_sha: str,
    ) -> tuple[WorkflowRun, ...]:
        result = subprocess.run(
            [
                "gh", "run", "list",
                "--repo", repository,
                "--commit", exact_head_sha,
                "--json", self._JSON_FIELDS,
                "--limit", "50",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        if result.returncode != 0:
            raise GitHubAdapterError(
                "gh_run_list_failed",
                f"exit={result.returncode}",
            )
        try:
            raw_runs = json.loads(result.stdout) if result.stdout.strip() else []
        except json.JSONDecodeError as exc:
            raise GitHubAdapterError("gh_run_list_json_parse_failed", str(exc))

        runs: list[WorkflowRun] = []
        for raw in raw_runs:
            if not isinstance(raw, dict):
                continue
            workflow_name = str(raw.get("workflowName", ""))
            if not workflow_name:
                continue
            event = str(raw.get("event", ""))
            if not event:
                continue
            runs.append(WorkflowRun(
                workflow_name=workflow_name,
                event=event,
                run_id=str(raw.get("databaseId", "")),
                head_sha=str(raw.get("headSha", "")),
                head_branch=str(raw.get("headBranch", "")),
                status=str(raw.get("status", "")),
                conclusion=str(raw.get("conclusion", "")),
                workflow_id=str(raw.get("workflowDatabaseId", "")),
                attempt=int(raw.get("attempt", 0)),
            ))
        return tuple(runs)

    # Backward-compatible alias for existing callers
    def get_pr_checks(
        self,
        pr_number: int,
        repository: str,
        expected_head_sha: str,
    ) -> tuple[WorkflowRun, ...]:
        """DEPRECATED alias for :meth:`get_workflow_runs`.

        F22: The ``pr_number`` parameter is ignored. Workflow runs are
        queried by exact head SHA, not by PR number.
        """

        return self.get_workflow_runs(repository, expected_head_sha)

    def discover_repositories(self) -> tuple[Repository, ...]:
        """Query the authenticated user's repositories via ``gh api``.

        Returns ONLY sanitized metadata: full_name, html_url, is_private,
        and default_branch. No token, credential, auth header, environment
        dump, or raw ``gh auth`` output is returned.

        Fail-closed on non-zero exit or malformed JSON.
        """

        result = subprocess.run(
            [
                "gh", "api",
                "user/repos?affiliation=owner,collaborator,organization_member"
                "&sort=updated&per_page=20",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        if result.returncode != 0:
            raise GitHubAdapterError(
                "gh_repo_list_failed",
                f"exit={result.returncode}",
            )
        try:
            raw_repos = json.loads(result.stdout) if result.stdout.strip() else []
        except json.JSONDecodeError as exc:
            raise GitHubAdapterError(
                "gh_repo_list_json_parse_failed", str(exc)
            )
        if not isinstance(raw_repos, list):
            raise GitHubAdapterError(
                "gh_repo_list_malformed_output",
                f"expected list, got {type(raw_repos).__name__}",
            )

        repos: list[Repository] = []
        for raw in raw_repos:
            if not isinstance(raw, dict):
                continue
            full_name = str(raw.get("full_name", "")).strip()
            html_url = str(raw.get("html_url", "")).strip()
            if not full_name:
                continue
            is_private_val = raw.get("private", False)
            if isinstance(is_private_val, str):
                is_private_val = is_private_val.lower() in ("true", "1", "yes")
            default_branch = str(raw.get("default_branch", "")).strip()
            repos.append(Repository(
                full_name=full_name,
                html_url=html_url,
                is_private=bool(is_private_val),
                default_branch=default_branch,
            ))
        return tuple(repos)


# ---------------------------------------------------------------------------
# Fake adapter for tests
# ---------------------------------------------------------------------------

class FakeGitHubAdapter:
    """Fake GitHub adapter for provider-free tests."""

    def __init__(
        self,
        runs: Sequence[WorkflowRun] | None = None,
        *,
        fail_with: GitHubAdapterError | None = None,
        repositories: Sequence[Repository] | None = None,
    ) -> None:
        self._runs = tuple(runs) if runs else ()
        self._fail_with = fail_with
        self.call_count = 0
        self._repositories = tuple(repositories) if repositories else ()

    def get_workflow_runs(
        self,
        repository: str,
        exact_head_sha: str,
    ) -> tuple[WorkflowRun, ...]:
        self.call_count += 1
        if self._fail_with is not None:
            raise self._fail_with
        # Filter to exact head SHA — preserve observed head_sha, don't overwrite
        return tuple(r for r in self._runs if r.head_sha == exact_head_sha)

    # Backward-compatible alias
    def get_pr_checks(
        self,
        pr_number: int,
        repository: str,
        expected_head_sha: str,
    ) -> tuple[WorkflowRun, ...]:
        return self.get_workflow_runs(repository, expected_head_sha)

    def discover_repositories(self) -> tuple[Repository, ...]:
        self.call_count += 1
        if self._fail_with is not None:
            raise self._fail_with
        return self._repositories


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------

def validate_workflow_observations(
    observed: tuple[WorkflowRun, ...],
    required_workflows: tuple[str, ...],
    expected_head_sha: str,
) -> tuple[list[str], list[str]]:
    """Validate observed workflow runs against required set.

    F22/F23/F24: Returns (blocking_reasons, info_messages).

    Required workflows are composite names (e.g. ``State Gate (push)``).
    Observed runs are matched by their composite_name property, which maps
    (workflowName, event) to the composite name.

    Blocking reasons include:
    - wrong head SHA (runs not matching expected_head_sha)
    - missing required workflows
    - duplicate runs for the same required key
    - extra unexpected workflows
    - any non-success status/conclusion (F24: strict success required)
    - empty conclusion (F24: never passes)
    """

    blocking: list[str] = []
    info: list[str] = []

    if not observed:
        blocking.append("no_workflow_observations")
        return blocking, info

    # F22: Check for wrong head SHA — observed head_sha is read from GitHub,
    # not assigned from expected_head_sha.
    for run in observed:
        if run.head_sha != expected_head_sha:
            blocking.append(
                f"wrong_head_workflow:{run.workflow_name}/{run.event}:"
                f"head={run.head_sha}:expected={expected_head_sha}"
            )

    # Map composite names to runs
    runs_by_composite: dict[str, list[WorkflowRun]] = {}
    for run in observed:
        comp = run.composite_name
        runs_by_composite.setdefault(comp, []).append(run)

    # Check for duplicate runs per required key
    for comp, runs in runs_by_composite.items():
        if len(runs) > 1:
            blocking.append(f"duplicate_workflow:{comp}:count={len(runs)}")

    # Check observed set matches required set exactly (F12)
    observed_set = set(runs_by_composite.keys())
    required_set = set(required_workflows)
    missing = required_set - observed_set
    extra = observed_set - required_set
    if missing:
        blocking.append(f"missing_workflows:{','.join(sorted(missing))}")
    if extra:
        blocking.append(f"extra_workflows:{','.join(sorted(extra))}")

    # F24: Check each required workflow has strict success
    for required in required_workflows:
        runs = runs_by_composite.get(required, [])
        if not runs:
            continue  # already reported as missing
        for run in runs:
            if not run.is_success:
                blocking.append(
                    f"workflow_not_success:{required}:"
                    f"status={run.status}:conclusion={run.conclusion}"
                )

    return blocking, info


def checks_to_ci_tuples(runs: tuple[WorkflowRun, ...]) -> tuple[dict[str, Any], ...]:
    """Convert WorkflowRun objects to the ci_checks dict format.

    Each dict includes ``name`` (composite), ``workflow_name``, ``event``,
    ``status``, ``conclusion``, ``head_sha``, and ``run_id``.
    """

    return tuple(r.to_dict() for r in runs)


class LandingGitHubAdapter(Protocol):
    """Injected landing boundary; the trusted host supplies the live adapter.

    State binds repository, goal, PR, head and review round. Writes carry a
    durable claim id. Reconciliation queries external truth, never CLI exit
    status or local receipts. ABSENT proves safe retry; UNKNOWN means wait.
    Branch updates merge main without history rewrites. Merges must use the
    exact expected head and merge-commit method without bypassing any gate.
    """

    def observe_pr(self, state: dict[str, Any]) -> dict[str, Any]: ...
    def observe_checks(self, state: dict[str, Any]) -> dict[str, Any]: ...
    def reconcile_operation(self, state: dict[str, Any], operation: str,
                            claim_id: str) -> dict[str, Any]: ...
    def reconcile_review_comment(self, state: dict[str, Any],
                                 claim_id: str) -> dict[str, Any]: ...
    def reconcile_resolve_comment(self, state: dict[str, Any],
                                  claim_id: str) -> dict[str, Any]: ...
    def observe_review_comments(self, state: dict[str, Any]) -> list[dict[str, Any]]: ...
    def post_review_comment(self, state: dict[str, Any], claim_id: str,
                            body: str) -> None: ...
    def update_branch(self, state: dict[str, Any], claim_id: str) -> None: ...
    def ready_target_current(self, state: dict[str, Any]) -> bool: ...

    def mark_ready(self, state: dict[str, Any], claim_id: str) -> None: ...
    def invoke_verdict(self, state: dict[str, Any], claim_id: str) -> dict[str, Any]: ...
    def merge_head_matched(self, state: dict[str, Any], claim_id: str) -> None: ...
