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

[前四次真实 Codex 执行](https://github.com/dddd2024/Nerelan/issues/1925#issuecomment-8093183943)，首次超时留稿，三次续做均经检查、保存和试用。[第五次修复漏报](https://github.com/dddd2024/Nerelan/issues/1925#issuecomment-8093308085)。已验证[退出清理](https://github.com/dddd2024/Nerelan/pull/2202)、[执行中重开](https://github.com/dddd2024/Nerelan/pull/2206)和续做标题同步。勿重发任务。

[#2197](https://github.com/dddd2024/Nerelan/pull/2197) 已合并。[隔离版](https://github.com/dddd2024/Nerelan/issues/1925#issuecomment-8094471465)副本从 `03b5b1bb` 升至 `b8d5713c`，保留 5 条任务和 4 个版本。误开快捷方式未中断无模型任务。快照可恢复旧版，有新记录时只回滚程序。生产未动，待用户试用。

[文稿项目首轮配对](https://github.com/dddd2024/Nerelan/issues/1925#issuecomment-8096326332)两边均未通过独立审查。隔离实测中，pytest 改用当次临时目录后可检查原候选。保留首次保存失败和监督介入记录，勿重发。

## 待办候选

1. 给 `critical-user-journey.spec.ts` 补不依赖 `deterministic_fixture` 的功能检查，CI 继续零模型调用。
2. 省额度小实验仍待对照。候选包括不含密钥的短环境说明（≤25 行）、本地 30 天 `archive/` 隔离和经用户确认复用的重复操作。

**尚无结论**　订阅实际扣量、现金与返工率是否稳定改善（共享订阅池单次扣量记为未知）。不把字节或单次调用降幅当作最终省钱证明。
