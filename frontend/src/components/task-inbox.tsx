import { useEffect, useRef, useState } from "react";
import { useLocation, useNavigationType } from "react-router";
import type { Task } from "@/types";
import { TaskCard } from "@/components/task-card";
import { LoadingState } from "@/components/loading-state";
import { EmptyState } from "@/components/empty-state";
import { ErrorState } from "@/components/error-state";
import { cn } from "@/lib/cn";
import { Clock, PlayCircle, Flag, ChevronRight } from "lucide-react";

const VIEW_STATE_PREFIX = "nerelan.task-inbox.view.v1:";

interface StoredInboxViewState {
  scrollTop: number;
  queuedOpen: boolean;
  lastTaskId?: string;
}

function readInboxViewState(key: string): StoredInboxViewState | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.sessionStorage.getItem(`${VIEW_STATE_PREFIX}${key}`);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<StoredInboxViewState>;
    return {
      scrollTop: typeof parsed.scrollTop === "number" && Number.isFinite(parsed.scrollTop) ? Math.max(0, parsed.scrollTop) : 0,
      queuedOpen: parsed.queuedOpen === true,
      lastTaskId: typeof parsed.lastTaskId === "string" ? parsed.lastTaskId : undefined,
    };
  } catch {
    return null;
  }
}

function writeInboxViewState(key: string, next: StoredInboxViewState) {
  if (typeof window === "undefined") return;
  try {
    window.sessionStorage.setItem(`${VIEW_STATE_PREFIX}${key}`, JSON.stringify(next));
  } catch {
    // Best-effort UI restoration only.
  }
}

function scrollContainer(): HTMLElement | null {
  if (typeof document === "undefined") return null;
  return document.querySelector<HTMLElement>('[data-testid="workspace-outlet"]');
}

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
  const location = useLocation();
  const navigationType = useNavigationType();
  const viewKey = `${location.pathname}${location.search}`;
  const [queuedOpen, setQueuedOpen] = useState(() => readInboxViewState(viewKey)?.queuedOpen ?? false);
  const restoredRef = useRef<string | null>(null);

  useEffect(() => {
    setQueuedOpen(readInboxViewState(viewKey)?.queuedOpen ?? false);
  }, [viewKey]);

  useEffect(() => {
    if (isLoading || isError || !tasks || tasks.length === 0) return;
    if (restoredRef.current === viewKey) return;
    restoredRef.current = viewKey;
    if (navigationType !== "POP") return;
    const saved = readInboxViewState(viewKey);
    if (!saved) return;
    const frame = window.requestAnimationFrame(() => {
      const container = scrollContainer();
      if (container && saved.scrollTop > 0) {
        container.scrollTop = saved.scrollTop;
      }
      if (saved.lastTaskId) {
        const escaped = typeof CSS !== "undefined" && typeof CSS.escape === "function"
          ? CSS.escape(saved.lastTaskId)
          : saved.lastTaskId.replace(/"/g, '\\"');
        const row = document.querySelector<HTMLElement>(`[data-testid="task-card-${escaped}"]`);
        row?.focus({ preventScroll: true });
      }
    });
    return () => window.cancelAnimationFrame(frame);
  }, [isError, isLoading, navigationType, tasks, viewKey]);

  const rememberTaskOpen = (taskId: string) => {
    const container = scrollContainer();
    writeInboxViewState(viewKey, {
      scrollTop: container ? container.scrollTop : 0,
      queuedOpen,
      lastTaskId: taskId,
    });
  };

  if (isLoading) {
    return (
      <div data-testid="task-inbox">
        <LoadingState label="加载任务中…" />
      </div>
    );
  }

  if (isError) {
    return (
      <div data-testid="task-inbox">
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

  // A queued task waits for a window to dispatch it, not for the Owner: it gets
  // its own folded group, so 需要你处理 lists only what the Owner can act on.
  const queuedOnly = (t: Task) => t.state === "WAITING_FOR_OWNER" && !t.blocker;
  const needsAttention = tasks.filter(
    (t) => t.state === "READY_FOR_HUMAN" || (t.state === "WAITING_FOR_OWNER" && !queuedOnly(t)),
  );
  const queued = tasks.filter(queuedOnly);
  const running = tasks.filter((t) => t.state === "RUNNING");
  const recent = tasks.filter(
    (t) =>
      t.state !== "WAITING_FOR_OWNER" &&
      t.state !== "READY_FOR_HUMAN" &&
      t.state !== "RUNNING",
  );

  return (
    <div data-testid="task-inbox" className="space-y-4">
      <Section
        title="需要你处理"
        testId="section-needs-attention"
        icon={<Flag className="h-4 w-4 text-ra-text-tertiary" />}
        count={needsAttention.length}
      >
        <Cards tasks={needsAttention} onOpenTask={rememberTaskOpen} />
      </Section>
      <Section
        title="运行中"
        testId="section-running"
        icon={<PlayCircle className="h-4 w-4 text-ra-text-tertiary" />}
        count={running.length}
      >
        <Cards tasks={running} onOpenTask={rememberTaskOpen} />
      </Section>
      {queued.length > 0 ? (
        <details
          data-testid="section-queued"
          className="group"
          open={queuedOpen}
          onToggle={(event) => {
            const nextOpen = event.currentTarget.open;
            setQueuedOpen(nextOpen);
            const saved = readInboxViewState(viewKey);
            writeInboxViewState(viewKey, {
              scrollTop: scrollContainer()?.scrollTop ?? saved?.scrollTop ?? 0,
              queuedOpen: nextOpen,
              lastTaskId: saved?.lastTaskId,
            });
          }}
        >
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
              {queueHold || "执行窗口开启后会自动派发"}
            </span>
          </summary>
          <Cards tasks={queued} onOpenTask={rememberTaskOpen} />
        </details>
      ) : null}
      <Section
        title="最近任务"
        testId="section-recent"
        icon={<Clock className="h-4 w-4 text-ra-text-tertiary" />}
        count={recent.length}
      >
        <Cards tasks={recent} onOpenTask={rememberTaskOpen} />
      </Section>
    </div>
  );
}

const sectionHeading = "flex flex-wrap items-center gap-x-2 gap-y-1 rounded-md bg-ra-base px-2 py-2 text-sm font-semibold text-ra-text sm:px-3";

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

function Cards({ tasks, onOpenTask }: { tasks: Task[]; onOpenTask: (taskId: string) => void }) {
  return tasks.map((t) => (
    <TaskCard key={t.id} task={t} onSelect={onOpenTask} />
  ));
}
