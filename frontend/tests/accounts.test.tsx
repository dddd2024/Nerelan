import { afterEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import { renderWithProviders } from "./test-utils";
import { AccountsPage } from "@/routes/accounts";
import * as client from "@/lib/platform-client";
import type { AccountPool, PoolAccount } from "@/lib/platform-client";

function account(overrides: Partial<PoolAccount> = {}): PoolAccount {
  return {
    account_ref: "codex:1", provider: "codex", health: "HEALTHY", headroom_pct: 40, next_reset_at: null,
    anomaly_flags: [], dispatchable: true, admission_evidence: true, cooldown: null, score: null, ...overrides,
  };
}

function pool(overrides: Partial<AccountPool> = {}): AccountPool {
  return {
    source: "magpie", monitoring: true,
    summary: { total_accounts: 1, dispatchable_accounts: 1, cooling_accounts: 0, best_headroom_pct: 40, earliest_capacity_at: null },
    accounts: [account()], budget: null, policy: {}, alerts: { active: [], recent: [] }, ...overrides,
  };
}

function mount(value: AccountPool) {
  vi.spyOn(client, "fetchAccountPool").mockResolvedValue(value);
  renderWithProviders(<AccountsPage />);
}

afterEach(() => vi.restoreAllMocks());

describe("Accounts page", () => {
  it("summarizes the pool and states where the data came from", async () => {
    mount(pool({ summary: { total_accounts: 11, dispatchable_accounts: 6, cooling_accounts: 2, best_headroom_pct: 99.6, earliest_capacity_at: null } }));
    const summary = await screen.findByTestId("pool-dispatchable");
    expect(summary).toHaveTextContent("6 / 11");
    expect(summary.parentElement).toHaveTextContent("健康筛查通过");
    expect(summary.parentElement).not.toHaveTextContent("可派发账户");
    expect(screen.getByText(/健康与冷却筛查/)).toHaveTextContent("具体任务仍需通过派发检查");
    expect(screen.getByText("2 个冷却中")).toBeInTheDocument();
    expect(screen.getByTestId("pool-best-headroom")).toHaveTextContent("100%");
    expect(screen.getByText("数据来自 Magpie")).toBeInTheDocument();
  });

  it("shows unverified offer leads without claiming account entitlement or a price", async () => {
    const source = "https://x.com/thsottiaux/status/2131467464085262744";
    mount(pool({ codex_offer_status: "FRESH", codex_offer_checked_at: "2026-12-12T01:02:00Z", codex_offer_leads: [
      { source_url: source, published_at: "2026-12-12T01:00:00Z", kind: "usage_multiplier",
        models_mentioned: ["gpt-6.3-astra"], announced_usage_multiple: 3, verification: "unverified" },
      { source_url: source.replace(/4$/, "5"), published_at: "2026-12-11T01:00:00Z", kind: "price_or_credit_change",
        models_mentioned: [], announced_usage_multiple: null, verification: "unverified" },
      { source_url: "https://example.com/not-the-source", published_at: "2026-12-11T01:00:00Z", kind: "price_or_credit_change",
        models_mentioned: ["hidden-control"], announced_usage_multiple: null, verification: "unverified" },
    ] }));
    const section = within(await screen.findByRole("region", { name: "Codex 公告线索" }));
    expect(section.getByText("公告提到 3 倍订阅用量")).toBeVisible();
    expect(section.getByText("gpt-6.3-astra")).toBeVisible();
    expect(section.getByText("价格或点数变动线索")).toBeVisible();
    expect(section.getByText(/尚未核实当前账户是否适用/)).toBeVisible();
    expect(section.queryByText("hidden-control")).not.toBeInTheDocument();
    expect(section.getAllByRole("link", { name: "原公告" })).toHaveLength(2);
    expect(section.getAllByRole("link", { name: "原公告" })[0]).toHaveAttribute("href", source);
    expect(screen.queryByTestId("pool-codex-reset")).not.toBeInTheDocument();
  });

  it.each(["STALE", "UNKNOWN", undefined] as const)("hides retained leads with source status %s", async (state) => {
    mount(pool({ codex_offer_status: state, codex_offer_checked_at: "2026-12-12T01:02:00Z", codex_offer_leads: [
      { source_url: "https://x.com/thsottiaux/status/2131467464085262744", published_at: "2026-12-12T01:00:00Z",
        kind: "usage_multiplier", models_mentioned: ["gpt-6.3-astra"], announced_usage_multiple: 3, verification: "unverified" },
    ] }));
    await screen.findByTestId("pool-dispatchable");
    expect(screen.queryByRole("region", { name: "Codex 公告线索" })).not.toBeInTheDocument();
    expect(screen.queryByTestId("pool-codex-reset")).not.toBeInTheDocument();
  });

  it("omits the offer section if an older host does not return leads", async () => {
    mount(pool());
    await screen.findByTestId("pool-dispatchable");
    expect(screen.queryByRole("region", { name: "Codex 公告线索" })).not.toBeInTheDocument();
  });

  it("lists quota resets seen in the accounts' own readings", async () => {
    mount(pool({ quota_resets: [{ account_ref: "a", provider: "antigravity-bridge", window: "Gemini · 7 days", kind: "early",
      used_before: 83.93, used_after: 0, observed_at: "2026-11-24T03:51:08Z",
      previous_resets_at: "2026-11-29T05:16:20Z", resets_at: "2026-12-01T03:51:07Z" }] }));
    expect(await screen.findByTestId("pool-quota-resets"))
      .toHaveTextContent("antigravity-bridge 的 Gemini · 7 days 额度提前重置：已用 84% → 0%");
  });

  it("keeps unknown headroom unknown instead of showing zero", async () => {
    mount(pool({ accounts: [account({ health: "STALE", headroom_pct: null, dispatchable: false })] }));
    const row = await screen.findByTestId("pool-account-codex");
    expect(within(row).getByText("未知")).toBeInTheDocument();
    expect(within(row).queryByText("0%")).not.toBeInTheDocument();
    expect(within(row).getByText("数据过期")).toBeInTheDocument();
  });

  it("marks an expired local percentage as historical and never promises its reset", async () => {
    const reading = account({ health: "STALE", dispatchable: false, headroom_pct: 88, next_reset_at: 1 });
    mount(pool({ source: "observations", accounts: [reading],
      summary: { total_accounts: 1, dispatchable_accounts: 0, cooling_accounts: 0, best_headroom_pct: null, earliest_capacity_at: 1 } }));
    const row = await screen.findByTestId("pool-account-codex");
    expect(within(row).getByText("数据过期")).toBeVisible();
    expect(within(row).getByText("上次读数 88%")).toBeVisible();
    expect(within(row).getAllByRole("cell")[2]).toHaveTextContent("未知");
    expect(row).not.toHaveTextContent("即将");
    expect(screen.getByTestId("pool-next-capacity")).toHaveTextContent("未知");
    expect(reading.headroom_pct).toBe(88);
  });

  it("keeps a fresh zero and its reset separate from an unknown account", async () => {
    const future = Date.now() / 1000 + 3600;
    mount(pool({ accounts: [
      account({ health: "EXHAUSTED", dispatchable: false, headroom_pct: 0, next_reset_at: future }),
      account({ account_ref: "other:1", provider: "another", health: "UNKNOWN", dispatchable: false, headroom_pct: 65 }),
    ], summary: { total_accounts: 2, dispatchable_accounts: 0, best_headroom_pct: null, cooling_accounts: 0, earliest_capacity_at: future } }));
    expect(await screen.findByTestId("pool-account-codex")).toHaveTextContent("0%");
    expect(screen.getByTestId("pool-next-capacity")).not.toHaveTextContent("未知");
    const row = screen.getByTestId("pool-account-another");
    expect(within(row).getAllByRole("cell")[2]).toHaveTextContent("未知");
    expect(row).not.toHaveTextContent("65%");
  });

  it("marks accounts that never reach admission as observed only", async () => {
    mount(pool({ accounts: [account({ provider: "workbuddy", admission_evidence: false })] }));
    expect(within(await screen.findByTestId("pool-account-workbuddy")).getByText("仅观测")).toBeInTheDocument();
  });

  it("distinguishes quarantine from an ordinary cooldown", async () => {
    const until = Date.now() / 1000 + 600;
    mount(pool({ accounts: [
      account({ cooldown: { until, kind: "account_abnormal", tier: "quarantine", streak: 1 } }),
      account({ account_ref: "claude:1", provider: "claude", cooldown: { until, kind: "task_failed", tier: "transient", streak: 1 } }),
    ] }));
    expect(within(await screen.findByTestId("pool-account-codex")).getByText(/隔离中/)).toBeInTheDocument();
    expect(within(screen.getByTestId("pool-account-claude")).getByText(/冷却中/)).toBeInTheDocument();
  });

  it("explains a weekly pacing hold and stays quiet when on pace", async () => {
    const now = Date.now() / 1000;
    mount(pool({ accounts: [
      account({ weekly_pace: { used: 0.74, deviation: 0.2, line: 0.58, held_until: now + 7200, resets_at: now + 86400 },
                reset_cards: { count: 2, next_expires_at: new Date((now + 3 * 86400) * 1000).toISOString() } }),
      account({ account_ref: "claude:1", provider: "claude",
                weekly_pace: { used: 0.69, deviation: -0.29, line: 0.87, held_until: null, resets_at: now + 86400 } }),
    ] }));
    expect(await screen.findByTestId("pool-pace-codex")).toHaveTextContent("配速 +20%，暂停派发，预计2 小时后恢复派发");
    expect(screen.getByTestId("pool-pace-claude")).toHaveTextContent("配速 −29%");
    expect(screen.getByTestId("pool-pace-claude")).not.toHaveTextContent("暂停");
    expect(screen.getByTestId("pool-cards-codex")).toHaveTextContent("重置卡 2 张，最早 3 天后过期");
    expect(screen.queryByTestId("pool-cards-claude")).not.toBeInTheDocument();
  });

  it("reports feedback only when attempts exist", async () => {
    mount(pool({ accounts: [
      account({ score: { attempts: 4, successes: 3, reliability: 0.75, mean_cost_units: null, mean_wall_seconds: 2 } }),
      account({ account_ref: "claude:1", provider: "claude" }),
    ] }));
    expect(within(await screen.findByTestId("pool-account-codex")).getByText("75% 成功 · 4 次 · 2.0 秒")).toBeInTheDocument();
    expect(within(screen.getByTestId("pool-account-claude")).getByText("暂无反馈")).toBeInTheDocument();
  });

  it("drops the feedback column while no account has feedback, and explains a pace hold past a reset", async () => {
    const now = Date.now() / 1000;
    mount(pool({ accounts: [
      account({ next_reset_at: now + 3 * 3600,
                weekly_pace: { used: 0.9, deviation: 0.3, line: 0.58, held_until: now + 2 * 86400, resets_at: now + 3 * 86400 } }),
    ] }));
    expect(await screen.findByTestId("pool-account-codex")).toBeInTheDocument();
    expect(screen.queryByText("运行反馈")).not.toBeInTheDocument();
    expect(screen.getByTestId("pool-reset-note-codex")).toHaveTextContent("要等本周配速回落才恢复派发");
  });

  it("keeps alert codes out of the sentence", async () => {
    mount(pool({ alerts: { active: [
      { code: "goals_stranded", severity: "warning", subject: "goals", detail: "2 个目标还有未完成的任务", since: 1 },
    ], recent: [] } }));
    const row = await screen.findByTestId("pool-alert-goals_stranded");
    expect(row).toHaveTextContent("2 个目标还有未完成的任务");
    expect(row).not.toHaveTextContent("goals_stranded");
    expect(row).toHaveAttribute("title", "goals_stranded");
  });

  it("lists active alerts with their severity", async () => {
    mount(pool({ alerts: { active: [
      { code: "pool_no_usable_account", severity: "critical", subject: "pool", detail: "没有可派发账户", since: 1 },
    ], recent: [] } }));
    expect(await screen.findByTestId("pool-alert-pool_no_usable_account")).toHaveAttribute("data-severity", "critical");
    expect(screen.getByTestId("pool-alert-count")).toHaveTextContent("1");
    expect(screen.queryByTestId("pool-no-alerts")).not.toBeInTheDocument();
  });

  it("says so when the monitor thread is not running", async () => {
    mount(pool({ monitoring: false }));
    expect(await screen.findByText("监控线程未运行")).toBeInTheDocument();
    expect(screen.getByTestId("pool-no-alerts")).toBeInTheDocument();
  });

  it("shows the enforced budget and an uncapped one honestly", async () => {
    mount(pool({ budget: { max_cost_micro_units: 5_000_000, remaining_cost_micro_units: 1_500_000, max_token_units: null, remaining_token_units: null } }));
    expect(await screen.findByTestId("pool-budget-cost")).toHaveTextContent("成本：剩余 1.50 / 5.00");
    expect(screen.getByText("Token：未设上限")).toBeInTheDocument();
  });

  it("shows the policy version and offers no rollback control in the browser", async () => {
    mount(pool({ policy: { enabled: true, revision: 3, effective: { reliability_weight: 0.55, cost_weight: 0.3, latency_weight: 0.15 } } }));
    expect(await screen.findByTestId("pool-policy-state")).toHaveTextContent("自进化已开启 · 版本 3");
    expect(screen.queryByRole("button", { name: /回滚/ })).not.toBeInTheDocument();
  });

  it("explains an unavailable source and an empty pool", async () => {
    mount(pool({ source: "unavailable", summary: null, accounts: [] }));
    expect(await screen.findByText("账户状态暂时无法读取")).toBeInTheDocument();
    expect(screen.getByText(/还没有账户/)).toBeInTheDocument();
    expect(screen.getByTestId("pool-dispatchable")).toHaveTextContent("—");
  });

  it("labels last-known rows when the source stops answering", async () => {
    mount(pool({ source: "unavailable" }));
    expect(await screen.findByText("账户状态暂时无法读取，显示最近一次结果")).toBeInTheDocument();
    expect(screen.getByTestId("pool-account-codex")).toBeInTheDocument();
  });

  it("says Codex is released while an announced reset drains it", async () => {
    mount(pool({ accounts: [account({ weekly_pace: { used: 0.74, deviation: 0.26, line: 0.58, held_until: null,
                                                     resets_at: Date.now() / 1000 + 86400, draining: true } })] }));
    expect(await screen.findByTestId("pool-pace-codex")).toHaveTextContent("配速 +26%，已宣布重置，放开使用至 3%");
  });

  it("shows a current Codex reset announcement and nothing without one", async () => {
    mount(pool({ codex_reset: { state: "PLAN_ONLY", expected_reset_at: "2026-11-08T15:00:00Z",
                                source_url: "https://x.com/thsottiaux/status/1", assumed: true } }));
    expect(await screen.findByTestId("pool-codex-reset")).toHaveTextContent("Codex 已宣布提前重置");
    expect(screen.getByRole("link", { name: "公告" })).toHaveAttribute("href", "https://x.com/thsottiaux/status/1");
  });

  it("does not show an empty pool when the first read fails", async () => {
    vi.spyOn(client, "fetchAccountPool").mockRejectedValue(new Error("down"));
    renderWithProviders(<AccountsPage />);
    expect(await screen.findByText("账户状态读取失败")).toBeInTheDocument();
    expect(screen.queryByText(/还没有账户/)).not.toBeInTheDocument();
  });
});
