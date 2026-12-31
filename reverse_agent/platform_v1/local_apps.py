"""Host-owned starting point and passive checks for single-file desktop web tools."""
from __future__ import annotations

import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from .local_versions import _delivery_receipt, _passed_checks, _saved_version
from .repository_workspace import (RepositoryWorkspaceError, git_identity_environment, load_project_workspaces,
                                   desktop_repository_id, register_desktop_project, _REGISTRY_LOCK)
from .workspace_drift import _base_entries, _git_bytes

APP_PROFILE = "offline_html"
APP_INSTRUCTION = (
    "Deliver a single, self-contained offline web app in index.html at the repository root. "
    "Use Simplified Chinese for the UI. Keep CSS and ordinary JavaScript inline. "
    "Do not add other files, dependencies, imports, network access, navigation, external scripts or downloads. "
    "Read user files only when selected. Keep earlier features unless the user changes them. "
    "Check the behavior with local examples. Do not commit or publish."
)


def app_seed(root: Path, repository: str) -> str:
    """The host keeps the initial checkout empty. Delivered versions live on separate refs."""
    try:
        git = root / ".git"
        if (root.resolve() != root or desktop_repository_id(root) != repository
                or not git.is_dir() or git.resolve() != git or (git / "commondir").exists()
                or any(child != git for child in root.iterdir())):
            raise RepositoryWorkspaceError("app_location_invalid")
        head, parents, message = _git_bytes(root, "log", "-1", "--format=%H%n%P%n%s", "HEAD").decode().splitlines()
        if (parents or message != "New local app " + root.name or not re.fullmatch("[0-9a-f]{40}", head)
                or _git_bytes(root, "symbolic-ref", "HEAD").strip() != b"refs/heads/main"
                or _git_bytes(root, "ls-tree", head) or _git_bytes(root, "ls-files")
                or _git_bytes(root, "remote")):
            raise RepositoryWorkspaceError("app_location_invalid")
        return head
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise RepositoryWorkspaceError("app_location_invalid") from exc


def app_catalog_history(store) -> dict[str, tuple[str, bool]]:
    """Batch offline identities independently of the visible goal page. Never infer a usable save."""
    with store._lock:
        rows = store._conn.execute("""
            WITH history AS (
                SELECT repository FROM platform_goals
                WHERE repository LIKE 'local/nerelan-app-%' AND status NOT IN ('DRAFT','PLANNED','APPROVED')
                UNION SELECT g.repository FROM platform_goals g
                JOIN platform_local_goal_sources s ON s.goal_id = g.id
                UNION SELECT g.repository FROM platform_goals g
                JOIN platform_goal_task_links l ON l.goal_id = g.id
                WHERE g.repository LIKE 'local/nerelan-app-%'
                UNION SELECT t.repository FROM tasks t JOIN task_evidence e ON e.task_id = t.id
                WHERE e.category = 'LocalDelivery' AND t.repository LIKE 'local/nerelan-app-%'
            ), labels AS (
                SELECT repository, substr(title,1,64) AS title FROM platform_goals WHERE rowid IN
                (SELECT min(rowid) FROM platform_goals WHERE repository LIKE 'local/nerelan-app-%' GROUP BY repository)
            )
            SELECT l.repository, l.title, h.repository IS NOT NULL
            FROM labels l LEFT JOIN history h ON l.repository = h.repository
            UNION ALL SELECT repository, '', 1 FROM history WHERE repository NOT IN (SELECT repository FROM labels)
        """)
        return {repo: (title, bool(started)) for repo, title, started in rows}


def create_app(registry: Path, operation: str):
    """A retry after a lost reply must find the same project, never reinitialize it."""
    if not isinstance(operation, str) or not re.fullmatch(r"[a-zA-Z0-9_.:-]{8,160}", operation):
        raise RepositoryWorkspaceError("app_request_invalid")
    key = hashlib.sha256(operation.encode()).hexdigest()[:24]
    parent = registry.parent / "apps"
    root = parent / ("nerelan-app-" + key)
    with _REGISTRY_LOCK:
        try:
            parent.mkdir(exist_ok=True, parents=True)
            if parent.resolve() != parent or root.resolve() != root:
                raise RepositoryWorkspaceError("app_location_invalid")
            identity = desktop_repository_id(root)
            matches = [p for p in load_project_workspaces(registry).values()
                       if p.repository == identity or p.repo_dir.resolve() == root]
            if matches:
                prior = matches[0]
                if (len(matches) != 1 or prior.repository != identity or prior.repo_dir != root
                        or prior.mode != "local" or prior.validation_profile != APP_PROFILE
                        or prior.default_branch != "main"):
                    raise RepositoryWorkspaceError("app_location_invalid")
            if matches or root.exists():
                # A lost response or an interruption between rename and registration.
                app_seed(root, identity)
            else:
                with tempfile.TemporaryDirectory(dir=parent) as tmp:
                    seed = Path(tmp) / "project"
                    seed.mkdir()
                    for cmd in (["init", "--template=", "-b", "main", "."],
                                ["-c", "user.name=Nerelan", "-c", "user.email=local@nerelan.invalid",
                                 "commit", "--allow-empty", "--no-gpg-sign", "-m", "New local app " + root.name]):
                        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *cmd], cwd=seed,
                                       env=git_identity_environment(), check=True, timeout=15, capture_output=True,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    seed.rename(root)
            return register_desktop_project(registry, str(root), APP_PROFILE)
        except (OSError, subprocess.SubprocessError) as exc:
            raise RepositoryWorkspaceError("app_create_failed") from exc


