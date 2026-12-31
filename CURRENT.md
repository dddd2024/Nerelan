# Nerelan 交接

更新于 2026-12-31。遵守[工作规则](AGENTS.md)和[产品目标](PRODUCT.md)。本页记录进度，不授予执行权限。

核对[主线](https://github.com/dddd2024/Nerelan/tree/main)，保留现有改动，生产版本另查。

## Windows 日常使用

- [日常入口](README.md#windows-日常版)只开已验收版本，切换前备份。

- [桌面](https://github.com/dddd2024/Nerelan/pull/2246)可先[存草稿](README.md)，开始会用额度。按提交号试用，未测项待确认。
- 已支持[单次执行](https://github.com/dddd2024/Nerelan/pull/2130)、[中断留稿](https://github.com/dddd2024/Nerelan/pull/2135)、[离线试用](https://github.com/dddd2024/Nerelan/pull/2138)和[原生续做](https://github.com/dddd2024/Nerelan/pull/2143)。单看 `COMPLETED` 不足以验收。
- [交付、退出及重开](https://github.com/dddd2024/Nerelan/issues/1925#issuecomment-8093183943)和[隔离副本升级回滚](https://github.com/dddd2024/Nerelan/issues/1925#issuecomment-8094471465)已验证。生产保留，待用户试用。
- [12 月 26 日文稿配对](https://github.com/dddd2024/Nerelan/issues/1925#issuecomment-8096971597)双方最终各 0/2，Windows 保存问题已由 [#2210](https://github.com/dddd2024/Nerelan/pull/2210) 修复。保留失败，不重发旧任务。
- [任务回放](https://github.com/dddd2024/Nerelan/pull/2227)已核对 GitHub 差异页，展开本次失败，旧测试不证明当前 PR 通过。
- [手动归档](https://github.com/dddd2024/Nerelan/pull/2230)跳过 NTFS 联接。未启用自动归档。

## 同质量开销

- [#2141](https://github.com/dddd2024/Nerelan/pull/2141) 回放 14 份，提示词字节降 88.31%。[运行与窗口](tests/platform_v1/test_window_report.py)分列来源，同角色缺项保留有据小计。[续做](tests/platform_v1/test_resume_usage_accounting.py)不重计共享会话。
- [12 月 27 日两组实测](docs/benchmarks/Nerelan-local-pairs-20261227.md)双方首次 1/2、最终 2/2。含修复和独审，直接 Codex 非缓存输入 56,700，Nerelan 64,032。共享订阅实扣、现金、人工分钟仍未知。桌面两次未读到目录，[#2213](https://github.com/dddd2024/Nerelan/pull/2213) 后可选同一模型。未改生产。
- [账本](docs/benchmarks/Nerelan-local-pairs-20261227.md#会话归因复核)排除 188 行错归，补回 6 条，回放 63/63。[列价](tests/platform_v1/test_usage_ledger.py)含独审。[预算](tests/platform_v1/test_real_settlement_wiring.py)保留费用下限。实扣未知，勿重发任务。

## 下一项候选

新需求先测反例再独审。记录返工和等待。旧任务不追加模型尝试，不重开 E1/T2。

[独立演示](frontend/e2e/critical-user-journey.spec.ts)从输入需求走到[单步执行](frontend/tests/goal-timeline.test.tsx)和回看记录，不接宿主。保留待办：无密钥短环境说明（≤25 行）、本地 30 天 `archive/` 隔离和经用户确认的重复操作复用。
