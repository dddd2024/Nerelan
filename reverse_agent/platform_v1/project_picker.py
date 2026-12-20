"""One-shot native dialog. Only the host can select a folder and a delivery check."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys


def choose_local_project() -> tuple[str, str] | None:
    return _pick("project")


def choose_version_destination(version: str) -> str | None:
    choice = _pick(version)
    return choice[0] if choice else None


def confirm_trial(repo: str, version: str, launcher: str) -> bool:
    return bool(_pick("try", repo, version, launcher))


def _pick(mode: str, *details: str) -> tuple[str, str] | None:
    # Tk owns its main thread and cannot outlive a timed-out request.
    from .repository_workspace import RepositoryWorkspaceError
    from .trusted_client import client_environment

    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve()), mode, *details],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=client_environment(), timeout=180, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        choice = json.loads(result.stdout)
        if choice is None:
            return None
        if isinstance(choice, list) and len(choice) == 2 and all(isinstance(v, str) for v in choice):
            return choice[0], choice[1]
    except subprocess.TimeoutExpired as exc:
        raise RepositoryWorkspaceError("project_picker_timeout") from exc
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise RepositoryWorkspaceError("project_picker_unavailable") from exc
    raise RepositoryWorkspaceError("project_picker_unavailable")


def suggest_check(folder: str) -> str:
    """Inspect conventional filenames and a supported npm script, without running the project."""
    root = Path(folder)
    if not folder or not root.is_absolute() or not root.is_dir():
        return ""
    python = any(p.is_file() for directory in (root, root / "tests")
                 for pattern in ("test_*.py", "*_test.py") for p in directory.glob(pattern))
    package = root / "package.json"
    npm = False
    if package.is_file() and not package.is_symlink() and package.stat().st_size <= 1_048_576:
        data = json.loads(package.read_text(encoding="utf-8-sig"))
        scripts = data.get("scripts") if isinstance(data, dict) else None
        npm = (isinstance(scripts, dict) and scripts.get("test") in ("node --test", "vitest run")
               and not scripts.get("pretest") and not scripts.get("posttest"))
    if python == npm:
        return ""
    return "python_pytest" if python else "npm_test"


def _git_output(folder: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(folder), *args],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", timeout=10, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


EMPTY_TREE_OID = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def _ensure_git_ready(folder: str, parent) -> bool:
    """Confirm and initialize a Git boundary for a non-Git folder without staging or committing user files."""
    from tkinter import messagebox

    root = Path(folder).resolve()
    toplevel = _git_output(root, "rev-parse", "--show-toplevel")
    if toplevel:
        try:
            top_path = Path(toplevel).resolve()
        except OSError:
            top_path = None
        if top_path is None:
            messagebox.showerror("Nerelan · 无法读取项目", "无法确认该文件夹的 Git 根目录，请重试。", parent=parent)
            return False
        if top_path != root:
            messagebox.showwarning(
                "Nerelan · 请选择仓库根目录",
                f"该文件夹位于已有 Git 仓库内部，请直接选择仓库根目录：\n{top_path}",
                parent=parent,
            )
            return False
        if _git_output(root, "rev-parse", "--verify", "HEAD^{commit}") is not None:
            return True
        is_repo_root = True
    else:
        if (root / ".git").exists():
            messagebox.showerror(
                "Nerelan · 无法读取 Git 仓库",
                "检测到 .git 目录，但当前无法读取该仓库状态（请检查权限或 Git safe.directory 设置）。",
                parent=parent,
            )
            return False
        is_repo_root = False

    prompt = (
        "该 Git 仓库尚未创建首个提交。\n是否创建一个空初始提交（不会提交你已暂存或现有的任何文件）？"
        if is_repo_root
        else "该文件夹尚未启用 Git 版本记录。\n是否在这里初始化 Git 并创建空初始提交（不会提交你的现有文件）？\n\n选择“否”仍会选中该文件夹，且不会向原目录写入 .git。"
    )
    confirmed = messagebox.askyesno(
        "Nerelan · 初始化项目",
        prompt,
        default="no",
        parent=parent,
    )
    if not confirmed:
        # For non-Git folders, keep selection in directory mode without writing .git.
        # Unborn Git repos still require an initial commit before registering as local.
        return not is_repo_root
    if not is_repo_root and _git_output(root, "init") is None:
        messagebox.showerror("Nerelan · 初始化失败", "无法在此文件夹执行 git init，请检查目录权限。", parent=parent)
        return False
    # Use commit-tree with the empty tree so already-staged files in index are never committed.
    empty_commit = _git_output(
        root, "-c", "user.name=Nerelan", "-c", "user.email=nerelan@local", "-c", "commit.gpgsign=false",
        "commit-tree", EMPTY_TREE_OID, "-m", "chore: initialize Nerelan project",
    )
    if not empty_commit or _git_output(root, "update-ref", "HEAD", empty_commit) is None:
        messagebox.showerror("Nerelan · 初始化失败", "无法创建空初始提交，请检查 Git 配置或目录权限。", parent=parent)
        return False
    return True


def _dialog() -> tuple[str, str] | None:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        picked = filedialog.askdirectory(
            parent=root,
            mustexist=True,
            title="Nerelan · 选择项目文件夹",
        )
        if not picked:
            return None
        if not _ensure_git_ready(picked, root):
            return None
        try:
            detected = suggest_check(picked)
        except (OSError, ValueError):
            detected = ""
        return picked, detected
    finally:
        root.destroy()


def _destination(version: str) -> tuple[str, str] | None:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    label = "所选版本" if version == "saved" else "改动前的版本"
    try:
        picked = filedialog.askdirectory(parent=root, mustexist=True, title=f"Nerelan · 选择保存{label}的位置（会新建文件夹）")
        return (picked, "") if picked else None
    finally:
        root.destroy()


def _confirm_trial(repo: str, version: str, launcher: str):
    import tkinter as tk
    from tkinter import messagebox

    root = tk.Tk()
    root.withdraw()
    try:
        trusted = messagebox.askyesno("Nerelan · 打开试用",
            f"要运行刚保存的 {launcher} 吗？\n\n项目：{repo}\n版本：{version}\n\n"
            "程序会从独立副本启动，但能以你的权限读写本机文件和访问网络。只运行你信任的项目。",
            default="no", parent=root)
        return ("confirmed", "") if trusted else None
    finally:
        root.destroy()


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "project"
    if mode == "try":
        print(json.dumps(_confirm_trial(*sys.argv[2:])))
    else:
        print(json.dumps(_destination(mode) if mode in {"saved", "original"} else _dialog()))
