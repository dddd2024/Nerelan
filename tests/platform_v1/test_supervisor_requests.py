"""Supervisor requests (Owner decision 2026-11-10). Provider-free: no server, model or dispatch."""
from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1 import supervisor_requests
from reverse_agent.platform_v1.control_store import OWNER_WINDOW_MODE, OWNER_WINDOW_RECEIPT
from reverse_agent.platform_v1.quick_start import PRESETS
from reverse_agent.platform_v1.run_store import TaskStoreError
from reverse_agent.platform_v1.supervisor_requests import DIRECTORY, SupervisorRequests

from test_owner_window import setup, untouched  # noqa: F401 - shared fixture (rootdir import mode)

_spec = importlib.util.spec_from_file_location(
    "supervisor_land", Path(__file__).resolve().parents[2] / "scripts" / "supervisor_land.py")
LAND = importlib.util.module_from_spec(_spec)
sys.modules["supervisor_land"] = LAND
_spec.loader.exec_module(LAND)


@pytest.fixture
def state(setup, tmp_path, monkeypatch):  # noqa: F811
    """The host's state directory, with supervisor activation turned on by the Owner."""
    monkeypatch.setattr(setup.host._store, "_state_path", tmp_path / "model_setup_state.json", raising=False)
    settings = tmp_path / "owner_window_settings.json"
    settings.write_text(json.dumps({"supervisor_activation": True}), encoding="utf-8")
    return settings


def digest(setup, preset, *goals):  # noqa: F811
    admission = setup.host._owner_window_admission
    ids = [goal.id for goal in goals]
    report = admission.preflight(ids, **admission.supervisor_request(ids, preset))
    assert report["ok"] is True, report["checks"]
    return report["card_digest"]


class TestPresetBounds:
    @pytest.mark.parametrize("preset", sorted(PRESETS))
    def test_the_request_is_the_preset(self, setup, state, preset):  # noqa: F811
        goal = setup.planned("a", "codex", "pinned", tasks=2)
        request = setup.host._owner_window_admission.supervisor_request([goal.id], preset)
        values = PRESETS[preset]
        assert "goal_ids" not in request
        assert request["hours"] == float(values["hours"])
        assert request["max_concurrent"] == values["max_concurrent"]
        assert request["max_retries"] == values["max_retries"]
        assert request["max_token_units"] == values["max_token_units"]
        assert request["max_tasks"] == (0 if values.get("continuous") else 2 * (1 + values["max_retries"]))
        assert request.get("continuous", False) == values.get("continuous", False)
        assert request["max_cost_micro_units"] == 0

    @pytest.mark.parametrize("preset", ["", "month", None, 3])
    def test_an_unknown_preset_is_refused(self, setup, state, preset):  # noqa: F811
        goal = setup.planned("a", "codex", "pinned")
        with pytest.raises(TaskStoreError, match="owner_window_preset_invalid"):
            setup.host._owner_window_admission.supervisor_request([goal.id], preset)

    @pytest.mark.parametrize("goal_ids", [[], "g1", None, [3], ["bad id"]])
    def test_malformed_goal_ids_are_refused(self, setup, state, goal_ids):  # noqa: F811
        with pytest.raises(TaskStoreError, match="owner_window_request_invalid"):
            setup.host._owner_window_admission.supervisor_request(goal_ids, "day")


class TestSupervisorActivation:
    def test_it_activates_with_a_receipt_that_says_a_supervisor_asked(self, setup, state):  # noqa: F811
        a, b = setup.planned("a", "codex", "pinned"), setup.planned("b", "opencode", "free")
        window = setup.host._owner_window_admission.admit_from_supervisor(
            [a.id, b.id], preset="day", card_digest=digest(setup, "day", a, b), requested_by="claude-supervisor")
        assert window.confirmation_mode == OWNER_WINDOW_MODE and window.status == "ACTIVE"
        rows = setup.db._conn.execute("SELECT evidence_json FROM platform_operation_receipts WHERE operation_type = ?",
                                      (OWNER_WINDOW_RECEIPT,)).fetchall()
        evidence = [json.loads(row["evidence_json"]) for row in rows]
        assert len(evidence) == 2
        assert {item["mechanism"] for item in evidence} == {
            "supervisor request file under the Owner's standing delegation; preset bounds only"}
        assert {item["requested_by"] for item in evidence} == {"claude-supervisor"}
        assert {item["envelope"]["max_retries"] for item in evidence} == {PRESETS["day"]["max_retries"]}

    def test_it_is_off_by_default(self, setup, state):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        card = digest(setup, "day", a)
        state.unlink()
        with pytest.raises(TaskStoreError, match="owner_window_supervisor_activation_disabled"):
            setup.host._owner_window_admission.admit_from_supervisor([a.id], preset="day", card_digest=card)
        untouched(setup, a)

    def test_strict_terminal_mode_refuses_it(self, setup, state):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        card = digest(setup, "day", a)
        state.write_text(json.dumps({"confirmation": "terminal", "supervisor_activation": True}), encoding="utf-8")
        with pytest.raises(TaskStoreError, match="owner_window_supervisor_activation_disabled"):
            setup.host._owner_window_admission.admit_from_supervisor([a.id], preset="day", card_digest=card)
        untouched(setup, a)

    @pytest.mark.parametrize("content", ['{"supervisor_activation": "yes"}', '{"supervisor_activation": 1}', "[]"])
    def test_bad_settings_fail_closed(self, setup, state, content):  # noqa: F811
        state.write_text(content, encoding="utf-8")
        with pytest.raises(TaskStoreError, match="owner_window_settings_invalid"):
            setup.host._owner_window_admission.supervisor_enabled()

    def test_another_presets_digest_is_refused(self, setup, state):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        card = digest(setup, "trial", a)
        with pytest.raises(TaskStoreError, match="owner_window_scope_changed"):
            setup.host._owner_window_admission.admit_from_supervisor([a.id], preset="week", card_digest=card)
        untouched(setup, a)

    def test_a_goal_replanned_after_the_preflight_is_refused(self, setup, state):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        card = digest(setup, "day", a)
        replanned = setup.host._goal_service.plan(a.id, expected_revision=a.revision, tasks=[
            {"id": "T0", "title": "Different", "instruction": "Other work"}]).goal
        with pytest.raises(TaskStoreError, match="owner_window_scope_changed"):
            setup.host._owner_window_admission.admit_from_supervisor([a.id], preset="day", card_digest=card)
        untouched(setup, replanned)

    @pytest.mark.parametrize("card", ["", "x" * 64, None])
    def test_a_malformed_digest_is_refused(self, setup, state, card):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        with pytest.raises(TaskStoreError, match="owner_window_card_digest_invalid"):
            setup.host._owner_window_admission.admit_from_supervisor([a.id], preset="day", card_digest=card)
        untouched(setup, a)

    def test_the_terminal_and_card_surfaces_keep_their_receipt_text(self):
        from reverse_agent.platform_v1 import owner_window
        assert owner_window._MECHANISMS["terminal"] == "owner typed a one-time code at the host terminal"
        assert owner_window._MECHANISMS["ui"] == "owner pressed Start on the Nerelan confirmation card"


