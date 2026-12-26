# Nerelan 交接

更新于 2026-12-26。遵守[工作规则](AGENTS.md)和[产品目标](PRODUCT.md)。本页记录进度，不授予执行权限。

**定位**　本地 AI 干活的“防翻车结算台”（兼跨外壳成本验证台），不和官方工具卷通用写代码能力。先复用现成工具，需要模型时优先用一个原生 Agent。

先用 `git status -sb` 和 `git log -1 --oneline` 核对手上的版本，再核对[远端主线](https://github.com/dddd2024/Nerelan/tree/main)。保留旧分支和未提交的工作。下文是产品进度快照，不能据此推断当前部署版本。

## 已完成

- [桌面单次执行](https://github.com/dddd2024/Nerelan/pull/2130)已合入主线。普通桌面单步任务默认只运行一次。已有[中断后保留修改](https://github.com/dddd2024/Nerelan/pull/2135)和[离线网页试用](https://github.com/dddd2024/Nerelan/pull/2138)。
- [#2141](https://github.com/dddd2024/Nerelan/pull/2141) 已合并至 [9c323518](https://github.com/dddd2024/Nerelan/commit/9c32351873abba83a4cf9005ee42e5ed51ef2f03)。普通单任务发给执行器的完整需求从每份 7 或 11 次减到 1 次（14 份真实记录提示词字节减 **88.31%**；仅核对输入，未重跑模型）。
- [#2143](https://github.com/dddd2024/Nerelan/pull/2143) 已合并，区分执行与功能验收，支持隔离会话续做。
  - 拆分 `COMPLETED` 与 `accepted`：仅所有执行任务 `functional_evidence["verified"] is True` 才记 `accepted: True`；“待审查”圆点/进度条改为黄色/中性色。
  - 放开原生 Codex 登录单任务隔离会话记忆（方案 A，不串任务、不碰凭据），续做时只发极简指令。
  - 第 5 题实测（`gpt-6.1-sol`，同 `codex-cli 0.163.0`）：续做非缓存输入 **`9,864` → `3,746`（↓62.0%，缓存命中 `95.1%`）**；另实测发现偶发 ~25 KB `<skills_instructions>` 注入来自 `codex.exe` 自身扫描插件目录，非 Nerelan 代码添加。

## Windows 日常使用

[前四次真实 Codex 执行](https://github.com/dddd2024/Nerelan/issues/1925#issuecomment-8093183943)中，首次超时保留草稿，三次后续需求均经检查保存并打开试用。[第五次修复独立检查发现的漏报](https://github.com/dddd2024/Nerelan/issues/1925#issuecomment-8093308085)。隔离候选验证了[退出后清理](https://github.com/dddd2024/Nerelan/pull/2202)、[执行中重开客户端](https://github.com/dddd2024/Nerelan/pull/2206)和本地续做改需求时同步更新自动标题。生产入口与用户确认仍需单独核对。不要重发这五次任务。

## 下一轮待验证的省额度小实验

每项均先查论文/做小对照，不盲目扩建：
- 极短环境小抄（≤25 行，只写命令与坑、不写总览、拦截密钥）；
- 本地 30 天 `archive/` 目录隔离（AI 默认不扫描）；
- 离线统计重复小动作并让用户确认“以后常用 / 这次就算了”（零模型，不提前盲编译）。

## 待办候选（下轮只挑 1 件开工）

1. 核对桌面入口是否使用受审版本。保留正在运行的服务和已有记录。
2. 给 `critical-user-journey.spec.ts` 补不依赖 `deterministic_fixture` 的功能检查，CI 继续零模型调用。
3. 跑一次“≤25 行环境小抄”小对照。

**尚无结论**　订阅实际扣量、现金与返工率是否稳定改善（共享订阅池单次扣量记为未知）。不把字节或单次调用降幅当作最终省钱证明。
