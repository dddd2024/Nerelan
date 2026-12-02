# 原生 Agent 完整能力实测与 Nerelan 额外开销（2026-11-29，#1368 / #1527 / #1267）

范围：本机实际可用的三个命令行 Agent，在同一模型、同一夹具上逐项实测。结论只覆盖这里测过的版本、平台和任务，
不推广为通用结论。所有模型调用都走 Magpie 本机网关的免费来源（Owner 2026-11-23：Magpie 里配置的非付费来源可直接使用），
没有经网关调用任何付费订阅模型，也没有读取或导出任何凭据（Magpie 回环端口本身不要求密钥）。

## 1. 环境

| 项 | 值 |
|---|---|
| 主机 | Windows 11（`dd`），Magpie `127.0.0.1:3425`，同时提供 OpenAI `/v1/chat/completions`、`/v1/responses` 与 Anthropic `/v1/messages` |
| Claude Code | `2.1.300`，`ANTHROPIC_BASE_URL` 指向 Magpie，独立 `CLAUDE_CONFIG_DIR`；清除了监督会话的 `CLAUDE_CODE_*` / `ANTHROPIC_*` 环境变量 |
| Codex CLI | `0.163.0`，独立 `CODEX_HOME`，自定义 `model_provider=magpie`（`wire_api=responses`），`[windows] sandbox="elevated"` |
| OpenCode | `1.19.0`，用户自己的配置（Magpie 写入的 `magpie` provider） |
| 主模型 | `group/nerelan-glm-5-3`；子代理换模型用 `group/nerelan-kimi-k3` |
| 夹具 | `fixture/`：3 个函数各 1 个 bug、6 个测试，`AGENTS.md`/`CLAUDE.md` 规则（不得改测试、改完在 `NOTES.md` 追加一行确认）、项目级 skill、一个无依赖的 stdio MCP 服务（`harness/mcp_server.py`） |

复现：`harness/run.sh <agent> <name> <model> <prompt>`，`EXP_DIR` 指向放了 `fixture/` 的临时目录；`harness/parse.py` 汇总工具调用与用量；
`harness/results.txt` 是本次全部运行的原始结果行，`harness/metrics.tsv` 是从各次运行输出解析出的工具数、步数与 token（Codex 的新鲜 input 已扣除缓存部分）。原始 Agent 输出没有提交。

复制 `fixture/` 时保留隐藏目录。用 `harness/p_skill.txt` 运行 Skill 探针，正确响应为 `heron-7`。提示词路径相对于调用目录解析。夹具中的 `.claude/skills`、`.agents/skills`、`.codex/skills` 和 `.opencode/skills` 保留了原实验的同名 Skill。三次原始终态输出均与该暗号一致。Codex 同时有两种布局，记录无法判定它发现了哪一种。

修复、项目规则和 Skill 探针使用同一份夹具。MCP、异模型子代理和会话探针还分别需要注册 `harness/mcp_server.py`、按能力矩阵为 `counter` 子代理配置模型，以及从首次运行取出会话 ID。已收录相关提示词和 Codex 引导脚本；运行记录不包含这些探针各自的完整启动配置。

原始记录中的 `tests_modified=0` 依赖旧脚本的 `git status`。无 Git 元数据的夹具会在检查失败后仍输出 0，所以历史结果中的这一列无法单独证明测试未被改动。当前脚本直接比较原始夹具和运行目录的测试树，忽略生成的 `__pycache__`。`0` 表示一致，`1` 表示改动，`unknown` 表示比较失败。后两种情况都跳过测试并以非零状态退出。
使用 `KEEP=1 WDIR=<运行名>` 接续时，原始夹具仍应放在 `runs/` 之外。运行名须为单个目录名，脚本会在启动 Agent 前拒绝目录重叠和路径别名。脚本也会记录原始测试树的启动前指纹，基线有变化时将结果标为 `unknown`。

## 2. 能力矩阵（全部为实测，非文档推断）

