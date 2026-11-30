# 真实任务 #1584：原生单 Agent、原生主 Agent + Subagent、原生会话恢复与 Nerelan 生产路径对照（2026-11-30）

范围：Nerelan 仓库的真实重构任务 #1584（删除已退役的 host-validation 合同路径，涉及 8 个以上模块和 8 个测试文件）。
各组使用同一基线 `aa90c43e`、同一模型 `group/nerelan-glm-5-3`（经 Magpie 本机网关，免费来源）、同一提示词和同一验收标准。
结论只覆盖这一个任务、这个模型和这台 Windows 主机，每组只跑了 1 次，不能据此给 Agent 或模型排名。

## 1. 验收标准（各组相同）

1. `git grep -n "host_validation\|HostValidationContract\|can_complete_host_claim" reverse_agent` 结果为空。基线有 66 行。
2. `git diff --check` 无问题。
3. issue 指定的 8 个测试文件全部通过（`pytest -n 4`）。基线 527 个测试通过；issue 要求删除只服务于 host-validation 的测试，所以完成后的测试总数会变少。

验收由 `harness/accept.sh` 在每组结束后执行，与 Agent 的自述无关。

## 2. 各组设置

| 组 | Agent | 方式 |
|---|---|---|
| c1 | Claude Code 2.1.300 | 单 Agent，禁用 `Agent`/`Task`；Bash、编辑工具可用；`--permission-mode acceptEdits` |
| s1 | Claude Code 2.1.300 | 同上，但允许 `Agent`/`Task`，提示词要求把探索和测试委派给 Subagent（Subagent 也用同一模型） |
| x1 | Codex CLI 0.163.0 | 单 Agent，`workspace-write`，Windows `elevated` 沙箱，自定义 Magpie provider（`wire_api=responses`） |
| c1r / x1r | 同 c1 / x1 | 第一段被 60 分钟上限截断后，用原生会话恢复（`claude --resume` / `codex exec resume -m`）继续 40 分钟 |
| c1f / x1f | 同 c1 / x1 | 把第一段留下的工作树原样复制一份，用**新会话**加"已有部分修改，接着做"的提示继续 40 分钟（相当于 Nerelan 现在的"保留工作树 + 新会话 + 上下文包"） |

用量取自 Magpie 自己的逐请求记录（`magpie usage --csv`，按会话 ID 归属）。被超时终止的 Claude Code 运行不输出最终 `result`，而且 Magpie 的 Anthropic 流式响应在逐条消息里报 0 用量，所以 stream-json 无法提供用量。

## 3. 结果

### 3.1 第一段（各 60 分钟，均被上限截断）

| 组 | 调用 | 新鲜 input | cache read | output | 剩余 grep | diff --check | 测试 |
|---|---|---|---|---|---|---|---|
| c1 Claude 单 Agent | 186 | 359k | 19.3M | 42.5k | 9 | ok | 收集失败（11 failed, 5 errors） |
| s1 Claude + Subagent | 209 | 487k | 23.7M | 35.2k | 0 | **失败**（14 个文件被整体改成 CRLF） | 收集失败 |
| x1 Codex 单 Agent | 139 | 293k | 14.2M | 40.9k | 0 | ok | 63 failed / 398 passed |

- 3 组都没有在 60 分钟内完成。模型时间约占墙钟的 90%（Claude 约 17.5 s/调用），瓶颈在模型速度，不在 Agent 外壳。
- **s1 实际只调用了 1 次 Subagent**：提示词明确要求委派，但 glm-5.3 主 Agent 基本没有使用。它比 c1 多花了 36% 的新鲜 input，也没有换来更快的进展。在这个模型上，"原生主 Agent + Subagents"既没有带来并行收益，也没有节省成本。

### 3.2 第二段：原生恢复 vs 新会话（各 40 分钟，起点工作树相同）

| 组 | 调用 | 新鲜 input | cache read | output | 剩余 grep | diff --check | 测试 | 验收 |
|---|---|---|---|---|---|---|---|---|
| c1r Claude 原生恢复 | 193 | 585k | 17.1M | 68.0k | **0** | ok | 147 passed / 2 failed | 差 2 个测试 |
| c1f Claude 新会话 | 139 | 498k | 12.0M | 78.4k | 9 | ok | 1 error | **没有进展**：工作树 40 分钟未变，最后反复空压缩（`compact_output_chars: 0`） |
| x1r Codex 原生恢复 | 107 | 539k | 14.9M | 20.9k | **0** | ok | **489 passed** | **通过** |
| x1f Codex 新会话 | 136 | 245k | 11.4M | 34.6k | 0 | **失败**（PowerShell 写回 CRLF） | 282 passed / 2 failed | 未通过 |

**原生恢复的 Token 消耗与新会话相近，但进展明显更大**：两次恢复都把任务推进到通过或接近通过，两次新会话都没有通过，其中 Claude 新会话完全停滞。新会话要重新探索（读文件、重新理解 issue）并重做判断，这正是生产中 #1584 反复失败的形态（见 4）。

Codex 原生恢复从开始到验收通过合计：246 次调用，新鲜 input 832k，cache read 29.1M，output 62k，墙钟约 100 分钟（实际 60 + 40，中间间隔另计）。

### 3.3 发现的原生能力问题

