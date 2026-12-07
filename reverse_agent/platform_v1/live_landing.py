"""Bounded gh boundary for governed landing; no provider or credential discovery."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from .github_adapter import GitHubAdapterError


# A required check of main that ended like this stops every merge until it is green again.
RED_MAIN_CONCLUSIONS = frozenset({"failure", "timed_out", "cancelled", "startup_failure", "action_required"})
MAIN_CHECKS = ("baseline", "state-gate")


class LiveLandingGitHubAdapter:
    def __init__(self, workspace):
        self.workspace = str(Path(workspace).resolve())

    def _run(self, args, *, json_output=True, verdict=False, checker=False):
        options = {}
        cwd = self.workspace
        if checker:
            # Run trusted host code, with Git explicitly bound to the retained
            # worktree. Never import the candidate's landing_review.py.
            gitdir = Path(self.workspace) / ".git"
            if gitdir.is_file():
                text = gitdir.read_text(encoding="utf-8").strip()
                if not text.startswith("gitdir: "):
                    raise GitHubAdapterError("landing_gitdir_invalid")
                gitdir = (Path(self.workspace) / text[8:]).resolve()
            options["env"] = dict(os.environ, GIT_DIR=str(gitdir), GIT_WORK_TREE=self.workspace)
            cwd = str(Path(__file__).resolve().parents[2])
        try:
            result = subprocess.run(args, cwd=cwd, capture_output=True,
                                    text=True, encoding="utf-8", errors="replace", timeout=45, **options)
        except subprocess.TimeoutExpired as exc:
            raise GitHubAdapterError("landing_command_timeout") from exc
        if result.returncode and not verdict:
            raise GitHubAdapterError("landing_command_failed")
        return json.loads(result.stdout) if json_output else result.stdout

    def _api(self, state, suffix):
        return self._run(["gh", "api", f"repos/{state['repository']}/{suffix}"])

    def _pages(self, state, suffix):
        pages = self._run(["gh", "api", "--paginate", "--slurp",
                           f"repos/{state['repository']}/{suffix}"])
        return [item for page in pages for item in page]

    def observe_pr(self, state):
        pr = self._api(state, f"pulls/{state['pr_number']}")
        main = self._api(state, "git/ref/heads/main")["object"]["sha"]
        comparison = self._api(state, f"compare/{main}...{pr['head']['sha']}")
        files = self._pages(state, f"pulls/{state['pr_number']}/files?per_page=100")
        if len(files) != pr["changed_files"]:
            raise GitHubAdapterError("landing_changed_paths_incomplete")
        on_main = False
        if pr["merged"] and pr["merge_commit_sha"]:
            # Another landing may already have moved main past this merge.
            proof = self._api(state, f"compare/{pr['merge_commit_sha']}...{main}")
            on_main = proof["status"] in {"ahead", "identical"}
        mergeable_state = str(pr.get("mergeable_state") or "").lower()
        conflicting = (pr.get("mergeable") is False) or (mergeable_state == "dirty")
        return dict(merge_on_main=on_main,
                    repository=pr["base"]["repo"]["full_name"], base_branch=pr["base"]["ref"],
                    head_branch=str((pr.get("head") or {}).get("ref") or ""),
                    head_repository=str((pr["head"].get("repo") or {}).get("full_name") or ""),
                    head_sha=pr["head"]["sha"], main_sha=main, draft=pr["draft"],
                    state=pr["state"].upper(), merged=pr["merged"], merge_commit=pr["merge_commit_sha"],
                    behind=comparison["behind_by"] > 0, body=pr.get("body") or "",
                    conflicting=conflicting,
                    changed_paths=sorted({p for f in files for p in (f["filename"], f.get("previous_filename", f["filename"]))}))

    def observe_conflict_commit(self, state, sha):
        commit = self._api(state, f"git/commits/{sha}")
        return {"sha": commit["sha"], "tree": commit["tree"]["sha"],
                "parents": [parent["sha"] for parent in commit["parents"]]}

    def observe_checks(self, state):
        pages = self._run(["gh", "api", "--paginate", "--slurp",
            f"repos/{state['repository']}/commits/{state['head_sha']}/check-runs?per_page=100"])
        checks = {}
        for row in [r for page in pages for r in page["check_runs"]]:
            name = row["name"]
            if row.get("app", {}).get("slug") != "github-actions":
                continue
            if name not in checks or row["id"] > checks[name]["id"]:
                checks[name] = dict(id=row["id"], head_sha=row["head_sha"], status=row["status"],
                    conclusion=row["conclusion"], fresh=bool(row.get("completed_at")),
                    suite=(row.get("check_suite") or {}).get("id"))
        return {"checks": checks}

    def observe_failed_check_summary(self, state, check_name):
        """Return up to 20 bounded pytest FAILED lines from the matching Actions job log."""
        checks = self.observe_checks(state).get("checks", {})
        check = checks.get(check_name) or {}
        suite_id = check.get("suite")
        if not suite_id:
            return ()
        try:
            runs = self._api(
                state,
                f"actions/runs?head_sha={state['head_sha']}&per_page=100",
            ).get("workflow_runs", ())
            run_id = next(
                (
                    run.get("id")
                    for run in runs
                    if run.get("head_sha") == state["head_sha"]
                    and run.get("check_suite_id") == suite_id
                    and run.get("id") is not None
                ),
                None,
            )
            if run_id is None:
                return ()
            jobs = self._api(
                state,
                f"actions/runs/{run_id}/jobs?per_page=100",
            ).get("jobs", ())
            job_id = next(
                (
                    job.get("id")
                    for job in jobs
                    if job.get("name") == check_name and job.get("id") is not None
                ),
                None,
            )
            if job_id is None:
                return ()
            log_text = self._run(
                ["gh", "api", f"repos/{state['repository']}/actions/jobs/{job_id}/logs"],
                json_output=False,
            )
        except (GitHubAdapterError, OSError, ValueError):
            return ()
        failed = []
        for raw in str(log_text or "").splitlines():
            # Actions logs often prepend a UTC timestamp before the pytest line.
            idx = raw.find("FAILED ")
            if idx == -1:
                continue
            prefix = raw[:idx].strip()
            if prefix and not (len(prefix) >= 20 and prefix[4:5] == "-" and prefix.endswith("Z")):
                continue
            line = raw[idx:].strip()[:240]
            if line not in failed:
                failed.append(line)
                if len(failed) >= 20:
                    break
        return tuple(failed)

    def observe_main(self, state, main_sha):
        """Whether main's own required checks stop merges, and which of their runs to rerun.

        A completed red check holds. So does a required check that is running again: a
        second attempt means the first one failed and nothing has shown main green since.
        A first attempt still running does not hold, the PR has its own green CI on top.
        """
        checks = self.observe_checks(dict(state, head_sha=main_sha))["checks"]
        required = [checks[name] for name in MAIN_CHECKS
                    if name in checks and checks[name]["head_sha"] == main_sha]
        suites = {check["suite"] for check in required}
        runs = [run for run in self._api(state, f"actions/runs?head_sha={main_sha}&event=push&branch=main&per_page=100")
                .get("workflow_runs", ()) if run.get("head_sha") == main_sha and run.get("check_suite_id") in suites]
        again = {run["check_suite_id"] for run in runs if (run.get("run_attempt") or 1) > 1}
        held = any(check["conclusion"] in RED_MAIN_CONCLUSIONS if check["status"] == "completed"
                   else check["suite"] in again for check in required)
        # GitHub's attempt number is the memory: a run is rerun once, whoever asks.
        return dict(held=held, rerun=[int(run["id"]) for run in runs if held and run.get("status") == "completed"
                                      and run.get("run_attempt") == 1 and run.get("conclusion") in RED_MAIN_CONCLUSIONS])

    def rerun_failed_jobs(self, state, run_id):
        self._run(["gh", "api", "--method", "POST",
                   f"repos/{state['repository']}/actions/runs/{run_id}/rerun-failed-jobs"], json_output=False)

    def reconcile_operation(self, state, operation, claim_id):
        pr = self.observe_pr(state)
        outcome = "UNKNOWN"
        if operation == "merge":
            if pr["merged"] and pr["head_sha"] == state["head_sha"] and pr["merge_on_main"]:
                outcome = "SUCCEEDED"
            # Open does not prove a timed-out merge request cannot still finish.
        elif operation == "mark_ready":
            if not pr["draft"] and pr["head_sha"] == state["head_sha"]:
                outcome = "SUCCEEDED"
        elif operation == "update_branch":
            if pr["head_sha"] != state["head_sha"] and not pr["behind"]:
                commit = self._api(state, f"git/commits/{pr['head_sha']}")
                parents = commit["parents"]
                if len(parents) == 2 and parents[0]["sha"] == state["head_sha"]:
                    main_proof = self._api(state, f"compare/{parents[1]['sha']}...{pr['main_sha']}")
                    if main_proof["status"] in {"ahead", "identical"}:
                        outcome = "SUCCEEDED"
        return dict(identity=state["identity"], operation=operation, claim_id=claim_id,
                    outcome=outcome, merge_commit=pr["merge_commit"], main_sha=pr["main_sha"])

    def reconcile_review_comment(self, state, claim_id):
        comments = self._pages(state, f"issues/{state['pr_number']}/comments?per_page=100")
        found = any(f"<!-- nerelan-operation:{claim_id} -->" in (c.get("body") or "") for c in comments)
        return dict(identity=state["identity"], operation="review_comment", claim_id=claim_id,
                    outcome="SUCCEEDED" if found else "UNKNOWN")

    def observe_review_comments(self, state):
        """Every review entry the landing gate reads, comments and submitted reviews alike.

        Dismissed reviews are kept (flagged), because their REJECTs still block.
        ``host`` marks entries written by the authenticated account this host posts as.
        """
        login = self._run(["gh", "api", "user"]).get("login") or ""
        entries = []
        for suffix, timestamp in (("comments", "created_at"), ("reviews", "submitted_at")):
            kind = "issues" if suffix == "comments" else "pulls"
            for row in self._pages(state, f"{kind}/{state['pr_number']}/{suffix}?per_page=100"):
                review_state = (row.get("state") or "").upper()
                if review_state == "PENDING":
                    continue
                author = (row.get("user") or {}).get("login", "")
                entries.append(dict(body=row.get("body") or "", author=author,
                                    association=row.get("author_association", ""),
                                    created_at=row.get(timestamp) or "", dismissed=review_state == "DISMISSED",
                                    host=suffix == "comments" and bool(login) and author == login))
        return entries

    def reconcile_resolve_comment(self, state, claim_id):
        # Resolutions must stay plain text, so their marker is a plain final line.
        # A missing comment is ABSENT, not UNKNOWN: the resolver re-verifies every
        # condition before it posts again, and a duplicate resolution is harmless,
        # while UNKNOWN would park the landing for good after a crash before posting.
        marker = "Nerelan-Operation: " + claim_id
        comments = self._pages(state, f"issues/{state['pr_number']}/comments?per_page=100")
        found = any(marker in (c.get("body") or "").splitlines() for c in comments)
        return dict(identity=state["identity"], operation="resolve_comment", claim_id=claim_id,
                    outcome="SUCCEEDED" if found else "ABSENT")

    def post_review_comment(self, state, claim_id, body):
        self._run(["gh", "api", f"repos/{state['repository']}/issues/{state['pr_number']}/comments",
                   "-f", "body=" + body])

    def update_branch(self, state, claim_id):
        self._run(["gh", "api", "--method", "PUT",
                   f"repos/{state['repository']}/pulls/{state['pr_number']}/update-branch",
                   "-f", "expected_head_sha=" + state["head_sha"]])

    def ready_target_current(self, state):
        # GitHub's Ready mutation has no expected-head argument. Make the
        # last external read a direct check of the Ready target.
        pr = self._api(state, f"pulls/{state['pr_number']}")
        base = pr.get("base") or {}
        return ((pr.get("head") or {}).get("sha") == state["head_sha"] and pr.get("draft") is True
                and pr.get("state") == "open" and base.get("ref") == "main"
                and (base.get("repo") or {}).get("full_name") == state["repository"])

    def mark_ready(self, state, claim_id):
        self._run(["gh", "pr", "ready", str(state["pr_number"]), "--repo", state["repository"]], json_output=False)

    def invoke_verdict(self, state, claim_id):
        if claim_id == "assessment":
            # Use the existing checker unchanged, including its Git proof of
            # carry-over. Fetch only into the trusted retained producer repository.
            self._run(["git", "fetch", "origin", "main"], json_output=False)
            self._run(["git", "fetch", "origin", f"refs/pull/{state['pr_number']}/head"], json_output=False)
            entries = []
            for suffix, timestamp in (("comments", "created_at"), ("reviews", "submitted_at")):
                kind = "issues" if suffix == "comments" else "pulls"
                for row in self._pages(state, f"{kind}/{state['pr_number']}/{suffix}?per_page=100"):
                    if row.get("state", "").upper() in {"DISMISSED", "PENDING"}:
                        continue
                    entries.append(dict(body=row.get("body") or "", author=row.get("user", {}).get("login", ""),
                                        association=row.get("author_association", ""), created_at=row.get(timestamp) or ""))
            script = ("import json,sys; from reverse_agent.landing_review import ReviewEntry,evaluate_review_with_carry_over; "
                      "v=evaluate_review_with_carry_over(sys.argv[1],[ReviewEntry(**r) for r in json.loads(sys.argv[2])]); "
                      "print(json.dumps(dict(passed=v.accepted,**v.to_dict())))")
            result = self._run([sys.executable, "-c", script, state["head_sha"], json.dumps(entries)], checker=True)
            from reverse_agent.landing_review import strip_code_fences, TRUSTED_ASSOCIATIONS
            prefix = f"Nerelan-R2: CONFIRM {state['head_sha']} "
            result["confirmed_decisions"] = [line[len(prefix):] for row in entries
                if row["association"] in TRUSTED_ASSOCIATIONS and row["created_at"]
                and row["author"] == result.get("reviewer")
                for line in strip_code_fences(row["body"]).splitlines() if line.startswith(prefix)]
            return result
        # This exact command is mandatory immediately before gh pr merge.
        return self._run([sys.executable, "-m", "reverse_agent.landing_review", "verdict",
                          "--repository", state["repository"], "--pr", str(state["pr_number"]),
                          "--head", state["head_sha"], "--auth-source", "gh"], verdict=True, checker=True)

    def merge_head_matched(self, state, claim_id):
        self._run(["gh", "pr", "merge", str(state["pr_number"]), "--repo", state["repository"],
                   "--merge", "--match-head-commit", state["head_sha"]], json_output=False)


_READ_ONLY_LANDING_METHODS = frozenset({
    "observe_pr",
    "observe_conflict_commit",
    "observe_checks",
    "observe_main",
    "reconcile_operation",
    "reconcile_review_comment",
    "reconcile_resolve_comment",
    "observe_review_comments",
    "ready_target_current",
})


class RoutedLandingGitHubAdapter:
    """Resolve the retained producer worktree anew, never a browser supplied path."""
    def __init__(self, control_store):
        self.control_store = control_store

    def __getattr__(self, name):
        def invoke(state, *args):
            from . import artifact_handoff as artifacts, functional_validation as functional
            from .repository_workspace import RepositoryWorkspaceError, resolve_repository_workspace
            from .run_store import TaskStoreError
            task_ids = [row["task_id"] for row in self.control_store.list_goal_tasks(state["goal_id"])]
            for row in self.control_store.list_task_escalations(state["goal_id"]):
                prior_id = row.get("from_task_id")
                if prior_id and prior_id not in task_ids:
                    task_ids.append(prior_id)
            for task_id in task_ids:
                try:
                    task = self.control_store.task_store.get_task(task_id)
                except TaskStoreError:
                    continue
                record = self.control_store.get_publication(task.id)
                if not record or record.pr_number != state["pr_number"]:
                    continue
                # An unverified proof or a vanished/unresolvable retained worktree makes this
                # producer ineligible; keep looking. Only the lookup is guarded, never the gh call.
                try:
                    proof = functional.functional_evidence(task)
                    if proof.get("verified") is not True:
                        continue
                    workspace = artifacts._producer_worktree(self.control_store.task_store, task, proof)
                    if not Path(workspace).is_dir():
                        continue
                except (TaskStoreError, OSError, RuntimeError, KeyError, ValueError, TypeError):
                    continue
                return getattr(LiveLandingGitHubAdapter(workspace), name)(state, *args)
            if name in _READ_ONLY_LANDING_METHODS:
                try:
                    binding = resolve_repository_workspace(state["repository"])
                    if getattr(binding, "mode", "github") != "github":
                        raise TaskStoreError("github_landing_requires_github_repository")
                    repo_dir = binding.repo_dir
                except (RepositoryWorkspaceError, KeyError) as exc:
                    raise TaskStoreError("landing_retained_workspace_required") from exc
                return getattr(LiveLandingGitHubAdapter(repo_dir), name)(state, *args)
            raise TaskStoreError("landing_retained_workspace_required")
        return invoke
