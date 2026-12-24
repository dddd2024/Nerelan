"""Provider-free campaign tests: real local git and deterministic service fakes."""

import builtins
import os
import hashlib
from http.server import BaseHTTPRequestHandler
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from reverse_agent.platform_v1 import research_loop
from reverse_agent.model_access import credential_relay
from reverse_agent.platform_v1.research_loop import ResearchLoop, main, configured_loop
from reverse_agent.platform_v1.run_store import TaskStoreError


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


class Goals:
    def __init__(self):
        self.records = {}
        self.requests = []
        self.launches = []
        self.windows = [SimpleNamespace(id="window", status="ACTIVE", repositories=("owner/research",))]
        self.control_store = SimpleNamespace(
            active_window=lambda: next((w for w in reversed(self.windows) if w.status == "ACTIVE"), None),
            active_windows=lambda: tuple(w for w in self.windows if w.status == "ACTIVE"),
            get_goal=lambda goal_id: self.goal(goal_id),
            goal_id_for_task=lambda task_id: self.goal_of_task(task_id),
            prior_research_work=lambda **_: None,
            list_goal_tasks=lambda goal_id: [
                {**link, "goal_revision": link.get("goal_revision", self.records[goal_id]["revision"])}
                for link in self._snapshot(goal_id).get("task_links", [])
                if link.get("goal_revision", self.records[goal_id]["revision"]) == self.records[goal_id]["revision"]
            ],
        )

    def create(self, payload):
        key = payload["idempotency_key"]
        if key not in self.records:
            self.requests.append(payload)
            self.records[key] = dict(id=key, idempotency_key=key, repository=payload["repository"],
                                     status="DRAFT", revision=1, task_links=[])
        return SimpleNamespace(**self.records[key])

    def detail(self, goal_id):
        raise AssertionError("research polling must not request Goal detail and its quota forecast")

    def timeline_snapshot(self, goal_id):
        return self._snapshot(goal_id)

    def _snapshot(self, goal_id):
        return dict(self.records[goal_id])

    def goal(self, goal_id):
        """The Goal behind a round, as the control store reports it."""
        record = self.records.get(goal_id)
        if record is None:
            raise TaskStoreError(f"goal_not_found:{goal_id}")
        return SimpleNamespace(id=goal_id, idempotency_key=record.get("idempotency_key", ""),
                               repository=record.get("repository", ""),
                               revision=record.get("revision"), status=record.get("status"))

    def goal_of_task(self, task_id):
        """The Goal that owns a step, as the control store reports it."""
        for goal_id, record in self.records.items():
            for link in record.get("task_links", []):
                if link.get("task_id") == task_id:
                    return goal_id
        raise TaskStoreError(f"goal_link_not_found:{task_id}")

    def approve(self, goal_id, **kwargs):
        self.records[goal_id]["status"] = "APPROVED"

    def launch(self, goal_id, **kwargs):
        if self.records[goal_id]["status"] != "RUNNING":
            self.launches.append(goal_id)
            self.records[goal_id]["status"] = "RUNNING"


class Planner:
    def __init__(self, goals):
        self.goals = goals
        self.starts = []

    def status(self, goal_id):
        return {"status": "NONE"}

    def start(self, goal_id, **kwargs):
        self.starts.append(goal_id)
        self.goals.records[goal_id]["status"] = "PLANNED"


class StoreBackedGoals(Goals):
    """The fake goal service whose task truth is a real TaskStore.

    Queue-only cancellation is the platform's own contract, so the regression
    runs against that contract instead of a re-implementation of it.
    """

    def __init__(self, store):
        super().__init__()
        self.store = store

    def _snapshot(self, goal_id):
        record = dict(self.records[goal_id])
        links = []
        for link in record.get("task_links", []):
            item = dict(link)
            item.setdefault("plan_task_id", item["task_id"])
            try:
                task = self.store.get_task(item["task_id"], event_limit=0)
            except TaskStoreError:
                task = None
            if task is None:
                # The TaskStore can no longer answer for this step.
                item["status"] = item.get("status", "QUEUED")
                item["failure"] = None
            else:
                item["status"] = task.status
                item["failure"] = self._failure_view(task)
            links.append(item)
        record["task_links"] = links
        return record

    @staticmethod
    def _failure_view(task):
        if task.status not in {"FAILED", "BLOCKED", "INTERRUPTED", "CANCELLED"}:
            return None
        return {"classification": task.failure_classification or "",
                "detail": task.failure_detail or ""}


class ResearchLoopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Tests")
        self.git("config", "user.email", "tests@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.autocrlf", "false")
        self.git("remote", "add", "origin", "https://github.com/owner/research.git")
        (self.repo / "seed").write_text("base\n")
        self.git("add", "seed")
        self.git("commit", "-m", "initial")
        self.base = self.git("rev-parse", "HEAD")
        self.config = dict(campaign_id="campaign", repository="owner/research", objective="Find evidence",
                           state_dir=str(self.root / "state"), executor_kind="codex", binding_ref="binding",
                           max_rounds=12, max_hours=72, max_consecutive_failed_rounds=2, poll_seconds=1,
                           max_job_wait_hours=24)
        self.file = self.root / "campaign.json"
        write_json(self.file, self.config)
        self.goals = Goals()
        self.planner = Planner(self.goals)
        self.now = 1000
        self.broker = self.root / "broker"

    def git(self, *args):
        result = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result.stdout.strip()

    def loop(self):
        return ResearchLoop(self.file, goal_service=self.goals, planner=self.planner,
                            broker_root=self.broker, repo_dir=self.repo, clock=lambda: self.now)

    def state(self):
        return json.loads((self.root / "state/campaign/state.json").read_text())

    def round(self, n=1):
        return json.loads((self.root / f"state/campaign/rounds/{n}.json").read_text())

    def tick(self):
        # Every tick uses a fresh instance: exercise all persisted phase boundaries.
        self.loop().tick()

    def launch(self):
        for _ in range(4):
            self.tick()
        self.assertEqual(self.round(self.state()["round"])["state"], "LAUNCHED")

    def task(self, task_id, files, base=None):
        self.git("switch", "-c", task_id, base or "main")
        for name, content in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if name.endswith("/job.json"):
                content = json.dumps(self.request(Path(name).parent.name))
            path.write_text(content)
        self.git("add", "--", *files)
        self.git("commit", "-m", task_id)
        sha = self.git("rev-parse", "HEAD")
        self.git("switch", "main")
        return dict(task_id=task_id, status="READY_FOR_REVIEW", publication={"commit_sha": sha})

    def complete(self, tasks, n=1, status="COMPLETED"):
        self.goals.records[f"campaign-round-{n}"].update(status=status, task_links=tasks)

    def store_backed_goals(self):
        """Run the campaign against a real TaskStore, so the queue contract is the platform's."""
        from reverse_agent.platform_v1.control_store import PlatformControlStore
        from reverse_agent.platform_v1.run_store import TaskStore
        store = TaskStore(str(self.root / "tasks.sqlite3"))
        self.addCleanup(store._conn.close)
        PlatformControlStore(store)  # owns the coordinator claim table
        self.goals = StoreBackedGoals(store)
        self.planner = Planner(self.goals)
        return store

    def store_task(self, store, title, status="QUEUED", classification="", detail=""):
        """Create a real task and walk it to the given status."""
        task = store.create_task(title=title, repository="owner/research",
                                 executor_kind="codex", binding_ref="binding")
        if status == "READY_FOR_REVIEW":
            for step in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
                store.transition_to(task.id, step)
        elif classification:
            store.classify_failure(task.id, classification=classification, detail=detail)
        elif status != "QUEUED":
            store.transition_to(task.id, status)
        return task

    def request(self, job):
        return dict(job_id=job, command="true", files=[], outputs=[],
                    max_wall_seconds=10, gpu=False, purpose="test")

    def digest(self, job):
        raw = json.dumps(self.request(job)).encode()
        return hashlib.sha256(raw + b"{}").hexdigest()

    def receipt(self, job, mismatch=False):
        source = self.broker / job
        source.mkdir(parents=True, exist_ok=True)
        data = b"measurement\n"
        (source / "outputs").mkdir(exist_ok=True)
        (source / "outputs/value.txt").write_bytes(data)
        (source / "stdout.log").write_bytes(b"ok")
        write_json(source / "receipt.json", {"job_id": job, "state": "RESULT_COLLECTED", "request_digest": self.digest(job)})
        write_json(source / "manifest.json", {"files": [
            {"path": "outputs/value.txt", "size": len(data),
             "sha256": "0" * 64 if mismatch else hashlib.sha256(data).hexdigest()},
            {"path": "stdout.log", "size": 2, "sha256": hashlib.sha256(b"ok").hexdigest()}]})

    def ignore_results(self):
        (self.repo / ".gitignore").write_text("results/\n*.log\n*.bin\n")
        self.git("add", ".gitignore")
        self.git("commit", "-m", "ignore result artifacts")
        self.base = self.git("rev-parse", "HEAD")

    def ignored_receipt(self, job):
        source = self.broker / job
        files = {"outputs/value.bin": b"measurement\n", "stdout.log": b"ok\n", "stderr.log": b"err\n"}
        for name, data in files.items():
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        write_json(source / "receipt.json", {"job_id": job, "state": "RESULT_COLLECTED",
                                             "request_digest": self.digest(job)})
        write_json(source / "manifest.json", {"files": [
            {"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in files.items()]})

    def crash_import_leftovers(self):
        job = "campaign-r1-job"
        self.launch()
        self.complete([self.task("task", {f".nerelan-remote/outbox/{job}/job.json": "{}"})])
        self.receipt(job)
        for _ in range(3):
            self.tick()
        from reverse_agent.platform_v1 import research_loop
        replace = research_loop.os.replace
        def crash(source, dest):
            if str(dest).endswith("value.txt"):
                raise OSError("crash leaving temporary")
            replace(source, dest)
        with patch.object(research_loop.os, "replace", side_effect=crash):
            self.tick()
        self.assertEqual(self.round()["state"], "RESULTS_IMPORTED")
        return job

    def test_default_round_brief_matches_legacy_objective_exactly(self):
        expected = (
            "Find evidence\n\nResearch round 1 (attempt 1; 0 earlier round(s) integrated work, "
            "0 earlier attempt(s) produced nothing and do not count as rounds).\n"
            "Read RESEARCH_LOG.md, results/ and earlier rounds in the repository. "
            "Append a section for this round to RESEARCH_LOG.md: hypothesis, what was run, "
            "what the results show, what's next; state uncertainty. Request remote experiments "
            "only through .nerelan-remote/outbox/<job_id>/job.json; prefix job ids campaign-r1-. "
            "Job request format: put the input files in that outbox directory, then write job.json LAST "
            "with exactly these fields (job_id, command, files, outputs, max_wall_seconds, gpu, purpose), "
            'for example {"job_id": "campaign-r1-baseline", "command": "python3 run.py --seed 0", '
            '"files": ["run.py"], "outputs": ["results/*.json"], "max_wall_seconds": 900, '
            '"gpu": false, "purpose": "One sentence on what this run measures"}. '
            "files are paths relative to the outbox directory; the command runs in the job's own server "
            "directory with those files; outputs are relative glob patterns collected after the run; "
            "gpu false hides all GPUs. A job id is never run twice: use a new id for every attempt and "
            "never edit a submitted request. Collected results appear in results/<job_id>/ for a later "
            "round, not in this one. All server research directories, experiment files and raw data "
            "MUST live under ~/wjc; write outputs, temporary files and caches inside the broker job directory. "
            "Write CAMPAIGN_DONE.md with justification when the objective is met or cannot be met. "
            "Successful CLI execution is not functional or scientific acceptance.")
        self.assertEqual(self.loop()._objective(1, False), expected)
        write_json(self.file, dict(self.config, round_brief=None))
        self.assertEqual(self.loop()._objective(1, False), expected)

    def test_default_brief_uses_configured_broker_allowed_root(self):
        from reverse_agent.platform_v1.remote_jobs import ENV_PROFILE, configured_broker

        default = self.loop()._objective(1, False)
        profile = self.root / "profile.json"
        env = {ENV_PROFILE: str(profile), research_loop.ENV_CAMPAIGN: str(self.file)}
        for allowed in ("wjc", "custom/root"):
            write_json(profile, dict(ssh_alias="lab", allowed_root=allowed, remote_root=f"{allowed}/jobs",
                                     local_root=str(self.broker), scan_roots=[str(self.repo)]))
            with self.subTest(allowed=allowed), patch.dict(os.environ, env), patch.object(
                    research_loop, "resolve_repository_workspace", return_value=SimpleNamespace(repo_dir=self.repo)):
                loop = configured_loop(goal_service=self.goals, planner=self.planner, broker=configured_broker())
                self.assertEqual(loop.broker_root, self.broker)
                self.assertEqual(loop._objective(1, False), default.replace("~/wjc", f"~/{allowed}"))

    def test_maintenance_campaign_disables_research_brief_stop_and_log(self):
        brief = "Execute the planned maintenance tasks."
        write_json(self.file, dict(self.config, round_brief=brief, stop_file="", log_file=""))
        self.launch()
        self.complete([self.task("maintenance", {"CAMPAIGN_DONE.md": "ignored\n"})])
        for _ in range(7):
            self.tick()
        record = self.round()
        self.assertEqual(record["state"], "DONE")
        self.assertEqual(self.round(2)["state"], "PLANNING")
        self.assertNotIn("research_log_updated", record)
        self.assertNotIn("research_log_present", record)
        self.assertTrue(self.goals.requests[0]["objective"].endswith("\n" + brief))
        for text in (record["objective"], json.dumps(record["history"]), json.dumps(self.state()["history"])):
            self.assertNotRegex(text, r"RESEARCH_LOG|CAMPAIGN_DONE|~/wjc")

    def test_empty_brief_keeps_write_scope_and_null_files_disable_checks(self):
        write_json(self.file, dict(self.config, round_brief="", stop_file=None, log_file=None,
                                   require_write_scope=True, max_rounds=1))
        self.tick()
        self.goals.records["campaign-round-1"]["tasks"] = []
        self.launch()
        objective = self.goals.requests[0]["objective"]
        self.assertTrue(objective.endswith("Omit allowed_paths for reviews and unchecked tasks.\n"))
        self.complete([self.task("maintenance", {"report.md": "done\n"})])
        for _ in range(7):
            self.tick()
        self.assertNotIn("research_log_present", self.round())
        self.assertEqual(self.state()["state"], "COMPLETED")
        self.assertEqual(self.state()["history"][-1]["detail"], "round limit")

    def test_custom_campaign_files_track_updates_and_stop_only_between_rounds(self):
        log, stop = "notes/progress.md", "notes/done.md"
        write_json(self.file, dict(self.config, log_file=log, stop_file=stop))
        self.launch()
        self.assertIn(f"Read {log}", self.round()["objective"])
        self.assertIn(f"Write {stop}", self.round()["objective"])
        self.complete([self.task("first", {"CAMPAIGN_DONE.md": "ignored\n"})])
        for _ in range(6):
            self.tick()
        self.assertFalse(self.round()["research_log_present"])
        self.assertIn(f"{log} was not updated", json.dumps(self.round()["history"]))
        self.launch()
        self.complete([self.task("second", {log: "done\n", stop: "finished\n"})], 2)
        for _ in range(7):
            self.tick()
        record = self.round(2)
        self.assertTrue(record["research_log_updated"])
        self.assertTrue(record["research_log_present"])
        self.assertEqual(record["state"], "DONE")
        self.assertEqual(self.state()["state"], "COMPLETED")
        self.assertIn(stop, self.state()["history"][-1]["detail"])

    def test_campaign_policy_rejects_invalid_types_and_unsafe_paths(self):
        for name in ("round_brief", "stop_file", "log_file"):
            invalid = [False, 0, [], {}]
            if name != "round_brief":
                invalid.extend(["/absolute", "C:/absolute", "../escape", "dir/../escape", r"dir\file", "."])
            for value in invalid:
                with self.subTest(name=name, value=value), self.assertRaisesRegex(ValueError, name):
                    write_json(self.file, {**self.config, name: value})
                    research_loop.load_campaign(self.file)

    def test_three_rounds_and_restarts(self):
        for n in range(1, 4):
            self.launch()
            job = f"campaign-r{n}-experiment"
            files = {"RESEARCH_LOG.md": f"Round {n}: hypothesis, run, result uncertain, next\n",
                     f".nerelan-remote/outbox/{job}/job.json": json.dumps({"job_id": job})}
            if n == 3:
                files["CAMPAIGN_DONE.md"] = "Objective met with evidence."
            task = self.task(f"task-{n}", files)
            self.complete([task], n)
            for _ in range(3):
                self.tick()
            self.assertEqual(self.round(n)["state"], "WAITING_JOBS")
            self.tick()
            self.assertEqual(self.round(n)["state"], "WAITING_JOBS")
            self.receipt(job)
            self.tick()
            self.assertEqual(self.round(n)["state"], "RESULTS_IMPORTED")
            self.assertEqual((self.repo / f"results/{job}/outputs/value.txt").read_bytes(), b"measurement\n")
            for _ in range(2):
                self.tick()
            self.assertEqual(self.round(n)["state"], "DONE")
            self.assertTrue(self.round(n)["research_log_present"])
            self.assertTrue(self.round(n)["research_log_updated"])
            transitions = [event["state"] for event in self.round(n)["history"]]
            self.assertEqual(transitions[:6], ["CREATING", "PLANNING", "LAUNCHED", "GOAL_DONE",
                                               "INTEGRATED", "WAITING_JOBS"])
            self.assertEqual(transitions[-2:], ["RESULTS_IMPORTED", "DONE"])
        self.tick()
        self.assertEqual(self.state()["state"], "COMPLETED")
        self.assertEqual([r["idempotency_key"] for r in self.goals.requests],
                         [f"campaign-round-{n}" for n in range(1, 4)])
        self.assertEqual(len(self.planner.starts), 3)
        self.assertEqual(len(self.goals.launches), 3)
        for request in self.goals.requests:
            self.assertIn("~/wjc", request["objective"])
            self.assertIn("RESEARCH_LOG.md", request["objective"])
        self.assertEqual(len(self.git("log", "--merges", "--format=%s").splitlines()), 3)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_no_window_and_recovery(self):
        self.goals.windows = []
        self.tick()
        self.assertEqual(self.state()["state"], "PAUSED_NO_WINDOW")
        self.assertEqual(self.goals.requests, [])
        self.goals.windows = [SimpleNamespace(id="existing", status="ACTIVE", repositories=("owner/research",))]
        self.launch()
        self.assertEqual(self.state()["state"], "RUNNING")
        self.assertEqual(self.goals.windows[0].id, "existing")

    def test_selects_matching_repository_across_active_windows(self):
        launched_windows = []
        original_launch = self.goals.launch

        def record_launch(goal_id, **kwargs):
            launched_windows.append(kwargs.get("window_id"))
            return original_launch(goal_id, **kwargs)

        self.goals.launch = record_launch
        self.goals.windows = [
            SimpleNamespace(id="research-win", status="ACTIVE", repositories=("owner/research",)),
            SimpleNamespace(id="other-win", status="ACTIVE", repositories=("owner/other",)),
        ]
        self.launch()
        self.assertEqual(launched_windows, ["research-win"])

    def test_conflict_continues(self):
        first = self.task("first", {"seed": "first\n"}, self.base)
        conflict = self.task("conflict", {"seed": "conflict\n"}, self.base)
        other = self.task("other", {"other": "other\n"}, self.base)
        self.launch()
        self.complete([first, conflict, other])
        self.tick()
        self.tick()
        integrations = self.round()["integrations"]
        self.assertTrue(integrations["first"]["integrated"])
        self.assertIn("error", integrations["conflict"])
        self.assertTrue(integrations["other"]["integrated"])
        self.assertEqual(self.round()["task_outcomes"]["conflict"], "INTEGRATION_FAILED")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_restart_aborts_only_the_campaigns_conflicting_merge(self):
        first = self.task("first", {"seed": "first\n"}, self.base)
        conflict = self.task("conflict", {"seed": "conflict\n"}, self.base)
        other = self.task("other", {"other": "other\n"}, self.base)
        self.launch()
        self.complete([first, conflict, other])
        self.tick()
        loop = self.loop()
        original = loop._git
        def crash(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[0] == "merge" and result.returncode:
                raise RuntimeError("crash before abort")
            return result
        with patch.object(loop, "_git", side_effect=crash):
            with self.assertRaisesRegex(RuntimeError, "crash before abort"):
                loop.tick()
        self.tick()
        self.assertIn("interrupted", self.round()["integrations"]["conflict"]["error"])
        self.assertTrue(self.round()["integrations"]["other"]["integrated"])
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_terminal_snapshot_pins_task_commit(self):
        first = self.task("first", {"evidence": "first\n"})
        alternate = self.task("alternate", {"evidence": "alternate\n"})
        self.launch()
        self.complete([first])
        self.tick()
        first["publication"]["commit_sha"] = alternate["publication"]["commit_sha"]
        self.tick()
        self.assertEqual((self.repo / "evidence").read_text(), "first\n")

    def test_native_task_snapshot_reuses_temporary_index_without_mutating_worktree(self):
        worktree = self.root / "native-task"
        self.git("worktree", "add", "--detach", str(worktree), self.base)
        (worktree / "RESEARCH_LOG.md").write_bytes(b"Hypothesis, run, uncertain result, next.\n")
        (worktree / ".nerelan-remote/outbox/campaign-r1-native").mkdir(parents=True)
        (worktree / ".nerelan-remote/outbox/campaign-r1-native/job.json").write_bytes(json.dumps(self.request("campaign-r1-native")).encode())
        task = SimpleNamespace(id="native-task", execution_id="native-exec", evidence_refs=[],
                               repository="owner/research")
        run = SimpleNamespace(worktree_path=str(worktree), execution_id=task.execution_id,
                              accepted_checkpoint="POST_VALIDATION", repository_base_sha=self.base)
        self.goals.store = SimpleNamespace(get_task=lambda task_id: task,
            get_latest_durable_run_observation=lambda task_id: SimpleNamespace(run_id="run"),
            _get_durable_run=lambda run_id: run)
        self.launch()
        self.complete([dict(task_id=task.id, status="READY_FOR_REVIEW", publication=None)])
        self.tick()
        sha = self.round()["tasks"][0]["commit_sha"]
        self.assertEqual(len(sha), 40, self.round()["tasks"])
        self.assertNotEqual(sha, self.base)
        self.assertEqual(subprocess.check_output(["git", "-C", str(worktree), "rev-parse", "HEAD"],
                                                text=True).strip(), self.base)
        self.assertEqual(subprocess.check_output(["git", "-C", str(worktree), "diff", "--cached", "--name-only"],
                                                text=True).strip(), "")
        self.assertTrue((worktree / "RESEARCH_LOG.md").exists())
        self.assertEqual(self.loop()._task_commit(dict(task_id=task.id)), sha)
        self.tick()
        self.assertTrue((self.repo / "RESEARCH_LOG.md").exists())
        self.assertEqual(self.round()["jobs"], ["campaign-r1-native"])

    def test_manifest_mismatch_recorded(self):
        self.launch()
        self.complete([self.task("task", {".nerelan-remote/outbox/campaign-r1-bad/job.json": "{}"})])
        self.receipt("campaign-r1-bad", mismatch=True)
        for _ in range(4):
            self.tick()
        self.assertIn("manifest mismatch", self.round()["imports"]["campaign-r1-bad"]["error"])
        self.assertFalse((self.repo / "results/campaign-r1-bad").exists())

    def test_stop_and_expiry(self):
        self.tick()
        stop = self.root / "state/campaign/STOP"
        stop.touch()
        self.tick()
        self.assertEqual(self.state()["state"], "STOPPED")
        stop.unlink()
        self.tick()
        self.assertEqual(self.state()["state"], "STOPPED")

    def test_max_hours(self):
        self.tick()
        self.now += 72 * 3600
        self.tick()
        self.assertEqual(self.state()["state"], "EXPIRED")

    def test_max_rounds(self):
        self.config["max_rounds"] = 1
        write_json(self.file, self.config)
        self.launch()
        self.complete([self.task("task", {"RESEARCH_LOG.md": "round 1"})])
        for _ in range(8):
            self.tick()
        self.assertEqual(self.state()["state"], "COMPLETED")
        self.assertEqual(len(self.goals.requests), 1)

    def test_consecutive_failures(self):
        for n in (1, 2):
            self.launch()
            self.complete([], n, "FAILED")
            for _ in range(6):
                self.tick()
        self.assertEqual(self.state()["state"], "PAUSED_FAILING")
        self.assertEqual(len(self.goals.requests), 2)

    def owner_window(self, admit_error=None):
        """An Owner continuous run: bare launches are refused; rounds are admitted (#1939)."""
        self.goals.windows = [SimpleNamespace(id="owner-run", status="ACTIVE", repositories=("owner/research",),
                                              confirmation_mode="OWNER_WINDOW", continuous=True)]
        admits = []

        def refuse(goal_id, **kwargs):
            raise AssertionError("bare launch into an owner window")

        def admit(goal_id, window_id):
            admits.append((goal_id, window_id))
            if admit_error is not None and admit_error():
                raise research_loop.TaskStoreError(admit_error())
            goal = self.goals.records[goal_id]
            goal.update(status="RUNNING", window_id=window_id, task_links=[{
                "task_id": f"{goal_id}-fixture-task", "goal_revision": goal["revision"], "status": "QUEUED",
            }])

        self.goals.launch = refuse
        return admits, admit

    def owner_loop(self, admit):
        return ResearchLoop(self.file, goal_service=self.goals, planner=self.planner, broker_root=self.broker,
                            repo_dir=self.repo, clock=lambda: self.now, admit=admit)

    def test_owner_window_round_is_admitted_not_launched(self):
        admits, admit = self.owner_window()
        for _ in range(6):
            self.owner_loop(admit).tick()
        self.assertEqual(self.round(1)["state"], "LAUNCHED")
        self.assertEqual(admits, [("campaign-round-1", "owner-run")])
        self.assertEqual(self.goals.records["campaign-round-1"]["status"], "RUNNING")

    def test_owner_window_admission_is_visible_while_the_call_runs(self):
        admits, admit = self.owner_window()

        def slow_admission(goal_id, window_id):
            with patch.object(builtins, "print") as printed:
                self.assertEqual(main(["status", "--campaign", str(self.file), "--json"]), 0)
            observed = json.loads(printed.call_args.args[0])["current_round"]
            self.assertEqual(observed["state"], "PLANNING")
            self.assertEqual(observed["history"][-1]["detail"], "owner window admission started")
            self.assertEqual(observed["admission"], {
                "state": "IN_PROGRESS", "goal_id": goal_id, "goal_revision": 1,
                "window_id": window_id, "started_at": self.now,
            })
            self.now += 127
            admit(goal_id, window_id)

        for _ in range(6):
            self.owner_loop(slow_admission).tick()
        result = self.round(1)
        self.assertEqual(result["state"], "LAUNCHED")
        self.assertEqual(result["admission"]["state"], "ADMITTED")
        self.assertEqual(result["admission"]["finished_at"], self.now)
        self.assertEqual(result["admission"]["elapsed_seconds"], 127)
        self.assertEqual(admits, [("campaign-round-1", "owner-run")])

    def test_owner_window_admission_return_without_commit_is_unconfirmed(self):
        admits, _ = self.owner_window()
        snapshot = self.goals.timeline_snapshot
        returned = []

        def no_commit(goal_id, window_id):
            admits.append((goal_id, window_id))
            self.now += 127

        def read_goal(goal_id):
            if (self.round(1).get("admission") or {}).get("state") == "RETURNED":
                returned.append(self.round(1)["admission"])
            return snapshot(goal_id)

        with patch.object(self.goals, "timeline_snapshot", side_effect=read_goal):
            for _ in range(4):
                self.owner_loop(no_commit).tick()
        self.assertEqual(len(returned), 1)
        self.assertEqual(returned[0]["finished_at"], self.now)
        self.assertEqual(returned[0]["elapsed_seconds"], 127)
        self.assertEqual(self.round(1)["admission"], {**returned[0], "state": "UNCONFIRMED"})
        self.assertEqual(self.round(1)["state"], "LAUNCHED")
        self.assertEqual(self.round(1)["history"][-1]["detail"], "owner window admission unconfirmed")
        self.assertEqual(snapshot("campaign-round-1")["status"], "PLANNED")
        self.assertEqual(admits, [("campaign-round-1", "owner-run")])

    def test_owner_window_admission_approval_without_launch_persists_unconfirmed(self):
        admits, _ = self.owner_window()

        def approve_only(goal_id, window_id):
            admits.append((goal_id, window_id))
            self.goals.approve(goal_id, expected_revision=1)

        def refuse_legacy_launch(goal_id, *, expected_revision, window_id, can_launch):
            admission = self.round(1)["admission"]
            self.assertEqual((admission["goal_id"], admission["goal_revision"], admission["window_id"]),
                             (goal_id, expected_revision, window_id))
            self.assertEqual(admission["state"], "UNCONFIRMED")
            self.assertTrue(can_launch())
            raise TaskStoreError("owner_window_goal_not_confirmed")

        with patch.object(self.goals, "launch", side_effect=refuse_legacy_launch) as launch:
            with self.assertRaisesRegex(TaskStoreError, "owner_window_goal_not_confirmed"):
                for _ in range(4):
                    self.owner_loop(approve_only).tick()
            launch.assert_called_once()
        self.assertEqual(self.round(1)["state"], "PLANNING")
        self.assertEqual(self.round(1)["admission"]["state"], "UNCONFIRMED")

        self.owner_loop(approve_only).tick()
        self.assertEqual(self.round(1)["state"], "FAILED")
        self.assertEqual(self.round(1)["admission"]["state"], "UNCONFIRMED")
        self.assertEqual(admits, [("campaign-round-1", "owner-run")])

    def test_restart_after_committed_owner_admission_reconciles_without_replay(self):
        admits, admit = self.owner_window()

        def lose_reply(goal_id, window_id):
            admit(goal_id, window_id)
            raise SystemExit("host lost after admission committed")

        with self.assertRaises(SystemExit):
            for _ in range(6):
                self.owner_loop(lose_reply).tick()
        pending = self.round(1)
        self.assertEqual(pending["state"], "PLANNING")
        self.assertEqual(pending["admission"]["state"], "IN_PROGRESS")
        self.goals.windows.clear()
        self.now += 200
        self.owner_loop(admit).tick()
        recovered = self.round(1)
        self.assertEqual(recovered["state"], "LAUNCHED")
        self.assertEqual(recovered["admission"], {
            **pending["admission"], "state": "RECONCILED", "recovered_at": self.now,
        })
        self.assertEqual(admits, [("campaign-round-1", "owner-run")])
        self.assertEqual(self.planner.starts, ["campaign-round-1"])

    def test_owner_window_admission_refusal_waits_and_retries(self):
        refusal = ["owner_window_admit_preflight_failed:no_runnable_model"]
        admits, admit = self.owner_window(admit_error=lambda: refusal[0] if refusal else None)
        for _ in range(6):
            self.owner_loop(admit).tick()
        self.assertEqual(self.round(1)["state"], "PLANNING")
        self.assertIn("waiting for owner window admission: owner_window_admit_preflight_failed",
                      self.round(1)["history"][-1]["detail"])
        self.assertEqual(len(admits), 1)  # paced, not retried every tick
        waiting = self.round(1)
        self.assertEqual(waiting["admission"]["state"], "WAITING")
        self.assertEqual(waiting["admission"]["reason"], refusal[0])
        self.assertEqual(waiting["admission"]["finished_at"], self.now)
        with patch.object(self.goals, "timeline_snapshot", wraps=self.goals.timeline_snapshot) as snapshot:
            self.owner_loop(admit).tick()
        snapshot.assert_any_call(waiting["goal_id"])
        self.assertEqual(self.round()["admission"], waiting["admission"])
        self.assertEqual(len(admits), 1)
        self.now += research_loop.ADMIT_RETRY_SECONDS
        self.owner_loop(admit).tick()
        self.assertEqual(self.round(1)["history"], waiting["history"])
        self.assertEqual(self.round(1)["admission"]["started_at"], self.now)
        self.assertEqual(len(admits), 2)
        self.now += research_loop.ADMIT_RETRY_SECONDS
        refusal.clear()
        self.owner_loop(admit).tick()
        self.assertEqual(self.round(1)["state"], "LAUNCHED")
        self.assertEqual(self.round(1)["admission"]["state"], "ADMITTED")
        self.assertEqual(len(admits), 3)
        self.assertEqual(self.state()["state"], "RUNNING")

    def test_owner_window_without_host_admission_waits(self):
        admits, _ = self.owner_window()
        for _ in range(6):
            self.owner_loop(None).tick()
        self.assertEqual(self.round(1)["state"], "PLANNING")
        self.assertIn("not a continuous run", self.round(1)["history"][-1]["detail"])
        self.assertEqual(self.round(1)["admission"]["state"], "WAITING")
        self.assertNotIn("started_at", self.round(1)["admission"])
        self.assertEqual(self.goals.records["campaign-round-1"]["status"], "PLANNED")

    def test_goal_approved_outside_owner_admission_fails_only_its_round(self):
        admits, admit = self.owner_window()
        self.owner_loop(admit).tick()
        self.owner_loop(admit).tick()
        self.goals.records["campaign-round-1"]["status"] = "APPROVED"  # pre-#1939 approve-then-launch
        for _ in range(6):
            self.owner_loop(admit).tick()
        self.assertEqual(self.round(1)["state"], "FAILED")
        self.assertIn("approved outside owner window admission", self.round(1)["history"][-1]["detail"])
        self.assertNotIn("campaign-round-1", [goal for goal, _ in admits])
        self.now += 120
        for _ in range(6):
            self.owner_loop(admit).tick()
        self.assertEqual(self.round(2)["state"], "LAUNCHED")
        self.assertIn(("campaign-round-2", "owner-run"), admits)

    def test_interrupted_round_not_replayed(self):
        self.launch()
        self.complete([dict(task_id="interrupted", status="INTERRUPTED")], status="RUNNING")
        for _ in range(6):
            self.tick()
        self.assertEqual(self.round()["state"], "INTERRUPTED")
        self.tick()
        self.assertIn("previous round was INTERRUPTED", self.goals.requests[-1]["objective"])
        self.assertEqual(len(self.goals.launches), 1)

    def resumable_window(self, **changes):
        window = self.goals.windows[0]
        values = dict(capabilities=("execute_task", "resume_task"), retries_used=0, max_retries=3)
        values.update(changes)
        for name, value in values.items():
            setattr(window, name, value)

    def test_resumable_interrupted_task_keeps_round_open_until_integrated(self):
        # Short test 2026-10-21 (#1320): ending the round froze the task's job request outside integration.
        self.resumable_window()
        self.launch()
        job = "campaign-r1-resumed"
        interrupted = dict(task_id="task", status="INTERRUPTED")
        self.complete([interrupted], status="RUNNING")
        for _ in range(3):
            self.tick()
        self.assertEqual(self.round()["state"], "LAUNCHED")
        self.assertEqual(self.round()["resume_waiting"], ["task"])
        # The coordinator resumes it; its work, including the request, is integrated in this round.
        self.complete([self.task("task", {f".nerelan-remote/outbox/{job}/job.json": "{}"})])
        for _ in range(3):
            self.tick()
        self.assertEqual(self.round()["jobs"], [job])
        self.assertTrue(self.round()["integrations"]["task"]["integrated"])

    def test_interrupted_round_ends_when_resume_is_impossible_or_waited_out(self):
        for case in ("no_capability", "no_retries", "timeout"):
            with self.subTest(case=case):
                self.setUp()
                self.resumable_window(**{"no_capability": dict(capabilities=("execute_task",)),
                                         "no_retries": dict(retries_used=3), "timeout": {}}[case])
                self.launch()
                self.complete([dict(task_id="task", status="INTERRUPTED")], status="RUNNING")
                self.tick()
                if case == "timeout":
                    self.assertEqual(self.round()["state"], "LAUNCHED")
                    self.now += 60 * 60
                for _ in range(6):
                    self.tick()
                self.assertEqual(self.round()["state"], "INTERRUPTED")

    def test_orphaned_round_jobs_are_recorded_and_named_in_the_next_objective(self):
        self.launch()
        orphan = "campaign-r1-orphan"
        write_json(self.broker / orphan / "receipt.json", {"state": "RESULT_COLLECTED"})
        write_json(self.broker / "campaign-r2-later" / "receipt.json", {"state": "RUNNING"})
        self.complete([self.task("task", {"notes.md": "work\n"})])
        for _ in range(6):
            self.tick()
        self.assertEqual(self.round()["orphaned_jobs"], [orphan])
        self.assertNotIn(orphan, self.round()["imports"])
        self.assertFalse((self.repo / "results" / orphan).exists())
        self.tick()
        self.assertIn("ORPHANED jobs", self.goals.requests[-1]["objective"])
        self.assertIn(orphan, self.goals.requests[-1]["objective"])

    def test_idempotency_crash_after_create(self):
        loop = self.loop()
        original = loop._event
        def crash(record, state, detail, path):
            if state == "PLANNING":
                raise RuntimeError("simulated crash")
            original(record, state, detail, path)
        with patch.object(loop, "_event", side_effect=crash):
            with self.assertRaisesRegex(RuntimeError, "simulated"):
                loop.tick()
        self.tick()
        self.assertEqual(len(self.goals.requests), 1)

    def test_crash_after_merge_and_results_commit(self):
        self.launch()
        self.complete([self.task("task", {".nerelan-remote/outbox/campaign-r1-job/job.json": "{}"})])
        self.tick()
        loop = self.loop()
        original = loop._save
        def crash(record, path):
            if record.get("integrations", {}).get("task", {}).get("integrated"):
                raise RuntimeError("crash after merge")
            original(record, path)
        with patch.object(loop, "_save", side_effect=crash):
            with self.assertRaisesRegex(RuntimeError, "crash after merge"):
                loop.tick()
        self.tick()
        self.assertEqual(self.round()["jobs"], ["campaign-r1-job"])
        self.assertEqual(len(self.git("log", "--merges", "--format=%s").splitlines()), 1)
        self.tick()
        self.receipt("campaign-r1-job")
        loop = self.loop()
        original_event = loop._event
        def crash_import(record, state, detail, path):
            if state == "RESULTS_IMPORTED":
                raise RuntimeError("crash after import commit")
            original_event(record, state, detail, path)
        with patch.object(loop, "_event", side_effect=crash_import):
            with self.assertRaisesRegex(RuntimeError, "crash after import commit"):
                loop.tick()
        self.tick()
        self.assertEqual(self.round()["state"], "RESULTS_IMPORTED")
        self.assertEqual(self.git("log", "--format=%s").splitlines().count("round 1: results"), 1)

    def test_force_adds_only_verified_results_from_ignored_paths(self):
        self.ignore_results()
        (self.repo / "notes.log").write_text("unrelated log\n")
        unrelated = self.repo / "results/unrelated/value.bin"
        unrelated.parent.mkdir(parents=True)
        unrelated.write_text("unrelated output\n")
        self.launch()
        job = "campaign-r1-job"
        self.complete([self.task("task", {f".nerelan-remote/outbox/{job}/job.json": "{}"})])
        self.ignored_receipt(job)
        for _ in range(4):
            self.tick()
        self.assertEqual(self.round()["state"], "RESULTS_IMPORTED")
        committed = self.git("diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").splitlines()
        expected = [f"results/{job}/{name}" for name in (
            "receipt.json", "manifest.json", "stdout.log", "stderr.log", "outputs/value.bin")]
        expected.append("results/.gitattributes")  # first import pins evidence bytes
        self.assertEqual(sorted(committed), sorted(expected))
        self.assertEqual(self.git("ls-files", "--", "notes.log", "results/unrelated/value.bin"), "")
        ignored = self.git("status", "--porcelain", "--ignored").splitlines()
        self.assertIn("!! notes.log", ignored)
        self.assertIn("!! results/unrelated/", ignored)
        for _ in range(2):
            self.tick()
        self.assertEqual(self.git("log", "--format=%s").splitlines().count("round 1: results"), 1)

    def test_unrelated_staged_file_blocks_results_commit(self):
        self.ignore_results()
        self.launch()
        job = "campaign-r1-job"
        self.complete([self.task("task", {f".nerelan-remote/outbox/{job}/job.json": "{}"})])
        self.ignored_receipt(job)
        for _ in range(3):
            self.tick()
        self.assertEqual(self.round()["state"], "WAITING_JOBS")
        loop = self.loop()
        original = loop._git
        def crash_on_add(*args, **kwargs):
            if args[:2] == ("add", "-f"):
                raise RuntimeError("simulated import interruption")
            return original(*args, **kwargs)
        with patch.object(loop, "_git", side_effect=crash_on_add):
            with self.assertRaisesRegex(RuntimeError, "simulated import"):
                loop.tick()
        self.assertTrue(self.round()["import_pending"])
        staged = self.repo / "staged.txt"
        staged.write_text("unrelated\n")
        self.git("add", "--", "staged.txt")
        with self.assertRaisesRegex(RuntimeError, "unrelated staged files"):
            self.tick()
        self.assertNotIn("round 1: results", self.git("log", "--format=%s").splitlines())
        self.assertTrue((self.repo / f"results/{job}/receipt.json").exists())
        self.git("reset", "-q", "--", "staged.txt")
        staged.unlink()
        self.tick()
        self.assertEqual(self.round()["state"], "RESULTS_IMPORTED")
        self.assertEqual(self.git("log", "--format=%s").splitlines().count("round 1: results"), 1)

    def test_results_staging_is_not_retried_after_restart(self):
        self.ignore_results()
        self.launch()
        job = "campaign-r1-job"
        self.complete([self.task("task", {f".nerelan-remote/outbox/{job}/job.json": "{}"})])
        self.ignored_receipt(job)
        for _ in range(3):
            self.tick()
        self.assertEqual(self.round()["state"], "WAITING_JOBS")
        adds = []
        for _ in range(3):
            loop = self.loop()
            original = loop._git
            def counting(*args, original=original, **kwargs):
                if args[:2] == ("add", "-f"):
                    adds.append(args)
                return original(*args, **kwargs)
            with patch.object(loop, "_git", side_effect=counting):
                loop.tick()
        self.assertEqual(len(adds), 1)
        self.assertEqual(self.git("log", "--format=%s").splitlines().count("round 1: results"), 1)

    def test_slug_and_discovery_prefix(self):
        loop = self.loop()
        for identity in ("UPPER.Name", "a" * 101, "x", "A___B"):
            loop.config["campaign_id"] = identity
            slug = loop._job_prefix(1).removesuffix("-r1-")
            self.assertRegex(slug, r"^[a-z0-9-]{1,20}$")
            self.assertEqual(loop._job_prefix(1), loop._job_prefix(1))
        self.launch()
        task = self.task("task", {f".nerelan-remote/outbox/{job}/job.json": "{}"
                         for job in ("campaign-r1-ok", "other-r1-job", "campaign-r2-job")})
        self.complete([task])
        self.tick()
        self.tick()
        self.assertEqual(self.round()["jobs"], ["campaign-r1-ok"])
        self.assertIn("campaign-r1-", self.round()["objective"])

    def test_stale_receipts_resolve_and_next_objective(self):
        for state in ("RUNNING", "REJECTED", "RESULT_COLLECTED"):
            with self.subTest(state=state):
                record = {"imports": {}, "request_commit": self.base}
                self.assertFalse(self.loop()._bound_receipt(record, "campaign-r1-none", {"state": state}))
                self.assertEqual(record["imports"]["campaign-r1-none"]["error"], "STALE_RECEIPT")
        self.launch()
        self.complete([self.task("task", {".nerelan-remote/outbox/campaign-r1-job/job.json": "{}"})])
        write_json(self.broker / "campaign-r1-job/receipt.json", {"state": "RUNNING"})
        for _ in range(4):
            self.tick()
        self.assertEqual(self.round()["state"], "RESULTS_IMPORTED")
        self.assertEqual(self.round()["imports"]["campaign-r1-job"]["error"], "STALE_RECEIPT")
        self.assertFalse((self.repo / "results").exists())
        objective = self.loop()._objective(2, False)
        self.assertIn("campaign-r1-job", objective)
        self.assertIn("new job ids", objective)

    def test_failed_attempts_do_not_count_as_research_rounds(self):
        # jev-agent-security-002: six failed attempts, then "Research round 7" made a
        # 3-round objective look exhausted and the agent closed it with nothing run.
        loop = self.loop()
        rounds = loop.root / "rounds"
        rounds.mkdir(parents=True, exist_ok=True)
        write_json(rounds / "1.json", {"state": "DONE", "goal_failed": True, "integrations": {}})
        write_json(rounds / "2.json", {"state": "DONE", "integrations": {"t": {"integrated": True}}})
        write_json(rounds / "3.json", {"state": "FAILED", "integrations": {"t": {"integrated": False}}})
        objective = loop._objective(4, False)
        self.assertIn("Research round 2 (attempt 4; 1 earlier round(s) integrated work, "
                      "2 earlier attempt(s) produced nothing", objective)
        self.assertNotIn("Research round 4", objective)
        # Malformed history must not stop the campaign, nor count as a round.
        (rounds / "1.json").write_text("{not json", encoding="utf-8")
        write_json(rounds / "2.json", ["not", "a", "record"])
        self.assertIn("Research round 1 (attempt 4; 0 earlier round(s) integrated work",
                      loop._objective(4, False))

    def test_objective_states_a_request_the_broker_accepts(self):
        # Short test 2026-10-21: without the schema, agents refused to invent one and requested nothing.
        from reverse_agent.platform_v1.remote_jobs import RemoteJobBroker, REQUEST_FIELDS
        objective = self.loop()._objective(1, False)
        example = json.loads(objective.split("for example ", 1)[1].split("}", 1)[0] + "}")
        self.assertEqual(sorted(example), sorted(REQUEST_FIELDS))
        directory = self.repo / ".nerelan-remote/outbox" / example["job_id"]
        directory.mkdir(parents=True)
        (directory / "run.py").write_text("print('ok')\n", encoding="utf-8")
        write_json(directory / "job.json", example)
        broker = RemoteJobBroker.__new__(RemoteJobBroker)
        broker.profile = SimpleNamespace(max_wall_seconds=900, max_upload_bytes=10000)
        request, _ = broker._request(directory / "job.json")
        self.assertTrue(request["job_id"].startswith(self.loop()._job_prefix(1)))

    def test_committed_digest_matches_broker_and_ignores_worktree(self):
        from reverse_agent.platform_v1.remote_jobs import RemoteJobBroker
        job = "campaign-r1-job"
        directory = self.repo / ".nerelan-remote/outbox" / job
        directory.mkdir(parents=True)
        request = self.request(job)
        request["files"] = ["input.bin"]
        write_json(directory / "job.json", request)
        (directory / "input.bin").write_bytes(b"original\x00\xff")
        self.git("add", ".nerelan-remote")
        self.git("commit", "-m", "request")
        record = {"request_commit": self.git("rev-parse", "HEAD"), "imports": {}}
        broker = RemoteJobBroker.__new__(RemoteJobBroker)
        broker.profile = SimpleNamespace(max_wall_seconds=100, max_upload_bytes=10000)
        _, digest = broker._request(directory / "job.json")
        self.assertEqual(self.loop()._committed_digest(record, job), digest)
        for name in ("input.bin", "job.json"):
            original = (directory / name).read_bytes()
            (directory / name).write_bytes(original + b" ")
            self.assertEqual(self.loop()._committed_digest(record, job), digest)
            self.git("add", ".nerelan-remote")
            self.git("commit", "-m", "changed " + name)
            changed = {"request_commit": self.git("rev-parse", "HEAD"), "imports": {}}
            self.assertFalse(self.loop()._bound_receipt(changed, job, {"request_digest": digest}))

    def test_imported_evidence_checks_out_byte_exact_under_autocrlf(self):
        # Short test rerun 2026-10-21: task worktrees got CRLF copies of imported JSON
        # (45,301 -> 47,301 bytes), so the agents correctly rejected every result.
        self.git("config", "core.autocrlf", "true")
        job = "campaign-r1-eol"
        self.launch()
        self.complete([self.task("task", {f".nerelan-remote/outbox/{job}/job.json": "{}"})])
        for _ in range(3):
            self.tick()
        source = self.broker / job
        files = {"outputs/lf.json": b'{\n "a": 1\n}\n', "outputs/crlf.txt": b"x\r\ny\r\n", "stdout.log": b"ok\n"}
        for name, data in files.items():
            (source / name).parent.mkdir(parents=True, exist_ok=True)
            (source / name).write_bytes(data)
        write_json(source / "receipt.json", {"job_id": job, "state": "RESULT_COLLECTED",
                                             "request_digest": self.digest(job)})
        write_json(source / "manifest.json", {"files": [
            {"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in files.items()]})
        self.tick()
        self.assertEqual(self.round()["state"], "RESULTS_IMPORTED")
        self.assertEqual(self.git("show", "HEAD:results/.gitattributes"), "* -text")
        checkout = self.root / "fresh-task-worktree"
        self.git("worktree", "add", "--detach", str(checkout), "HEAD")
        for name, data in files.items():
            self.assertEqual((checkout / f"results/{job}" / name).read_bytes(), data, name)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_altered_results_attributes_pause_the_results_commit(self):
        job = "campaign-r1-attr"
        self.launch()
        (self.repo / "results").mkdir()
        (self.repo / "results/.gitattributes").write_text("* text=auto\n")
        self.git("add", "results/.gitattributes")
        self.git("commit", "-m", "agent changed attributes")
        self.complete([self.task("task", {f".nerelan-remote/outbox/{job}/job.json": "{}"})])
        for _ in range(3):
            self.tick()
        self.receipt(job)
        with self.assertRaisesRegex(RuntimeError, "would alter evidence bytes"):
            self.loop().tick()
        self.assertNotEqual(self.git("log", "-1", "--format=%s"), "round 1: results")

    def test_crlf_worktree_request_binds_to_its_normalized_commit(self):
        # Short test rerun 2026-10-21: Git for Windows (core.autocrlf=true) stores LF blobs,
        # while the broker hashed the agent's CRLF worktree files, so every receipt was STALE.
        from reverse_agent.platform_v1.remote_jobs import RemoteJobBroker
        self.git("config", "core.autocrlf", "true")
        job = "campaign-r1-crlf"
        directory = self.repo / ".nerelan-remote/outbox" / job
        directory.mkdir(parents=True)
        request = dict(self.request(job), files=["run.py"])
        (directory / "run.py").write_bytes(b"print('a')\r\nprint('b')\r\n")
        (directory / "job.json").write_bytes(json.dumps(request, indent=1).replace("\n", "\r\n").encode())
        broker = RemoteJobBroker.__new__(RemoteJobBroker)
        broker.profile = SimpleNamespace(max_wall_seconds=100, max_upload_bytes=10000)
        _, digest = broker._request(directory / "job.json")  # hashed from the CRLF worktree
        self.git("add", ".nerelan-remote")
        self.git("commit", "-m", "request")
        self.assertNotIn(b"\r", subprocess.run(["git", "-C", str(self.repo), "cat-file", "blob",
                                                f"HEAD:.nerelan-remote/outbox/{job}/run.py"],
                                               capture_output=True, check=True).stdout)
        record = {"request_commit": self.git("rev-parse", "HEAD"), "imports": {}}
        self.assertNotEqual(self.loop()._committed_digest(record, job), digest)
        self.assertTrue(self.loop()._bound_receipt(record, job, {"request_digest": digest}))
        self.assertFalse(self.loop()._bound_receipt(record, job, {"request_digest": "0" * 64}))
        self.assertEqual(record["imports"][job]["error"], "STALE_RECEIPT")

    def test_mixed_stale_and_pending_survives_restart(self):
        self.launch()
        stale, pending = "campaign-r1-stale", "campaign-r1-pending"
        self.complete([self.task("task", {f".nerelan-remote/outbox/{job}/job.json": "{}"
                                         for job in (stale, pending)})])
        write_json(self.broker / stale / "receipt.json", {"state": "RUNNING", "request_digest": "old"})
        write_json(self.broker / pending / "receipt.json", {"state": "RUNNING", "request_digest": self.digest(pending)})
        for _ in range(4):
            self.tick()
        record = self.round()
        boundary = record["request_commit"]
        self.assertEqual(record["state"], "WAITING_JOBS")
        self.assertEqual(record["imports"][stale]["error"], "STALE_RECEIPT")
        self.tick()
        self.assertEqual(self.round()["request_commit"], boundary)
        self.assertEqual(self.round()["state"], "WAITING_JOBS")
        self.receipt(pending)
        self.tick()
        self.assertTrue(self.round()["imports"][pending]["imported"])
        self.assertFalse((self.repo / "results" / stale).exists())

    def test_resumed_snapshot_requires_bound_receipt(self):
        self.launch()
        job = "campaign-r1-job"
        self.complete([self.task("task", {f".nerelan-remote/outbox/{job}/job.json": "{}"})])
        self.receipt(job)
        for _ in range(3):
            self.tick()
        loop = self.loop()
        save = loop._save
        def crash(record, path):
            save(record, path)
            if record.get("imports", {}).get(job, {}).get("files"):
                raise RuntimeError("frozen")
        with patch.object(loop, "_save", side_effect=crash):
            with self.assertRaisesRegex(RuntimeError, "frozen"):
                loop.tick()
        snapshot = loop.root / "rounds/1-imports" / job / "receipt.json"
        write_json(snapshot, {"state": "REJECTED", "request_digest": "old"})
        record = self.round()
        record["imports"][job]["files"]["receipt.json"] = hashlib.sha256(snapshot.read_bytes()).hexdigest()
        write_json(loop.root / "rounds/1.json", record)
        self.tick()
        self.assertEqual(self.round()["imports"][job]["error"], "STALE_RECEIPT")
        self.assertFalse((self.repo / "results" / job).exists())

    def test_malformed_committed_requests_fail_closed(self):
        job = "campaign-r1-job"
        directory = self.repo / ".nerelan-remote/outbox" / job
        directory.mkdir(parents=True)
        for raw in (b"{", b"[]", b'{}', b'{"files":["missing"]}'):
            (directory / "job.json").write_bytes(raw)
            self.git("add", ".nerelan-remote")
            self.git("commit", "-m", "malformed")
            record = {"request_commit": self.git("rev-parse", "HEAD"), "imports": {}}
            self.assertFalse(self.loop()._bound_receipt(record, job, {"request_digest": "old"}))
            self.assertEqual(record["imports"][job]["error"], "STALE_RECEIPT")

    def test_receipt_changes_before_import(self):
        self.launch()
        job = "campaign-r1-job"
        self.complete([self.task("task", {f".nerelan-remote/outbox/{job}/job.json": "{}"})])
        self.receipt(job)
        for _ in range(3):
            self.tick()
        loop = self.loop()
        original = loop._import
        def changed(*args):
            write_json(self.broker / job / "receipt.json", {"state": "REJECTED", "request_digest": "old"})
            return original(*args)
        with patch.object(loop, "_import", side_effect=changed):
            loop.tick()
        self.assertEqual(self.round()["imports"][job]["error"], "STALE_RECEIPT")
        self.assertFalse((self.repo / "results").exists())

    def test_repository_mismatch(self):
        self.config["repository"] = "other/repository"
        write_json(self.file, self.config)
        with self.assertRaisesRegex(Exception, "repository_workspace_mismatch"):
            self.loop()
        self.assertFalse((self.root / "state").exists())

    def test_launch_recovery_without_window(self):
        self.tick()
        self.tick()
        self.assertEqual(self.round()["state"], "PLANNING")
        # Simulate launch's durable database commit preceding its state-file write.
        self.goals.records["campaign-round-1"]["status"] = "RUNNING"
        self.goals.windows = []
        self.tick()
        self.assertEqual(self.round()["state"], "LAUNCHED")
        self.assertEqual(self.goals.launches, [])

    def test_window_disappears_after_planning(self):
        for _ in range(2):
            self.tick()
        self.goals.windows = []
        self.tick()
        self.assertEqual(self.state()["state"], "PAUSED_NO_WINDOW")
        self.assertEqual(self.goals.launches, [])
        self.assertEqual(self.planner.starts, ["campaign-round-1"])

    def test_rejected_receipt_is_imported(self):
        self.launch()
        self.complete([self.task("task", {".nerelan-remote/outbox/campaign-r1-reject/job.json": "{}"})])
        write_json(self.broker / "campaign-r1-reject/receipt.json", {"state": "REJECTED", "request_digest": self.digest("campaign-r1-reject")})
        for _ in range(4):
            self.tick()
        self.assertTrue(self.round()["imports"]["campaign-r1-reject"]["imported"])
        self.assertTrue((self.repo / "results/campaign-r1-reject/receipt.json").exists())

    def test_failed_execution_waits_for_collection(self):
        self.launch()
        self.complete([self.task("task", {".nerelan-remote/outbox/campaign-r1-failed/job.json": "{}"})])
        write_json(self.broker / "campaign-r1-failed/receipt.json", {"state": "FAILED", "request_digest": self.digest("campaign-r1-failed")})
        for _ in range(4):
            self.tick()
        self.assertEqual(self.round()["state"], "WAITING_JOBS")

    def test_transient_collection_error_then_success(self):
        self.launch()
        self.complete([self.task("task", {".nerelan-remote/outbox/campaign-r1-job/job.json": "{}"})])
        # The broker marks the receipt LOST/TIMED_OUT/FAILED before collecting;
        # the loop must not import early, and must retry once collected.
        write_json(self.broker / "campaign-r1-job/receipt.json", {"state": "TIMED_OUT", "request_digest": self.digest("campaign-r1-job")})
        for _ in range(4):
            self.tick()
        self.assertEqual(self.round()["state"], "WAITING_JOBS")
        self.assertNotIn("campaign-r1-job", self.round()["imports"])
        self.receipt("campaign-r1-job")
        self.tick()
        self.assertEqual(self.round()["state"], "RESULTS_IMPORTED")
        self.assertTrue(self.round()["imports"]["campaign-r1-job"]["imported"])

    def test_import_rechecks_manifest_exists(self):
        self.launch()
        self.complete([self.task("task", {".nerelan-remote/outbox/campaign-r1-job/job.json": "{}"})])
        self.receipt("campaign-r1-job")
        # Simulate the broker receipt claiming collection while no manifest exists.
        write_json(self.broker / "campaign-r1-job/receipt.json", {"state": "RESULT_COLLECTED", "request_digest": self.digest("campaign-r1-job")})
        (self.broker / "campaign-r1-job/manifest.json").unlink()
        for _ in range(4):
            self.tick()
        self.assertEqual(self.round()["state"], "RESULTS_IMPORTED")
        self.assertEqual(self.round()["imports"]["campaign-r1-job"]["error"], "collection manifest missing")

    def test_no_broker_records_and_continues(self):
        self.launch()
        self.complete([self.task("task", {".nerelan-remote/outbox/campaign-r1-job/job.json": "{}"})])
        self.broker = None
        for _ in range(4):
            self.tick()
        self.assertEqual(self.round()["state"], "RESULTS_IMPORTED")
        self.assertEqual(self.round()["imports"]["campaign-r1-job"]["error"], "NO_BROKER")
        self.tick()
        self.assertEqual(self.round()["state"], "DONE")

    def test_self_heal_crash_left_import_temporary(self):
        self.launch()
        self.complete([self.task("task", {".nerelan-remote/outbox/campaign-r1-job/job.json": "{}"})])
        self.receipt("campaign-r1-job")
        for _ in range(3):
            self.tick()
        from reverse_agent.platform_v1 import research_loop
        replace = research_loop.os.replace
        def crash(source, dest):
            if str(dest).endswith("value.txt"):
                raise OSError("crash leaving temporary")
            replace(source, dest)
        with patch.object(research_loop.os, "replace", side_effect=crash):
            self.tick()
        self.assertEqual(self.round()["state"], "RESULTS_IMPORTED")
        self.assertIn("error", self.round()["imports"]["campaign-r1-job"])
        leftover = self.repo / "results/campaign-r1-job/outputs/.value.txt.nerelan-import"
        self.assertTrue(leftover.exists())
        self.assertIn("results", self.git("status", "--porcelain"))
        # A fresh tick that re-enters a checkout must self-heal the loop's own leftover.
        loop = self.loop()
        loop._checkout({"branch": "main"})
        self.assertFalse(leftover.exists())
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_self_heal_leaves_unrelated_work_paused(self):
        self.launch()
        self.complete([self.task("task", {".nerelan-remote/outbox/campaign-r1-job/job.json": "{}"})])
        self.receipt("campaign-r1-job")
        for _ in range(6):
            self.tick()
        self.assertEqual(self.round()["state"], "DONE")
        (self.repo / "unrelated").write_text("not the loop's")
        loop = self.loop()
        with self.assertRaisesRegex(RuntimeError, "existing work"):
            loop._checkout({"branch": "main"})
        self.assertEqual((self.repo / "unrelated").read_text(), "not the loop's")

    def test_self_heal_preserves_modified_destination_and_pauses(self):
        job = self.crash_import_leftovers()
        dest = self.repo / f"results/{job}/receipt.json"
        dest.write_bytes(b"edited evidence")
        campaign = self.state()
        with self.assertRaisesRegex(RuntimeError, "import recovery paused"):
            self.loop()._checkout(campaign)
        self.assertEqual(dest.read_bytes(), b"edited evidence")
        state = self.state()
        self.assertEqual(state["state"], "PAUSED_FAILING")
        rel = dest.relative_to(self.repo).as_posix()
        self.assertIn(rel, state["history"][-1]["detail"])

    def test_self_heal_preserves_modified_temporary_and_pauses(self):
        job = self.crash_import_leftovers()
        temporary = self.repo / f"results/{job}/outputs/.value.txt.nerelan-import"
        untouched = self.repo / f"results/{job}/manifest.json"
        temporary.write_bytes(b"edited temporary")
        campaign = self.state()
        with self.assertRaisesRegex(RuntimeError, "import recovery paused"):
            self.loop()._checkout(campaign)
        rel = temporary.relative_to(self.repo).as_posix()
        self.assertEqual(temporary.read_bytes(), b"edited temporary")
        self.assertTrue(untouched.exists())
        self.assertIn(rel, self.state()["history"][-1]["detail"])

    def test_self_heal_preserves_modified_staged_destination(self):
        job = self.crash_import_leftovers()
        dest = self.repo / f"results/{job}/receipt.json"
        dest.write_bytes(b"staged evidence")
        rel = dest.relative_to(self.repo).as_posix()
        self.git("add", "--", rel)
        with self.assertRaisesRegex(RuntimeError, "import recovery paused"):
            self.loop()._checkout(self.state())
        self.assertEqual(dest.read_bytes(), b"staged evidence")
        self.assertIn(rel, self.git("diff", "--cached", "--name-only").splitlines())
        staged = subprocess.run(["git", "-C", str(self.repo), "show", ":" + rel],
                                capture_output=True, check=True)
        self.assertEqual(staged.stdout, b"staged evidence")

    def test_self_heal_lists_every_modified_path_and_pauses(self):
        job = self.crash_import_leftovers()
        destination = self.repo / f"results/{job}/receipt.json"
        temporary = self.repo / f"results/{job}/outputs/.value.txt.nerelan-import"
        destination.write_bytes(b"edited destination")
        temporary.write_bytes(b"edited temporary")
        with self.assertRaises(RuntimeError) as caught:
            self.loop()._checkout(self.state())
        for path in (destination, temporary):
            rel = path.relative_to(self.repo).as_posix()
            self.assertIn(rel, str(caught.exception))
            self.assertIn(rel, self.state()["history"][-1]["detail"])
        self.assertEqual(destination.read_bytes(), b"edited destination")
        self.assertEqual(temporary.read_bytes(), b"edited temporary")
        self.assertEqual(self.state()["state"], "PAUSED_FAILING")

    def test_self_heal_recovers_unchanged_destination_and_temporary(self):
        job = self.crash_import_leftovers()
        leftovers = [
            self.repo / f"results/{job}/receipt.json",
            self.repo / f"results/{job}/manifest.json",
            self.repo / f"results/{job}/outputs/.value.txt.nerelan-import",
        ]
        for path in leftovers:
            self.assertTrue(path.exists(), path)
        campaign = self.state()
        self.loop()._checkout(campaign)
        for path in leftovers:
            self.assertFalse(path.exists(), path)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.state()["state"], "RUNNING")

    def test_loop_commits_use_explicit_identity(self):
        self.task("task", {"RESEARCH_LOG.md": "round 1 evidence\n"})
        self.git("config", "--unset", "user.name")
        self.git("config", "--unset", "user.email")
        self.launch()
        self.complete([dict(task_id="task", status="READY_FOR_REVIEW",
                            publication={"commit_sha": self.git("rev-parse", "task")})])
        for _ in range(4):
            self.tick()
        author = self.git("log", "-1", "--format=%an <%ae>")
        self.assertEqual(author, "Nerelan research <research@nerelan.invalid>")

    def test_stop_records_still_running_goal(self):
        self.launch()
        self.assertEqual(self.round()["state"], "LAUNCHED")
        stop = self.root / "state/campaign/STOP"
        stop.touch()
        self.tick()
        self.assertEqual(self.state()["state"], "STOPPED")
        detail = self.round()["history"][-1]["detail"]
        self.assertIn("while goal still running", detail)
        self.assertEqual(self.goals.records["campaign-round-1"]["status"], "RUNNING")

    def test_lost_job_waits_until_deadline(self):
        self.launch()
        self.complete([self.task("task", {".nerelan-remote/outbox/campaign-r1-lost/job.json": "{}"})])
        write_json(self.broker / "campaign-r1-lost/receipt.json", {"state": "LOST", "request_digest": self.digest("campaign-r1-lost")})
        for _ in range(4):
            self.tick()
        self.assertEqual(self.round()["state"], "WAITING_JOBS")
        self.assertEqual(self.round()["job_states"], {"campaign-r1-lost": "LOST"})
        self.now += self.config["max_job_wait_hours"] * 3600
        self.tick()
        self.assertEqual(self.round()["state"], "RESULTS_IMPORTED")
        self.assertEqual(self.round()["imports"]["campaign-r1-lost"]["error"], "JOB_WAIT_EXPIRED")

    def test_deadline_preserves_collected_results(self):
        self.launch()
        self.complete([self.task("task", {
            ".nerelan-remote/outbox/campaign-r1-a/job.json": "{}",
            ".nerelan-remote/outbox/campaign-r1-b/job.json": "{}"})])
        write_json(self.broker / "campaign-r1-b/receipt.json", {"state": "RUNNING", "request_digest": self.digest("campaign-r1-b")})
        for _ in range(4):
            self.tick()
        record = self.round()
        self.assertEqual(record["state"], "WAITING_JOBS")
        self.assertEqual(record["job_states"], {"campaign-r1-a": "NO_RECEIPT", "campaign-r1-b": "RUNNING"})
        self.receipt("campaign-r1-a")
        self.now = record["waiting_since"] + self.config["max_job_wait_hours"] * 3600
        self.assertLess(self.now - self.state()["started_at"], self.config["max_hours"] * 3600)
        self.tick()
        record = self.round()
        self.assertEqual(record["state"], "RESULTS_IMPORTED")
        self.assertTrue(record["imports"]["campaign-r1-a"]["imported"])
        self.assertNotIn("error", record["imports"]["campaign-r1-a"])
        self.assertEqual((self.repo / "results/campaign-r1-a/outputs/value.txt").read_bytes(), b"measurement\n")
        self.assertEqual(record["imports"]["campaign-r1-b"]["error"], "JOB_WAIT_EXPIRED")
        self.assertFalse((self.repo / "results/campaign-r1-b").exists())
        committed = self.git("show", "--pretty=format:", "--name-only", "HEAD").split()
        self.assertIn("results/campaign-r1-a/outputs/value.txt", committed)
        self.assertEqual(self.git("status", "--porcelain"), "")
        for _ in range(2):
            self.tick()
        self.assertEqual(self.round()["state"], "DONE")
        self.assertEqual(self.state()["round"], 2)
        self.assertEqual(self.state()["state"], "RUNNING")

    def test_partial_integration_reports_each_task_without_changing_blocked_goal(self):
        self.launch()
        ready = dict(self.task("work", {"report.md": "result\n"}), plan_task_id="T001")
        failed = dict(task_id="check", plan_task_id="T002", status="FAILED")
        self.complete([failed, ready], status="BLOCKED")
        self.tick()
        self.assertEqual(self.round()["task_outcomes"], {"T001": "READY_FOR_REVIEW", "T002": "FAILED"})
        self.assertIn("T001=READY_FOR_REVIEW, T002=FAILED", self.round()["history"][-1]["detail"])
        for _ in range(5):
            self.tick()
        record = self.round()
        self.assertEqual(self.goals.records[record["goal_id"]]["status"], "BLOCKED")
        self.assertEqual(record["state"], "FAILED")
        self.assertEqual(self.state()["failed_rounds"], 1)
        self.assertTrue(record["integrations"]["work"]["integrated"])
        self.assertEqual(record["task_outcomes"], {"T001": "INTEGRATED", "T002": "FAILED"})
        details = {event["state"]: event["detail"] for event in record["history"]}
        for detail in (details["INTEGRATED"], details["FAILED"], self.state()["history"][-1]["detail"]):
            self.assertIn("T001=INTEGRATED, T002=FAILED", detail)

    def test_failed_goal_with_queued_dependents_finishes(self):
        self.launch()
        self.complete([{ "task_id": "failed", "status": "FAILED"},
                       {"task_id": "dependent", "status": "QUEUED"}], status="BLOCKED")
        for _ in range(5):
            self.tick()
        self.assertEqual(self.round()["state"], "FAILED")

    def test_round_launch_reads_timeline_without_rebuilding_quota_forecast(self):
        with patch.object(self.goals, "timeline_snapshot", wraps=self.goals.timeline_snapshot) as snapshot:
            self.launch()
        snapshot.assert_any_call("campaign-round-1")
        self.assertEqual(self.planner.starts, ["campaign-round-1"])
        self.assertEqual(self.goals.launches, ["campaign-round-1"])

    def test_uses_timeline_for_launched_round_instead_of_quota_forecast(self):
        self.launch()
        goal_id = "campaign-round-1"
        live = self.goals.timeline_snapshot(goal_id)
        response = {**live, "status": "RUNNING", "task_links": [
            {"plan_task_id": "T001", "task_id": "active-repair", "status": "QUEUED"},
            {"plan_task_id": "T002", "task_id": "rejected-review", "status": "FAILED"},
        ]}
        for repair_status in ("QUEUED", "READY_FOR_REVIEW"):
            with self.subTest(repair_status=repair_status):
                response["task_links"][0]["status"] = repair_status
                with patch.object(self.goals, "timeline_snapshot", return_value=response):
                    self.tick()
                self.assertEqual(self.round()["state"], "LAUNCHED")
                self.assertNotIn("tasks", self.round())

    def test_replaced_attempt_reopens_frozen_round_before_any_integration(self):
        self.launch()
        draft = self.task("task-before-repair", {"draft.md": "rejected first draft\n"})
        draft["plan_task_id"] = "T001"
        rejected = {"plan_task_id": "T002", "task_id": "rejected-review", "status": "FAILED"}
        self.complete([draft, rejected], status="BLOCKED")
        self.tick()
        frozen = self.round()
        self.assertEqual(frozen["state"], "GOAL_DONE")

        repair = {"plan_task_id": "T001", "task_id": "active-repair", "status": "QUEUED"}
        self.complete([repair, rejected], status="RUNNING")
        self.tick()
        result = self.round()
        self.assertEqual(result["state"], "LAUNCHED")
        self.assertEqual(result["superseded_task_snapshots"][0]["tasks"], frozen["tasks"])
        self.assertEqual(result["superseded_task_snapshots"][0]["task_outcomes"], frozen["task_outcomes"])
        self.assertNotIn("task_outcomes", result)
        self.assertEqual(result["integrations"], {})
        self.assertEqual(self.git("rev-parse", "main"), self.base)
        self.assertFalse((self.repo / "draft.md").exists())

        corrected = self.task("task-after-repair", {"report.md": "corrected draft\n"})
        corrected["plan_task_id"] = "T001"
        self.complete([corrected], status="COMPLETED")
        self.tick()
        self.tick()
        self.assertEqual(self.round()["state"], "INTEGRATED")
        self.assertIn(corrected["task_id"], self.round()["integrations"])
        self.assertFalse((self.repo / "draft.md").exists())
        self.assertEqual((self.repo / "report.md").read_text(), "corrected draft\n")

    def test_stop_during_stale_snapshot_read_does_not_integrate_the_old_draft(self):
        self.launch()
        draft = self.task("draft-before-stop", {"draft.md": "stale draft\n"})
        draft["plan_task_id"] = "T001"
        self.complete([draft, {"plan_task_id": "T002", "task_id": "review-failure", "status": "FAILED"}],
                      status="BLOCKED")
        self.tick()
        self.assertEqual(self.round()["state"], "GOAL_DONE")
        self.complete([{"plan_task_id": "T001", "task_id": "replacement", "status": "QUEUED"}],
                      status="RUNNING")
        read_snapshot = self.goals.timeline_snapshot

        def stop_during_snapshot(goal_id):
            (self.root / "state/campaign/STOP").write_text("stopped during snapshot\n")
            return read_snapshot(goal_id)

        with patch.object(self.goals, "timeline_snapshot", side_effect=stop_during_snapshot):
            self.tick()
        self.assertEqual(self.round()["state"], "GOAL_DONE")
        self.assertEqual(self.git("rev-parse", "main"), self.base)
        self.assertFalse((self.repo / "draft.md").exists())
        self.tick()
        self.assertEqual(self.state()["state"], "STOPPED")

    def launch_frozen(self):
        sources = {}

        def reserve(*, campaign_id, round_number, base_commit, can_reserve, **request):
            self.assertTrue(can_reserve())
            goal = self.goals.create({**request, "idempotency_key": f"{campaign_id}-round-{round_number}"})
            sources[goal.id] = {"campaign_id": campaign_id, "round_number": round_number,
                                "repository": request["repository"], "base_commit": base_commit}
            return goal

        self.goals.control_store.create_research_goal = reserve
        self.goals.control_store.research_goal_source = sources.get
        self.goals.research_source_base = lambda goal: sources[goal.id]["base_commit"]
        self.broker.mkdir(exist_ok=True)
        self.config["freeze_local_source"] = True
        write_json(self.file, self.config)
        self.launch()

    def test_replacement_after_empty_integration_reopens_frozen_round(self):
        self.launch_frozen()
        self.complete([{"plan_task_id": "T001", "task_id": "failed-first", "status": "FAILED"}], status="BLOCKED")
        for _ in range(3):
            self.tick()
        frozen = self.round()
        self.assertEqual(frozen["state"], "WAITING_JOBS")
        self.assertEqual(frozen["integrations"], {})
        self.assertEqual(frozen["request_commit"], self.base)

        recovered = self.task("replacement-after-empty-merge", {"report.md": "corrected report\n"})
        recovered["plan_task_id"] = "T001"
        self.complete([recovered])
        self.tick()
        result = self.round()
        self.assertEqual(result["state"], "LAUNCHED")
        self.assertEqual(result["superseded_task_snapshots"][0]["tasks"], frozen["tasks"])
        self.assertEqual(result["superseded_task_snapshots"][0]["phase"], "WAITING_JOBS")
        self.assertNotIn("request_commit", result)
        self.assertEqual(self.state()["round"], 1)
        self.assertEqual(self.git("rev-parse", "main"), self.base)

        for _ in range(5):
            self.tick()
        self.assertEqual(self.round()["state"], "DONE")
        self.assertIn(recovered["task_id"], self.round()["integrations"])
        self.assertEqual((self.repo / "report.md").read_text(), "corrected report\n")
        self.assertEqual(self.goals.launches, ["campaign-round-1"])

    def test_late_replacement_preserves_applied_integration(self):
        self.launch_frozen()
        published = self.task("first-work", {"report.md": "retained report\n"})
        published["plan_task_id"] = "T001"
        failure = {"plan_task_id": "T002", "task_id": "failed-other", "status": "FAILED"}
        self.complete([published, failure], status="BLOCKED")
        self.tick()
        self.tick()
        integrated = self.round()
        self.assertEqual(integrated["state"], "INTEGRATED")
        self.assertTrue(integrated["integrations"][published["task_id"]]["integrated"])

        retry = {"plan_task_id": "T002", "task_id": "retry-other", "status": "QUEUED"}
        self.complete([published, retry], status="RUNNING")
        self.tick()
        self.assertEqual(self.round()["state"], "WAITING_JOBS")
        self.assertEqual(self.round()["integrations"], integrated["integrations"])
        self.assertEqual(self.git("rev-parse", "main"), integrated["request_commit"])

    def test_late_replacement_preserves_unbound_broker_receipt(self):
        self.launch_frozen()
        self.complete([{"plan_task_id": "T001", "task_id": "failed-first", "status": "FAILED"}], status="BLOCKED")
        self.tick()
        self.tick()
        self.assertEqual(self.round()["state"], "INTEGRATED")
        job = "campaign-r1-orphan"
        self.receipt(job)
        self.complete([{"plan_task_id": "T001", "task_id": "late-retry", "status": "QUEUED"}], status="RUNNING")
        self.tick()
        self.assertEqual(self.round()["state"], "WAITING_JOBS")
        self.assertEqual(self.round()["orphaned_jobs"], [job])
        self.assertEqual(self.git("rev-parse", "main"), self.base)

    def test_late_replacement_waits_for_broker_custody_and_holds_it_through_reopen(self):
        from reverse_agent.platform_v1.remote_jobs import _BrokerLock

        self.launch_frozen()
        self.complete([{"plan_task_id": "T001", "task_id": "failed-first", "status": "FAILED"}], status="BLOCKED")
        for _ in range(3):
            self.tick()
        self.assertEqual(self.round()["state"], "WAITING_JOBS")
        self.complete([{"plan_task_id": "T001", "task_id": "late-retry", "status": "QUEUED"}], status="RUNNING")
        lock = self.broker / ".broker.lock"
        with _BrokerLock(lock):
            self.tick()
        self.assertEqual(self.round()["state"], "WAITING_JOBS")

        loop = self.loop()
        event = loop._event

        def verify_lock_at_write(record, phase, detail, path):
            self.assertEqual(phase, "LAUNCHED")
            with self.assertRaises(OSError):
                with _BrokerLock(lock):
                    self.fail("A competing broker acquired receipt custody during reopen")
            return event(record, phase, detail, path)

        with patch.object(loop, "_event", side_effect=verify_lock_at_write):
            loop.tick()
        self.assertEqual(self.round()["state"], "LAUNCHED")

    def test_late_replacement_preserves_source_that_moves_during_receipt_observation(self):
        self.launch_frozen()
        self.complete([{"plan_task_id": "T001", "task_id": "failed-first", "status": "FAILED"}], status="BLOCKED")
        self.tick()
        self.tick()
        old = self.round()
        self.assertEqual(old["state"], "INTEGRATED")
        self.complete([{"plan_task_id": "T001", "task_id": "late-retry", "status": "QUEUED"}], status="RUNNING")
        loop = self.loop()
        lookup = loop._orphaned_jobs

        def move_source_while_observing_receipts(number, round_record):
            if self.git("rev-parse", "HEAD") == self.base:
                (self.repo / "owner.md").write_text("independent owner change\n")
                self.git("add", "--", "owner.md")
                self.git("commit", "-m", "owner updated canonical source")
            return lookup(number, round_record)

        with patch.object(loop, "_orphaned_jobs", side_effect=move_source_while_observing_receipts):
            loop.tick()
        self.assertEqual(self.round()["state"], "WAITING_JOBS")
        self.assertEqual(self.round()["tasks"], old["tasks"])
        self.assertNotIn("superseded_task_snapshots", self.round())
        self.assertNotEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertTrue((self.repo / "owner.md").exists())

    def test_legacy_frozen_repair_still_needs_re_review_after_restart(self):
        self.launch()
        repair = self.task("repair-awaiting-review", {"draft.md": "waiting for review\n"})
        repair["plan_task_id"] = "T001"
        rejected = {"plan_task_id": "T002", "task_id": "rejected-review", "status": "FAILED"}
        self.complete([repair, rejected], status="BLOCKED")
        self.tick()
        legacy = self.round()
        self.assertEqual(legacy["state"], "GOAL_DONE")
        del legacy["goal_status_at_snapshot"]
        write_json(self.root / "state/campaign/rounds/1.json", legacy)

        self.complete([repair, rejected], status="RUNNING")
        self.tick()
        result = self.round()
        self.assertEqual(result["state"], "LAUNCHED")
        self.assertEqual(result["superseded_task_snapshots"][0]["tasks"], legacy["tasks"])
        self.assertEqual(self.git("rev-parse", "main"), self.base)
        self.assertFalse((self.repo / "draft.md").exists())

    def test_terminal_failed_round_settles_its_never_started_queued_steps(self):
        store = self.store_backed_goals()
        job = "campaign-r1-experiment"
        ready = self.store_task(store, "ready", "READY_FOR_REVIEW")
        failed = self.store_task(store, "failed", classification="executor_failed",
                                 detail="the experiment crashed")
        held = self.store_task(store, "held", classification="blocked",
                               detail="waiting for a dependency")
        claimed = self.store_task(store, "claimed")
        store._conn.execute(
            "INSERT INTO platform_coordinator_claims "
            "VALUES (?, 'window', 'host', 1, 0, 'ACTIVE', '', '')", (claimed.id,))
        queued = [self.store_task(store, f"queued-{index}") for index in range(2)]
        stale = self.store_task(store, "stale")
        started = self.store_task(store, "started")
        vanished = self.store_task(store, "vanished")
        unrelated = self.store_task(store, "unrelated")
        self.goals.records["other-goal"] = {"id": "other-goal", "status": "RUNNING",
                                            "revision": 1, "idempotency_key": "other-goal",
                                            "repository": "owner/research",
                                            "task_links": [{"task_id": unrelated.id,
                                                            "goal_revision": 1}]}
        self.launch()
        ready_link = self.task(ready.id, {"RESEARCH_LOG.md": "Round 1: hypothesis, run, result\n",
                                          f".nerelan-remote/outbox/{job}/job.json": "{}"})
        self.complete([
            {"task_id": ready.id, "goal_revision": 1,
             "publication": ready_link["publication"]},
            {"task_id": failed.id, "goal_revision": 1},
            {"task_id": held.id, "goal_revision": 1},
            {"task_id": claimed.id, "goal_revision": 1},
            {"task_id": queued[0].id, "goal_revision": 1},
            {"task_id": queued[1].id, "goal_revision": 1},
            {"task_id": stale.id, "goal_revision": 0},
            {"task_id": started.id, "goal_revision": 1},
            {"task_id": vanished.id, "goal_revision": 1},
            {"task_id": unrelated.id, "goal_revision": 1},
        ], status="BLOCKED")
        self.receipt(job)
        self.tick()
        self.assertEqual(self.round()["state"], "GOAL_DONE")
        # The round owns exactly the steps it froze: a step that starts later is
        # unfinished, and a step the Goal gains later is not this round's.
        store.transition_to(started.id, "PREPARING_WORKSPACE")
        store.transition_to(started.id, "RUNNING")
        # The TaskStore can no longer answer for this step: the round keeps it.
        store._conn.execute("DELETE FROM tasks WHERE id = ?", (vanished.id,))
        later = self.store_task(store, "later")
        self.goals.records["campaign-round-1"]["task_links"].append(
            {"task_id": later.id, "goal_revision": 1})
        # Another Goal owns this step now: the round keeps it.
        self.goals.records["campaign-round-1"]["task_links"] = [
            link for link in self.goals.records["campaign-round-1"]["task_links"]
            if link["task_id"] != unrelated.id]
        for _ in range(8):
            self.tick()
        self.assertEqual(self.round()["state"], "FAILED")
        # The never-started steps of this round are settled, queue-only.
        for task in queued:
            self.assertEqual(store.get_task(task.id).status, "CANCELLED")
            self.assertIn("QUEUE_CANCELLED", [event.type for event in store.get_events(task.id)])
        # A held step, a step that started, a claimed step, a step of another
        # Goal revision, a later step and another Goal's step are all kept.
        self.assertEqual(store.get_task(held.id).status, "BLOCKED")
        self.assertEqual(store.get_task(started.id).status, "RUNNING")
        self.assertEqual(store.get_task(claimed.id).status, "QUEUED")
        self.assertEqual(store.get_task(stale.id).status, "QUEUED")
        self.assertEqual(store.get_task(later.id).status, "QUEUED")
        self.assertEqual(store.get_task(unrelated.id).status, "QUEUED")
        self.assertEqual(self.goals.timeline_snapshot("other-goal")["task_links"][0]["status"], "QUEUED")
        # The failed attempt keeps its own evidence.
        self.assertEqual(store.get_task(failed.id).status, "FAILED")
        self.assertEqual(store.get_task(failed.id).failure_classification, "executor_failed")
        self.assertEqual(store.get_task(failed.id).failure_detail, "the experiment crashed")
        self.assertNotIn("QUEUE_CANCELLED", [event.type for event in store.get_events(failed.id)])
        settlement = self.round()["queue_settlement"]
        self.assertEqual(settlement["campaign_id"], "campaign")
        self.assertEqual(settlement["round"], 1)
        self.assertEqual(settlement["goal_id"], "campaign-round-1")
        self.assertEqual(settlement["goal_revision"], 1)
        self.assertEqual(sorted(settlement["cancelled"]), sorted(task.id for task in queued))
        self.assertEqual(settlement["cancelled"][queued[0].id]["round"], 1)
        self.assertEqual(settlement["cancelled"][queued[0].id]["reason"], "QUEUED_UNCLAIMED")
        self.assertEqual(settlement["preserved"][held.id]["reason"], "not_queued:BLOCKED")
        self.assertEqual(settlement["preserved"][started.id]["reason"], "not_queued:RUNNING")
        self.assertEqual(settlement["preserved"][claimed.id]["reason"], "EXECUTION_HISTORY_PRESENT")
        self.assertEqual(settlement["preserved"][stale.id]["reason"], "other_goal_revision:0")
        self.assertEqual(settlement["preserved"][vanished.id]["reason"], "task_not_found")
        self.assertEqual(settlement["preserved"][unrelated.id]["reason"], "other_goal:other-goal")
        self.assertNotIn(later.id, settlement["cancelled"])
        self.assertNotIn(later.id, settlement["preserved"])
        # The round keeps its original task and job evidence.
        recorded = {task["task_id"]: task for task in self.round()["tasks"]}
        self.assertEqual(recorded[failed.id]["status"], "FAILED")
        self.assertEqual(recorded[queued[0].id]["status"], "QUEUED")
        self.assertEqual(recorded[ready.id]["status"], "READY_FOR_REVIEW")
        self.assertEqual(recorded[queued[0].id]["round"], 1)
        self.assertEqual(self.round()["jobs"], [job])
        self.assertIn(job, self.round()["imports"])
        self.assertTrue((self.repo / f"results/{job}/outputs/value.txt").exists())

    def test_planner_and_earlier_worker_share_a_cross_connection_dispatch_boundary(self):
        from reverse_agent.platform_v1.autonomy import AutonomyService
        from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
        from reverse_agent.platform_v1.control_store import PlatformControlStore
        from reverse_agent.platform_v1.run_store import TaskStore

        store = self.store_backed_goals()
        control = PlatformControlStore(store)
        worker_store = TaskStore(store.db_path)
        self.addCleanup(worker_store._conn.close)
        worker = PlatformControlStore(worker_store)
        older = control.create_goal(
            title="campaign round 1", idempotency_key="campaign-round-1",
            repository="owner/research", objective="Preserved local evidence",
            executor_kind="codex", binding_ref="binding", orchestration_mode="agent_team",
        )
        with control.research_planning_dispatch_lock(older.id) as old_scope_ref:
            self.assertTrue(old_scope_ref)
            older_attempt = control.record_planning_usage(
                older.id, goal_revision=older.revision, executor_kind="codex",
                binding_ref="binding", status="RUNNING", usage_status="unknown", dispatch_lock_ref=old_scope_ref,
            )
            newer = control.create_research_goal(
                campaign_id="campaign", round_number=2, base_commit=self.base,
                repository="owner/research", objective="Preserved local evidence",
                executor_kind="codex", binding_ref="binding",
            )
            with control.research_planning_dispatch_lock(newer.id) as new_scope_ref:
                with self.assertRaisesRegex(TaskStoreError, "research_campaign_dispatch_busy"):
                    control.record_planning_usage(
                        newer.id, goal_revision=newer.revision, executor_kind="codex",
                        binding_ref="binding", status="RUNNING", usage_status="unknown",
                        dispatch_lock_ref=new_scope_ref,
                    )
        old_attempt, = control.list_goal_planning_usage(older.id)
        self.assertEqual((old_attempt["id"], old_attempt["status"]), (older_attempt, "RUNNING"))
        with self.assertRaisesRegex(TaskStoreError, "research_dispatch_scope_changed"):
            control.record_planning_usage(
                newer.id, goal_revision=newer.revision, executor_kind="codex",
                binding_ref="binding", status="RUNNING", usage_status="unknown",
            )
        later_goal = control.create_research_goal(
            campaign_id="campaign", round_number=(1 << 63) - 1, base_commit=self.base,
            repository="owner/research", objective="A distinct later plan",
            executor_kind="codex", binding_ref="binding",
        )
        unrelated = control.create_research_goal(
            campaign_id="other-campaign", round_number=1, base_commit=self.base,
            repository="owner/research", objective="Separate research evidence",
            executor_kind="codex", binding_ref="binding",
        )
        late = self.store_task(store, "late previous-round retry")
        other_task = self.store_task(store, "separate campaign worker")
        for goal, task in ((older, late), (unrelated, other_task)):
            store._conn.execute(
                "INSERT INTO platform_goal_task_links VALUES (?, 1, 'T001', ?, '[]', 0)",
                (goal.id, task.id),
            )
        now = datetime.now(timezone.utc)
        window = AutonomyService(control_store=control, capabilities=CapabilityRegistry()).activate({
            "policy_id": "research", "policy_revision": 1, "owner_identity": "fixture",
            "starts_at": (now - timedelta(seconds=5)).isoformat(),
            "expires_at": (now + timedelta(hours=1)).isoformat(), "repositories": ["owner/research"],
            "capabilities": ["execute_task", "validate_task"], "max_concurrent_tasks": 2,
            "max_tasks": 10, "max_retries": 2, "confirmation": "ACTIVATE",
        })
        claim = dict(window_id=window.id, task_id=late.id, owner="worker", lease_ms=60_000)
        planner = dict(
            goal_revision=newer.revision, executor_kind="codex", binding_ref="binding",
            status="RUNNING", usage_status="unknown",
        )

        # The loop's earlier read is clear, but a second connection wins before
        # the real planner would persist its dispatch receipt.
        self.assertIsNone(control.prior_research_work(
            campaign_id="campaign", repository="owner/research", before_round=2,
        ))
        epoch, _ = worker.claim_task(**claim)
        with self.assertRaisesRegex(TaskStoreError, "research_campaign_dispatch_busy"):
            control.create_research_goal(
                campaign_id="campaign", round_number=4, base_commit=self.base,
                repository="owner/research", objective="Should wait for the earlier claim",
                executor_kind="codex", binding_ref="binding", can_reserve=lambda: True,
            )
        self.assertFalse(store._conn.execute(
            "SELECT 1 FROM platform_goals WHERE idempotency_key = 'campaign-round-4'",
        ).fetchone())
        with self.assertRaisesRegex(TaskStoreError, "research_campaign_dispatch_busy"):
            control.record_planning_usage(newer.id, **planner)
        self.assertEqual(control.list_goal_planning_usage(newer.id), ())
        worker.abandon_task_claim(window_id=window.id, task_id=late.id,
                                 owner="worker", epoch=epoch, reason="fixture released")

        # Now the planner wins. The other connection must not claim the old
        # retry while that durable planning attempt remains live.
        with control.research_planning_dispatch_lock(newer.id) as lock_ref:
            attempt = control.record_planning_usage(newer.id, **planner, dispatch_lock_ref=lock_ref)
            with self.assertRaisesRegex(TaskStoreError, "research_campaign_dispatch_busy"):
                worker.claim_task(**claim)
            with self.assertRaisesRegex(TaskStoreError, "research_campaign_dispatch_busy"):
                worker_store._acquire_durable_lease(
                    task_id=late.id, execution_id=late.execution_id, lease_owner="direct-worker",
                )
            self.assertEqual(worker_store.get_task(late.id).status, "QUEUED")
            self.assertEqual(worker.claim_task(**{**claim, "task_id": other_task.id})[0], 1)

        # Simulate loss of the local planner before usage settlement. The OS
        # releases its writer authority without inventing a provider receipt.
        next_epoch, _ = worker.claim_task(**claim)
        self.assertGreater(next_epoch, epoch)
        receipt, = worker.list_goal_planning_usage(newer.id)
        self.assertEqual((receipt["id"], receipt["status"], receipt["usage_status"]), (attempt, "RUNNING", "unknown"))
        worker.abandon_task_claim(window_id=window.id, task_id=late.id,
                                 owner="worker", epoch=next_epoch, reason="fixture released")
        with control.research_planning_dispatch_lock(newer.id) as lock_ref:
            with self.assertRaisesRegex(TaskStoreError, "research_planning_outcome_unconfirmed"):
                control.record_planning_usage(newer.id, **planner, dispatch_lock_ref=lock_ref)

        child_code = """
import os
import sys
from reverse_agent.platform_v1.control_store import PlatformControlStore
from reverse_agent.platform_v1.run_store import TaskStore
control = PlatformControlStore(TaskStore(sys.argv[1]))
with control.research_planning_dispatch_lock(sys.argv[2]) as lock_ref:
    control.record_planning_usage(sys.argv[2], goal_revision=1, executor_kind="codex",
                                  binding_ref="binding", status="RUNNING", usage_status="unknown",
                                  dispatch_lock_ref=lock_ref)
    os._exit(17)
"""
        owner = subprocess.run(
            [sys.executable, "-c", child_code, store.db_path, later_goal.id],
            cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(owner.returncode, 17, owner.stderr)
        self.assertGreater(worker.claim_task(**claim)[0], next_epoch)
        receipt, = worker.list_goal_planning_usage(later_goal.id)
        self.assertEqual((receipt["status"], receipt["usage_status"]), ("RUNNING", "unknown"))

    def test_stop_after_planning_reservation_prevents_runner(self):
        from reverse_agent.platform_v1.agent_planner import AgentPlanner
        from reverse_agent.platform_v1.control_store import PlatformControlStore
        from reverse_agent.platform_v1.goal_service import GoalService

        store = self.store_backed_goals()
        control = PlatformControlStore(store)
        goals = GoalService(store=store, control_store=control)
        goal = control.create_research_goal(
            campaign_id="campaign", round_number=2, base_commit=self.base,
            repository="owner/research", objective="Read already archived results",
            executor_kind="codex", binding_ref="binding",
        )
        stopped = False

        def binding_model(_):
            nonlocal stopped
            stopped = True
            return "fixture"

        runner = unittest.mock.Mock(side_effect=AssertionError("model dispatched after STOP"))
        planner = AgentPlanner(
            goal_service=goals, roster_resolver=lambda _: ("codex", "binding"),
            binding_model=binding_model, repo_dir_for=lambda _: str(self.repo), runner=runner,
        )
        with patch.dict(os.environ, {"REVERSE_AGENT_REPO_DIR": str(self.repo)}):
            result = planner.start(
                goal.id, expected_revision=goal.revision, background=False, can_dispatch=lambda: not stopped,
            )
        self.assertEqual(result["error"], "research_campaign_dispatch_closed")
        runner.assert_not_called()
        receipts = control.list_goal_planning_usage(goal.id)
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["status"], "FAILED")
        self.assertEqual(control.get_goal(goal.id).status, "DRAFT")

    def test_legacy_only_campaign_has_dispatch_scope_without_local_only_authority(self):
        from reverse_agent.platform_v1.control_store import PlatformControlStore

        store = self.store_backed_goals()
        control = PlatformControlStore(store)
        initial = control.create_research_goal(
            campaign_id="legacy-campaign", round_number=1, base_commit=None,
            repository="owner/research", objective="Existing local evidence",
            executor_kind="codex", binding_ref="binding",
        )
        self.assertIsNone(control.research_goal_source(initial.id))
        control.require_github_goal(initial.id)
        initial = control.amend_goal(
            initial.id, expected_revision=initial.revision, objective=initial.objective,
            orchestration_mode="single",
        )
        self.assertEqual(control._research_dispatch_scope(initial.id), ("legacy-campaign", "owner/research", 1))
        control.bind_legacy_research_dispatch(initial.id, "legacy-campaign", "owner/research", 1)
        with self.assertRaisesRegex(TaskStoreError, "research_goal_source_conflict"):
            control.amend_goal(initial.id, expected_revision=initial.revision, objective=initial.objective,
                               repository="owner/other")
        for alias in (True, 1.0):
            with self.assertRaisesRegex(TaskStoreError, "research_goal_source_conflict"):
                control.bind_legacy_research_dispatch(initial.id, "legacy-campaign", "owner/research", alias)
        for mode, title, number in (
            ("single", "legacy-campaign round 99", 99),
            ("agent_team", "Ordinary project iteration", 98),
        ):
            ordinary = control.create_goal(
                title=title, idempotency_key=f"legacy-campaign-round-{number}",
                repository="owner/research", objective="Ordinary work in the same repository",
                executor_kind="codex", binding_ref="binding", orchestration_mode=mode,
            )
            ordinary_task = self.store_task(store, title)
            store._conn.execute(
                "INSERT INTO platform_goal_task_links VALUES (?, 1, 'T001', ?, '[]', 0)",
                (ordinary.id, ordinary_task.id),
            )
            store.transition_to(ordinary_task.id, "PREPARING_WORKSPACE")
            self.assertIsNone(control._research_dispatch_scope(ordinary.id))
        with control.research_planning_dispatch_lock(initial.id) as lock_ref:
            attempt = control.record_planning_usage(
                initial.id, goal_revision=initial.revision, executor_kind="codex", binding_ref="binding",
                status="RUNNING", usage_status="unknown", dispatch_lock_ref=lock_ref,
            )
            control.settle_planning_usage(attempt, executor_kind="codex", status="FAILED", usage_status="unknown")

        late = self.store_task(store, "queued later attempt")
        store._conn.execute(
            "INSERT INTO platform_goal_task_links VALUES (?, ?, 'T001', ?, '[]', 0)",
            (initial.id, initial.revision, late.id),
        )
        store.transition_to(late.id, "PREPARING_WORKSPACE")
        newer = control.create_research_goal(
            campaign_id="legacy-campaign", round_number=2, base_commit=None,
            repository="owner/research", objective="A separate later plan",
            executor_kind="codex", binding_ref="binding",
        )
        with control.research_planning_dispatch_lock(newer.id) as lock_ref:
            with self.assertRaisesRegex(TaskStoreError, "research_campaign_dispatch_busy"):
                control.record_planning_usage(
                    newer.id, goal_revision=1, executor_kind="codex", binding_ref="binding",
                    status="RUNNING", usage_status="unknown", dispatch_lock_ref=lock_ref,
                )
        self.assertEqual(control.list_goal_planning_usage(newer.id), ())

    def test_normal_legacy_round_creation_registers_dispatch_scope(self):
        from reverse_agent.platform_v1.control_store import PlatformControlStore
        from reverse_agent.platform_v1.goal_service import GoalService

        store = self.store_backed_goals()
        control = PlatformControlStore(store)
        self.goals = GoalService(store=store, control_store=control)
        window = SimpleNamespace(id="window", status="ACTIVE", repositories=("owner/research",))
        with patch.object(control, "active_window", return_value=window):
            self.tick()
        record = self.round()
        self.assertEqual(record["state"], "PLANNING")
        self.assertIsNone(control.research_goal_source(record["goal_id"]))
        self.assertEqual(control._research_dispatch_scope(record["goal_id"]), ("campaign", "owner/research", 1))
        self.assertFalse(control.list_goal_planning_usage(record["goal_id"]))

        historic = control.create_goal(
            title="historic-campaign round 1", idempotency_key="historic-campaign-round-1",
            repository="owner/research", objective="An older unchanged research round",
            executor_kind="codex", binding_ref="fixture", orchestration_mode="single",
        )
        self.assertIsNone(control._research_dispatch_scope(historic.id))
        control.bind_legacy_research_dispatch(historic.id, "historic-campaign", "owner/research", 1)
        self.assertEqual(control._research_dispatch_scope(historic.id), ("historic-campaign", "owner/research", 1))
        self.assertIsNone(control.research_goal_source(historic.id))

    def test_stop_during_goal_write_rolls_back_legacy_scope(self):
        from reverse_agent.platform_v1.control_store import PlatformControlStore

        store = self.store_backed_goals()
        control = PlatformControlStore(store)
        permitted = iter((True, False))
        with self.assertRaisesRegex(TaskStoreError, "research_campaign_dispatch_closed"):
            control.create_research_goal(
                campaign_id="campaign", round_number=1, base_commit=None,
                repository="owner/research", objective="Read archived evidence",
                executor_kind="codex", binding_ref="binding", can_reserve=lambda: next(permitted),
            )
        self.assertFalse(control.list_goals())
        self.assertFalse(store._conn.execute("SELECT 1 FROM platform_research_goal_dispatch_scopes").fetchone())

    def test_stop_during_legacy_launch_rolls_back_created_tasks(self):
        from reverse_agent.platform_v1.autonomy import AutonomyService
        from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
        from reverse_agent.platform_v1.control_store import PlatformControlStore
        from reverse_agent.platform_v1.goal_service import GoalService

        store = self.store_backed_goals()
        control = PlatformControlStore(store)
        goals = GoalService(store=store, control_store=control,
                            roster_resolver=lambda _: ("opencode", "fixture-binding"))
        goal = control.create_research_goal(
            campaign_id="campaign", round_number=1, base_commit=None,
            repository="owner/research", objective="Read archived evidence",
            executor_kind="opencode", binding_ref="fixture-binding",
        )
        goals.plan(goal.id, expected_revision=1, tasks=[
            {"id": "T001", "title": "Describe evidence", "instruction": "Summarize stored data"},
        ])
        goals.approve(goal.id, expected_revision=1)
        now = datetime.now(timezone.utc)
        window = AutonomyService(control_store=control, capabilities=CapabilityRegistry()).activate({
            "policy_id": "research", "policy_revision": 1, "owner_identity": "fixture",
            "starts_at": (now - timedelta(seconds=5)).isoformat(),
            "expires_at": (now + timedelta(hours=1)).isoformat(), "repositories": ["owner/research"],
            "capabilities": ["execute_task", "validate_task"], "max_concurrent_tasks": 1,
            "max_tasks": 2, "max_retries": 0, "confirmation": "ACTIVATE",
        })
        permitted = iter((True, False))
        with patch.dict(os.environ, {"REVERSE_AGENT_REPO_DIR": str(self.repo)}), \
                self.assertRaisesRegex(TaskStoreError, "research_campaign_dispatch_closed"):
            goals.launch(goal.id, expected_revision=1, window_id=window.id, can_launch=lambda: next(permitted))
        self.assertEqual(control.get_goal(goal.id).status, "APPROVED")
        self.assertFalse(control.list_goal_tasks(goal.id))
        self.assertFalse(store._conn.execute("SELECT 1 FROM tasks").fetchone())

    def test_late_retry_of_terminal_round_holds_reservation_and_planning(self):
        from reverse_agent.platform_v1.control_store import PlatformControlStore

        store = self.store_backed_goals()
        control = PlatformControlStore(store)
        self.goals.control_store.prior_research_work = control.prior_research_work
        state_path = self.root / "state/campaign/state.json"
        old_path = self.root / "state/campaign/rounds/1.json"
        goal = control.create_goal(
            title="campaign round 1", objective="Verify saved evidence", repository="owner/research",
            idempotency_key="campaign-round-1", executor_kind="codex", binding_ref="binding", orchestration_mode="agent_team",
        )
        old = self.store_task(store, "saved failed task", status="FAILED", classification="executor_failed")
        retry = self.store_task(store, "late retry")
        store.transition_to(retry.id, "PREPARING_WORKSPACE")
        store.transition_to(retry.id, "RUNNING")
        store._conn.execute(
            "INSERT INTO platform_goal_task_links VALUES (?, 1, 'step', ?, '[]', 0)", (goal.id, retry.id),
        )
        write_json(state_path, {
            "campaign_id": "campaign", "repository": "owner/research", "state": "RUNNING",
            "started_at": self.now, "round": 3, "failed_rounds": 1, "branch": "main", "history": [],
        })
        write_json(old_path, {
            "campaign_id": "campaign", "number": 1, "state": "FAILED", "goal_failed": True,
            "goal_id": goal.id, "goal_revision": 1, "history": [], "integrations": {},
            "tasks": [{"task_id": old.id, "plan_task_id": "step", "status": "FAILED", "goal_revision": 1}],
        })
        original_round = old_path.read_bytes()

        # Similar campaign keys in this repository and exact keys in other projects do not hold us.
        for repository, key in (("owner/research", "campaign-round-other-round-2"),
                                ("owner/elsewhere", "campaign-round-2")):
            unrelated = control.create_goal(
                title="Unrelated", objective="Verify unrelated evidence", repository=repository,
                idempotency_key=key, executor_kind="codex", binding_ref="binding", orchestration_mode="agent_team",
            )
            unrelated_task = store.create_task(title="unrelated task", repository=repository)
            store.transition_to(unrelated_task.id, "PREPARING_WORKSPACE")
            store.transition_to(unrelated_task.id, "RUNNING")
            store._conn.execute(
                "INSERT INTO platform_goal_task_links VALUES (?, 1, 'step', ?, '[]', 0)",
                (unrelated.id, unrelated_task.id),
            )

        self.tick()
        self.assertFalse((old_path.parent / "3.json").exists())
        hold = self.state()["prior_round_hold"]
        self.assertEqual((hold["round_number"], hold["goal_id"], hold["task_id"], hold["task_status"]),
                         (1, goal.id, retry.id, "RUNNING"))
        saved = state_path.read_bytes()
        self.tick()
        self.assertEqual(state_path.read_bytes(), saved)
        self.assertEqual(self.planner.starts, [])
        self.assertEqual(store.get_task(retry.id).status, "RUNNING")

        # A currently leased claim keeps the hold even after the task exits.
        store.transition_to(retry.id, "FAILED")
        store._conn.execute(
            "INSERT INTO platform_coordinator_claims VALUES (?, 'w', 'owner', 1, 4000000000000,"
            " 'ACTIVE', 'now', 'now')", (retry.id,),
        )
        self.tick()
        self.assertTrue(self.state()["prior_round_hold"]["active_claim"])
        self.assertFalse((old_path.parent / "3.json").exists())
        store._conn.execute(
            "UPDATE platform_coordinator_claims SET expires_at_ms = 0 WHERE task_id = ?", (retry.id,),
        )
        self.tick()
        self.assertNotIn("prior_round_hold", self.state())
        self.assertEqual(self.round(3)["state"], "PLANNING")
        self.assertEqual(self.planner.starts, [])

        # An earlier attempt starts during the next round's planner status read.
        replacement = self.store_task(store, "replacement")
        successor = self.store_task(store, "queued successor")
        store._conn.execute("UPDATE platform_goal_task_links SET task_id = ? WHERE goal_id = ?",
                            (successor.id, goal.id))
        store._conn.execute(
            "INSERT INTO platform_task_escalations VALUES (?, 1, 'step', 1, ?, ?, "
            "'executor', 'executor', 'retry', 'now')", (goal.id, replacement.id, successor.id),
        )

        def status_with_late_start(_):
            store.transition_to(replacement.id, "PREPARING_WORKSPACE")
            store.transition_to(replacement.id, "RUNNING")
            return {"status": "NONE"}

        with patch.object(self.planner, "status", status_with_late_start):
            self.tick()
        self.assertEqual(self.planner.starts, [])
        self.assertEqual(self.state()["prior_round_hold"]["task_id"], replacement.id)
        self.assertEqual(self.round(3)["state"], "PLANNING")
        store.transition_to(replacement.id, "FAILED")
        self.tick()
        self.assertEqual(self.planner.starts, ["campaign-round-3"])
        self.assertNotIn("prior_round_hold", self.state())
        self.assertEqual(old_path.read_bytes(), original_round)
        self.assertEqual(store.get_task(old.id).failure_classification, "executor_failed")

    def test_restart_after_terminal_failed_round_settles_the_queue(self):
        store = self.store_backed_goals()
        queued = self.store_task(store, "queued")
        self.launch()
        self.complete([{"task_id": queued.id, "goal_revision": 1}], status="BLOCKED")
        self.tick()
        self.assertEqual(self.round()["state"], "GOAL_DONE")
        # The host recorded the terminal failure before it could settle the queue.
        record = self.round()
        record["state"] = "FAILED"
        record["goal_failed"] = True
        write_json(self.root / "state/campaign/rounds/1.json", record)
        self.tick()
        self.assertEqual(self.round()["state"], "FAILED")
        self.assertEqual(store.get_task(queued.id).status, "CANCELLED")
        settlement = self.round()["queue_settlement"]
        self.assertEqual(list(settlement["cancelled"]), [queued.id])
        self.assertEqual(settlement["cancelled"][queued.id]["reason"], "QUEUED_UNCLAIMED")
        # Settling again changes nothing.
        self.tick()
        self.assertEqual(store.get_task(queued.id).status, "CANCELLED")
        self.assertEqual(list(self.round()["queue_settlement"]["cancelled"]), [queued.id])
        self.assertEqual([event.type for event in store.get_events(queued.id)].count("QUEUE_CANCELLED"), 1)
        self.assertEqual(self.state()["round"], 2)

    def test_failed_round_recovery_checks_timeline_ownership_without_a_goal_getter(self):
        store = self.store_backed_goals()
        queued = self.store_task(store, "queued")
        self.launch()
        self.complete([{"task_id": queued.id, "goal_revision": 1}], status="BLOCKED")
        self.tick()
        failed = {**self.round(), "state": "FAILED", "goal_failed": True}
        write_json(self.root / "state/campaign/rounds/1.json", failed)

        # Without the direct control-store read, settlement still needs the exact Goal revision.
        self.goals.control_store.get_goal = None
        with patch.object(self.goals, "timeline_snapshot", wraps=self.goals.timeline_snapshot) as snapshot:
            self.tick()
        snapshot.assert_any_call(failed["goal_id"])
        self.assertEqual(store.get_task(queued.id).status, "CANCELLED")
        self.assertEqual(self.round()["queue_settlement"]["goal_revision"], failed["goal_revision"])

    def test_old_failed_round_settles_the_steps_it_left_queued(self):
        store = self.store_backed_goals()
        queued = self.store_task(store, "queued")
        unrelated = self.store_task(store, "unrelated")
        self.launch()
        self.goals.records["campaign-round-7"] = {
            "id": "campaign-round-7", "idempotency_key": "campaign-round-7",
            "repository": "owner/research", "status": "BLOCKED", "revision": 1,
            "task_links": [{"task_id": queued.id, "goal_revision": 1}]}
        # An earlier round of this campaign failed and left its step queued.
        old = {"number": 7, "campaign_id": "campaign", "state": "FAILED", "goal_failed": True,
               "goal_revision": 1, "goal_id": "campaign-round-7",
               "tasks": [{"task_id": queued.id, "status": "QUEUED", "goal_revision": 1,
                          "plan_task_id": queued.id}],
               "history": [], "integrations": {}, "imports": {}, "jobs": []}
        write_json(self.root / "state/campaign/rounds/7.json", old)
        self.tick()
        # The old round settles its own step, and only its own step.
        self.assertEqual(store.get_task(queued.id).status, "CANCELLED")
        self.assertEqual(store.get_task(unrelated.id).status, "QUEUED")
        settlement = json.loads(
            (self.root / "state/campaign/rounds/7.json").read_text())["queue_settlement"]
        self.assertEqual(settlement["round"], 7)
        self.assertEqual(settlement["goal_id"], "campaign-round-7")
        self.assertEqual(settlement["goal_revision"], 1)
        self.assertEqual(list(settlement["cancelled"]), [queued.id])
        self.assertEqual(settlement["preserved"], {})

    def test_unrelated_failed_round_file_settles_nothing(self):
        store = self.store_backed_goals()
        foreign = self.store_task(store, "foreign")
        self.launch()
        self.goals.records["other-goal"] = {
            "id": "other-goal", "idempotency_key": "other-goal", "repository": "owner/research",
            "status": "BLOCKED", "revision": 1, "task_links": []}
        rounds = [
            # A round of another campaign owns nothing here.
            {"number": 4, "campaign_id": "other-campaign", "goal_id": "campaign-round-4"},
            # A round whose Goal belongs to another campaign owns nothing here.
            {"number": 5, "campaign_id": "campaign", "goal_id": "other-goal"},
            # A round whose Goal cannot be read owns nothing here.
            {"number": 6, "campaign_id": "campaign", "goal_id": "ghost-goal"},
        ]
        for round_record in rounds:
            write_json(self.root / f"state/campaign/rounds/{round_record['number']}.json",
                       {**round_record, "state": "FAILED", "goal_failed": True, "goal_revision": 1,
                        "tasks": [{"task_id": foreign.id, "status": "QUEUED", "goal_revision": 1}],
                        "history": [], "integrations": {}, "imports": {}, "jobs": []})
        self.tick()
        self.assertEqual(store.get_task(foreign.id).status, "QUEUED")
        for round_record in rounds:
            record = json.loads(
                (self.root / f"state/campaign/rounds/{round_record['number']}.json").read_text())
            self.assertNotIn("queue_settlement", record)

    def test_a_step_settled_by_one_round_is_not_settled_by_another(self):
        store = self.store_backed_goals()
        queued = self.store_task(store, "queued")
        self.launch()
        self.complete([{"task_id": queued.id, "goal_revision": 1}], status="BLOCKED")
        self.tick()
        self.assertEqual(self.round()["state"], "GOAL_DONE")
        record = self.round()
        record["state"] = "FAILED"
        record["goal_failed"] = True
        write_json(self.root / "state/campaign/rounds/1.json", record)
        self.tick()
        self.assertEqual(store.get_task(queued.id).status, "CANCELLED")
        first = self.round()["queue_settlement"]
        self.assertEqual(list(first["cancelled"]), [queued.id])
        self.assertEqual(first["cancelled"][queued.id]["round"], 1)
        # The step moves to another Goal, and that Goal lists it again.
        self.goals.records["campaign-round-1"]["task_links"] = []
        self.goals.records["campaign-round-2"] = {
            "id": "campaign-round-2", "idempotency_key": "campaign-round-2",
            "repository": "owner/research", "status": "BLOCKED", "revision": 1,
            "task_links": [{"task_id": queued.id, "goal_revision": 1}]}
        second = {"number": 2, "campaign_id": "campaign", "state": "FAILED", "goal_failed": True,
                  "goal_revision": 1, "goal_id": "campaign-round-2",
                  "tasks": [{"task_id": queued.id, "status": "QUEUED", "goal_revision": 1}],
                  "history": [], "integrations": {}, "imports": {}, "jobs": []}
        write_json(self.root / "state/campaign/rounds/2.json", second)
        self.tick()
        # The later round keeps the earlier round's attribution and cancels nothing.
        self.assertEqual(store.get_task(queued.id).status, "CANCELLED")
        self.assertEqual([event.type for event in store.get_events(queued.id)].count("QUEUE_CANCELLED"), 1)
        later = json.loads(
            (self.root / "state/campaign/rounds/2.json").read_text())["queue_settlement"]
        self.assertNotIn(queued.id, later["cancelled"])
        self.assertEqual(later["preserved"][queued.id]["reason"], "settled_by_round:1")
        self.assertEqual(later["preserved"][queued.id]["round"], 2)
        # The earlier round keeps its own record.
        first = json.loads(
            (self.root / "state/campaign/rounds/1.json").read_text())["queue_settlement"]
        self.assertEqual(list(first["cancelled"]), [queued.id])

    def test_settlement_recovers_a_crash_between_cancellation_and_its_record(self):
        store = self.store_backed_goals()
        queued = self.store_task(store, "queued")
        self.launch()
        self.complete([{"task_id": queued.id, "goal_revision": 1}], status="BLOCKED")
        self.tick()
        record = self.round()
        record["state"] = "FAILED"
        record["goal_failed"] = True
        write_json(self.root / "state/campaign/rounds/1.json", record)
        # The host dies after the cancellation but before its outcome is recorded.
        original = ResearchLoop._save_settlement_ledger
        calls = []

        def failing(self, ledger):
            calls.append(ledger)
            if len(calls) > 1:
                return False
            return original(self, ledger)

        with patch.object(ResearchLoop, "_save_settlement_ledger", failing):
            self.tick()
        self.assertEqual(store.get_task(queued.id).status, "CANCELLED")
        ledger = json.loads((self.root / "state/campaign/queue_settlement.json").read_text())
        self.assertEqual(ledger["tasks"][ResearchLoop._settlement_key(1, "campaign-round-1", 1, queued.id)]["status"], "PENDING")
        # The next host reads the TaskStore's own truth and reports it exactly.
        self.tick()
        ledger = json.loads((self.root / "state/campaign/queue_settlement.json").read_text())
        self.assertEqual(ledger["tasks"][ResearchLoop._settlement_key(1, "campaign-round-1", 1, queued.id)]["status"], "CANCELLED")
        self.assertEqual(ledger["tasks"][ResearchLoop._settlement_key(1, "campaign-round-1", 1, queued.id)]["round"], 1)
        settlement = self.round()["queue_settlement"]
        self.assertEqual(list(settlement["cancelled"]), [queued.id])
        self.assertEqual(settlement["cancelled"][queued.id]["reason"], "QUEUED_UNCLAIMED")
        self.assertEqual([event.type for event in store.get_events(queued.id)].count("QUEUE_CANCELLED"), 1)

    def test_terminal_round_does_not_cancel_after_authoritative_goal_revision_changes(self):
        store = self.store_backed_goals()
        queued = self.store_task(store, "queued")
        self.launch()
        self.complete([{"task_id": queued.id, "goal_revision": 1}], status="BLOCKED")
        self.tick()
        record = self.round()
        record["state"] = "FAILED"
        record["goal_failed"] = True
        write_json(self.root / "state/campaign/rounds/1.json", record)
        self.goals.records["campaign-round-1"]["revision"] = 2
        self.tick()
        self.assertEqual(store.get_task(queued.id).status, "QUEUED")
        self.assertNotIn("queue_settlement", self.round())

    def test_same_revision_replacement_preserves_the_rounds_queued_dependent(self):
        store = self.store_backed_goals()
        failed = self.store_task(store, "failed")
        queued = self.store_task(store, "queued dependent")
        replacement = self.store_task(store, "replacement")
        self.launch()
        self.complete([{"task_id": failed.id, "plan_task_id": "code", "goal_revision": 1},
                       {"task_id": queued.id, "plan_task_id": "review", "goal_revision": 1}],
                      status="BLOCKED")
        self.tick()
        record = self.round()
        record["state"] = "FAILED"
        record["goal_failed"] = True
        write_json(self.root / "state/campaign/rounds/1.json", record)
        self.goals.records["campaign-round-1"]["task_links"][0]["task_id"] = replacement.id
        self.tick()
        self.assertEqual(store.get_task(queued.id).status, "QUEUED")
        self.assertNotIn("queue_settlement", self.round())

    def test_same_goal_historical_link_is_not_a_current_slot(self):
        store = self.store_backed_goals()
        current = self.store_task(store, "current")
        historical = self.store_task(store, "historical")
        self.launch()
        self.complete([{"task_id": current.id, "plan_task_id": "code", "goal_revision": 1}],
                      status="BLOCKED")
        self.tick()
        record = self.round()
        record["state"] = "FAILED"
        record["goal_failed"] = True
        record["tasks"].append({"task_id": historical.id, "status": "QUEUED"})
        write_json(self.root / "state/campaign/rounds/1.json", record)
        # Historical link lookup can report the same Goal even when its current plan no longer has the task.
        self.goals.control_store.goal_id_for_task = lambda _task_id: "campaign-round-1"
        self.tick()
        settlement = self.round()["queue_settlement"]
        self.assertEqual(store.get_task(current.id).status, "CANCELLED")
        self.assertEqual(store.get_task(historical.id).status, "QUEUED")
        self.assertEqual(settlement["preserved"][historical.id]["reason"], "current_round_link_missing")

    def test_second_connection_replacement_is_detected_inside_cancellation(self):
        from reverse_agent.platform_v1.control_store import PlatformControlStore
        from reverse_agent.platform_v1.run_store import TaskStore

        store = self.store_backed_goals()
        control = PlatformControlStore(store)
        second = TaskStore(store.db_path)
        self.addCleanup(second._conn.close)
        concurrent = PlatformControlStore(second)
        goal = control.create_goal(title="campaign round 1", objective="Research",
                                   repository="owner/research", idempotency_key="campaign-round-1")
        producer = self.store_task(store, "failed", classification="executor_failed",
                                   detail="failed research step")
        review = self.store_task(store, "queued review")
        replacement = self.store_task(store, "replacement")
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="code", task_id=producer.id,
                               dependencies=(), seq=0)
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="review", task_id=review.id,
                               dependencies=("code",), seq=1)
        control.refresh_goal_status(goal.id)
        self.goals.control_store = control
        record = {"campaign_id": "campaign", "number": 1, "goal_id": goal.id,
                  "goal_revision": 1, "state": "FAILED", "tasks": list(control.list_goal_tasks(goal.id))}
        path = self.root / "state/campaign/rounds/1.json"
        write_json(path, record)
        cancel = store.cancel_queued_task
        attempted = []

        def replace_before_cancel(task_id, **kwargs):
            attempted.append(task_id)
            concurrent.escalate_goal_task(goal.id, goal_revision=1, plan_task_id="code",
                                          from_task_id=producer.id, to_task_id=replacement.id,
                                          from_role="developer", to_role="developer", reason="test race")
            return cancel(task_id, **kwargs)

        with patch.object(store, "cancel_queued_task", side_effect=replace_before_cancel):
            self.loop()._settle_failed_round_queue({"started_at": self.now}, record, path)
        self.assertEqual(attempted, [review.id])
        self.assertEqual(store.get_task(review.id).status, "QUEUED")
        self.assertEqual(record["queue_settlement"]["preserved"][review.id]["reason"], "GOAL_SCOPE_CHANGED")

    def test_current_task_under_a_different_plan_slot_is_not_cancelled(self):
        store = self.store_backed_goals()
        queued = self.store_task(store, "queued")
        self.launch()
        self.complete([{"task_id": queued.id, "plan_task_id": "live-slot", "goal_revision": 1}],
                      status="BLOCKED")
        self.tick()
        record = self.round()
        record["state"] = "FAILED"
        record["tasks"][0]["plan_task_id"] = "recorded-but-absent-slot"
        path = self.root / "state/campaign/rounds/1.json"
        write_json(path, record)

        self.tick()

        self.assertEqual(store.get_task(queued.id).status, "QUEUED")
        settlement = self.round()["queue_settlement"]
        self.assertEqual(settlement["preserved"][queued.id]["reason"], "current_round_link_missing")

    def test_stopping_or_stopped_campaign_never_settles_historical_steps(self):
        store = self.store_backed_goals()
        queued = self.store_task(store, "historical queued")
        self.launch()
        self.complete([{"task_id": queued.id, "plan_task_id": "code", "goal_revision": 1}],
                      status="BLOCKED")
        self.tick()
        record = self.round()
        record["state"] = "FAILED"
        root = self.root / "state/campaign"
        path = root / "rounds/1.json"
        write_json(path, record)
        campaign = self.state()
        campaign["round"] = 2
        write_json(root / "state.json", campaign)
        (root / "STOP").touch()
        original = path.read_bytes()

        for _ in range(2):
            self.tick()
            self.assertEqual(self.state()["state"], "STOPPED")
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(store.get_task(queued.id).status, "QUEUED")
            self.assertNotIn("QUEUE_CANCELLED", [e.type for e in store.get_events(queued.id)])
            self.assertFalse((root / "queue_settlement.json").exists())

    def test_stop_arriving_before_queue_transaction_preserves_the_task(self):
        store = self.store_backed_goals()
        queued = self.store_task(store, "queued")
        self.launch()
        self.complete([{"task_id": queued.id, "plan_task_id": "code", "goal_revision": 1}],
                      status="BLOCKED")
        self.tick()
        record = self.round()
        record["state"] = "FAILED"
        root = self.root / "state/campaign"
        path = root / "rounds/1.json"
        write_json(path, record)
        cancel = store.cancel_queued_task

        def stop_before_write(task_id, **kwargs):
            (root / "STOP").touch()
            return cancel(task_id, **kwargs)

        with patch.object(store, "cancel_queued_task", side_effect=stop_before_write):
            self.tick()

        self.assertEqual(store.get_task(queued.id).status, "QUEUED")
        self.assertNotIn("QUEUE_CANCELLED", [e.type for e in store.get_events(queued.id)])

    def test_campaign_expiring_before_queue_transaction_preserves_the_task(self):
        self.config["max_hours"] = 1
        write_json(self.file, self.config)
        store = self.store_backed_goals()
        queued = self.store_task(store, "queued")
        self.launch()
        self.complete([{"task_id": queued.id, "plan_task_id": "code", "goal_revision": 1}],
                      status="BLOCKED")
        self.tick()
        record = self.round()
        record["state"] = "FAILED"
        write_json(self.root / "state/campaign/rounds/1.json", record)
        deadline = self.state()["started_at"] + 3600
        self.now = deadline - 0.01
        cancel = store.cancel_queued_task

        def expire_before_write(task_id, **kwargs):
            self.now = deadline
            return cancel(task_id, **kwargs)

        with patch.object(store, "cancel_queued_task", side_effect=expire_before_write) as checked:
            self.tick()

        checked.assert_called_once()
        self.assertEqual(self.state()["state"], "EXPIRED")
        self.assertEqual(store.get_task(queued.id).status, "QUEUED")
        self.assertNotIn("QUEUE_CANCELLED", [e.type for e in store.get_events(queued.id)])

    def test_restart_does_not_attribute_an_independent_queue_cancellation(self):
        from reverse_agent.platform_v1.run_store import TaskStore

        store = self.store_backed_goals()
        second = TaskStore(store.db_path)
        self.addCleanup(second._conn.close)
        queued = self.store_task(store, "queued")
        self.launch()
        self.complete([{"task_id": queued.id, "plan_task_id": "code", "goal_revision": 1}],
                      status="BLOCKED")
        self.tick()
        record = self.round()
        record["state"] = "FAILED"
        path = self.root / "state/campaign/rounds/1.json"
        write_json(path, record)

        def independent_cancellation(task_id, **kwargs):
            self.assertEqual(second.cancel_queued_task(task_id).status, "APPLIED")
            raise SystemExit("crash after the independent write")

        with patch.object(store, "cancel_queued_task", side_effect=independent_cancellation):
            with self.assertRaises(SystemExit):
                self.tick()
        key = ResearchLoop._settlement_key(1, "campaign-round-1", 1, queued.id)
        ledger = json.loads((self.root / "state/campaign/queue_settlement.json").read_text())
        self.assertTrue(ledger["tasks"][key]["operation_id"])
        self.assertEqual(ledger["tasks"][key]["status"], "PENDING")
        event = next(event for event in store.get_events(queued.id)
                     if event.type == "QUEUE_CANCELLED")
        self.assertEqual(event.metadata, {})

        with patch.object(store, "cancel_queued_task", side_effect=AssertionError("unsafe retry")):
            self.tick()

        settlement = self.round()["queue_settlement"]
        self.assertEqual(settlement["cancelled"], {})
        self.assertEqual(settlement["preserved"][queued.id]["reason"], "queue_cancellation_not_attributed")

    def test_committed_cancellation_recovers_after_the_goal_revision_changes(self):
        store = self.store_backed_goals()
        queued = self.store_task(store, "queued")
        self.launch()
        self.complete([{"task_id": queued.id, "plan_task_id": "code", "goal_revision": 1}],
                      status="BLOCKED")
        self.tick()
        record = self.round()
        record["state"] = "FAILED"
        record["goal_failed"] = True
        round_path = self.root / "state/campaign/rounds/1.json"
        write_json(round_path, record)
        original = store.cancel_queued_task

        def crash_after_commit(task_id, **kwargs):
            original(task_id, **kwargs)
            raise SystemExit("after durable cancellation")

        with patch.object(store, "cancel_queued_task", side_effect=crash_after_commit):
            with self.assertRaises(SystemExit):
                self.tick()
        self.assertEqual(store.get_task(queued.id).status, "CANCELLED")
        key = ResearchLoop._settlement_key(1, "campaign-round-1", 1, queued.id)
        ledger = json.loads((self.root / "state/campaign/queue_settlement.json").read_text())
        event = next(event for event in store.get_events(queued.id)
                     if event.type == "QUEUE_CANCELLED")
        self.assertEqual(event.metadata["operation_id"], ledger["tasks"][key]["operation_id"])
        self.assertNotIn("queue_settlement", self.round())
        self.goals.records["campaign-round-1"]["revision"] = 2
        with patch.object(store, "cancel_queued_task", side_effect=AssertionError("unsafe retry")):
            self.tick()
        settlement = self.round()["queue_settlement"]
        self.assertIn(queued.id, settlement["cancelled"])
        self.assertEqual(settlement["goal_revision"], 1)

    def test_taskstore_exception_after_cancel_commit_is_reconciled_from_the_event(self):
        store = self.store_backed_goals()
        queued = self.store_task(store, "queued")
        self.launch()
        self.complete([{"task_id": queued.id, "goal_revision": 1}], status="BLOCKED")
        self.tick()
        record = self.round()
        record["state"] = "FAILED"
        record["goal_failed"] = True
        write_json(self.root / "state/campaign/rounds/1.json", record)
        cancel = store.cancel_queued_task

        def fail_after_commit(task_id, **kwargs):
            cancel(task_id, **kwargs)
            raise TaskStoreError("readback failed after commit")

        with patch.object(store, "cancel_queued_task", side_effect=fail_after_commit):
            self.tick()
        settlement = self.round()["queue_settlement"]
        self.assertEqual(store.get_task(queued.id).status, "CANCELLED")
        self.assertIn(queued.id, settlement["cancelled"])
        self.assertEqual(settlement["unresolved"], {})

    def test_failed_round_with_unknown_goal_revision_preserves_its_steps(self):
        store = self.store_backed_goals()
        queued = self.store_task(store, "queued")
        self.launch()
        self.complete([{"task_id": queued.id}], status="BLOCKED")
        self.tick()
        self.assertEqual(self.round()["state"], "GOAL_DONE")
        record = self.round()
        record["state"] = "FAILED"
        record["goal_failed"] = True
        record.pop("goal_revision", None)
        write_json(self.root / "state/campaign/rounds/1.json", record)
        self.tick()
        # An ambiguous revision preserves the step rather than guessing.
        self.assertEqual(store.get_task(queued.id).status, "QUEUED")
        self.assertNotIn("queue_settlement", self.round())

    def test_blocked_goal_waits_for_running_siblings(self):
        self.launch()
        self.complete([{"task_id": "failed", "status": "FAILED"},
                       {"task_id": "sibling", "status": "RUNNING"}], status="BLOCKED")
        self.tick()
        self.assertEqual(self.round()["state"], "LAUNCHED")
        self.complete([{"task_id": "failed", "status": "FAILED"},
                       {"task_id": "sibling", "status": "CANCELLED"}], status="BLOCKED")
        self.tick()
        self.assertEqual(self.round()["state"], "GOAL_DONE")

    def test_os_lock_excludes_another_instance(self):
        from reverse_agent.platform_v1.remote_jobs import _BrokerLock
        loop = self.loop()
        with _BrokerLock(loop.root / "loop.lock"):
            with self.assertRaises(OSError):
                self.loop().tick()
        self.tick()
        self.assertEqual(len(self.goals.requests), 1)

    def test_manifest_traversal_rejected(self):
        self.launch()
        self.complete([self.task("task", {".nerelan-remote/outbox/campaign-r1-job/job.json": "{}"})])
        self.receipt("campaign-r1-job")
        manifest = self.broker / "campaign-r1-job/manifest.json"
        write_json(manifest, {"files": [{"path": "../../escape", "size": 0, "sha256": "0" * 64}]})
        for _ in range(4):
            self.tick()
        self.assertIn("error", self.round()["imports"]["campaign-r1-job"])
        self.assertFalse((self.repo / "results").exists())

    def test_existing_results_preserved(self):
        self.launch()
        self.complete([self.task("task", {".nerelan-remote/outbox/campaign-r1-job/job.json": "{}",
                                           "results/campaign-r1-job/precious": "preserve me"})])
        self.receipt("campaign-r1-job")
        for _ in range(4):
            self.tick()
        self.assertIn("already exists", self.round()["imports"]["campaign-r1-job"]["error"])
        self.assertEqual((self.repo / "results/campaign-r1-job/precious").read_text(), "preserve me")

    def test_crash_during_results_copy(self):
        self.launch()
        self.complete([self.task("task", {".nerelan-remote/outbox/campaign-r1-job/job.json": "{}"})])
        for _ in range(3):
            self.tick()
        self.receipt("campaign-r1-job")
        from reverse_agent.platform_v1 import research_loop
        replace = research_loop.os.replace
        def crash(source, dest):
            if str(dest).endswith("value.txt"):
                raise RuntimeError("crash during copy")
            replace(source, dest)
        with patch.object(research_loop.os, "replace", side_effect=crash):
            with self.assertRaisesRegex(RuntimeError, "crash during copy"):
                self.tick()
        self.tick()
        self.assertEqual(self.round()["state"], "RESULTS_IMPORTED")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_local_source_mode_survives_a_config_restart(self):
        self.launch()
        self.complete([self.task("task", {"RESEARCH_LOG.md": "round 1"})])
        for _ in range(5):
            self.tick()
        self.assertEqual(self.round()["state"], "DONE")
        self.config["freeze_local_source"] = True
        write_json(self.file, self.config)
        self.tick()
        self.assertTrue(self.state()["freeze_local_source"])
        self.assertEqual(self.state()["round"], 2)
        self.config.update(freeze_local_source=False, push=True)
        write_json(self.file, self.config)
        self.goals.windows.clear()
        self.tick()
        self.assertTrue(self.state()["freeze_local_source"])
        self.assertEqual(self.round(2)["source_commit"], self.git("rev-parse", "refs/heads/main"))

    def test_local_source_opt_in_refuses_active_unbound_legacy_rounds(self):
        from reverse_agent.platform_v1.autonomy import AutonomyService
        from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
        from reverse_agent.platform_v1.control_store import PlatformControlStore
        from reverse_agent.platform_v1.goal_service import GoalService
        from reverse_agent.platform_v1.run_store import TaskStore

        store = TaskStore(str(self.root / "legacy-goal.sqlite"))
        self.addCleanup(store._conn.close)
        control = PlatformControlStore(store)
        self.goals = GoalService(store=store, control_store=control,
                                 roster_resolver=lambda _: ("codex", "binding"))
        goal = self.goals.create({"objective": "Preserve existing work", "repository": "owner/research",
            "idempotency_key": "campaign-round-1", "orchestration_mode": "agent_team",
            "executor_kind": "codex", "binding_ref": "binding"})
        now = datetime.now(timezone.utc)
        window = AutonomyService(control_store=control, capabilities=CapabilityRegistry()).activate({
            "policy_id": "research", "policy_revision": 1, "owner_identity": "fixture",
            "starts_at": (now - timedelta(seconds=5)).isoformat(),
            "expires_at": (now + timedelta(hours=1)).isoformat(), "repositories": ["owner/research"],
            "capabilities": ["execute_task", "validate_task"], "max_concurrent_tasks": 2,
            "max_tasks": 10, "max_retries": 1, "confirmation": "ACTIVATE",
        })
        with patch.dict(os.environ, {"REVERSE_AGENT_REPO_DIR": str(self.repo)}):
            self.goals.plan(goal.id, expected_revision=1, tasks=[
                {"id": "T001", "title": "Describe", "instruction": "Describe archive evidence"},
            ])
            self.goals.approve(goal.id, expected_revision=1)
            goal = self.goals.launch(goal.id, expected_revision=1, window_id=window.id)
        task_id = control.list_goal_tasks(goal.id)[0]["task_id"]
        path = self.root / "state/campaign/rounds/1.json"
        write_json(self.root / "state/campaign/state.json", {
            "campaign_id": "campaign", "repository": "owner/research", "state": "RUNNING",
            "started_at": self.now, "round": 1, "branch": "main", "failed_rounds": 0, "history": [],
        })
        self.config["freeze_local_source"] = True
        write_json(self.file, self.config)
        for phase in ("PLANNING", "LAUNCHED", "RESULTS_IMPORTED"):
            with self.subTest(phase=phase):
                write_json(path, {"state": phase, "number": 1, "goal_id": goal.id, "history": []})
                before = path.read_bytes()
                loop = self.loop()
                with patch.object(loop, "_git", side_effect=AssertionError("opt-in hold reached Git")):
                    loop.tick()
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(control.get_goal(goal.id), goal)
                self.assertEqual(store.get_task(task_id).status, "QUEUED")
                self.assertIsNone(control.research_goal_source(goal.id))
                self.assertNotIn("freeze_local_source", self.state())
                self.assertEqual(self.state()["local_source_hold"], "research_goal_source_unbound")

    def test_dirty_repository_preserved(self):
        self.launch()
        self.complete([self.task("task", {"research": "new evidence"})])
        self.tick()
        (self.repo / "precious").write_text("existing work")
        with self.assertRaisesRegex(RuntimeError, "existing work"):
            self.tick()
        self.assertEqual((self.repo / "precious").read_text(), "existing work")

    def test_push_failure_attempted_once(self):
        self.config["push"] = True
        write_json(self.file, self.config)
        self.launch()
        self.complete([self.task("task", {"RESEARCH_LOG.md": "round 1"})])
        for _ in range(4):
            self.tick()
        loop = self.loop()
        original = loop._git
        calls = []
        def git(*args, **kwargs):
            if args[0] == "push":
                calls.append(args)
                return SimpleNamespace(returncode=1, stderr="fake failure")
            return original(*args, **kwargs)
        with patch.object(loop, "_git", side_effect=git):
            loop.tick()
        self.tick()
        self.assertEqual(calls, [("push", "origin", "main")])
        self.assertEqual(self.round()["push"]["returncode"], 1)

    def test_status_is_read_only_and_disabled_default(self):
        with patch.object(builtins, "print") as output:
            self.assertEqual(main(["status", "--campaign", str(self.file), "--json"]), 0)
        self.assertIn("NOT_STARTED", output.call_args.args[0])
        self.assertFalse((self.root / "state").exists())
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(configured_loop(goal_service=self.goals, planner=self.planner))

    def test_no_model_to_plan_with_is_a_visible_wait_not_a_failure(self):
        from reverse_agent.platform_v1.run_store import TaskStoreError
        self.config["binding_ref"] = ""
        write_json(self.file, self.config)
        start, retry = self.planner.start, [1795579344.0, 1795579400.0]

        def held(*args, **kwargs):
            error = TaskStoreError("no_runnable_model")
            error.decision = {"excluded_candidates": [
                {"binding_id": "a", "filter": "weekly_pace", "cause": "ahead_of_pace", "retry_at": retry[0]},
                {"binding_id": "b", "filter": "capability_floor"}]}
            raise error
        self.planner.start = held
        for _ in range(4):
            self.tick()
        retry[0] = retry[1]
        self.tick()
        waits = [row for row in self.round()["history"] if row["detail"].startswith("waiting for a model")]
        self.assertEqual([row["detail"] for row in waits], [
            "waiting for a model: no_runnable_model (ahead_of_pace, capability_floor); "
            "earliest retry 2026-11-25T04:02Z"])
        self.assertEqual((self.round()["state"], self.state()["state"], self.state()["failed_rounds"]),
                         ("PLANNING", "RUNNING", 0))
        self.planner.start = start
        for _ in range(2):
            self.tick()
        self.assertEqual(self.round()["state"], "LAUNCHED")
        self.assertEqual(self.goals.requests[0]["binding_ref"], "")

    def test_other_planner_errors_still_surface(self):
        from reverse_agent.platform_v1.run_store import TaskStoreError

        def broken(*args, **kwargs):
            raise TaskStoreError("goal_not_plannable")
        self.planner.start = broken
        with self.assertRaisesRegex(TaskStoreError, "goal_not_plannable"):
            for _ in range(4):
                self.tick()

    def _real_campaign(self, tasks):
        from reverse_agent.platform_v1.agent_planner import AgentPlanner
        from reverse_agent.platform_v1.autonomy import AutonomyService
        from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
        from reverse_agent.platform_v1.control_store import PlatformControlStore
        from reverse_agent.platform_v1.goal_service import GoalService
        from reverse_agent.platform_v1.run_store import TaskStore
        store = TaskStore(":memory:")
        self.addCleanup(store._conn.close)
        control = PlatformControlStore(store)
        autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
        now = datetime.now(timezone.utc)
        autonomy.activate({"policy_id": "research-window", "policy_revision": 1,
            "owner_identity": "test-owner", "starts_at": (now - timedelta(seconds=5)).isoformat(),
            "expires_at": (now + timedelta(hours=1)).isoformat(), "repositories": ["owner/research"],
            "capabilities": ["execute_task", "validate_task"], "max_concurrent_tasks": 2,
            "max_tasks": 10, "max_retries": 1, "confirmation": "ACTIVATE"})
        self.goals = GoalService(store=store, control_store=control,
                                 roster_resolver=lambda role: ("codex", "binding"))
        calls = []
        def runner(**kwargs):
            calls.append(kwargs)
            return json.dumps({"acceptance_criteria": ["Document evidence"], "tasks": tasks})
        self.planner = AgentPlanner(goal_service=self.goals,
            roster_resolver=lambda role: ("codex", "binding"), binding_model=lambda ref: "fake",
            repo_dir_for=lambda repository: str(self.repo), runner=runner)
        # Complete synchronously to remove scheduling timing from this API test.
        start = self.planner.start
        self.enterContext(patch.dict(os.environ, {"REVERSE_AGENT_REPO_DIR": str(self.repo)}))
        self.enterContext(patch.object(
            self.planner, "start", side_effect=lambda *a, **kw: start(*a, **kw, background=False)))
        return control, calls

    def test_real_goal_service_and_agent_planner_with_fake_runner(self):
        control, calls = self._real_campaign([
            {"id": "T001", "title": "Research", "instruction": "Document evidence",
             "validation_checks": [{"profile_id": "python_pytest", "working_directory": "."}]}])
        with (
            patch.object(self.goals, "detail", side_effect=AssertionError("unexpected Goal detail read")),
            patch.object(self.goals, "_quota_fit", wraps=self.goals._quota_fit) as forecast,
        ):
            self.launch()
            # Only the plan write forecasts. Approval, launch and subsequent polls reuse the timeline.
            forecast.assert_called_once()
            self.assertEqual(forecast.call_args.args[0].status, "DRAFT")
            forecast.reset_mock()
            self.tick()
            forecast.assert_not_called()
        self.assertEqual(len(calls), 1)
        goal = control.get_goal(self.round()["goal_id"])
        self.assertEqual(goal.status, "RUNNING")
        self.assertEqual(goal.idempotency_key, "campaign-round-1")
        self.assertEqual(len(control.list_goal_tasks(goal.id)), 1)

    def test_require_write_scope_is_strictly_boolean(self):
        self.assertFalse(self.loop().config["require_write_scope"])
        for value in (0, 1, None, "false", "true"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "require_write_scope must be boolean"):
                write_json(self.file, dict(self.config, require_write_scope=value))
                research_loop.load_campaign(self.file)

    def test_checked_write_scope_preserves_review_and_validation_authority(self):
        from reverse_agent.platform_v1.functional_validation import load_contract

        write_json(self.file, dict(self.config, require_write_scope=True))
        checks = [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["tests/test_report.py"]}]
        control, calls = self._real_campaign([
            {"id": "T001", "title": "Inspect", "instruction": "Read the archive", "kind": "analysis"},
            {"id": "T002", "title": "Report", "instruction": "Write the report", "kind": "analysis",
             "validation_checks": checks, "allowed_paths": ["reports/**", "index.md"]},
            {"id": "T003", "title": "Review", "instruction": "Review the report", "agent_role": "reviewer",
             "dependencies": ["T002"], "artifact_input": {"plan_task_id": "T002"}, "validation_checks": checks},
        ])
        self.launch()
        self.assertIn("declare non-empty allowed_paths", calls[0]["prompt"])
        goal = control.get_goal(self.round()["goal_id"])
        contracts = {link["plan_task_id"]: load_contract(self.goals.store.get_task(link["task_id"]))
                     for link in control.list_goal_tasks(goal.id)}
        self.assertIsNone(contracts["T001"])
        self.assertEqual(contracts["T002"]["allowed_paths"], ["index.md", "reports/**"])
        self.assertEqual(contracts["T002"]["goal_artifact_digest"], goal.artifact_digest)
        self.assertTrue(contracts["T002"]["requires_implementation"])
        self.assertFalse(contracts["T003"]["requires_implementation"])
        self.assertNotIn("allowed_paths", contracts["T003"])

    def test_missing_write_scope_fails_before_approval_and_preserves_the_planned_goal(self):
        write_json(self.file, dict(self.config, require_write_scope=True))
        task = {"title": "Report", "instruction": "Only write results.json. Leave RESEARCH_LOG.md unchanged.",
                "validation_checks": [{"profile_id": "python_pytest", "working_directory": "."}]}
        control, calls = self._real_campaign([
            dict(task, id="T001", allowed_paths=["reports/**"]),
            # A planner-supplied capability cannot turn an implementation into a validation.
            dict(task, id="T002", allowed_paths=None, capability="validate_task"),
            dict(task, id="T003", allowed_paths=[]),
            dict(task, id="T004", kind="analysis", dependencies=["T001"], artifact_input={"plan_task_id": "T001"}),
        ])
        self.tick()
        self.tick()
        before = self.round()
        planned = control.get_goal(before["goal_id"])
        self.assertEqual(planned.status, "PLANNED")
        self.tick()
        failed = self.round()
        self.assertEqual(failed["state"], "FAILED")
        self.assertTrue(failed["goal_failed"])
        self.assertEqual(failed["history"][:-1], before["history"])
        self.assertIn("allowed_paths", failed["history"][-1]["detail"])
        self.assertEqual(failed["plan_rejection"], {
            "phase": "PLANNING", "reason": "research_write_scope_required", "goal_id": planned.id,
            "goal_revision": planned.revision, "artifact_digest": planned.artifact_digest,
            "plan_task_ids": ["T002", "T003", "T004"],
        })
        self.tick()
        self.assertEqual(self.state()["failed_rounds"], 1)
        self.assertEqual(self.round(), failed)
        self.assertEqual(control.get_goal(planned.id), planned)
        self.assertFalse(control.list_goal_tasks(planned.id))
        self.assertEqual([row["status"] for row in control.list_goal_planning_usage(planned.id)], ["PLANNED"])
        self.assertEqual(len(calls), 1)

    def test_invalid_write_paths_still_fail_in_plan_validation(self):
        write_json(self.file, dict(self.config, require_write_scope=True))
        task = {"id": "T001", "title": "Report", "instruction": "Write the report",
                "validation_checks": [{"profile_id": "python_pytest", "working_directory": "."}]}
        control, _ = self._real_campaign([task])
        for n, invalid in enumerate(("   ", "reports/*.md"), 1):
            with self.subTest(invalid=invalid):
                task["allowed_paths"] = ["reports/**", invalid]
                for _ in range(4):
                    self.tick()
                failed = self.round(n)
                self.assertEqual(failed["state"], "FAILED")
                self.assertEqual(failed["history"][-1]["detail"], "invalid_functional_allowed_paths")
                self.assertFalse(control.list_goal_tasks(failed["goal_id"]))

    def test_invalid_stored_pattern_cannot_pass_admission_on_list_presence(self):
        write_json(self.file, dict(self.config, require_write_scope=True))
        control, calls = self._real_campaign([])
        self.tick()
        goal_id = self.round()["goal_id"]
        # Simulate an existing plan that did not pass through today's GoalService.
        planned = control.save_goal_plan(goal_id, expected_revision=1, spec_markdown="Spec", plan_markdown="Plan",
            acceptance_criteria=["Report"], tasks=[{
                "id": "T001", "title": "Report", "instruction": "Write the report",
                "validation_checks": [{"profile_id": "python_pytest", "working_directory": "."}],
                "allowed_paths": ["../other/**"],
            }])
        self.tick()
        self.assertEqual(self.round()["plan_rejection"]["plan_task_ids"], ["T001"])
        self.assertEqual(control.get_goal(goal_id), planned)
        self.assertFalse(calls)

    def test_enabling_write_scope_does_not_recheck_an_existing_launch(self):
        from reverse_agent.platform_v1.functional_validation import load_contract

        control, calls = self._real_campaign([{
            "id": "T001", "title": "Report", "instruction": "Write the report",
            "validation_checks": [{"profile_id": "python_pytest", "working_directory": "."}],
        }])
        self.tick()
        self.tick()
        self.assertNotIn("declare non-empty allowed_paths", calls[0]["prompt"])
        write_json(self.file, dict(self.config, require_write_scope=False))
        launch = self.goals.launch

        def crash_after_launch(*args, **kwargs):
            launch(*args, **kwargs)
            raise SystemExit

        with patch.object(self.goals, "launch", side_effect=crash_after_launch), self.assertRaises(SystemExit):
            self.tick()
        self.assertEqual(self.round()["state"], "PLANNING")
        goal = control.get_goal(self.round()["goal_id"])
        links = control.list_goal_tasks(goal.id)
        self.assertEqual(goal.status, "RUNNING")
        self.assertNotIn("allowed_paths", load_contract(self.goals.store.get_task(links[0]["task_id"])))
        write_json(self.file, dict(self.config, require_write_scope=True))
        self.tick()
        self.assertEqual(self.round()["state"], "LAUNCHED")
        self.assertEqual(control.list_goal_tasks(goal.id), links)

    def test_local_source_is_frozen_across_loop_restart_planning_and_retry(self):
        from reverse_agent.platform_v1.agent_planner import AgentPlanner
        from reverse_agent.platform_v1.autonomy import AutonomyService
        from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
        from reverse_agent.platform_v1.control_store import PlatformControlStore
        from reverse_agent.platform_v1.functional_validation import load_contract
        from reverse_agent.platform_v1.goal_service import GoalService
        from reverse_agent.platform_v1.repository_preparation import prepare_linked_worktree
        from reverse_agent.platform_v1.run_store import TaskStore

        self.config["freeze_local_source"] = True
        write_json(self.file, self.config)
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        marker = self.repo / "archive.txt"
        marker.write_text("already collected\n")
        self.git("add", "archive.txt")
        self.git("commit", "-m", "approved local archive")
        approved = self.git("rev-parse", "HEAD")
        store = TaskStore(str(self.root / "goal-source.sqlite"))
        self.addCleanup(store._conn.close)
        control = PlatformControlStore(store)
        self.goals = GoalService(store=store, control_store=control,
                                 roster_resolver=lambda role: ("codex", "binding"))
        now = datetime.now(timezone.utc)
        AutonomyService(control_store=control, capabilities=CapabilityRegistry()).activate({
            "policy_id": "research", "policy_revision": 1, "owner_identity": "fixture",
            "starts_at": (now - timedelta(seconds=5)).isoformat(),
            "expires_at": (now + timedelta(hours=1)).isoformat(), "repositories": ["owner/research"],
            "capabilities": ["execute_task", "validate_task"], "max_concurrent_tasks": 2,
            "max_tasks": 10, "max_retries": 1, "confirmation": "ACTIVATE",
        })
        observed = []

        def runner(*, repo_dir, **_kwargs):
            observed.append(subprocess.check_output(["git", "-C", repo_dir, "rev-parse", "HEAD"], text=True).strip())
            self.assertEqual((Path(repo_dir) / "archive.txt").read_text(), "already collected\n")
            return json.dumps({"acceptance_criteria": ["Document the existing archive"], "tasks": [{
                "id": "T001", "title": "Document the archive", "instruction": "Use existing evidence",
                "validation_checks": [{"profile_id": "python_pytest", "working_directory": "."}],
                "allowed_paths": ["docs/**"],
            }]})

        self.planner = AgentPlanner(
            goal_service=self.goals, roster_resolver=lambda role: ("codex", "binding"),
            binding_model=lambda ref: "fixture", repo_dir_for=lambda repository: str(self.repo),
            runner=runner, workspace_root=self.root / "planner",
        )
        start = self.planner.start
        with patch.dict(os.environ, {"REVERSE_AGENT_REPO_DIR": str(self.repo)}), patch.object(
                self.planner, "start", side_effect=lambda *a, **kw: start(*a, **kw, background=False)):
            self.tick()
            self.assertEqual(self.round()["source_commit"], approved)
            marker.write_text("later working baseline\n")
            self.git("commit", "-am", "later branch tip")
            for _ in range(3):
                self.tick()
            goal = control.get_goal(self.round()["goal_id"])
            self.assertEqual(goal.status, "RUNNING")
            first = store.get_task(control.list_goal_tasks(goal.id)[0]["task_id"])
            self.assertEqual(first.branch, approved)
            self.assertEqual(load_contract(first)["base_commit"], approved)
            self.assertEqual(observed, [approved])
            self.assertEqual(self.git("rev-parse", "refs/remotes/origin/main"), self.base)
            store.classify_failure(first.id, classification="executor_failed", detail="fixture")
            self.goals.roster_resolver = lambda role: ("opencode", "another-binding")
            result = self.goals.owner_retry(goal.id, "T001", expected_revision=goal.revision)
            second = store.get_task(result["to_task_id"])
            self.assertEqual(second.branch, approved)
            self.assertEqual(load_contract(second)["base_commit"], approved)
            worktree, base = prepare_linked_worktree(second.id, self.root / "execution", None,
                repo_dir_value=str(self.repo), base_ref=second.branch)
            self.assertEqual(base, approved)
            self.assertEqual((worktree / "archive.txt").read_text(), "already collected\n")
            self.assertEqual(store.get_task(first.id).status, "FAILED")
            store.classify_failure(second.id, classification="executor_failed", detail="fixture")
            with patch("reverse_agent.platform_v1.goal_service.git_output",
                       side_effect=TaskStoreError("functional_git_observation_failed")), patch.object(
                    self.goals, "roster_resolver", side_effect=AssertionError("retry routing before source check")):
                with self.assertRaisesRegex(TaskStoreError, "research_goal_source_unavailable"):
                    self.goals.owner_retry(goal.id, "T001", expected_revision=goal.revision)
            self.assertEqual(control.list_goal_tasks(goal.id)[0]["task_id"], second.id)

    def test_missing_local_source_blocks_before_planner_selection(self):
        from reverse_agent.platform_v1.agent_planner import AgentPlanner
        from reverse_agent.platform_v1.control_store import PlatformControlStore
        from reverse_agent.platform_v1.goal_service import GoalService
        from reverse_agent.platform_v1.run_store import TaskStore

        store = TaskStore(str(self.root / "missing-source.sqlite"))
        self.addCleanup(store._conn.close)
        control = PlatformControlStore(store)
        goal = control.create_research_goal(
            campaign_id="campaign", round_number=1, base_commit="a" * 40,
            repository="owner/research", objective="Existing evidence", executor_kind="codex", binding_ref="binding",
        )
        goals = GoalService(store=store, control_store=control)
        with patch.dict(os.environ, {"REVERSE_AGENT_REPO_DIR": str(self.repo)}), patch(
                "reverse_agent.platform_v1.agent_planner.build_fast_path_plan",
                side_effect=AssertionError("preparation must precede any planner selection")):
            planner = AgentPlanner(goal_service=goals, roster_resolver=None, binding_model=None, repo_dir_for=None)
            with self.assertRaisesRegex(TaskStoreError, "research_goal_source_unavailable"):
                planner.start(goal.id, expected_revision=goal.revision)
        self.assertEqual(control.list_goal_tasks(goal.id), ())

    def test_local_source_survives_quota_and_author_conflict_rebinding(self):
        from test_agent_escalation import _author_on
        from test_quota_hold_reroute import _hold
        from reverse_agent.platform_v1.autonomy import AutonomyService
        from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
        from reverse_agent.platform_v1.control_store import PlatformControlStore
        from reverse_agent.platform_v1.functional_validation import frozen_base
        from reverse_agent.platform_v1.goal_service import GoalService
        from reverse_agent.platform_v1.repository_preparation import prepare_linked_worktree
        from reverse_agent.platform_v1.run_store import TaskStore

        store = TaskStore(str(self.root / "rebind-source.sqlite"))
        self.addCleanup(store._conn.close)
        control = PlatformControlStore(store)
        goals = GoalService(store=store, control_store=control,
            roster_resolver=lambda role: ("codex", "reviewer" if role == "reviewer" else "author"))
        goal = control.create_research_goal(
            campaign_id="campaign", round_number=1, base_commit=self.base, repository="owner/research",
            objective="Describe retained evidence", executor_kind="codex", binding_ref="",
        )
        check = [{"profile_id": "python_pytest", "working_directory": "."}]
        now = datetime.now(timezone.utc)
        window = AutonomyService(control_store=control, capabilities=CapabilityRegistry()).activate({
            "policy_id": "research", "policy_revision": 1, "owner_identity": "fixture",
            "starts_at": (now - timedelta(seconds=5)).isoformat(),
            "expires_at": (now + timedelta(hours=1)).isoformat(), "repositories": ["owner/research"],
            "capabilities": ["execute_task", "validate_task"], "max_concurrent_tasks": 2,
            "max_tasks": 10, "max_retries": 1, "confirmation": "ACTIVATE",
        })
        with patch.dict(os.environ, {"REVERSE_AGENT_REPO_DIR": str(self.repo)}):
            goals.plan(goal.id, expected_revision=1, tasks=[
                {"id": "T001", "title": "Inventory", "instruction": "List archived material"},
                {"id": "T002", "title": "Describe", "instruction": "Describe archived material",
                 "validation_checks": check},
                {"id": "T003", "title": "Review", "instruction": "Review the description", "kind": "review",
                 "agent_role": "reviewer", "dependencies": ["T002"], "artifact_input": {"plan_task_id": "T002"},
                 "validation_checks": check},
            ])
            goals.approve(goal.id, expected_revision=1)
            goal = goals.launch(goal.id, expected_revision=1, window_id=window.id)
            links = {row["plan_task_id"]: row["task_id"] for row in control.list_goal_tasks(goal.id)}
            self.assertEqual(frozen_base(store.get_task(links["T001"])), "")
            _hold(store, control, links["T001"], binding="author")
            _author_on(store, links["T002"], "conflicted-author", "glm-5.3-max")
            store.add_event(links["T003"], event_type="MODEL_SELECTED", title="Fixture selection",
                            description="reviewer", metadata={"binding_ref": "reviewer", "model_id": "glm-5.3-max"})
            goals.task_resolver = lambda task, **_: {
                "binding_ref": f"alternate-{task.id}", "executor_kind": "opencode", "model_id": "kimi-k3", "tier": 5,
            }
            (self.repo / "seed").write_text("later branch tip\n")
            self.git("commit", "-am", "move main after launch")
            with patch("reverse_agent.platform_v1.goal_service.git_output",
                       side_effect=TaskStoreError("functional_git_observation_failed")), patch.object(
                    goals, "task_resolver", side_effect=AssertionError("reroute before source check")):
                with self.assertRaisesRegex(TaskStoreError, "research_goal_source_unavailable"):
                    goals.reroute_quota_held(goal.id)
            moved = goals.reroute_quota_held(goal.id)
        self.assertEqual({row["reason"] for row in moved},
                         {"quota_hold_reroute", "review_author_conflict_rebind"})
        for plan_task_id in ("T001", "T003"):
            task = store.get_task(links[plan_task_id])
            self.assertEqual((task.executor_kind, task.branch, task.status), ("opencode", self.base, "QUEUED"))
        uncontracted = store.get_task(links["T001"])
        worktree, base = prepare_linked_worktree(uncontracted.id, self.root / "rebound-execution", None,
            repo_dir_value=str(self.repo), base_ref=uncontracted.branch)
        self.assertEqual(base, self.base)
        self.assertEqual((worktree / "seed").read_text(), "base\n")

    def test_host_lifecycle_uses_fakes_without_sockets_or_providers(self):
        from reverse_agent.platform_v1 import trusted_host
        from reverse_agent.platform_v1.run_store import TaskStore
        events = []
        broker = SimpleNamespace(start=lambda: events.append("broker start"),
                                 stop=lambda: events.append("broker stop"))
        loop = SimpleNamespace(start=lambda: events.append("loop start"),
                               stop=lambda: events.append("loop stop"))
        class Server:
            server_address = ("127.0.0.1", 12345)
            def __init__(self, *args, **kwargs):
                pass
            def serve_forever(self):
                pass
            def shutdown(self):
                pass
            def server_close(self):
                pass
        store = TaskStore(str(self.root / "host.sqlite3"))
        self.addCleanup(store._conn.close)
        with patch.dict(os.environ, {}, clear=True), patch.multiple(trusted_host,
                ExclusiveThreadingHTTPServer=Server, configured_broker=lambda: broker,
                _model_control_handler_factory=lambda *a, **kw: BaseHTTPRequestHandler,
                _task_handler_factory=lambda *a, **kw: BaseHTTPRequestHandler), patch.object(credential_relay, "run_credential_relay_server", Server), patch.object(research_loop, "configured_loop", return_value=loop) as factory:
            host = trusted_host.CombinedTrustedHost(task_store=store, vault=None)
            with patch.object(host, "_refresh_external_session_auth"), patch.object(
                    host, "_agent_planner", return_value=self.planner):
                host.start(model_control_port=0, task_api_port=0)
                host.stop()
            self.assertIs(factory.call_args.kwargs["goal_service"], host._goal_service)
            self.assertIs(factory.call_args.kwargs["planner"], self.planner)
            self.assertIs(factory.call_args.kwargs["broker"], broker)
        self.assertEqual(events, ["broker start", "loop start", "loop stop", "broker stop"])

    def test_maintenance_pause_waits_without_consuming_a_planner_retry(self):
        self.tick()
        before = self.round()
        with patch.object(self.planner, "start", side_effect=TaskStoreError("planning_dispatch_paused")) as start:
            self.tick()
            start.assert_called_once()
        self.assertEqual(self.round(), before)
        self.assertEqual(self.state()["failed_rounds"], 0)
        self.tick()
        self.assertEqual(self.planner.starts, [before["goal_id"]])

    def test_transient_planner_failure_waits_without_paused_failing(self):
        calls = []
        plan_status = {"status": "FAILED", "error": "agent_planner_error:model_control_unavailable",
                       "transient": True, "finished_at": 100.0}
        original_start = self.planner.start

        def transient_start(goal_id, **kwargs):
            calls.append(self.now)
            if len(calls) < 2:
                plan_status["finished_at"] = float(self.now)
                return dict(plan_status)
            plan_status.clear()
            plan_status["status"] = "PLANNED"
            return original_start(goal_id, **kwargs)

        self.planner.status = lambda gid: dict(plan_status)
        self.planner.start = transient_start
        # Tick 1 creates goal -> PLANNING; Tick 2 sees existing FAILED status -> enters backoff wait
        self.tick()
        self.tick()
        self.assertEqual(self.state()["state"], "RUNNING")
        self.assertEqual(self.state()["failed_rounds"], 0)
        self.assertEqual(self.round()["state"], "PLANNING")
        # Before backoff expires, planner is not restarted
        self.now += 30
        self.tick()
        self.assertEqual(calls, [])
        # After backoff expires, planner retries and fails once synchronously (attempt 2 -> 120s backoff)
        self.now += 40
        self.tick()
        self.assertEqual(len(calls), 1)
        self.tick()
        self.assertEqual(self.state()["failed_rounds"], 0)
        self.assertEqual(self.state()["state"], "RUNNING")
        # After second backoff, planner succeeds and round launches
        self.now += 125
        self.tick()
        self.tick()
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.round()["state"], "LAUNCHED")

    def _restart_after_invalid_plan(self, *, correct=False):
        from reverse_agent.platform_v1.agent_planner import AgentPlanner
        from reverse_agent.platform_v1.autonomy import AutonomyService
        from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
        from reverse_agent.platform_v1.control_store import PlatformControlStore
        from reverse_agent.platform_v1.goal_service import GoalService
        from reverse_agent.platform_v1.run_store import TaskStore

        self.config["freeze_local_source"] = True
        write_json(self.file, self.config)
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        db = str(self.root / "planning.sqlite")
        checks = [{"profile_id": "python_pytest", "working_directory": "."}]
        calls = []

        def runner(**kwargs):
            calls.append(kwargs["prompt"])
            return json.dumps({"tasks": [
                {"id": "T001", "title": "Produce", "instruction": "Write evidence", "validation_checks": checks,
                 "allowed_paths": ["docs/**"]},
                {"id": "T002", "title": "Check", "instruction": "Read evidence", "dependencies": ["T001"],
                 "artifact_input": {"plan_task_id": "T001"}, "validation_checks": checks if len(calls) > 1 else []},
            ]})

        def connect():
            store = TaskStore(db)
            self.addCleanup(store._conn.close)
            control = PlatformControlStore(store)
            self.goals = GoalService(store=store, control_store=control, roster_resolver=lambda _: ("codex", "binding"))
            self.planner = AgentPlanner(goal_service=self.goals, roster_resolver=lambda _: ("codex", "binding"),
                binding_model=lambda _: "fixture", repo_dir_for=lambda _: str(self.repo), runner=runner,
                workspace_root=self.root / "planner")
            start = self.planner.start
            self.planner.start = lambda *a, **kw: start(*a, **kw, background=False)
            return store, control

        store, control = connect()
        now = datetime.now(timezone.utc)
        AutonomyService(control_store=control, capabilities=CapabilityRegistry()).activate({
            "policy_id": "research", "policy_revision": 1, "owner_identity": "fixture",
            "starts_at": (now - timedelta(seconds=5)).isoformat(),
            "expires_at": (now + timedelta(hours=1)).isoformat(), "repositories": ["owner/research"],
            "capabilities": ["execute_task", "validate_task"], "max_concurrent_tasks": 2,
            "max_tasks": 10, "max_retries": 1, "confirmation": "ACTIVATE",
        })
        with patch.dict(os.environ, {"REVERSE_AGENT_REPO_DIR": str(self.repo)}):
            self.tick()
            self.tick()
            goal_id = self.round()["goal_id"]
            draft = control.get_goal(goal_id)
            self.assertEqual(self.planner.status(goal_id)["error"], "artifact_input_requires_functional_checks:T002")
            if correct:
                self.assertEqual(self.planner.start(goal_id, expected_revision=draft.revision)["status"], "PLANNED")
            store._conn.close()
            store, control = connect()
            self.assertEqual(self.planner.status(goal_id)["status"], "NONE")
            self.tick()
            self.assertEqual(self.round()["goal_id"], goal_id)
            self.assertEqual(control.get_goal(goal_id).revision, draft.revision)
            self.assertEqual(self.round()["source_commit"], self.base)
            self.assertEqual(len(calls), 2 if correct else 1)
            return control.get_goal(goal_id), control.list_goal_planning_usage(goal_id)

    def test_restart_does_not_redispatch_a_settled_structural_failure(self):
        goal, attempts = self._restart_after_invalid_plan()
        self.assertEqual(goal.status, "DRAFT")
        self.assertEqual([row["status"] for row in attempts], ["FAILED"])
        self.assertEqual(self.round()["state"], "FAILED")
        self.assertEqual(self.round()["history"][-1]["detail"], "artifact_input_requires_functional_checks")

    def test_restart_keeps_explicitly_corrected_plan_on_same_goal(self):
        goal, attempts = self._restart_after_invalid_plan(correct=True)
        self.assertEqual([row["status"] for row in attempts], ["FAILED", "PLANNED"])
        self.assertEqual(goal.status, "RUNNING")
        self.assertEqual(list(goal.tasks[0]["allowed_paths"]), ["docs/**"])
        self.assertEqual(self.round()["state"], "LAUNCHED")

    def test_restart_ignores_superseded_structural_failures(self):
        self.tick()
        goal_id = self.round()["goal_id"]
        self.goals.records[goal_id]["revision"] = 2
        old = dict(goal_revision=2, status="FAILED", error="invalid_task_kind")
        for rows in (
            (dict(old, goal_revision=1),),
            (old, dict(old, status="PLANNED", error="")),
            (old, dict(old, error="agent_planner_error:timeout")),
            (old, dict(old, status="RUNNING", error="")),
        ):
            # Leave dispatch and any unsettled-attempt guard to the existing planner.
            with self.subTest(rows=rows), patch.object(self.planner, "start") as start:
                self.goals.control_store.list_goal_planning_usage = lambda _: rows
                self.tick()
                start.assert_called_once()
                self.assertEqual(self.round()["state"], "PLANNING")

    def test_permanent_planner_failure_still_triggers_paused_failing(self):
        self.planner.status = lambda gid: {"status": "FAILED", "error": "agent_plan_not_json", "finished_at": 100.0}
        for _ in range(6):
            self.tick()
        self.assertEqual(self.state()["state"], "PAUSED_FAILING")
        self.assertEqual(self.state()["failed_rounds"], 2)

    def test_launched_blocked_on_temporary_resource_wait_stays_waiting(self):
        self.launch()
        self.complete([dict(
            task_id="t1", status="BLOCKED",
            failure={"classification": "no_runnable_model",
                     "detail": json.dumps({"reason": "no_runnable_model", "temporary_resource_blocked": True})},
        )], status="BLOCKED")
        for _ in range(4):
            self.tick()
        self.assertEqual(self.round()["state"], "LAUNCHED")
        self.assertEqual(self.state()["state"], "RUNNING")
        self.assertEqual(self.state()["failed_rounds"], 0)
        self.complete([self.task("t1", {"RESEARCH_LOG.md": "round 1 ok"})], status="COMPLETED")
        for _ in range(5):
            self.tick()
        self.assertEqual(self.round()["state"], "DONE")

    def test_continuous_unbounded_campaign_ignores_caps_and_campaign_done(self):
        (self.repo / "CAMPAIGN_DONE.md").write_text("stop early\n", encoding="utf-8")
        self.git("add", "CAMPAIGN_DONE.md")
        self.git("commit", "-m", "campaign done file present")
        self.config.update(
            max_rounds=0,
            max_hours=0,
            max_consecutive_failed_rounds=0,
            allow_campaign_done=False,
        )
        write_json(self.file, self.config)
        self.now += 1000 * 3600  # well beyond any legacy hour bound
        self.launch()
        self.assertNotIn("Write CAMPAIGN_DONE.md", self.goals.requests[0]["objective"])
        self.assertIn("do not write CAMPAIGN_DONE.md", self.goals.requests[0]["objective"])
        self.complete([self.task("t1", {"RESEARCH_LOG.md": "round 1 ok"})], status="COMPLETED")
        for _ in range(5):
            self.tick()
        self.assertEqual(self.round(1)["state"], "DONE")
        # Round 2 still starts even with max_rounds=0, elapsed > max_hours, and CAMPAIGN_DONE.md on branch.
        for _ in range(2):
            self.tick()
        self.assertEqual(self.state()["state"], "RUNNING")
        self.assertEqual(self.state()["round"], 2)
        self.assertEqual(self.round(2)["state"], "PLANNING")

    def test_unbounded_failed_rounds_apply_backoff_and_recover_without_pausing(self):
        self.config.update(max_rounds=0, max_hours=0, max_consecutive_failed_rounds=0)
        write_json(self.file, self.config)
        self.planner.status = lambda gid: {"status": "FAILED", "error": "permanent_parse", "finished_at": 100.0}
        for _ in range(4):
            self.tick()
        self.assertEqual(self.state()["state"], "RUNNING")
        self.assertEqual(self.state()["failed_rounds"], 1)
        self.assertEqual(self.state()["round"], 2)
        # During the 60s failure backoff window, round 2 is not yet reserved.
        self.now += 30
        self.tick()
        self.assertFalse((self.root / "state/campaign/rounds/2.json").exists())
        # Once backoff expires, round 2 reserves cleanly; succeeding clears backoff.
        self.now += 35
        self.planner.status = lambda gid: {"status": "NONE"}
        self.launch()
        self.complete([self.task("t2", {"RESEARCH_LOG.md": "round 2 ok"})], 2, status="COMPLETED")
        for _ in range(6):
            self.tick()
        self.assertEqual(self.round(2)["state"], "DONE")
        self.assertEqual(self.state()["state"], "RUNNING")
        self.assertEqual(self.state()["failed_rounds"], 0)
        self.assertNotIn("next_round_after", self.state())

    def test_configured_loop_supports_multi_campaign_and_rejects_duplicate_repos(self):
        from reverse_agent.platform_v1.research_loop import ENV_CAMPAIGN, MultiResearchLoop

        repo2 = self.root / "repo2"
        repo2.mkdir()
        for cmd in (
            ("init", "-b", "main"),
            ("config", "user.name", "Tests"),
            ("config", "user.email", "tests@example.invalid"),
            ("config", "commit.gpgsign", "false"),
            ("remote", "add", "origin", "https://github.com/owner/other.git"),
        ):
            self.assertEqual(subprocess.run(["git", "-C", str(repo2), *cmd], capture_output=True).returncode, 0)
        (repo2 / "seed").write_text("other\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo2), "add", "seed"], check=True)
        subprocess.run(["git", "-C", str(repo2), "commit", "-m", "init"], check=True)

        cfg2 = dict(self.config, campaign_id="campaign2", repository="owner/other",
                    max_rounds=0, max_hours=0, max_consecutive_failed_rounds=0)
        file2 = self.root / "campaign2.json"
        write_json(file2, cfg2)
        cfg_dup = dict(self.config, campaign_id="campaign_dup", repository="owner/research")
        file_dup = self.root / "campaign_dup.json"
        write_json(file_dup, cfg_dup)

        ws1 = SimpleNamespace(repository="owner/research", repo_dir=self.repo)
        ws2 = SimpleNamespace(repository="owner/other", repo_dir=repo2)
        resolver = lambda repo, source_dir=None: ws1 if repo == "owner/research" else ws2
        with patch.object(research_loop, "resolve_repository_workspace", side_effect=resolver):
            with patch.dict(os.environ, {ENV_CAMPAIGN: os.pathsep.join([str(self.file), str(file2)])}):
                multi = configured_loop(goal_service=self.goals, planner=self.planner)
            self.assertIsInstance(multi, MultiResearchLoop)
            self.assertEqual([loop.config["campaign_id"] for loop in multi.loops], ["campaign", "campaign2"])
            with patch.dict(os.environ, {ENV_CAMPAIGN: os.pathsep.join([str(self.file), str(file_dup)])}):
                with self.assertRaisesRegex(ValueError, "duplicate repository"):
                    configured_loop(goal_service=self.goals, planner=self.planner)
            # Same campaign_id, other repository and state directory: goal keys and broker
            # job ids would collide, so the group is refused.
            cfg_same_id = dict(cfg2, campaign_id=self.config["campaign_id"],
                               state_dir=str(self.root / "other-state"))
            file_same_id = self.root / "campaign_same_id.json"
            write_json(file_same_id, cfg_same_id)
            with patch.dict(os.environ, {ENV_CAMPAIGN: os.pathsep.join([str(self.file), str(file_same_id)])}):
                with self.assertRaisesRegex(ValueError, "duplicate campaign_id"):
                    configured_loop(goal_service=self.goals, planner=self.planner)


if __name__ == "__main__":
    unittest.main()
