/**
 * The goal page as an agent conversation (Claude / Codex conventions), built on
 * assistant-ui primitives over Nerelan's own goal timeline:
 * - a centred column: the Owner's request, then each agent attempt as an
 *   assistant turn with its words as prose and its tool calls folded into one
 *   row ("运行 3 条命令、读取 2 个文件") that expands;
 * - a read-only execution thread; new requests start from the New Goal action;
 * - a side panel (Codex) with the steps, what changed and the checks.
 */
import { createContext, useContext, useEffect, useMemo, useRef, useState, type PropsWithChildren, type ReactNode } from "react";
import {
  AssistantRuntimeProvider,
  MessagePrimitive,
  ThreadPrimitive,
  useAuiState,
  useThreadViewport,
  useExternalStoreRuntime,
  type DataMessagePartProps,
  type TextMessagePartProps,
  type ThreadMessageLike,
  type ToolCallMessagePartProps,
} from "@assistant-ui/react";
import { MarkdownTextPrimitive } from "@assistant-ui/react-markdown";
import { ArrowDown, Check, ChevronRight, CircleAlert, FileText, FolderSearch, LoaderCircle, PencilLine, Search, SquareTerminal, TestTube2 } from "lucide-react";
import { Link } from "react-router";
import type { PlatformGoal, PlatformGoalTimeline, PlatformRetryOptions, PlatformTimelineStep } from "@/lib/platform-client";
import { runtimeMessage } from "@/lib/runtime-labels";
import { goalThread, type AttemptFiles, type AttemptHeader, type AttemptStop, type ToolArgs } from "@/lib/goal-thread";
import { saveChecks, stepTitle } from "@/lib/goal-view";
import { formatRelativeTime } from "@/lib/format";
import { functionalStatusLabel, normalizeFunctionalValidation } from "@/lib/functional-validation";
import { publicationText, statusFor } from "@/components/goal-progress";
import { StepRetry } from "@/components/step-retry";
import { GoalExecutionTrack } from "@/components/goal-execution-track";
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
    <MessagePrimitive.Root className="mb-8 flex justify-end" data-testid="thread-user-message">
      <div className="max-w-[86%] rounded-xl border border-ra-border bg-ra-light px-5 py-3.5">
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
  p: ({ node: _node, ...props }: { node?: unknown }) => <p className="my-2 text-base leading-[1.75] text-ra-text" {...props} />,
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
  const { compactResult } = useContext(ThreadContext);
  if (compactResult) return null;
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
  const { compactResult, singleActive, showTrace } = useContext(ThreadContext);
  if (singleActive && (showTrace || data.state === "queued")) return null;
  if (compactResult && data.state === "done" && data.attempts === 1) return (
    <div className="mb-2 text-sm font-medium text-ra-text" data-testid="thread-attempt-header">
      {data.agent || data.step}
    </div>
  );
  return (
    <div className="mb-3 flex flex-wrap items-baseline gap-x-2 gap-y-1 border-b border-ra-border pb-2 text-[13px] text-ra-text-tertiary" data-testid="thread-attempt-header">
      {!singleActive && <span className="text-[16px] font-medium text-ra-text">{data.step}</span>}
      {data.attempts > 1 && <span>第 {data.attempt} 次</span>}
      {data.agent && <span>{!singleActive && "· "}{data.agent}</span>}
      {data.startedAt && data.state !== "queued" && <span>· {formatRelativeTime(data.startedAt)}</span>}
      <span className={cn("ml-auto inline-flex items-center gap-1", tone)}>
        {data.state === "running" && <LoaderCircle className="h-3 w-3" aria-hidden="true" />}
        {data.state === "running" && data.live ? (data.live === "ACTIVE" ? "上次记录有活动" : livenessLabel(data.live)) : label}
      </span>
    </div>
  );
}

