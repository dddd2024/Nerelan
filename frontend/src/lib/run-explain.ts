import type { PlatformRunActivityEvent, PlatformTaskFailure } from "@/lib/platform-client";
import { explainPaidGateway, runtimeMessage } from "@/lib/runtime-labels";

/** A short, readable model name: the binding without its gateway prefix. */
export function modelName(binding?: string): string {
  if (!binding) return "";
  if (/^codex-auto-[a-f0-9]{64}$/.test(binding)) return "本机账号";
  return binding.replace(/^magpie-/, "").replace(/^opencode-zen-free-/, "").replace(/^coding-/, "");
}

/** Why one attempt stopped, in product language, with the host's own words underneath. */
export function failureText(failure?: PlatformTaskFailure | null, status?: string): { label: string; nextStep: string; detail: string } {
  // The class decides the label; a known code inside the detail (e.g. opencode_stalled) is more specific.
  const detailCode = /(?:^|[:\s])(opencode_stalled|opencode_timeout|functional_check_failed|executor_stalled)/.exec(failure?.detail ?? "")?.[1];
  if (status === "INTERRUPTED" && !detailCode && (!failure?.classification || failure.classification === "failed")) {
    return {
      label: "执行中断",
      nextStep: "查看执行记录，确认任务停在哪一步。",
      detail: failure?.message || failure?.detail || "",
    };
  }
  if (!failure) return { label: "已停止", nextStep: "", detail: "" };
  const primary = runtimeMessage(failure.classification || "failed");
  const specific = detailCode ? runtimeMessage(detailCode) : null;
  const chosen = specific && specific.nextStep ? specific : primary.nextStep ? primary : specific ?? primary;
  const label = chosen.label === (failure.classification || "failed") ? "已停止" : chosen.label;
  return { label, nextStep: chosen.nextStep, detail: failure.message || failure.detail };
}

/**
 * Paths inside an attempt's private workspace read as repository paths, and a
 * shell wrapper ("bash …") is dropped: "edit F:\…\task_workspaces\task-1\a\b.py" → "edit a/b.py".
 */
export function tidyDetail(text: string): string {
  return text
    .replace(/[A-Za-z]:[\\/][^\s"']*?[\\/]task_workspaces[\\/]task-[\w-]+[\\/]/g, "")
    .replace(/\/[^\s"']*?\/task_workspaces\/task-[\w-]+\//g, "")
    .replace(/^(?:bash|powershell|pwsh|sh)\s+/i, "")
    // Windows paths read with "/", but only path-like tokens: an escape such as 'a\nb' stays.
    .replace(/(?:[A-Za-z]:)?(?:[\w.-]+\\)+[\w-]+\.\w{1,6}\b|(?:[\w.-]+\\){2,}[\w.-]+/g, (path) => path.replace(/\\/g, "/"));
}

/** "<model> [<binding>]: <reason> (difficulty …). Candidates: …" → "选择模型：<model>". */
export function modelChoice(description?: string): string {
  const model = (description ?? "").split(" [", 1)[0].trim();
  return model ? `选择模型：${model}` : "选择模型";
}

export function eventDetail(event: PlatformRunActivityEvent): string {
  if (event.title === "Model selected") return modelChoice(event.description);
  if (event.path) return tidyDetail(event.path);
  if (event.command) return tidyDetail(event.command.summary);
  if (event.test) return event.test.summary;
  const detail = tidyDetail(explainPaidGateway(event.description ?? ""));
  // Read the host-projected phase only on a diagnostic stream observation.
  // These milestones are reports, not tool results or attempt status.
  if (event.type === "EXECUTOR_PROGRESS" && event.category === "DIAGNOSTIC" && event.progress_kind === "stream") {
    const phase = event.tool_phase === "REQUESTED" ? "工具请求已上报"
      : event.tool_phase === "START_REPORTED" ? "工具启动已上报"
      : event.tool_phase === "TERMINAL_REPORTED" ? "工具结束已上报（成败未确认）"
      : "流活动（工具阶段未确认）";
    return detail ? `${phase} · ${detail}` : phase;
  }
  return detail;
}

/** Adjacent rows that say the same thing (same title, category and detail) become one row with a count. */
export function collapseRepeats<T extends { event: PlatformRunActivityEvent; key: string }>(
  rows: T[],
  canGroup?: (a: PlatformRunActivityEvent, b: PlatformRunActivityEvent) => boolean,
) {
  const out: Array<T & { repeats: number }> = [];
  for (const row of rows) {
    const previous = out[out.length - 1];
    if (previous && (!canGroup || canGroup(previous.event, row.event))
        && previous.event.title === row.event.title && previous.event.category === row.event.category
        && eventDetail(previous.event) === eventDetail(row.event)) {
      previous.repeats += 1;
    } else {
      out.push({ ...row, repeats: 1 });
    }
  }
  return out;
}

const LIFECYCLE = new Set(["AGENT_STARTED", "AGENT_COMPLETED", "PLAN", "CHECKPOINT", "VERIFY", "RECOVERY"]);

/**
 * The actions worth reading: lifecycle markers with nothing to say and raw
 * failure-class echoes (the stop card states the reason) are left out.
 */
export function meaningfulEvents(events: PlatformRunActivityEvent[]): PlatformRunActivityEvent[] {
  return events.filter((event) => {
    if ((event.description ?? "").startsWith("failure_classification=")) return false;
    if (event.title === "Model selected") return true;
    const detail = event.path || event.command?.summary || event.test?.summary || event.description;
    return !(LIFECYCLE.has(String(event.category)) && !detail);
  });
}

/** A person-readable agent name, never a derived hash or execution id. */
export function readableAgent(event: PlatformRunActivityEvent): string {
  const name = event.agent?.display_name || event.agent?.role || event.role || "";
  // A single agent's own role ("Executor") adds nothing; ids are never names.
  return /^(agent|exec)-[0-9a-z-]{6,}$/i.test(name) || /^executor$/i.test(name) ? "" : name;
}
