from dataclasses import replace
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1.cost_quality_benchmark import (
    BenchmarkContract, BenchmarkError, compare_arms, summarize_arm,
)


CONTRACT = BenchmarkContract('a'*40, 'b'*64, 'c'*64, 'd'*64, 'e'*64)


class Observations:
    def __init__(self, rows=()):
        self.rows = rows

    def get_task(self, task_id, event_limit=0):
        return SimpleNamespace(id=task_id, execution_id='exec-'+task_id, branch='a'*40,
                               status='READY_FOR_REVIEW', failure_classification='',validation_exit_code=0)

    def list_usage_observations(self, task_id):
        return self.rows

    def get_events(self, task_id):
        return ()


def summary(arm='A', **kw):
    return summarize_arm(Observations(), contract=CONTRACT, arm=arm, task_ids=['task'],delivery_task_id='task',
                         wall_seconds=10, verification_seconds=2, coordination_seconds=1, **kw)


def accepted():
    return {'contract_identity':CONTRACT.identity, 'artifact_digest':'f'*64,
            'evaluator_ref':'independent-hidden-v1', 'independent':True, 'verdict':'ACCEPT'}


def test_unknown_usage_and_subscription_cost_never_become_zero():
    a, b = summary(), summary('B')
    assert a['usage']['cost_micro_units']['total'] is None
    assert a['cash_cost'] is None and a['quota_units'] is None
    assert not a['independently_accepted']
    result = compare_arms(a, b)
    assert result['cash_savings_fraction'] is None
    assert set(result['blockers']) == {
        'attempt_coverage_unverified', 'independent_acceptance_missing',
        'cash_cost_unknown', 'tool_equivalence_unverified',
    }
    assert a['usage']['input_units']['known_total'] is None


def test_quality_and_cash_receipts_do_not_prove_whole_arm_coverage():
    a = summary(cash_cost=10, currency='USD', acceptance=accepted(),observed_tools_digest='d'*64)
    b = summary('B', cash_cost=4, currency='USD', acceptance=accepted(),observed_tools_digest='d'*64)
    assert a['independently_accepted'] and b['independently_accepted']
    assert (a['cash_cost'], b['cash_cost']) == (10, 4)
    a['whole_arm_accounting_coverage'] = b['whole_arm_accounting_coverage'] = 'verified'
    result = compare_arms(a,b)
    assert result['blockers'] == ['attempt_coverage_unverified']
    assert not result['comparable_cash_cost']
    assert result['cash_savings_fraction'] is None
    assert result['general_savings_claim'] is False
    b['contract_identity'] = replace(CONTRACT, base_commit='f'*40).identity
    with pytest.raises(BenchmarkError, match='comparison_mismatch'):
        compare_arms(a,b)


@pytest.mark.parametrize('value', [-1, float('nan'), float('inf'), True])
def test_measurements_reject_nonphysical_values(value):
    with pytest.raises(BenchmarkError, match='measurement_invalid'):
        summary(cash_cost=value, currency='USD')


def test_retry_role_usage_retains_unknown_fields():
    row = SimpleNamespace(execution_id='exec-task', role='executor', source_kind='assistant_message',
                          source_id='first', status='PARTIAL', input_units=5, output_units=3,
                          reasoning_units=None, cache_read_units=0, cache_write_units=None, cost_micro_units=8)
    other = SimpleNamespace(**{**row.__dict__, 'cost_micro_units':None, 'source_id':'second'})
    s = summarize_arm(Observations((row,other)), contract=CONTRACT, arm='B', task_ids=['task'],delivery_task_id='task',
                      wall_seconds=2, verification_seconds=0, coordination_seconds=0)
    assert s['usage']['input_units']['listed_observations_total'] == 10
    assert s['usage']['input_units']['total'] is None
    assert s['usage']['cost_micro_units'] == {
        'known_total':8, 'unknown_observations':1, 'listed_observations_total':None, 'total':None,
    }
    other.execution_id = 'old-execution'
    with pytest.raises(BenchmarkError, match='execution_mismatch'):
        summarize_arm(Observations((other,)), contract=CONTRACT, arm='B', task_ids=['task'],delivery_task_id='task',
                      wall_seconds=2, verification_seconds=0, coordination_seconds=0)