class TestRequestFiles:
    def put(self, state, name, payload, suffix=".request.json"):
        directory = state.parent / DIRECTORY
        directory.mkdir(exist_ok=True)
        path = directory / f"{name}{suffix}"
        path.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")
        return path

    def result(self, state, name):
        return json.loads((state.parent / DIRECTORY / f"{name}.result.json").read_text(encoding="utf-8"))

    def test_preflight_then_activate_through_files(self, setup, state):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        watcher = SupervisorRequests(setup.host)
        request = self.put(state, "aaaaaaaa", {"action": "preflight", "preset": "trial", "goal_ids": [a.id]})
        assert watcher.poll_once() == 1 and not request.exists()
        report = self.result(state, "aaaaaaaa")
        assert report["ok"] is True and report["result"]["ok"] is True
        self.put(state, "bbbbbbbb", {"action": "activate", "preset": "trial", "goal_ids": [a.id],
                                     "card_digest": report["result"]["card_digest"], "requested_by": "test"})
        assert watcher.poll_once() == 1
        activated = self.result(state, "bbbbbbbb")
        assert activated["ok"] is True and activated["result"]["status"] == "ACTIVE"
        assert len(setup.host._control_store.list_windows()) == 1
        assert watcher.poll_once() == 0  # the request file is gone: it cannot run twice
        assert len(setup.host._control_store.list_windows()) == 1

    def test_status_is_answered_while_a_slow_preflight_runs(self, setup, state, monkeypatch):  # noqa: F811
        # #1881: a preflight can take minutes on a large live pool; the watcher thread
        # must keep answering status (and stop/retry) requests meanwhile.
        import threading
        a = setup.planned("a", "codex", "pinned")
        admission = setup.host._owner_window_admission
        entered, release = threading.Event(), threading.Event()
        original = admission.preflight

        def slow_preflight(goal_ids, **request):
            entered.set()
            assert release.wait(10)
            return original(goal_ids, **request)
        monkeypatch.setattr(admission, "preflight", slow_preflight)
        watcher = SupervisorRequests(setup.host)
        slow = self.put(state, "aaaaaaaa", {"action": "preflight", "preset": "trial", "goal_ids": [a.id]})
        queued = self.put(state, "aaaaaaab", {"action": "preflight", "preset": "trial", "goal_ids": [a.id]})
        self.put(state, "bbbbbbbb", {"action": "status"})
        assert watcher.poll_once(background=True) == 1
        assert entered.wait(10) and not slow.exists() and queued.exists()
        assert self.result(state, "bbbbbbbb")["ok"] is True
        assert not (state.parent / DIRECTORY / "aaaaaaaa.result.json").exists()
        assert watcher.poll_once(background=True) == 0 and queued.exists()  # one slow request at a time
        release.set()
        watcher._worker.join(10)
        assert self.result(state, "aaaaaaaa")["result"]["ok"] is True
        assert watcher.poll_once(background=True) == 0 and not queued.exists()
        watcher._worker.join(10)
        assert self.result(state, "aaaaaaab")["result"]["ok"] is True

    def test_status_remains_responsive_during_publication_reconciliation(
        self, setup, state, monkeypatch,  # noqa: F811
    ):
        import threading

        entered, release = threading.Event(), threading.Event()

        def reconcile(task_id, **request):
            entered.set()
            if not release.wait(5):
                raise AssertionError("watcher was blocked by reconciliation")
            return {"outcome": "reconciled", "status": "PUSHED"}

        monkeypatch.setattr(setup.host, "_publication_controller",
                            SimpleNamespace(reconcile_pending_publication=reconcile), raising=False)
        watcher = SupervisorRequests(setup.host)
        self.put(state, "aaaaaaaa", {
            "action": "reconcile_publication", "task_id": "task-1", "reason": "archived",
        })
        self.put(state, "bbbbbbbb", {"action": "status"})
        try:
            assert watcher.poll_once(background=True) == 1
            assert entered.wait(5)
            assert self.result(state, "bbbbbbbb")["ok"] is True
            assert not (state.parent / DIRECTORY / "aaaaaaaa.result.json").exists()
        finally:
            release.set()
            watcher.stop()
        assert self.result(state, "aaaaaaaa")["result"]["status"] == "PUSHED"

    @pytest.mark.parametrize("action", [[], {}, 3, None])
    def test_a_malformed_action_does_not_block_the_background_watcher(self, setup, state, action):  # noqa: F811
        self.put(state, "aaaaaaaa", {"action": action})
        self.put(state, "bbbbbbbb", {"action": "status"})
        watcher = SupervisorRequests(setup.host)
        assert watcher.poll_once(background=True) == 2
        assert self.result(state, "aaaaaaaa")["error"] == "supervisor_request_invalid"
        assert self.result(state, "bbbbbbbb")["ok"] is True

    def test_deeply_nested_json_does_not_block_the_background_watcher(self, setup, state):  # noqa: F811
        self.put(state, "aaaaaaaa", "[" * 20000 + "]" * 20000)
        self.put(state, "bbbbbbbb", {"action": "status"})
        watcher = SupervisorRequests(setup.host)
        assert watcher.poll_once(background=True) == 2
        assert self.result(state, "aaaaaaaa")["ok"] is False
        assert self.result(state, "bbbbbbbb")["ok"] is True

    def test_a_request_cannot_carry_bounds(self, setup, state):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        card = digest(setup, "day", a)
        self.put(state, "cccccccc", {"action": "activate", "preset": "day", "goal_ids": [a.id],
                                     "card_digest": card, "hours": 100})
        assert SupervisorRequests(setup.host).poll_once() == 1
        assert self.result(state, "cccccccc") == {"ok": False, "action": "activate",
                                                  "error": "supervisor_request_invalid"}
        untouched(setup, a)

    def test_disabled_requests_are_answered_and_do_nothing(self, setup, state):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        card = digest(setup, "day", a)
        state.unlink()
        for name, payload in (("dddddddd", {"action": "activate", "preset": "day", "goal_ids": [a.id],
                                            "card_digest": card}),
                              ("eeeeeeee", {"action": "draft", "text": "do x", "repository": "owner/repo"})):
            self.put(state, name, payload)
        assert SupervisorRequests(setup.host).poll_once() == 2
        for name in ("dddddddd", "eeeeeeee"):
            assert self.result(state, name)["error"] == "owner_window_supervisor_activation_disabled"
        untouched(setup, a)

    @pytest.mark.parametrize("payload", ["not json", "[]", '{"action": "merge"}', '{"action": "preflight", "x": 1}'])
    def test_malformed_requests_are_refused(self, setup, state, payload):  # noqa: F811
        self.put(state, "ffffffff", payload)
        assert SupervisorRequests(setup.host).poll_once() == 1
        assert self.result(state, "ffffffff")["error"] == "supervisor_request_invalid"

    def test_an_oversized_request_is_refused(self, setup, state):  # noqa: F811
        self.put(state, "gggggggg", " " * (supervisor_requests.MAX_REQUEST_BYTES + 1))
        assert SupervisorRequests(setup.host).poll_once() == 1
        assert self.result(state, "gggggggg")["error"] == "supervisor_request_too_large"

    def test_a_badly_named_request_is_removed_without_an_answer(self, setup, state):  # noqa: F811
        request = self.put(state, "Bad Name", {"action": "preflight"})
        assert SupervisorRequests(setup.host).poll_once() == 0
        assert not request.exists()
        assert list((state.parent / DIRECTORY).glob("*.result.json")) == []

    def test_a_draft_can_pin_every_task_to_one_binding(self, setup, state):  # noqa: F811
        """Owner 2026-12-09: a supervisor may pin a drafted Goal to one route to exercise it."""
        self.put(state, "pinaaaaa", {"action": "draft", "text": "do x", "repository": "owner/repo",
                                     "binding_ref": "pinned"})
        self.put(state, "pinbbbbb", {"action": "draft", "text": "do x", "repository": "owner/repo"})
        assert SupervisorRequests(setup.host).poll_once() == 2
        pinned, routed = (self.result(state, name) for name in ("pinaaaaa", "pinbbbbb"))
        assert pinned["ok"] and routed["ok"], (pinned, routed)
        goal = setup.host._control_store.get_goal(pinned["result"]["goals"][0]["id"])
        other = setup.host._control_store.get_goal(routed["result"]["goals"][0]["id"])
        assert (goal.executor_kind, goal.binding_ref) == ("codex", "pinned")
        assert other.id != goal.id and other.binding_ref == ""  # same text, separate unpinned Goal
        from reverse_agent.platform_v1.goal_service import PlannedTask
        for task in goal.tasks:
            plan = PlannedTask(task["id"], task["title"], task.get("description", ""))
            assert setup.host._goal_service._task_route(goal, plan) == ("codex", "pinned", "single")

    @pytest.mark.parametrize("binding_ref,error", [("no-such-binding", "supervisor_draft_binding_unknown"),
                                                   ("bad name!", "supervisor_request_invalid"),
                                                   ("off", "supervisor_draft_binding_not_usable")])
    def test_a_draft_pin_must_name_a_usable_binding(self, setup, state, binding_ref, error):  # noqa: F811
        setup.host._store.upsert_binding({"binding_id": "off", "name": "Off", "connection_id": "gateway",
                                          "executor_id": "opencode", "model_id": "token-sensenova/off",
                                          "enabled": False})
        self.put(state, "pinccccc", {"action": "draft", "text": "do x", "repository": "owner/repo",
                                     "binding_ref": binding_ref})
        assert SupervisorRequests(setup.host).poll_once() == 1
        assert self.result(state, "pinccccc")["error"] == error

    def test_no_directory_means_nothing_to_do(self, setup, state):  # noqa: F811
        assert SupervisorRequests(setup.host).poll_once() == 0

    def test_submit_withdraws_an_unanswered_request(self, state):
        answer = supervisor_requests.submit(state.parent, {"action": "preflight"}, wait_seconds=0.2, poll_seconds=0.05)
        assert answer == {"ok": False, "action": "preflight", "error": "supervisor_request_unanswered",
                          "request_id": answer["request_id"]}
        assert list((state.parent / DIRECTORY).glob("*.request.json")) == []

    def test_the_host_starts_the_watcher_with_the_coordinator_and_stops_it(self):
        import inspect
        from reverse_agent.platform_v1 import trusted_host
        source = inspect.getsource(trusted_host.CombinedTrustedHost)
        start = source[source.index("self._coordinator.start()"):]
        assert "self._supervisor_requests.start()" in start[:300]
        assert "self._supervisor_requests.stop()" in inspect.getsource(
            trusted_host.CombinedTrustedHost._cleanup_runtime_resources)


