# Nerelan 交接

更新于 2026-12-29。遵守[工作规则](AGENTS.md)和[产品目标](PRODUCT.md)。本页记录进度，不授予执行权限。

先用 `git status -sb` 和 `git log -1 --oneline` 核对当前版本，再看[远端主线](https://github.com/dddd2024/Nerelan/tree/main)。保留旧分支和未提交的工作。下文不能用于推断生产版本。

## Windows 日常使用

- 已支持[单次执行](https://github.com/dddd2024/Nerelan/pull/2130)、[中断留稿](https://github.com/dddd2024/Nerelan/pull/2135)、[离线试用](https://github.com/dddd2024/Nerelan/pull/2138)和[原生续做](https://github.com/dddd2024/Nerelan/pull/2143)。单看 `COMPLETED` 不足以验收。
- [交付、退出及重开](https://github.com/dddd2024/Nerelan/issues/1925#issuecomment-8093183943)和[隔离副本升级回滚](https://github.com/dddd2024/Nerelan/issues/1925#issuecomment-8094471465)已验证。见[执行中重开](https://github.com/dddd2024/Nerelan/pull/2206)与[升级处理](https://github.com/dddd2024/Nerelan/pull/2197)。保留生产入口，待用户亲自试用。
- [12 月 26 日文稿配对](https://github.com/dddd2024/Nerelan/issues/1925#issuecomment-8096971597)双方最终各 0/2，Windows 保存问题已由 [#2210](https://github.com/dddd2024/Nerelan/pull/2210) 修复。保留失败，不重发旧任务。
- [#2080 的 Windows 回放](https://github.com/dddd2024/Nerelan/issues/2080)已从任务列表打开 [#1747 的两个改动文件](https://github.com/dddd2024/Nerelan/pull/1747/files)。旧测试不再提示当前 PR 已通过，[本次失败的功能检查](tests/platform_v1/test_functional_target_projection.py)会在证据页展开。使用历史任务库副本和公开关闭记录，未改生产。

## 同质量开销

- [#2141](https://github.com/dddd2024/Nerelan/pull/2141) 的 14 份历史回放显示提示词字节下降 88.31%。[#2212](https://github.com/dddd2024/Nerelan/pull/2212) 修正窗口报表，归属待核的执行记录不相加，独审仍计入。
- [12 月 27 日两组实测](docs/benchmarks/Nerelan-local-pairs-20261227.md)双方首次 1/2、最终 2/2。含修复和独审，直接 Codex 非缓存输入 56,700，Nerelan 64,032。共享订阅实扣、现金、人工分钟仍未知。桌面两次未读到目录，[#2213](https://github.com/dddd2024/Nerelan/pull/2213) 后可选同一模型。未改生产。
- [12 月 29 日只读复核](docs/benchmarks/Nerelan-local-pairs-20261227.md#会话归因复核)已排除其他会话混入的 188 行。63 个响应可按身份核对，仍无逐次订阅扣量。不要为此重发任务。

## 下一项候选

在下一次同类需求上先用已保留的真实反例做功能检查，确认无阻断再独审。保持相同验收标准，记录返工和完整等待。两组已结束，不追加模型尝试，不重开 E1/T2。保留既有待办，包括 `critical-user-journey.spec.ts` 不依赖 `deterministic_fixture` 的检查、无密钥短环境说明（≤25 行）、本地 30 天 `archive/` 隔离和经用户确认的重复操作复用。
