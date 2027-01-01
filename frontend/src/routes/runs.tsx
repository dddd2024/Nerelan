import { FunctionalValidationView } from "@/components/functional-validation";
import { useEffect, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router";
import { runtimeExplanation, runtimeMessage, runtimeTitle } from "@/lib/runtime-labels";
import { ErrorState } from "@/components/error-state";
import { LoadingState } from "@/components/loading-state";
import { HistoryPagination, useHistoryCursor } from "@/components/history-pagination";
import {
  Activity,
  ChevronDown,
  ChevronRight,
  Clock3,
  FileCode2,
  GitPullRequest,
  PlayCircle,
  RefreshCw,
  UserRound,
} from "lucide-react";
import { type QueryClient, skipToken, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  cancelRun,
  fetchRun,
  fetchRunsPage,
  type PlatformAgentRun,
  type PlatformAgentRunDetail,
  type PlatformRunCancelControl,
  PlatformClientError,
  type PlatformRunActivityEvent,
  type PlatformRunAgent,
  type PlatformRunUsageSource,
} from "@/lib/platform-client";
import { useGoal } from "@/hooks/use-platform";
import { cn } from "@/lib/cn";
import { taskProjectName } from "@/lib/task-project";
import { dispatchInactive, runDisplayState, runStateStyle, runStateTone } from "@/lib/format";
import { displayTitle } from "@/lib/display-title";
import { cleanIssueTitle, taskTitle } from "@/lib/goal-view";
import { modelChoice, tidyDetail } from "@/lib/run-explain";
import {
  activityCategoryClass,
  activityCategoryLabel,
  activityTitleRestatesCategory,
  enumKey,
  executionStageLabel,
  livenessBadgeClass,
  livenessLabel,
  toneBadge,
} from "@/lib/run-vocabulary";
import { PageHeader, PageSurface } from "@/components/page-header";
import { TONE_NEUTRAL_FLAT, TONE_SUCCESS_FLAT, TONE_WARNING_FLAT } from "@/lib/format";
import {
  deriveUsagePresentation,
  type UsageRolePresentation,
} from "@/lib/usage-presentation";

/*
 * Run vocabulary (stage / liveness / activity category and their tones) comes
 * from `@/lib/run-vocabulary` so the Runs page and the Home activity stream
 * cannot drift apart. Run *state* labels come from `runStateStyle`, which is
 * the same mapping the task list and the sidebar use.
 */
const ENFORCEMENT_LABELS: Record<string, string> = {
  HARD_ADMISSION_ENFORCED: "有预算上限",
  POST_RUN_OBSERVED: "运行后统计",
  USAGE_UNKNOWN: "用量未知，已暂停派发",
};

const CANCEL_REASON_LABELS: Record<string, string> = {
  QUEUED_UNCLAIMED: "仅能取消尚未获取执行权的排队任务。",
  EXECUTION_HISTORY_PRESENT: "已有执行记录，不能安全取消。",
  STATUS_NOT_CANCELLABLE: "当前状态不支持取消；这不是停止运行中的进程。",
  ALREADY_CANCELLED: "任务已取消。",
};

type PlatformRunResumeControl = {
  action: "RESUME";
  scope: "DURABLE_RECOVERY";
  availability: "AVAILABLE" | "UNAVAILABLE";
  reason_code:
    | "INTERRUPTED_DURABLE_READY"
    | "STATUS_NOT_INTERRUPTED"
    | "NO_DURABLE_RUN"
    | "ORCHESTRATION_MODE_UNSUPPORTED"
    | "SINGLE_DISPATCH_RECEIPT_EXISTS"
    | "QUOTA_RESUME_REQUIRES_READMISSION"
    | "QUOTA_RESUME_ALREADY_STARTED"
    | "RESUME_ARTIFACT_CONTRACT_INVALID";
};

type PlatformAgentRunDetailWithResume = Omit<PlatformAgentRunDetail, "controls"> & {
  controls?: {
    cancel: PlatformRunCancelControl;
    resume?: PlatformRunResumeControl;
  };
};

async function fetchExactRun(taskId: string) {
  const run = await fetchRun(taskId);
  if (run.task_id !== taskId) throw new Error("未找到请求的运行。");
  return run;
}

const RESUME_REASON_LABELS: Record<string, string> = {
  INTERRUPTED_DURABLE_READY: "可从持久化恢复记录继续；提交时服务端会重新校验恢复条件。",
  STATUS_NOT_INTERRUPTED: "当前运行不是可恢复的中断状态。",
  NO_DURABLE_RUN: "没有可供恢复的持久化运行记录。",
  ORCHESTRATION_MODE_UNSUPPORTED: "当前编排模式不支持持久化恢复。",
};

const TASK_API_BASE = import.meta.env.VITE_TASK_API_BASE ?? "http://127.0.0.1:8766";

async function resumeRunTask(taskId: string): Promise<void> {
  const response = await fetch(`${TASK_API_BASE}/api/tasks/${encodeURIComponent(taskId)}/resume`, {
    method: "POST",
    headers: { Accept: "application/json", "Content-Type": "application/json" },
    body: JSON.stringify({}),
  });
  if (response.ok) return;
  let code = "platform_request_failed";
  try {
    const payload = await response.json() as { error?: unknown };
    if (typeof payload.error === "string") code = payload.error;
  } catch {
    // The status code remains authoritative when an error body is unavailable.
  }
  throw new PlatformClientError(response.status, code);
}

function formatUnits(value: number) {
  return new Intl.NumberFormat("zh-CN").format(value);
}

function formatCost(microUnits: number) {
  if (!Number.isSafeInteger(microUnits) || microUnits < 0) return "未知";
  if (microUnits === 0) return "$0";
  // Keep all significant micro-units below one cent, including partial amounts.
  const digits = microUnits >= 10_000 ? 2 : microUnits % 100 === 0 ? 4 : 6;
  return `$${(microUnits / 1_000_000).toFixed(digits)}`;
}

/**
 * Per-role usage line.
 *
 * The observed/partial/unknown distinction is the point of the summary: a role
 * with no trustworthy number must not print `0`. `deriveUsagePresentation`
 * already classifies each role, so this only renders that classification.
 */
function usageRoleLine(role: UsageRolePresentation): string {
  switch (role.kind) {
    case "no-observations":
      return `${role.role} 用量暂无观测记录`;
    case "all-unknown":
      return `${role.role} 用量未知`;
    case "partial":
      return `${role.role} ${formatUnits(role.total_token_units)}（部分，${role.unknown_observation_count}/${role.observation_count} 记录不完整）`;
    case "observed-zero":
      return `${role.role} 0（已观测）`;
    case "observed":
    default:
      return `${role.role} ${formatUnits(role.total_token_units)}`;
  }
}

function usageSourceLine({ source, usage }: PlatformRunUsageSource): string {
  const label = {
    native_summary: "原生执行器记录",
    magpie_measured: "Magpie 网关记录（未确认归属）",
    other: usage.per_role.length > 0 && usage.per_role.every(({ role }) => role === "reviewer")
      ? "审查记录" : "其他执行记录",
  }[source];
  const view = deriveUsagePresentation({ ...usage, per_role: [], provenance_ids: [] });
  const tokens = view.show_tokens
    ? `${formatUnits(view.total_token_units)} tokens${view.kind === "partial" ? "（部分）" : ""}`
    : "用量未知";
  const cost = view.cost_coverage === "unknown" ? "费用未知"
    : `费用 ${formatCost(view.cost_micro_units)}${view.cost_coverage === "partial" ? "（部分）" : ""}`;
  return `${label}：${tokens}，${cost}`;
}

function relativeTime(value: string) {
  const timestamp = Date.parse(value);
  if (Number.isNaN(timestamp)) return "时间未知";
  const seconds = Math.max(0, Math.floor((Date.now() - timestamp) / 1000));
  if (seconds < 60) return "刚刚";
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟前`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} 小时前`;
  return `${Math.floor(seconds / 86400)} 天前`;
}

function livenessKey(value: PlatformAgentRun["liveness"]) {
  if (value && typeof value === "object") return enumKey(value.state);
  return enumKey(value);
}

function livenessBadge(value: PlatformAgentRun["liveness"]) {
  return livenessBadgeClass(livenessKey(value), true);
}

/*
 * Run heading identity.
 *
 * A run's public title is frequently empty or whitespace-only — the backend
 * redacts it when it would leak — and the read model still publishes a
 * `task_id`. Falling back to the goal title would promote de-emphasised
 * metadata into the primary heading and make two runs of the same goal
 * indistinguishable, so the heading falls back to the task id and says plainly
 * that the title is unavailable.
 */
function runHeading(run: PlatformAgentRun): string {
  const title = (run.title ?? "").trim();
  // "[<goal title>] implement Implement #1488 <instructions>" → "<goal title> · 实现".
  if (title) return taskTitle(title, 200);
  const taskId = (run.task_id ?? "").trim();
  if (taskId) return `任务 ${taskId} · 标题暂不可用`;
  return "未命名任务 · 标题暂不可用";
}

function runHasNonemptyTitle(run: PlatformAgentRun): boolean {
  return Boolean((run.title ?? "").trim());
}

function runTaskId(run: PlatformAgentRun): string {
  return (run.task_id ?? "").trim();
}

function runToggleAriaLabel(run: PlatformAgentRun): string {
  const state = runStateStyle(runDisplayState(run)).label;
  const taskId = runTaskId(run);
  if (runHasNonemptyTitle(run) && taskId) {
    return `运行：${runHeading(run)}，${state}，任务 ${taskId}`;
  }
  return `运行：${runHeading(run)}，${state}`;
}

function lastActivityAt(run: PlatformAgentRun) {
  if (run.last_activity_at) return run.last_activity_at;
  if (run.liveness_detail?.last_activity_at) return run.liveness_detail.last_activity_at;
  if (run.liveness && typeof run.liveness === "object") return run.liveness.last_activity_at;
  return "";
}

function agentLabel(agent?: PlatformRunAgent | null) {
  if (!agent) return "未分配 Agent";
  return agent.display_name || agent.role || agent.agent_id || "未命名 Agent";
}

function eventAgent(event?: { agent?: PlatformRunAgent | null; agent_id?: string; role?: string } | null): PlatformRunAgent | null {
  if (!event) return null;
  if (event.agent) return event.agent;
  if (!event.agent_id && !event.role) return null;
  return { agent_id: event.agent_id ?? "", role: event.role ?? "" };
}

const categoryClass = activityCategoryClass;

function ActivityRow({ event }: { event: PlatformRunActivityEvent }) {
  const agent = eventAgent(event);
  return (
    <li
      className="flex min-w-0 gap-3 border-b border-ra-border/60 py-3 last:border-b-0"
      data-testid={`run-activity-${event.id}`}
    >
      <span className={cn("mt-1 h-2 w-2 shrink-0 rounded-full bg-current", categoryClass(event.category))} aria-hidden="true" />
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
          <p className="min-w-0 text-sm font-medium text-ra-text">{event.title || activityCategoryLabel(event.category)}</p>
          <span className="shrink-0 text-xs text-ra-text-tertiary">{relativeTime(event.timestamp)}</span>
        </div>
        <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-ra-text-secondary">
          <span className="rounded-full bg-ra-light px-2 py-0.5">{activityCategoryLabel(event.category)}</span>
          {agent ? <span>{agentLabel(agent)}</span> : null}
          {event.stage ? <span>{executionStageLabel(event.stage)}</span> : null}
        </div>
        {event.description ? <p title={event.description} className="ra-measure mt-1 text-xs leading-5 text-ra-text-tertiary">{runtimeExplanation(event.description)}</p> : null}
        {event.path ? <p className="mt-1 truncate font-mono text-xs text-ra-text-secondary" title={event.path}>{event.path}</p> : null}
        {event.command && !event.test ? <p className="mt-1 truncate font-mono text-xs text-ra-text-secondary" title={event.command.summary}>{event.command.summary || "命令"} · <span title={runtimeTitle(event.command.status || event.status || "UNKNOWN")}>{runtimeMessage(event.command.status || event.status || "UNKNOWN").label}</span></p> : null}
        {event.test ? <p className="ra-measure mt-1 text-xs text-ra-text-secondary">{event.test.summary || "测试"} · <span title={runtimeTitle(event.test.status || (event.test.exit_code === 0 ? "PASS" : event.test.exit_code == null ? "UNKNOWN" : "FAIL"))}>{runtimeMessage(event.test.status || (event.test.exit_code === 0 ? "PASS" : event.test.exit_code == null ? "UNKNOWN" : "FAIL")).label}</span></p> : null}
      </div>
    </li>
  );
}

function cancelReason(control?: PlatformRunCancelControl) {
  if (!control) return "服务器未提供可用的取消能力。";
  return CANCEL_REASON_LABELS[control.reason_code] ?? "当前任务不支持安全取消。";
}

function unavailableResumeReason(control?: PlatformRunResumeControl) {
  if (control?.availability !== "UNAVAILABLE") return;
  switch (control.reason_code) {
    case "SINGLE_DISPATCH_RECEIPT_EXISTS":
      return "这次调用已有记录，当前无法手动再次派发。";
    case "QUOTA_RESUME_REQUIRES_READMISSION":
      return "这次运行在等待重新通过额度检查，暂不支持手动恢复。";
    case "QUOTA_RESUME_ALREADY_STARTED":
      return "上次额度恢复已开始，结果尚未核对，不能手动再发一次。";
    case "RESUME_ARTIFACT_CONTRACT_INVALID":
      return "保存的任务交付约定无法核对，暂不能恢复。";
  }
}

function resumeReason(control?: PlatformRunResumeControl) {
  if (!control) return "服务器未提供可用的持久化恢复能力。";
  return RESUME_REASON_LABELS[control.reason_code] ?? "当前运行不支持安全恢复。";
}

function focusRunToggle(taskId: string) {
  document.getElementById(`run-toggle-${taskId}`)?.focus();
}

function RunCancelControl({
  taskId,
  control,
  confirming,
  pending,
  error,
  onRequest,
  onConfirm,
  onBack,
  onRetry,
}: {
  taskId: string;
  control?: PlatformRunCancelControl;
  confirming: boolean;
  pending: boolean;
  error: string;
  onRequest: () => void;
  onConfirm: () => void;
  onBack: () => void;
  onRetry: () => void;
}) {
  const cancelButtonRef = useRef<HTMLButtonElement>(null);
  const confirmButtonRef = useRef<HTMLButtonElement>(null);
  const retryButtonRef = useRef<HTMLButtonElement>(null);
  const available = control?.action === "CANCEL"
    && control.scope === "QUEUE_ONLY"
    && control.availability === "AVAILABLE";
  const reason = cancelReason(control);

  useEffect(() => {
    if (confirming && !pending) confirmButtonRef.current?.focus();
  }, [confirming, pending]);

  useEffect(() => {
    if (error && !pending) retryButtonRef.current?.focus();
  }, [error, pending]);

  const retry = () => {
    onRetry();
    if (available) {
      cancelButtonRef.current?.focus();
    } else {
      focusRunToggle(taskId);
    }
  };

  const compact = !available && !confirming && !pending && !error;
  if (compact) {
    return null;
  }

  return (
    <section aria-labelledby={`run-control-heading-${taskId}`} data-testid={`run-control-${taskId}`} className="rounded-xl border border-ra-border/70 bg-ra-light/40 p-3">
      <h3 id={`run-control-heading-${taskId}`} className="text-xs font-semibold uppercase tracking-wide text-ra-text-tertiary">运行控制</h3>
      <div className="mt-2 flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0 text-xs text-ra-text-secondary">
          <p id={`run-cancel-help-${taskId}`} data-testid={`run-cancel-help-${taskId}`} className="mt-1 text-ra-text-tertiary">{reason}</p>
        </div>
        <button
          type="button"
          ref={cancelButtonRef}
          data-testid={`run-cancel-${taskId}`}
          disabled={!available || pending}
          aria-describedby={`run-cancel-help-${taskId}`}
          onClick={onRequest}
          className="inline-flex min-h-10 items-center justify-center rounded-lg border border-ra-border px-3 py-2 text-xs font-medium text-ra-text-secondary hover:bg-ra-light disabled:cursor-not-allowed disabled:opacity-50 focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
        >
          {pending ? "正在取消排队任务…" : "取消排队任务"}
        </button>
      </div>
      {confirming && available && !pending ? (
        <div role="group" aria-label="确认取消排队任务" data-testid={`run-cancel-confirm-${taskId}`} className="mt-3 rounded-lg border border-ra-border bg-ra-base p-3 text-xs text-ra-text-secondary">
          <p>这只会取消尚未获取执行权的排队任务，不会停止正在运行的 Agent。</p>
          <div className="mt-3 flex flex-wrap gap-2">
            <button type="button" ref={confirmButtonRef} onClick={onConfirm} className="inline-flex min-h-10 items-center justify-center rounded-lg bg-ra-accent px-3 py-2 font-medium text-ra-base focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent">确认取消</button>
            <button type="button" onClick={onBack} className="inline-flex min-h-10 items-center justify-center rounded-lg border border-ra-border px-3 py-2 text-ra-text-secondary hover:bg-ra-light focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent">返回</button>
          </div>
        </div>
      ) : null}
      {error ? (
        <div role="alert" data-testid={`run-cancel-error-${taskId}`} className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-ra-status-error/40 bg-ra-status-error/10 p-3 text-xs text-ra-status-error">
          <span>{error}</span>
          <button type="button" ref={retryButtonRef} onClick={retry} className="inline-flex min-h-9 items-center rounded-lg border border-ra-status-error/50 px-2.5 py-1.5 font-medium focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent">重试</button>
        </div>
      ) : null}
    </section>
  );
}

type ResumeAttempt =
  | { phase: "submitting" }
  | { phase: "checking" }
  | { phase: "needs-check"; message: string };

const resumeKey = ["resume-attempts", TASK_API_BASE] as const;
type ResumeAttempts = ReadonlyMap<string, ResumeAttempt>;

// A document-local guard, not a server revision or an exactly-once guarantee.
// Compare the live entry synchronously, including when React has not rendered yet.
function transitionResume(client: QueryClient, id: string, expected: ResumeAttempt | undefined, next?: ResumeAttempt) {
  const entries = client.getQueryData<ResumeAttempts>(resumeKey);
  if (!entries || entries.get(id) !== expected) return false;
  const updated = new Map(entries);
  if (next) updated.set(id, next);
  else updated.delete(id);
  client.setQueryData(resumeKey, updated);
  return true;
}

function coherentResume(detail: PlatformAgentRunDetailWithResume | undefined, id: string) {
  const control = detail?.controls?.resume;
  if (!detail || detail.task_id !== id || !id || typeof detail.title !== "string"
    || ![detail.repository, detail.state, detail.executor_kind, detail.created_at, detail.updated_at,
      detail.failure_classification, detail.goal_id, detail.goal_title, detail.window_id].every(value => typeof value === "string")
    || !detail.state || !detail.usage || typeof detail.usage.status !== "string"
    || !Array.isArray(detail.events) || !Array.isArray(detail.changed_files)
    || !detail.events.every(event => typeof event?.id === "string")
    || !detail.changed_files.every(file => typeof file?.path === "string")
    || !["single", "sequential_team"].includes(detail.orchestration_mode)
    || control?.action !== "RESUME" || control.scope !== "DURABLE_RECOVERY") return false;
  // run_read_model projects INTERRUPTED through its WAITING_FOR_OWNER fallback.
  if (detail.status === "INTERRUPTED" && detail.state !== "WAITING_FOR_OWNER") return false;
  if (control.availability === "AVAILABLE") {
    return detail.status === "INTERRUPTED" && control.reason_code === "INTERRUPTED_DURABLE_READY";
  }
  if (control.availability !== "UNAVAILABLE") return false;
  if (detail.status === "INTERRUPTED") {
    return control.reason_code === "NO_DURABLE_RUN"
      || (detail.orchestration_mode === "single" && Boolean(unavailableResumeReason(control)));
  }
  return control.reason_code === "STATUS_NOT_INTERRUPTED" && [
    "QUEUED", "PREPARING_WORKSPACE", "RUNNING", "RUNNING_FIXTURE", "VALIDATING",
    "READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE", "QUOTA_WAIT", "BLOCKED", "FAILED", "CANCELLED",
  ].includes(detail.status);
}

async function readResumeSnapshot(client: QueryClient, id: string) {
  const queryKey = ["run", id];
  // A poll started before the POST must never satisfy a later explicit check.
  await client.cancelQueries({ queryKey, exact: true });
  const snapshot = await client.fetchQuery({
    queryKey, retry: false, staleTime: 0, networkMode: "always",
    queryFn: async () => {
      const detail = await fetchExactRun(id);
      if (!coherentResume(detail, id)) throw new Error("无法核实运行状态。");
      return detail;
    },
  });
  return coherentResume(snapshot, id);
}

function ResumeFeedback({ attempt, taskId, onCheck }: {
  attempt: ResumeAttempt; taskId: string; onCheck: () => void;
}) {
  if (attempt.phase === "submitting") return (
    <button type="button" disabled data-testid={`run-resume-${taskId}`}>正在提交恢复请求…</button>
  );
  if (attempt.phase === "checking") return <p role="status">正在读取最新运行状态…</p>;
  return (
    <div role="alert" data-testid={`run-resume-error-${taskId}`} className="rounded-lg border border-ra-status-error/40 p-3 text-sm">
      <p>{attempt.message}</p>
      <p>重新检查只读取当前状态，无法确认先前请求是否已执行。再次恢复需要重新确认。</p>
      <button type="button" onClick={onCheck} className="mt-2 rounded-lg border px-3 py-2">重新检查</button>
    </div>
  );
}

function RunResumeControl({
  taskId,
  control,
  confirming,
  onRequest,
  onConfirm,
  onBack,
}: {
  taskId: string;
  control?: PlatformRunResumeControl;
  confirming: boolean;
  onRequest: () => void;
  onConfirm: () => void;
  onBack: () => void;
}) {
  const resumeButtonRef = useRef<HTMLButtonElement>(null);
  const confirmButtonRef = useRef<HTMLButtonElement>(null);
  const available = control?.action === "RESUME"
    && control.scope === "DURABLE_RECOVERY"
    && control.availability === "AVAILABLE";
  const reason = resumeReason(control);

  useEffect(() => {
    if (confirming) confirmButtonRef.current?.focus();
  }, [confirming]);

  if (!available) {
    const message = unavailableResumeReason(control);
    return message ? (
      <p data-testid={`run-resume-reason-${taskId}`} className="text-sm leading-6 text-ra-text-secondary">
        {message}
      </p>
    ) : null;
  }

  return (
    <section aria-labelledby={`run-resume-heading-${taskId}`} data-testid={`run-resume-control-${taskId}`} className="rounded-xl border border-ra-border/70 bg-ra-light/40 p-3">
      <h3 id={`run-resume-heading-${taskId}`} className="text-xs font-semibold uppercase tracking-wide text-ra-text-tertiary">恢复控制</h3>
      <div className="mt-2 flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0 text-xs text-ra-text-secondary">
          <p>恢复中断运行</p>
          <p id={`run-resume-help-${taskId}`} data-testid={`run-resume-help-${taskId}`} className="mt-1 text-ra-text-tertiary">{reason}</p>
        </div>
        <button
          type="button"
          ref={resumeButtonRef}
          data-testid={`run-resume-${taskId}`}
          disabled={!available}
          aria-describedby={`run-resume-help-${taskId}`}
          onClick={onRequest}
          className="inline-flex min-h-10 items-center justify-center rounded-lg border border-ra-border px-3 py-2 text-xs font-medium text-ra-text-secondary hover:bg-ra-light disabled:cursor-not-allowed disabled:opacity-50 focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
        >
          恢复运行
        </button>
      </div>
      {confirming && available ? (
        <div role="group" aria-label="确认恢复中断运行" data-testid={`run-resume-confirm-${taskId}`} className="mt-3 rounded-lg border border-ra-border bg-ra-base p-3 text-xs text-ra-text-secondary">
          <p>恢复会使用持久化运行记录继续执行；服务端仍会重新校验检查点、租约、工作区和执行权限，当前提示不代表恢复一定成功。</p>
          <div className="mt-3 flex flex-wrap gap-2">
            <button type="button" ref={confirmButtonRef} onClick={onConfirm} className="inline-flex min-h-10 items-center justify-center rounded-lg bg-ra-accent px-3 py-2 font-medium text-ra-base focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent">确认恢复</button>
            <button type="button" onClick={onBack} className="inline-flex min-h-10 items-center justify-center rounded-lg border border-ra-border px-3 py-2 text-ra-text-secondary hover:bg-ra-light focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent">返回</button>
          </div>
        </div>
      ) : null}
    </section>
  );
}

function RunDetail({ run, open, selected }: { run: PlatformAgentRun; open: boolean; selected: boolean }) {
  const queryClient = useQueryClient();
  const [confirming, setConfirming] = useState(false);
  const [cancelError, setCancelError] = useState("");
  const [confirmation, setConfirmation] = useState<PlatformAgentRunDetailWithResume>();
  const { data: attempts } = useQuery<ResumeAttempts>({
    queryKey: resumeKey, queryFn: skipToken, initialData: () => new Map(),
    gcTime: Infinity, staleTime: Infinity, structuralSharing: false,
  });
  const lifecycleRef = useRef({ taskId: run.task_id, open, generation: 0, mounted: true });
  if (lifecycleRef.current.taskId !== run.task_id || lifecycleRef.current.open !== open) {
    lifecycleRef.current = {
      taskId: run.task_id,
      open,
      generation: lifecycleRef.current.generation + 1,
      mounted: lifecycleRef.current.mounted,
    };
  }
  const isCurrent = (generation?: number) => Boolean(
    generation !== undefined
      && lifecycleRef.current.mounted
      && lifecycleRef.current.open
      && lifecycleRef.current.taskId === run.task_id
      && lifecycleRef.current.generation === generation,
  );
  const detailQuery = useQuery<PlatformAgentRunDetailWithResume>({
    queryKey: ["run", run.task_id],
    queryFn: () => fetchExactRun(run.task_id),
    enabled: open,
    staleTime: 2_000,
    refetchInterval: open ? 4_000 : false,
  });

  useEffect(() => {
    setConfirming(false);
    setCancelError("");
    setConfirmation(undefined);
  }, [open, run.task_id]);

  useEffect(() => {
    lifecycleRef.current.mounted = true;
    return () => {
      lifecycleRef.current.mounted = false;
    };
  }, []);

  const cancelMutation = useMutation({
    mutationFn: () => cancelRun(run.task_id),
    onMutate: () => {
      setCancelError("");
      return { generation: lifecycleRef.current.generation };
    },
    onSuccess: async (_result, _variables, context) => {
      if (!isCurrent(context?.generation)) return;
      setConfirming(false);
      setCancelError("");
      await Promise.all([
        detailQuery.refetch(),
        queryClient.refetchQueries({ queryKey: ["runs"] }),
        queryClient.refetchQueries({ queryKey: ["goals"] }),
      ]);
    },
    onError: async (error, _variables, context) => {
      if (!isCurrent(context?.generation)) return;
      setConfirming(false);
      if (error instanceof PlatformClientError && error.status === 409) {
        await Promise.all([
          detailQuery.refetch(),
          queryClient.refetchQueries({ queryKey: ["runs"] }),
        ]).catch(() => undefined);
        if (!isCurrent(context?.generation)) return;
        setCancelError("取消请求与最新运行状态冲突，请刷新后重试。");
        return;
      }
      setCancelError("取消请求未完成，请稍后重试。");
    },
  });

  const id = run.task_id;
  const attempt = attempts?.get(id);
  const resume = detailQuery.data?.controls?.resume;
  const visibleResume = resume?.availability === "AVAILABLE" && !coherentResume(detailQuery.data, id)
    ? undefined : resume;
  const ready = (snapshot?: PlatformAgentRunDetailWithResume) => {
    const state = queryClient.getQueryState(["run", id]);
    return state?.status === "success" && state.fetchStatus === "idle" && !state.isInvalidated
      && state.data === snapshot && coherentResume(snapshot, id)
      && snapshot?.controls?.resume?.availability === "AVAILABLE";
  };

  useEffect(() => {
    if (attempt || detailQuery.isError || detailQuery.data !== confirmation) setConfirmation(undefined);
  }, [attempt, detailQuery.data, detailQuery.isError, confirmation]);

  const generation = lifecycleRef.current.generation;
  const check = async (previous: ResumeAttempt, conflict = false) => {
    const checking: ResumeAttempt = { phase: "checking" };
    if (!transitionResume(queryClient, id, previous, checking)) return;
    const valid = await readResumeSnapshot(queryClient, id).catch(() => false);
    const next: ResumeAttempt | undefined = conflict || !valid ? {
      phase: "needs-check",
      message: (conflict ? "恢复请求与最新运行状态冲突。" : "")
        + (valid ? "已重新读取服务器状态，请再次检查。" : "暂时无法核实最新运行状态。"),
    } : undefined;
    transitionResume(queryClient, id, checking, next);
    if (!next && isCurrent(generation) && document.activeElement === document.body) focusRunToggle(id);
  };

  const submit = async () => {
    setConfirmation(undefined);
    if (!confirmation) return;
    if (!ready(confirmation)) {
      transitionResume(queryClient, id, undefined, {
        phase: "needs-check", message: "运行详情已变化，请重新检查。",
      });
      return;
    }
    const submitting: ResumeAttempt = { phase: "submitting" };
    if (!transitionResume(queryClient, id, undefined, submitting)) return;
    try {
      await resumeRunTask(id);
    } catch (error) {
      const status = error instanceof PlatformClientError ? error.status : 0;
      if (status === 409) {
        void queryClient.invalidateQueries({ queryKey: ["runs"] });
        await check(submitting, true);
      } else {
        transitionResume(queryClient, id, submitting, {
          phase: "needs-check",
          message: status >= 400 && status < 500 ? "服务端拒绝了恢复请求。" : "恢复请求结果未知。",
        });
      }
      return;
    }
    void queryClient.invalidateQueries({ queryKey: ["runs"] });
    void queryClient.invalidateQueries({ queryKey: ["goals"] });
    await check(submitting);
  };

  if (!open) return null;

  return (
    <div id={`run-detail-${run.task_id}`} role="region" aria-labelledby={`run-toggle-${run.task_id}`} data-testid={`run-detail-${run.task_id}`} className="mt-4 border-t border-ra-border/70 pt-4">
      {attempt && <ResumeFeedback attempt={attempt} taskId={id} onCheck={() => void check(attempt)} />}
      {detailQuery.isLoading ? (
        <div role="status" aria-live="polite" data-testid={`run-detail-loading-${run.task_id}`} className="rounded-xl border border-dashed border-ra-border py-8 text-center text-sm text-ra-text-tertiary">正在加载运行详情…</div>
      ) : detailQuery.isError ? (
        <div role="alert" data-testid={`run-detail-error-${run.task_id}`} className="rounded-xl border border-dashed border-ra-border py-8 text-center">
          <p className="text-sm text-ra-text-secondary">暂时无法加载运行详情。</p>
          {!attempt && <button type="button" onClick={() => { setCancelError(""); setConfirming(false); setConfirmation(undefined); void detailQuery.refetch(); }} className="mt-3 inline-flex items-center gap-2 rounded-lg border border-ra-border px-3 py-1.5 text-xs text-ra-text-secondary hover:bg-ra-light focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"><RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />重试</button>}
        </div>
      ) : (
        <>
          <RunCancelControl
            taskId={run.task_id}
            control={detailQuery.data?.controls?.cancel}
            confirming={confirming}
            pending={cancelMutation.isPending}
            error={cancelError}
            onRequest={() => { setCancelError(""); setConfirming(true); }}
            onConfirm={() => { cancelMutation.mutate(); }}
            onBack={() => { setCancelError(""); setConfirming(false); }}
            onRetry={() => { setCancelError(""); setConfirming(false); cancelMutation.mutate(); }}
          />
          {!attempt && <div className="mt-3">
            <RunResumeControl
              taskId={id}
              control={visibleResume}
              confirming={Boolean(confirmation && confirmation === detailQuery.data)}
              onRequest={() => {
                if (ready(detailQuery.data)) setConfirmation(detailQuery.data);
                else transitionResume(queryClient, id, undefined, {
                  phase: "needs-check", message: "当前详情尚不能确认恢复条件。",
                });
              }}
              onConfirm={() => void submit()}
              onBack={() => setConfirmation(undefined)}
            />
          </div>}
          <div className="mt-5">
            <RunDetailContent selected={selected} run={detailQuery.data ?? { ...run, events: [], changed_files: [] }} filesLoaded={Array.isArray(detailQuery.data?.changed_files)} />
          </div>
        </>
      )}
    </div>
  );
}

function inactiveDispatch(run: PlatformAgentRun) {
  return (run.status === "QUEUED" || run.status === "INTERRUPTED") && dispatchInactive(run.dispatch_wait);
}

function RunDetailContent({ run, filesLoaded, selected }: { run: PlatformAgentRunDetail; filesLoaded: boolean; selected: boolean }) {
  const [activityExpanded, setActivityExpanded] = useState(false);
  const recentEvents = run.activity ?? run.events ?? [];
  const availableEvents = run.events ?? [];
  const canExpandActivity = availableEvents.length > recentEvents.length;
  const showAvailableActivity = canExpandActivity && activityExpanded;
  const events = showAvailableActivity ? availableEvents : recentEvents;
  const activityTotal = Math.max(run.activity_total ?? run.event_count ?? 0, recentEvents.length, availableEvents.length);
  const activityListId = `run-activity-list-${run.task_id}`;
  const activityCount = activityTotal > events.length
    ? `${showAvailableActivity ? "已显示" : "最近"} ${events.length} / 共 ${activityTotal} 条`
    : `${events.length} 条结构化活动`;
  const changedFiles = run.changed_files ?? [];
  const agents = run.agents ?? [];
  const currentAgent = run.current_agent ?? eventAgent(run.current_activity);
  const fileCount = run.change_summary?.file_count ?? changedFiles.length;
  const additions = run.change_summary?.additions ?? changedFiles.reduce((sum, file) => sum + file.additions, 0);
  const deletions = run.change_summary?.deletions ?? changedFiles.reduce((sum, file) => sum + file.deletions, 0);
  // The run read-model filters paths before computing the summary. Zero
  // displayable rows (or a not-yet-read list) cannot certify a clean worktree.
  const emptyFileRecord = !filesLoaded || fileCount > 0
    ? "未读取到可展示的文件清单"
    : "未记录到可展示的文件变更";

  const history = (
    <div className="space-y-5">
      <div>
        {selected && runHasNonemptyTitle(run) && <p className="break-all font-mono text-xs text-ra-text-tertiary">ID {runTaskId(run)}</p>}
        <p className="mt-2 break-all text-xs text-ra-text-secondary">{run.repository} · {run.executor_kind}</p>
        <dl aria-label="执行信息" className="mt-3 grid grid-cols-1 gap-3 text-xs sm:grid-cols-2 lg:grid-cols-4">
          <div><dt className="text-ra-text-tertiary">当前阶段</dt><dd className="mt-1 text-ra-text-secondary">{executionStageLabel(run.stage)}</dd></div>
          {!inactiveDispatch(run) && <div><dt className="text-ra-text-tertiary">活跃状态</dt><dd className="mt-1"><span className={cn("rounded-full px-2 py-0.5", livenessBadge(run.liveness))}>{livenessLabel(livenessKey(run.liveness))}</span></dd></div>}
          <div><dt className="text-ra-text-tertiary">当前 Agent</dt><dd className="mt-1 inline-flex items-center gap-1.5 text-ra-text-secondary"><UserRound className="h-3.5 w-3.5" aria-hidden="true" />{agentLabel(currentAgent)}</dd></div>
          <div><dt className="text-ra-text-tertiary">最近活动</dt><dd className="mt-1 inline-flex items-center gap-1.5 text-ra-text-secondary"><Clock3 className="h-3.5 w-3.5" aria-hidden="true" />{lastActivityAt(run) ? relativeTime(lastActivityAt(run)) : "未知"}</dd></div>
        </dl>
        {agents.length > 0 ? <div className="mt-3 flex flex-wrap gap-2 text-xs text-ra-text-tertiary" data-testid={`run-agents-${run.task_id}`}>{agents.map((agent) => <span key={`${agent.agent_id}:${agent.role}`} className="rounded-full border border-ra-border px-2 py-1">{agentLabel(agent)} · {agent.role || "role unknown"}</span>)}</div> : null}
      </div>

      <section aria-labelledby={`run-activity-heading-${run.task_id}`} data-testid={`run-activity-section-${run.task_id}`}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 id={`run-activity-heading-${run.task_id}`} className="text-xs font-semibold text-ra-text-tertiary">执行活动</h3>
          <span className="text-xs text-ra-text-tertiary">{activityCount}</span>
        </div>
        {canExpandActivity ? (
          <button
            type="button"
            aria-expanded={showAvailableActivity}
            aria-controls={activityListId}
            onClick={() => setActivityExpanded((expanded) => !expanded)}
            className="mt-1 min-h-7 rounded px-1 text-xs font-medium text-ra-accent hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
          >
            {showAvailableActivity ? "收起较早活动" : "显示较早活动"}
          </button>
        ) : null}
        {activityTotal > events.length && (!canExpandActivity || showAvailableActivity) ? (
          <p className="ra-measure mt-2 text-xs text-ra-text-tertiary">
            {showAvailableActivity ? "更早的活动未包含在本次运行详情中。" : `为保持详情清晰，仅显示最近 ${events.length} 条结构化活动。`}
          </p>
        ) : null}
        {events.length > 0 || canExpandActivity ? (
          <ol id={activityListId} className="mt-2" aria-label="运行活动时间线">
            {events.map((event) => <ActivityRow key={event.id} event={event} />)}
          </ol>
        ) : (
          <p data-testid={`run-activity-empty-${run.task_id}`} className="mt-3 rounded-xl border border-dashed border-ra-border py-6 text-center text-xs text-ra-text-tertiary">暂无结构化活动。</p>
        )}
      </section>

      <section aria-labelledby={`run-files-heading-${run.task_id}`} data-testid={`run-files-section-${run.task_id}`}>
        <div className="flex items-center justify-between gap-3"><h3 id={`run-files-heading-${run.task_id}`} className="text-xs font-semibold text-ra-text-tertiary">变更文件</h3>{fileCount > 0 ? <span className="text-xs text-ra-text-tertiary">变更记录：{fileCount} 个文件 · +{additions} -{deletions}</span> : null}</div>
        {changedFiles.length > 0 ? <ul className="mt-2 divide-y divide-ra-border/60 rounded-xl border border-ra-border" data-testid={`run-files-${run.task_id}`}>{changedFiles.map((file) => <li key={file.path} className="flex min-w-0 items-center gap-2 px-3 py-2 text-xs"><FileCode2 className="h-3.5 w-3.5 shrink-0 text-ra-text-tertiary" aria-hidden="true" /><span className="min-w-0 flex-1 truncate font-mono text-ra-text-secondary" title={file.path}>{file.path}</span><span className="text-ra-status-success">+{file.additions}</span><span className="text-ra-status-error">-{file.deletions}</span></li>)}</ul> : <p data-testid={`run-files-empty-${run.task_id}`} className="mt-3 rounded-xl border border-dashed border-ra-border py-6 text-center text-xs text-ra-text-tertiary">{emptyFileRecord}{runTaskId(run) ? "；是否修改工作区请核对关联任务。" : "；无法确认工作区是否有改动。"}</p>}
      </section>
    </div>
  );
  return (
    <section aria-label="运行概览" data-testid={`run-overview-${run.task_id}`}>
      {run.validation?.functional || run.validation?.command_id === "approved_functional_checks" ? <FunctionalValidationView evidence={run.validation.functional} executor={run.executor_kind} /> : null}
      {run.validation && !run.validation.functional && run.validation.command_id !== "approved_functional_checks" ? <p className="mt-3 text-xs text-ra-text-secondary" data-testid={`run-validation-${run.task_id}`}>验证：<span className="font-mono">{run.validation.command_id}</span> · <span title={runtimeTitle(run.validation.status)}>{runtimeMessage(run.validation.status).label}</span>{run.validation.summary ? ` · ${run.validation.summary}` : ""}</p> : null}
      {selected ? (
        <details>
          <summary className="min-h-7 cursor-pointer text-sm text-ra-text-secondary">
            完整记录 · {activityCount}
          </summary>
          {history}
        </details>
      ) : history}
    </section>
  );
}

function RunCard({ run, selected = false, projects }: {
  run: PlatformAgentRun; selected?: boolean; projects?: Map<string, number>;
}) {
  const project = taskProjectName(run.repository);
  const showProject = projects && projects.size > 1;
  const duplicate = (projects?.get(project) ?? 0) > 1;
  const [open, setOpen] = useState(selected);
  const currentAgent = run.current_agent ?? eventAgent(run.current_activity);
  const currentActivity = run.current_activity;
  const changeSummary = run.change_summary;
  const queueOrCancelled = run.status === "QUEUED" || run.status === "CANCELLED";
  const routineActivity = !currentActivity?.description && (
    (run.status === "QUEUED" && currentActivity?.category === "PLAN" && activityTitleRestatesCategory("PLAN", currentActivity.title))
    || (run.status === "CANCELLED" && currentActivity?.title === "Queued task cancelled")
  );
  const sources = run.usage.unreconciled_sources;
  const usage = run.usage.unreconciled_sources ? null : deriveUsagePresentation(run.usage);

  return (
    <li data-testid={`run-${run.task_id}`} className="rounded-xl border border-ra-border bg-ra-base p-4">
      <button type="button" id={`run-toggle-${run.task_id}`} data-testid={`run-toggle-${run.task_id}`} aria-expanded={open} aria-controls={`run-detail-${run.task_id}`} aria-label={showProject ? `${runToggleAriaLabel(run)}，${project}` : runToggleAriaLabel(run)} onClick={() => setOpen((value) => !value)} className="w-full rounded-lg px-1 py-1 text-left focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="flex min-w-0 items-start gap-2">{open ? <ChevronDown className="mt-0.5 h-4 w-4 shrink-0 text-ra-text-tertiary" aria-hidden="true" /> : <ChevronRight className="mt-0.5 h-4 w-4 shrink-0 text-ra-text-tertiary" aria-hidden="true" />}<div className="min-w-0"><p className="min-w-0 break-words text-sm font-medium text-ra-text" data-testid={`run-heading-${run.task_id}`}>{runHeading(run)}</p>{(duplicate || (open && !selected)) && runHasNonemptyTitle(run) && runTaskId(run) ? <p className="mt-1 min-w-0 break-all font-mono text-xs text-ra-text-tertiary" data-testid={`run-task-id-${run.task_id}`}>ID {runTaskId(run)}</p> : null}<p className="mt-1 break-words text-xs text-ra-text-tertiary">{showProject && <span className="text-ra-text-secondary">{project} · </span>}{relativeTime(run.updated_at)}</p></div></div>
          <span data-testid={`run-state-${run.task_id}`} className={cn("shrink-0 rounded-full px-2.5 py-1 text-xs font-medium", toneBadge(runStateTone(runDisplayState(run)), true))} title={runtimeTitle(runDisplayState(run))}>{runStateStyle(runDisplayState(run)).label}</span>
        </div>
      </button>

      {!queueOrCancelled && !inactiveDispatch(run) && (
        <div className="mt-2 flex flex-wrap items-center gap-3 text-xs text-ra-text-secondary">
          <span className={cn("rounded-full px-2 py-0.5", livenessBadge(run.liveness))} data-testid={`run-liveness-${run.task_id}`}>活跃度：{livenessLabel(livenessKey(run.liveness))}</span>
          {currentAgent && <span data-testid={`run-agent-${run.task_id}`}>{agentLabel(currentAgent)}</span>}
        </div>
      )}
      {!routineActivity && currentActivity ? (
        <div className="mt-3 border-t border-ra-border/60 pt-3" data-testid={`run-current-activity-${run.task_id}`}>
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <Activity className={cn("h-3.5 w-3.5", categoryClass(currentActivity.category))} aria-hidden="true" />
            {/* The read-model derives `title` from the category alone
                (`run_read_model.py::_activity_title`), so on live data it is a
                static English humanisation rather than authored content:
                `AGENT_COMPLETED` is always "Agent completed". Printing it beside
                our own label said one fact twice in two languages, with the
                readable half in the quieter slot. The product language now
                leads; a title the server did *not* derive from the category
                (the mock fixtures carry real ones, e.g. "运行集成测试") is still
                shown in full next to the label. */}
            {activityTitleRestatesCategory(currentActivity.category, currentActivity.title) ? (
              <span className="font-medium text-ra-text-secondary">{inactiveDispatch(run) ? "上次活动" : "当前活动"}：{activityCategoryLabel(currentActivity.category)}</span>
            ) : (
              <>
                <span className="font-medium text-ra-text-secondary">{inactiveDispatch(run) ? "上次活动" : "当前活动"}：{currentActivity.title}</span>
                <span className="text-ra-text-tertiary">· {activityCategoryLabel(currentActivity.category)}</span>
              </>
            )}
          </div>
          {/* Live rows carry no description at all, so the wrapper only
              contributed a blank 4px gap to a row that is already dense. */}
          {currentActivity.description ? <p title={currentActivity.description} className="mt-1 break-words text-xs text-ra-text-tertiary">{currentActivity.title === "Model selected" ? modelChoice(currentActivity.description) : runtimeExplanation(tidyDetail(currentActivity.description))}</p> : null}
        </div>
      ) : null}
      <div className="mt-3 flex flex-wrap items-center gap-3 text-xs">{run.goal_id ? run.goal_title !== runHeading(run) && <span data-testid={`run-goal-${run.task_id}`} className="text-ra-text-secondary" title={run.goal_title}>目标：{displayTitle(cleanIssueTitle(run.goal_title ?? ""), 120)}</span> : <span className="text-ra-text-tertiary">未关联目标</span>}{changeSummary && (!queueOrCancelled || changeSummary.file_count > 0) ? <span data-testid={`run-change-summary-${run.task_id}`} className="text-ra-text-secondary">{changeSummary.file_count > 0 ? `变更记录：${changeSummary.file_count} 个文件 · +${changeSummary.additions} -${changeSummary.deletions}` : "未记录到可展示的文件变更"}</span> : null}{run.publication && run.publication.pr_number > 0 ? <a href={run.publication.pr_url} target="_blank" rel="noreferrer" data-testid={`run-pr-${run.task_id}`} className="inline-flex min-h-6 items-center gap-1 text-ra-accent hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent" title={`打开 PR #${run.publication.pr_number}`}><GitPullRequest className="h-3.5 w-3.5" aria-hidden="true" />PR #{run.publication.pr_number}</a> : null}</div>

      {run.goal_id || runTaskId(run) ? (
        <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-ra-text-secondary">
          {run.goal_id ? (
            <>
              <Link to={`/approvals?goal=${encodeURIComponent(run.goal_id)}`}
                    data-testid={`run-goal-detail-link-${run.task_id}`}
                    className="hover:text-ra-text hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent">
                打开关联目标
              </Link>
              <Link to={`/runs?goal=${encodeURIComponent(run.goal_id)}`}
                    data-testid={`run-goal-history-link-${run.task_id}`}
                    className="hover:text-ra-text hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent">
                查看同目标运行
              </Link>
            </>
          ) : null}
          {runTaskId(run) ? (
            <Link to={`/tasks/${encodeURIComponent(run.task_id)}`}
                  data-testid={`run-task-detail-link-${run.task_id}`}
                  className="hover:text-ra-text hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent">
              打开关联任务
            </Link>
          ) : null}
        </div>
      ) : null}
      <section
        data-testid={`run-usage-${run.task_id}`}
        aria-describedby="runs-cost-context"
        className="mt-3 border-t border-ra-border/60 pt-3"
      >
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
          <div className="flex flex-wrap gap-x-4 gap-y-1 text-ra-text-secondary">
            {sources ? (
              <div data-testid={`run-usage-unreconciled-${run.task_id}`}>
                <p>Magpie 记录可能与原生记录重复，也可能来自其他执行。总用量和总费用尚未核对。</p>
                <ul className="mt-1 space-y-1">
                  {sources.map((source) => <li key={source.source}>{usageSourceLine(source)}</li>)}
                </ul>
              </div>
            ) : usage?.show_totals ? (
              <>
                {usage.show_tokens ? <span>
                  用量 {formatUnits(usage.total_token_units)} tokens
                  {usage.kind === "partial"
                    ? "（部分）"
                    : usage.kind === "observed-zero"
                      ? "（已观测为 0）"
                      : ""}
                </span> : <span>用量未知</span>}
                <span>
                  {usage.cost_coverage === "unknown"
                    ? "费用未知"
                    : `费用 ${formatCost(usage.cost_micro_units)}`}
                  {usage.cost_coverage === "partial"
                    ? "（部分）"
                    : usage.cost_coverage === "observed" && usage.cost_micro_units === 0
                      ? "（已观测为 0）"
                      : ""}
                </span>
                {usage.observation_count === usage.unknown_observation_count ? (
                  <span>{usage.observation_count} 条计量不完整</span>
                ) : <span>
                  {usage.observation_count - usage.unknown_observation_count} /{" "}
                  {usage.observation_count} 条已观测
                  {usage.kind === "partial"
                    ? `，${usage.unknown_observation_count} 条未知`
                    : ""}
                </span>}
              </>
            ) : usage?.kind === "no-observations" ? (
              <span>尚无用量观测记录 · 费用未知</span>
            ) : usage ? (
              <span>用量未知：{usage.observation_count} 条观测均未提供数值 · 费用未知</span>
            ) : null}
          </div>
          <span
            data-testid={`run-enforcement-${run.task_id}`}
            className={cn(
              "rounded-full px-2 py-1 font-medium",
              run.budget?.enforcement_class === "HARD_ADMISSION_ENFORCED"
                ? TONE_SUCCESS_FLAT
                : run.budget?.enforcement_class === "USAGE_UNKNOWN"
                  ? TONE_WARNING_FLAT
                  : TONE_NEUTRAL_FLAT,
            )}
          >
            {ENFORCEMENT_LABELS[run.budget?.enforcement_class ?? "POST_RUN_OBSERVED"]}
          </span>
        </div>
        {run.budget?.enforcement_class === "HARD_ADMISSION_ENFORCED" &&
        run.budget.max_token_units !== null ? (
          <div className="mt-3" data-testid={`run-budget-${run.task_id}`}>
            <div className="mb-1 flex justify-between text-xs text-ra-text-tertiary">
              <span>执行窗口的 Token 预算</span>
              <span title={`${formatUnits(run.budget.observed_token_units + run.budget.reserved_token_units)} / ${formatUnits(run.budget.max_token_units)}（已用 + 本任务预留）`}>
                已用约 {Math.max(run.budget.observed_token_units + run.budget.reserved_token_units > 0 ? 1 : 0, Math.round(((run.budget.observed_token_units + run.budget.reserved_token_units) / Math.max(1, run.budget.max_token_units)) * 100))}%
              </span>
            </div>
            <div
              role="progressbar"
              aria-label="Token hard admission budget"
              aria-valuemin={0}
              aria-valuemax={run.budget.max_token_units}
              aria-valuenow={
                run.budget.observed_token_units + run.budget.reserved_token_units
              }
              className="h-1.5 overflow-hidden rounded-full bg-ra-border"
            >
              <div
                className="h-full rounded-full bg-ra-accent"
                style={{
                  width: `${Math.min(
                    100,
                    ((run.budget.observed_token_units +
                      run.budget.reserved_token_units) /
                      run.budget.max_token_units) *
                      100,
                  )}%`,
                }}
              />
            </div>
          </div>
        ) : null}
        {run.budget?.enforcement_class === "USAGE_UNKNOWN" ? (
          <p
            data-testid={`run-usage-unknown-${run.task_id}`}
            className="mt-2 text-xs text-ra-status-warning"
          >
            供应方未提供用量；UNKNOWN 不是 0，后续派发保持停止。
          </p>
        ) : null}
        {run.budget?.stop_reason === "usage_reservation_overrun" ? (
          <p
            data-testid={`run-usage-overrun-${run.task_id}`}
            className="mt-2 text-xs text-ra-status-warning"
          >
            实际用量超过派发前预留；当前调用仅在完成后发现，后续派发已停止。
          </p>
        ) : null}
        {usage && usage.per_role.length > 0 ? (
          <p className="ra-measure mt-2 text-xs text-ra-text-tertiary">
            角色：{usage.per_role.map((role) => usageRoleLine(role)).join(" · ")}
          </p>
        ) : null}
      </section>
      {run.status === "QUEUED" && run.dispatch_wait === "quota_capacity" ? (
        <p className="mt-2 text-xs text-ra-status-warning">{runtimeExplanation("dispatch_quota_wait")}</p>
      ) : null}
      {run.dispatch_wait && inactiveDispatch(run) ? (
        <p className="mt-2 text-xs text-ra-text-secondary">{runtimeExplanation(run.dispatch_wait)}</p>
      ) : null}
      {run.failure_classification ? <p title={run.failure_classification} data-testid={`run-failure-${run.task_id}`} className="mt-2 text-xs text-ra-status-warning">{runtimeExplanation(run.failure_classification)}</p> : null}
      {run.budget?.stop_reason ? <p title={run.budget.stop_reason} data-testid={`run-stop-reason-${run.task_id}`} className="mt-2 text-xs text-ra-text-secondary">{runtimeExplanation(run.budget.stop_reason)}</p> : null}
      <RunDetail selected={selected} run={run} open={open} />
    </li>
  );
}

export function RunsPage() {
  const [searchParams] = useSearchParams();
  const requestedTaskId = searchParams.get("task") ?? "";
  const requestedGoalId = searchParams.get("goal")?.trim() ?? "";
  const navigation = useHistoryCursor();
  const runsQuery = useQuery({
    queryKey: ["runs", "history", navigation.cursor],
    queryFn: () => fetchRunsPage({ cursor: navigation.cursor }),
    staleTime: 2_000,
    refetchInterval: 4_000,
    refetchOnReconnect: true,
  });
  const runs = runsQuery.data?.items ?? [];
  // History is server-paginated. Do not pretend the current page contains
  // every attempt of a Goal or collapse distinct historical Task IDs.
  const visibleRuns = requestedGoalId
    ? runs.filter((run) => run.goal_id === requestedGoalId)
    : runs;
  const selectedQuery = useQuery({
    queryKey: ["run", requestedTaskId],
    queryFn: () => fetchExactRun(requestedTaskId),
    enabled: Boolean(requestedTaskId),
    staleTime: 2_000,
    refetchInterval: requestedTaskId ? 4_000 : false,
    refetchOnReconnect: true,
  });
  const selectedRun = selectedQuery.data?.task_id === requestedTaskId
    && (!requestedGoalId || selectedQuery.data.goal_id === requestedGoalId)
    ? selectedQuery.data : undefined;
  // Keep identical titles distinguishable before opening an attempt.
  const otherRuns = visibleRuns.filter(run => run.task_id !== requestedTaskId);
  const projectsByTitle = new Map<string, Map<string, number>>();
  for (const run of selectedRun ? [selectedRun, ...otherRuns] : otherRuns) {
    const heading = runHeading(run);
    const project = taskProjectName(run.repository);
    const counts = projectsByTitle.get(heading) ?? new Map<string, number>();
    counts.set(project, (counts.get(project) ?? 0) + 1);
    projectsByTitle.set(heading, counts);
  }
  const selectedGoalMismatch = Boolean(requestedGoalId && selectedQuery.data
    && selectedQuery.data.task_id === requestedTaskId && selectedQuery.data.goal_id !== requestedGoalId);
  const runsOffline = runsQuery.fetchStatus === "paused";
  const selectedOffline = Boolean(requestedTaskId) && selectedQuery.fetchStatus === "paused";
  const goalTitleMatch = requestedGoalId
    ? (selectedRun?.goal_title || visibleRuns.find((run) => run.goal_title)?.goal_title || "").trim()
    : "";
  const scopeGoal = useGoal(
    runsQuery.isSuccess && !requestedTaskId && visibleRuns.length === 0 ? requestedGoalId : undefined,
  );
  const scopeTitle = goalTitleMatch || (scopeGoal.isSuccess && !scopeGoal.isPaused
    && scopeGoal.data.id === requestedGoalId && typeof scopeGoal.data.title === "string"
    ? scopeGoal.data.title.trim() : "");
  const goalScopeLabel = displayTitle(cleanIssueTitle(scopeTitle), 120) || requestedGoalId;
  const hasNextPage = Boolean(runsQuery.data?.next_cursor);

  return (
    <PageSurface data-testid="runs-page">
      <div className="mb-3">
        <Link
          to={requestedGoalId ? `/?goal=${encodeURIComponent(requestedGoalId)}` : "/"}
          data-testid="runs-back-button"
          className="inline-flex min-h-8 items-center rounded-md px-1.5 text-sm font-medium text-ra-text-secondary hover:bg-ra-tertiary hover:text-ra-text focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
        >
          {requestedGoalId ? "← 返回目标" : "← 返回"}
        </Link>
      </div>
      <PageHeader
        title="运行记录"
        icon={PlayCircle}
        description={
          <span
            id="runs-cost-context"
            data-testid="runs-cost-context"
            className="block text-xs leading-5 text-ra-text-tertiary"
          >
            用量和费用是本地观测值，不是账单；没有记录的用量不会当成 0。
          </span>
        }
      />
      {requestedGoalId && (
        <section className="mb-4 flex flex-wrap items-center gap-x-3 gap-y-1 rounded-xl border border-ra-border/60 bg-ra-light/40 px-3 py-2 text-xs text-ra-text-secondary"
                 aria-label="目标运行筛选" data-testid="runs-goal-filter">
          <span className="min-w-0 break-words font-medium text-ra-text" title={requestedGoalId}>
            目标：{goalScopeLabel} · {runsQuery.data === undefined
              ? "当前页尚未读取"
              : `当前页 ${visibleRuns.length} 条关联运行`}
          </span>
          <span className="text-ra-text-tertiary">仅筛选当前已加载页面，未跨页汇总</span>
          <Link to="/runs" className="underline hover:text-ra-text">查看全部运行</Link>
        </section>
      )}
      {requestedTaskId && (
        <section aria-label="选中运行" className="mb-6">
          {selectedOffline && selectedQuery.data === undefined && (
            <p role="status" data-testid="runs-selected-offline" className="rounded-xl border border-ra-border bg-ra-light/50 px-4 py-3 text-xs text-ra-text-secondary">
              当前处于离线状态，已暂停读取选中运行；恢复联网后会自动继续加载。
            </p>
          )}
          {selectedQuery.isPending && !selectedOffline && <LoadingState label="正在加载选中运行…" />}
          {selectedQuery.isError && <ErrorState
            title={selectedRun ? "运行更新失败，显示上次内容" : "选中运行加载失败"}
            error={selectedQuery.error}
            onRetry={() => void selectedQuery.refetch()}
          />}
          {selectedGoalMismatch && (
            <p data-testid="run-selected-goal-mismatch" className="text-xs text-ra-text-secondary">
              指定运行不属于当前筛选的目标；可清除目标筛选后查看该运行。
            </p>
          )}
          {selectedRun && <ul><RunCard key={selectedRun.task_id} run={selectedRun} selected projects={projectsByTitle.get(runHeading(selectedRun))} /></ul>}
        </section>
      )}
      {!(runsQuery.isError && runsQuery.data === undefined && !navigation.hasPrevious) && (
        <HistoryPagination
          navigation={navigation}
          count={runsQuery.data?.items.length}
          total={runsQuery.data?.total}
          totalLabel={requestedGoalId ? "全局共" : "共"}
          nextCursor={runsQuery.data?.next_cursor}
          loading={runsQuery.isFetching || runsOffline}
        />
      )}
      {runsOffline && runsQuery.data !== undefined && (
        <p role="status" data-testid="runs-offline-stale" className="mb-3 rounded-xl border border-ra-border bg-ra-light/50 px-3.5 py-2 text-xs text-ra-text-secondary">
          当前处于离线状态，显示已缓存的记录；恢复联网后会自动更新。
        </p>
      )}
      {runsQuery.isError && <ErrorState
        title={runsQuery.data === undefined ? "暂时无法加载 Agent 运行。" : "运行列表更新失败，显示上次内容"}
        error={runsQuery.error}
        onRetry={() => void runsQuery.refetch()}
      />}
      {runsQuery.isPending && (
        runsOffline ? (
          <div role="status" aria-live="polite" data-testid="runs-offline" className="rounded-2xl border border-dashed border-ra-border px-4 py-10 text-center text-sm text-ra-text-secondary">
            <p className="font-medium text-ra-text">当前处于离线状态，读取已暂停</p>
            <p className="mt-1 text-xs text-ra-text-tertiary">这不代表没有运行记录；恢复联网后会自动继续加载。</p>
          </div>
        ) : (
          <div data-testid="runs-loading"><LoadingState label="正在加载 Agent 运行…" /></div>
        )
      )}
      {runsQuery.data !== undefined && <ul className="space-y-2" data-testid="runs-list">
        {otherRuns.map((run) => <RunCard key={run.task_id} run={run} projects={projectsByTitle.get(runHeading(run))} />)}
        {requestedGoalId && visibleRuns.length === 0 && !requestedTaskId ? (
          <li data-testid="runs-goal-page-empty" className="rounded-2xl border border-dashed border-ra-border px-4 py-6 text-center text-sm text-ra-text-secondary">
            {hasNextPage
              ? (runsOffline
                ? "当前页没有该目标的运行；恢复联网后可以继续翻页查找，不能据此判定历史记录不存在。"
                : "当前页没有该目标的运行；可以继续翻页查找，不能据此判定历史记录不存在。")
              : "当前已是最后一页，这一页没有该目标的关联运行记录。"}
          </li>
        ) : null}
        {runs.length === 0 && !requestedGoalId && !requestedTaskId ? <li className="rounded-2xl border border-dashed border-ra-border py-12 text-center text-sm text-ra-text-tertiary">{runsQuery.data.total === 0 ? "还没有 Agent 运行记录。" : "这一页没有 Agent 运行记录。"}</li> : null}
      </ul>}
    </PageSurface>
  );
}
