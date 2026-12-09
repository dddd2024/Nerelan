"""Resource-chain wiring: capability lookups, group sync in a live host, hold reasons.

Each test pins an integration gap found by the 2026-12-09 resource-chain audit: the
piece existed and had unit tests, but the production path never reached it.
"""
from __future__ import annotations

import json
from pathlib import Path

from reverse_agent.platform_v1 import capability_benchmarks as cb
from reverse_agent.platform_v1 import group_sync
from reverse_agent.platform_v1.model_router import served_model
from reverse_agent.platform_v1.routing_capabilities import owner_entry


def _snapshot(snapshot_id: str = "public-leaderboards@2026-10-20", families: dict | None = None) -> dict:
    row = {"benchmark": "swe_bench_verified", "source": "vals.ai", "url": "https://www.vals.ai/benchmarks/swebench",
           "retrieved_at": "2026-10-20", "variant": "v"}
    return {"version": 1, "snapshot_id": snapshot_id, "families": families or {
        "glm-5.3": {"aliases": ["glm-5.3", "workbuddy/glm-5.3"], "scores": [dict(row, score=90.0)]},
        "gpt-6.1-sol": {"aliases": ["gpt-6.1-sol"], "scores": [dict(row, score=95.0)]},
        "deepseek-v4.1-flash": {"aliases": ["deepseek-v4.1-flash"], "scores": [dict(row, score=70.0)]},
    }}


class TestGroupIdentityReachesItsBenchmark:
    """group_sync declares ``glm-5-3``; the leaderboards say ``glm-5.3``."""

    def test_dashed_group_identity_resolves_to_the_dotted_family(self):
        index = cb.alias_index(_snapshot())
        groups = {"group/nerelan-glm-5-3": {"identity": "glm-5-3", "members": ["trae-cn/glm-5.3"]},
                  "group/nerelan-gpt-6-1-sol": {"identity": "gpt-6-1-sol", "members": ["copilot/gpt-6.1-sol"]},
                  "group/nerelan-deepseek-v4-1-flash": {"identity": "deepseek-v4-1-flash", "members": []}}
        for group, family in (("group/nerelan-glm-5-3", "glm-5.3"), ("group/nerelan-gpt-6-1-sol", "gpt-6.1-sol"),
                              ("group/nerelan-deepseek-v4-1-flash", "deepseek-v4.1-flash")):
            assert cb.resolve_family(served_model(group, groups), index) == family

    def test_provider_case_and_namespace_still_resolve(self):
        index = cb.alias_index(_snapshot())
        assert cb.resolve_family("zcode/GLM-5.3", index) == "glm-5.3"
        assert cb.resolve_family("raccoon/sn-glm-5-3", index) is None  # not an alias here: never a substring

    def test_a_spelling_two_families_share_resolves_to_neither(self):
        row = _snapshot()["families"]["glm-5.3"]["scores"]
        index = cb.alias_index(_snapshot(families={
            "m-1.5": {"aliases": ["m-1.5"], "scores": row},
            "m-1-5": {"aliases": ["m-1-5"], "scores": row},
        }))
        assert cb.resolve_family("m-1.5", index) == "m-1.5"  # exact ids keep their own family
        assert cb.resolve_family("m_1_5", index) is None

    def test_owner_table_entry_matches_the_group_spelling(self):
        table = {"glm-5.3": {"tiers": {"code": 4}}}
        assert owner_entry(table, "glm-5-3") == {"tiers": {"code": 4}}
        assert owner_entry(table, "trae-cn/GLM-5.3") == {"tiers": {"code": 4}}
        assert owner_entry(table, "glm-5-4") == {}


class TestPackagedSnapshotSupplementsTheAdoptedOne:
    def test_adopted_families_win_and_packaged_ones_fill_the_gaps(self, tmp_path, monkeypatch):
        row = _snapshot()["families"]["glm-5.3"]["scores"]
        state = tmp_path / "model_setup_state.json"
        packaged = tmp_path / "packaged.json"
        monkeypatch.setattr(cb, "PACKAGED_SNAPSHOT", packaged)
        adopted = _snapshot("adopted@2026-10-20", families={
            "glm-5.3": {"aliases": ["glm-5.3"], "scores": [dict(row[0], score=10.0)]},
            "kimi-k3": {"aliases": ["kimi-k3"], "scores": [dict(row[0], score=20.0)]},
        })
        shipped = _snapshot("packaged@2026-12-09", families={
            "glm-5.3": {"aliases": ["glm-5.3", "glm-5.3-max"], "scores": [dict(row[0], score=99.0)]},
            "glm-5.4": {"aliases": ["glm-5.4", "zcode/glm-5.4"], "scores": [dict(row[0], score=95.0)]},
            "minimax-m4": {"aliases": ["minimax-m4"], "scores": [dict(row[0], score=50.0)]},
        })
        (tmp_path / cb.SNAPSHOT_FILE).write_text(json.dumps(adopted), encoding="utf-8")
        packaged.write_text(json.dumps(shipped), encoding="utf-8")
        priors = cb.read_benchmark_priors(state)
        assert priors.snapshot_id == "adopted@2026-10-20"
        assert priors.lookup("glm-5.3", "code")["snapshot_id"] == "adopted@2026-10-20"
        assert priors.lookup("glm-5-4", "code")["snapshot_id"] == "packaged@2026-12-09"
        assert priors.family("zcode/GLM-5.4") == "glm-5.4" and priors.family("minimax-m4") == "minimax-m4"
        assert priors.family("glm-5.3-max") is None  # an adopted family's packaged aliases are not merged

    def test_a_store_without_an_adopted_snapshot_uses_the_packaged_one(self, tmp_path, monkeypatch):
        packaged = tmp_path / "packaged.json"
        packaged.write_text(json.dumps(_snapshot("public-leaderboards@2026-12-09")), encoding="utf-8")
        monkeypatch.setattr(cb, "PACKAGED_SNAPSHOT", packaged)
        priors = cb.read_benchmark_priors(tmp_path / "model_setup_state.json")
        assert priors is not None and priors.family("trae-cn/glm-5.3") == "glm-5.3"

    def test_the_shipped_snapshot_is_valid(self):
        assert cb.read_snapshot(cb.PACKAGED_SNAPSHOT) is not None


