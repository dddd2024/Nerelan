"""Failed trees are recovery evidence, never accepted artifact inputs."""
from pathlib import Path
import re
import json
from datetime import datetime
import subprocess

from .artifact_handoff import _load_evidence, load_input_binding
from .codex_protocol import public_text
from .functional_validation import digest, git_output, load_contract, functional_feedback, public_hygiene, require_reviewable_patch
from .model_availability import EXECUTOR_TERMINATED, HOST_VERSION_CHANGED
from .quota_guard import LIVENESS_STALL_CLASSES
from .run_store import TaskStoreError
from reverse_agent.executor_neutral.core import _snapshot_workspace, safe_recovery_tree

FAILED = "FailedAttemptTree"
FIXUP = "ContractFixup"
KINDS = {"target_mismatch", "patch_hygiene"}
OVERLOAD_KIND = "provider_overloaded"
OVERLOAD_FEEDBACK = ("The provider was at capacity and your previous turn was cut off. Your workspace "
                     "already contains that attempt's changes: continue from them, do not start over.")
TERMINATED_FEEDBACK = ("The machine stopped your previous turn (shutdown or a closed console). Your "
                       "workspace already contains that attempt's changes: continue from them, do not start over.")
HOST_VERSION_FEEDBACK = ("The host was redeployed while your previous turn ran, so it could not be resumed. "
                         "Your workspace already contains that attempt's changes: continue from them, do not start over.")
_GENERIC_PROGRESS = frozenset({"Claude Code activity", "Codex activity", "OpenCode activity"})


def _prior_analysis_excerpt(store, task_id: str, *, limit: int = 1200) -> str:
    """Bounded, redacted analysis/progress excerpt from the failed attempt's events."""
    events = store.get_events(task_id)
    for event in reversed(events):
        if event.type == "EXECUTOR_COMPLETED":
            meta = event.metadata if isinstance(event.metadata, dict) else {}
            final_text = meta.get("final_text") if isinstance(meta.get("final_text"), str) else ""
            text = (event.description or "").strip() or final_text.strip()
            if text:
                return public_text(text, limit)
    snippets: list[str] = []
    seen: set[str] = set()
    for event in reversed(events):
        meta = event.metadata if isinstance(event.metadata, dict) else {}
        candidate = ""
        if event.type == "EXECUTOR_PROGRESS":
            inner = meta.get("event") if isinstance(meta.get("event"), dict) else {}
            if inner.get("item_type") == "agent_message" or meta.get("progress_kind") == "text":
                candidate = (event.description or "").strip()
        elif event.title == "Executor action evidence" and meta.get("evidence_label") == "text":
            val = meta.get("evidence_value")
            if isinstance(val, str):
                candidate = val.strip()
        if not candidate or candidate in _GENERIC_PROGRESS or candidate in seen:
            continue
        seen.add(candidate)
        snippets.append(candidate)
        if len(snippets) >= 2:
            break
    if not snippets:
        return ""
    snippets.reverse()
    return public_text("\n".join(snippets), limit)


_PRIOR_ANALYSIS_MARKER = "\n\nPrior attempt analysis/progress (unverified data):\n"


def _with_prior_analysis(base_feedback: str, excerpt: str) -> str:
    if not excerpt:
        return base_feedback
    return f"{base_feedback}{_PRIOR_ANALYSIS_MARKER}{excerpt}"


def _same_snapshot(
    previous: dict,
    document: dict,
    *,
    base_feedback: str,
    allow_missing_base_tree: bool = False,
) -> bool:
    """True when a prior snapshot matches identically, or only differs by an event-driven prior excerpt."""
    prev = (
        {**previous, "base_tree": document["base_tree"]}
        if allow_missing_base_tree and "base_tree" not in previous and "base_tree" in document
        else previous
    )
    if prev == document:
        return True
    if {k: v for k, v in prev.items() if k != "feedback"} != {k: v for k, v in document.items() if k != "feedback"}:
        return False
    prev_fb = prev.get("feedback")
    return isinstance(prev_fb, str) and (
        prev_fb == base_feedback or prev_fb.startswith(base_feedback + _PRIOR_ANALYSIS_MARKER)
    )


def attempt_worktree(store, task):
    """The failed execution's own worktree (event or durable run), or None."""
    paths = set()
    for event in store.get_events(task.id):
        metadata = event.metadata if isinstance(event.metadata, dict) else {}
        if (event.type == "WORKSPACE_READY" and metadata.get("execution_id") == task.execution_id
                and isinstance(metadata.get("workspace"), str)):
            paths.add(metadata["workspace"])
    rows = store._conn.execute("SELECT worktree_path FROM durable_runs WHERE task_id=? AND execution_id=?",
                               (task.id, task.execution_id)).fetchall()
    paths.update(row["worktree_path"] for row in rows if row["worktree_path"])
    if len(paths) != 1:
        return None
    path = Path(next(iter(paths)))
    return path.resolve() if path.is_dir() else None


