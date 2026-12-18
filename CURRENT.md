# Nerelan 交接

更新于 2026-12-18。遵守[工作规则](AGENTS.md)和[产品目标](PRODUCT.md)。本页记录进度，不授予执行权限。

**目标**　在同一任务、同一验收标准下，比直接用 Codex 少消耗稀缺额度，少返工，少让用户救场。先复用现成工具，需要模型时优先用一个原生 Agent。

先用 `git status -sb` 和 `git log -1 --oneline` 核对手上的版本，再核对[远端主线](https://github.com/dddd2024/Nerelan/tree/main)。保留旧分支和未提交的工作。下文是产品进度快照，不能据此推断当前部署版本。

## 已完成

- [桌面单次执行](https://github.com/dddd2024/Nerelan/pull/2130)已合入主线。普通桌面单步任务默认只运行一次。已有[中断后保留修改](https://github.com/dddd2024/Nerelan/pull/2135)和[离线网页试用](https://github.com/dddd2024/Nerelan/pull/2138)。
- [#2141](https://github.com/dddd2024/Nerelan/pull/2141) 已合并至 [9c323518](https://github.com/dddd2024/Nerelan/commit/9c32351873abba83a4cf9005ee42e5ed51ef2f03)。普通单任务发给执行器的完整需求从每份 7 或 11 次减到 1 次。14 份真实桌面记录离线回放，提示词合计从 229,433 降至 26,819 字节，减少 **88.31%**。这次只核对了输入，未部署，也未重新运行模型。
- 原始上下文摘要 14/14 匹配。原机项目盘的 `Nerelan-Baselines/20261218-single-prompt/` 下有 `README.md`、`summary.json` 和 `replay.py`。其他电脑可查 PR 和[独立复核](https://github.com/dddd2024/Nerelan/pull/2141#issuecomment-7841662691)。本地样本缺失时说明缺口，别上传私有数据或重跑模型补数。

## 下一步

**等待所有者授权真实额度对照。** 接手时先看最新授权。没有覆盖这次对照的授权时，只核对已有证据、说明缺口，不启动实验。已有明确授权就按其范围继续。交接本身不需要改参数、升级服务或调整科研任务。

授权后，用同一个真实需求、起始提交、模型、可用工具和验收用例，比较精简后的普通单执行器与直接使用 Codex。复用[已有记录和口径](https://github.com/dddd2024/Nerelan/issues/1925)。比较最终通过率、首次通过率、每个验收通过任务的总额度和人工介入时间。计入失败与重试。无法区分同一额度池里的其他用量时记为未知。

**尚无结论**　实际 token、订阅扣量、现金、交付质量和返工率是否改善。不要把字节降幅当作额度节省，也不要直接移除 `--ephemeral`。当前不扩建编排、路由或评测平台。