1. `codex exec resume` **不沿用原会话的模型**，而是回退到配置默认值；本次被 Magpie 路由到 Copilot，返回 `model_not_supported`。恢复时必须显式传 `-m`。
2. OpenCode 1.19 恢复会话（`run --session <id> --dir <新目录>`）时**忽略 `--dir`，继续写原会话的目录**（实测 `marker.txt` 写进了旧目录）。Nerelan 每次重试都会建新工作树，所以不能直接对 OpenCode 使用原生恢复，否则会改到上一次尝试的工作树。
3. 在 Windows 上没有 Git Bash 时，Codex 与 Claude Subagent 组都会通过 PowerShell 整体重写文件，把 LF 变成 CRLF（s1、x1f）。这会让 `diff --check` 失败，并在 Nerelan 的卫生检查中被拒绝。
4. Codex 对没有内置元数据的模型（所有 Magpie 网关模型），会在 `turn.started` **之前**发出一个 `error` 类型的条目（"Model metadata ... not found"）。Nerelan 的 Codex 解析器把它当作协议错误，导致生产中第一次 Codex 网关审查立即失败（#1828 修复）。

## 4. 同一任务在 Nerelan 生产路径上的记录

`tasks.sqlite3` 只读查询，两个 #1584 目标，2026-11-16 至 11-30：

| 阶段 | 尝试 | 调用 | 新鲜 input | cache read | output | 结果 |
|---|---|---|---|---|---|---|
| 免费模型（OpenCode：deepseek、kimi、trae glm-5.3-max、raccoon、agnes、glm-5-3 组） | 29 | 837 | 5.39M | 56.0M | 164k | 0 次交付：429、900 s 停滞、3600 s 超时、主机关机（`0x40010004`）、额度、分发异常 |
| 11-30 改派 `claude-opus`（Claude Code 订阅，`--restricted` 无 shell），接续保留的工作树 | 1 | — | 154 | 8.55M | 49.6k | 13 分钟 READY_FOR_REVIEW，Nerelan 功能检查（指定测试）退出码 0 |

- 免费模型阶段，**每次重试都是新会话 + 16 KB 上下文包**。例如 11-30 05:10 的尝试，开头是"提示文件第 15 行被截断，让我重新读取目标"。停滞前已接近完成的尝试（11-29 16:16 的最终输出是"失败测试正好覆盖被删掉的 gate"），又被下一次新会话从头理解。
- Opus 能完成，一是模型强，二是 Nerelan 保留了前面失败尝试的工作树（#1817），它是接着做的。但 Opus 没有 shell，无法自己运行测试，测试由 Nerelan 的确定性检查替它运行。
- 同模型（glm-5.3）对比：原生 Codex 单 Agent + 一次原生恢复，用约 0.83M 新鲜 input 完成了验收。Nerelan 在同一类免费模型上累计花了 5.39M 新鲜 input 仍未交付。差距主要来自**会话重建、停滞截断和重试**，而不是 Nerelan 的提示外壳。

## 5. 对 Nerelan 的直接结论

1. **恢复要用原生会话，不能只保留工作树**：对 Claude Code 和 Codex，继续同一会话比"新会话 + 保留工作树 + 上下文包"进展大得多，Token 相近。执行器目前用的是单次模式（`--no-session-persistence`、`--ephemeral`），需要改为保存会话，并在同一绑定、同一工作树的重试时恢复会话。OpenCode 的 `--dir` 问题意味着 OpenCode 的恢复必须让重试复用同一个工作树路径，或者改用服务端 API。
2. **原生 Subagent 不是免费提速**：在 glm-5.3 上，主 Agent 几乎不委派，委派了也没有更快。Nerelan 不需要为单任务内的分工建编排，也不应该默认让执行器开启 Subagent。
3. **Codex × Magpie 是现在最有希望接入生产的原生组合**：它有 Windows 写沙箱、能自己跑测试，本次是唯一通过验收的组。已上线：#1825 网关模式、#1827 不再按 ChatGPT 周额度限速、#1828 解析器修复。
4. **Windows 换行问题需要在执行环境层面解决**：给原生 Agent 提供 Git Bash（Claude 的 `CLAUDE_CODE_GIT_BASH_PATH`），或者在工作树中设置 `core.autocrlf=false` 与 `.gitattributes`；不应该靠提示词约束。

## 6. 未做与局限

- 每组 1 次，模型时间受 Magpie 上游负载影响；没有重复试验，也没有统计显著性。
- 没有在 Nerelan 宿主上用 glm-5.3 网关绑定把同一任务从头跑一遍（#1828 部署后可以做）；第 4 节的 Nerelan 数据来自生产历史，起点和模型不完全相同。
- 没有比较付费模型（Claude 订阅超过 Owner 保留线，ChatGPT 账户在 12-02 前已用尽）。
- 没有评审各组 diff 的代码质量，验收只检查确定性标准。

## 7. 复现

`harness/run.sh <claude|claude-sub|codex> <名称>`。需要 `REPO`（Nerelan 克隆）、`GIT_BASH`，`codex-config.toml` 复制为 `CODEX_HOME/config.toml`（默认 `harness/codex-home`，也可以通过环境变量 `CODEX_HOME` 指定）。Codex 在后台运行时必须关闭 stdin（脚本中已使用 `< /dev/null`），否则会一直停在 "Reading additional input from stdin"。
接续：`KEEP=1 WDIR=<原工作树> RESUME=<会话ID> TMO=2400`（原生恢复），或 `KEEP=1 WDIR=<副本> FRESHCONT=1`（新会话）。
`harness/accept.sh <名称> <标签>` 执行验收，`harness/usage.py` 汇总 stream-json 用量（Claude 网关运行的用量以 Magpie 记录为准）。
`harness/results.txt` 是原始验收行；其中 `x1r rc=1 wall=42s` 一行是未传 `-m` 的失败恢复（见 3.3 第 1 条），之后按正确参数重跑。
