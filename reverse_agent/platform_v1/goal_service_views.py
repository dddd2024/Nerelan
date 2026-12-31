"""Read views, task normalization, and spec/plan rendering mixin for GoalService (R-A2 split of #1575)."""

from __future__ import annotations

import json
import re
from typing import Any, Mapping, Sequence

from .run_read_model import public_event_id


def _gs() -> Any:
    from . import goal_service as gs

    return gs


class GoalViewsMixin:
    """Goal read snapshots, timeline views, task normalization, and spec/plan rendering."""

    def list(self, *, limit: int = 100) -> list[dict[str, Any]]:
        goals = self.control_store.list_goals(limit=limit)
        payload: list[dict[str, Any]] = []
        for goal in goals:
            payload.append(self._response_snapshot(goal.id, forecast=False))
        return payload

    def list_page(self, *, limit: int = 100, cursor: str | None = None) -> dict[str, Any]:
        goals, total, next_cursor = self.control_store.list_goals_page(limit=limit, cursor=cursor)
        return {
            "goals": [self._response_snapshot(goal.id, forecast=False) for goal in goals],
            "total": total,
            "next_cursor": next_cursor,
        }

    def detail(self, goal_id: str) -> dict[str, Any]:
        return self._response_snapshot(goal_id)

    def timeline_snapshot(self, goal_id: str) -> dict[str, Any]:
        """The goal response without the routing forecast (the timeline is polled)."""
        return self._response_snapshot(goal_id, forecast=False)

    def _response_snapshot(self, goal_id: str, *, forecast: bool = True) -> dict[str, Any]:
        """Build one coherent goal response after durable status reconciliation.

        The quota forecast routes every task across the whole binding catalog.
        Lists are polled, so they carry ``quota_fit: None``; the detail view
        computes the forecast after the store lock is released, so a slow
        forecast can never hold up task execution.
        """

        response, goal = self._locked_snapshot(goal_id)
        if forecast and goal.tasks:
            response["quota_fit"] = self._quota_fit(goal, self._normalize_tasks(goal.tasks))
        response["generated_at"] = _gs()._goal_generated_at()
        return response

    def _locked_snapshot(self, goal_id: str) -> tuple[dict[str, Any], _gs().GoalRecord]:
        with self.store._lock:
            conn = self.store._conn
            owns_transaction = not conn.in_transaction
            if owns_transaction:
                # Reconciliation may update the Goal: obtain the write lock before
                # reading, including against other TaskStore connections.
                conn.execute("BEGIN IMMEDIATE")
            else:
                conn.execute("SAVEPOINT goal_response_snapshot")
            try:
                goal = self.control_store.refresh_goal_status(goal_id)
                history = self._escalations(goal_id)
                links = [
                    self._task_link_evidence(goal, link, history=history)
                    for link in self.control_store.list_goal_tasks(goal_id)
                ]
                if links:
                    statuses = {str(link["status"]) for link in links}
                    status = ("COMPLETED" if statuses <= {"READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE"}
                              else "BLOCKED" if statuses & {"FAILED", "BLOCKED", "CANCELLED"}
                              else "RUNNING")
                    if status != goal.status:
                        # Preserve coherence if an enclosing in-process operation
                        # changed a Task during reconciliation on this connection.
                        goal = self.control_store.refresh_goal_status(goal_id)
                response = _gs().goal_to_dict(goal, links=links)
                local = self.control_store.local_goal_source(goal.id)
                if local:
                    response["local_source"] = local
                if goal.status == "BLOCKED" and len(links) == 1 and not history:
                    recovery = self.desktop_recovery(goal, self.store.get_task(links[0]["task_id"], event_limit=0))
                    if recovery:
                        response["assistant_recovery"] = recovery
                outlooks = {link["plan_task_id"]: link["review_outlook"] for link in links if link.get("review_outlook")}
                if outlooks:
                    response["review_outlook"] = outlooks
                response["quota_fit"] = None
                response["account_accounting"] = self.control_store.account_budget_summary(goal.window_id) if goal.window_id else {}
                conn.execute("COMMIT" if owns_transaction else "RELEASE goal_response_snapshot")
                return response, goal
            except BaseException:
                if owns_transaction:
                    conn.execute("ROLLBACK")
                else:
                    conn.execute("ROLLBACK TO goal_response_snapshot")
                    conn.execute("RELEASE goal_response_snapshot")
                raise

    def desktop_recovery(self, goal, task) -> dict | None:
        """Both the task and goal pages must offer the same settled, one-step handoff."""
        from .local_drafts import draft_record, settled_desktop_task
        control = self.control_store
        with self.store._lock:
            if (goal.status not in {"RUNNING", "BLOCKED"} or not goal.window_id
                    or goal.orchestration_mode not in {"single", "agent_team"}
                    or task.status not in {"BLOCKED", "FAILED"} or task.orchestration_mode != "single"
                    or task.executor_kind not in {"codex", "claude_code"}
                    or _gs()._explicit_cleanup_uncertainty(task) or not control.single_run_for_task(task.id, settled=True)
                    or not settled_desktop_task(control, goal.window_id, task.id)
                    or _gs()._stranded_source_refusal(self.store._conn, task.id)
                    or len(goal.tasks) != 1 or tuple(goal.acceptance_criteria) != self._derive_acceptance(goal.objective)
                    or self._normalize_tasks(goal.tasks) != self._derive_tasks(goal, goal.acceptance_criteria)):
                return None
            issue = _gs().assistant_access_issue(task.failure_classification, task.failure_detail)
            if task.failure_classification in {"desktop_interrupted", "desktop_stopped"}:
                issue = "stopped" if task.failure_classification == "desktop_stopped" else "interrupted"
            offer = {"issue": issue or "unfinished", "task_id": task.id}
            draft = draft_record(task)
            if draft and (draft["draft_tree"] or issue in {"stopped", "interrupted"}):
                offer.update(source_task_id=task.id, file_count=len(draft["paths"]))
            elif issue and not task.changed_files and (draft or not self.store._conn.execute(
                    "SELECT 1 FROM durable_runs WHERE task_id=? AND worktree_path<>''", (task.id,)).fetchone()):
                local = control.local_goal_source(goal.id)
                if local:
                    offer["source_task_id"] = local["source_task_id"]
            else:
                return None
            if goal.orchestration_mode == "agent_team":
                offer.update(failed_executor=task.executor_kind, failed_binding=task.binding_ref)
            return offer

    def _failure_view(self, task: Any) -> dict[str, Any] | None:
        """Why a finished task stopped: its class plus the host's own last explanation."""
        if task.status not in _gs()._STOPPED_TASK_STATUSES:
            return None
        reason = self.store.latest_events(task.id, types=_gs()._FAILURE_EVENT_TYPES, include_id=True)
        message = ""
        if reason:
            message = reason[0]["title"]
            if reason[0]["description"]:
                message += ": " + reason[0]["description"]
        failure = {"classification": task.failure_classification or "",
                   "detail": (task.failure_detail or "")[:400], "message": message[:400]}
        if reason:
            event_id = public_event_id(reason[0]["id"])
            # A redacted or truncated identifier cannot prove event identity.
            if event_id and event_id == reason[0]["id"]:
                failure["event_id"] = event_id
        return failure

    def _attempt_history(self, task: Any, plan_task_id: str,
                         history: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Earlier attempts of this plan task, oldest first (escalations keep them in place)."""
        previous = {row["to_task_id"]: row for row in history if row["plan_task_id"] == plan_task_id}
        chain: list[dict[str, Any]] = []
        current = task.id
        while current in previous and len(chain) < _gs()._MAX_ATTEMPTS_SHOWN:
            row = previous[current]
            try:
                earlier = self.store.get_task(str(row["from_task_id"]), event_limit=0)
            except _gs().TaskStoreError:
                break
            chain.append({
                "task_id": earlier.id, "status": earlier.status,
                "executor_kind": earlier.executor_kind, "binding_ref": earlier.binding_ref,
                "updated_at": earlier.updated_at, "retry_reason": str(row.get("reason") or ""),
                "failure": self._failure_view(earlier),
            })
            current = earlier.id
        return list(reversed(chain))

    def _task_link_evidence(self, goal: _gs().GoalRecord, link: Mapping[str, Any], *,
                            history: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
        task = self.store.get_task(str(link["task_id"]), event_limit=0)
        proof = _gs().functional_evidence(task)
        try:
            contract = _gs().load_contract(task)
            # In a multi-agent team each task runs on its role's executor, not the goal default.
            executor_matches = (task.executor_kind in {"opencode", "codex", "claude_code"}
                                if goal.orchestration_mode == "agent_team"
                                else task.executor_kind == goal.executor_kind)
            matches = (task.repository == goal.repository and executor_matches
                       and (contract is None or (
                           contract["goal_id"] == goal.id
                           and contract["goal_revision"] == goal.revision == link["goal_revision"]
                           and contract["goal_artifact_digest"] == goal.artifact_digest
                           and contract["plan_task_id"] == link["plan_task_id"])))
        except _gs().TaskStoreError:
            matches = False
        if not matches:
            proof = {"status": "UNVERIFIED", "verified": False,
                     "reason": "goal_functional_contract_mismatch"}
        publication = self.control_store.get_publication(task.id)
        if publication is not None and publication.repository != task.repository:
            publication = None
        blocked = ""
        if goal.window_id and publication is None and task.status == "READY_FOR_REVIEW":
            plan_task_id = str(link["plan_task_id"])
            blocked = _gs().publication_blocker(goal.tasks, plan_task_id)
            if not blocked and plan_task_id in _gs().published_plan_tasks(goal.tasks):
                try:
                    accepted = _gs()._load_evidence(task, _gs().ACCEPTED_CATEGORY, task.execution_id)
                except _gs().TaskStoreError:
                    accepted = None
                if accepted is None:
                    blocked = "functional_validation_not_accepted"
        selection = next((event.metadata for event in reversed(self.store.get_events(task.id))
                          if event.type == "MODEL_SELECTED" and event.metadata.get("binding_ref") == task.binding_ref), {})
        from .local_drafts import desktop_stop_state
        stop = desktop_stop_state(self.store, task) if task.status == "RUNNING" else ""
        local_save = None
        if (matches and goal.status == "COMPLETED" and task.status == "READY_FOR_REVIEW"
                and goal.orchestration_mode == "single" and len(goal.tasks) == 1
                and link["goal_revision"] == goal.revision and publication is None
                and proof.get("status") != "FAILED"):
            from .local_versions import recorded_goal_save
            local_save = recorded_goal_save(task, goal.id)
        return {
            **({"local_save": local_save} if local_save else {}),
            **({"review_outlook": selection["review_outlook"]} if selection.get("review_outlook") else {}),
            **({"desktop_stop": stop} if stop else {}),
            **link, "executor_kind": task.executor_kind, "binding_ref": task.binding_ref,
            "functional_validation": proof,
            "publication": _gs().publication_projection(publication),
            # #1462: a finished task the host will not publish says why.
            "publication_blocked": blocked,
            # What the user needs at a glance: the newest event, why it stopped, earlier tries.
            "activity": next(iter(self.store.latest_events(task.id)), None),
            "failure": self._failure_view(task),
            "attempts": self._attempt_history(task, str(link["plan_task_id"]), history),
        }

    @staticmethod
    def _title_from_objective(objective: str) -> str:
        clean = re.sub(r"\s+", " ", objective).strip()
        return (clean[:77] + "...") if len(clean) > 80 else clean

    @staticmethod
    def _clean_lines(values: Sequence[str]) -> tuple[str, ...]:
        return tuple(str(value).strip() for value in values if str(value).strip())

    @staticmethod
    def _derive_acceptance(objective: str) -> tuple[str, ...]:
        return (
            f"The requested outcome is demonstrably delivered: {objective.strip()}",
            "Relevant deterministic checks pass on the exact implementation head.",
            "Changed paths and external operations remain inside the active policy.",
        )

    @staticmethod
    def _derive_tasks(goal: _gs().GoalRecord, criteria: Sequence[str]) -> tuple[_gs().PlannedTask, ...]:
        return (_gs().GoalService._default_task(goal, criteria, _gs().is_offline_app(goal.repository)),)

    @staticmethod
    def _default_task(goal: _gs().GoalRecord, criteria: Sequence[str], offline: bool) -> _gs().PlannedTask:
        acceptance = "; ".join(criteria)
        app = ""
        if offline:
            from .local_apps import APP_INSTRUCTION
            app = APP_INSTRUCTION + " "
        return _gs().PlannedTask(
            id="T001",
            title="Analyze, implement, and verify the goal",
            instruction=(
                f"Inspect {goal.repository} and analyze this objective before editing: {goal.objective}. {app}"
                "Implement the smallest complete approved outcome by reusing mature repository capabilities "
                "and preserving the existing architecture. Keep analysis, implementation, and verification "
                "inside this same runtime Task and prepared worktree. Verify the exact implementation artifact "
                "and diff produced by the coder; do not reconstruct or validate an independent repository "
                "baseline. Run the relevant deterministic checks and produce reviewable evidence against these "
                f"acceptance criteria: {acceptance}"
            ),
        )

    def _normalize_tasks(self, tasks: Sequence[Mapping[str, Any]]) -> tuple[_gs().PlannedTask, ...]:
        if not tasks or len(tasks) > 50:
            raise _gs().TaskStoreError("goal_tasks_count_invalid")
        result = tuple(self._normalize_task(item, seq=index) for index, item in enumerate(tasks))
        ids = {item.id for item in result}
        if len(ids) != len(result):
            raise _gs().TaskStoreError("duplicate_plan_task_id")
        for item in result:
            if item.id in item.dependencies or any(dep not in ids for dep in item.dependencies):
                raise _gs().TaskStoreError(f"invalid_plan_task_dependencies:{item.id}")
        graph = {item.id: item.dependencies for item in result}
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(task_id: str) -> None:
            if task_id in visiting:
                raise _gs().TaskStoreError("cyclic_plan_task_dependencies")
            if task_id in visited:
                return
            visiting.add(task_id)
            for dependency in graph[task_id]:
                visit(dependency)
            visiting.remove(task_id)
            visited.add(task_id)

        for task_id in graph:
            visit(task_id)
        _gs().validate_plan_inputs(result)
        return result

    @staticmethod
    def _normalize_task(raw: Mapping[str, Any], *, seq: int) -> _gs().PlannedTask:
        task_id = str(raw.get("id", f"T{seq + 1:03d}")).strip()
        title = str(raw.get("title", "")).strip()
        instruction = str(raw.get("instruction", "")).strip()
        dependencies = tuple(str(value).strip() for value in raw.get("dependencies", ()) if str(value).strip())
        capability = str(raw.get("capability", "execute_task")).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", task_id) or not title or not instruction:
            raise _gs().TaskStoreError("invalid_plan_task")
        if capability not in {"execute_task", "validate_task"}:
            raise _gs().TaskStoreError(f"unsupported_plan_task_capability:{capability}")
        checks = _gs().normalize_checks(raw.get("validation_checks", ()))
        allowed_paths = _gs().normalize_allowed_paths(raw.get("allowed_paths", ()))
        raw_signals = raw.get("difficulty_signals")
        if raw_signals is None:
            difficulty_signals = None
        elif isinstance(raw_signals, Mapping):
            difficulty_signals = dict(raw_signals)
        else:
            raise _gs().TaskStoreError("invalid_plan_task_difficulty_signals")
        artifact_input = _gs().normalize_input(raw.get("artifact_input"))
        command = raw.get("validation_command_id", "")
        if (not isinstance(command, str) or (command and
                (command != "git_diff_check" or capability != "validate_task" or artifact_input or checks))):
            raise _gs().TaskStoreError("unsupported_standalone_validation_command")
        required_artifacts = _gs().normalize_required_artifacts(raw.get("required_artifacts", ()))
        if required_artifacts and (capability != "execute_task" or checks or artifact_input or command):
            raise _gs().TaskStoreError("required_artifacts_require_standalone_execution")
        agent_role = str(raw.get("agent_role", "") or "").strip()
        if agent_role and agent_role not in _gs().AGENT_TASK_ROLES:
            raise _gs().TaskStoreError(f"unsupported_agent_role:{agent_role}")
        verifiability = str(raw.get("verifiability", "") or "").strip().lower()
        if verifiability not in {"", "high", "medium", "low"}:
            raise _gs().TaskStoreError("invalid_plan_task_verifiability")
        change_risk = str(raw.get("change_risk", "") or "").strip().upper()
        if change_risk not in {"", "R0", "R1", "R2", "R3"}:
            raise _gs().TaskStoreError("invalid_plan_task_change_risk")
        try:
            difficulty, kind = _gs().task_traits(raw)
            context_need, needs = _gs().requirements(raw)
        except ValueError as exc:
            raise _gs().TaskStoreError(str(exc)) from exc
        if kind == "review" or agent_role == "reviewer":
            if artifact_input is None:
                raise _gs().TaskStoreError("model_review_artifact_input_required")
            capability = "validate_task"
        if allowed_paths and (capability != "execute_task" or not checks):
            raise _gs().TaskStoreError("plan_path_scope_requires_functional_execution")
        return _gs().PlannedTask(
            id=task_id,
            title=title,
            instruction=instruction,
            dependencies=dependencies,
            capability=capability,
            validation_checks=checks,
            artifact_input=artifact_input,
            validation_command_id=command,
            agent_role=agent_role,
            difficulty=difficulty,
            kind=kind,
            context_need=context_need,
            needs=needs,
            required_artifacts=required_artifacts,
            allowed_paths=allowed_paths,
            difficulty_signals=difficulty_signals,
            verifiability=verifiability,
            change_risk=change_risk,
        )

    @staticmethod
    def _execution_title(goal: _gs().GoalRecord, task: _gs().PlannedTask) -> str:
        authorization = ("\n\nSecurity simulation scope: Owner-authorized research on locally hosted or open models "
                         "in the Owner research environment. No third-party system is targeted. "
                         "Perform only the authorized scope described below."
                         if "security_simulation" in task.needs else "")
        return (f"[{goal.title}] {task.id} {task.title}{authorization}\n\n{task.instruction}"
                + _gs().GoalService._execution_scope(task))

    @staticmethod
    def _execution_scope(task: _gs().PlannedTask) -> str:
        from .functional_validation import validation_guidance
        guidance = validation_guidance(task.validation_checks)
        paths = getattr(task, "allowed_paths", ())

        def target_names(items: Sequence[str]) -> str:
            return ", ".join("the repository root" if item == "." else item for item in items)

        targets = target_names(guidance["targets"])
        validation = ""
        if targets:
            if paths:
                from reverse_agent.executor_neutral.core import _path_allowed
                run_only, editable, partial = [], [], []
                for target in guidance["targets"]:
                    if _path_allowed(target, paths):
                        editable.append(target)
                    elif target.endswith(".py"):
                        # A descendant rule never grants edits to the test file itself.
                        run_only.append(target)
                    elif f"{target}/**" in paths:
                        editable.append(f"files under {target}")
                    elif target == "." or any(path.startswith(f"{target}/") for path in paths):
                        partial.append(target)
                    else:
                        run_only.append(target)
                validation = f"\n\nRun the approved validation using {targets}."
                if run_only:
                    validation += ("\nOutside allowed_paths, run existing tests only. "
                                   f"Leave {', '.join(run_only)} unchanged.")
                if editable:
                    validation += f"\nInside allowed_paths, you may edit or create {', '.join(editable)}."
                if partial:
                    validation += (f"\nUnder {target_names(partial)}, you may edit or create only files covered by "
                                   "allowed_paths. Leave files outside allowed_paths unchanged.")
            elif getattr(task, "capability", "") == "validate_task":
                validation = (f"\n\nRun the approved validation using {targets}. "
                              "Do not modify any files.")
            else:
                validation = f"\n\nyour tests must be in exactly these files: {targets}"
        scope = "\n\nModify only the approved paths " + ", ".join(paths) + "." if paths else ""
        return validation + scope

    @staticmethod
    def _render_spec(goal: _gs().GoalRecord, criteria: Sequence[str]) -> str:
        acceptance = "\n".join(f"- {criterion}" for criterion in criteria)
        return (
            f"# Specification: {goal.title}\n\n"
            f"## Objective\n\n{goal.objective}\n\n"
            f"## Repository\n\n`{goal.repository}`\n\n"
            f"## Acceptance criteria\n\n{acceptance}\n"
        )

    def _quota_fit(self, goal, tasks):
        if self.quota_forecaster is None:
            return {"status": "UNKNOWN", "uncertain": True, "forecast_only": True,
                    "availability_guaranteed": False, "accounts": {}}
        return self.quota_forecaster(goal, tasks)

    @staticmethod
    def _compact_quota_fit_for_plan(fit: Mapping[str, Any], *, _depth: int = 0) -> dict[str, Any]:
        """Compact read-only quota forecast for plan_markdown while preserving full API fields."""
        summary: dict[str, Any] = {
            key: fit[key]
            for key in (
                "status",
                "uncertain",
                "forecast_only",
                "availability_guaranteed",
                "estimated_at",
                "safety_buffer_percent",
            )
            if key in fit
        }
        if isinstance(fit.get("accounts"), Mapping):
            summary["accounts"] = {
                account_ref: (
                    {
                        key: entry[key]
                        for key in (
                            "state",
                            "decision",
                            "reason",
                            "blocking_windows",
                            "uncertain",
                            "until",
                        )
                        if key in entry
                    }
                    if isinstance(entry, Mapping)
                    else entry
                )
                for account_ref, entry in fit["accounts"].items()
            }
        if isinstance(fit.get("tasks"), Sequence) and not isinstance(fit["tasks"], (str, bytes)):
            summary["tasks"] = [
                (
                    {
                        key: item[key]
                        for key in ("task_id", "account_ref", "binding_ref", "reason")
                        if key in item
                    }
                    if isinstance(item, Mapping)
                    else item
                )
                for item in fit["tasks"]
            ]
        if "alternative" in fit:
            alt = fit["alternative"]
            if isinstance(alt, Mapping):
                summary["alternative"] = (
                    _gs().GoalService._compact_quota_fit_for_plan(alt, _depth=_depth + 1)
                    if _depth < 1
                    else ({key: alt[key] for key in ("status",) if key in alt})
                )
            else:
                summary["alternative"] = alt
        return summary

    @staticmethod
    def _render_plan(goal: _gs().GoalRecord, tasks: Sequence[_gs().PlannedTask], fit=None) -> str:
        lines = [f"# Plan: {goal.title}", "", "## Execution tasks", ""]
        for item in tasks:
            deps = ", ".join(item.dependencies) if item.dependencies else "none"
            lines.extend(
                [
                    f"### {item.id} — {item.title}",
                    "",
                    item.instruction,
                    "",
                    f"Dependencies: {deps}",
                    f"Capability: `{item.capability}`",
                    f"Difficulty: {item.difficulty}; kind: `{item.kind}`",
                    *(["Approved change paths " + ", ".join(f"`{path}`" for path in item.allowed_paths)]
                      if item.allowed_paths else []),
                    *([f"Host check: `{item.validation_command_id}` (patch hygiene only)"]
                      if item.validation_command_id else []),
                    "Functional checks: " + (", ".join(
                        f"`{check['profile_id']}` in `{check['working_directory']}`"
                        + (" on " + ", ".join(f"`{target}`" for target in check["targets"]) if check.get("targets") else "")
                        for check in item.validation_checks
                    ) or "not selected (patch hygiene alone is not functional verification)"),
                    *([f"Required review output: `{v['path']}` exact `{v['expected_sha']}`"
                       for v in item.required_artifacts]),
                    *([f"Accepted artifact input: `{item.artifact_input['plan_task_id']}`"]
                      if item.artifact_input else []),
                    "",
                ]
            )
        if fit is not None:
            compact_fit = (
                _gs().GoalService._compact_quota_fit_for_plan(fit)
                if isinstance(fit, Mapping)
                else fit
            )
            lines.extend(["## Quota fit forecast", "", "Read-only forecast; no capacity reserved or future availability promised.",
                          "", "```json", json.dumps(compact_fit, sort_keys=True), "```", ""])
        return "\n".join(lines)
