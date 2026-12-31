/**
 * A goal as an agent conversation, the way Claude and Codex show one: the
 * Owner's request, then each agent attempt as an assistant turn with its words
 * as prose and its tool calls as collapsible rows.
 *
 * Nerelan stays the source of truth: this only converts the goal timeline into
 * assistant-ui messages (`ThreadMessageLike`); nothing is sent back.
 */
import { quotaResetKey, quotaResetText } from "@/lib/quota-reset";
import type { ThreadMessageLike } from "@assistant-ui/react";
import type { PlatformGoal, PlatformRunActivityEvent, PlatformTimelineAttempt, PlatformTimelineStep } from "@/lib/platform-client";
import { checkSummary, goalObservation, isCodexPlaceholder, mergeTimelineSteps, hostRetried, cleanSpeech } from "@/components/goal-timeline";
import { statusFor } from "@/components/goal-progress";
import { collapseRepeats, eventDetail, failureText, meaningfulEvents, modelName } from "@/lib/run-explain";
import { objectiveText, stepTitle } from "@/lib/goal-view";
import type { PlatformGoalTimeline } from "@/lib/platform-client";

/** Categories shown as tool calls; the rest are notes on the attempt. */
const TOOL_CATEGORIES = new Set(["READ", "SEARCH", "EDIT", "COMMAND", "TEST"]);
const STOPPED = new Set(["FAILED", "BLOCKED", "INTERRUPTED"]);

export interface AttemptHeader {
  step: string;
  attempt: number;
  attempts: number;
  agent: string;
  startedAt?: string;
  state: "running" | "done" | "stopped" | "queued" | "waiting" | "retried";
  live?: string;
}

export interface AttemptStop {
  /** The plan step, so the stop card can offer the Owner retry in place. */
  planTaskId: string;
  /** "180 个通过，1 个失败：…" when the host's message carries a pytest summary. */
  checks: string;
  label: string;
  nextStep: string;
  detail: string;
  /** A later attempt already retried this one: history, not an alert. */
  superseded: boolean;
}

export interface AttemptFiles {
  files: Array<{ path: string; additions: number; deletions: number }>;
}

export interface ToolArgs {
  [key: string]: string;
  category: string;
  detail: string;
}

const EXECUTORS: Record<string, string> = { opencode: "OpenCode", codex: "Codex", claude_code: "Claude Code", deterministic_fixture: "演示" };

function speech(event: PlatformRunActivityEvent): boolean {
  return event.type === "EXECUTOR_PROGRESS" && event.progress_kind === "text";
}

function attemptState(attempt: PlatformTimelineAttempt): AttemptHeader["state"] {
  if (attempt.status === "QUOTA_WAIT") return "waiting";
  if (hostRetried(attempt.retry_reason)) return "retried";
  const state = statusFor(attempt.status);
  if (state === "running") return "running";
  if (state === "review-ready" || state === "fixture-review-ready") return "done";
  if (STOPPED.has(attempt.status) || state === "blocked" || state === "interrupted") return "stopped";
  return "queued";
}

type Part = Exclude<ThreadMessageLike["content"], string>[number];

function answerParts(attempt: PlatformTimelineAttempt): Part[] {
  const answer = attempt.summary ?? "";
  if (!answer) return [];
  const plain: Part[] = [{ type: "text", text: cleanSpeech(answer) }];
  if (!Array.isArray(attempt.summary_tables) || !attempt.summary_tables.length) return plain;
  const lines = answer.split(/\r\n?|\n/);
  const parts: Part[] = [];
  let cursor = 0;
  for (const table of attempt.summary_tables) {
    if (!table || !Number.isInteger(table.start) || !Number.isInteger(table.end)) return plain;
    const { start, end, rows } = table;
    if (start < cursor || end > lines.length || !Array.isArray(rows) || rows.length < 2
      || end - start !== rows.length + 1 || !rows.every(row => Array.isArray(row) && row.length > 0
        && row.length === rows[0].length && row.every(cell => typeof cell === "string"))) return plain;
    const before = cleanSpeech(lines.slice(cursor, start).join("\n"));
    if (before) parts.push({ type: "text", text: before });
    parts.push({ type: "data-table", id: attempt.task_id + "-table-" + start,
      data: { rows, source: lines.slice(start, end).join("\n") } });
    cursor = end;
  }
  const tail = cleanSpeech(lines.slice(cursor).join("\n"));
  if (tail) parts.push({ type: "text", text: tail });
  return parts;
}

