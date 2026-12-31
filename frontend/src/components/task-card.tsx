import { GitBranch } from "lucide-react";
import { Link } from "react-router";
import type { Task } from "@/types";
import { cn } from "@/lib/cn";
import { displayTitle } from "@/lib/display-title";
import { taskTitle } from "@/lib/goal-view";
import { taskProjectName } from "@/lib/task-project";
import { waitingForDispatch, taskActionCopy, taskBlockerCopy } from "@/lib/task-status-copy";
import { runtimeTitle } from "@/lib/runtime-labels";
import {
  formatRelativeTime,
  permissionModeLabel,
  riskTierStyle,
  runStateStyle,
} from "@/lib/format";

interface TaskCardProps {
  task: Task;
  compact?: boolean;
}

/**
 * OpenHands ConversationCard structural port.
 *
 * Upstream sources:
 *   frontend/src/components/features/conversation-panel/conversation-card/
 *     conversation-card.tsx (tag 1.8.0)
 *   - `relative h-auto w-full p-3.5 border-b border-neutral-600 cursor-pointer
 *     hover:bg-[#454545]`
 *   - ConversationCardHeader: status dot + title
 *   - ConversationCardFooter: repo/branch + timestamp
 *
 * Structurally ported: same card structure — status indicator dot,
 * compact title row, repository/branch info, and relative timestamp
 * in a border-b separator layout. The upstream hardcoded hover color is
 * replaced by the `ra-tertiary` surface token; status dot colors are
 * tokenised instead of carrying the upstream palette.
 *
 * Modifications: tasks replace conversations; permission profile badge
 * replaces LLM model; reverse-agent repo/branch fields instead of
 * git_provider/selected_repository.
 * License: MIT (inherited from OpenHands)
 */
export function TaskCard({ task }: TaskCardProps) {
  const state = runStateStyle(task.state);
  const queued = waitingForDispatch(task);
  const risk = riskTierStyle(task.riskTier);
  // A finished run still needs a decision in the inbox. Use a hollow
  // marker here so "waiting for review" does not look like approval.
  const marker = !task.savedCommit && task.state === "READY_FOR_HUMAN"
    ? "border-[1.5px] border-ra-status-warning"
    : state.dot;
  // Same product copy as the detail header; the raw code stays in the
  // tooltip and in the detail page's diagnostics disclosure.
  const blocker = task.blocker || task.failureClassification;
  const rawNote = blocker || task.nextAction;
  const note = blocker ? taskBlockerCopy(blocker)
    : task.savedCommit ? "本机保存版 · " + task.savedCommit.slice(0, 8)
    : task.nextAction ? taskActionCopy(task.nextAction) : undefined;

  // Use the space left by the sidebar, not the viewport: at tablet widths
  // a desktop shell can still have a phone-sized task list.
  return (
    <Link
      to={`/tasks/${task.id}`}
      data-testid={`task-card-${task.id}`}
      className={cn(
        "@container block border-b border-ra-border/70 px-1 py-3.5 last:border-b-0 sm:px-3",
        "transition-colors hover:bg-ra-tertiary focus:outline-none",
        "focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ra-accent",
      )}
    >
      <div
        className={cn(
          "grid grid-cols-[minmax(0,1fr)_auto] items-baseline gap-x-3 gap-y-1 text-xs text-ra-text-tertiary",
          "@min-[50rem]:grid-cols-[minmax(0,1fr)_6rem_30%_7rem] @min-[50rem]:gap-x-6",
        )}
      >
        <span
          className="line-clamp-2 text-[16px] font-medium leading-6 text-ra-text [overflow-wrap:anywhere]"
          title={displayTitle(task.title, 160)}
        >
          {taskTitle(task.title)}
        </span>
        <span
          title={queued ? "排队中" : runtimeTitle(task.state)}
          className="col-start-2 row-start-1 flex items-center justify-end gap-1.5 text-ra-text-secondary @min-[50rem]:justify-start"
        >
          <span className={cn("size-1.5 shrink-0 rounded-full", marker)} aria-hidden="true" />
          {task.savedCommit ? "已保存" : queued ? "排队中" : state.label}
        </span>
        {note ? (
          <p
            className="col-span-2 line-clamp-2 text-[14px] leading-5 text-ra-text-secondary [overflow-wrap:anywhere] @min-[50rem]:col-span-1 @min-[50rem]:row-start-2"
            title={blocker ? rawNote : task.savedCommit || rawNote}
          >
            {note}
          </p>
        ) : null}

        <div
          className={cn(
            "col-span-2 flex flex-wrap items-center gap-x-3 gap-y-1 [overflow-wrap:anywhere]",
            "@min-[50rem]:col-span-1 @min-[50rem]:col-start-3 @min-[50rem]:row-span-2 @min-[50rem]:row-start-1",
          )}
        >
          <span
            data-testid={`task-project-${task.id}`}
            title={task.repository?.trim() || "未归属"}
          >
            项目：{taskProjectName(task.repository)}
          </span>
          {task.draftPr ? <span className="font-mono">#{task.draftPr.number}</span> : null}
          {task.executor ? (
            <span data-testid="task-executor-badge" title={`executor=${task.executor}`}>
              {task.executor === "fixture/provider-free" ? "fixture / provider-free" : task.executor}
            </span>
          ) : null}
          {task.branch ? (
            <span
              className="flex min-w-0 items-center gap-1 font-mono text-[11px] @min-[50rem]:w-full @min-[50rem]:text-xs"
              title={task.branch}
            >
              <GitBranch className="size-3.5 shrink-0" aria-hidden="true" />
              {task.branch}
            </span>
          ) : null}
        </div>

        <div
          className={cn(
            "flex flex-wrap items-center gap-x-3 gap-y-1 [overflow-wrap:anywhere]",
            "@min-[50rem]:col-start-4 @min-[50rem]:row-span-2 @min-[50rem]:row-start-1",
            "@min-[50rem]:flex-col @min-[50rem]:items-start",
          )}
        >
          <span>{permissionModeLabel(task.permissionProfile)}</span>
          {task.riskTier && task.riskTier !== "UNKNOWN" ? (
            <span className={cn(
              "border-l border-ra-border-strong pl-3 @min-[50rem]:border-0 @min-[50rem]:pl-0",
              task.riskTier === "R2" && "text-ra-status-warning",
              task.riskTier === "R3" && "text-ra-status-error",
            )}>
              {risk.label}
            </span>
          ) : null}
        </div>
        <span className="justify-self-end tabular-nums @min-[50rem]:col-start-2 @min-[50rem]:row-start-2 @min-[50rem]:justify-self-start @min-[50rem]:pl-3">
          {formatRelativeTime(task.updatedAt)}
        </span>
      </div>
    </Link>
  );
}
