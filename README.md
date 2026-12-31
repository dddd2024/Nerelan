# Nerelan

Nerelan helps people describe a change, try it in a separate workspace and keep a verified version. The goal is to spend less quota than direct Codex for the same accepted result, with less rework and less human intervention.

**接手开发**　先读 [AGENTS.md 工作规则](AGENTS.md)、[CURRENT.md 当前进度与下一步](CURRENT.md) 和 [PRODUCT.md 产品目标](PRODUCT.md)。查看进度无需启动服务。使用桌面应用请看下方快速入门。

## Quick start

1. Install the tools below. From the checkout in PowerShell, run

   ```powershell
   python -m pip install -e .
   npm --prefix frontend ci
   ```

2. Run `.\dev-up.ps1` or create the desktop icon once with `.\create_desktop_shortcut.ps1` and double-click **Nerelan**. Use the authenticated window that opens. Visiting port 4173 in a normal browser only loads the page.
3. On the desktop, select **Codex** or **Claude Code** on the home page to use an account already signed in to that tool. Nerelan checks login again and saves the local choice without starting work. Codex uses its own account model list and prefers the default among options with known usage estimates. Actual quota checks still apply. Claude Code prefers an enabled choice with known usage estimates. The Sonnet alias is only selected when existing account limits allow an estimate. Sign in through the corresponding app if needed. This does not verify remaining quota or guarantee a successful run. Other services and manual setup remain under Settings.
4. For a new offline tool on the Windows desktop, choose **新建离线工具**, check that a signed-in Codex or Claude Code assistant is selected and describe what you need. Switching modes keeps your draft. The host prepares a blank local project when you save the request or start work. This path supports a self-contained UTF-8 index.html (up to 1 MB) with inline CSS and plain JavaScript. Before saving, Nerelan opens the candidate in a headless offline browser. For a page with one text input, include a concrete example such as **输入“abc”，点“转换”，应看到“ABC”**. The runner tries up to four examples and has targeted checks for Chinese text review tools. It lists failures, passed examples and what still needs a person. A failed check or a page that cannot open leaves the files in the task and keeps the current version unchanged. Unchecked features still need confirmation. After saving, **打开试用** opens that version in a separate offline browser context. Select only files you want the tool to process. **在这个版本上继续改** lets you choose a signed-in assistant and creates a draft from the selected local delivery. The original version stays available. Check the plan before starting again. On the Windows home page, **打开已保存版** checks the latest save of an offline tool on demand. It opens the verified version in an offline window and reports its version number and commit. If a save is unreadable or a newer version has no checks, use **版本和草稿** to inspect it. In the goal or version history, **打开这版试用** opens that particular checked offline save. Match the eight-character commit to the result you want. **已保存** records a local save. Check the untested items yourself before accepting the result. Unsaved drafts stay separate.

   For an existing project, choose **修改已有项目** and check the displayed destination. **选择文件夹** opens the Windows folder picker. **切换已有项目** reuses a registered local folder by its full path. Use a trusted Git project with a saved commit for version history. An ordinary directory has no Git draft or rollback. A failed folder selection blocks submission until you select again or explicitly keep your original project. For the default GitHub repository, make sure the launcher's source checkout matches the project. Use an authenticated GitHub CLI for publication.
5. To keep a single desktop request for later, choose **存草稿** or press Ctrl + S in the request box. Wait for **草稿已保存** before closing. You can find the request in **最近目标** or **目标**, edit it and generate a plan without starting a task. Saving can check the selected assistant and its model list. **开始** or Enter in the new request box starts a single task directly and can consume account quota. Shift + Enter adds a new line. This uses the one-time preset for an ordinary desktop without a delegated policy. If the button says **下一步**, the request goes to plan review first. In **审批与继续**, **生成计划** creates a single generic task by default. Team goals also offer **让规划者拆分任务**, which can use a model. The no-model rehearsal option cannot start through the live Owner window.
6. When reviewing a plan, read the preflight, cost boundaries and publication scope before choosing **开始**. Ordinary one-step plans in desktop confirmation mode default to **只做这一次**. This allows one attempt within two hours, with no automatic retries or GitHub publication. It uses the account's quota without an additional token cap. If local Codex usage records are stale, the trusted desktop can read the current limits from the installed Codex app at dispatch. **持续运行** remains an explicit choice on this card and can include gated automatic landing. Multi-step plans, research and terminal confirmations retain their existing controls. Do not start if the scope exceeds what you intend. The host approves and launches the displayed plan together. After an uncertain response, check the same goal before retrying. An old already-approved goal needs editing and replanning.
7. Inspect the changed files, validation evidence and actual workspace. Open **变更文件** in a finished task and expand a file to compare its original and new line numbers. Before local save this is a live view of the task copy. After save the comparison uses the recorded Git commit and its parent, even if the task copy is gone. The page identifies unavailable, hidden and truncated content. Only UTF-8 text up to 512 KiB and 5,000 lines per side is previewed. A finished run or clean `git diff --check` alone does not verify behavior. For local delivery, check **查看文件夹和保存前的检查** for the selected project. A configured test runs project code in the task worktree at delivery time. The picker can recognize pytest or a root npm test script using `node --test` or `vitest run`. Projects without a check can be registered now and reselected later. Existing host checks are preserved. After **检查并保存到本机**, use **取出新版** or **取回改动前的版本** on Windows. Choose a folder outside the original project. Nerelan copies the selected version's tracked files to a new subfolder and opens it, leaving the original project alone. This does not install dependencies or run the software. Links and submodules are unsupported. For GitHub projects, **发布草稿 PR** requires a matching active window with `open_draft_pr` and write access. Automatic publication additionally needs a checked artifact handoff to review.
8. For your own stack, use `.\dev-down.ps1` from the launcher checkout. Closing the window alone leaves services running. Keep shared or research hosts running.