class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.body = False
        self.content = False
        self.scripts = []
        self.script = False

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "body":
            self.body = True
        if self.body and tag not in {"script", "style", "body"}:
            self.content = True
        if tag in {"base", "iframe", "object", "embed"} or any(
            name in {"src", "srcset", "poster", "action", "href"} and value and not value.startswith(("#", "data:"))
            for name, value in attrs
        ) or (tag == "meta" and (values.get("http-equiv") or "").lower() == "refresh"):
            raise ValueError("external resource")
        if tag == "script":
            self.script = True
            if (values.get("type") or "").lower() not in {"", "text/javascript", "application/javascript"}:
                raise ValueError("classic scripts only")

    def handle_endtag(self, tag):
        if tag == "script":
            self.script = False

    def handle_data(self, data):
        if self.script:
            self.scripts.append(data)
        elif self.body and data.strip():
            self.content = True


def _page(repo: Path, revision: str) -> str:
    entries = _base_entries(repo, revision)
    if len(entries) != 1 or entries[0].path != "index.html" or entries[0].mode not in ("100644", "100755"):
        raise ValueError("expected one index.html")
    content = _git_bytes(repo, "cat-file", "blob", entries[0].object_id)
    if not 0 < len(content) <= 1024 * 1024:
        raise ValueError("page size")
    return content.decode("utf-8-sig")


def check_app(root: Path, head: str) -> tuple[int, str, str, str]:
    """Check structure and syntax without executing project scripts on the host."""
    from reverse_agent.executor_neutral.core import _snapshot_workspace
    from .run_store import TaskStoreError
    try:
        _, tree, _, hygiene = _snapshot_workspace(root, head)
        if hygiene["exit_code"]:
            return 1, "", "项目文件格式检查未通过。", ""
        page = _Page()
        page.feed(_page(root, tree))
        page.close()
        if not page.body or not page.content or page.script:
            return 1, "", "网页缺少可显示的内容，或脚本没有写完。", ""
        if page.scripts:
            node = shutil.which("node")
            if not node:
                return 1, "", "无法找到用于检查页面脚本的 Node.js。", ""
            # A browser parses each classic script separately. Compile, never run, the page code.
            parse = ("const {Script}=require('node:vm');"
                     "for (const source of JSON.parse(require('node:fs').readFileSync(0,'utf8'))) new Script(source);")
            subprocess.run([node, "-e", parse], input=json.dumps(page.scripts).encode("utf-8"),
                           env={k: v for k, v in os.environ.items() if not k.upper().startswith("NODE_")},
                           capture_output=True, timeout=10, check=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return 0, "页面结构和脚本语法检查通过，请打开试用。", "", tree
    except subprocess.SubprocessError:
        return 1, "", "页面脚本没有通过语法检查。", ""
    except (ValueError, OSError, RuntimeError, TaskStoreError):
        return 1, "", "请把页面、样式和脚本放在一个不超过 1 MB 的离线 index.html 文件中。", ""


def preview_app(task, registry: Path) -> dict:
    try:
        repo, sha = _saved_version(task, registry, "saved")
        entry = load_project_workspaces(registry).get(task.repository)
        if not entry or entry.validation_profile != APP_PROFILE or entry.repo_dir.resolve() != repo:
            raise RepositoryWorkspaceError("app_preview_unavailable")
        if not _passed_checks(_delivery_receipt(task)):
            raise RepositoryWorkspaceError("local_trial_unverified")
        return {"task_id": task.id, "commit_sha": sha, "html": _page(repo, sha)}
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        raise RepositoryWorkspaceError("app_preview_unavailable") from exc


def trial_app(repo: Path, tree: str, request: str) -> tuple[dict, ...]:
    """Give the trusted runner the exact candidate, never a mutable path or a client-supplied script."""
    from .trusted_client import client_environment

    runner = Path(__file__).resolve().parents[2] / "frontend" / "nerelan-offline-trial.mjs"
    try:
        payload = json.dumps({"html": _page(repo, tree), "request": request}, ensure_ascii=False)
        result = subprocess.run([shutil.which("node") or "node", str(runner)], cwd=runner.parent,
                                input=payload.encode("utf-8"), env=client_environment(), capture_output=True,
                                check=True, timeout=45, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        rows = json.loads(result.stdout)
        if (isinstance(rows, list) and 0 < len(rows) <= 20 and all(
                isinstance(row, dict) and row.get("state") in ("passed", "failed", "untested")
                and all(isinstance(row.get(k), str) and 0 < len(row[k]) <= 240 for k in ("name", "detail"))
                for row in rows)):
            return tuple(rows)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return ({"state": "untested", "name": "打开网页", "detail": "未能在后台打开网页，请检查本机浏览器后重试。"},)
