"""Local-only controls. The browser has no checkout or process authority."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor


def version_choices(accepted, selected):
    """Keep the latest and the selection in view, without reordering the catalog."""
    latest = accepted[-1]
    position = accepted.index(selected)
    rows = []
    for index in reversed(range(len(accepted))):
        sha = accepted[index]
        role = "最新已验收" if sha == latest else "历史版本"
        label = "打开日常版" if sha == selected else (
            "使用最新已验收版" if sha == latest else "回滚并打开" if index < position else "切换并打开")
        if sha == selected:
            role += "      · 已选"
        rows.append((sha, role, label))
    if latest != selected:
        rows.insert(1, rows.pop(len(accepted) - 1 - position))
    return rows


def show(daily, manage, action, refused):
    import tkinter as tk
    from tkinter import messagebox, ttk

    root = tk.Tk()
    root.withdraw()
    root.title("Nerelan 日常版" + (" · 版本管理" if manage else ""))
    root.resizable(False, False)
    icon = daily.repo / "assets/windows/nerelan.ico"
    if icon.is_file():
        root.iconbitmap(str(icon))
    root.configure(bg="#faf9f5")
    panel = tk.Frame(root, bg="#faf9f5", padx=26, pady=22)
    panel.pack(fill="both")

    def line(text="", size=10, color="#58564f", bold=False):
        label = tk.Label(panel, text=text, bg="#faf9f5", fg=color, anchor="w", justify="left",
                         font=("Microsoft YaHei UI", size, "bold" if bold else "normal"))
        label.pack(fill="x", pady=3)
        return label

    line("NERELAN    /    WINDOWS", 9, "#895116", True)
    title = line("核对日常版…" if not manage else "日常版管理", 16, "#28251f", True)
    detail = line("正在检查程序和任务历史")
    bar = ttk.Progressbar(panel, mode="indeterminate", length=448)
    bar.pack(fill="x", pady=12)
    bar.start(18)
    root.update_idletasks()
    root.geometry(f"+{max(0, (root.winfo_screenwidth()-root.winfo_reqwidth())//2)}"
                  f"+{max(0, (root.winfo_screenheight()-(435 if manage else 190))//2)}")
    root.deiconify()
    root.protocol("WM_DELETE_WINDOW", lambda: None)
    error = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        def run(target=None):
            root.protocol("WM_DELETE_WINDOW", lambda: None)
            if manage:
                choices.pack_forget()
            title.configure(text="切换程序并核对历史…" if target else "正在打开日常版…")
            bar.pack(fill="x", pady=12)
            bar.start(18)
            await_result(pool.submit(action, daily, target), lambda _: root.destroy())

        def display(status):
            latest = status["accepted"][-1]
            selected = status["selected"]
            active = status.get("running")
            detail.configure(text=f"{'正在运行' if active else '已选版本'}   {selected[:8]}      最新已验收   {latest[:8]}")
            if not manage:
                run()
                return
            root.protocol("WM_DELETE_WINDOW", root.destroy)
            bar.pack_forget()
            choices.pack(fill="x", pady=(12, 0))
            versions = version_choices(status["accepted"], selected)
            history = tk.Frame(choices, bg="#faf9f5")
            history.pack(fill="x", pady=(0, 8))
            rows = min(len(versions), 6)
            box = tk.Listbox(history, height=rows, width=44, font=("Microsoft YaHei UI", 10), bg="white", fg="#302c25",
                             selectbackground="#875010", selectforeground="white", bd=0,
                             highlightthickness=1, exportselection=False)
            if len(versions) > rows:
                scroll = ttk.Scrollbar(history, orient="vertical", command=box.yview, takefocus=False)
                scroll.pack(side="right", fill="y")
                box.configure(yscrollcommand=scroll.set)
            box.pack(side="left", fill="x", expand=True)
            for index, (sha, role, _) in enumerate(versions):
                box.insert("end", f"  {sha[:12]}      {role}")
                if sha == selected:
                    box.select_set(index)
                    box.activate(index)

            def refresh(_=None):
                selection = box.curselection()
                if not selection:
                    confirm.configure(state="disabled")
                    return
                index = selection[0]
                target, _, label = versions[index]
                box.see(index)
                confirm.configure(text=f"{label}  ·  {target[:8]}", state="normal")

            def apply():
                selection = box.curselection()
                if not selection:
                    return
                target = versions[selection[0]][0]
                if target == selected:
                    run()
                elif messagebox.askokcancel("切换日常版",
                        f"从 {selected[:8]} 切换至 {target[:8]}。\n将检查空闲状态并备份历史。原项目和本机记录保留。", parent=root):
                    run(target)

            tk.Label(choices, text="切换前请结束任务并关闭日常版窗口。\n只切换程序，不会撤销已保存的项目改动。",
                     bg="#faf9f5", fg="#58564f", font=("Microsoft YaHei UI", 10), justify="left").pack(anchor="w")
            confirm = tk.Button(choices, command=apply, relief="flat", bg="#875010", fg="white", padx=18, pady=5,
                                font=("Microsoft YaHei UI", 10, "bold"))
            confirm.pack(anchor="e", pady=(14, 0))
            box.bind("<<ListboxSelect>>", refresh)
            # Before Tk lays out the rows, see() can scroll the newest one away.
            choices.update_idletasks()
            refresh()
            box.yview_moveto(0)

        def await_result(future, then):
            if not future.done():
                root.after(100, await_result, future, then)
                return
            bar.stop()
            try:
                then(future.result())
            except Exception as exc:
                error.append(str(exc) if isinstance(exc, refused) else "无法核对日常版状态。请保留任务目录并检查启动日志。")
                root.destroy()

        choices = tk.Frame(panel, bg="#faf9f5")
        await_result(pool.submit(daily.status if manage else daily.catalog), display)
        root.mainloop()
    if error:
        raise refused(error[0])