### Windows 日常版

在已安装的日常副本上，桌面和登录启动项使用同一个 **Nerelan 日常版（隔离）**。左下角显示当前运行和最新已验收版本，点开可核对客户端和后台的完整提交。项目的“第几版”是作品历史，与程序版本分开。早期版本没有侧栏版本号，可从 Windows 开始菜单打开 **Nerelan 版本管理** 核对。

升级或回滚时，先结束任务，关闭日常版窗口。打开 **Nerelan 版本管理**，选中列表中的版本并确认。程序只切换专用 Git 工作树，复用原任务库和成果。已有改动、活动领取、未结束的执行窗口、端口归属不明或备份失败会阻止切换。启动失败且能确认服务已停时自动切回原程序版本。状态不明时保留现场，先查日常目录下的 logs/daily.log。

**维护已验收版本**　管理员把 scripts/windows 中的 Nerelan-start.ps1、NerelanDaily.py 和 NerelanDailyWindow.py 一起安装到日常目录的 tools 下，独立于其 Nerelan 检出目录。为桌面和登录项建立同一个快捷方式，目标为本机 Python 安装目录中的 pythonw.exe，参数为 `-I -B -X utf8 "日常目录\tools\NerelanDaily.py"`，把“日常目录”替换为绝对路径。版本管理入口另加 `--manage`。原有 PowerShell 入口和 -Manage 参数仍可用。此入口只管理已安装的隔离副本，需要独立的 detached Git 工作树、已安装的前端依赖和已有的 state/tasks.sqlite3。固定使用本机端口 4517、9266、9265。

维护者在独立工作树完成 Windows 验收、独审和 CI 后，核对实际合并树与受测树一致，获取 origin/main，再用本地可信的 PR 验收记录显式登记。记录含 pr、head、merge、tree、independentReview 评论链接列表和 checks 检查结果列表（name、result）。登记是维护者对 Windows 验收的明确确认，不从网页或 main 自动推断，依赖变化需单独验证安装。登记只扩充可选列表，不选择新版。普通启动不访问 GitHub 获取更新。

```powershell
python -I -B .\tools\NerelanDaily.py --register .\PR-123.json --windows-verified $VerifiedMergeSha
python -I -B .\tools\NerelanDaily.py --status
```

### Requirements

- Windows with PowerShell for these launcher scripts.
- Python 3.13+ and the repository's Python packages.
- Node.js 22.22.0+ with npm, the locked frontend packages and Microsoft Edge on Windows.
- Git and GitHub CLI (`gh`); GitHub authentication and repository write access for Draft PR publication.
- One agent command-line tool: OpenCode, Codex CLI or Claude Code CLI. `dev-up.ps1` starts when any one of these is installed.
- At least one usable model connection and binding, or an authenticated agent CLI session with a matching binding.

### If something goes wrong