function NotePart(props: DataMessagePartProps) {
  const data = props.data as { text: string; taskId?: string; fold?: string; traceOnly?: boolean };
  const { showTrace } = useContext(ThreadContext);
  if (!showTrace && (data.traceOnly || data.fold)) return null;
  if (data.fold && data.taskId) return (
    <details className="my-1.5 text-[13px] text-ra-text-secondary">
      <summary className="w-fit cursor-pointer rounded py-1 hover:text-ra-text focus-visible:outline-2">
        {data.fold} · 记录已截断
      </summary>
      <pre className="mt-1 max-h-44 overflow-auto whitespace-pre-wrap break-all rounded-lg bg-ra-light p-3 text-xs">{data.text}</pre>
      <Link className="text-ra-accent hover:underline" to={"/runs?task=" + encodeURIComponent(data.taskId)}>查看本次运行详情</Link>
    </details>
  );
  return (
    <p className="my-1 text-xs text-ra-text-tertiary">
      {data.text}
      {data.taskId && <Link to={`/runs?task=${encodeURIComponent(data.taskId)}`} className="ml-1 text-ra-accent hover:underline">查看本次运行详情</Link>}
    </p>
  );
}

function AnswerTable(props: DataMessagePartProps) {
  const { rows, source } = props.data as { rows: string[][]; source: string };
  return (
    <div className="my-3 min-w-0">
      <div className="overflow-x-auto rounded-xl border border-ra-border">
        <table className="w-full text-left text-sm leading-6" aria-label="助手答复中的表格">
          <thead className="bg-ra-light text-ra-text">
            <tr>{rows[0].map((cell, col) =>
              <th scope="col" key={col} className="min-w-28 px-3 py-2 font-medium">{cell}</th>)}</tr>
          </thead>
          <tbody className="divide-y divide-ra-border bg-ra-input">
            {rows.slice(1).map((row, index) => <tr key={index}>
              {row.map((cell, col) => <td key={col} className="px-3 py-2.5 align-top [overflow-wrap:anywhere]">{cell}</td>)}
            </tr>)}
          </tbody>
        </table>
      </div>
      <details className="mt-1 text-xs text-ra-text-tertiary">
        <summary className="w-fit cursor-pointer py-1 hover:text-ra-text">查看表格原文</summary>
        <pre className="max-h-48 overflow-auto p-2">{source}</pre>
      </details>
    </div>
  );
}

