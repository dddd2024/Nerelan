import type { AccountPool, PoolAccount } from "@/lib/platform-client";

const PROVIDER_LABELS: Record<string, string> = {
  codex: "Codex",
  openai: "Codex",
  claude: "Claude Code",
  claude_code: "Claude Code",
  opencode: "OpenCode",
};

function providerLabel(provider: string | null | undefined): string {
  const key = (provider ?? "").trim().toLowerCase();
  if (!key) return "当前助手";
  return PROVIDER_LABELS[key] ?? provider!.trim();
}

function formatWait(remainingMs: number): string {
  const minutes = Math.max(1, Math.round(remainingMs / 60_000));
  if (minutes < 60) return `约 ${minutes} 分钟后重置`;
  const hours = Math.round(remainingMs / 3_600_000);
  if (hours < 48) return `约 ${hours} 小时后重置`;
  const days = Math.round(remainingMs / 86_400_000);
  return `约 ${days} 天后重置`;
}

function headroomHint(pct: number | null | undefined): string {
  if (typeof pct !== "number" || !Number.isFinite(pct)) return "";
  if (pct <= 25) return "，额度偏紧";
  if (pct >= 50) return "，还有富余";
  return "，额度适中";
}

function pickAccount(accounts: PoolAccount[], predicate: (a: PoolAccount) => boolean): PoolAccount | undefined {
  return accounts.find(predicate);
}

/**
 * Plain-language read-only reset signal line for the Home landing view.
 * Reads only the already-fetched `/api/status` pool snapshot; never probes,
 * never reads credentials, and reports "暂无重置信息" when no live future
 * reset timestamp is available.
 */
export function homeResetSignalLine(pool: AccountPool | null | undefined, nowMs: number = Date.now()): string {
  if (!pool) return "暂无重置信息";
  const accounts = Array.isArray(pool.accounts) ? pool.accounts : [];

  // 1. Prefer an explicit Codex reset announcement when it points to the future.
  const announced = pool.codex_reset?.expected_reset_at;
  if (announced) {
    const parsedMs = Date.parse(announced);
    if (Number.isFinite(parsedMs) && parsedMs > nowMs) {
      const codexAccount = pickAccount(accounts, (a) => (a.provider ?? "").toLowerCase() === "codex");
      return `Codex ${formatWait(parsedMs - nowMs)}${headroomHint(codexAccount?.headroom_pct)}`;
    }
  }

  // 2. Otherwise pick the soonest upcoming per-account reset timestamp.
  let soonest: { account: PoolAccount; resetMs: number } | null = null;
  for (const account of accounts) {
    const ts = account.next_reset_at;
    if (typeof ts !== "number" || !Number.isFinite(ts) || ts <= 0) continue;
    const resetMs = ts > 1e12 ? ts : ts * 1000;
    if (resetMs <= nowMs) continue;
    if (!soonest || resetMs < soonest.resetMs) {
      soonest = { account, resetMs };
    }
  }
  if (!soonest) return "暂无重置信息";
  return `${providerLabel(soonest.account.provider)} ${formatWait(soonest.resetMs - nowMs)}${headroomHint(soonest.account.headroom_pct)}`;
}