- **Missing command or package:** check that Python, Node.js, npm and at least one supported agent CLI are on `PATH`, and run the install commands above. Desktop launch failures point to `%LOCALAPPDATA%\Nerelan\launcher.log`; direct launch failures are recorded in `.platform_v1_runtime/devup.fail.log`.
- **Client does not open or a port is occupied:** check `.platform_v1_runtime/combined-trusted-host.log` and `.platform_v1_runtime/frontend-vite.log`. The default ports are 4173, 8765 and 8766. The launcher refuses to stop unknown processes. Use `dev-down.ps1` for its own stack and resolve any other port conflict manually. Use the launcher to open the authenticated client.
- **No model binding or authentication failure:** check the saved connection in **AI 资源与账号** and the enabled executor/connection/Model ID binding in **模型与路由**. For Codex or Claude Code, check login in the corresponding CLI. Inspect the task's events for the actual failure.
- **Goal stays idle or publication is unavailable:** check **审批与继续**, the active window's repository, expiry and permissions, and task validation evidence. A saved draft is not a running task. **发布草稿 PR** appears only for a validated task with changes and a matching active publication window.

## For contributors

### Architecture

Use **Nerelan** for the project, new files and user-facing names. The Python distribution `reverse-agent`, imports under `reverse_agent` and `REVERSE_AGENT_*` environment keys keep existing installations and research tooling working. Use the `nerelan-iteration` skill for this project if installed. The older `reverse-agent-iteration` skill describes a different workflow.

The host reuses native coding agents, Git worktrees and a single SQLite TaskStore. GitHub remains authoritative for remote checks and publication. Keep project goals, task execution, verification evidence and delivery receipts distinct.

### Local services and storage

On Windows, run `.\create_desktop_shortcut.ps1` once to put a **Nerelan** icon on the desktop. Double-clicking it starts the stack with no console window, shows a small "starting" window, and opens the Nerelan client. Double-clicking again reuses a healthy matching stack and reopens a closed client. If reuse or reopening fails, the shortcut reports the problem and leaves existing services running. Check task progress before retrying any work. If a restart is necessary, first confirm that work has stopped, then use `dev-down.ps1` in the original launcher checkout and restart with the original options. On the first launch of a checkout without `frontend/node_modules`, the desktop launcher installs the locked frontend dependencies once (`npm ci`); a stale runtime record from an old launcher version with no live processes is set aside automatically. Launcher output goes to `%LOCALAPPDATA%\Nerelan\launcher.log`, and a failure shows a message box that points to it.

The compatibility script `launch_nerelan.bat` and direct `dev-up.ps1` remain troubleshooting entry points that may repair a running stack by stopping its verified owned processes; use them for recovery only when it is safe to restart. The launcher starts loopback-only services. The frontend is served at `http://127.0.0.1:4173`; use the launcher's authenticated client to control tasks:

```text
Frontend       127.0.0.1:4173
Model Control  127.0.0.1:8765
Task API       127.0.0.1:8766
Coordinator    dispatches only within an active authorized window
```

Task history lives in a host-owned store (`%LOCALAPPDATA%\Nerelan\platform-v1\tasks.sqlite3` on Windows, `$XDG_DATA_HOME/Nerelan/platform-v1/` elsewhere), so it no longer depends on which checkout or worktree started the launcher. On the first start after upgrading, `dev-up.ps1` names the previous `.platform_v1_runtime/tasks.sqlite3`; the host copies it once with SQLite's online backup while the new store is absent and never modifies the original. If that copy cannot be verified, startup fails instead of opening an empty history. `REVERSE_AGENT_TASK_DB_PATH` / `REVERSE_AGENT_TASK_DB_DIR` still select an explicit store and skip adoption.

Only one Nerelan instance can write a model configuration directory at a time, even if the instances use different SQLite filenames or ports. Use separate directories for simultaneous instances. While a host owns a directory, use its live group sync; standalone `group_sync --apply` is for an idle configuration. Read-only planning remains available.

### Desktop workflow

The host owns filesystem operations, credentials, policy and publication. The client submits a draft to `/api/goals`, saves a plan and requests an Owner window card. The card uses `/api/owner-window/preflight` and `/api/owner-window/activate`. The host rechecks the displayed scope before committing activation. The execution window cannot extend repository authority.

Task details and checks come from `/api/tasks/{id}`. Local delivery uses `/api/tasks/{id}/deliver-local`. Manual Draft creation uses `/api/tasks/{id}/publish`. Governed landing is a separate operation.

The coordinator can verify unproven bindings in the background under an authorized active window. Use `"availability_probes": false` in `model_routing_overrides.json` or `REVERSE_AGENT_ROUTING_PROBES=0` to disable it.

### Verification

```powershell
python -m pytest -q -m "not installed_opencode"
npm --prefix frontend run typecheck
npm --prefix frontend test
npm --prefix frontend run build
python -m reverse_agent.freshness --registry governance/freshness-registry.json --repository-root .
git diff --check
```

Renovate proposes dependency updates without automerge. The freshness registry records the owner, upstream source, pinned/compatible version, evidence path, and review age for mature platform components.
