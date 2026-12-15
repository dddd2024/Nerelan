/**
 * The goal page as an agent conversation (Claude / Codex conventions), built on
 * assistant-ui primitives over Nerelan's own goal timeline:
 * - a centred column: the Owner's request, then each agent attempt as an
 *   assistant turn with its words as prose and its tool calls folded into one
 *   row ("运行 3 条命令、读取 2 个文件") that expands;
 * - a read-only execution thread; new requests start from the New Goal action;
 * - steps, changes and checks are available on demand within the workspace.
 */
import { createContext, useContext, useMemo, useState, type PropsWithChildren } from "react";
import {
  AssistantRuntimeProvider,
  MessagePrimitive,
  ThreadPrimitive,
  useAuiState,
  useExternalStoreRuntime,
  type DataMessagePartProps,
  type TextMessagePartProps,
  type ThreadMessageLike,
  type ToolCallMessagePartProps,
} from "@assistant-ui/react";
import { MarkdownTextPrimitive } from "@assistant-ui/react-markdown";
import { ArrowDown, ChevronRight, CircleAlert, FileText, FolderSearch, LoaderCircle, PencilLine, Search, SquareTerminal, TestTube2 } from "lucide-react";
import { Link } from "react-router";
import type { PlatformGoal, PlatformGoalTimeline, PlatformRetryOptions } from "@/lib/platform-client";
import { runtimeMessage } from "@/lib/runtime-labels";
import { goalThread, type AttemptFiles, type AttemptHeader, type AttemptStop, type ToolArgs } from "@/lib/goal-thread";
import { formatRelativeTime } from "@/lib/format";
import { GoalDeliverySummary, GoalStepStrip } from "@/components/goal-delivery-summary";
import { StepRetry } from "@/components/step-retry";
import { livenessLabel } from "@/lib/run-vocabulary";
import { cn } from "@/lib/cn";

const TOOL_ICON: Record<string, typeof FileText> = {
  read: FileText, search: Search, edit: PencilLine, command: SquareTerminal, test: TestTube2,
};
const TOOL_VERB: Record<string, [string, string]> = {
  read: ["读取", "个文件"], search: ["搜索", "次"], edit: ["修改", "处"], command: ["运行", "条命令"], test: ["运行", "项检查"],
};

/** A fact about the run's surroundings (a quota reset), not a turn of the conversation. */
function SystemMessage() {
  return (
    <MessagePrimitive.Root className="mb-6 text-center text-xs text-ra-text-tertiary" data-testid="thread-system-message">
      <MessagePrimitive.Parts />
    </MessagePrimitive.Root>
  );
}

function UserMessage() {
  const [open, setOpen] = useState(false);
  const text = useAuiState((state) => state.message.parts.map((part) => ("text" in part ? String(part.text) : "")).join(""));
  const long = text.length > 220 || text.split("\n").length > 4;
  return (
    <MessagePrimitive.Root className="mb-8 flex justify-end lg:mb-6 lg:justify-start" data-testid="thread-user-message">
      <div className="max-w-[80%] rounded-2xl bg-ra-tertiary px-4 py-3 lg:w-full lg:max-w-none lg:rounded-lg lg:border lg:border-ra-border lg:border-l-2 lg:border-l-ra-border-strong lg:bg-ra-light lg:px-5 lg:py-3.5">
        <span className="mb-1 hidden text-xs font-semibold text-ra-text-tertiary lg:block">目标说明</span>
        <div className={cn("whitespace-pre-line text-base leading-[1.75] text-ra-text", long && !open && "line-clamp-4")}>
          <MessagePrimitive.Parts />
        </div>
        {long && (
          <button type="button" onClick={() => setOpen((value) => !value)}
            className="mt-0.5 text-xs text-ra-text-tertiary hover:text-ra-text focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent">
            {open ? "收起" : "展开全文"}
          </button>
        )}
      </div>
    </MessagePrimitive.Root>
  );
}