class TestReviewFindings:
    """Cases from the independent review of 5eda6a6b."""

    put = TestRequestFiles.put
    result = TestRequestFiles.result

    def test_a_request_the_host_took_is_never_reported_as_unanswered(self, state):
        """B1: the host takes the file, the wait runs out, then the host answers."""
        import threading
        import time
        directory = state.parent / DIRECTORY
        directory.mkdir()

        def slow_host():
            while not list(directory.glob("*.request.json")):
                time.sleep(0.01)
            request = next(directory.glob("*.request.json"))
            request.unlink()
            time.sleep(0.6)
            name = request.name[:-len(".request.json")]
            (directory / f"{name}.result.json").write_text(
                json.dumps({"ok": True, "action": "activate", "result": {"status": "ACTIVE"}}), encoding="utf-8")
        thread = threading.Thread(target=slow_host)
        thread.start()
        answer = supervisor_requests.submit(state.parent, {"action": "activate"}, wait_seconds=0.2,
                                            poll_seconds=0.05, taken_grace_seconds=5)
        thread.join()
        assert answer["ok"] is True and answer["result"] == {"status": "ACTIVE"} and answer["request_id"]

    def test_a_taken_request_with_no_answer_is_reported_as_pending_with_its_result_path(self, state):
        import threading
        import time
        directory = state.parent / DIRECTORY
        directory.mkdir()

        def host_takes_and_stalls():
            while not list(directory.glob("*.request.json")):
                time.sleep(0.01)
            next(directory.glob("*.request.json")).unlink()
        thread = threading.Thread(target=host_takes_and_stalls)
        thread.start()
        answer = supervisor_requests.submit(state.parent, {"action": "activate"}, wait_seconds=0.2,
                                            poll_seconds=0.05, taken_grace_seconds=0.2)
        thread.join()
        assert answer["ok"] is False and answer["error"] == "supervisor_request_taken_result_pending"
        assert answer["result_path"].endswith(f"{answer['request_id']}.result.json")

    def test_a_missing_state_directory_is_not_created(self, tmp_path):
        answer = supervisor_requests.submit(tmp_path / "typo", {"action": "preflight"}, wait_seconds=0.1)
        assert answer["error"] == "supervisor_state_dir_missing" and not (tmp_path / "typo").exists()

    def test_the_switch_is_read_at_start_and_cannot_be_turned_on_later(self, setup, state):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        card = digest(setup, "day", a)
        state.unlink()
        watcher = SupervisorRequests(setup.host)
        watcher.start()
        watcher.stop()
        state.write_text(json.dumps({"supervisor_activation": True}), encoding="utf-8")
        self.put(state, "hhhhhhhh", {"action": "activate", "preset": "day", "goal_ids": [a.id], "card_digest": card})
        assert watcher.poll_once() == 1
        assert self.result(state, "hhhhhhhh")["error"] == "owner_window_supervisor_activation_disabled"
        untouched(setup, a)

    def test_turning_the_switch_off_works_at_once(self, setup, state):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        card = digest(setup, "day", a)
        watcher = SupervisorRequests(setup.host)
        assert watcher.poll_once() == 0 and watcher._latched() is True
        state.write_text(json.dumps({"supervisor_activation": False}), encoding="utf-8")
        self.put(state, "iiiiiiii", {"action": "activate", "preset": "day", "goal_ids": [a.id], "card_digest": card})
        assert watcher.poll_once() == 1
        assert self.result(state, "iiiiiiii")["error"] == "owner_window_supervisor_activation_disabled"
        untouched(setup, a)

    def test_a_disabled_draft_creates_no_goal(self, setup, state):  # noqa: F811
        state.unlink()
        before = setup.db._conn.execute("SELECT COUNT(*) FROM platform_goals").fetchone()[0]
        self.put(state, "jjjjjjjj", {"action": "draft", "text": "do x", "repository": "owner/repo"})
        assert SupervisorRequests(setup.host).poll_once() == 1
        assert setup.db._conn.execute("SELECT COUNT(*) FROM platform_goals").fetchone()[0] == before

    def test_a_request_with_a_byte_order_mark_is_read(self, setup, state):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        directory = state.parent / DIRECTORY
        directory.mkdir()
        (directory / "kkkkkkkk.request.json").write_bytes(
            b"\xef\xbb\xbf" + json.dumps({"action": "preflight", "preset": "day", "goal_ids": [a.id]}).encode())
        assert SupervisorRequests(setup.host).poll_once() == 1
        assert self.result(state, "kkkkkkkk")["ok"] is True

    @pytest.mark.parametrize("label", [5, {"a": 1}, ["x"], None])
    def test_a_non_string_requester_is_refused(self, setup, state, label):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        with pytest.raises(TaskStoreError, match="owner_window_request_invalid"):
            setup.host._owner_window_admission.admit_from_supervisor(
                [a.id], preset="day", card_digest=digest(setup, "day", a), requested_by=label)
        untouched(setup, a)

    def test_the_requester_label_keeps_printable_text_only(self, setup, state):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        setup.host._owner_window_admission.admit_from_supervisor(
            [a.id], preset="day", card_digest=digest(setup, "day", a), requested_by="cla\x00ude\n" + "x" * 300)
        row = setup.db._conn.execute("SELECT evidence_json FROM platform_operation_receipts WHERE operation_type = ?",
                                     (OWNER_WINDOW_RECEIPT,)).fetchone()
        label = json.loads(row["evidence_json"])["requested_by"]
        assert label.startswith("claude") and len(label) == 200 and label.isprintable()

    def test_a_result_that_cannot_be_written_does_not_stop_the_other_requests(self, setup, state):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        directory = state.parent / DIRECTORY
        directory.mkdir()
        (directory / "aaaaaaa1.result.json").mkdir()  # the first answer cannot replace a directory
        for name in ("aaaaaaa1", "aaaaaaa2"):
            self.put(state, name, {"action": "preflight", "preset": "day", "goal_ids": [a.id]})
        assert SupervisorRequests(setup.host).poll_once() == 1
        assert self.result(state, "aaaaaaa2")["ok"] is True
        assert list(directory.glob("*.tmp")) == []

    def test_entries_that_cannot_be_taken_do_not_starve_the_queue(self, setup, state, monkeypatch):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        directory = state.parent / DIRECTORY
        directory.mkdir()
        monkeypatch.setattr(supervisor_requests, "MAX_REQUESTS_PER_POLL", 1)
        (directory / "00000000.request.json").mkdir()  # sorts first, is not a file
        self.put(state, "zzzzzzzz", {"action": "preflight", "preset": "day", "goal_ids": [a.id]})
        assert SupervisorRequests(setup.host).poll_once() == 1

    def test_the_watcher_thread_starts_stops_and_restarts(self, setup, state):  # noqa: F811
        import threading
        watcher = SupervisorRequests(setup.host, poll_seconds=0.05)
        watcher.start()
        first = watcher._thread
        watcher.start()
        assert watcher._thread is first and first.is_alive()
        watcher.stop()
        assert not first.is_alive()
        watcher.start()
        assert watcher._thread is not first and watcher._thread.is_alive()
        watcher.stop()
        assert not [t for t in threading.enumerate() if t.name == "supervisor-requests"]


