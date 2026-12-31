"""Offline Windows daily installation. Install a reviewed copy in Windows/tools.

The supervisor admits a verified merge explicitly. Opening the app never fetches,
checks out main, admits code, stops a process or changes the task database.
"""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
PORTS = (4517, 9266, 9265)
SHA = re.compile(r"[0-9a-f]{40}")


class Refused(Exception):
    pass


def require(ok, message):
    if not ok:
        raise Refused(message)


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf8") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def environment(root):
    # Never inherit a production data path, authority override or Vite endpoint.
    safe = ("PATH PATHEXT SYSTEMDRIVE SYSTEMROOT WINDIR COMSPEC PROGRAMDATA PROGRAMFILES "
            "PROGRAMFILES(X86) PROGRAMW6432 COMMONPROGRAMFILES COMMONPROGRAMFILES(X86) "
            "COMMONPROGRAMW6432 USERNAME USERDOMAIN USERPROFILE HOME HOMEDRIVE HOMEPATH "
            "APPDATA TEMP TMP PSMODULEPATH PROCESSOR_ARCHITECTURE NUMBER_OF_PROCESSORS OS "
            "COMPUTERNAME LANG LC_ALL CODEX_HOME").split()
    env = {k: v for k, v in os.environ.items() if k.upper() in safe}
    env.update(LOCALAPPDATA=str(root / "appdata"), REVERSE_AGENT_TASK_DB_DIR=str(root / "state"),
               REVERSE_AGENT_RUNTIME_DIR=str(root / "runtime"), REVERSE_AGENT_ROUTING_PROBES="0",
               PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", GIT_TERMINAL_PROMPT="0")
    return env


@contextmanager
def exclusive(root):
    import msvcrt
    with (root / "daily.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise Refused("日常版正在打开或切换，请稍后再试。") from None
        yield


def idle(db):
    for table, clause in (
        ("tasks", "status NOT IN ('READY_FOR_REVIEW','READY_FOR_REVIEW_FIXTURE','FAILED',"
                  "'BLOCKED','CANCELLED','INTERRUPTED')"),
        ("platform_autonomous_windows", "status='ACTIVE'"),
        ("platform_coordinator_claims", "status='ACTIVE'"),
    ):
        require(not db.execute(f"SELECT 1 FROM {table} WHERE {clause} LIMIT 1").fetchone(),
                "还有任务、执行窗口或领取记录未结束。请在日常版中确认后再切换。")


def stopped_receipt(record, repo):
    # Both dev-down and the dev-up failure path retain the Windows job
    # diagnostics. Startup can fail before the frontend group exists.
    if record.get("repo_dir") != str(repo) or record.get("source_dir") != str(repo):
        return False
    children = record.get("children")
    if not isinstance(children, list) or len(children) not in (1, 2):
        return False
    for child, name in zip(children, ("combined-trusted-host", "frontend-vite")):
        proof = child.get("stop_diagnostics") or {}
        job, pid = child.get("job_name"), child.get("pid")
        if not (child.get("name") == name and child.get("wrapped") is True
                and type(pid) is int and pid > 0 and isinstance(job, str)
                and re.fullmatch(rf"Local\\Nerelan-devup-{pid}-[0-9]+-[0-9a-f]{{32}}", job)
                and child.get("outcome") in ("stopped", "already_exited")
                and proof.get("stop_method") == "windows_job" and proof.get("job_name") == job
                and proof.get("root_pid") == pid and child.get("start_time")
                and proof.get("root_start_time") == child["start_time"]
                and proof.get("completed") is True and not proof.get("error")
                and type(proof.get("active_remaining")) is int and proof["active_remaining"] == 0):
            return False
    return True


class Daily:
    def __init__(self, root):
        self.root = root.resolve()
        self.repo = self.root / "Nerelan"
        self.state = self.root / "state"
        self.db = self.state / "tasks.sqlite3"
        self.record = self.root / "daily.json"
        self.runtime = self.repo / ".platform_v1_runtime" / "devup_pids.json"
        self.env = environment(self.root)
        require(self.db.is_file() and self.db.stat().st_size > 0 and (self.repo / ".git").is_file()
                and all(p.resolve() == p for p in (self.repo, self.state, self.db, self.runtime, self.record,
                    self.root / "backups", self.root / "appdata", self.root / "runtime", self.root / "logs")),
                "找不到独立的日常版工作树或原任务库。已停止，避免打开空历史。")

    def git(self, *args):
        result = subprocess.run(["git", "--no-optional-locks", "-c", "core.hooksPath=/dev/null",
                                 "-c", "core.fsmonitor=false", *args], env=self.env, cwd=self.repo,
                                capture_output=True, timeout=45,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        require(result.returncode == 0, "无法核对或切换日常版代码。请检查 Git、工作目录和磁盘空间。")
        return result.stdout.decode("utf8").strip()

    def checkout(self):
        # Porcelain v2 binds detached-HEAD identity and cleanliness in one
        # observation. Cross-check the revision with the exact worktree root.
        root, sha = self.git("rev-parse", "--show-toplevel", "--verify", "HEAD").splitlines()
        status = self.git("status", "--porcelain=v2", "--branch", "--untracked-files=normal")
        require(Path(root).resolve() == self.repo and SHA.fullmatch(sha)
                and status.splitlines() == [f"# branch.oid {sha}", "# branch.head (detached)"],
                "日常版目录有改动或已切换到开发分支。为保护文件，未覆盖任何内容。")
        return sha

    def catalog(self):
        data = read(self.record)
        versions = data["accepted"]
        require(isinstance(versions, list) and versions and all(
            isinstance(v, str) and SHA.fullmatch(v) for v in versions)
            and len(set(versions)) == len(versions) and data["selected"] in versions,
            "日常版验收记录无效。请保留原目录，恢复已核对的版本清单。")
        return data

    def register(self, receipt, verified):
        """Operator-only admission from the local Windows acceptance receipt."""
        r = read(receipt)
        sha = r["merge"]
        require(SHA.fullmatch(verified) and sha == verified and SHA.fullmatch(r["head"])
                and type(r["pr"]) is int and r["pr"] > 0 and isinstance(r["independentReview"], list)
                and any(re.fullmatch(rf"https://github.com/dddd2024/Nerelan/pull/{r['pr']}#(?:issuecomment-|pullrequestreview-)\d+", link)
                        for link in r["independentReview"])
                and all(c["result"] == "SUCCESS" for c in r["checks"])
                and {"baseline", "state-gate", "landing-state-gate"} <= {c["name"] for c in r["checks"]},
                "需要已独审并通过门禁的完整合并记录。")
        require(self.git("merge-base", sha, "origin/main") == sha
                and self.git("rev-parse", sha + "^2") == r["head"]
                and self.git("rev-parse", sha + "^{tree}") == r["tree"]
                == self.git("rev-parse", r["head"] + "^{tree}"), "验收记录与已获取的主线不一致。")
        data = self.catalog() if self.record.exists() else {"selected": sha, "accepted": []}
        require(self.checkout() == data["selected"], "登记前请核对已选版本。")
        if sha not in data["accepted"]:
            require(not data["accepted"] or self.git("merge-base", data["accepted"][-1], sha) == data["accepted"][-1],
                    "版本顺序不一致。")
            require(not self.git("diff", "--name-only", data["selected"], sha, "--", "pyproject.toml",
                                 "frontend/package.json", "frontend/package-lock.json"),
                    "依赖版本不同，请先独立安装和验证新版。")
            self.stop_idle(data)
            data["accepted"].append(sha)
            atomic(self.record, data)

    def running(self, sha, *, reveal=False):
        from concurrent.futures import ThreadPoolExecutor

        def listening(port):
            with socket.socket() as s:
                s.settimeout(0.2)
                return s.connect_ex(("127.0.0.1", port)) == 0

        with ThreadPoolExecutor(max_workers=len(PORTS)) as pool:
            connected = list(pool.map(listening, PORTS))
        if not any(connected):
            return None
        require(all(connected), "日常版端口只部分可用。已保留现有服务，请核对后台状态。")
        record = read(self.runtime)
        meta = read(self.state / "trusted_host_meta.json")
        urls = ["http://127.0.0.1:" + str(p) for p in PORTS]
        require(not record.get("stopped_at") and record["checkout_tracked_clean_at_start"] is True
                and record["client_metadata_external"] is True
                and Path(record["repo_dir"]).resolve() == Path(record["source_dir"]).resolve() == self.repo
                and record["checkout_revision_at_start"] == sha
                == meta["execution_authority_sha"] == meta["planning_sha"]
                and record["client_reopen_id"] and record["client_reopen_id"] == meta["client_reopen_id"]
                and [record["metadata"][k] for k in ("frontend_url", "task_api_url", "model_control_url")] == urls
                and [meta["task_api_url"], meta["model_control_url"]] == urls[1:],
                "运行版本或数据目录不匹配。未复用或停止原服务。")
        if reveal and meta.get("client_ui_ready") and type(meta.get("client_process_pid")) is int:
            self.verify_listeners(meta["client_process_pid"])
        else:
            self.verify_listeners()
        return meta

    def verify_listeners(self, reveal_client=0):
        checked = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                                  "-File", str(Path(__file__).with_name("Nerelan-start.ps1")), "-VerifyListeners",
                                  "-RevealClient", str(reveal_client)],
                                 cwd=self.repo, env=self.env, capture_output=True, timeout=30,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        require(checked.returncode == 0, "无法确认端口属于日常版。未复用或停止其他服务。")

    def status(self):
        data = self.catalog()
        sha = data["selected"]
        require(self.checkout() == sha, "检出版本与已选版本不同。请核对日常版目录，未启动其他版本。")
        return {**data, "running": sha if self.running(sha) else None}

    def service(self, action, sha, latest):
        args = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                str(self.repo / f"dev-{action}.ps1"), "-RepoDir", str(self.repo)]
        if action == "up":
            args += ["-OpenOnly", "-FrontendPort", str(PORTS[0]), "-TaskApiPort", str(PORTS[1]),
                     "-ModelControlPort", str(PORTS[2])]
        env = dict(self.env, VITE_NERELAN_DAILY_SHA=sha, NERELAN_DAILY_LATEST=latest)
        log = self.root / "logs" / "daily.log"
        log.parent.mkdir(exist_ok=True)
        with log.open("ab") as f:
            result = subprocess.run(args, cwd=self.repo, env=env, stdout=f, stderr=subprocess.STDOUT,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        require(result.returncode == 0, f"日常版服务操作未完成。请保留现有进程，查看 {log}。")

    def open(self):
        data = self.status()
        require((self.repo / "frontend/node_modules/.bin/vite.cmd").is_file(), "前端依赖不完整，未启动。")
        with closing(self.database()) as db:
            db.execute("SELECT 1 FROM tasks LIMIT 1")
            db.execute("SELECT 1 FROM platform_goals LIMIT 1")
        self.service("up", data["selected"], data["accepted"][-1])
        meta = self.running(data["selected"], reveal=bool(data["running"]))
        require(meta and meta.get("client_ui_ready") and self.checkout() == data["selected"],
                "未能核对客户端与后台版本。请勿开始任务。")

    def database(self):
        return sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True, timeout=3)

    def backup(self, sha):
        folder = self.root / "backups" / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ-") + sha[:8])
        folder.mkdir(parents=True)
        with closing(self.database()) as source, closing(sqlite3.connect(folder / "tasks.sqlite3")) as dest:
            idle(source)
            source.backup(dest)
            require(dest.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "任务历史备份检查失败。")
        for path in (self.record, self.state / "project_workspaces.json", self.state / "model_setup_state.json"):
            if path.exists():
                require(path.resolve() == path, "配置文件位置不一致。")
                shutil.copy2(path, folder / path.name)
        return folder

    def stopped(self, sha):
        if self.running(sha):
            return False
        if not self.runtime.exists():
            return True
        return stopped_receipt(read(self.runtime), self.repo)

    def stop_idle(self, data):
        old = data["selected"]
        with closing(self.database()) as db:
            idle(db)
        meta = self.running(old)
        if meta:
            require(meta["client_ui_ready"] is False and not meta["client_process_pid"],
                    "请先关闭日常版窗口，任务结束后再切换。")
            self.service("down", old, data["accepted"][-1])
        require(self.stopped(old), "后台未确认停止。请正常打开并关闭日常版后重试。")

    def switch(self, target):
        data = self.catalog()
        old = data["selected"]
        require(target in data["accepted"] and target != old and self.checkout() == old, "请选择已验收的其他版本。")
        self.stop_idle(data)
        self.backup(old)
        require(self.checkout() == old and self.stopped(old), "原目录或服务状态已变，未切换。")
        self.git("switch", "--detach", "--no-overwrite-ignore", target)
        try:
            require(self.checkout() == target, "切换后的版本核对失败。")
            atomic(self.record, {**data, "selected": target})
            self.open()
        except Exception:
            # A live or ambiguous stack must never have its source switched beneath it.
            if self.checkout() == target and self.stopped(target):
                self.git("switch", "--detach", "--no-overwrite-ignore", old)
                atomic(self.record, data)
                raise Refused("新版未能启动，已回到原程序版本。历史保留，请重新打开日常版。") from None
            raise


def action(daily, target=None):
    with exclusive(daily.root):
        if target:
            daily.switch(target)
        else:
            daily.open()


def main():
    parser = argparse.ArgumentParser()
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--manage", action="store_true")
    options.add_argument("--status", action="store_true")
    options.add_argument("--register", type=Path, help="Operator admission receipt, never a latest-main lookup")
    parser.add_argument("--windows-verified", help="Exact merge explicitly accepted in Windows testing")
    args = parser.parse_args()
    daily = Daily(ROOT)
    if args.status:
        print(json.dumps(daily.status()))
    elif args.register:
        with exclusive(ROOT):
            daily.register(args.register, args.windows_verified or "")
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from NerelanDailyWindow import show
        show(daily, args.manage, action, Refused)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        message = str(exc) if isinstance(exc, Refused) else "无法核对日常版安装或数据。请检查版本记录和本机日志。"
        if "--register" in sys.argv or "--status" in sys.argv:
            sys.exit(message)
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, message, "Nerelan 日常版", 0x10)
        sys.exit(1)