/** The agent's words as markdown, styled like an agent chat's prose. Raw HTML is never rendered. */
const MARKDOWN_COMPONENTS = {
  p: ({ node: _node, ...props }: { node?: unknown }) => <p className="my-2 text-base leading-[1.75] text-ra-text lg:max-w-[68ch]" {...props} />,
  ul: ({ node: _node, ...props }: { node?: unknown }) => <ul className="my-2 list-disc space-y-1 pl-5 text-base leading-[1.75] text-ra-text" {...props} />,
  ol: ({ node: _node, ...props }: { node?: unknown }) => <ol className="my-2 list-decimal space-y-1 pl-5 text-base leading-[1.75] text-ra-text" {...props} />,
  h1: ({ children, node: _node, ...props }: PropsWithChildren<{ node?: unknown }>) => <h3 className="mb-1 mt-4 text-base font-semibold text-ra-text" {...props}>{children}</h3>,
  h2: ({ children, node: _node, ...props }: PropsWithChildren<{ node?: unknown }>) => <h3 className="mb-1 mt-4 text-base font-semibold text-ra-text" {...props}>{children}</h3>,
  h3: ({ children, node: _node, ...props }: PropsWithChildren<{ node?: unknown }>) => <h4 className="mb-1 mt-3 text-[15px] font-semibold text-ra-text" {...props}>{children}</h4>,
  strong: ({ node: _node, ...props }: { node?: unknown }) => <strong className="font-semibold text-ra-text" {...props} />,
  code: ({ node: _node, ...props }: { node?: unknown }) => <code className="rounded bg-ra-tertiary px-1 py-0.5 font-mono text-[13px]" {...props} />,
  pre: ({ node: _node, ...props }: { node?: unknown }) => <pre className="my-2 overflow-x-auto rounded-xl bg-ra-tertiary p-3 font-mono text-xs leading-5" {...props} />,
  a: ({ children, node: _node, ...props }: PropsWithChildren<{ node?: unknown }>) => <a className="text-ra-accent underline-offset-2 hover:underline" target="_blank" rel="noreferrer" {...props}>{children}</a>,
};

function Prose(_: TextMessagePartProps) {
  return <MarkdownTextPrimitive components={MARKDOWN_COMPONENTS} />;
}

function ToolRow(props: ToolCallMessagePartProps) {
  const args = props.args as ToolArgs;
  const Icon = TOOL_ICON[props.toolName] ?? FolderSearch;
  return (
    <li className="flex min-w-0 items-center gap-2 py-0.5 text-[13px] text-ra-text-secondary" data-testid={`thread-tool-${props.toolCallId}`}>
      <Icon className="h-3.5 w-3.5 shrink-0 text-ra-text-tertiary" aria-hidden="true" />
      <span className="min-w-0 flex-1 truncate font-mono text-xs" title={args?.detail}>{args?.detail}</span>
    </li>
  );
}

/** Consecutive tool calls fold into one row, the way agent chats show "Ran 3 commands". */
function ToolGroup({ children, startIndex, endIndex }: PropsWithChildren<{ startIndex: number; endIndex: number }>) {
  const parts = useAuiState((state) => state.message.parts) as readonly { type: string; toolName?: string }[];
  const counts = new Map<string, number>();
  for (const part of parts.slice(startIndex, endIndex + 1)) {
    if (part.type === "tool-call" && part.toolName) counts.set(part.toolName, (counts.get(part.toolName) ?? 0) + 1);
  }
  const summary = [...counts.entries()].map(([name, n]) => TOOL_VERB[name] ? `${TOOL_VERB[name][0]} ${n} ${TOOL_VERB[name][1]}` : `${n} 个动作`).join("、");
  return (
    <details className="group my-1.5" data-testid="thread-tool-group">
      <summary className="flex w-fit cursor-pointer list-none items-center gap-1 rounded-md py-0.5 text-[13px] text-ra-text-tertiary hover:text-ra-text-secondary focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent [&::-webkit-details-marker]:hidden">
        {summary || "工具调用"}
        <ChevronRight className="h-3.5 w-3.5 transition-transform group-open:rotate-90" aria-hidden="true" />
      </summary>
      <ul className="mt-1 max-h-72 overflow-y-auto border-l border-ra-border pl-3">{children}</ul>
    </details>
  );
}

const STATE_TEXT: Record<AttemptHeader["state"], [string, string]> = {
  running: ["进行中", "text-ra-accent"],
  done: ["完成", "text-ra-status-running"],
  stopped: ["停下", "text-ra-status-error"],
  queued: ["等待开始", "text-ra-text-tertiary"],
  waiting: [runtimeMessage("QUOTA_WAIT").label, "text-ra-text-tertiary"],
  retried: ["被中断，已自动重试", "text-ra-text-tertiary"],
};

