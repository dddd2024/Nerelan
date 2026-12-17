"""One-shot native dialog. Only the host can select a folder and a delivery check."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys


def choose_local_project() -> tuple[str, str] | None:
    # Tk owns its main thread and cannot outlive a timed-out request.
    from .repository_workspace import RepositoryWorkspaceError
    from .trusted_client import client_environment

    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve())],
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

    def browse() -> None:
        picked = filedialog.askdirectory(parent=window, title="选择已有 Git 项目的根目录", mustexist=True)
        if picked:
            folder.set(picked)

    def confirm() -> None:
        nonlocal selection
        if folder.get().strip():
            selection = folder.get().strip(), check.get()
            window.destroy()

    ttk.Label(panel, text="项目文件夹（已有提交的 Git 根目录）").grid(columnspan=2, sticky="w")
    entry = ttk.Entry(panel, textvariable=folder, width=52)
    entry.grid(row=1, column=0, sticky="ew", pady=8)
    ttk.Button(panel, text="浏览…", command=browse).grid(row=1, column=1, padx=(8, 0))
    ttk.Label(panel, text="本地交付前检查").grid(columnspan=2, sticky="w", pady=(8, 4))
    for caption, key in [("沿用已有检查，未配置时先登记、暂不交付", ""),
                         ("运行项目根目录的 Python 测试（pytest）", "python_pytest"),
                         ("运行根目录的 npm test（node --test 或 vitest run）", "npm_test")]:
        ttk.Radiobutton(panel, text=caption, value=key, variable=check).grid(columnspan=2, sticky="w", pady=2)
    ttk.Label(panel, text="请只选择你信任的项目。交付时会运行项目中的测试代码。\n选择项目不会开始任务，也不会覆盖已有检查。").grid(
        columnspan=2, sticky="w", pady=(10, 16))
    actions = ttk.Frame(panel)
    actions.grid(columnspan=2, sticky="e")
    ttk.Button(actions, text="取消", command=window.destroy).pack(side="left", padx=8)
    save = ttk.Button(actions, text="选用项目", command=confirm, state="disabled")
    save.pack(side="left")
    folder.trace_add("write", lambda *_: save.configure(state="normal" if folder.get().strip() else "disabled"))
    window.bind("<Escape>", lambda _: window.destroy())
    window.lift()
    entry.focus_set()
    window.mainloop()
    return selection


if __name__ == "__main__":
    print(json.dumps(_dialog()))