class TestSupervisorControl:
    """Owner decision 2026-11-14: an external agent can read state, stop a window and retry a step."""

    put = TestRequestFiles.put
    result = TestRequestFiles.result

    def activate(self, setup, state, *goals):  # noqa: F811
        card = digest(setup, "trial", *goals)
        return setup.host._owner_window_admission.admit_from_supervisor(
            [goal.id for goal in goals], preset="trial", card_digest=card, requested_by="test")

    def ask(self, setup, state, name, payload):  # noqa: F811
        self.put(state, name, payload)
        assert SupervisorRequests(setup.host).poll_once() == 1
        return self.result(state, name)

    def test_status_lists_the_active_window_and_recent_goals(self, setup, state):  # noqa: F811
        a = setup.planned("a", "codex", "pinned", tasks=2)
        window = self.activate(setup, state, a)
        answer = self.ask(setup, state, "s0000001", {"action": "status"})
        assert answer["ok"] is True
        assert answer["result"]["active_window"]["id"] == window.id
        goal = next(item for item in answer["result"]["goals"] if item["id"] == a.id)
        assert goal["window_id"] == window.id and [step["step"] for step in goal["steps"]][:2] == ["T0", "T1"]

    def test_status_of_one_goal_carries_its_retry_options(self, setup, state):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        answer = self.ask(setup, state, "s0000002", {"action": "status", "goal_id": a.id})
        assert answer["result"]["goal"]["id"] == a.id
        assert answer["result"]["retry"]["reason"] == "owner_retry_not_agent_team"
        assert answer["result"]["active_window"] is None

    def test_status_reads_only_cached_public_offer_evidence(self, setup, state, monkeypatch):  # noqa: F811
        from test_multi_account_pool_monitor import monitor

        now = [1_800_000_000.0]
        checked_at = datetime.fromtimestamp(now[0], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        signal = {"state": "UNKNOWN"}
        reads = []

        def read_watcher():
            reads.append(True)
            return signal

        pool = monitor(reset_signal=read_watcher, clock=lambda: now[0])
        setup.host._pool_monitor = pool

        def watch(name):
            response = self.ask(setup, state, name, {"action": "status"})
            assert response["ok"]
            return response["result"]["codex_offer_watch"]

        assert watch("o0000001") == {"state": "UNKNOWN", "checked_at": None, "leads": []}
        assert reads == []
        signal.update(offer_status="FRESH", offer_checked_at=checked_at, offer_leads=[])
        pool.refresh()
        assert watch("o0000002") == {"state": "FRESH", "checked_at": checked_at, "leads": []}

        public = {"source_url": "https://x.com/thsottiaux/status/2131494304573215049",
                  "published_at": checked_at, "models_mentioned": ["gpt-6.3-astra"], "kind": "usage_multiplier"}
        poisoned = {**public, "source_url": public["source_url"] + "?private=would-leak"}
        signal["offer_leads"] = [poisoned, {**public, "excerpt": "discard", "account_ref": "discard",
                                           "announced_usage_multiple": 3}] + [public] * 25
        pool.refresh()
        monkeypatch.setattr(pool, "refresh", lambda: pytest.fail("status must not refresh the pool"))
        monkeypatch.setattr(pool, "_reset_signal", lambda: pytest.fail("status must not call the watcher"))
        assert watch("o0000003") == {"state": "FRESH", "checked_at": checked_at, "leads": [public] * 19}
        with pool._lock:
            assert watch("o0000006") == {"state": "UNKNOWN", "checked_at": None, "leads": []}
        now[0] += 3601
        assert watch("o0000004") == {"state": "STALE", "checked_at": checked_at, "leads": []}
        assert reads == [True, True]
        state.write_text('{"supervisor_activation": false}', encoding="utf-8")
        denied = self.ask(setup, state, "o0000005", {"action": "status"})
        assert denied["ok"] is False and denied["error"] == "owner_window_supervisor_activation_disabled"

    def test_status_keeps_stale_offer_source_across_pool_and_reader_refresh(self, setup, state):  # noqa: F811
        from reverse_agent.model_access.codex_reset_signals import CodexResetSignalReader, parse_feed
        from test_codex_reset_signals import NOW, feed, item
        from test_multi_account_pool_monitor import monitor

        now = [NOW.timestamp()]
        payload = feed(item(1, "GPT-6.3 Astra has 3x the usage on paid plans"))
        reader = CodexResetSignalReader(
            include_resets=False, poll_seconds=7200, clock=lambda: now[0],
            fetch=lambda: parse_feed(payload, now=datetime.fromtimestamp(now[0], timezone.utc)),
        )
        reader._refresh()
        pool = monitor(reset_signal=reader, clock=lambda: now[0])
        setup.host._pool_monitor = pool
        pool.refresh()

        def watch(name):
            answer = self.ask(setup, state, name, {"action": "status"})
            assert answer["ok"]
            return answer["result"]["codex_offer_watch"]

        checked_at = payload["fetched_at"]
        fresh = watch("o0000010")
        assert (fresh["state"], fresh["checked_at"]) == ("FRESH", checked_at)
        assert len(fresh["leads"]) == 1
        now[0] += 3601
        stale = {"state": "STALE", "checked_at": checked_at, "leads": []}
        assert watch("o0000011") == stale
        assert pool.refresh()["codex_offer_leads"] == []  # Reader still holds the original observation.
        assert watch("o0000012") == stale
        reader._refresh()  # The same feed now parses as stale.
        assert pool.refresh()["codex_offer_leads"] == []
        assert watch("o0000013") == stale

    def test_stop_window_stops_it_once_and_says_who_asked(self, setup, state):  # noqa: F811
        window = self.activate(setup, state, setup.planned("a", "codex", "pinned"))
        answer = self.ask(setup, state, "s0000003", {"action": "stop_window", "window_id": window.id,
                                                     "reason": "goals all blocked\n"})
        assert answer["ok"] is True and answer["result"]["status"] == "STOPPED"
        stopped = setup.host._control_store.get_window(window.id)
        assert stopped.status == "STOPPED" and stopped.stop_reason == "supervisor_stopped: goals all blocked"
        again = self.ask(setup, state, "s0000004", {"action": "stop_window", "window_id": window.id})
        assert again == {"ok": False, "action": "stop_window", "error": "window_not_active"}

    def test_a_separate_run_opens_is_listed_and_stops_alone(self, setup, state):  # noqa: F811
        a, b = setup.planned("a", "codex", "pinned"), setup.planned("b", "codex", "pinned")
        windows = []
        for number, (goal, choice) in enumerate(((a, {}), (b, {"separate_run": True}))):
            request = {"preset": "continuous", "goal_ids": [goal.id], **choice}
            report = self.ask(setup, state, f"p000000{number}", {"action": "preflight", **request})["result"]
            assert report["ok"] is True, report["checks"]
            answer = self.ask(setup, state, f"a000000{number}", {
                "action": "activate", "card_digest": report["card_digest"], **request})
            assert answer["ok"] is True, answer
            windows.append(answer["result"]["id"])
        status = self.ask(setup, state, "s0000010", {"action": "status"})["result"]
        assert [window["id"] for window in status["active_windows"]] == windows and len(set(windows)) == 2
        assert status["active_window"]["id"] == windows[-1]
        stopped = self.ask(setup, state, "s0000011", {"action": "stop_window", "window_id": windows[1]})
        assert stopped["result"]["status"] == "STOPPED"
        assert setup.host._control_store.get_window(windows[0]).status == "ACTIVE"

    @pytest.mark.parametrize("choice", [{"separate_run": "yes"}, {"append_to_window": "bad id"}, {"append_to_window": 3}])
    def test_a_malformed_run_choice_is_refused(self, setup, state, choice):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        answer = self.ask(setup, state, "s0000012", {
            "action": "preflight", "preset": "continuous", "goal_ids": [a.id], **choice})
        assert answer["error"] == "supervisor_request_invalid"

    def test_stop_window_is_off_with_the_switch(self, setup, state):  # noqa: F811
        window = self.activate(setup, state, setup.planned("a", "codex", "pinned"))
        watcher = SupervisorRequests(setup.host)
        watcher._latched()
        state.unlink()
        self.put(state, "s0000005", {"action": "stop_window", "window_id": window.id})
        assert watcher.poll_once() == 1
        assert self.result(state, "s0000005")["error"] == "owner_window_supervisor_activation_disabled"
        assert setup.host._control_store.get_window(window.id).status == "ACTIVE"

    @pytest.mark.parametrize("payload", [
        {"action": "stop_window"},
        {"action": "stop_window", "window_id": "bad id"},
        {"action": "stop_window", "window_id": "w1", "reason": 3},
        {"action": "stop_window", "window_id": "w1", "max_tasks": 9},
        {"action": "status", "goal_id": "../x"},
        {"action": "retry_step", "goal_id": "g1", "step": "T0"},
        {"action": "retry_step", "goal_id": "g1", "step": "T0", "revision": "2"},
        {"action": "retry_step", "goal_id": "g1", "step": "T0", "revision": 2, "binding_ref": "a b"},
    ])
    def test_malformed_control_requests_are_refused(self, setup, state, payload):  # noqa: F811
        assert self.ask(setup, state, "s0000006", payload)["error"] == "supervisor_request_invalid"

    def test_retry_step_goes_through_the_owner_retry_rules(self, setup, state, monkeypatch):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        refused = self.ask(setup, state, "s0000007", {"action": "retry_step", "goal_id": a.id, "step": "T0",
                                                      "revision": a.revision})
        assert refused == {"ok": False, "action": "retry_step", "error": "owner_retry_not_agent_team"}
        calls = []
        monkeypatch.setattr(setup.host._goal_service, "owner_retry",
                            lambda *args, **kwargs: calls.append((args, kwargs)))
        answer = self.ask(setup, state, "s0000008", {"action": "retry_step", "goal_id": a.id, "step": "T0",
                                                     "revision": a.revision, "binding_ref": "free"})
        assert answer["ok"] is True and answer["result"]["id"] == a.id
        assert calls == [((a.id, "T0"), {"expected_revision": a.revision, "binding_ref": "free"})]

    def test_reconcile_operation_goes_through_the_owner_rules_and_names_who_asked(self, setup, state,  # noqa: F811
                                                                                  monkeypatch):
        refused = self.ask(setup, state, "s0000021", {"action": "reconcile_operation", "operation_id": "op-none",
                                                      "reason": "process gone"})
        assert refused == {"ok": False, "action": "reconcile_operation", "error": "owner_reconcile_operation_not_found"}
        calls = []
        monkeypatch.setattr(setup.host._goal_service, "owner_reconcile_operation",
                            lambda *args, **kwargs: calls.append((args, kwargs)) or {"state": "RECONCILED"})
        answer = self.ask(setup, state, "s0000022", {"action": "reconcile_operation", "operation_id": "op-1",
                                                     "reason": "no reply saved\x07", "requested_by": "Owner"})
        assert answer == {"ok": True, "action": "reconcile_operation", "result": {"state": "RECONCILED"}}
        assert calls == [(("op-1",), {"reason": "no reply saved", "requested_by": "Owner"})]
        invalid = self.ask(setup, state, "s0000023", {"action": "reconcile_operation", "operation_id": "op 1",
                                                      "reason": "x"})
        assert invalid["error"] == "supervisor_request_invalid"

    def test_status_counts_tries_of_the_current_revision(self, setup, state, monkeypatch):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        control = setup.host._control_store
        monkeypatch.setattr(control, "list_goal_tasks", lambda goal_id: (
            {"plan_task_id": "T0", "task_id": "task-2", "status": "FAILED", "failure_classification": "api_error_429"},))
        monkeypatch.setattr(control, "list_task_escalations", lambda goal_id: (
            {"goal_revision": a.revision, "plan_task_id": "T0"},
            {"goal_revision": a.revision, "plan_task_id": "T0"},
            {"goal_revision": a.revision - 1, "plan_task_id": "T0"}))
        step = self.ask(setup, state, "s0000009", {"action": "status", "goal_id": a.id})["result"]["goal"]["steps"][0]
        assert step == {"step": "T0", "task_id": "task-2", "status": "FAILED", "failure": "api_error_429", "tries": 3}


class TestFollowUps:
    """#1438: non-object results, UTF-8 output and the CLI grace flag."""

    def test_a_non_object_result_is_reported_invalid_instead_of_raising(self, tmp_path, monkeypatch):
        directory = tmp_path / DIRECTORY
        directory.mkdir()
        monkeypatch.setattr(supervisor_requests.secrets, "token_hex", lambda size: "abcd1234abcd1234")
        (directory / "abcd1234abcd1234.result.json").write_text("[]", encoding="utf-8")
        answer = supervisor_requests.submit(tmp_path, {"action": "preflight"}, wait_seconds=0.1, poll_seconds=0.01)
        assert answer == {"ok": False, "error": "supervisor_result_invalid", "request_id": "abcd1234abcd1234"}

    def test_main_writes_utf8_bytes_even_when_stdout_uses_the_locale_encoding(self, tmp_path, monkeypatch):
        answer = {"ok": True, "action": "status", "result": {"title": "\u6807\u9898 caf\u00e9"}}
        monkeypatch.setattr(supervisor_requests, "submit", lambda *args, **kwargs: answer)
        target = tmp_path / "out.txt"
        stream = target.open("w", encoding="gbk")
        monkeypatch.setattr(sys, "stdout", stream)
        try:
            assert supervisor_requests.main(["--state-dir", str(tmp_path), "status"]) == 0
        finally:
            stream.flush()
            stream.close()
        assert json.loads(target.read_bytes().decode("utf-8")) == answer

    @pytest.mark.parametrize("args, expected", [([], 900.0), (["--grace", "12"], 12.0)])
    def test_the_cli_passes_the_grace_seconds_and_keeps_the_default(self, tmp_path, monkeypatch, args, expected):
        calls = []
        monkeypatch.setattr(supervisor_requests, "submit",
                            lambda state_dir, payload, **kwargs: calls.append((state_dir, payload, kwargs)) or {"ok": True})
        argv = ["--state-dir", str(tmp_path), *args, "status"]
        assert supervisor_requests.main(argv) == 0
        assert calls == [(str(tmp_path), {"action": "status", "goal_id": ""},
                          {"wait_seconds": 300.0, "taken_grace_seconds": expected})]

    def test_write_atomic_removes_the_temp_file_on_any_exception(self, tmp_path, monkeypatch):
        def refuse(*args, **kwargs):
            raise ValueError("replace failed")
        monkeypatch.setattr(supervisor_requests.os, "replace", refuse)
        target = tmp_path / "answer.json"
        with pytest.raises(ValueError):
            supervisor_requests._write_atomic(target, {"ok": True})
        assert list(tmp_path.glob("*.tmp")) == []
        assert not target.exists()

    @pytest.mark.parametrize("planner_first", [False, True])
    def test_pause_serializes_planner_admission_through_settlement(
        self, setup, state, tmp_path, monkeypatch, planner_first,
    ):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        from reverse_agent.platform_v1.goal_service import GoalService
        from test_agent_planner import _planner

        control = setup.host._control_store
        goals = GoalService(store=setup.db, control_store=control)
        goal = control.create_research_goal(campaign_id="maintenance", round_number=45,
            repository="owner/repo", objective="Document results", executor_kind="codex",
            binding_ref="pinned", base_commit=None)
        plan = json.dumps({"tasks": [{"id": "T1", "title": "Results", "instruction": "Document results"}],
                           "acceptance_criteria": ["Evidence recorded"]})
        planner, calls = _planner(tmp_path, goals, lambda **_: plan)
        sibling, other_calls = _planner(tmp_path, goals, lambda **_: plan)
        entered, release = threading.Event(), threading.Event()
        workers = []
        settle = control.settle_planning_usage

        def before_settle(*args, **kwargs):
            workers.append(threading.current_thread())
            entered.set()
            assert release.wait(10)
            settle(*args, **kwargs)

        def stop(*, timeout):
            if not planner_first:
                entered.set()
                assert release.wait(10)

        lifecycle = ["STOPPED"]
        setup.host._coordinator = SimpleNamespace(
            stop=stop, start=lambda: lifecycle.__setitem__(0, "RUNNING"),
            status=lambda: {"lifecycle": lifecycle[0], "inflight_task_count": 0},
        )
        ask = TestSupervisorControl().ask
        # Preserve an older unknown row. It cannot establish live worker ownership.
        old = setup.planned("older", "codex", "pinned")
        control.record_planning_usage(old.id, goal_revision=1, executor_kind="codex",
            binding_ref="pinned", status="RUNNING", usage_status="unknown")
        historical = control.list_goal_planning_usage(old.id)
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                if planner_first:
                    monkeypatch.setattr(control, "settle_planning_usage", before_settle)
                    planner.start(goal.id, expected_revision=1, can_dispatch=lambda: True)
                    assert entered.wait(10)
                pause = pool.submit(ask, setup, state, "a0000001", {"action": "pause_dispatch"})
                if planner_first:
                    result = pause.result(timeout=10)["result"]
                    assert result["planning_paused"] and result["inflight_planner_count"] == 1
                    assert result["lifecycle"] == "DRAINING"
                    current = ask(setup, state, "a0000004", {"action": "status"})["result"]["coordinator"]
                    assert current == result
                    assert control.list_goal_planning_usage(goal.id)[0]["status"] == "RUNNING"
                else:
                    assert entered.wait(10)  # Pause won, even before coordinator.stop returned.
                with pytest.raises(TaskStoreError, match="planning_dispatch_paused"):
                    sibling.start(goal.id, expected_revision=1, background=False)
                assert not other_calls
            finally:
                release.set()
                for worker in workers:
                    worker.join(timeout=10)
                    assert not worker.is_alive()
            assert pause.result(timeout=10)["ok"]
        status = ask(setup, state, "a0000002", {"action": "status"})["result"]["coordinator"]
        assert status["lifecycle"] == "STOPPED" and status["planning_paused"]
        assert status["inflight_planner_count"] == 0
        resumed = ask(setup, state, "a0000003", {"action": "resume_dispatch"})["result"]
        assert not resumed["planning_paused"]
        if not planner_first:
            assert not control.list_goal_planning_usage(goal.id)
            planner.start(goal.id, expected_revision=1, background=False, can_dispatch=lambda: True)
        assert len(calls) == 1
        assert control.list_goal_planning_usage(goal.id)[0]["status"] == "PLANNED"
        assert control.list_goal_planning_usage(old.id) == historical

    def test_pause_and_resume_dispatch_control_coordinator_without_stopping_window(self, setup, state, monkeypatch):
        from types import SimpleNamespace
        window = TestSupervisorControl().activate(setup, state, setup.planned("a", "codex", "pinned"))
        events = []
        lifecycle = ["RUNNING"]

        def fake_stop(*, timeout=5.0):
            events.append(("stop", timeout))
            lifecycle[0] = "DRAINING"

        def fake_start():
            events.append(("start",))
            lifecycle[0] = "RUNNING"

        setup.host._coordinator = SimpleNamespace(
            stop=fake_stop,
            start=fake_start,
            status=lambda: {"lifecycle": lifecycle[0], "accepting_work": lifecycle[0] == "RUNNING", "inflight_task_count": 1},
        )
        ctrl = TestSupervisorControl()
        paused = ctrl.ask(setup, state, "s0000010", {"action": "pause_dispatch", "reason": "host upgrade"})
        assert paused["ok"] is True
        assert paused["result"]["lifecycle"] == "DRAINING" and paused["result"]["reason"] == "host upgrade"
        assert setup.host._control_store.get_window(window.id).status == "ACTIVE"

        status_ans = ctrl.ask(setup, state, "s0000011", {"action": "status"})
        assert status_ans["ok"] is True and status_ans["result"]["coordinator"]["lifecycle"] == "DRAINING"

        with monkeypatch.context() as patch:
            patch.setattr(setup.host._coordinator, "start", lambda: None)  # Still draining.
            pending = ctrl.ask(setup, state, "s0000014", {"action": "resume_dispatch"})
            assert pending["result"]["planning_paused"] is True

        resumed = ctrl.ask(setup, state, "s0000012", {"action": "resume_dispatch"})
        assert resumed["ok"] is True and resumed["result"]["lifecycle"] == "RUNNING"
        assert events == [("stop", 0.0), ("start",)]

        bad = ctrl.ask(setup, state, "s0000013", {"action": "pause_dispatch", "reason": 3})
        assert bad["error"] == "supervisor_request_invalid"

    @pytest.mark.parametrize("cli_args,expected_payload", [
        (["pause_dispatch", "--reason", "upgrade"], {"action": "pause_dispatch", "reason": "upgrade"}),
        (["resume_dispatch"], {"action": "resume_dispatch"}),
    ])
    def test_cli_parses_pause_and_resume_dispatch(self, tmp_path, monkeypatch, cli_args, expected_payload):
        calls = []
        monkeypatch.setattr(supervisor_requests, "submit",
                            lambda state_dir, payload, **kwargs: calls.append(payload) or {"ok": True})
        assert supervisor_requests.main(["--state-dir", str(tmp_path), *cli_args]) == 0
        assert calls == [expected_payload]


class TestAdmitRequest:
    """#1893: the one-request admission through request files and the CLI."""

    put = TestRequestFiles.put
    result = TestRequestFiles.result

    def test_admit_through_a_request_file_activates(self, setup, state):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        watcher = SupervisorRequests(setup.host)
        request = self.put(state, "a1a1a1a1", {"action": "admit", "preset": "trial",
                                               "goal_ids": [a.id], "requested_by": "test"})
        assert watcher.poll_once() == 1 and not request.exists()
        answer = self.result(state, "a1a1a1a1")
        assert answer["ok"] is True and answer["action"] == "admit"
        assert answer["result"]["status"] == "ACTIVE"
        assert len(setup.host._control_store.list_windows()) == 1

    def test_a_request_cannot_carry_a_digest_or_bounds(self, setup, state):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        for name, extra in (("a2a2a2a2", {"card_digest": "0" * 64}), ("a3a3a3a3", {"hours": 100})):
            self.put(state, name, {"action": "admit", "preset": "trial", "goal_ids": [a.id], **extra})
            assert SupervisorRequests(setup.host).poll_once() == 1
            assert self.result(state, name)["error"] == "supervisor_request_invalid"
        untouched(setup, a)

    def test_a_refusal_is_reported_not_raised(self, setup, state):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        self.put(state, "a4a4a4a4", {"action": "admit", "preset": "month", "goal_ids": [a.id]})
        assert SupervisorRequests(setup.host).poll_once() == 1
        answer = self.result(state, "a4a4a4a4")
        assert answer == {"ok": False, "action": "admit", "error": "owner_window_preset_invalid"}
        untouched(setup, a)

    def test_cli_parses_admit(self, tmp_path, monkeypatch):
        calls = []
        monkeypatch.setattr(supervisor_requests, "submit",
                            lambda state_dir, payload, **kwargs: calls.append(payload) or {"ok": True})
        assert supervisor_requests.main(["--state-dir", str(tmp_path), "admit", "--preset", "day",
                                         "--goal", "g1", "--goal", "g2", "--requested-by", "sup"]) == 0
        assert calls == [{"action": "admit", "preset": "day", "goal_ids": ["g1", "g2"],
                          "requested_by": "sup"}]

    def test_admit_accepts_separate_run_and_append_to_window(self, setup, state):  # noqa: F811
        a = setup.planned("a", "codex", "pinned")
        b = setup.planned("b", "codex", "pinned")
        c = setup.planned("c", "codex", "pinned")
        watcher = SupervisorRequests(setup.host)
        self.put(state, "a5a5a5a5", {"action": "admit", "preset": "continuous", "goal_ids": [a.id]})
        assert watcher.poll_once() == 1
        first = self.result(state, "a5a5a5a5")
        assert first["ok"] is True
        self.put(state, "a6a6a6a6", {"action": "admit", "preset": "continuous", "goal_ids": [b.id],
                                     "separate_run": True})
        assert watcher.poll_once() == 1
        second = self.result(state, "a6a6a6a6")
        assert second["ok"] is True and second["result"]["id"] != first["result"]["id"]
        self.put(state, "a7a7a7a7", {"action": "admit", "preset": "continuous", "goal_ids": [c.id],
                                     "append_to_window": first["result"]["id"]})
        assert watcher.poll_once() == 1
        appended = self.result(state, "a7a7a7a7")
        assert appended["ok"] is True and appended["result"]["id"] == first["result"]["id"]
        assert setup.host._control_store.get_goal(c.id).window_id == first["result"]["id"]


class TestSupervisorLand:
    """#1893: scripted review/verdict/landing steps with a fake ``gh`` and ``git``.

    The script never touches the network here: every subprocess goes through the
    fake ``run`` below, which asserts the argv shape and answers canned data.
    """

    HEAD = "b" * 40
    MAIN = "a" * 40
    MERGE = "c" * 40

    @pytest.fixture
    def fake(self, monkeypatch):
        calls = []

        def run(argv, **kwargs):
            calls.append((tuple(argv), kwargs))
            raise AssertionError(f"unexpected subprocess: {argv}")

        monkeypatch.setattr(LAND, "run", run)
        return calls

    def queue(self, fake, monkeypatch, handler):
        """Answer subprocess calls in order; a call with no answer fails the test."""
        answers = list(handler)

        def run(argv, **kwargs):
            fake.append((tuple(argv), kwargs))
            if not answers:
                raise AssertionError(f"unexpected subprocess: {argv}")
            prefix, output = answers.pop(0)
            assert tuple(argv[:len(prefix)]) == prefix, f"expected {prefix}, got {argv}"
            if isinstance(output, Exception):
                raise output
            return output

        monkeypatch.setattr(LAND, "run", run)

    def test_post_verdict_refuses_forbidden_characters(self, fake, tmp_path, monkeypatch):
        for mark in ("a `code` span", "~~~\ncode\n~~~", "a <b>tag</b>", "> a quote line"):
            body = tmp_path / "body.md"
            body.write_text(f"Reviewed. {mark}", encoding="utf-8")
            with pytest.raises(LAND.LandError, match="plain text"):
                LAND.post_verdict(7, self.HEAD, "ACCEPT", "op-1", str(body))
            with pytest.raises(LAND.LandError, match="plain text"):
                LAND.post_resolution(7, ["d" * 40], str(body))
        assert fake == []  # refused before any subprocess

    def test_post_verdict_posts_marker_body_then_verdict_line(self, fake, tmp_path, monkeypatch):
        body = tmp_path / "body.md"
        body.write_text("All checks pass.\n", encoding="utf-8")
        posted = []
        monkeypatch.setattr(LAND, "post_comment", lambda number, text: posted.append((number, text)))
        monkeypatch.setattr(LAND, "pull_request", lambda number: {"headRefOid": self.HEAD})
        result = LAND.post_verdict(7, self.HEAD.upper(), "ACCEPT", "op-9", str(body))
        assert result == {"ok": True, "pr": 7, "verdict": "ACCEPT", "head": self.HEAD, "operation": "op-9"}
        number, text = posted[0]
        assert number == 7
        lines = text.splitlines()
        assert lines[0] == "Nerelan-Operation: op-9"
        assert lines[-1] == f"Nerelan-Review: ACCEPT {self.HEAD}"
        assert "All checks pass." in lines

    def test_the_resolution_comment_has_one_paragraph_per_sha(self, fake, tmp_path, monkeypatch):
        body = tmp_path / "body.md"
        body.write_text("Findings addressed.", encoding="utf-8")
        posted = []
        monkeypatch.setattr(LAND, "post_comment", lambda number, text: posted.append(text))
        shas = ["d" * 40, "e" * 40]
        result = LAND.post_resolution(7, shas, str(body))
        assert result["resolved"] == shas
        paragraphs = [part for part in posted[0].strip().split("\n\n") if part]
        assert paragraphs == ["Findings addressed.",
                              f"Nerelan-Resolved: REJECT {shas[0]}",
                              f"Nerelan-Resolved: REJECT {shas[1]}"]

    def land_fakes(self, monkeypatch, *, verdict_passed, gate_states=(), draft=False):
        """The full happy-path environment for ``land``; returns the subprocess log."""
        calls = []
        checks_calls = [0]

        def run(argv, **kwargs):
            calls.append(tuple(argv))
            head = tuple(argv)
            if head == ("git", "fetch", "origin", "main") or head[1:3] == ("fetch", "origin"):
                return ""
            if head == ("git", "rev-parse", "FETCH_HEAD"):
                return self.HEAD + "\n"
            if head == ("git", "rev-parse", "origin/main"):
                fetches = sum(1 for call in calls if call[:3] == ("git", "fetch", "origin"))
                return (self.MAIN if fetches < 3 else self.MERGE) + "\n"
            if head == ("git", "show", "-s", "--format=%P", self.MERGE):
                return f"{self.MAIN} {self.HEAD}\n"
            if head[:2] == ("gh", "repo"):
                return json.dumps({"nameWithOwner": "owner/repo"})
            if head[:2] == ("gh", "pr") and argv[2] == "view":
                return json.dumps({"headRefOid": self.HEAD, "isDraft": draft, "title": "t", "body": "", "url": ""})
            if head[:2] == ("gh", "pr") and argv[2] in {"ready", "merge", "comment"}:
                return ""
            if head[:3] == ("gh", "run", "rerun"):
                return ""
            if head[1:3] == ("-m", "reverse_agent.landing_review") or "reverse_agent.landing_review" in head:
                return json.dumps({"gate": "verdict", "passed": verdict_passed,
                                   "reason": "accepted" if verdict_passed else "no_review_verdict_for_exact_head"})
            raise AssertionError(f"unexpected subprocess: {argv}")

        def fake_checks(number):
            checks_calls[0] += 1
            index = min(checks_calls[0], len(gate_states)) - 1
            if not gate_states:
                return []
            state, started = gate_states[index]
            return [{"name": "landing-state-gate", "state": state, "startedAt": started,
                     "completedAt": started, "link": "https://x/actions/runs/42"}]

        monkeypatch.setattr(LAND, "run", run)
        monkeypatch.setattr(LAND, "checks", fake_checks)
        monkeypatch.setattr(LAND.time, "sleep", lambda seconds: None)
        return calls

    def test_land_refuses_to_merge_when_passed_is_false(self, monkeypatch):
        calls = self.land_fakes(monkeypatch, verdict_passed=False)
        with pytest.raises(LAND.LandError, match="no_review_verdict_for_exact_head"):
            LAND.land(7, self.HEAD, False)
        assert not any(call[1:3] == ("pr", "merge") for call in calls)

    def test_land_merges_the_exact_head_and_confirms_main_advanced(self, monkeypatch):
        calls = self.land_fakes(monkeypatch, verdict_passed=True)
        result = LAND.land(7, self.HEAD, False)
        assert result["ok"] is True and result["merge_commit"] == self.MERGE
        merge = next(call for call in calls if call[1:3] == ("pr", "merge"))
        assert merge == ("gh", "pr", "merge", "7", "--merge", "--match-head-commit", self.HEAD)
        assert not any("push" in call for call in calls)

    def test_land_marks_a_draft_ready_before_merging(self, monkeypatch):
        calls = self.land_fakes(monkeypatch, verdict_passed=True, draft=True)
        LAND.land(7, self.HEAD, False)
        ready = next(index for index, call in enumerate(calls) if call[1:3] == ("pr", "ready"))
        merge = next(index for index, call in enumerate(calls) if call[1:3] == ("pr", "merge"))
        assert ready < merge

    def test_land_reruns_a_failed_gate_once_when_a_newer_verdict_exists(self, monkeypatch):
        calls = self.land_fakes(monkeypatch, verdict_passed=True, gate_states=[
            ("FAILURE", "2026-12-04T10:00:00Z"), ("SUCCESS", "2026-12-04T11:00:00Z")])
        monkeypatch.setattr(LAND, "latest_verdict_at",
                            lambda number, head: "2026-12-04T10:30:00Z")
        result = LAND.land(7, self.HEAD, False)
        assert result["ok"] is True
        reruns = [call for call in calls if call[1:3] == ("run", "rerun")]
        assert reruns == [("gh", "run", "rerun", "42", "--failed")]

    def test_land_refuses_a_failed_gate_with_no_newer_verdict(self, monkeypatch):
        calls = self.land_fakes(monkeypatch, verdict_passed=True, gate_states=[
            ("FAILURE", "2026-12-04T10:00:00Z")])
        monkeypatch.setattr(LAND, "latest_verdict_at",
                            lambda number, head: "2026-12-04T09:00:00Z")
        with pytest.raises(LAND.LandError, match="no newer verdict"):
            LAND.land(7, self.HEAD, False)
        assert not any(call[1:3] == ("run", "rerun") for call in calls)
        assert not any(call[1:3] == ("pr", "merge") for call in calls)

    def test_land_never_reruns_the_gate_twice(self, monkeypatch):
        calls = self.land_fakes(monkeypatch, verdict_passed=True, gate_states=[
            ("FAILURE", "2026-12-04T10:00:00Z"), ("FAILURE", "2026-12-04T11:00:00Z")])
        monkeypatch.setattr(LAND, "latest_verdict_at",
                            lambda number, head: "2026-12-04T10:30:00Z")
        with pytest.raises(LAND.LandError, match="failed again after the single rerun"):
            LAND.land(7, self.HEAD, False)
        assert len([call for call in calls if call[1:3] == ("run", "rerun")]) == 1
        assert not any(call[1:3] == ("pr", "merge") for call in calls)

    def test_checks_requests_json_and_accepts_pending_or_failed_exit_codes(self, monkeypatch):
        seen = []

        def fake_subprocess_run(argv, **kwargs):
            seen.append(list(argv))
            code = fake_subprocess_run.returncode
            payload = json.dumps([{"name": "baseline", "state": "PENDING",
                                   "link": "", "startedAt": "", "completedAt": ""}]).encode("utf-8")
            return SimpleNamespace(returncode=code, stdout=payload, stderr=b"bad exit")

        monkeypatch.setattr(LAND.subprocess, "run", fake_subprocess_run)
        for code in (0, 1, 8):
            fake_subprocess_run.returncode = code
            rows = LAND.checks(7)
            assert rows and rows[0]["name"] == "baseline"
            # Only required checks gate a merge (#1928).
            assert seen[-1][:6] == ["gh", "pr", "checks", "7", "--required", "--json"]
            assert seen[-1][6] == "name,state,link,startedAt,completedAt"
        fake_subprocess_run.returncode = 2
        with pytest.raises(LAND.LandError, match="failed \\(2\\)"):
            LAND.checks(7)

    def test_wait_ci_reruns_failed_gate_instead_of_timing_out(self, monkeypatch):
        calls = self.land_fakes(monkeypatch, verdict_passed=True, gate_states=[
            ("FAILURE", "2026-12-04T10:00:00Z"),
            ("FAILURE", "2026-12-04T10:00:00Z"),
            ("SUCCESS", "2026-12-04T11:00:00Z"),
        ])
        monkeypatch.setattr(LAND, "latest_verdict_at",
                            lambda number, head: "2026-12-04T10:30:00Z")
        result = LAND.land(7, self.HEAD, True)
        assert result["ok"] is True and result["merge_commit"] == self.MERGE
        reruns = [call for call in calls if call[1:3] == ("run", "rerun")]
        assert reruns == [("gh", "run", "rerun", "42", "--failed")]

    def test_rerun_ignores_stale_failure_snapshot_until_new_attempt_settles(self, monkeypatch):
        monkeypatch.setattr(LAND, "latest_verdict_at",
                            lambda number, head: "2026-12-04T10:30:00Z")

        # Stale unchanged failure snapshot right after rerun followed by SUCCESS.
        calls_ok = self.land_fakes(monkeypatch, verdict_passed=True, gate_states=[
            ("FAILURE", "2026-12-04T10:00:00Z"),
            ("FAILURE", "2026-12-04T10:00:00Z"),
            ("SUCCESS", "2026-12-04T11:00:00Z"),
        ])
        assert LAND.land(7, self.HEAD, False)["ok"] is True
        assert [c for c in calls_ok if c[1:3] == ("run", "rerun")] == [("gh", "run", "rerun", "42", "--failed")]

        # Stale failure snapshot followed by a NEW attempt that fails raises immediately.
        calls_fail = self.land_fakes(monkeypatch, verdict_passed=True, gate_states=[
            ("FAILURE", "2026-12-04T10:00:00Z"),
            ("FAILURE", "2026-12-04T10:00:00Z"),
            ("FAILURE", "2026-12-04T11:00:00Z"),
        ])
        with pytest.raises(LAND.LandError, match="failed again after the single rerun"):
            LAND.land(7, self.HEAD, False)
        assert len([c for c in calls_fail if c[1:3] == ("run", "rerun")]) == 1

        # Stale failure snapshot that never transitions times out cleanly.
        ticks = iter([0.0, 0.0, float(LAND.WAIT_CI_TIMEOUT)])
        monkeypatch.setattr(LAND.time, "monotonic", lambda: next(ticks))
        self.land_fakes(monkeypatch, verdict_passed=True, gate_states=[
            ("FAILURE", "2026-12-04T10:00:00Z"),
        ])
        with pytest.raises(LAND.LandError, match=f"still pending after {LAND.WAIT_CI_TIMEOUT}s"):
            LAND.land(7, self.HEAD, False)


def test_status_surfaces_downstream_review_wait(setup, monkeypatch):
    from types import SimpleNamespace
    goal = setup.planned("review-wait", "codex", "pinned")
    control = setup.host._control_store
    monkeypatch.setattr(control, "list_goal_tasks", lambda _: [
        {"plan_task_id": "T0", "task_id": "implementation", "status": "QUEUED", "failure_classification": ""}])
    monkeypatch.setattr(control.task_store, "get_events", lambda _: [
        SimpleNamespace(type="MODEL_SELECTED", metadata={"review_outlook": {"state": "held", "until": 123.0}}),
        SimpleNamespace(type="MODEL_SELECTED", metadata={"guard": "account_health"})])
    summary = SupervisorRequests(setup.host)._goal_summary(goal)
    assert summary["review_outlook"] == {"state": "held", "until": 123.0}
    assert summary["steps"][0]["review_outlook"] == summary["review_outlook"]
