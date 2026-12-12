/**
 * Truthful usage and quota diagnostics (#1269, deliverable D).
 *
 * The Owner saw "0 tokens / unknown cost" and "Magpie 外部数据 不可用" and
 * could not tell a measured zero from a missing measurement. This module turns
 * the read-only `/api/resources` view into one explicit state per source, so
 * the UI can say which of these it is showing:
 *
 * - `OBSERVED`     a fresh reading from a named source.
 * - `ZERO`         the source ran and recorded nothing. Not the same as unknown.
 * - `STALE`        a reading exists but is older than the freshness window.
 * - `UNKNOWN`      no source could supply a value.
 * - `DISABLED`     the source is switched off.
 * - `UNREACHABLE`  the source is configured but could not be read.
 * - `NO_ACCOUNT`   the source has no account or credential behind it.
 *
 * Nothing here invents a number. Every state carries the reason the host gave
 * and the time of the reading it used.
 */
import type {
  MagpieSnapshot,
  Quota,
  Resource,
  ResourceOverview,
  TokenCounters,
} from "@/lib/resources";

export type DiagnosticState =
  | "OBSERVED"
  | "ZERO"
  | "STALE"
  | "UNKNOWN"
  | "DISABLED"
  | "UNREACHABLE"
  | "NO_ACCOUNT";

export type DiagnosticKind = "usage" | "quota" | "external";

export interface SourceDiagnostic {
  id: string;
  label: string;
  kind: DiagnosticKind;
  state: DiagnosticState;
  /** One sentence saying what this state means. Never a number claim. */
  detail: string;
  /** What the Owner can do next, or null when there is nothing to do. */
  action: string | null;
  /** The reading's own timestamp, when the source supplied one. */
  observedAt: string | null;
  /** Observed tokens; null means unknown, never zero. */
  tokens: number | null;
  /** Estimated cost in USD; null means unknown, never zero. */
  costUsd: number | null;
  /** Whether the cost figure is an estimate rather than an observed amount. */
  costIsEstimate: boolean;
}

export interface BackendOrigin {
  /** The service the host reports, e.g. `reverse-agent-platform-v2`. */
  service: string;
  /** The host's own instance identity (which workspace answered). */
  instanceId: string;
  instanceKind: string;
  /** The API base the UI read. */
  apiBase: string;
  /** The external source version, when the host reports one. */
  externalVersion: string | null;
}

export interface UsageDiagnostics {
  origin: BackendOrigin;
  usage: SourceDiagnostic;
  quota: SourceDiagnostic;
  magpie: SourceDiagnostic;
  connections: SourceDiagnostic[];
}

/** A quota or account reading older than this is shown as stale, not current. */
export const FRESHNESS_WINDOW_MS = 6 * 60 * 60 * 1000;

export const STATE_LABELS: Record<DiagnosticState, string> = {
  OBSERVED: "已观测",
  ZERO: "观测为零",
  STALE: "数据已过期",
  UNKNOWN: "未知",
  DISABLED: "未启用",
  UNREACHABLE: "无法访问",
  NO_ACCOUNT: "没有账号",
};

function tokenTotal(tokens: TokenCounters | null): number | null {
  if (!tokens) return null;
  return tokens.input + tokens.cacheRead + tokens.cacheWrite + tokens.output;
}

function isStale(observedAt: string | null, now: number, windowMs: number): boolean {
  if (!observedAt) return false;
  const parsed = Date.parse(observedAt);
  if (!Number.isFinite(parsed)) return false;
  return now - parsed > windowMs;
}

function observedAge(observedAt: string | null): string | null {
  if (!observedAt) return null;
  const parsed = Date.parse(observedAt);
  if (!Number.isFinite(parsed)) return null;
  return new Date(parsed).toISOString();
}
/**
 * The usage state of one connection.
 *
 * `tasksWithTokens` is the host's own metering counter. A connection that
 * produced no metered task is a measured zero, not an unknown one; a
 * connection with no credential behind it cannot be measured at all.
 */