function AttemptHeaderPart(props: DataMessagePartProps) {
  const data = props.data as AttemptHeader;
  const [label, tone] = STATE_TEXT[data.state];
  return (
    <div className="mb-1.5 flex flex-wrap items-baseline gap-x-1.5 gap-y-0.5 text-xs text-ra-text-tertiary lg:mb-2 lg:items-center lg:gap-x-2" data-testid="thread-attempt-header">
      <span className="text-[13px] font-medium text-ra-text-secondary lg:text-[15px] lg:font-semibold lg:text-ra-text">{data.step}</span>
      {data.attempts > 1 && <span>第 {data.attempt} 次</span>}
      {data.agent && <span>· {data.agent}</span>}
      {data.startedAt && data.state !== "queued" && <span>· {formatRelativeTime(data.startedAt)}</span>}
      <span className={cn("ml-auto inline-flex items-center gap-1 lg:rounded-md lg:border lg:border-ra-border lg:bg-ra-base lg:px-2 lg:py-0.5 lg:font-medium", tone)}>
        {data.state === "running" && <LoaderCircle className="h-3 w-3 animate-spin" aria-hidden="true" />}
        {data.state === "running" && data.live ? livenessLabel(data.live) : label}
      </span>
    </div>
  );
}

function NotePart(props: DataMessagePartProps) {
  const data = props.data as { text: string; taskId?: string };
  return (
    <p className="my-1 text-xs text-ra-text-tertiary">
      {data.text}
      {data.taskId && <Link to={`/runs?task=${encodeURIComponent(data.taskId)}`} className="ml-1 text-ra-accent hover:underline">查看本次运行详情</Link>}
    </p>
  );
}

function FilesPart(props: DataMessagePartProps) {
  const data = props.data as AttemptFiles;
  const add = data.files.reduce((sum, file) => sum + file.additions, 0);
  const del = data.files.reduce((sum, file) => sum + file.deletions, 0);
  return (
    <details className="group my-2 rounded-xl border border-ra-border lg:rounded-lg lg:bg-[var(--ra-panel-bg)]" data-testid="thread-files">
      <summary className="flex cursor-pointer list-none items-center gap-2 px-3 py-2 text-[13px] text-ra-text hover:bg-ra-light/50 focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent [&::-webkit-details-marker]:hidden">
        改了 {data.files.length} 个文件
        <span className="font-mono text-xs text-ra-status-running">+{add}</span>
        <span className="font-mono text-xs text-ra-status-error">−{del}</span>
        <ChevronRight className="ml-auto h-3.5 w-3.5 text-ra-text-tertiary transition-transform group-open:rotate-90" aria-hidden="true" />
      </summary>
      <ul className="border-t border-ra-border px-3 py-1.5">
        {data.files.map((file) => (
          <li key={file.path} className="flex items-center gap-2 py-0.5 font-mono text-xs">
            <span className="min-w-0 flex-1 truncate text-ra-text-secondary" title={file.path}>{file.path}</span>
            <span className="text-ra-status-running">+{file.additions}</span>
            <span className="text-ra-status-error">−{file.deletions}</span>
          </li>
        ))}
      </ul>
    </details>
  );
}

/** The goal and its retry options, for parts that act on a step (the stop card's retry). */
const ThreadContext = createContext<{ goalId: string; retry?: PlatformRetryOptions }>({ goalId: "" });

function StopPart(props: DataMessagePartProps) {
  const data = props.data as AttemptStop;
  const { goalId, retry } = useContext(ThreadContext);
  if (data.superseded) {
    return <p className="my-2 text-xs text-ra-text-tertiary" data-testid="thread-stop">这次因“{data.label}”停下，之后已重试。</p>;
  }
  return (
    <div role="alert" className="my-2 flex items-start gap-2 rounded-xl bg-ra-status-error/5 px-3 py-2.5" data-testid="thread-stop">
      <CircleAlert className="mt-0.5 h-4 w-4 shrink-0 text-ra-status-error" aria-hidden="true" />
      <div className="min-w-0 text-sm">
        <p className="font-medium text-ra-text">停下了：{data.label}</p>
        {data.checks && <p className="mt-0.5 text-ra-text">{data.checks}</p>}
        {data.nextStep && <p className="mt-0.5 text-ra-text-secondary">{data.nextStep}</p>}
        {data.detail && (
          <details className="mt-1 text-xs text-ra-text-tertiary">
            <summary className="w-fit cursor-pointer hover:text-ra-text-secondary">技术细节</summary>
            <p className="mt-1 break-words font-mono">{data.detail}</p>
          </details>
        )}
        {/* The retry sits where the Owner reads why it stopped, on every screen width. */}
        {retry && <div className="-ml-7"><StepRetry goalId={goalId} planTaskId={data.planTaskId} options={retry} /></div>}
      </div>
    </div>
  );
}