function attemptParts(step: PlatformTimelineStep, attempt: PlatformTimelineAttempt, role?: string, switching = false): Part[] {
  const header: AttemptHeader = {
    step: stepTitle(step.title, role),
    attempt: attempt.index,
    attempts: step.attempts.length,
    agent: [EXECUTORS[attempt.executor_kind ?? ""] ?? attempt.executor_kind, !switching && modelName(attempt.binding_ref)].filter(Boolean).join(" · "),
    startedAt: attempt.started_at,
    state: attemptState(attempt),
    live: attempt.live?.state,
  };
  const parts: Part[] = [{ type: "data-attempt", id: `${attempt.task_id}-header`, data: header }];
  const said = new Set<string>();
  const reason = STOPPED.has(attempt.status) && !hostRetried(attempt.retry_reason)
    ? failureText(attempt.failure, attempt.status) : undefined;
  const superseded = attempt.index < step.attempts.length;
  // The failure summary may have come from a different poll than these events.
  // Only omit the newest reason if the displayed stop card covers that exact event.
  const latestReason = [...attempt.events].reverse().find((event) =>
    event.type === "EXECUTOR_FINISHED" || event.type === "VALIDATED");
  const stopEventId = attempt.failure?.event_id;
  const coveredReason = reason && !superseded && stopEventId && latestReason
    && latestReason.id === stopEventId && latestReason.task_id === attempt.task_id ? latestReason : undefined;
  // Fold only identical, detail-free notices. Two truncated commands may
  // look the same yet describe different actions, so keep both of them.
  const rows = meaningfulEvents(attempt.events).map(event => ({ event, key: event.id }));
  for (const { event, repeats } of collapseRepeats(rows, (a, b) =>
    isCodexPlaceholder(a) && isCodexPlaceholder(b) && a.task_id === b.task_id
    && a.agent_id === b.agent_id && a.agent?.agent_id === b.agent?.agent_id && a.role === b.role
    && a.stage === b.stage && a.status === b.status)) {
    if (speech(event)) {
      const text = cleanSpeech(event.description);
      // A lone "…" (often a mis-decoded ellipsis) says nothing.
      if (/[\p{L}\p{N}]/u.test(text)) {
        parts.push({ type: "text", id: event.id, text });
        said.add(text);
      }
    } else if (event.type === "EXECUTOR_FINISHED" && event.category === "BLOCKED") {
      const detail = (event.description ?? "").trim();
      // Even an exact match may have different truncation/redaction in the summary.
      if (detail && !(event === coveredReason && reason?.detail?.includes(detail))) {
        parts.push({ type: "data-note", id: event.id, data: { text: `执行受阻：${detail}` } });
      }
    } else if (event.category === "DIAGNOSTIC") {
      // Keep the exact clipped text available. Do not fold failures,
      // different attempts or structured tool observations.
      const compact = event.type === "EXECUTOR_PROGRESS" && event.task_id === attempt.task_id
        && (!event.status || event.status === "UNKNOWN") && !event.progress_kind && !event.tool_phase
        && !event.evidence_ref && !event.command && !event.test && !event.path && !event.command_summary;
      const text = goalObservation(event);
      const excerpt = event.description?.replace(/\.\.\.\[TRUNCATED\]$/, "").trimEnd();
      const fold = compact && event.description?.endsWith("...[TRUNCATED]") && (
        excerpt.length >= 40 && attempt.summary?.startsWith(excerpt) ? "答复摘录"
          : text.startsWith("PowerShell · ") && event.description.startsWith('"') ? "PowerShell 命令" : null
      );
      const traceOnly = compact && isCodexPlaceholder(event);
      parts.push({ type: "data-note", id: event.id, data: repeats > 1
        ? { text: "收到 " + repeats + " 条 Codex 活动记录", taskId: attempt.task_id, traceOnly }
        : fold ? { text, fold, taskId: attempt.task_id } : traceOnly ? { text, traceOnly } : { text } });
    } else if (TOOL_CATEGORIES.has(String(event.category)) || event.type === "EXECUTOR_PROGRESS") {
      const args: ToolArgs = { category: String(event.category), detail: eventDetail(event) || event.title };
      parts.push({ type: "tool-call", toolCallId: event.id, toolName: String(event.category).toLowerCase(), args, result: "done" });
    } else if (event.title === "Model selected") {
      parts.push({ type: "data-note", id: event.id, data: { text: eventDetail(event) } });
    }
  }
  if (!said.size && attempt.narration?.length) {
    parts.splice(1, 0, ...attempt.narration.map((item): Part => ({ type: "text", text: cleanSpeech(item.text) })));
  }
  // Runs from before live progress kept only a tool count.
  const hasLiveProgress = attempt.events.some((event) => event.type === "EXECUTOR_PROGRESS" && event.category !== "DIAGNOSTIC");
  const legacyTools = hasLiveProgress ? 0 : attempt.tool_actions ?? 0;
  if (legacyTools > 0) {
    parts.push({ type: "data-note", id: `${attempt.task_id}-legacy`, data: { text: `调用了 ${legacyTools} 次工具（这次运行没有记录每次调用的明细）` } });
  }
  if (attempt.events_truncated) {
    parts.push({ type: "data-note", id: `${attempt.task_id}-truncated`, data: {
      text: `只显示最近 ${attempt.events.length} 条记录，共 ${attempt.events_total} 条`, taskId: attempt.task_id } });
  }
  const files = attempt.changed_files ?? [];
  if (files.length) {
    const data: AttemptFiles = { files: files.map((file) => ({ path: file.path, additions: file.additions ?? 0, deletions: file.deletions ?? 0 })) };
    parts.push({ type: "data-files", id: `${attempt.task_id}-files`, data });
  }
  // The agent's final answer is prose like the rest of its turn.
  parts.push(...answerParts(attempt));
  if (reason) {
    const stop: AttemptStop = {
      ...reason, planTaskId: step.plan_task_id, checks: checkSummary(reason.detail),
      superseded,
    };
    parts.push({ type: "data-stop", id: `${attempt.task_id}-stop`, data: stop });
  }
  return parts;
}

