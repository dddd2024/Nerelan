"""Provider-free comparison of frozen tasks using existing usage observations.

These records are evidence, never execution authority. Missing cash/quota facts
remain unknown; provider-reported cost is not a subscription cash invoice.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import re
from typing import Any, Mapping, Sequence


class BenchmarkError(ValueError):
    pass


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def _sha(value: str, length: int) -> str:
    if not isinstance(value, str) or not re.fullmatch(f"[0-9a-f]{{{length}}}", value):
        raise BenchmarkError("benchmark_identity_invalid")
    return value


@dataclass(frozen=True)
class BenchmarkContract:
    base_commit: str
    requirements_digest: str
    acceptance_digest: str
    tools_digest: str
    resource_budget_digest: str

    def __post_init__(self) -> None:
        _sha(self.base_commit, 40)
        for value in (self.requirements_digest, self.acceptance_digest,
                      self.tools_digest, self.resource_budget_digest):
            _sha(value, 64)

    @property
    def identity(self) -> str:
        return digest(self.__dict__)


def _nonnegative(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or value < 0:
        raise BenchmarkError("benchmark_measurement_invalid")
    return float(value)


_TOKEN_FIELDS = ('input_units', 'output_units', 'reasoning_units', 'cache_read_units', 'cache_write_units')
_USAGE_FIELDS = (*_TOKEN_FIELDS, 'cost_micro_units')


def _non_additive(rows: Sequence[Any]) -> bool:
    """One task/current execution. Never choose a preferred meter in an E1 report."""
    kinds = set()
    identities = set()
    for row in rows:
        status = getattr(row, 'status', None)
        if status == 'UNKNOWN' and all(getattr(row, key, None) is None for key in _USAGE_FIELDS):
            continue
        if status not in ('OBSERVED', 'PARTIAL'):
            return True
        kind, source = getattr(row, 'source_kind', None), getattr(row, 'source_id', None)
        if kind not in {'native_summary', 'magpie_measured', 'assistant_message', 'step_finish'} or not isinstance(source, str) or not source:
            return True
        if not getattr(row, 'role', None):
            return True
        # Roles do not establish independent usage for the same producer receipt.
        key = (kind, source)
        if key in identities:
            return True
        identities.add(key)
        kinds.add(kind)
    # Aggregate meters may already include every other receipt in this execution.
    if kinds & {'native_summary', 'magpie_measured'} and len(identities) > 1:
        return True
    for kind, source in identities:
        # Numeric fingerprints can change for one call. A lone row needs no addition.
        if len(identities) > 1 and source.startswith('derived-'):
            return True
        if kind == 'step_finish':
            message, _, part = source.rpartition(':')
            if not message or not part or ('assistant_message', message) in identities:
                return True
            # Without messageID the producer can hash the part ID for both fields.
            if len(identities) > 1 and (part.startswith('derived-') or (
                message.startswith('msg-') and part == 'part-' + message[4:]
            )):
                return True
    return False


def _reported_value(row: Any, field: str) -> int | None:
    value = getattr(row, field, None)
    if type(value) is not int or value < 0:
        return None
    if field == 'cost_micro_units' and value == 0:
        # Same zero evidence required by TaskStore._summarize_usage_observations.
        counters = [getattr(row, key, None) for key in _TOKEN_FIELDS]
        if getattr(row, 'status', None) != 'OBSERVED' or any(type(n) is not int or n != 0 for n in counters):
            return None
    return value


def summarize_arm(store: Any, *, contract: BenchmarkContract, arm: str,
                  task_ids: Sequence[str], delivery_task_id: str, wall_seconds: float,
                  verification_seconds: float, coordination_seconds: float,
                  cash_cost: float | None = None, currency: str | None = None,
                  quota_units: float | None = None, human_seconds: float | None = None,
                  observed_tools_digest: str | None = None,
                  acceptance: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Read the supplied tasks' usage observations, not a closed whole-arm ledger.

    A caller's task IDs do not attest the complete set of planning, execution and
    review attempts. Acceptance also comes from a trusted independent evaluator;
    this function checks its binding, not reviewer independence.
    """
    if not isinstance(arm, str) or not arm or len(arm) > 80 or any(ord(c) < 32 for c in arm):
        raise BenchmarkError("benchmark_arm_invalid")
    if not task_ids or len(set(task_ids)) != len(task_ids):
        raise BenchmarkError("benchmark_tasks_invalid")
    if delivery_task_id not in task_ids:
        raise BenchmarkError("benchmark_delivery_task_invalid")
    wall, verification, coordination = map(_nonnegative, (wall_seconds, verification_seconds, coordination_seconds))
    if any(x is None for x in (wall, verification, coordination)):
        raise BenchmarkError("benchmark_measurement_required")
    cash, quota, human = map(_nonnegative, (cash_cost, quota_units, human_seconds))
    if observed_tools_digest is not None:
        _sha(observed_tools_digest, 64)
    if (cash is None) != (currency is None) or (currency is not None and not re.fullmatch('[A-Z]{3}', currency)):
        raise BenchmarkError("benchmark_currency_invalid")
    rows = []
    non_additive_tasks = []
    usage_rows = []
    tasks = []
    native_usage = []
    missing_usage_tasks = 0
    for task_id in task_ids:
        task = store.get_task(task_id, event_limit=0)
        if task.branch != contract.base_commit:
            raise BenchmarkError("benchmark_base_mismatch")
        tasks.append({"task_id":task.id, "execution_id":task.execution_id,
                      "status":task.status, "failure_classification":task.failure_classification,
                      "validation_exit_code":task.validation_exit_code})
        # Native account CLIs expose token counters separately from dollar cost.
        # Preserve provider definitions; do not silently combine unlike counters.
        for event in store.get_events(task_id):
            usage = event.metadata.get('token_usage')
            if event.type != 'EXECUTOR_COMPLETED' or not isinstance(usage, dict):
                continue
            keys = ('input_tokens', 'output_tokens', 'cached_input_tokens')
            if not all(type(usage.get(key)) is int and usage[key] >= 0 for key in keys):
                continue
            native_usage.append({'task_id':task_id, 'event_id':event.id,
                                 'executor':event.metadata.get('executor_kind'),
                                 'counters':{key:usage[key] for key in keys}})
        observations = store.list_usage_observations(task_id)
        if not observations:
            missing_usage_tasks += 1
        for row in observations:
            if row.execution_id != task.execution_id:
                raise BenchmarkError("benchmark_execution_mismatch")
            rows.append(row)
            usage_rows.append({
                'task_id': task_id, 'source_kind': getattr(row, 'source_kind', None),
                'role': getattr(row, 'role', None), 'status': getattr(row, 'status', None),
                'reported_cost_known': _reported_value(row, 'cost_micro_units') is not None,
                **{field: getattr(row, field, None) for field in _USAGE_FIELDS},
            })
        if _non_additive(observations):
            non_additive_tasks.append(task_id)
    # Even complete counters on present rows cannot establish that all attempts
    # were observed. Preserve numeric observations separately, including true zero.
    metrics = {}
    for field in _USAGE_FIELDS:
        values = [_reported_value(row, field) for row in rows]
        known = [value for value in values if value is not None]
        subtotal = sum(known) if known and not non_additive_tasks else None
        metrics[field] = {
            "known_total": subtotal,
            "unknown_observations": len(values) - len(known),
            "listed_observations_total": (
                subtotal if not missing_usage_tasks and len(known) == len(values) else None
            ),
            "total": None,
        }
    accepted = False
    artifact_accepted = False
    delivery = next(task for task in tasks if task['task_id'] == delivery_task_id)
    workflow_completed = delivery['status'] in {'READY_FOR_REVIEW', 'COMPLETED'} and delivery['validation_exit_code'] == 0
    receipt = None
    if acceptance is not None:
        required = {'contract_identity', 'artifact_digest', 'evaluator_ref', 'independent', 'verdict'}
        if set(acceptance) != required or acceptance['contract_identity'] != contract.identity:
            raise BenchmarkError("benchmark_acceptance_binding_invalid")
        _sha(acceptance['artifact_digest'], 64)
        if (type(acceptance['independent']) is not bool or acceptance['verdict'] not in {'ACCEPT', 'REJECT'}
                or not isinstance(acceptance['evaluator_ref'], str) or not acceptance['evaluator_ref']
                or len(acceptance['evaluator_ref']) > 200):
            raise BenchmarkError("benchmark_acceptance_invalid")
        receipt = dict(acceptance)
        artifact_accepted = receipt['independent'] and receipt['verdict'] == 'ACCEPT'
        accepted = artifact_accepted and workflow_completed
    return {'schema_version':1, 'authority':'NONE', 'contract_identity':contract.identity,
            'arm':arm, 'tasks':tasks, 'usage':metrics, 'usage_observation_count':len(rows),
            'delivery_task_id':delivery_task_id,
            'missing_usage_tasks':missing_usage_tasks,
            'usage_rows': usage_rows, 'non_additive_tasks': non_additive_tasks,
            'cost_scope': 'reported_micro_units_only',
            'usage_note': ('来源可能重叠或无法核对，分行列示，不合计。' if non_additive_tasks else
                           '仅统计已列回执。') + '原始行的零费用可能未定价。报告费用不代表现金支出或订阅扣量。',
            'whole_arm_accounting_coverage':'unverified',
            'native_usage':native_usage,
            'observed_tools_digest':observed_tools_digest,
            'wall_seconds':wall, 'verification_seconds':verification, 'coordination_seconds':coordination,
            'cash_cost':cash, 'currency':currency, 'quota_units':quota, 'human_seconds':human,
            'independently_accepted':accepted, 'artifact_independently_accepted':artifact_accepted,
            'workflow_completed':workflow_completed, 'acceptance':receipt}