def test_untrusted_or_stale_acceptance_cannot_pass():
    claim = accepted()
    claim['independent'] = False
    assert not summary(acceptance=claim)['independently_accepted']
    claim['contract_identity'] = 'stale'
    with pytest.raises(BenchmarkError, match='acceptance_binding_invalid'):
        summary(acceptance=claim)


def test_duplicate_tasks_and_zero_baseline_do_not_make_savings():
    with pytest.raises(BenchmarkError, match='tasks_invalid'):
        summarize_arm(Observations(),contract=CONTRACT,arm='A',task_ids=['task','task'],delivery_task_id='task',
                      wall_seconds=1,verification_seconds=0,coordination_seconds=0)
    a = summary(cash_cost=0,currency='USD',acceptance=accepted())
    assert 'zero_baseline_cash_cost' in compare_arms(a,summary('B',cash_cost=0,currency='USD',acceptance=accepted()))['blockers']


def test_role_without_observations_keeps_total_unknown():
    row = SimpleNamespace(execution_id='exec-task', role='executor', source_kind='assistant_message',
                          source_id='first', status='PARTIAL', input_units=5, output_units=3,
                          reasoning_units=0, cache_read_units=0, cache_write_units=0, cost_micro_units=8)
    class Partial(Observations):
        def list_usage_observations(self, task_id):
            return (row,) if task_id == 'task' else ()
    s = summarize_arm(Partial(),contract=CONTRACT,arm='B',task_ids=['task','review'],delivery_task_id='task',
                      wall_seconds=2,verification_seconds=0,coordination_seconds=0)
    assert s['missing_usage_tasks'] == 1
    assert s['usage']['cost_micro_units']['known_total'] == 8
    assert s['usage']['cost_micro_units']['total'] is None


def test_quality_pass_after_timeout_cannot_become_completed_workflow():
    class TimedOut(Observations):
        def get_task(self,task_id,event_limit=0):
            task=super().get_task(task_id,event_limit=event_limit)
            task.status='FAILED'
            task.validation_exit_code=-1
            return task
    s=summarize_arm(TimedOut(),contract=CONTRACT,arm='B',task_ids=['task'],delivery_task_id='task',wall_seconds=600,
                    verification_seconds=2,coordination_seconds=1,acceptance=accepted())
    assert s['artifact_independently_accepted']
    assert not s['workflow_completed'] and not s['independently_accepted']


@pytest.mark.parametrize(
    ('failed_receipt', 'include_review', 'review_metered', 'subtotal', 'listed_total'),
    [
        ('missing', True, True, 110, 110),
        (None, True, True, 110, None),
        (25, True, True, 135, 135),
        (0, True, True, 110, 110),
        (25, False, True, 125, 125),
        (25, True, False, 125, None),
    ],
)
def test_attempt_receipts_do_not_certify_whole_arm_token_total(
    failed_receipt, include_review, review_metered, subtotal, listed_total,
):
    def receipt(task_id, source_id, tokens):
        optional = 0 if tokens is not None else None
        return SimpleNamespace(
            execution_id='exec-'+task_id, source_id=source_id, role='executor',
            source_kind='assistant_message', status='OBSERVED' if tokens is not None else 'UNKNOWN',
            input_units=tokens, output_units=optional, reasoning_units=optional,
            cache_read_units=optional, cache_write_units=optional, cost_micro_units=None,
        )

    class Attempts(Observations):
        def get_events(self, task_id):
            if task_id == 'task':
                return (
                    SimpleNamespace(type='EXECUTOR_RUNNING', id='started', metadata={}),
                    SimpleNamespace(type='EXECUTOR_FINISHED', id='failed', metadata={'classification':'codex_timeout'}),
                    SimpleNamespace(type='EXECUTOR_COMPLETED', id='successful-retry', metadata={}),
                )
            return ()

        def list_usage_observations(self, task_id):
            if task_id == 'review':
                return (receipt('review', 'review-request', 10),) if review_metered else ()
            rows = [receipt('task', 'successful-retry', 100)]
            if failed_receipt != 'missing':
                rows.insert(0, receipt('task', 'failed', failed_receipt))
            return tuple(rows)

    s = summarize_arm(
        Attempts(), contract=CONTRACT, arm='B', task_ids=['task', 'review'] if include_review else ['task'],
        delivery_task_id='task', wall_seconds=2, verification_seconds=0, coordination_seconds=0,
    )
    assert s['usage']['input_units']['total'] is None
    assert s['usage']['input_units']['known_total'] == subtotal
    assert s['usage']['input_units']['listed_observations_total'] == listed_total
    assert s['usage']['output_units']['known_total'] == 0
    assert s['whole_arm_accounting_coverage'] == 'unverified'
    assert s['usage']['cost_micro_units']['known_total'] is None
    assert s['cash_cost'] is None and s['quota_units'] is None