export interface GoalThread {
  messages: ThreadMessageLike[];
  running: boolean;
  steps: PlatformTimelineStep[];
}

/** The whole goal as messages, oldest first. */
export function goalThread(goal: PlatformGoal, timeline?: PlatformGoalTimeline): GoalThread {
  const linked = mergeTimelineSteps(goal, timeline);
  // Before dispatch a goal has a plan but no task links: show its steps as not started.
  const plan = timeline?.plan?.length ? timeline.plan : goal.tasks.map((task) => ({ plan_task_id: task.id, title: task.title }));
  const steps: PlatformTimelineStep[] = linked.length ? linked
    : plan.map((item) => ({ plan_task_id: item.plan_task_id, title: item.title, status: "QUEUED", attempts: [] }));
  const roles = new Map((timeline?.plan ?? []).map((item) => [item.plan_task_id, item.role]));
  for (const task of goal.tasks) if (!roles.has(task.id) && task.agent_role) roles.set(task.id, task.agent_role);
  const messages: ThreadMessageLike[] = [{
    id: `${goal.id}-objective`, role: "user",
    content: objectiveText(goal) || goal.objective || goal.title,
    createdAt: goal.created_at ? new Date(goal.created_at) : undefined,
  }];
  let running = false;
  for (const step of steps) {
    for (const attempt of step.attempts) {
      const state = attemptState(attempt);
      if (state === "running") running = true;
      messages.push({
        id: attempt.task_id,
        role: "assistant",
        content: attemptParts(step, attempt, roles.get(step.plan_task_id) ?? step.plan_task_id,
          goal.assistant_recovery?.task_id === attempt.task_id),
        // A queued attempt's timestamp is its creation, not a start: it sorts last.
        createdAt: attempt.started_at && state !== "queued" ? new Date(attempt.started_at) : undefined,
        status: state === "running" ? { type: "running" } : { type: "complete", reason: "stop" },
      });
    }
  }
  for (const reset of timeline?.quota_resets ?? []) {
    messages.push({
      id: `quota-reset:${quotaResetKey(reset)}`, role: "system",
      content: [{ type: "text", text: quotaResetText(reset) }], createdAt: new Date(reset.observed_at),
    });
  }
  // One conversation in time order across steps; attempts that have not started go last.
  const [request, ...turns] = messages;
  const at = (message: ThreadMessageLike) => message.createdAt?.getTime() ?? Number.MAX_SAFE_INTEGER;
  turns.sort((a, b) => at(a) - at(b));
  return { messages: [request, ...turns], running, steps };
}
