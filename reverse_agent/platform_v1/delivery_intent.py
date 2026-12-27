"""Private Save records in task_evidence. Never dispatch or reconcile on read."""
from contextlib import contextmanager
import hashlib
import json
import re
import sqlite3

from .run_store import TaskStoreError, _short_uuid, _utc_now


def _canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _digest(data):
    return hashlib.sha256(_canonical(data).encode()).hexdigest()


def _require(ok):
    if not ok:
        raise TaskStoreError("local_delivery_unresolved")


def _intent(task, goal_id, branch, old, candidate, tree, *, location=None, attempt_id=None, previous="", policy=None, writer=None):
    _require(all(isinstance(v, str) and v for v in (
        task.id, task.execution_id, task.repository, goal_id, branch, old, candidate, tree)))
    _require(branch.startswith("nerelan/") and old != candidate and len(old) == len(tree) == len(candidate))
    _require(all(re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", v) for v in (old, candidate, tree)))
    doc = dict(task_id=task.id, execution_id=task.execution_id, repository=task.repository,
                goal_id=goal_id, ref="refs/heads/" + branch, old=old, candidate=candidate, tree=tree)
    if location is not None:
        _require(all(isinstance(x, str) and re.fullmatch("[0-9a-f]{64}", x)
                     for x in (location, policy)))
        _require(valid_request(attempt_id, previous))
        doc.update(location=location, attempt_id=attempt_id, previous=previous, policy=policy)
    if writer is not None:
        _require(location is not None and isinstance(writer, str)
                 and re.fullmatch(r"v1:[0-9a-f]{64}:[0-9a-f]{64}", writer))
        doc["writer"] = writer
    return doc


def valid_request(attempt_id, previous):
    return (isinstance(attempt_id, str) and isinstance(previous, str)
            and (not attempt_id and not previous or
                 bool(re.fullmatch(r"[A-Za-z0-9_-]{16,96}", attempt_id))
                 and (not previous or bool(re.fullmatch("[a-f0-9]{64}", previous)))))


def _row(task, category, attempt, status, payload):
    return (category + "-" + attempt, task.id, category, task.execution_id, attempt,
            status, _canonical(payload), _digest(payload))


def _insert(store, row):
    result = store._conn.execute(
        "INSERT INTO task_evidence (id,task_id,category,label,value,status,detail,raw_json_digest) "
        "VALUES (?,?,?,?,?,?,?,?)", row)
    _require(result.rowcount == 1)


@contextmanager
def _transaction(store, task):
    with store._lock:
        conn = store._conn
        _require(not conn.in_transaction)
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT execution_id,repository,status FROM tasks WHERE id=?", (task.id,)).fetchone()
            _require(row and tuple(row) == (task.execution_id, task.repository, task.status))
            yield
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def _read(store, task, history=None):
    rows = store._conn.execute(
        "SELECT id,task_id,category,label,value,status,detail,raw_json_digest FROM task_evidence "
        "WHERE task_id=? AND category IN ('LocalDeliveryIntent','RefObservation','LocalDelivery',"
        "'LocalDeliveryResolution') ORDER BY seq", (task.id,)).fetchall()
    return _validate_rows(task, rows, history)


def _validate_rows(task, rows, history=None):
    if not rows:
        return "NO_INTENT", None
    if len(rows) == 1 and rows[0]["category"] == "LocalDelivery":
        # Pre-upgrade receipt still has to pass the original Git and manifest checks.
        _require(receipt_identity(task, rows[0]) is not None)
        return "LEGACY", None
    # Only a confirmed non-update can precede a new reservation. Verify
    # every predecessor and its digest, including on the projection path.
    prior = None
    seen = set()
    for offset in range(0, len(rows), 2):
        more = len(rows) > offset + 2 and rows[offset + 2]["category"] == "LocalDeliveryIntent"
        block = rows[offset:offset + 2] if more else rows[offset:]
        stage, doc = _validate_attempt(task, block)
        request = doc.get("attempt_id", "")
        _require(request not in seen)
        seen.add(request)
        if prior is None:
            _require(not doc.get("previous"))
        else:
            _require(request and doc["previous"] == _digest(prior)
                     and doc["location"] == prior["location"] and doc["old"] == prior["old"]
                     and doc["goal_id"] == prior["goal_id"])
        if history is not None:
            history[request] = stage, doc
        if not more:
            return stage, doc
        _require(stage == "NOT_UPDATED" and "location" in doc)
        prior = doc
    raise TaskStoreError("local_delivery_unresolved")


def _validate_attempt(task, rows):
    _require(len(rows) in (1, 2, 4))
    doc = json.loads(rows[0]["detail"])
    expected = _intent(task, doc["goal_id"], doc["ref"].removeprefix("refs/heads/"),
                       doc["old"], doc["candidate"], doc["tree"],
                       location=doc.get("location"), attempt_id=doc.get("attempt_id"),
                       previous=doc.get("previous", ""), policy=doc.get("policy"), writer=doc.get("writer"))
    key = _digest(expected)
    _require(tuple(rows[0]) == _row(task, "LocalDeliveryIntent", key, "PENDING", expected))
    if len(rows) == 1:
        return "RESERVED", doc
    status = rows[1]["status"]
    _require(status in ("NOT_UPDATED", "HEAD_PUBLISHED", "UNCERTAIN"))
    _require(tuple(rows[1]) == _row(task, "RefObservation", key, status, {"observation": status}))
    if len(rows) == 2:
        return status, doc
    receipt = rows[2]
    _require(status == "HEAD_PUBLISHED" and receipt["category"] == "LocalDelivery"
             and receipt["status"] == "DELIVERED" and receipt["value"] == doc["candidate"]
             and "refs/heads/" + receipt["label"] == doc["ref"])
    _require(tuple(rows[3]) == _row(task, "LocalDeliveryResolution", key, "RECORDED",
                                    {"receipt": _digest(tuple(receipt))}))
    return "RECORDED", doc


_ERRORS = (sqlite3.Error, TaskStoreError, ValueError, TypeError, KeyError, AttributeError, RecursionError)


def authoritative_receipt(task_row, records):
    """Validate the very rows being projected, without a second snapshot."""
    from types import SimpleNamespace

    try:
        task = SimpleNamespace(id=task_row["id"], repository=task_row["repository"],
                               execution_id=task_row["execution_id"])
        stage, _ = _validate_rows(task, records)
        return stage in ("RECORDED", "LEGACY")
    except _ERRORS:
        return False


def inspect_publication(store, task, history=None):
    try:
        with store._lock:
            _require(not store._conn.in_transaction)
            return _read(store, task, history)
    except _ERRORS:
        if history is not None:
            history.clear()
        return "UNKNOWN", None


def state(store, task):
    status, doc = inspect_publication(store, task)
    if status == "NOT_UPDATED" and doc.get("attempt_id"):
        return status
    return status if status in ("NO_INTENT", "RECORDED", "LEGACY", "UNKNOWN") else "PENDING"


def reserve(store, task, **fields):
    try:
        doc = _intent(task, **fields)
        key = _digest(doc)
        with _transaction(store, task):
            history = {}
            stage, current = _read(store, task, history)
            if stage == "NOT_UPDATED":
                _require("location" in current and doc.get("attempt_id")
                         and doc["attempt_id"] not in history
                         and doc["previous"] == _digest(current))
            else:
                _require(stage == "NO_INTENT" and not doc.get("previous"))
            _insert(store, _row(task, "LocalDeliveryIntent", key, "PENDING", doc))
            _require(_read(store, task) == ("RESERVED", doc))
        return key
    except _ERRORS:
        return None


def observe(store, task, key, reason):
    status = {"": "HEAD_PUBLISHED", "delivery_ref_not_updated": "NOT_UPDATED"}.get(reason, "UNCERTAIN")
    try:
        with _transaction(store, task):
            stage, doc = _read(store, task)
            _require(stage == "RESERVED" and _digest(doc) == key)
            _insert(store, _row(task, "RefObservation", key, status, {"observation": status}))
            _require(_read(store, task) == (status, doc))
        return True
    except _ERRORS:
        return False


def finish(store, task, key, manifest, *, saved_location):
    try:
        with _transaction(store, task):
            stage, doc = _read(store, task)
            _require(stage == "HEAD_PUBLISHED" and _digest(doc) == key)
            _require(all(manifest[k] == doc[k] for k in ("task_id", "goal_id", "repository")))
            _require(manifest["base_sha"] == doc["old"] and manifest["commit_sha"] == doc["candidate"]
                     and "refs/heads/" + manifest["branch"] == doc["ref"])
            detail = json.dumps(manifest, ensure_ascii=False)
            # Only this terminal transaction may publish a delivery receipt.
            _insert(store, (f"ev-{task.id}-{_short_uuid()}", task.id, "LocalDelivery",
                            manifest["branch"], doc["candidate"], "DELIVERED", detail, saved_location))
            store._update_task_fields(task.id, {"updated_at": _utc_now()})
            receipt = store._conn.execute(
                "SELECT id,task_id,category,label,value,status,detail,raw_json_digest FROM task_evidence "
                "WHERE task_id=? AND category='LocalDelivery'", (task.id,),
            ).fetchone()
            _require(receipt and receipt["detail"] == detail)
            _insert(store, _row(task, "LocalDeliveryResolution", key, "RECORDED",
                                {"receipt": _digest(tuple(receipt))}))
            _require(_read(store, task) == ("RECORDED", doc))
    except _ERRORS as exc:
        raise TaskStoreError("delivery_evidence_persist_failed") from exc


def receipt_identity(task, row):
    """Read the common saved-version fields without touching Git on GET.

    Structural identity is not a checked tree or a passed validation. The
    version reader must still verify the commit and parent in the repository.
    """
    try:
        receipt = json.loads(row["detail"])
        if not isinstance(receipt, dict) or row["status"] != "DELIVERED":
            return None
        branch = receipt.get("branch")
        saved, base = receipt.get("commit_sha"), receipt.get("base_sha")
        if (receipt.get("task_id") != task.id or receipt.get("repository") != task.repository
                or not isinstance(branch, str) or not branch.strip() or branch != row["label"]
                or saved != row["value"] or saved == base
                or not all(isinstance(sha, str) and re.fullmatch("[a-f0-9]{40}", sha)
                           and sha != "0" * 40 for sha in (saved, base))):
            return None
        return receipt
    except (KeyError, TypeError, ValueError, RecursionError):
        return None