def compare_arms(left: Mapping[str, Any], right: Mapping[str, Any]) -> dict[str, Any]:
    if left['contract_identity'] != right['contract_identity'] or left['arm'] == right['arm']:
        raise BenchmarkError("benchmark_comparison_mismatch")
    # No current summary producer independently binds a complete attempt set.
    # Neither reported cash nor a pre-existing summary can override that gap.
    reasons = ['attempt_coverage_unverified']
    if any(x['observed_tools_digest'] is None for x in (left, right)):
        reasons.append('tool_equivalence_unverified')
    elif left['observed_tools_digest'] != right['observed_tools_digest']:
        reasons.append('tool_mismatch')
    if not all(x['independently_accepted'] for x in (left, right)):
        reasons.append('independent_acceptance_missing')
    if any(x['cash_cost'] is None for x in (left, right)):
        reasons.append('cash_cost_unknown')
    elif left['currency'] != right['currency']:
        reasons.append('currency_mismatch')
    elif left['cash_cost'] == 0:
        reasons.append('zero_baseline_cash_cost')
    return {'schema_version':1, 'scope':'SINGLE_FROZEN_TASK', 'general_savings_claim':False,
            'contract_identity':left['contract_identity'], 'comparable_cash_cost':False,
             'cash_savings_fraction':None,
            'blockers':reasons}
