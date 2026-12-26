# Nerelan 交接

更新于 2026-12-26。遵守[工作规则](AGENTS.md)和[产品目标](PRODUCT.md)。本页记录进度，不授予执行权限。

优先复用现成工具。需要模型时优先用一个原生 Agent。

先用 `git status -sb` 和 `git log -1 --oneline` 核对手上的版本，再核对[远端主线](https://github.com/dddd2024/Nerelan/tree/main)。保留旧分支和未提交的工作。下文是产品进度快照，不能据此推断当前部署版本。

## 已完成

- [桌面单次执行](https://github.com/dddd2024/Nerelan/pull/2130)已合入主线。普通桌面单步任务默认只运行一次。已有[中断后保留修改](https://github.com/dddd2024/Nerelan/pull/2135)和[离线网页试用](https://github.com/dddd2024/Nerelan/pull/2138)。
- [#2141](https://github.com/dddd2024/Nerelan/pull/2141) 已合并。普通单任务只发送一次完整需求。14 份历史记录的提示词字节减少 88.31%，未重跑模型。
- [#2143](https://github.com/dddd2024/Nerelan/pull/2143) 已合并。原生 Codex 支持隔离会话续做。只有所有执行任务的功能证据均通过才记为 `accepted`，单看 `COMPLETED` 不够。
  - 历史第 5 题使用 `gpt-6.1-sol` 和 CLI 0.163.0，续做非缓存输入由 9,864 降到 3,746，缓存命中率 95.1%。CLI 扫描插件时偶发约 25 KB 技能前缀，核算时分开记。

## Windows 日常使用

[前四次真实 Codex 执行](https://github.com/dddd2024/Nerelan/issues/1925#issuecomment-8093183943)中，首次超时保留草稿，三次后续需求均经检查保存并打开试用。[第五次修复独立检查发现的漏报](https://github.com/dddd2024/Nerelan/issues/1925#issuecomment-8093308085)。隔离候选验证了[退出后清理](https://github.com/dddd2024/Nerelan/pull/2202)、[执行中重开客户端](https://github.com/dddd2024/Nerelan/pull/2206)和本地续做改需求时同步更新自动标题。生产入口与用户确认仍需单独核对。不要重发这五次任务。

[文稿项目首轮配对](https://github.com/dddd2024/Nerelan/issues/1925#issuecomment-8096326332)两边均未通过独立审查。隔离实测确认，pytest 使用本次执行的临时目录后，宿主能检查相同的候选文件。保留首次保存失败和监督介入记录，勿重发任务。

## 待办候选

1. 用 [#2197](https://github.com/dddd2024/Nerelan/pull/2197) 的快捷方式保护核对隔离版升级与回滚，保留原生产入口。
2. 给 `critical-user-journey.spec.ts` 补不依赖 `deterministic_fixture` 的功能检查，CI 继续零模型调用。
3. 省额度小实验仍待对照。候选包括不含密钥的短环境说明（≤25 行）、本地 30 天 `archive/` 隔离和经用户确认复用的重复操作。

**尚无结论**　订阅实际扣量、现金与返工率是否稳定改善（共享订阅池单次扣量记为未知）。不把字节或单次调用降幅当作最终省钱证明。
