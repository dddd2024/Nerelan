import { waitingForDispatch } from "@/lib/task-status-copy";
import type { Task } from "@/types";
import { TaskCard } from "@/components/task-card";
import { LoadingState } from "@/components/loading-state";
import { EmptyState } from "@/components/empty-state";
import { ErrorState } from "@/components/error-state";
import { cn } from "@/lib/cn";
import { Clock, PlayCircle, Flag, ChevronRight } from "lucide-react";

interface TaskInboxProps {
  tasks: Task[] | undefined;
  isLoading: boolean;
  isError: boolean;
  error?: unknown;
  onRetry?: () => void;
  /** Why queued tasks are not dispatched right now, e.g. a nearly full disk. */
  queueHold?: string;
}

/**
 * OpenHands HomeScreen / RecentConversations adaptation.
 *
 * Upstream sources:
 *   frontend/src/routes/home.tsx (tag 1.8.0)
 *   — `px-0 pt-4 bg-transparent h-full flex flex-col
 *      rounded-xl lg:px-[42px] lg:pt-[42px]`
 *   frontend/src/components/features/home/recent-conversations/
 *     recent-conversations.tsx
 *   — section with h3 header, conversation list, skeleton
 *   frontend/src/components/features/conversation-panel/
 *     conversation-panel.tsx
 *   — conversation cards with border-b, hover:bg-ra-tertiary
 *
 * Structurally ported: section-based list with category headers
 * ("需要 Owner 关注", "运行中", "最近任务"), each containing compact
 * conversation-card-style items. Loading shows skeleton cards.
 * Empty state uses icon + text pattern from RecentConversations.
 * Error state uses AlertCircle with the `ra-status-error` token.
 *
 * Modifications: reverse-agent task states replace sandbox statuses;
 * categories map to reverse-agent RunState groups.
 * License: MIT (inherited from OpenHands)
 */
export function TaskInbox({ tasks, isLoading, isError, error, onRetry, queueHold }: TaskInboxProps) {
  if (isLoading) {
    return (
      <div data-testid="task-inbox" data-task-list-layout-incomplete>
        <LoadingState label="加载任务中…" />
      </div>
    );
  }

  if (isError) {
    return (
      <div data-testid="task-inbox" data-task-list-layout-incomplete>
        <ErrorState title="任务加载失败" error={error} onRetry={onRetry} />
      </div>
    );
  }

  if (!tasks || tasks.length === 0) {
    return (
      <div data-testid="task-inbox">
        <EmptyState
          title="未找到任务"
          description="从已批准工作项创建的任务将显示在此处。"
          icon={<Clock className="h-6 w-6" />}
        />
      </div>
    );
  }

  // Local delivery is independent of the original execution state. Keep
  // the incoming order for history even when saves interleave with failures.
  const all = tasks;
  if (tasks.some(task => task.savedCommit)) tasks = tasks.filter(task => !task.savedCommit);

  // A queued task waits for a window to dispatch it, not for the Owner: it gets
  // its own folded group, so 需要你处理 lists only what the Owner can act on.
  const needsAction = (t: Task) => t.state === "READY_FOR_HUMAN" ||
    (t.state === "INTERRUPTED" && t.blocker !== "dispatch_goal_ended") ||
    ((t.state === "WAITING_FOR_OWNER" || t.state === "QUEUED") && !waitingForDispatch(t));
  const needsAttention = tasks.filter(needsAction);
  const queued = tasks.filter(waitingForDispatch);
  const running = tasks.filter((t) => t.state === "RUNNING");
  const recent = tasks.filter((t) => t.state !== "RUNNING" && !waitingForDispatch(t) && !needsAction(t));

  if (all !== tasks) {
    const history = new Set(recent);
    recent.length = 0;
    for (const task of all) if (task.savedCommit || history.has(task)) recent.push(task);
  }

  return (
    <div data-testid="task-inbox" className="space-y-6">
      <Section
        title="需要你处理"
        testId="section-needs-attention"
        icon={<Flag className="h-4 w-4 text-ra-text-tertiary" />}
        count={needsAttention.length}
      >
        <Cards tasks={needsAttention} />
      </Section>
      <Section
        title="运行中"
        testId="section-running"
        icon={<PlayCircle className="h-4 w-4 text-ra-text-tertiary" />}
        count={running.length}
      >
        <Cards tasks={running} />
      </Section>
      {queued.length > 0 ? (
        <details data-testid="section-queued" className="group">
          <summary
            className={cn(
              sectionHeading,
              "cursor-pointer list-none select-none hover:bg-ra-tertiary focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ra-accent",
            )}
          >
            <ChevronRight className="size-4 text-ra-text-tertiary group-open:rotate-90" aria-hidden="true" />
            <h2>排队等待执行</h2>
            <span className="text-xs font-normal text-ra-text-tertiary tabular-nums">({queued.length})</span>
            <span className={cn(
              "basis-full pl-6 text-xs font-normal sm:basis-auto sm:pl-1",
              queueHold ? "text-ra-status-warning" : "text-ra-text-tertiary",
            )}>
              {queueHold || "等待系统安排，开始时间未定"}
            </span>
          </summary>
          <Cards tasks={queued} />
        </details>
      ) : null}
      <Section
        title="最近任务"
        testId="section-recent"
        icon={<Clock className="h-4 w-4 text-ra-text-tertiary" />}
        count={recent.length}
      >
        <Cards tasks={recent} />
      </Section>
    </div>
  );
}

const sectionHeading = "flex flex-wrap items-center gap-x-2 gap-y-1 border-b border-ra-border px-2 py-2.5 text-[15px] font-semibold text-ra-text sm:px-3";

function Section({
  title,
  count,
  icon,
  testId,
  children,
}: {
  title: string;
  count?: number;
  icon?: React.ReactNode;
  testId: string;
  children: React.ReactNode;
}) {
  return (
    <section data-testid={testId} aria-label={title} className="flex flex-col">
      {/*
       * Group icons were tinted accent/warning, which made a decorative icon
       * carry status meaning the heading text already states (`#448` §12
       * "colorful icons as default hierarchy" is an explicit avoid).
       */}
      <div className={sectionHeading}>
        {icon}
        <h2>{title}</h2>
        {typeof count === "number" ? (
          <span className="text-xs font-normal text-ra-text-tertiary tabular-nums">({count})</span>
        ) : null}
      </div>
      {children}
    </section>
  );
}

function Cards({ tasks }: { tasks: Task[] }) {
  return tasks.map((t) => (
    <TaskCard key={t.id} task={t} />
  ));
}
