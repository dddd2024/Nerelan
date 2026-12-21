import { AlertTriangle, CheckCircle2, CircleHelp, Info } from "lucide-react";
import { usePlatformStatus } from "@/hooks/use-platform";
import { DEFAULT_MODEL_CONTROL_API_BASE } from "@/lib/model-control-client";
import {
  STATE_LABELS,
  deriveUsageDiagnostics,
  type DiagnosticState,
  type SourceDiagnostic,
} from "@/lib/usage-diagnostics";
import type { ResourceOverview } from "@/lib/resources";
import { cn } from "@/lib/cn";

const STATE_TONES: Record<DiagnosticState, string> = {
  OBSERVED: "text-ra-accent",
  ZERO: "text-ra-text-secondary",
  STALE: "text-ra-status-warning",
  UNKNOWN: "text-ra-text-tertiary",
  DISABLED: "text-ra-text-tertiary",
  UNREACHABLE: "text-ra-status-error",
  NO_ACCOUNT: "text-ra-status-warning",
};

function StateIcon({ state }: { state: DiagnosticState }) {
  if (state === "OBSERVED") {
    return <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />;
  }
  if (state === "UNREACHABLE") {
    return <AlertTriangle className="h-3.5 w-3.5" aria-hidden="true" />;
  }
  if (state === "UNKNOWN" || state === "DISABLED") {
    return <CircleHelp className="h-3.5 w-3.5" aria-hidden="true" />;
  }
  return <Info className="h-3.5 w-3.5" aria-hidden="true" />;
}

function formatLocalTimestamp(value: string): string {
  const parsed = Date.parse(value);
  if (!Number.isFinite(parsed)) return value;
  return new Date(parsed).toLocaleString("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

function DiagnosticRow({ diagnostic }: { diagnostic: SourceDiagnostic }) {
  return (
    <li
      className="flex flex-col gap-1 border-t border-ra-border/60 px-3 py-2 first:border-t-0"
      data-testid={`diagnostic-${diagnostic.kind}-${diagnostic.id}`}
      data-state={diagnostic.state}
    >
      <div className="flex items-center gap-2">
        <span className={cn("flex items-center gap-1 text-xs", STATE_TONES[diagnostic.state])}>
          <StateIcon state={diagnostic.state} />
          {STATE_LABELS[diagnostic.state]}
        </span>
        <span className="text-xs font-medium text-ra-text">{diagnostic.label}</span>
        {diagnostic.observedAt && (
          <span className="ml-auto text-[11px] text-ra-text-tertiary" title={diagnostic.observedAt}>
            读数时间 {formatLocalTimestamp(diagnostic.observedAt)}
          </span>
        )}
      </div>
      <p className="text-xs leading-5 text-ra-text-secondary">{diagnostic.detail}</p>
      {diagnostic.action && (
        <p className="text-xs leading-5 text-ra-text-tertiary">下一步：{diagnostic.action}</p>
      )}
    </li>
  );
}

interface ResourceDiagnosticsProps {
  overview: ResourceOverview;
}

/**
 * The diagnostic half of the usage page (#1269).
 *
 * It says which backend answered, what state every source is in, and when the
 * reading was taken. It never prints a zero where the host reported unknown.
 */
function modelControlOrigin() {
  try {
    const endpoint = import.meta.env.VITE_MODEL_CONTROL_API_BASE || DEFAULT_MODEL_CONTROL_API_BASE;
    return new URL(endpoint, window.location.href).origin;
  } catch {
    return "未知";
  }
}

export function ResourceDiagnostics({ overview }: ResourceDiagnosticsProps) {
  const status = usePlatformStatus();
  const diagnostics = deriveUsageDiagnostics(overview, modelControlOrigin(), {
    service: status.data?.service,
    instance: status.data?.instance,
  });

  const originParts = [
    `Model Control · ${diagnostics.origin.apiBase}`,
    ...(diagnostics.origin.service && diagnostics.origin.service !== "unknown"
      ? [`任务服务 · ${diagnostics.origin.service}`]
      : []),
    ...(diagnostics.origin.instanceId && diagnostics.origin.instanceId !== "unknown"
      ? [diagnostics.origin.instanceId]
      : []),
  ];

  return (
    <section
      aria-labelledby="resource-diagnostics-heading"
      data-testid="resource-diagnostics"
      className="mt-4 rounded-xl border border-ra-border/60 p-3"
    >
      <header className="flex flex-wrap items-baseline justify-between gap-2">
        <h3 id="resource-diagnostics-heading" className="text-sm font-medium text-ra-text">
          数据来源与状态
        </h3>
        <p
          className="text-[11px] text-ra-text-tertiary"
          data-testid="diagnostics-origin"
        >
          {originParts.join(" · ")}
        </p>
      </header>
      <ul className="mt-2 flex flex-col">
        <DiagnosticRow diagnostic={diagnostics.usage} />
        <DiagnosticRow diagnostic={diagnostics.quota} />
        <DiagnosticRow diagnostic={diagnostics.magpie} />
      </ul>
      {diagnostics.connections.length > 0 && (
        <details className="mt-2" data-testid="diagnostics-connections">
          <summary className="cursor-pointer text-xs text-ra-text-secondary">
            每个连接的用量状态（{diagnostics.connections.length}）
          </summary>
          <ul className="mt-1 flex flex-col">
            {diagnostics.connections.map((diagnostic) => (
              <DiagnosticRow key={diagnostic.id} diagnostic={diagnostic} />
            ))}
          </ul>
        </details>
      )}
    </section>
  );
}