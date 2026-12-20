import { describe, expect, it } from "vitest";
import { homeResetSignalLine } from "@/lib/home-reset-signal";
import type { AccountPool, PoolAccount } from "@/lib/platform-client";

const NOW = Date.parse("2026-12-19T12:00:00Z");

function account(overrides: Partial<PoolAccount> = {}): PoolAccount {
  return {
    account_ref: "codex:default",
    provider: "codex",
    health: "HEALTHY",
    headroom_pct: null,
    next_reset_at: null,
    anomaly_flags: [],
    dispatchable: true,
    admission_evidence: true,
    cooldown: null,
    score: null,
    ...overrides,
  };
}

function pool(overrides: Partial<AccountPool> = {}): AccountPool {
  return {
    source: "read_only",
    monitoring: true,
    summary: null,
    accounts: [],
    budget: null,
    policy: {},
    alerts: { active: [], recent: [] },
    ...overrides,
  };
}

describe("homeResetSignalLine", () => {
  it("reports honestly when pool or future reset times are missing", () => {
    expect(homeResetSignalLine(undefined, NOW)).toBe("暂无重置信息");
    expect(homeResetSignalLine(null, NOW)).toBe("暂无重置信息");
    expect(homeResetSignalLine(pool(), NOW)).toBe("暂无重置信息");
    expect(homeResetSignalLine(pool({ accounts: [account({ next_reset_at: Math.floor((NOW - 60_000) / 1000) })] }), NOW))
      .toBe("暂无重置信息");
  });

  it("formats upcoming Codex reset with headroom hints without inventing missing values", () => {
    const inThreeHours = Math.floor((NOW + 3 * 3_600_000) / 1000);
    expect(homeResetSignalLine(pool({ accounts: [account({ headroom_pct: 15, next_reset_at: inThreeHours })] }), NOW))
      .toBe("Codex 约 3 小时后重置，额度偏紧");
    expect(homeResetSignalLine(pool({ accounts: [account({ headroom_pct: 72, next_reset_at: inThreeHours })] }), NOW))
      .toBe("Codex 约 3 小时后重置，还有富余");
    expect(homeResetSignalLine(pool({ accounts: [account({ headroom_pct: 40, next_reset_at: inThreeHours })] }), NOW))
      .toBe("Codex 约 3 小时后重置，额度适中");
    expect(homeResetSignalLine(pool({ accounts: [account({ headroom_pct: null, next_reset_at: inThreeHours })] }), NOW))
      .toBe("Codex 约 3 小时后重置");
  });

  it("formats sub-hour resets in minutes and prefers the soonest account across providers", () => {
    const in25Min = Math.floor((NOW + 25 * 60_000) / 1000);
    const in5Hours = Math.floor((NOW + 5 * 3_600_000) / 1000);
    const text = homeResetSignalLine(pool({
      accounts: [
        account({ account_ref: "codex:1", provider: "codex", headroom_pct: 60, next_reset_at: in5Hours }),
        account({ account_ref: "claude:1", provider: "claude_code", headroom_pct: 10, next_reset_at: in25Min }),
      ],
    }), NOW);
    expect(text).toBe("Claude Code 约 25 分钟后重置，额度偏紧");
  });

  it("uses an explicit future Codex reset announcement when present", () => {
    const text = homeResetSignalLine(pool({
      codex_reset: { state: "announced", expected_reset_at: "2026-12-19T14:00:00Z", source_url: null },
      accounts: [account({ headroom_pct: 20 })],
    }), NOW);
    expect(text).toBe("Codex 约 2 小时后重置，额度偏紧");
  });

  it("ignores assumed deadlines in favor of observed account times or marks time uncertain", () => {
    const inOneHour = Math.floor((NOW + 3_600_000) / 1000);
    const withObserved = homeResetSignalLine(pool({
      codex_reset: { state: "announced", expected_reset_at: "2026-12-20T12:00:00Z", source_url: null, assumed: true },
      accounts: [account({ headroom_pct: 70, next_reset_at: inOneHour })],
    }), NOW);
    expect(withObserved).toBe("Codex 约 1 小时后重置，还有富余");

    const withoutObserved = homeResetSignalLine(pool({
      codex_reset: { state: "announced", expected_reset_at: "2026-12-20T12:00:00Z", source_url: null, assumed: true },
      accounts: [],
    }), NOW);
    expect(withoutObserved).toBe("Codex 已宣布重置，具体时间待确认");
  });

  it("excludes STALE and UNKNOWN accounts from both reset timing and headroom hints", () => {
    const inTwoHours = Math.floor((NOW + 2 * 3_600_000) / 1000);
    expect(homeResetSignalLine(pool({
      accounts: [
        account({ health: "STALE", headroom_pct: 90, next_reset_at: inTwoHours }),
        account({ account_ref: "codex:2", health: "UNKNOWN", headroom_pct: 80, next_reset_at: inTwoHours }),
      ],
    }), NOW)).toBe("暂无重置信息");

    const announcedWithStaleHeadroom = homeResetSignalLine(pool({
      codex_reset: { state: "announced", expected_reset_at: "2026-12-19T14:00:00Z", source_url: null, assumed: false },
      accounts: [account({ health: "STALE", headroom_pct: 95 })],
    }), NOW);
    expect(announcedWithStaleHeadroom).toBe("Codex 约 2 小时后重置");
  });

  it("ignores null or malformed entries in pool.accounts without throwing", () => {
    const inTwoHours = Math.floor((NOW + 2 * 3_600_000) / 1000);
    const malformed = [
      null,
      undefined,
      "bad-entry",
      account({ provider: "codex", next_reset_at: inTwoHours }),
    ] as unknown as PoolAccount[];
    expect(homeResetSignalLine(pool({ accounts: malformed }), NOW)).toBe("Codex 约 2 小时后重置");
  });
});
