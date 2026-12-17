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


def _dialog() -> tuple[str, str] | None:
    import tkinter as tk
    from tkinter import filedialog, ttk

    window = tk.Tk()
    window.title("Nerelan · 选择本地项目")
    window.resizable(True, False)
    window.columnconfigure(0, weight=1)
    panel = ttk.Frame(window, padding=20)
    panel.grid(sticky="ew")
    panel.columnconfigure(0, weight=1)
    folder = tk.StringVar()
    check = tk.StringVar()
    selection = None
    hint = tk.StringVar()

    def browse() -> None:
        picked = filedialog.askdirectory(parent=window, title="选择包含整个项目的顶层文件夹", mustexist=True)
        if picked:
            folder.set(picked)

    def suggest() -> None:
        try:
            choice = suggest_check(folder.get().strip())
        except (OSError, ValueError):
            choice = ""
        if choice:
            check.set(choice)
            hint.set("已根据文件选好一项检查。请确认后再选用项目。")
        else:
            hint.set("无法确定用哪一种。可保留原选项，稍后再设置。")

    def confirm() -> None:
        nonlocal selection
        if folder.get().strip():
            selection = folder.get().strip(), check.get()
            window.destroy()

    ttk.Label(panel, text="选择整个项目的文件夹（需要用 Git 保存过至少一个版本）").grid(columnspan=2, sticky="w")
    entry = ttk.Entry(panel, textvariable=folder, width=52)
    entry.grid(row=1, column=0, sticky="ew", pady=8)
    ttk.Button(panel, text="浏览…", command=browse).grid(row=1, column=1, padx=(8, 0))
    ttk.Label(panel, text="保存结果前，怎么检查改动？").grid(row=2, column=0, sticky="w", pady=(8, 4))
    ttk.Button(panel, text="帮我判断", command=suggest).grid(row=2, column=1, padx=(8, 0))
    ttk.Label(panel, textvariable=hint).grid(columnspan=2, sticky="w")
    for caption, key in [("沿用现有设置，没有就暂时跳过", ""),
                         ("使用项目自带的 Python 检查（pytest）", "python_pytest"),
                         ("使用项目自带的网页或脚本检查（npm test）", "npm_test")]:
        ttk.Radiobutton(panel, text=caption, value=key, variable=check).grid(columnspan=2, sticky="w", pady=2)
    ttk.Label(panel, text="只选你信任的项目，检查时会运行其中的代码。\n暂时跳过也能开始，保存成果前需回来选好检查。\n选择项目不会开始任务，也不会覆盖已有检查。").grid(
        columnspan=2, sticky="w", pady=(10, 16))
    actions = ttk.Frame(panel)
    actions.grid(columnspan=2, sticky="e")
    ttk.Button(actions, text="取消", command=window.destroy).pack(side="left", padx=8)
    save = ttk.Button(actions, text="选用项目", command=confirm, state="disabled")
    save.pack(side="left")
    def folder_changed(*_):
        check.set("")
        hint.set("")
        save.configure(state="normal" if folder.get().strip() else "disabled")

    folder.trace_add("write", folder_changed)
    window.bind("<Escape>", lambda _: window.destroy())
    window.lift()
    entry.focus_set()
    window.mainloop()
    return selection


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