export function connectionUsageDiagnostic(
  resource: Resource,
): SourceDiagnostic {
  const base = {
    id: resource.connectionId,
    label: resource.name || resource.connectionId,
    kind: "usage" as const,
    observedAt: null,
    tokens: null,
    costUsd: null,
    costIsEstimate: false,
  };
  if (!resource.enabled) {
    return {
      ...base,
      state: "DISABLED",
      detail: "连接已停用，主机不再使用它。",
      action: "在「AI 资源与账号」里启用这个连接。",
    };
  }
  if (!resource.credentialConfigured) {
    return {
      ...base,
      state: "NO_ACCOUNT",
      detail: "这个连接还没有配置凭据，用量无法计量。",
      action: "在「AI 资源与账号」里补上凭据或登录对应账号。",
    };
  }
  if (resource.tasksWithTokens === null) {
    return {
      ...base,
      state: "UNKNOWN",
      detail: "本地计量来源没有返回有效的任务数，用量未知。",
      action: "检查本地计量来源后刷新。",
    };
  }
  const tokens = tokenTotal(resource.tokens);
  const cost = resource.equivalentCost;
  const hasCost = cost !== null && cost.usd !== null;
  if (resource.tasksWithTokens === 0) {
    return {
      ...base,
      state: "ZERO",
      tokens,
      costUsd: hasCost ? cost.usd : null,
      costIsEstimate: hasCost && cost.state !== "UNKNOWN",
      detail:
        "本地计量记录为 0：这个连接还没有跑过任何被计量的任务。" +
        "这不等于厂商账单为 0。",
      action: null,
    };
  }
  return {
    ...base,
    state: "OBSERVED",
    tokens,
    costUsd: hasCost ? cost.usd : null,
    costIsEstimate: hasCost && cost.state !== "UNKNOWN",
    detail: hasCost
      ? `本地计量到 ${resource.tasksWithTokens} 个任务；成本是按厂商公开价格折算的估算值。`
      : `本地计量到 ${resource.tasksWithTokens} 个任务；成本未知。`,
    action: hasCost ? null : "价格表里没有这个模型，所以成本无法折算。",
  };
}

/**
 * The quota state of one connection.
 *
 * The host's own quota reason decides the state; the reading's age decides
 * whether a fresh reading is still fresh.
 */
export function connectionQuotaDiagnostic(
  resource: Resource,
  now: number = Date.now(),
): SourceDiagnostic {
  const base = {
    id: resource.connectionId,
    label: resource.name || resource.connectionId,
    kind: "quota" as const,
    observedAt: null,
    tokens: null,
    costUsd: null,
    costIsEstimate: false,
  };
  if (!resource.enabled) {
    return {
      ...base,
      state: "DISABLED",
      detail: "连接已停用，主机不会消耗它的额度。",
      action: "在「AI 资源与账号」里启用这个连接。",
    };
  }
  if (!resource.credentialConfigured) {
    return {
      ...base,
      state: "NO_ACCOUNT",
      detail: "这个连接背后没有账号，额度无从读取。",
      action: "先为这个连接登录账号或填入凭据。",
    };
  }
  const quota: Quota = resource.quota;
  const observedAt = observedAge(quota.observedAt);
  if (quota.state !== "OBSERVED") {
    const reason = quota.reason ?? "";
    if (reason === "api_key_has_no_subscription_window") {
      return {
        ...base,
        state: "NO_ACCOUNT",
        detail: "这个连接按量计费，没有订阅额度窗口。",
        action: null,
      };
    }
    return {
      ...base,
      state: "UNKNOWN",
      detail: reason
        ? `官方额度来源没有给出数值：${reason}`
        : "官方额度来源没有给出数值。",
      action: "跑一次任务后，额度窗口会出现。",
    };
  }
  if (isStale(quota.observedAt, now, FRESHNESS_WINDOW_MS)) {
    return {
      ...base,
      state: "STALE",
      observedAt,
      detail: `这是 ${quota.observedAt} 的读数，已经不是当前额度。`,
      action: "重新读取一次额度。",
    };
  }
  const window = quota.windows[0];
  const used = window?.usedPercent;
  return {
    ...base,
    state: "OBSERVED",
    observedAt,
    detail:
      used !== null && used !== undefined
        ? `官方读数：已用 ${Math.round(used)}%。`
        : "官方额度来源已给出读数。",
    action: null,
  };
}

/**
 * The external (Magpie) source state.
 *
 * `magpie_not_enabled` means the Owner's host has Magpie switched off. That
 * is a configuration fact, not evidence that any account has no usage.
 */