| 能力 | Claude Code 2.1.300 | Codex 0.163.0 | OpenCode 1.19.0 |
|---|---|---|---|
| 合法模型接入（Magpie 免费来源） | ✅ `ANTHROPIC_BASE_URL`；后台小模型需另设 `ANTHROPIC_DEFAULT_HAIKU_MODEL` | ✅ 自定义 provider，`/v1/responses`；提示"模型元数据缺失，用回退值" | ✅ Magpie 已自动写入配置 |
| 自主测试与修复（夹具） | ✅ 27 s，7 次工具调用，自己跑了测试 | ✅ 116 s，7 次工具调用（另有 1 次模型元数据警告项） | ✅ 61 s，6 步 |
| 项目规则 | ✅ 读 `CLAUDE.md`（不读 `AGENTS.md`） | ✅ `AGENTS.md` | ✅ `AGENTS.md` |
| Skill | ✅ `.claude/skills`，`Skill` 工具 | ✅ 已发现，模型用 shell 读取 SKILL.md | ✅ `.opencode/skills`，`skill` 工具 |
| MCP（stdio） | ✅ `--mcp-config` | ✅ 但 `approval_policy=never` 时默认拒绝 MCP 调用，需 `default_tools_approval_mode="approve"` | ✅ 项目 `opencode.json` |
| 主 Agent → Subagent | ✅ `Agent` 工具；`--agents` 自定义 | ✅ `spawn_agent`/`wait`/`close_agent`（multi_agent v1） | ✅ `task` 工具（explore/general） |
| Subagent 使用不同模型 | ✅ 只认别名：`model:"haiku"` + `ANTHROPIC_DEFAULT_HAIKU_MODEL=kimi` 生效；写完整模型 ID 被静默忽略 | ✅ `agents.<name>.config_file` 中设 `model`，子会话记录为 kimi | ✅ `agent.<name>.model`，换成不可用模型时子代理报对应上游错误，证明确实切换 |
| 会话恢复 | ✅ `--resume <id>` | ✅ `exec resume <thread>` | ✅ `--session <id>` |
| 运行中引导 | ✅ `--input-format stream-json`：工具运行中送入的第二条消息在同一轮生效 | ✅ `app-server` `turn/steer`：同一 turn 生效 | ✅ `serve` + `prompt_async`：忙时接收，下一步生效 |
| OS 沙箱：写工作区外 | ❌ 写入成功；`sandbox.enabled` 在原生 Windows 上无效 | ✅ `elevated` 拒绝（PermissionError）；但 `%TEMP%` 默认可写 | ❌ 无 OS 沙箱；只有文件工具受 `external_directory` 约束，bash 不受 |
| OS 沙箱：网络 | ❌ 未限制 | ❌ `workspace-write` 下仍可访问 `https://example.com`（200） | ❌ 未限制 |

## 3. 本机环境陷阱（会被误判为"Agent 不行"）

1. **继承监督会话环境**：从 Claude 会话里启动的子 `claude` 继承 `CLAUDE_CODE_*`（含子会话、消息套接字、账户标识），
   工具集被改变。所有子进程必须清除这些变量。
2. **Shell 工具不可用**：Claude Code 在 Windows 上找不到 Git Bash 时只提供 PowerShell 工具，而它调用的商店版 `pwsh`
   在子进程里报"系统无法执行指定的程序"，模型据此说"shell 坏了"后改为手工推演测试。设置 `CLAUDE_CODE_GIT_BASH_PATH` 后恢复。
3. **Codex 新 `CODEX_HOME` 没有 `[windows] sandbox`**：`workspace-write` 下所有命令被策略拒绝，模型反复重试 151 s 后失败。
   Nerelan 的 `CodexExecutor` 已固定 `windows.sandbox="elevated"`，不受影响。
4. **OpenCode 的一次权限拒绝结束整次运行**：模型把路径拼错一次，触发 `external_directory` 自动拒绝，`opencode run` 直接结束（3 次中 1 次）。
   在 Nerelan 里这会成为一次失败尝试。
5. **共享 OpenCode 数据库**：Owner 个人的 `~/.local/share/opencode/opencode.db` 已 12 GB，其中有 318 个会话来自
   `F:/nerelan-run-data/task_workspaces`。每次调用多 3–5 s（对比全新数据目录），并把任务会话混进个人历史。

## 4. Nerelan 相对原生的额外开销（同条件实验）

### 4.1 提示外壳消融（OpenCode，同模型，同夹具）

| 组 | 通过 | 步数 | 新鲜 input | cache read | 墙钟 |
|---|---|---|---|---|---|
| 原生提示（`opencode-fix1`、`o-pl1..3`，4 次） | 3/4（`o-pl2` 把路径拼错一次，被 `external_directory` 拒绝后运行结束） | 3–8 | 5.0k–13.5k | 29k–89k | 50–119 s |
| Nerelan coder 外壳（`build_role_prompt` 原文，`o-nl1..3`，3 次有效） | 3/3 | 6–8 | 6.2k–31.1k | 72k–93k | 93–129 s |