def _sqlite_report(*rows):
    from reverse_agent.platform_v1.run_store import TaskStore

    store = TaskStore(":memory:")
    ids = {}
    try:
        for index, (name, kind, source, status, tokens, cost, cache_write) in enumerate(rows):
            if name not in ids:
                ids[name] = store.create_task(title=name, executor_kind="codex", branch=CONTRACT.base_commit,
                                              repository="o/r", binding_ref="fixture")
            task = ids[name]
            store.append_usage_observation(
                task.id, observation_id=f"obs-{index}", execution_id=task.execution_id,
                role="executor", provider_id="fixture", model_id="fixture", source_kind=kind,
                source_id=source, status=status, input_units=tokens, output_units=0, reasoning_units=0,
                cache_read_units=0, cache_write_units=cache_write, cost_micro_units=cost,
            )
        store._conn.execute("PRAGMA query_only=ON")
        return summarize_arm(store, contract=CONTRACT, arm="A", task_ids=[t.id for t in ids.values()],
                             delivery_task_id=task.id, wall_seconds=1, verification_seconds=0, coordination_seconds=0)
    finally:
        store._conn.close()


@pytest.mark.parametrize("first, second, source, status", [
    ("native_summary", "magpie_measured", "gateway", "OBSERVED"),
    ("native_summary", "magpie_measured", "gateway", "PARTIAL"),
    ("assistant_message", "step_finish", "msg:1", "OBSERVED"),
    ("assistant_message", "assistant_message", "msg", "OBSERVED"),
    ("assistant_message", "unclassified", "other", "OBSERVED"),
])
def test_unreconciled_receipts_keep_sources_without_an_additive_total(first, second, source, status):
    report = _sqlite_report(("one", first, "msg", "PARTIAL", 20, 1, 0),
                            ("one", second, source, status, 30, 2, 0))
    for metric in report["usage"].values():
        assert metric["known_total"] is metric["listed_observations_total"] is metric["total"] is None
    assert report["non_additive_tasks"] == [report["delivery_task_id"]]
    assert sorted((r["source_kind"], r["input_units"]) for r in report["usage_rows"]) == sorted([
        (first, 20), (second, 30)])
    assert report["cash_cost"] is report["quota_units"] is None


def test_separate_executions_can_add_even_with_the_same_source_id():
    report = _sqlite_report(("one", "native_summary", "msg", "PARTIAL", 20, 1, 0),
                            ("two", "magpie_measured", "msg", "OBSERVED", 30, 2, 0))
    assert len({t["execution_id"] for t in report["tasks"]}) == 2
    assert report["usage"]["input_units"]["listed_observations_total"] == 50
    assert report["usage"]["input_units"]["total"] is None
    assert report["usage"]["cost_micro_units"]["known_total"] == 3
    assert report["cash_cost"] is None


@pytest.mark.parametrize("tokens, status, cache_write, cost, expected", [
    (30, "OBSERVED", 0, 0, None), (0, "PARTIAL", None, 0, None),
    (0, "PARTIAL", 0, 0, None), (0, "OBSERVED", 0, 0, 0),
    (30, "OBSERVED", 0, 7, 7), (30, "OBSERVED", 0, None, None),
])
def test_reported_cost_is_not_cash(tokens, status, cache_write, cost, expected):
    report = _sqlite_report(("one", "magpie_measured", "source", status, tokens, cost, cache_write))
    metric = report["usage"]["cost_micro_units"]
    assert metric["known_total"] == metric["listed_observations_total"] == expected
    assert metric["unknown_observations"] == int(expected is None)
    assert report["usage_rows"][0]["cost_micro_units"] == cost
    assert report["usage_rows"][0]["reported_cost_known"] == (expected is not None)
    assert report["usage"]["input_units"]["known_total"] == tokens
    assert metric["total"] is report["cash_cost"] is report["quota_units"] is None


def test_unpriced_row_does_not_erase_independent_known_cost():
    report = _sqlite_report(("one", "assistant_message", "m1", "OBSERVED", 20, 7, 0),
                            ("one", "assistant_message", "m2", "OBSERVED", 30, 0, 0))
    assert report["usage"]["cost_micro_units"] == {
        "known_total": 7, "unknown_observations": 1, "listed_observations_total": None, "total": None,
    }