export function magpieDiagnostic(
  snapshot: MagpieSnapshot | null | undefined,
  now: number = Date.now(),
): SourceDiagnostic {
  const base = {
    id: "magpie",
    label: "Magpie 外部数据",
    kind: "external" as const,
    observedAt: null,
    tokens: null,
    costUsd: null,
    costIsEstimate: false,
  };
  if (!snapshot) {
    return {
      ...base,
      state: "UNKNOWN",
      detail: "主机没有返回外部数据源的读数。",
      action: "在「AI 资源与账号」里检查 Magpie 的配置。",
    };
  }
  const status = (snapshot.status ?? "").toLowerCase();
  if (
    status === "disabled" ||
    status === "magpie_disabled" ||
    snapshot.reason === "magpie_not_enabled"
  ) {
    return {
      ...base,
      state: "DISABLED",
      detail: "这台主机没有启用 Magpie，外部账号与模型数据不会出现在这里。",
      action: "在「AI 资源与账号」里启用 Magpie 并配置可执行文件与地址。",
    };
  }
  if (status === "unavailable" || status === "unreachable" || status === "start_failed") {
    return {
      ...base,
      state: "UNREACHABLE",
      detail: snapshot.reason
        ? `Magpie 已配置但读不到数据：${snapshot.reason}`
        : "Magpie 已配置但读不到数据。",
      action: "检查 Magpie 服务是否在运行，以及配置里的地址是否正确。",
    };
  }
  if (status !== "available" && status !== "ok" && status !== "ready") {
    return {
      ...base,
      state: "UNKNOWN",
      detail: snapshot.reason
        ? `主机报告了一个无法判读的 Magpie 状态：${snapshot.reason}`
        : `主机报告了一个无法判读的 Magpie 状态：${status || "空"}`,
      action: "在「AI 资源与账号」里确认 Magpie 的配置与运行状态。",
    };
  }
  const accounts = snapshot.accounts ?? [];
  if (accounts.length === 0) {
    return {
      ...base,
      state: "ZERO",
      detail: "Magpie 可用，但它没有报告任何账号。",
      action: null,
    };
  }
  const withReading = accounts.filter((account) => Boolean(account.observedAt));
  if (
    withReading.length > 0 &&
    withReading.every((account) => isStale(account.observedAt, now, FRESHNESS_WINDOW_MS))
  ) {
    return {
      ...base,
      state: "STALE",
      observedAt: observedAge(withReading[0]?.observedAt ?? null),
      detail: "Magpie 的账号读数已经过期。",
      action: "重新读取一次 Magpie 账号。",
    };
  }
  return {
    ...base,
    state: "OBSERVED",
    observedAt: observedAge(withReading[0]?.observedAt ?? null),
    detail: `Magpie 可用，报告了 ${accounts.length} 个账号。`,
    action: null,
  };
}
/** The overall usage state across every connection. */
export function overallUsageDiagnostic(
  overview: ResourceOverview,
): SourceDiagnostic {
  const enabled = overview.resources.filter((resource) => resource.enabled);
  const incomplete = overview.resources.some((resource) => resource.tasksWithTokens === null);
  const tokens = incomplete || !overview.resources.length ? null : tokenTotal(overview.tokens);
  const cost = overview.equivalentCost;
  const hasCost = cost !== null && cost.usd !== null;
  const metered = overview.resources.reduce(
    (sum, resource) => sum + (resource.tasksWithTokens ?? 0),
    0,
  );
  const base = {
    id: "total",
    label: "全部资源",
    kind: "usage" as const,
    observedAt: null,
    tokens,
    costUsd: hasCost ? cost.usd : null,
    costIsEstimate: hasCost && cost.state !== "UNKNOWN",
  };
  if (overview.resources.length === 0) {
    return {
      ...base,
      state: "UNKNOWN",
      detail: "主机没有报告任何连接，所以没有用量可显示。",
      action: "在「AI 资源与账号」里添加一个连接。",
    };
  }
  if (!enabled.length && metered === 0) {
    return {
      ...base,
      state: "DISABLED",
      detail: "所有连接均已停用。",
      action: "在「AI 资源与账号」里启用停用的连接。",
    };
  }
  if (incomplete) {
    return {
      ...base,
      state: "UNKNOWN",
      detail: metered > 0
        ? "已计量至少 " + metered + " 个任务，部分连接的用量未知。"
        : "缺少完整的本地计量记录，总用量未知。",
      action: "检查本地计量来源后刷新。",
    };
  }
  if (metered === 0) {
    return {
      ...base,
      state: "ZERO",
      detail:
        "本地计量记录为 0：还没有任何被计量的任务。" +
        "这不等于厂商账单为 0，也不等于账号没有额度。",
      action: null,
    };
  }
  return {
    ...base,
    state: "OBSERVED",
    detail: `本地计量到 ${metered} 个任务。${
      hasCost ? "成本是按公开价格折算的估算值。" : "成本未知。"
    }`,
    action: hasCost ? null : "价格表里没有这些模型，所以成本无法折算。",
  };
}