class _FakeStore:
    def __init__(self):
        self.bound: list[tuple[str, tuple[str, ...], str]] = []

    def list_connections_public(self):
        return [{"connection_id": "magpie"}]

    def bind_connection_models(self, connection_id, model_ids, executor):
        self.bound.append((connection_id, tuple(model_ids), executor))
        return {"created": [f"{connection_id}-{m}-{executor}" for m in model_ids], "reused": []}


class TestPeriodicGroupSyncBindsInTheLiveStore:
    def test_apply_uses_the_hosts_store_not_a_second_one(self, tmp_path, monkeypatch):
        state = tmp_path / "model_setup_state.json"
        state.write_text('{"version":1,"connections":[],"bindings":[]}', encoding="utf-8")

        def no_second_store(*args, **kwargs):
            raise AssertionError("a second ModelProfileStore on the host's state file")
        monkeypatch.setattr("reverse_agent.model_access.store.ModelProfileStore", no_second_store)
        live = _FakeStore()
        plan = {"groups": {"group/nerelan-glm-5-4": {"identity": "glm-5-4", "members": ["zcode/GLM-5.4"]}},
                "diff": {"added": ["group/nerelan-glm-5-4"], "updated": []}}
        ran, receipt = group_sync.maybe_periodic_group_sync(
            state, env={"REVERSE_AGENT_MAGPIE": "1"}, now_monotonic=1.0, planner=lambda **_: plan,
            magpie_runner=lambda args, **_: (0, "", ""), store=live)
        assert ran and receipt["bindings_created"]
        assert {executor for _, _, executor in live.bound} == set(group_sync._GROUP_SYNC_EXECUTORS)
        assert all(models == ("group/nerelan-glm-5-4",) for _, models, _ in live.bound)

    def test_the_coordinator_syncs_while_tasks_run(self, tmp_path, monkeypatch):
        from reverse_agent.platform_v1.unattended_coordinator import UnattendedCoordinator
        (tmp_path / "model_setup_state.json").write_text("{}", encoding="utf-8")
        monkeypatch.setenv("REVERSE_AGENT_TASK_DB_DIR", str(tmp_path))
        seen = {}

        def fake_sync(state_path, **kwargs):
            seen.update(kwargs, state_path=state_path)
            return True, {}
        monkeypatch.setattr(group_sync, "maybe_periodic_group_sync", fake_sync)
        coordinator = UnattendedCoordinator.__new__(UnattendedCoordinator)
        import threading
        coordinator._lifecycle_lock = threading.Lock()
        coordinator._batch_threads = {object()}  # a batch is running
        coordinator.binding_store = live = _FakeStore()
        coordinator._maybe_periodic_group_sync()
        assert seen["store"] is live and Path(seen["state_path"]).name == "model_setup_state.json"


class TestHeldTasksSayWhy:
    def test_status_lists_the_last_refusal_per_task_and_forgets_dispatched_ones(self):
        from reverse_agent.platform_v1.unattended_coordinator import UnattendedCoordinator
        coordinator = UnattendedCoordinator.__new__(UnattendedCoordinator)
        coordinator._note_held("task-a", "QUOTA_WAIT:weekly_pace")
        coordinator._note_held("task-b", "window_wip_limit_reached")
        coordinator._note_held("task-a", "QUOTA_WAIT:pool_concurrency")
        view = {row["task_id"]: row["reason"] for row in coordinator._held_view()}
        assert view == {"task-a": "QUOTA_WAIT:pool_concurrency", "task-b": "window_wip_limit_reached"}
        coordinator.__dict__["_held_reasons"].pop("task-a")
        assert [row["task_id"] for row in coordinator._held_view()] == ["task-b"]

    def test_the_view_stays_bounded(self):
        from reverse_agent.platform_v1.unattended_coordinator import UnattendedCoordinator
        coordinator = UnattendedCoordinator.__new__(UnattendedCoordinator)
        for n in range(UnattendedCoordinator.HELD_VIEW_LIMIT * 5):
            coordinator._note_held(f"task-{n}", "QUOTA_WAIT:x")
        assert len(coordinator.__dict__["_held_reasons"]) <= UnattendedCoordinator.HELD_VIEW_LIMIT * 4
        assert len(coordinator._held_view()) == UnattendedCoordinator.HELD_VIEW_LIMIT


def test_owner_entry_never_crosses_upstreams_and_ambiguity_decides_nothing():
    from reverse_agent.platform_v1.routing_capabilities import owner_entry
    table = {"trae-cn/glm-5.3": {"code": 2}}
    assert owner_entry(table, "trae-cn/glm-5-3") == {"code": 2}
    assert owner_entry(table, "workbuddy/glm-5.3") == {}  # another upstream's measurement
    assert owner_entry({"glm-5.3": {"code": 4}}, "workbuddy/glm-5-3") == {"code": 4}
    assert owner_entry({"glm-5.3": {"code": 4}, "glm_5_3": {"code": 1}}, "group/glm-5-3") == {}