function FilesPart(props: DataMessagePartProps) {
  const data = props.data as AttemptFiles;
  const add = data.files.reduce((sum, file) => sum + file.additions, 0);
  const del = data.files.reduce((sum, file) => sum + file.deletions, 0);
  return (
    <details className="group my-2" data-testid="thread-files">
      <summary className="flex w-fit cursor-pointer list-none items-center gap-2 rounded py-1 text-[13px] text-ra-text-secondary hover:text-ra-text focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent [&::-webkit-details-marker]:hidden">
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
const ThreadContext = createContext<{
  goalId: string;
  showTrace?: boolean;
  singleActive?: boolean;
  compactResult?: boolean;
  retry?: PlatformRetryOptions;
  recovery?: ReactNode;
  hideStopCard?: boolean;
}>({ goalId: "" });

function StopPart(props: DataMessagePartProps) {
  const data = props.data as AttemptStop;
  const { goalId, retry, recovery, hideStopCard } = useContext(ThreadContext);
  if (data.superseded) {
    return <p className="my-2 text-xs text-ra-text-tertiary" data-testid="thread-stop">这次因“{data.label}”停下，之后已重试。</p>;
  }
  if (hideStopCard && !recovery) {
    // The top SettlementCard already surfaces the primary stop error.
    // Keep only technical details and inline retry controls here to avoid duplicate red boxes.
    if (!data.detail && !retry) return null;
    return (
      <div className="my-2 text-xs text-ra-text-tertiary" data-testid="thread-stop-details">
        {data.detail && (
          <details className="mt-1">
            <summary className="w-fit cursor-pointer hover:text-ra-text-secondary">技术细节</summary>
            <p className="mt-1 break-words font-mono">{data.detail}</p>
          </details>
        )}
        {retry && <StepRetry goalId={goalId} planTaskId={data.planTaskId} options={retry} />}
      </div>
    );
  }
  return (
    <div role="alert" className="my-2 flex items-start gap-2 rounded-xl bg-ra-status-error/5 px-3 py-2.5" data-testid="thread-stop">
      <CircleAlert className="mt-0.5 h-4 w-4 shrink-0 text-ra-status-error" aria-hidden="true" />
      <div className="min-w-0 text-sm">
        {recovery ?? <>
          <p className="font-medium text-ra-text">停下了：{data.label}</p>
          {data.checks && <p className="mt-0.5 text-ra-text">{data.checks}</p>}
          {data.nextStep && <p className="mt-0.5 text-ra-text-secondary">{data.nextStep}</p>}
        </>}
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
  // Native anchoring preserves a reader's position, but would fight bottom follow.
  const atBottom = useThreadViewport((state) => state.isAtBottom);
  const { singleActive, showTrace } = useContext(ThreadContext);
  const headerOnly = useAuiState(({ message }) => message.parts.length === 1 && message.parts[0].type === "data"
    && message.parts[0].name === "attempt" && (showTrace || (message.parts[0].data as AttemptHeader).state === "queued"));
  if (singleActive && headerOnly) return null;
  return (
    <MessagePrimitive.Root style={{ overflowAnchor: atBottom ? "none" : "auto" }} className="mb-8" data-testid="thread-assistant-message">
      <MessagePrimitive.Parts
        components={{
          Text: Prose,
          tools: { Fallback: ToolRow },
          ToolGroup,
          data: { by_name: { attempt: AttemptHeaderPart, note: NotePart, table: AnswerTable, files: FilesPart, stop: StopPart } },
        }}
      />
    </MessagePrimitive.Root>
  );
}

function stepState(step: PlatformTimelineStep) {
  const current = step.attempts[step.attempts.length - 1];
  const status = current?.status ?? step.status;
  return status === "QUOTA_WAIT" ? "waiting" : statusFor(status);
}

/** Codex-style side panel: the plan's steps, what changed, the checks, the PR. */
function GoalPanel({ goal, steps, roles }: { goal: PlatformGoal; steps: PlatformTimelineStep[]; roles: Map<string, string> }) {
  // Each step's newest attempt that changed files; its task page shows the diff.
  const files = new Map<string, { additions: number; deletions: number; taskId: string }>();
  for (const step of steps) {
    const latest = [...step.attempts].reverse().find((attempt) => (attempt.changed_files ?? []).length > 0);
    for (const file of latest?.changed_files ?? []) {
      files.set(file.path, { additions: file.additions ?? 0, deletions: file.deletions ?? 0, taskId: latest!.task_id });
    }
  }
  return (
    <aside aria-label="目标概况" data-testid="goal-panel" className="border-t border-ra-border bg-ra-workspace px-4 py-4 text-sm">
      <h2 className="mb-4 text-sm font-semibold text-ra-text">步骤</h2>
      <ol className="space-y-3">
        {steps.map((step) => {
          const state = stepState(step);
          const current = step.attempts[step.attempts.length - 1];
          const proof = normalizeFunctionalValidation(step.functional_validation, current?.executor_kind);
          const Icon = state === "running" ? LoaderCircle : state === "review-ready" || state === "fixture-review-ready" ? Check : state === "blocked" || state === "interrupted" ? CircleAlert : null;
          return (
            <li key={step.plan_task_id} data-testid={`goal-panel-step-${step.plan_task_id}`}>
              <div className="flex items-center gap-2">
                <span className={cn("inline-flex h-4 w-4 items-center justify-center",
                  state === "running" ? "text-ra-accent" : state === "blocked" || state === "interrupted" ? "text-ra-status-error" : state === "queued" || state === "waiting" ? "text-ra-text-tertiary" : "text-ra-status-running")}>
                  {Icon ? <Icon className={"h-3.5 w-3.5"} aria-hidden="true" /> : <span className="h-2 w-2 rounded-full border border-current" />}
                </span>
                <span className="min-w-0 flex-1 truncate font-medium text-ra-text">{stepTitle(step.title, roles.get(step.plan_task_id) ?? step.plan_task_id)}</span>
                {step.attempts.length > 1 && <span className="text-xs text-ra-text-tertiary">{step.attempts.length} 次</span>}
              </div>
              {(() => {
                // Only what carries information: a check result, a publication or a reason it won't publish.
                const facts = [
                  state === "waiting" ? runtimeMessage("QUOTA_WAIT").label : "",
                  // A finished step without proof must say so; an unfinished one has nothing to report yet.
                  step.local_save ? saveChecks(step.local_save)
                    : proof.status === "VERIFIED" || proof.status === "FAILED" || proof.status === "FIXTURE_VERIFIED"
                    || state === "review-ready" || state === "fixture-review-ready" ? functionalStatusLabel(proof.status) : "",
                  step.publication || step.publication_blocked ? publicationText(step.publication, step.publication_blocked) : "",
                ].filter(Boolean);
                return facts.length ? <p className="ml-6 mt-0.5 text-xs text-ra-text-tertiary">{facts.join(" · ")}</p> : null;
              })()}
              {step.publication?.pr_url && (
                <a href={step.publication.pr_url} target="_blank" rel="noreferrer" className="ml-6 text-xs text-ra-accent hover:underline">
                  打开 PR #{step.publication.pr_number}
                </a>
              )}
              {current && (
                <Link to={`/runs?task=${encodeURIComponent(current.task_id)}`} className="ml-6 block text-xs text-ra-text-tertiary hover:text-ra-text hover:underline">
                  查看这一步的运行
                </Link>
              )}
            </li>
          );
        })}
      </ol>
      {files.size > 0 && (
        <>
          <h2 className="mb-2 mt-6 text-xs font-medium text-ra-text-tertiary">改动（{files.size} 个文件）</h2>
          <ul className="space-y-1" data-testid="goal-panel-files">
            {[...files.entries()].map(([path, file]) => (
              <li key={path}>
                <Link to={`/tasks/${encodeURIComponent(file.taskId)}`} title={`${path}（查看改动）`}
                  className="flex items-center gap-2 rounded font-mono text-xs hover:bg-ra-light/60 focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent">
                  <span className="min-w-0 flex-1 truncate text-ra-text-secondary">{path.split("/").pop()}</span>
                  <span className="text-ra-status-running">+{file.additions}</span>
                  <span className="text-ra-status-error">−{file.deletions}</span>
                </Link>
              </li>
            ))}
          </ul>
        </>
      )}
      <Link to={`/runs?goal=${encodeURIComponent(goal.id)}`}
        className="mt-6 inline-block text-xs text-ra-text-tertiary underline-offset-2 hover:text-ra-text hover:underline">
        查看运行记录
      </Link>
    </aside>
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

export function GoalThread({ goal, timeline, savedResult, hideStopCard, observationFresh = false, observedAt, children }: PropsWithChildren<{
  goal: PlatformGoal;
  timeline?: PlatformGoalTimeline;
  savedResult?: ReactNode;
  hideStopCard?: boolean;
  observationFresh?: boolean;
  observedAt?: number;
}>) {
  const thread = useMemo(() => goalThread(goal, timeline), [goal, timeline]);
  const [collapsed, setStageCollapsed] = useState<boolean>();
  const stageCollapsed = collapsed ?? (goal.status !== "RUNNING" && goal.status !== "BLOCKED");
  // Only the first attempt of a single active step can have its entire
  // identity in the pinned row. Earlier attempts still need their own labels.
  const step = thread.steps[0];
  const current = step?.attempts[0];
  const singleActive = goal.status === "RUNNING" && goal.orchestration_mode === "single"
    && !goal.assistant_recovery && goal.tasks.length === 1 && thread.steps.length === 1
    && step.plan_task_id === goal.tasks[0].id && step.attempts.length === 1
    && current.index === 1 && !current.retry_reason && !goal.task_links?.[0]?.attempts?.length
    && (current.status === "QUEUED" || statusFor(current.status) === "running");
  const trackToggleRef = useRef<HTMLButtonElement>(null);
  const focusTrackToggle = useRef(false);
  const toggleTrack = (collapsed: boolean) => { focusTrackToggle.current = true; setStageCollapsed(collapsed); };
  useEffect(() => {
    if (focusTrackToggle.current) { trackToggleRef.current?.focus(); focusTrackToggle.current = false; }
  }, [stageCollapsed]);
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
    <ThreadContext.Provider value={{ goalId: goal.id, showTrace: !stageCollapsed,
      singleActive,
      compactResult: Boolean(savedResult && stageCollapsed && thread.steps.length === 1 && thread.steps[0].attempts.length === 1),
      retry: goal.assistant_recovery ? undefined : timeline?.retry, recovery: children, hideStopCard }}>
    <AssistantRuntimeProvider runtime={runtime}>
      <div className="flex min-h-0 min-w-0 flex-1 flex-col" data-testid="goal-thread">
        {/* Live plan is outside the auto-scrolling transcript: new text must
            never scroll the real execution state out of view. */}
        <div className={cn("mx-auto max-h-[min(45vh,520px)] w-full shrink-0 overflow-y-auto px-4 sm:px-6 custom-scrollbar",
          stageCollapsed || singleActive ? "max-w-[808px]" : "max-w-[980px]")}
          data-testid="goal-execution-stage">
          <div className="mx-auto flex max-w-[760px] flex-wrap items-start gap-3 pt-3">
            {savedResult}
            {stageCollapsed && <button type="button" aria-expanded={false} aria-controls="goal-track-content" ref={trackToggleRef} onClick={()=>toggleTrack(false)}
              aria-label="展开执行轨迹"
              className="flex min-h-9 items-center gap-1 rounded text-[13px] text-ra-text-secondary hover:text-ra-text focus-visible:ring-2 focus-visible:ring-ra-accent">
              <ChevronRight className="size-4" aria-hidden="true"/> 执行轨迹
            </button>}
          </div>
          <div id="goal-track-content" hidden={stageCollapsed}>
            {!stageCollapsed && <GoalExecutionTrack steps={thread.steps} plan={goal.tasks} roles={roles} hasTimeline={Boolean(timeline)}
              compact={singleActive}
              onCollapse={()=>toggleTrack(true)} collapseRef={trackToggleRef}
              observationFresh={observationFresh} observedAt={observedAt} motionScope={goal.id} recoveringTaskId={goal.assistant_recovery?.task_id} />}
          </div>
        </div>
        <ThreadPrimitive.Root className="flex min-h-0 min-w-0 flex-1 flex-col">
          <ThreadPrimitive.Viewport className="relative min-h-0 flex-1 overflow-y-auto custom-scrollbar">
            <div className="mx-auto w-full max-w-[808px] px-4 pb-8 pt-2 sm:px-6">
              {timeline?.landing && <LandingStatus landing={timeline.landing} />}
              <details className="mb-4" data-testid="goal-panel-disclosure">
                <summary className="w-fit cursor-pointer py-1 text-[13px] text-ra-text-secondary hover:text-ra-text focus-visible:ring-2 focus-visible:ring-ra-accent">步骤与改动详情</summary>
                <GoalPanel goal={goal} steps={thread.steps} roles={roles} />
              </details>
              <div className="mx-auto max-w-[760px]">
                <ThreadPrimitive.Messages
                  components={{ UserMessage, AssistantMessage, SystemMessage }}
                />
              </div>
            </div>
            {/* Keep the action in assistant-ui's viewport context, anchored
                to what the reader can see rather than the transcript. */}
            <div className="pointer-events-none sticky bottom-3 z-10 h-0">
              <ThreadPrimitive.ScrollToBottom
                className="pointer-events-auto absolute bottom-0 left-1/2 inline-flex h-11 w-11 -translate-x-1/2 items-center justify-center rounded-full border border-ra-border bg-ra-base text-ra-text-secondary shadow-sm hover:text-ra-text focus-visible:outline focus-visible:outline-2 focus-visible:outline-ra-accent disabled:invisible">
                <ArrowDown className="h-4 w-4" aria-hidden="true" />
                <span className="sr-only">回到最新</span>
              </ThreadPrimitive.ScrollToBottom>
            </div>
          </ThreadPrimitive.Viewport>
        </ThreadPrimitive.Root>
      </div>
    </AssistantRuntimeProvider>
    </ThreadContext.Provider>
  );
}
