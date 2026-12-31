import type { Task } from "@/types";
import { taskCopy, uiLocale, type UiLocale } from "@/lib/ui-locale";
import { runtimeExplanation } from "@/lib/runtime-labels";

/** Older hosts also used WAITING_FOR_OWNER for a dispatch queue. */
export function waitingForDispatch(task: Task) {
  if (task.savedCommit || task.failureClassification ||
      (task.blocker && task.blocker !== "dispatch_quota_wait") ||
      (task.backendStatus && task.backendStatus !== "QUEUED")) return false;
  return task.state === "QUEUED" || (task.state === "WAITING_FOR_OWNER" &&
    (task.backendStatus === "QUEUED" || task.nextAction === "Waiting for executor dispatch"));
}

/** Short user-facing copy over machine status; original identifiers remain in diagnostics. */
// The host's next-action sentences (task_service._map_task_to_frontend), in the Owner's words.
const HOST_ACTIONS: Record<string, string> = {
  "Check assistant": "请检查登录状态或换个助手",
  "Check available quota before continuing": "请先查看账户额度，恢复后再继续",
  "Check quota before dispatch": "可查看账户额度，等待系统重新检查",
  "Review linked goal": "查看关联目标和已有记录",
  "Check run history for recovery options": "请查看运行记录，确认能否恢复",
  "Waiting for executor dispatch": "排队中，正在等待安排任务",
  "Executor running": "正在执行",
  "Owner review of functionally validated result": "功能检查已通过，等你审查",
  "Owner review; functional acceptance evidence still required": "请查看改动，确认功能是否符合要求",
};

export function taskActionCopy(value: string | undefined, locale: UiLocale = uiLocale()): string {
  const copy = taskCopy(locale);
  if (!value?.trim()) return copy.noNextAction;
  // Callers usually omit the locale; resolve the Owner's preference so English stays English.
  if (locale !== "en" && HOST_ACTIONS[value.trim()]) return HOST_ACTIONS[value.trim()];
  if (/^Investigate failure classification$/i.test(value.trim())) {
    return copy.investigateFailure;
  }
  return runtimeExplanation(value);
}

export function taskBlockerCopy(value: string | undefined, locale?: UiLocale): string {
  const copy = taskCopy(locale);
  if (!value?.trim()) return copy.noBlocker;
  if (/planner_failed:opencode_timeout:\d+/i.test(value)) {
    return copy.plannerTimeout;
  }
  if (/^(?:codex|claude_code)_no_product_changes$/.test(value.trim())) {
    return copy.noProductChanges;
  }
  return runtimeExplanation(value);
}

export function taskReviewNotice(locale?: UiLocale): string {
  return taskCopy(locale).reviewNotice;
}
