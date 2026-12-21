import { useState } from "react";
import { Link } from "react-router";
import { quotaResetKey, quotaResetText } from "@/lib/quota-reset";
import { AlertTriangle, Check, CheckCircle2, ChevronRight, Copy, Info, Users } from "lucide-react";
import { ErrorState } from "@/components/error-state";
import { LoadingState } from "@/components/loading-state";
import { PageHeader } from "@/components/page-header";
import { useAccountPool } from "@/hooks/use-platform";
import type { AccountHealth, AccountPool, CodexOfferLead, PoolAccount, PoolAlert, PoolBudget, PoolPolicy } from "@/lib/platform-client";
import { cn } from "@/lib/cn";

const HEALTH: Record<AccountHealth, { label: string; dot: string; text: string }> = {
  HEALTHY: { label: "健康", dot: "bg-ra-status-success", text: "text-ra-status-success" },
  DEGRADED: { label: "余量紧张", dot: "bg-ra-status-warning", text: "text-ra-status-warning" },
  EXHAUSTED: { label: "已耗尽", dot: "bg-ra-status-error", text: "text-ra-status-error" },
  ABNORMAL: { label: "异常", dot: "bg-ra-status-error", text: "text-ra-status-error" },
  STALE: { label: "数据过期", dot: "bg-ra-text-tertiary", text: "text-ra-text-tertiary" },
  UNKNOWN: { label: "未知", dot: "bg-ra-text-tertiary", text: "text-ra-text-tertiary" },
};

const SOURCE_LABEL: Record<string, string> = {
  magpie: "数据来自 Magpie",
  observations: "数据来自本地额度观测",
  unavailable: "账户状态暂时无法读取",
  none: "尚未接入账户",
};

function sourceLabel(pool: AccountPool) {
  if (pool.source === "unavailable" && pool.accounts.length > 0) {
    return "账户状态暂时无法读取，显示最近一次结果";
  }
  return SOURCE_LABEL[pool.source] ?? pool.source;
}

function signedPercent(value: number) {
  const rounded = Math.round(value * 100);
  return `${rounded > 0 ? "+" : rounded < 0 ? "−" : "±"}${Math.abs(rounded)}%`;
}

function untilLabel(epochSeconds: number | null | undefined, now: number) {
  if (!epochSeconds) return "—";
  const minutes = Math.round((epochSeconds * 1000 - now) / 60_000);
  if (minutes <= 0) return "即将";
  if (minutes < 60) return `${minutes} 分钟后`;
  if (minutes < 1440) return `${Math.round(minutes / 60)} 小时后`;
  return `${Math.round(minutes / 1440)} 天后`;
}

function Stat({ label, value, hint, testId }: { label: string; value: string; hint?: string; testId: string }) {
  return (
    <div className="min-w-0 rounded-lg border border-ra-border bg-ra-light px-3.5 py-3">
      <p className="text-xs text-ra-text-tertiary">{label}</p>
      <p data-testid={testId} className="mt-1 text-xl font-medium tabular-nums text-ra-text">{value}</p>
      {hint ? <p className="mt-0.5 truncate text-xs text-ra-text-tertiary">{hint}</p> : null}
    </div>
  );
}

const SEVERITY_LABEL: Record<PoolAlert["severity"], string> = {
  critical: "严重",
  warning: "警告",
  info: "提示",
};

interface AlertPresentation {
  summary: string;
  impact: string;
  nextStep: string;
  actionHref?: string;
  actionLabel?: string;
  hasRawDetail: boolean;
}