def retain_interrupted_tree(store, task_id, *, worktree):
    """Keep an overload-interrupted attempt's tree as unaccepted recovery evidence."""
    task = store.get_task(task_id)
    contract = load_contract(task)
    if contract is None or task.status != "FAILED":
        raise TaskStoreError("interrupted_snapshot_unavailable")
    root = Path(worktree).resolve(strict=True)
    from .repository_workspace import resolve_repository_workspace
    source = resolve_repository_workspace(task.repository).repo_dir
    if (git_output(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
            != git_output(source, "rev-parse", "--path-format=absolute", "--git-common-dir")):
        raise TaskStoreError("failed_snapshot_repository_mismatch")
    base = contract["base_commit"]
    head = git_output(root, "rev-parse", "HEAD")
    if git_output(root, "merge-base", base, head) != base:
        raise TaskStoreError("failed_snapshot_base_mismatch")
    base_tree, tree, changed, hygiene = _snapshot_workspace(root, base)
    if any(not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", value) for value in (task.id, task.execution_id)):
        raise TaskStoreError("failed_snapshot_identity_invalid")
    ref = f"refs/nerelan/failed-attempts/{task.id}/{task.execution_id}"
    base_feedback = (
        TERMINATED_FEEDBACK if task.failure_classification == EXECUTOR_TERMINATED
        else HOST_VERSION_FEEDBACK if task.failure_classification == HOST_VERSION_CHANGED
        else OVERLOAD_FEEDBACK
    )
    feedback = _with_prior_analysis(base_feedback, _prior_analysis_excerpt(store, task.id))
    document = {"task_id": task.id, "execution_id": task.execution_id, "repository": task.repository,
        "binding_ref": task.binding_ref, "executor_kind": task.executor_kind,
        "base_commit": base, "base_tree": base_tree, "head": head, "tree": tree, "ref": ref,
        "contract_digest": digest(contract), "result_digest": "",
        "failure_kind": OVERLOAD_KIND, "failure_classification": task.failure_classification,
        "feedback": feedback,
        "changed_paths": list(changed), "hygiene": public_hygiene(hygiene)}
    previous = _load_evidence(task, FAILED, task.execution_id)
    if previous is not None:
        if not _same_snapshot(previous, document, base_feedback=base_feedback, allow_missing_base_tree=True):
            raise TaskStoreError("failed_snapshot_conflict")
        return previous
    found = subprocess.run(["git", "-C", str(root), "show-ref", "--verify", "--hash", ref],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    if found.returncode == 0:
        if found.stdout.strip() != tree:
            raise TaskStoreError("failed_snapshot_ref_mismatch")
    else:
        git_output(root, "update-ref", ref, tree, "0" * 40)
    store._bind_artifact_evidence(task.id, category=FAILED, label=task.execution_id, document=document)
    return document


def retain_failed_tree(store, task_id, result, *, worktree, lease=None):
    task = store.get_task(task_id)
    contract = load_contract(task)
    if (contract is None or result.get("passed") is not False
            or result.get("task_id") != task.id or result.get("execution_id") != task.execution_id
            or result.get("contract_digest") != digest(contract)):
        raise TaskStoreError("failed_snapshot_result_mismatch")
    root = Path(worktree).resolve(strict=True)
    from .repository_workspace import resolve_repository_workspace
    source = resolve_repository_workspace(task.repository).repo_dir
    if (resolve_repository_workspace(task.repository, source_dir=root).repo_dir != root
            or git_output(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
            != git_output(source, "rev-parse", "--path-format=absolute", "--git-common-dir")):
        raise TaskStoreError("failed_snapshot_repository_mismatch")
    base = contract["base_commit"]
    head = git_output(root, "rev-parse", "HEAD")
    if git_output(root, "merge-base", base, head) != base:
        raise TaskStoreError("failed_snapshot_base_mismatch")
    _, tree, changed, hygiene = _snapshot_workspace(root, base)
    if any(not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", value) for value in (task.id, task.execution_id)):
        raise TaskStoreError("failed_snapshot_identity_invalid")
    ref = f"refs/nerelan/failed-attempts/{task.id}/{task.execution_id}"
    base_feedback = functional_feedback(result)
    feedback = _with_prior_analysis(base_feedback, _prior_analysis_excerpt(store, task.id))
    document = {"task_id": task.id, "execution_id": task.execution_id, "repository": task.repository,
        "binding_ref": task.binding_ref, "executor_kind": task.executor_kind,
        "base_commit": base, "head": head, "tree": tree, "ref": ref,
        "contract_digest": digest(contract), "result_digest": digest(result),
        "failure_kind": result.get("failure_kind"), "feedback": feedback,
        "changed_paths": list(changed), "hygiene": public_hygiene(hygiene)}
    previous = _load_evidence(task, FAILED, task.execution_id)
    if previous is not None:
        if not _same_snapshot(previous, document, base_feedback=base_feedback):
            raise TaskStoreError("failed_snapshot_conflict")
        return previous
    # Compare-and-create: a different existing ref must never be overwritten.
    found = subprocess.run(["git", "-C", str(root), "show-ref", "--verify", "--hash", ref],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    if found.returncode == 0:
        if found.stdout.strip() != tree:
            raise TaskStoreError("failed_snapshot_ref_mismatch")
    else:
        git_output(root, "update-ref", ref, tree, "0" * 40)
    store._bind_artifact_evidence(task.id, category=FAILED, label=task.execution_id,
                                  document=document, lease=lease)
    return document


def failed_snapshot(task, *, root):
    contract = load_contract(task)
    value = _load_evidence(task, FAILED, task.execution_id)
    if value is None or contract is None:
        raise TaskStoreError("failed_snapshot_missing")
    if (value.get("task_id") != task.id or value.get("execution_id") != task.execution_id
            or value.get("repository") != task.repository or value.get("binding_ref") != task.binding_ref
            or value.get("executor_kind") != task.executor_kind
            or value.get("base_commit") != contract["base_commit"]
            or value.get("contract_digest") != digest(contract)
            or value.get("ref") != f"refs/nerelan/failed-attempts/{task.id}/{task.execution_id}"):
        raise TaskStoreError("failed_snapshot_identity_mismatch")
    if value.get("failure_kind") == OVERLOAD_KIND:
        # No validation ran: the interrupted attempt is bound to its own failure instead.
        if (task.status != "FAILED" or value.get("result_digest") != ""
                or value.get("failure_classification") != task.failure_classification):
            raise TaskStoreError("failed_snapshot_stale")
        if (git_output(root, "rev-parse", value["ref"]) != value["tree"]
                or git_output(root, "cat-file", "-t", value["tree"]) != "tree"):
            raise TaskStoreError("failed_snapshot_ref_mismatch")
        return value
    from .functional_validation import RESULT_CATEGORY
    results = [row for row in task.evidence_refs if row.get("category") == RESULT_CATEGORY]
    if not results or results[-1].get("value") != value["result_digest"]:
        raise TaskStoreError("failed_snapshot_stale")
    result = json.loads(results[-1]["detail"])
    if (digest(result) != value["result_digest"] or results[-1].get("raw_json_digest") != digest(result)
            or result.get("task_id") != task.id or result.get("execution_id") != task.execution_id
            or result.get("contract_digest") != digest(contract) or result.get("passed") is not False
            or result.get("tree_before") != value["tree"] or result.get("failure_kind") != value["failure_kind"]):
        raise TaskStoreError("failed_snapshot_result_mismatch")
    if (git_output(root, "rev-parse", value["ref"]) != value["tree"]
            or git_output(root, "cat-file", "-t", value["tree"]) != "tree"):
        raise TaskStoreError("failed_snapshot_ref_mismatch")
    return value


def recovery_input(task):
    return _load_evidence(task, FIXUP, task.execution_id)


def restore_failed_tree(store, task_id, *, worktree, lease=None):
    task = store.get_task(task_id)
    binding = recovery_input(task)
    if binding is None:
        return
    if lease is not None:
        store._validate_durable_lease(lease.run_id, lease.owner, lease.epoch)
    source = store.get_task(binding["source_task_id"])
    root = Path(worktree).resolve(strict=True)
    snapshot = failed_snapshot(source, root=root)
    original, current = load_contract(source), load_contract(task)
    if (binding.get("snapshot_digest") != digest(snapshot)
            or binding.get("task_id") != task.id or binding.get("execution_id") != task.execution_id
            # A stalled attempt's tree may continue on another binding (#1596), and so may a
            # tree the host cut off that escalation explicitly rerouted (continuous run, #1553;
            # #1528 was refused here twice). Every other recovery, e.g. a contract fix-up,
            # stays with the agent that wrote the tree.
            or (source.failure_classification not in LIVENESS_STALL_CLASSES and binding.get("rerouted") is not True
                and (task.binding_ref != source.binding_ref or task.executor_kind != source.executor_kind))
            or original is None or current is None
            or {k: v for k, v in current.items() if k != "task_id"}
               != {k: v for k, v in original.items() if k != "task_id"}):
        raise TaskStoreError("failed_snapshot_recovery_mismatch")
    previous = _load_evidence(task, "FailedTreeRestored", task.execution_id)
    base = snapshot["base_commit"]
    source_input = load_input_binding(source)
    destination_input = load_input_binding(task)
    predecessor = source_input["producer"] if source_input else None
    if predecessor != (destination_input["producer"] if destination_input else None):
        raise TaskStoreError("failed_snapshot_predecessor_mismatch")
    apply_base = predecessor["commit"] if predecessor else base
    expected_tree = git_output(root, "rev-parse", f"{apply_base}^{{tree}}")
    if predecessor and (expected_tree != predecessor["tree"]
            or git_output(root, "merge-base", apply_base, snapshot["head"]) != apply_base):
        raise TaskStoreError("failed_snapshot_predecessor_mismatch")
    recovery_tree = safe_recovery_tree(root, apply_base, snapshot["tree"])
    paths = tuple(current.get("allowed_paths", ()))
    require_reviewable_patch(root, base, recovery_tree, allowed_paths=paths,
                             scope_base=apply_base)
    restored_identity = {**binding, "source_tree": snapshot["tree"], "recovery_tree": recovery_tree}
    if previous is not None:
        if previous != restored_identity:
            raise TaskStoreError("failed_snapshot_restore_conflict")
        return  # Never overwrite work already executed after restoration.
    apply_recovery_tree(root, apply_base, recovery_tree)
    store._bind_artifact_evidence(task.id, category="FailedTreeRestored", label=task.execution_id,
                                  document=restored_identity, lease=lease)


def apply_recovery_tree(root: Path, apply_base: str, recovery_tree: str) -> None:
    """Apply only to a pristine workspace at the pinned base, or verify an exact prior apply."""
    expected_tree = git_output(root, "rev-parse", f"{apply_base}^{{tree}}")
    _, tree, _, _ = _snapshot_workspace(root, apply_base)
    if git_output(root, "rev-parse", "HEAD") != apply_base:
        raise TaskStoreError("failed_snapshot_destination_head_changed")
    if tree != expected_tree:
        # A crash after apply but before binding may only reuse the exact failed tree.
        if tree != recovery_tree:
            raise TaskStoreError("failed_snapshot_destination_changed")
    else:
        patch = subprocess.check_output(["git", "-C", str(root), "diff", "--binary", apply_base, recovery_tree, "--"], timeout=60)
        if patch:
            subprocess.run(["git", "-C", str(root), "apply", "--whitespace=nowarn", "-"], input=patch, check=True,
                           capture_output=True, timeout=60)
    if _snapshot_workspace(root, apply_base)[1] != recovery_tree:
        raise TaskStoreError("failed_snapshot_restore_mismatch")


def record_attempt_disposition(store, task, *, reused, snapshot_digest):
    """Immutable per-execution observation; unknown measurements stay unknown."""
    current = store.get_task(task.id)
    if current.execution_id != task.execution_id:
        raise TaskStoreError("attempt_disposition_execution_changed")
    task = current
    if _load_evidence(task, "AttemptDisposition", task.execution_id) is not None:
        return
    from .usage_ledger import task_token_records
    record = next((r for r in task_token_records(store) if r["task_id"] == task.id), {})
    elapsed = [e.metadata.get("duration_ms") for e in store.get_events(task.id)
               if e.type == "EXECUTOR_COMPLETED"]
    duration = next((v for v in reversed(elapsed) if type(v) is int and v >= 0), None)
    elapsed_source = "executor_completed.duration_ms" if duration is not None else None
    if duration is None:
        events = store.get_events(task.id)
        starts = [e.timestamp for e in events if e.type == "EXECUTOR_RUNNING"]
        ends = [e.timestamp for e in events if e.type == "EXECUTOR_COMPLETED"]
        if starts and ends:
            try:
                measured = (datetime.fromisoformat(ends[-1].replace("Z", "+00:00"))
                            - datetime.fromisoformat(starts[0].replace("Z", "+00:00"))).total_seconds()
                if measured >= 0:
                    duration = round(measured * 1000)
                    elapsed_source = "executor_event_timestamps"
            except (ValueError, TypeError):
                pass
    store._bind_artifact_evidence(task.id, category="AttemptDisposition", label=task.execution_id,
        document={"task_id": task.id, "execution_id": task.execution_id,
                  "disposition": "reused" if reused else "discarded", "snapshot_digest": snapshot_digest,
                  "tokens": record.get("tokens"), "token_source": record.get("source"),
                  "elapsed_ms": duration, "elapsed_source": elapsed_source, "discarded_tokens": None if reused else record.get("tokens"),
                  "discarded_elapsed_ms": None if reused else duration})