def test_missing_source_cannot_establish_a_subtotal():
    row = SimpleNamespace(execution_id="exec-task", status="OBSERVED", input_units=30, output_units=0,
                          reasoning_units=0, cache_read_units=0, cache_write_units=0, cost_micro_units=7)
    report = summarize_arm(Observations([row]), contract=CONTRACT, arm="A", task_ids=["task"],
                           delivery_task_id="task", wall_seconds=1, verification_seconds=0, coordination_seconds=0)
    assert report["usage_rows"][0]["input_units"] == 30
    assert report["usage_rows"][0]["source_kind"] is None
    assert report["usage"]["input_units"]["known_total"] is None
    assert report["usage"]["cost_micro_units"]["known_total"] is None


def test_absent_counter_is_not_priced_zero():
    row = SimpleNamespace(execution_id="exec-task", status="OBSERVED", role="executor", source_id="m1",
                          source_kind="assistant_message", input_units=0, output_units=0,
                          reasoning_units=0, cache_read_units=0, cost_micro_units=0)
    report = summarize_arm(Observations([row]), contract=CONTRACT, arm="A", task_ids=["task"],
                           delivery_task_id="task", wall_seconds=1, verification_seconds=0, coordination_seconds=0)
    assert report["usage"]["cost_micro_units"]["known_total"] is None
    assert report["usage"]["input_units"]["known_total"] == 0


@pytest.mark.parametrize("first, second, role, separate, expected", [
    ({}, {}, "executor", False, None),
    ({"messageID": "a"}, {"messageID": "b"}, "executor", False, None),
    ({"id": "p1"}, {"id": "p2"}, "executor", False, None),
    ("a", "a", "reviewer", False, None),
    ("a", {"messageID": "a", "id": "p2"}, "reviewer", False, None),
    ({"messageID": "a", "id": "p1"}, {"messageID": "a", "id": "p1"}, "reviewer", False, None),
    ("a", "b", "reviewer", False, 50),
    ("a", "a", "executor", True, 50),
    ({"messageID": "a", "id": "p1"}, {"messageID": "a", "id": "p2"}, "executor", False, 50),
], ids=["derived-message", "derived-part", "part-as-message", "cross-role-message",
        "cross-role-summary-step", "cross-role-step", "distinct-messages", "distinct-executions", "distinct-parts"])
def test_producer_receipt_independence(first, second, role, separate, expected):
    from reverse_agent.platform_v1.opencode_evidence import _usage_candidate
    from reverse_agent.platform_v1.run_store import TaskStore

    store = TaskStore(":memory:")
    tasks = []
    try:
        for units, identity, actor in [(20, first, "executor"), (30, second, role)]:
            if not tasks or separate:
                tasks.append(store.create_task(title="fixture", executor_kind="opencode", branch=CONTRACT.base_commit,
                                               repository="o/r", binding_ref="fixture"))
            message = isinstance(identity, str) or identity == {}
            value = {"id": identity} if isinstance(identity, str) else dict(identity)
            value.update(tokens={"input": units, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                         cost=0.000001)
            receipt = _usage_candidate(value, source_kind="assistant_message" if message else "step_finish",
                                       fallback_model_id="fixture/model")
            receipt.pop("message_identity")
            task = tasks[-1]
            store.append_usage_observation(task.id, observation_id=f"obs-{units}", execution_id=task.execution_id,
                                           role=actor, **receipt)
        store._conn.execute("PRAGMA query_only=ON")
        report = summarize_arm(store, contract=CONTRACT, arm="A", task_ids=[t.id for t in tasks],
                               delivery_task_id=task.id, wall_seconds=1, verification_seconds=0, coordination_seconds=0)
    finally:
        store._conn.close()
    assert sorted(r["input_units"] for r in report["usage_rows"]) == [20, 30]
    assert report["usage"]["input_units"]["known_total"] == expected
    assert report["usage"]["input_units"]["listed_observations_total"] == expected
    assert report["usage"]["cost_micro_units"]["known_total"] == (2 if expected else None)
    assert report["non_additive_tasks"] == ([] if expected else [task.id])
    assert all(metric["total"] is None for metric in report["usage"].values())
    assert report["cash_cost"] is report["quota_units"] is None