function presentAlert(alert: PoolAlert): AlertPresentation {
  const detail = alert.detail ?? "";
  const code = alert.code ?? "";
  if (code === "failed_fresh_token_share" || /failed_fresh_token_share/i.test(detail)) {
    return {
      summary: "近期新增调用中失败占比较高",
      impact: "较多 Token 消耗在失败尝试上，可能影响可用额度和任务完成速度。",
      nextStep: "查看近期失败运行与模型连接状态，必要时切换更稳定的模型。",
      actionHref: "/runs",
      actionLabel: "查看运行记录",
      hasRawDetail: true,
    };
  }
  if (code === "goal_hygiene" || /goal_hygiene/i.test(detail)) {
    return {
      summary: "部分目标存在积压或待整理状态",
      impact: "长时间未推进的目标可能占用调度注意力或需要人工确认。",
      nextStep: "打开目标列表检查停下、过期或待处理的目标。",
      actionHref: "/goals",
      actionLabel: "查看目标列表",
      hasRawDetail: true,
    };
  }
  if (code === "unpriced_usage_obs_ratio" || /unpriced_usage_obs_ratio/i.test(detail)) {
    return {
      summary: "部分用量记录缺少价格信息",
      impact: "费用统计只能作为不完整参考，不影响实际可用额度。",
      nextStep: "前往用量与额度页核对各连接的计价与观测来源。",
      actionHref: "/settings/usage",
      actionLabel: "查看用量与额度",
      hasRawDetail: true,
    };
  }
  if (code === "pool_no_usable_account") {
    return {
      summary: detail || "没有可派发账户",
      impact: "新任务暂时无法自动派发，正在等待可用额度或连接恢复。",
      nextStep: "前往设置检查模型连接、登录状态或额度重置时间。",
      actionHref: "/settings",
      actionLabel: "检查连接与设置",
      hasRawDetail: Boolean(detail),
    };
  }
  if (code === "goals_stranded") {
    return {
      summary: detail || "部分目标还有未完成的任务",
      impact: "这些目标暂时没有继续推进。",
      nextStep: "打开目标列表查看卡住的步骤并决定是否重试。",
      actionHref: "/goals",
      actionLabel: "查看目标列表",
      hasRawDetail: false,
    };
  }
  const looksRaw = /[a-z0-9_]+=|\{.*\}|failed_|unpriced_|_ratio|_share/i.test(detail);
  return {
    summary: looksRaw ? "检测到一项需要关注的运行指标" : (detail || "检测到账户或调度提示"),
    impact: looksRaw ? "原始诊断信息已折叠保存，展开可查看完整字段。" : "",
    nextStep: "如问题持续，请检查设置中的连接状态或最近运行记录。",
    actionHref: "/settings",
    actionLabel: "前往设置",
    hasRawDetail: Boolean(detail) && (looksRaw || detail.length > 80),
  };
}

function AlertRow({ alert }: { alert: PoolAlert }) {
  const [copied, setCopied] = useState(false);
  const Icon = alert.severity === "info" ? Info : AlertTriangle;
  const info = presentAlert(alert);
  const rawText = [alert.code, alert.subject ? `subject=${alert.subject}` : "", alert.detail].filter(Boolean).join("\n");

  const copyDiagnostic = async () => {
    try {
      await navigator.clipboard.writeText(rawText);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      // Clipboard may be unavailable in restricted contexts.
    }
  };

  return (
    <li
      data-testid={`pool-alert-${alert.code}`}
      data-severity={alert.severity}
      title={alert.code}
      className="flex items-start gap-2.5 px-3.5 py-3 text-sm"
    >
      <Icon
        aria-hidden="true"
        className={cn(
          "mt-0.5 h-4 w-4 shrink-0",
          alert.severity === "critical" && "text-ra-status-error",
          alert.severity === "warning" && "text-ra-status-warning",
          alert.severity === "info" && "text-ra-text-tertiary",
        )}
      />
      <div className="min-w-0 flex-1 space-y-1">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <span
            className={cn(
              "inline-flex shrink-0 rounded-full px-1.5 py-0.5 text-[11px] font-medium",
              alert.severity === "critical" && "bg-ra-status-error/15 text-ra-status-error",
              alert.severity === "warning" && "bg-ra-status-warning/15 text-ra-status-warning",
              alert.severity === "info" && "bg-ra-tertiary text-ra-text-secondary",
            )}
          >
            {SEVERITY_LABEL[alert.severity]}
          </span>
          <span className="min-w-0 break-words font-medium text-ra-text">{info.summary}</span>
        </div>
        {info.impact ? (
          <p className="text-xs leading-5 text-ra-text-secondary">{info.impact}</p>
        ) : null}
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-ra-text-tertiary">
          <span>下一步：{info.nextStep}</span>
          {info.actionHref && info.actionLabel ? (
            <Link
              to={info.actionHref}
              className="font-medium text-ra-accent hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
            >
              {info.actionLabel}
            </Link>
          ) : null}
        </div>
        {info.hasRawDetail && alert.detail ? (
          <details className="group pt-0.5 text-xs">
            <summary className="inline-flex min-h-6 w-fit cursor-pointer list-none items-center gap-1 text-ra-text-tertiary hover:text-ra-text-secondary focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent [&::-webkit-details-marker]:hidden">
              <ChevronRight className="h-3 w-3 transition-transform group-open:rotate-90" aria-hidden="true" />
              原始诊断详情
            </summary>
            <div className="mt-1.5 rounded-lg border border-ra-border bg-ra-light/60 p-2.5">
              <pre className="whitespace-pre-wrap break-all font-mono text-[11px] leading-5 text-ra-text-secondary">
                {alert.detail}
              </pre>
              <button
                type="button"
                onClick={() => void copyDiagnostic()}
                className="mt-2 inline-flex min-h-7 items-center gap-1 rounded-md border border-ra-border bg-ra-base px-2 py-1 text-[11px] text-ra-text-secondary hover:text-ra-text focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
              >
                {copied ? <Check className="h-3 w-3 text-ra-status-success" aria-hidden="true" /> : <Copy className="h-3 w-3" aria-hidden="true" />}
                {copied ? "已复制诊断信息" : "复制诊断信息"}
              </button>
            </div>
          </details>
        ) : null}
      </div>
    </li>
  );
}