/** The overall quota state across every connection. */
export function overallQuotaDiagnostic(
  overview: ResourceOverview,
  now: number = Date.now(),
): SourceDiagnostic {
  const connections = overview.resources.map((resource) =>
    connectionQuotaDiagnostic(resource, now),
  );
  const base = {
    id: "total",
    label: "全部资源",
    kind: "quota" as const,
    observedAt: null,
    tokens: null,
    costUsd: null,
    costIsEstimate: false,
  };
  if (connections.length === 0) {
    return {
      ...base,
      state: "UNKNOWN",
      detail: "没有连接，也没有额度可读。",
      action: null,
    };
  }
  const observed = connections.filter((entry) => entry.state === "OBSERVED");
  if (observed.length > 0) {
    return {
      ...base,
      state: "OBSERVED",
      observedAt: observed[0].observedAt,
      detail: `${observed.length} 个连接有官方额度读数。`,
      action: null,
    };
  }
  const stale = connections.filter((entry) => entry.state === "STALE");
  if (stale.length > 0) {
    return {
      ...base,
      state: "STALE",
      observedAt: stale[0].observedAt,
      detail: "只有过期的额度读数可用。",
      action: "重新读取一次额度。",
    };
  }
  const unreachable = connections.filter((entry) => entry.state === "UNREACHABLE");
  if (unreachable.length > 0) {
    return {
      ...base,
      state: "UNREACHABLE",
      detail: "额度来源已配置，但读不到数据。",
      action: "检查账号登录状态。",
    };
  }
  const noAccount = connections.filter((entry) => entry.state === "NO_ACCOUNT");
  if (noAccount.length > 0) {
    return {
      ...base,
      state: "NO_ACCOUNT",
      detail: "这些连接背后没有可读取额度的账号。",
      action: "为订阅类连接登录账号。",
    };
  }
  return {
    ...base,
    state: "UNKNOWN",
    detail: "官方额度来源没有给出任何数值。",
    action: "跑一次任务后，额度窗口会出现。",
  };
}

/** The backend origin this view was read from. */
export function backendOrigin(
  overview: ResourceOverview,
  apiBase: string,
  instance?: { id?: string; kind?: string },
  service?: string,
): BackendOrigin {
  return {
    service: service ?? "unknown",
    instanceId: instance?.id ?? "unknown",
    instanceKind: instance?.kind ?? "unknown",
    apiBase,
    externalVersion: overview.magpieView?.version ?? null,
  };
}

/** The full diagnostic view for the usage page. */
export function deriveUsageDiagnostics(
  overview: ResourceOverview,
  apiBase: string,
  options: { now?: number; service?: string; instance?: { id?: string; kind?: string } } = {},
): UsageDiagnostics {
  const now = options.now ?? Date.now();
  const magpie = overview.magpieView
    ? magpieDiagnostic(
        {
          status: overview.magpieView.status,
          version: overview.magpieView.version,
          models: overview.magpieView.models,
          accounts: overview.magpieView.accounts,
          reason: overview.magpieView.reason,
        },
        now,
      )
    : magpieDiagnostic(overview.externalSources?.magpie, now);
  return {
    origin: backendOrigin(overview, apiBase, options.instance, options.service),
    usage: overallUsageDiagnostic(overview),
    quota: overallQuotaDiagnostic(overview, now),
    magpie,
    connections: overview.resources.map((resource) =>
      connectionUsageDiagnostic(resource),
    ),
  };
}
