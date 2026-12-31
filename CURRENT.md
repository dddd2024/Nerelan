# Nerelan 交接

更新于 2026-12-31。遵守[工作规则](AGENTS.md)和[产品目标](PRODUCT.md)。本页记录进度，不授予执行权限。

用 `git status -sb`、`git log -1 --oneline` 核对[主线](https://github.com/dddd2024/Nerelan/tree/main)。保留分支及改动，生产版本另查。

## Windows 日常使用

- 桌面[新建目标](frontend/tests/desktop-project-target.test.tsx)可切换已有文件夹或新建离线工具。开始才创建空项目，普通单任务直接启动并使用账号额度。核对[操作说明](README.md#quick-start)，勿将演示计划等同于实际交付。
- 已支持[单次执行](https://github.com/dddd2024/Nerelan/pull/2130)、[中断留稿](https://github.com/dddd2024/Nerelan/pull/2135)、[离线试用](https://github.com/dddd2024/Nerelan/pull/2138)和[原生续做](https://github.com/dddd2024/Nerelan/pull/2143)。单看 `COMPLETED` 不足以验收。
- [交付、退出及重开](https://github.com/dddd2024/Nerelan/issues/1925#issuecomment-8093183943)和[隔离副本升级回滚](https://github.com/dddd2024/Nerelan/issues/1925#issuecomment-8094471465)已验证。见[执行中重开](https://github.com/dddd2024/Nerelan/pull/2206)与[升级处理](https://github.com/dddd2024/Nerelan/pull/2197)。保留生产入口，待用户亲自试用。
- [12 月 26 日文稿配对](https://github.com/dddd2024/Nerelan/issues/1925#issuecomment-8096971597)双方最终各 0/2，Windows 保存问题已由 [#2210](https://github.com/dddd2024/Nerelan/pull/2210) 修复。保留失败，不重发旧任务。
- [任务回放](https://github.com/dddd2024/Nerelan/pull/2227)已核对 GitHub 差异页，展开本次失败，旧测试不证明当前 PR 通过。
- [手动归档](https://github.com/dddd2024/Nerelan/pull/2230)跳过 NTFS 联接。未启用自动归档。

## 同质量开销

- [#2141](https://github.com/dddd2024/Nerelan/pull/2141) 回放 14 份，提示词字节降 88.31%。[运行与窗口](tests/platform_v1/test_window_report.py)分列来源，同角色缺项保留有据小计。[续做](tests/platform_v1/test_resume_usage_accounting.py)不重计共享会话。
- [12 月 27 日两组实测](docs/benchmarks/Nerelan-local-pairs-20261227.md)双方首次 1/2、最终 2/2。含修复和独审，直接 Codex 非缓存输入 56,700，Nerelan 64,032。共享订阅实扣、现金、人工分钟仍未知。桌面两次未读到目录，[#2213](https://github.com/dddd2024/Nerelan/pull/2213) 后可选同一模型。未改生产。
- [账本](docs/benchmarks/Nerelan-local-pairs-20261227.md#会话归因复核)排除 188 行错归，补回 6 条，回放 63/63。[列价](tests/platform_v1/test_usage_ledger.py)含独审。[预算](tests/platform_v1/test_real_settlement_wiring.py)保留费用下限。实扣未知，勿重发任务。

## 下一项候选

同类需求先跑已有反例再独审，保持验收标准，记录返工和完整等待。两组已结束，不追加模型尝试，不重开 E1/T2。

[独立演示](frontend/e2e/home.spec.ts)已从首页输入走到计划确认，不接宿主。保留待办：`critical-user-journey.spec.ts` 去除预填、无密钥短环境说明（≤25 行）、本地 30 天 `archive/` 隔离和经用户确认的重复操作复用。