function CodexOfferLeads({ leads }: { leads: CodexOfferLead[] }) {
  if (!Array.isArray(leads)) return null;
  const recent = leads.filter((lead) =>
    lead?.verification === "unverified" && Array.isArray(lead.models_mentioned)
    && lead.models_mentioned.every((model) => typeof model === "string") &&
    /^https:\/\/x\.com\/thsottiaux\/status\/[0-9]{10,25}$/.test(lead.source_url)
    && Number.isFinite(Date.parse(lead.published_at))
    && (lead.kind === "usage_multiplier" || lead.kind === "price_or_credit_change")
  ).slice(0, 5);
  if (!recent.length) return null;
  return (
    <section aria-labelledby="codex-offer-heading" className="rounded-lg border border-ra-border px-3.5 py-2.5 text-sm">
      <h2 id="codex-offer-heading" className="font-medium text-ra-text">Codex 公告线索</h2>
      <p className="mt-1 text-xs text-ra-text-secondary">尚未核实当前账户是否适用。不会据此调整额度、价格或任务派发。</p>
      <ul className="mt-2 divide-y divide-ra-border">
        {recent.map((lead) => {
          const multiple = lead.announced_usage_multiple;
          const label = lead.kind === "usage_multiplier"
            ? (typeof multiple === "number" && Number.isFinite(multiple) && multiple > 0
              ? `公告提到 ${multiple} 倍订阅用量`
              : "订阅用量线索")
            : "价格或点数变动线索";
          return (
            <li key={lead.source_url} className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1 py-2 text-ra-text">
              <div className="min-w-0">
                <span>{label}</span>
                {lead.models_mentioned.length ? (
                  <span className="ml-2 break-words text-xs text-ra-text-secondary">{lead.models_mentioned.join("、")}</span>
                ) : null}
              </div>
              <span className="flex flex-wrap items-baseline gap-x-2 text-xs text-ra-text-secondary">
                <time dateTime={lead.published_at}>{new Date(lead.published_at).toLocaleString("zh-CN")}</time>
                <a href={lead.source_url} target="_blank" rel="noreferrer" className="text-ra-accent hover:underline">原公告</a>
              </span>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

function Headroom({ value }: { value: number | null }) {
  if (value === null) return <span className="text-ra-text-tertiary">未知</span>;
  return (
    <span className="flex items-center gap-2">
      <span aria-hidden="true" className="h-1 w-16 overflow-hidden rounded-full bg-ra-tertiary">
        <span
          className={cn("block h-full", value <= 10 ? "bg-ra-status-error" : "bg-ra-accent")}
          style={{ width: `${Math.max(0, Math.min(100, value))}%` }}
        />
      </span>
      <span className="tabular-nums">{Math.round(value)}%</span>
    </span>
  );
}

function feedbackLabel(account: PoolAccount) {
  const score = account.score;
  if (!score || score.attempts === 0) return "暂无反馈";
  const latency = score.mean_wall_seconds === null ? "" : ` · ${score.mean_wall_seconds.toFixed(1)} 秒`;
  return `${Math.round((score.successes / score.attempts) * 100)}% 成功 · ${score.attempts} 次${latency}`;
}

function hasFeedback(account: PoolAccount) {
  return Boolean(account.score && account.score.attempts > 0);
}

function AccountRow({ account, now, feedback }: { account: PoolAccount; now: number; feedback: boolean }) {
  const health = HEALTH[account.health];
  return (
    <tr data-testid={`pool-account-${account.provider ?? account.account_ref}`} className="border-t border-ra-border">
      <td className="px-3.5 py-2.5">
        <span className="block font-medium text-ra-text">{account.provider ?? "未识别服务"}</span>
        {!account.admission_evidence ? (
          <span className="text-xs text-ra-text-tertiary" title="本平台没有路由认领该服务，它的额度不参与准入">
            仅观测
          </span>
        ) : null}
      </td>
      <td className="px-3.5 py-2.5">
        <span className={cn("inline-flex items-center gap-1.5", health.text)}>
          <span aria-hidden="true" className={cn("h-1.5 w-1.5 rounded-full", health.dot)} />
          {health.label}
        </span>
        {account.weekly_pace ? (
          <span
            data-testid={`pool-pace-${account.provider ?? account.account_ref}`}
            className={cn("block text-xs", account.weekly_pace.held_until ? "text-ra-status-warning" : "text-ra-text-tertiary")}
            title={`与 Magpie 同口径：已用比例减本周已过时间比例。超过配速线 ${Math.round(account.weekly_pace.line * 100)}% 时暂停派发`}
          >
            配速 {signedPercent(account.weekly_pace.deviation)}
            {account.weekly_pace.draining
              ? "，已宣布重置，放开使用至 3%"
              : account.weekly_pace.held_until ? `，暂停派发，预计${untilLabel(account.weekly_pace.held_until, now)}恢复派发` : ""}
          </span>
        ) : null}
        {account.reset_cards && account.reset_cards.count > 0 ? (
          <span data-testid={`pool-cards-${account.provider ?? account.account_ref}`} className="block text-xs text-ra-text-tertiary">
            重置卡 {account.reset_cards.count} 张
            {account.reset_cards.next_expires_at
              ? `，最早 ${untilLabel(Date.parse(account.reset_cards.next_expires_at) / 1000, now)}过期`
              : ""}
          </span>
        ) : null}
        {account.cooldown ? (
          <span className="block text-xs text-ra-status-warning">
            {account.cooldown.tier === "quarantine" ? "隔离中" : "冷却中"}，{untilLabel(account.cooldown.until, now)}恢复
          </span>
        ) : null}
      </td>
      <td className="whitespace-nowrap px-3.5 py-2.5 text-ra-text-secondary"><Headroom value={account.headroom_pct} /></td>
      <td className="whitespace-nowrap px-3.5 py-2.5 text-ra-text-secondary">
        {untilLabel(account.next_reset_at, now)}
        {account.weekly_pace?.held_until && account.next_reset_at && account.next_reset_at < account.weekly_pace.held_until ? (
          <span data-testid={`pool-reset-note-${account.provider ?? account.account_ref}`} className="block whitespace-normal text-xs text-ra-text-tertiary">
            短周期额度先重置，但要等本周配速回落才恢复派发
          </span>
        ) : null}
      </td>
      {feedback ? <td className="whitespace-nowrap px-3.5 py-2.5 text-ra-text-secondary">{feedbackLabel(account)}</td> : null}
    </tr>
  );
}

function budgetLine(label: string, limit: number | null | undefined, remaining: number | null | undefined,
                    format: (value: number) => string) {
  if (!limit) return `${label}：未设上限`;
  return `${label}：剩余 ${format(remaining ?? 0)} / ${format(limit)}`;
}

function BudgetPanel({ budget }: { budget: PoolBudget | null }) {
  const money = (value: number) => (value / 1_000_000).toFixed(2);
  const tokens = (value: number) => value.toLocaleString("zh-CN");
  return (
    <section aria-label="窗口预算" className="rounded-lg border border-ra-border px-3.5 py-3 text-sm">
      <h2 className="mb-1.5 text-xs font-medium text-ra-text-tertiary">当前窗口预算</h2>
      {budget ? (
        <>
          <p data-testid="pool-budget-cost" className="text-ra-text-secondary">
            {budgetLine("成本", budget.max_cost_micro_units, budget.remaining_cost_micro_units, money)}
          </p>
          <p className="text-ra-text-secondary">
            {budgetLine("Token", budget.max_token_units, budget.remaining_token_units, tokens)}
          </p>
        </>
      ) : (
        <p className="text-ra-text-tertiary">没有激活的自治窗口。</p>
      )}
    </section>
  );
}

function PolicyPanel({ policy }: { policy: PoolPolicy }) {
  const weights = policy.effective;
  return (
    <section aria-label="调度策略" className="rounded-lg border border-ra-border px-3.5 py-3 text-sm">
      <h2 className="mb-1.5 text-xs font-medium text-ra-text-tertiary">调度策略</h2>
      <p data-testid="pool-policy-state" className="text-ra-text-secondary">
        自进化{policy.enabled ? "已开启" : "未开启"} · 版本 {policy.revision ?? 0}
      </p>
      {weights ? (
        <p className="text-ra-text-secondary">
          权重：可靠性 {weights.reliability_weight.toFixed(2)} · 成本 {weights.cost_weight.toFixed(2)} · 时延{" "}
          {weights.latency_weight.toFixed(2)}
        </p>
      ) : null}
      <p className="mt-1 text-xs text-ra-text-tertiary">回滚需在宿主停止后通过命令行执行，不在浏览器中提供。</p>
    </section>
  );
}

/** Read-only operations view of the account pool. Nothing here changes routing. */
export function AccountsPage() {
  const query = useAccountPool();
  const pool = query.data;
  const now = Date.now();
  // Run feedback appears once routing has recorded attempts; an always-empty column says nothing.
  const feedback = Boolean(pool?.accounts.some(hasFeedback));

  return (
    <main data-testid="accounts-page" className="h-full overflow-auto bg-ra-workspace px-4 py-5 lg:px-7 lg:py-7">
      <div className="mx-auto flex max-w-5xl flex-col gap-4">
        <PageHeader
          title="账户"
          icon={Users}
          description={pool ? sourceLabel(pool) : "所有额度账户的状态、余量与运行反馈。"}
        />

        {query.isPending ? <LoadingState label="正在读取账户状态…" /> : null}
        {query.isError ? (
          <ErrorState
            title={pool ? "账户状态更新失败，显示上次内容" : "账户状态读取失败"}
            error={query.error}
            onRetry={() => void query.refetch()}
          />
        ) : null}

        {pool ? (
          <>
            <div className="grid grid-cols-2 gap-2.5 lg:grid-cols-4">
              <Stat
                testId="pool-dispatchable"
                label="可派发账户"
                value={pool.summary ? `${pool.summary.dispatchable_accounts} / ${pool.summary.total_accounts}` : "—"}
                hint={pool.summary?.cooling_accounts ? `${pool.summary.cooling_accounts} 个冷却中` : undefined}
              />
              <Stat
                testId="pool-alert-count"
                label="活动告警"
                value={String(pool.alerts.active.length)}
                hint={pool.monitoring ? "持续监控中" : "监控线程未运行"}
              />
              <Stat
                testId="pool-best-headroom"
                label="最大余量"
                value={pool.summary?.best_headroom_pct == null ? "未知" : `${Math.round(pool.summary.best_headroom_pct)}%`}
              />
              <Stat
                testId="pool-next-capacity"
                label="最早恢复"
                value={untilLabel(pool.summary?.earliest_capacity_at, now)}
              />
            </div>

            {pool.codex_reset ? (
              <p data-testid="pool-codex-reset" className="rounded-lg border border-ra-border bg-ra-light px-3.5 py-2.5 text-sm text-ra-text">
                {pool.codex_reset.state === "PLAN_ONLY"
                  ? `Codex 已宣布提前重置：${pool.codex_reset.expected_reset_at ? new Date(pool.codex_reset.expected_reset_at).toLocaleString("zh-CN") : "近期"}前放开使用，保留 3%。`
                  : "Codex 已报告完成重置，正在重新读取额度。"}
                {pool.codex_reset.source_url ? (
                  <a href={pool.codex_reset.source_url} target="_blank" rel="noreferrer" className="ml-2 text-ra-accent hover:underline">公告</a>
                ) : null}
              </p>
            ) : null}

            {!query.isError && pool.codex_offer_status === "FRESH"
              && Number.isFinite(Date.parse(pool.codex_offer_checked_at ?? ""))
              ? <CodexOfferLeads leads={pool.codex_offer_leads ?? []} /> : null}

            {pool.quota_resets && pool.quota_resets.length > 0 ? (
              <section aria-label="最近的额度重置" data-testid="pool-quota-resets"
                className="rounded-lg border border-ra-border px-3.5 py-2.5 text-sm">
                <h2 className="mb-1 text-xs font-medium text-ra-text-tertiary">最近的额度重置</h2>
                <ul className="space-y-0.5">
                  {pool.quota_resets.slice(0, 5).map((reset) => (
                    <li key={quotaResetKey(reset)} className="flex flex-wrap justify-between gap-x-3 text-ra-text">
                      <span>{quotaResetText(reset)}</span>
                      <span className="text-xs text-ra-text-tertiary">{new Date(reset.observed_at).toLocaleString("zh-CN")}</span>
                    </li>
                  ))}
                </ul>
              </section>
            ) : null}

            {(pool.source === "unavailable" || pool.summary?.dispatchable_accounts === 0) ? (
              <section
                aria-label="恢复建议"
                data-testid="pool-recovery-hint"
                className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-ra-status-warning/35 bg-ra-status-warning/10 px-3.5 py-2.5 text-xs text-ra-text"
              >
                <span className="min-w-0 flex-1 leading-5">
                  {pool.source === "unavailable"
                    ? "当前无法读取最新账户状态；列表可能包含过期或未知数据，不代表账户已耗尽。"
                    : "当前没有可派发账户。请等待额度重置或冷却结束，或前往设置检查连接与模型绑定。"}
                </span>
                <div className="flex shrink-0 items-center gap-3">
                  <Link to="/settings" className="font-medium text-ra-accent hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent">
                    检查连接设置
                  </Link>
                  <Link to="/settings/usage" className="font-medium text-ra-accent hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent">
                    查看用量与额度
                  </Link>
                </div>
              </section>
            ) : null}

            <section aria-label="活动告警" className="rounded-lg border border-ra-border">
              {pool.alerts.active.length > 0 ? (
                <ul className="divide-y divide-ra-border">
                  {pool.alerts.active.map((alert) => (
                    <AlertRow key={`${alert.code}:${alert.subject}`} alert={alert} />
                  ))}
                </ul>
              ) : (
                <p data-testid="pool-no-alerts" className="flex items-center gap-2 px-3.5 py-2.5 text-sm text-ra-text-secondary">
                  <CheckCircle2 className="h-4 w-4 text-ra-status-success" aria-hidden="true" />
                  没有活动告警
                </p>
              )}
            </section>

            <section aria-label="账户列表" className="overflow-x-auto rounded-lg border border-ra-border custom-scrollbar">
              <table className="w-full min-w-[640px] text-left text-[13px]">
                <thead className="text-xs text-ra-text-tertiary">
                  <tr>
                    <th scope="col" className="px-3.5 py-2 font-normal">服务</th>
                    <th scope="col" className="px-3.5 py-2 font-normal">状态</th>
                    <th scope="col" className="px-3.5 py-2 font-normal">余量</th>
                    <th scope="col" className="px-3.5 py-2 font-normal">下次额度重置</th>
                    {feedback ? <th scope="col" className="px-3.5 py-2 font-normal">运行反馈</th> : null}
                  </tr>
                </thead>
                <tbody>
                  {pool.accounts.map((account) => (
                    <AccountRow key={account.account_ref} account={account} now={now} feedback={feedback} />
                  ))}
                  {pool.accounts.length === 0 ? (
                    <tr>
                      <td colSpan={feedback ? 5 : 4} className="border-t border-ra-border px-3.5 py-6 text-center text-sm text-ra-text-tertiary">
                        还没有账户。请在设置中接入 Magpie 或添加连接。
                      </td>
                    </tr>
                  ) : null}
                </tbody>
              </table>
            </section>

            <div className="grid gap-2.5 md:grid-cols-2">
              <BudgetPanel budget={pool.budget} />
              <PolicyPanel policy={pool.policy} />
            </div>
          </>
        ) : null}
      </div>
    </main>
  );
}
