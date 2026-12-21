import { Link } from "react-router";
import { AlertCircle, CheckCircle2, Clock } from "lucide-react";
import { cn } from "@/lib/cn";

export interface SettlementCardProps {
  /** Headline summary: e.g. "只读分析完成" / "改了 3 个文件" / "停下了：上游模型限流（429）". */
  whatTitle: string;
  /** Optional short conclusion or next-step hint. */
  whatDetail?: string;
  tone: "ok" | "error" | "warn";
  /** What ran and whether it passed, failed, or was not run. */
  verification: string;
  executor?: string;
  model?: string;
  /** Elapsed duration label; missing renders as "未记录". */
  durationLabel?: string;
  /** Observed token total; missing/null/undefined renders as "未记录" (never 0). */
  tokens?: number | null;
  acceptHref?: string;
  acceptLabel?: string;
  retryHref?: string;
  retryLabel?: string;
  backHref?: string;
  backLabel?: string;
  testId?: string;
  className?: string;
}

export function formatModelLabel(raw: string | undefined | null): string {
  if (!raw || !raw.trim()) return "未记录";
  const value = raw.trim();
  if (/^[a-z0-9_-]+-auto-[a-f0-9]{16,}$/i.test(value) || /^[a-f0-9]{24,}$/i.test(value)) {
    return "默认";
  }
  return value;
}

export function formatDurationMs(ms: number | null | undefined): string {
  if (typeof ms !== "number" || !Number.isFinite(ms) || ms < 0) return "未记录";
  const seconds = Math.round(ms / 1000);
  if (seconds < 60) return `${seconds} 秒`;
  const minutes = Math.floor(seconds / 60);
  const rem = seconds % 60;
  return rem ? `${minutes} 分 ${rem} 秒` : `${minutes} 分钟`;
}

export function SettlementCard({
  whatTitle,
  whatDetail,
  tone,
  verification,
  executor,
  model,
  durationLabel,
  tokens,
  acceptHref,
  acceptLabel = "接受结果",
  retryHref,
  retryLabel = "换模型重试",
  backHref = "/",
  backLabel = "返回",
  testId = "settlement-card",
  className,
}: SettlementCardProps) {
  const Icon = tone === "ok" ? CheckCircle2 : tone === "error" ? AlertCircle : Clock;
  const toneBorder = tone === "ok"
    ? "border-ra-status-running/35 bg-ra-status-running/5"
    : tone === "error"
      ? "border-ra-status-error/35 bg-ra-status-error/5"
      : "border-ra-border bg-ra-light/60";
  const toneIcon = tone === "ok"
    ? "text-ra-status-running"
    : tone === "error"
      ? "text-ra-status-error"
      : "text-ra-text-secondary";

  const tokenText = typeof tokens === "number" && Number.isFinite(tokens) && tokens >= 0
    ? `${tokens.toLocaleString("en-US")} tokens`
    : "未记录";
  const costParts = [
    executor || "未记录",
    formatModelLabel(model),
    durationLabel || "未记录",
    tokenText,
  ];

  return (
    <section
      aria-label="结算单"
      role={tone === "error" ? "alert" : undefined}
      data-testid={testId}
      className={cn("rounded-2xl border px-4 py-3.5 sm:px-5", toneBorder, className)}
    >
      <div className="flex items-start gap-2.5">
        <Icon className={cn("mt-0.5 h-4 w-4 shrink-0", toneIcon)} aria-hidden="true" />
        <div className="min-w-0 flex-1">
          <p className="text-sm font-medium text-ra-text" data-testid={`${testId}-what`}>
            {whatTitle}
          </p>
          {whatDetail && (
            <p className="mt-0.5 text-xs leading-5 text-ra-text-secondary">
              {whatDetail}
            </p>
          )}
        </div>
      </div>

      <dl className="mt-3 grid grid-cols-1 gap-x-5 gap-y-2 border-t border-ra-border/60 pt-3 text-xs sm:grid-cols-2">
        <div className="flex flex-col gap-0.5">
          <dt className="text-ra-text-tertiary">验证结果</dt>
          <dd className="text-ra-text" data-testid={`${testId}-verification`}>{verification}</dd>
        </div>
        <div className="flex min-w-0 flex-col gap-0.5">
          <dt className="text-ra-text-tertiary">模型与成本</dt>
          <dd
            className="min-w-0 break-all text-ra-text tabular-nums"
            title={model && model.trim() ? model : undefined}
            data-testid={`${testId}-cost`}
          >
            {costParts.join(" · ")}
          </dd>
        </div>
      </dl>

      <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-ra-border/60 pt-3">
        {acceptHref && (
          <Link
            to={acceptHref}
            data-testid={`${testId}-accept`}
            className="inline-flex min-h-8 items-center rounded-lg bg-ra-accent px-3 text-xs font-medium text-ra-base hover:bg-ra-accent-hover focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
          >
            {acceptLabel}
          </Link>
        )}
        {retryHref && (
          <Link
            to={retryHref}
            data-testid={`${testId}-retry`}
            className="inline-flex min-h-8 items-center rounded-lg border border-ra-border bg-ra-base px-3 text-xs font-medium text-ra-text hover:bg-ra-tertiary focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
          >
            {retryLabel}
          </Link>
        )}
        {backHref && (
          <Link
            to={backHref}
            data-testid={`${testId}-back`}
            className="inline-flex min-h-8 items-center rounded-lg px-2.5 text-xs font-medium text-ra-text-secondary hover:bg-ra-tertiary hover:text-ra-text focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
          >
            {backLabel}
          </Link>
        )}
      </div>
    </section>
  );
}
