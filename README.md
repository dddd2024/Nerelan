# Nerelan

Nerelan helps people describe a change, try it in a separate workspace and keep a verified version. The goal is to spend less quota than direct Codex for the same accepted result, with less rework and less human intervention.

**接手开发**　先读 [AGENTS.md 工作规则](AGENTS.md)、[CURRENT.md 当前进度与下一步](CURRENT.md) 和 [PRODUCT.md 产品目标](PRODUCT.md)。查看进度无需启动服务。使用桌面应用请看下方快速入门。

## No-key startup check (Windows)

This is a startup-only check. Use a fresh, isolated Windows environment and checkout with no copied credentials, saved Nerelan state, inherited `REVERSE_AGENT_*` settings, active windows or remote/research jobs; a second checkout alone does not isolate the default data store.
Install Git, Python 3.13+, Node.js 22.22.0+ with npm, and at least one of OpenCode, Codex CLI or Claude Code CLI on `PATH`. No API key, agent login or GitHub login is needed for this check.
From the repository root in PowerShell, with ports 4173, 8765 and 8766 free:

```powershell
python -m pip install -e .
npm --prefix frontend ci
$env:REVERSE_AGENT_MODEL_CONTROL_LIVE = '0'
$env:REVERSE_AGENT_ROUTING_PROBES = '0'
.\dev-up.ps1 -OpenOnly -NoBrowser
```

Success: the launcher reports Model Control (`127.0.0.1:8765`), Task API (`127.0.0.1:8766`) and Frontend (`127.0.0.1:4173`); `http://127.0.0.1:8766/api/health` returns `{"ready":true}`.
The launcher checks CLI readiness/login status and service health; no model inference is requested. Do not activate any execution window or run a task. Package installation may need network access. This verifies startup only, not model availability, quota or desktop delivery.
For a failure, see `.platform_v1_runtime/devup.fail.log`, `combined-trusted-host.log` and `frontend-vite.log` in that directory. Do not stop another stack.
Stop only this idle check with `.\dev-down.ps1` from the same checkout. Close this PowerShell session to discard the two environment overrides.

For normal authenticated desktop use (Microsoft Edge), model binding and optional GitHub publication, follow [Quick start](#quick-start).

## Quick start

1. Install the tools below. From the checkout in PowerShell, run

   ```powershell
   python -m pip install -e .
   npm --prefix frontend ci
   ```

2. Run `.\dev-up.ps1` or create the desktop icon once with `.\create_desktop_shortcut.ps1` and double-click **Nerelan**. Use the authenticated window that opens. Visiting port 4173 in a normal browser only loads the page.
3. On the desktop, select **Codex** or **Claude Code** on the home page to use an account already signed in to that tool. Nerelan checks login again and saves the local choice without starting work. Codex uses its own account model list and prefers the default among options with known usage estimates. Actual quota checks still apply. Claude Code prefers an enabled choice with known usage estimates. The Sonnet alias is only selected when existing account limits allow an estimate. Sign in through the corresponding app if needed. This does not verify remaining quota or guarantee a successful run. Other services and manual setup remain under Settings.
4. For a new offline tool on the Windows desktop, choose **从零创建**, select a signed-in Codex or Claude Code assistant and describe what you need. The host prepares a blank local project. This path supports a self-contained UTF-8 index.html (up to 1 MB) with inline CSS and plain JavaScript. Before saving, Nerelan opens the candidate in a headless offline browser. For a page with one text input, include a concrete example such as **输入“abc”，点“转换”，应看到“ABC”**. The runner tries up to four examples and has targeted checks for Chinese text review tools. It lists failures, passed examples and what still needs a person. A failed check or a page that cannot open leaves the files in the task and keeps the current version unchanged. Unchecked features still need confirmation. After saving, **打开试用** opens that version in a separate offline browser context. Select only files you want the tool to process. **在这个版本上继续改** lets you choose a signed-in assistant and creates a draft from the selected local delivery. The original version stays available. Check the plan before starting again.

   For an existing project, describe a small change. On Windows, click **选择本地项目** and choose the folder of a trusted Git project with a saved version. **帮我判断** can suggest a check from conventional test filenames and supported npm scripts without running code. For a GitHub project, verify the repository under **高级** matches the source checkout. For another checkout, start with `.\\dev-up.ps1 -SourceDir C:\\path\\to\\repo`. Use an authenticated GitHub CLI for the GitHub catalog and publication. **下一步** saves a draft.
5. In **审批与继续**, **生成计划** creates a single generic task by default. Check the proposed steps and add appropriate functional checks before running. Team goals also offer **让规划者拆分任务**, which can use a model. The no-model rehearsal option cannot start through the live Owner window.
6. Read the preflight, cost boundaries and publication scope before choosing **开始**. Ordinary one-step plans in desktop confirmation mode default to **只做这一次**. This allows one attempt within two hours, with no automatic retries or GitHub publication. It uses the account's quota without an additional token cap. If local Codex usage records are stale, the trusted desktop can read the current limits from the installed Codex app at dispatch. **持续运行** remains an explicit choice on this card and can include gated automatic landing. Multi-step plans, research and terminal confirmations retain their existing controls. Do not start if the scope exceeds what you intend. The host approves and launches the displayed plan together. After an uncertain response, check the same goal before retrying. An old already-approved goal needs editing and replanning.
7. Inspect the changed files, validation evidence and actual workspace. Open **变更文件** in a finished task and expand a file to compare its original and new line numbers. Before local save this is a live view of the task copy. After save the comparison uses the recorded Git commit and its parent, even if the task copy is gone. The page identifies unavailable, hidden and truncated content. Only UTF-8 text up to 512 KiB and 5,000 lines per side is previewed. A finished run or clean `git diff --check` alone does not verify behavior. For local delivery, use **选择本地项目** to choose a test in the native dialog. It runs project code in the task worktree at delivery time. Choose pytest or a root npm test script using `node --test` or `vitest run`. Projects without a check can be registered now and reselected later. Existing host checks are preserved. After **检查并保存到本机**, use **取出新版** or **取回改动前的版本** on Windows. Choose a folder outside the original project. Nerelan copies the selected version's tracked files to a new subfolder and opens it, leaving the original project alone. This does not install dependencies or run the software. Links and submodules are unsupported. For GitHub projects, **发布草稿 PR** requires a matching active window with `open_draft_pr` and write access. Automatic publication additionally needs a checked artifact handoff to review.
8. For your own stack, use `.\dev-down.ps1` from the launcher checkout. Closing the window alone leaves services running. Keep shared or research hosts running.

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