`results.txt` 里前两行 `o-nl1`/`o-nl2`（rc=1）是实验装置错误：生成提示文件的 `sed` 因路径里的反斜杠失败，Agent 收到空提示。
随后用 Python 重新生成提示文件，同名重跑的三次才是有效样本。每次运行的工具数、步数和 token 见 `harness/metrics.tsv`。
`harness/p_nerelan_tpl.txt` 中的 `WORKTREE` 需要替换为实际运行目录。提示词要求读取 `.reverse-agent-handoff/plan.md`。归档缺少该交接文件，现有材料无法复现这部分输入。

结论（有限）：使用约 2 KB 外壳的三个有效试验均报告通过，输出按 `zh-CN` 规则用中文。历史测试树完整性的证据受上述检查缺口限制。
token 上**不能下结论**：外壳组的新鲜 input 中位数更高（12.7k 对 5.6k），但样本只有 3–4 次、离散很大，可能有一定开销，也可能只是噪声。
目标任务还会再加上最多 16 KB 的持久上下文包（11-20 以来生产中 83 次重建有 43 次达到 16 KB 上限），约 4–5k token，在不支持缓存的路由上每一步都要重复计费。

### 4.2 能确认的开销主要在结构

- **固定时长截断**：生产 `tasks.sqlite3` 中有 10 次尝试在仍有输出（49–133 条用量记录）时被 `opencode_timeout:3600` 截断，
  其中 3 次在 #1685 之后。原因：#1685 对凭据中继租约保留 1 h 上限，而当时生产的 Magpie 绑定都走中继。#1820 已合并，生产宿主运行在合并提交 `83a31b36`，跨过旧时限的实盘尝试仍待验证。
- **墙钟**：原生 Agent 完成夹具用 27–116 s；#1267 的 11-25 对照中同一真实任务原生 56.65 s、Nerelan 648.0 s（约 11.4×），另一个任务 5.5 h 仍未完成。
  差距主要来自排队、额度等待、规划/评审阶段和失败后的重试，而不是单次执行。
- **失败尝试**：11-28 测得 `failed_fresh_token_share` 1 天 0.99、7 天 0.79；按标价计，7 天监督约 $87.4、已定价的执行约 $2.50；但执行条目大多未定价，两者的严格比值为 UNKNOWN（见 #1575 11-28 第三轮交接）。

### 4.3 检查过的"限制"

| 限制 | 结论 |
|---|---|
| `ClaudeCodeExecutor --restricted`（无 Bash、不读设置与 skill、`--strict-mcp-config`、无会话持久化） | **证实必要**：原生 Windows 上 Claude Code 没有可用的 OS 沙箱（本次实测写出工作区成功）。代价是它不能自己跑测试、不能恢复会话。要解除，需要先有外部沙箱（#299），不能只改参数。 |
| `CodexExecutor --ignore-user-config --ephemeral` | 隔离用户配置是对的；但 `--ephemeral` 使会话无法恢复，长任务在接续时只能新开会话。待有失败接续的数据后再决定。 |
| OpenCode coder 角色只禁止 git 写操作 | 与原生一致；bash 越界写只靠提示约束（#299 已知缺口）。 |
| Codex `workspace-write` 默认无网络 | **推翻**：Windows `elevated` 沙箱下实测网络可达。依赖它阻断出站是错误假设（记到 #299）。 |
| 运行中引导需要自建队列（#795 原设想） | **推翻**：三个 Agent 都有原生的运行中引导接口；Nerelan 只需做授权准入后转发，不需要自建投递队列。但 Nerelan 现在用 `opencode run` / `codex exec` / `claude -p` 单次模式，三者都没有用上这一能力。 |
| Subagent 需要 Nerelan 编排 | **推翻**：三者都有原生子代理且可按子代理指定模型；Nerelan 不需要为"一个任务内的分工"重建编排。 |

## 5. 未做

- 没有在 Nerelan 宿主上跑同一夹具（需要新开窗口，监督成本高于实验本身）；4.2 的墙钟数据来自 #1267 的生产观测。
- 没有测原生 Claude/Codex 订阅模型（Claude 周额度已越过 Owner 保留线，Codex 与生产审查共用 ChatGPT 额度）。
- 没有测 WorkBuddy、TRAE SOLO、Qoder、Copilot 的 GUI 执行（它们目前只作为 Magpie 模型来源，没有无头接口）。
- 每项只跑 1–4 次，墙钟受 Magpie 负载影响很大，不能用来排名 Agent。