function AssistantMessage() {
  return (
    <MessagePrimitive.Root className="mb-10" data-testid="thread-assistant-message">
      <MessagePrimitive.Parts
        components={{
          Text: Prose,
          tools: { Fallback: ToolRow },
          ToolGroup,
          data: { by_name: { attempt: AttemptHeaderPart, note: NotePart, files: FilesPart, stop: StopPart } },
        }}
      />
    </MessagePrimitive.Root>
  );
}

const LANDING_PHASE_LABELS = new Map([
  ["PENDING", "等待处理合并流程"],
  ["WAITING", "等待合并条件满足"],
  ["RECONCILING", "正在核对 GitHub 操作结果"],
  ["BLOCKED", "合并流程已暂停"],
  ["COMPLETE", "已合并，并在主分支核实"],
  ["SUPERSEDED", "此记录已结束"],
]);

const LANDING_REASON_LABELS = new Map([
  ["landing_denied_by_window", "当前窗口未授权合并。需要 Owner 确认包含合并权限的窗口。"],
  ["fresh_current_head_checks_required", "等待当前提交的 CI 检查通过。"],
  ["latest_review_verdict_rejects_head", "当前提交的独立审查未通过。"],
  ["main_checks_failed", "主分支的 CI 未通过，已暂停所有合并；已自动重跑一次，变绿后继续。"],
  ["main_merge_not_confirmed", "等待在主分支确认合并。"],
  ["goal_source_issue_closed", "关联 Issue 已关闭。"],
  ["pull_request_closed", "PR 已关闭。"],
]);

function LandingStatus({ landing }: { landing: NonNullable<PlatformGoalTimeline["landing"]> }) {
  const label = LANDING_PHASE_LABELS.get(landing.phase) ?? "等待确认合并状态";
  const reason = LANDING_REASON_LABELS.get(landing.parking_reason);
  return (
    <section aria-label="合并状态" className="mb-4 rounded-md border border-ra-border px-3 py-2 text-sm">
      <p className="font-medium text-ra-text">PR #{landing.pr_number} · {label}</p>
      {reason && <p className="mt-1 text-ra-text-secondary">{reason}</p>}
    </section>
  );
}

export function GoalThread({ goal, timeline }: {
  goal: PlatformGoal;
  timeline?: PlatformGoalTimeline;
}) {
  const thread = useMemo(() => goalThread(goal, timeline), [goal, timeline]);
  const roles = useMemo(() => {
    const map = new Map((timeline?.plan ?? []).map((item) => [item.plan_task_id, item.role]));
    for (const task of goal.tasks) if (!map.has(task.id) && task.agent_role) map.set(task.id, task.agent_role);
    return map;
  }, [goal.tasks, timeline?.plan]);
  const runtime = useExternalStoreRuntime<ThreadMessageLike>({
    messages: thread.messages,
    convertMessage: (message) => message,
    isRunning: thread.running,
    // A running agent cannot receive follow-up messages; new work starts a new goal.
    onNew: async () => undefined,
  });
  return (
    <ThreadContext.Provider value={{ goalId: goal.id, retry: timeline?.retry }}>
    <AssistantRuntimeProvider runtime={runtime}>
      <div className="flex min-h-0 flex-1" data-testid="goal-thread">
        <ThreadPrimitive.Root className="flex min-h-0 min-w-0 flex-1 flex-col">
          <GoalDeliverySummary goalId={goal.id} steps={thread.steps} roles={roles} />
          <ThreadPrimitive.Viewport className="relative min-h-0 flex-1 overflow-y-auto custom-scrollbar">
            <div className="mx-auto w-full max-w-[760px] px-4 pb-8 pt-6 sm:px-6 lg:max-w-[832px] lg:px-7">
              {timeline?.landing && <LandingStatus landing={timeline.landing} />}
              <GoalStepStrip steps={thread.steps} roles={roles} />
              <ThreadPrimitive.Messages
                components={{ UserMessage, AssistantMessage, SystemMessage }}
              />
            </div>
            <ThreadPrimitive.ScrollToBottom
              className="absolute bottom-3 left-1/2 inline-flex h-8 w-8 -translate-x-1/2 items-center justify-center rounded-full border border-ra-border bg-ra-base text-ra-text-secondary shadow-sm hover:text-ra-text disabled:invisible">
              <ArrowDown className="h-4 w-4" aria-hidden="true" />
              <span className="sr-only">回到最新</span>
            </ThreadPrimitive.ScrollToBottom>
          </ThreadPrimitive.Viewport>
        </ThreadPrimitive.Root>
      </div>
    </AssistantRuntimeProvider>
    </ThreadContext.Provider>
  );
}
