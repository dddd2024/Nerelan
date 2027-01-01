import { normalizeFunctionalValidation } from "@/lib/functional-validation";
import { FunctionalValidationView } from "@/components/functional-validation";
import { useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { Link, useLocation } from "react-router";
import {
  Activity,
  BarChart2,
  ChevronRight,
  ExternalLink,
  FileText,
  GitBranch,
  GitPullRequest,
  ShieldCheck,
} from "lucide-react";
import { ActivityStream } from "@/components/activity-stream";
import { Badge } from "@/components/badge";
import { projectName } from "@/components/project-links";
import { StopLocalTask } from "@/components/stop-local-task";
import { ChangesPanel, type ChangesView } from "@/components/changes-panel";
import { CustomPolicyEditor } from "@/components/custom-policy-editor";
import { ErrorState } from "@/components/error-state";
import { EvidencePanel } from "@/components/evidence-panel";
import { LoadingState } from "@/components/loading-state";
import { SettlementCard } from "@/components/settlement-card";
import { isReadOnlyAnalysisRequest } from "@/lib/read-only-intent";
import { LocalDeliveryPanel, localDeliveryEligible } from "@/components/local-delivery-panel";
import { useRegisteredProjects } from "@/hooks/use-projects";
import { lastTrialFailure, savedLocalDelivery } from "@/lib/project-client";
import { PermissionsPanel } from "@/components/permissions-panel";
import { useBreakpoint } from "@/hooks/use-breakpoint";
import { usePlatformStatus } from "@/hooks/use-platform";
import { usePublishTask } from "@/hooks/use-task";
import { taskDiskHoldLine } from "@/lib/disk-status";
import { cn } from "@/lib/cn";
import { displayObjective, displayTitle } from "@/lib/display-title";
import { waitingForDispatch, taskActionCopy, taskBlockerCopy, taskReviewNotice } from "@/lib/task-status-copy";
import { runtimeTitle } from "@/lib/runtime-labels";
import { taskProjectHref, taskProjectName } from "@/lib/task-project";
import {
  authorityStatusLabel,
  testStatusLabel,
  validationStatusLabel,
} from "@/lib/task-labels";
import {
  permissionModeLabel,
  riskTierStyle,
  runStateStyle,
} from "@/lib/format";
import { profileToPolicy } from "@/lib/profile-mapper";
import type { PolicyContract, Task } from "@/types";

type WorkspacePane = "changes" | "evidence" | "authority";
type MobilePane = "activity" | WorkspacePane;

const RIGHT_TABS: {
  id: WorkspacePane;
  label: string;
  icon: React.ComponentType<React.SVGProps<SVGSVGElement>>;
}[] = [
  { id: "changes", label: "变更文件", icon: GitBranch },
  { id: "evidence", label: "证据", icon: BarChart2 },
  { id: "authority", label: "授权", icon: ShieldCheck },
];

function rawStop(task: Task) {
  return task.backendStatus === "INTERRUPTED" || task.backendStatus === "CANCELLED"
    ? task.backendStatus : undefined;
}

function githubPrFilesUrl(pr: Task["draftPr"], repository?: string): string | undefined {
  if (!pr || !repository) return undefined;
  try {
    const url = new URL(pr.url);
    const match = /^\/([a-z0-9_.-]+\/[a-z0-9_.-]+)\/pull\/(\d+)\/?$/i.exec(url.pathname);
    if (url.origin !== "https://github.com" || url.username || url.password ||
        !match || match[1]?.toLowerCase() !== repository.toLowerCase() || match[2] !== String(pr.number)) {
      return undefined;
    }
    return "https://github.com" + url.pathname.replace(/\/$/, "") + "/files";
  } catch {
    return undefined;
  }
}

function renderWorkspacePane(
  pane: MobilePane,
  task: Task,
  policy: ReturnType<typeof profileToPolicy>,
  desktop?: { view: ChangesView; onViewChange: (view: ChangesView) => void },
) {
  switch (pane) {
    case "activity":
      return <ActivityStream events={task.activity} />;
    case "changes":
      return <ChangesPanel key={task.id} changes={task.changes} taskId={task.id}
        {...desktop} filesUrl={desktop && !rawStop(task) ? githubPrFilesUrl(task.draftPr, task.repository) : undefined}
        draftCapture={rawStop(task) ? "unknown" : task.draftCapture}
        previewUnavailable={Boolean(rawStop(task))}
        version={savedLocalDelivery(task)?.commitSha ?? task.updatedAt} />;
    case "evidence":
      return <EvidencePanel evidence={task.evidence} revealFirstFailure={Boolean(desktop)} />;
    case "authority":
      return <PermissionsPanel policy={policy} />;
  }
}

/** Centered, output-first workspace adapted from #2077's tabbed work thread.
 * Mount only the selected panel: file previews remain on demand.
 */
function DesktopWorkThread({ task, policy, summary, initialPane }: {
  task: Task;
  initialPane: MobilePane;
  policy: ReturnType<typeof profileToPolicy>;
  summary: ReactNode;
}) {
  const panes: { id: MobilePane; label: string; icon: React.ComponentType<React.SVGProps<SVGSVGElement>> }[] = [
    { id: "activity", label: "执行记录", icon: Activity },
    ...RIGHT_TABS,
  ];
  // Remember file choices per task while still unmounting previews on tab changes.
  const [view, onViewChange] = useState<ChangesView>({ filter: "", open: {} });
  const [active, setActive] = useState<MobilePane>(initialPane);
  const tabsRef = useRef<HTMLDivElement>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const offsets = useRef<Partial<Record<MobilePane, number>>>({});
  useLayoutEffect(() => {
    if (scrollRef.current) scrollRef.current.scrollTop = offsets.current[active] ?? 0;
  }, [active]);
  const select = (id: MobilePane, focus = false) => {
    if (id !== active && scrollRef.current) offsets.current[active] = scrollRef.current.scrollTop;
    setActive(id);
    if (focus) tabsRef.current?.querySelector<HTMLButtonElement>(`#desktop-tab-${id}`)?.focus();
  };
  return (
    <div className="flex min-h-0 flex-1 flex-col" data-testid="desktop-work-thread">
      <div ref={tabsRef} role="tablist" aria-label="任务工作区"
        className="mx-auto flex w-full max-w-[960px] shrink-0 items-center gap-5 border-b border-ra-border px-6">
        {panes.map(({ id, label, icon: Icon }, index) => (
          <button key={id} type="button" role="tab" id={`desktop-tab-${id}`}
            aria-controls={`desktop-panel-${id}`} aria-selected={active === id}
            tabIndex={active === id ? 0 : -1}
            data-testid={id === "activity" ? "desktop-pane-activity" : `right-tab-${id}`}
            onClick={() => select(id)}
            onKeyDown={(event) => {
              const count = panes.length;
              const target = event.key === "Home" ? 0 : event.key === "End" ? count - 1
                : event.key === "ArrowLeft" ? (index + count - 1) % count
                  : event.key === "ArrowRight" ? (index + 1) % count : -1;
              if (target >= 0) { event.preventDefault(); select(panes[target].id, true); }
            }}
            className={cn("inline-flex min-h-11 items-center gap-2 border-b-2 px-1 text-sm font-medium focus-visible:ring-2 focus-visible:ring-ra-accent",
              active === id ? "border-ra-accent text-ra-text" : "border-transparent text-ra-text-secondary hover:text-ra-text")}>
            <Icon className="h-4 w-4" aria-hidden="true" />{label}
          </button>
        ))}
      </div>
      <div ref={scrollRef} className="min-h-0 flex-1 overflow-y-auto custom-scrollbar"
        data-testid="work-thread-scroll">
        <div className="mx-auto w-full max-w-[960px] px-6 pb-10 pt-5">
          {panes.map(({ id }) => <section key={id} role="tabpanel"
            id={`desktop-panel-${id}`} aria-labelledby={`desktop-tab-${id}`}
            hidden={id !== active}
            data-testid={id === active ? "right-panel-content" : undefined}
            data-active-pane={id === active ? id : undefined}>
            {/* Keep the existing stop confirmation/mutation observer mounted when
                inspecting another tab; only previews and other panes are on demand. */}
            {id === "activity" ? summary : null}
            {id === active ? renderWorkspacePane(id, task, policy, { view, onViewChange }) : null}
          </section>)}
        </div>
      </div>
    </div>
  );
}

export function TaskDetail({ task, isLoading, isError, error }: TaskDetailProps) {
  const { state: entry } = useLocation();
  const initialPane = task && entry?.changesFor === task.id ? "changes" : "activity";
  const [selectedPane, setMobilePane] = useState<MobilePane>();
  const mobilePane = selectedPane ?? initialPane;
  const [customEditorOpen, setCustomEditorOpen] = useState(false);
  const [editorPolicy, setEditorPolicy] = useState<PolicyContract | null>(null);

  const breakpoint = useBreakpoint();
  const isDesktop = breakpoint === "desktop";
  const platformStatus = usePlatformStatus();
  const { data: projects, canChooseLocal } = useRegisteredProjects();
  const publication = usePublishTask(task?.id ?? "");

  const displayTask = task ?? null;

  if (isLoading) {
    return (
      <main data-testid="task-detail">
        <LoadingState label="加载任务中…" />
      </main>
    );
  }

  if (isError || !displayTask) {
    return (
      <main data-testid="task-detail">
        <ErrorState title={error instanceof Error && !error.message.startsWith("未找到") ? "读取任务失败" : "未找到任务"} error={error} />
        <div className="px-4">
          <Link
            to="/tasks"
            className="inline-flex min-h-6 items-center text-sm text-ra-text-tertiary hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
          >
            ← 返回任务列表
          </Link>
        </div>
      </main>
    );
  }

  const stop = rawStop(displayTask);
  const queued = waitingForDispatch(displayTask);
  const diskWait = queued
    && platformStatus.isSuccess && !platformStatus.isPaused
    ? taskDiskHoldLine(platformStatus.data.coordinator?.disk, [displayTask.id]) : "";
  const displayState = stop ?? (queued ? "QUEUED" : displayTask.state);
  const state = runStateStyle(displayState);
  const nextAction = stop && displayTask.nextAction === "Waiting for executor dispatch" ? "" : displayTask.nextAction;
  const risk = riskTierStyle(displayTask.riskTier);
  const policy = profileToPolicy(displayTask.permissionProfile);
  const autonomy = platformStatus.data?.autonomy;
  const windows = autonomy?.active_windows ?? (autonomy?.active_window ? [autonomy.active_window] : []);
  const changedPaths = Array.from(
    new Set(displayTask.changes.map((change) => change.path).filter(Boolean)),
  );
  const saved = savedLocalDelivery(displayTask);
  const eligible = localDeliveryEligible(displayTask, projects);
  const taskRepository = displayTask.repository ?? "";
  const localProject = projects?.find((project) => project.mode === "local" && project.repository === taskRepository);
  const offlineApp = localProject?.offlineApp;
  const trialRows = offlineApp ? saved?.validations.flatMap(v => v.trials ?? []) ?? lastTrialFailure(displayTask) : [];
  const trialSummary = trialRows.length ? trialRows.some(row => row.state === "failed") ? "试用发现问题"
    : trialRows[0].state === "untested" ? "未能试用" : "已试用，详见上方结果" : null;
  const publicationUsesHttp =
    import.meta.env.MODE !== "mock" &&
    !(import.meta.env.MODE === "test" && !import.meta.env.VITE_TASK_CLIENT_USE_HTTP);
  const eligibleWindows = windows.filter((item) => item.status === "ACTIVE"
    && item.capabilities.includes("open_draft_pr") && item.repositories.includes(taskRepository));
  const activeWindow = displayTask.windowId
    ? eligibleWindows.find((item) => item.id === displayTask.windowId)
    : !displayTask.goalId && eligibleWindows.length === 1 ? eligibleWindows[0] : undefined;
  const canPublish =
    publicationUsesHttp &&
    displayTask.state === "READY_FOR_HUMAN" &&
    changedPaths.length > 0 &&
    !displayTask.draftPr &&
    activeWindow && !platformStatus.isError && !localProject;

  const awaitingReview = !stop && ["READY_FOR_HUMAN", "READY_FOR_REVIEW"].includes(displayTask.state);
  const savedVersion = awaitingReview && saved && !displayTask.draftPr && saved.goalId === displayTask.goalId
    && displayTask.savedCommit === saved.commitSha && displayTask.testStatus !== "FAIL"
    ? saved.commitSha : undefined;
  const stateDotColor = awaitingReview ? "bg-ra-status-warning" : state.dot;
  const objective = displayObjective(displayTask.title);
  const checkAssistant = displayTask.hasLocalDraft || nextAction === "Check assistant";
  const goalHref = displayTask.goalId
    ? `/?goal=${encodeURIComponent(displayTask.goalId)}` : undefined;
  const isTerminalTask = [
    "READY_FOR_HUMAN",
    "READY_FOR_REVIEW",
    "COMPLETED",
    "FAILED",
    "FAILED_TERMINAL",
    "BLOCKED",
    "BLOCKED_EXTERNAL",
    "CANCELLED",
  ].includes(displayTask.state) || displayTask.backendStatus === "CANCELLED";
  // A cancellation without a result needs no settlement. Keep any actual work or decision visible.
  const plainCancellation = displayState === "CANCELLED" && !savedVersion && !displayTask.hasLocalDraft
    && !displayTask.draftPr && !changedPaths.length && !displayTask.validationCommandId
    && !trialSummary && !checkAssistant && !nextAction && !displayTask.blocker && !displayTask.failureClassification
    && displayTask.testStatus === "PENDING"
    && (!displayTask.functionalValidation || displayTask.functionalValidation.status === "UNVERIFIED");
  const quietRisk = (plainCancellation || queued) && displayTask.riskTier === "UNKNOWN";
  const quietPolicy = plainCancellation && displayTask.permissionProfile === "ASK_FOR_APPROVAL";
  const readOnlyTask = isReadOnlyAnalysisRequest(displayTask.title);
  const taskOk = ["READY_FOR_HUMAN", "READY_FOR_REVIEW", "COMPLETED"].includes(displayTask.state);
  const taskWhatTitle = stop && !displayTask.blocker && !displayTask.failureClassification ? state.label : taskOk
    ? (changedPaths.length > 0
      ? `完成：改了 ${changedPaths.length} 个文件`
      : readOnlyTask
        ? "只读分析完成（未修改工作区文件）"
        : "已完成（无文件改动）")
    : `停下了：${taskBlockerCopy(displayTask.blocker || displayTask.failureClassification) || state.label}`;
  const head = displayTask.draftPr?.headSha ?? "";
  const recordedHead = /^[0-9a-f]{40}$/i.test(head) ? head.toLowerCase() : "";
  const proof = displayTask.functionalValidation && normalizeFunctionalValidation(displayTask.functionalValidation, displayTask.executor);
  const stale = Boolean(displayTask.draftPr && proof?.verified && (!recordedHead || proof.head?.toLowerCase() !== recordedHead));
  const prVerification = !displayTask.draftPr ? undefined
    : displayTask.testStatus === "FAIL" || proof?.status === "FAILED" ? "测试未通过"
    : stale ? "测试未与此 PR 版本核对"
    : proof?.verified ? "功能测试通过"
    : displayTask.testStatus === "RUNNING" ? "验证中" : "功能尚未验证";
  const taskVerification = trialSummary ?? prVerification
    ?? (displayTask.validationCommandId
      ? `${displayTask.validationCommandId} · ${validationStatusLabel(displayTask.validationExitCode)}`
      : testStatusLabel(displayTask.testStatus));

  /*
   * Thread opening: what was asked and where it stands, ahead of the activity
   * stream, so the header stays one compact row and the conversation pane owns
   * the reading flow.
   */
  const validation = <FunctionalValidationView evidence={proof} executor={displayTask.executor}
    localProject={eligible || Boolean(saved)}
    executionStopped={Boolean(stop) || displayTask.backendStatus === "FAILED"} />;
  const threadSummary = (
    <section
      aria-label="任务摘要"
      data-testid="task-thread-summary"
      className="mb-5 flex flex-col gap-3 border-b border-ra-border pb-4"
    >
        {isTerminalTask && !plainCancellation && !savedVersion && (
          <SettlementCard
            testId="task-settlement-card"
            tone={awaitingReview ? "warn" : taskOk ? "ok" : displayTask.backendStatus === "CANCELLED" ? "warn" : "error"}
            whatTitle={awaitingReview ? (changedPaths.length > 0 ? `已改 ${changedPaths.length} 个文件，等待审查` : readOnlyTask ? "只读分析完成，等待审查" : "本次执行结束，等待审查（无文件改动）") : taskWhatTitle}
            whatDetail={taskOk ? (readOnlyTask && changedPaths.length === 0 ? "已输出分析结果，工作区保持干净。" : undefined) : undefined}
            verification={taskVerification}
            executor={displayTask.executor}
            model={displayTask.bindingRef || displayTask.modelProfileId}
            tokens={null}
            acceptHref={goalHref}
            acceptLabel="返回原目标"
            retryHref={displayState === "CANCELLED" ? undefined : "/"}
            retryLabel="换模型新开"
            backHref="/tasks"
            backLabel="返回列表"
          />
        )}
        {displayTask.desktopStop && <StopLocalTask key={displayTask.id} taskId={displayTask.id} state={displayTask.desktopStop} />}
        {displayTask.hasLocalDraft && !stop && <p className="text-sm text-ra-text">
          {displayTask.draftCapture === "captured_partial"
            ? "已保留本次未完成的改动。可在“变更文件”里逐行查看，或返回原需求，让助手接着修改。"
            : "已保留草稿，可返回原需求继续；当前文件清单尚待核实。"}
        </p>}
        {objective ? (
          <details className="group" data-testid="task-objective-disclosure">
            <summary
              className={cn(
                // min-h-6 holds the 24px minimum target: a bare `text-xs`
                // inline-flex summary computes to a 16px hit box, and both
                // disclosures in this panel measured 64x16.
                "inline-flex min-h-6 cursor-pointer list-none items-center gap-1 text-xs text-ra-text-tertiary",
                "hover:text-ra-text-secondary focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent",
                "[&::-webkit-details-marker]:hidden",
              )}
            >
              <ChevronRight
                className="h-3 w-3 transition-transform group-open:rotate-90"
                aria-hidden="true"
              />
              目标详情
            </summary>
            <p className="ra-measure mt-2 whitespace-pre-wrap text-sm leading-5 text-ra-text-secondary">
              {objective}
            </p>
          </details>
        ) : null}
      {!plainCancellation && (!diskWait || displayTask.blocker === "dispatch_quota_wait") && !(savedVersion && trialSummary && !displayTask.blocker && !displayTask.failureClassification) && <dl
        className="flex flex-wrap items-baseline gap-x-5 gap-y-1 text-xs"
        data-testid="task-level-one-meta"
      >
        <div className="flex items-baseline gap-1.5">
          <dt className="text-ra-text-tertiary">下一步：</dt>
          <dd title={nextAction} className="text-ra-text-secondary">
            {checkAssistant && goalHref
              ? <Link to={goalHref} className="text-ra-accent underline underline-offset-2">查看可用助手</Link>
              : trialSummary ? (saved ? "打开试用，确认未测的部分" : "查看上次试用结果") : taskActionCopy(nextAction)}
          </dd>
        </div>
        <div className="flex items-baseline gap-1.5">
          {/* The 6px dt/dd gap read as a fused "阻塞无" next to the 20px group
              gap, so each pair now carries the same `标签：值` colon the rest of
              the product uses (阶段：/ 目标：/ 活跃度：). */}
          <dt className="text-ra-text-tertiary">阻塞项：</dt>
          <dd title={displayTask.blocker || displayTask.failureClassification} className="text-ra-text-secondary">{taskBlockerCopy(displayTask.blocker || displayTask.failureClassification)}</dd>
        </div>
        <div className="flex items-baseline gap-1.5">
          <dt className="text-ra-text-tertiary">验证：</dt>
          <dd className="text-ra-text-secondary">{trialSummary ?? prVerification ?? testStatusLabel(displayTask.testStatus)}</dd>
        </div>
      </dl>}

      <details className="group text-xs" data-testid="task-diagnostics">
        <summary
          className={cn(
            // Same 24px minimum target as the objective disclosure above.
            "inline-flex min-h-6 cursor-pointer list-none items-center gap-1 text-ra-text-tertiary",
            "hover:text-ra-text-secondary focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent",
            "[&::-webkit-details-marker]:hidden",
          )}
        >
          <ChevronRight
            className="h-3 w-3 transition-transform group-open:rotate-90"
            aria-hidden="true"
          />
          诊断信息
        </summary>
        <dl className="mt-2 grid grid-cols-1 gap-x-5 gap-y-2 sm:grid-cols-2 lg:grid-cols-4">
          {plainCancellation && !displayTask.functionalValidation && <Meta label="验证" value="未验证" />}
          {quietPolicy && <Meta label="权限" value={permissionModeLabel(displayTask.permissionProfile)} />}
          {quietRisk && <Meta label="风险" value={risk.label} />}
          {savedVersion && <Meta label="本机已保存" value={savedVersion} />}
          {offlineApp && <Meta label="起始版本" value={displayTask.branch} />}
          <Meta label="执行器" value={displayTask.executor ?? "—"} />
          <Meta label="授权" value={authorityStatusLabel(displayTask.authorityStatus)} />
          <Meta
            label="校验命令"
            value={
              displayTask.validationCommandId
                ? `${displayTask.validationCommandId} · ${validationStatusLabel(displayTask.validationExitCode)}`
                : "未记录"
            }
          />
          <Meta label="执行 ID" value={displayTask.executionId ?? "—"} />
          <Meta label="任务 ID" value={displayTask.id} />
          {nextAction && nextAction !== taskActionCopy(nextAction) ? (
            <Meta label="原始下一步" value={nextAction} />
          ) : null}
          {displayTask.blocker && displayTask.blocker !== taskBlockerCopy(displayTask.blocker) ? (
            <Meta label="原始阻塞原因" value={displayTask.blocker} />
          ) : null}
        </dl>
        {plainCancellation && displayTask.functionalValidation && validation}
      </details>

      {!plainCancellation && displayTask.functionalValidation && !(offlineApp && displayTask.functionalValidation.status === "UNVERIFIED"
        && trialSummary) && !((checkAssistant || queued) && displayTask.functionalValidation.status === "UNVERIFIED")
        && (stale ? <details className="text-sm">
          <summary className="cursor-pointer">旧版本测试</summary>
          {validation}
        </details> : validation)}

    </section>
  );

  return (
    <main
      data-testid="task-detail"
      className="flex h-full flex-col gap-3 p-3 md:gap-0 md:p-0"
    >
      <header className={cn("flex flex-col gap-1.5 md:border-b md:border-ra-border md:px-6 md:py-4",
        isDesktop && "mx-auto w-full max-w-[960px] shrink-0",
        offlineApp && "max-h-[70vh] shrink-0 overflow-y-auto")} data-testid="task-detail-header">
      <nav aria-label="任务归属" className="flex items-center gap-2 text-xs text-ra-text-tertiary" data-testid="task-project-context">
        <Link to="/tasks" className="hover:text-ra-text focus-visible:ring-2 focus-visible:ring-ra-accent">任务</Link>
        <span aria-hidden="true">/</span>
        {taskProjectHref(displayTask.repository) ? (
          <Link to={taskProjectHref(displayTask.repository)!} title={displayTask.repository}
                data-testid="task-project-link" className="max-w-60 truncate hover:text-ra-text focus-visible:ring-2 focus-visible:ring-ra-accent">
            {localProject ? projectName(localProject) + " · 版本和草稿" : taskProjectName(displayTask.repository)}
          </Link>
        ) : <span data-testid="task-project-unassigned">未归属</span>}
        <span aria-hidden="true">/</span>
        {goalHref ? (
          <Link to={goalHref}
                data-testid="task-goal-link" className="max-w-44 truncate hover:text-ra-text">
            返回原需求
          </Link>
        ) : !offlineApp && <span data-testid="task-goal-unavailable">目标关联未提供</span>}
        <Link to={`/runs?task=${encodeURIComponent(displayTask.id)}`}
              className="ml-auto inline-flex min-h-6 shrink-0 items-center text-ra-accent hover:underline">
          运行记录
        </Link>
      </nav>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-3 min-w-0">
          <div className="flex items-center gap-2 min-w-0">
            <Link
              to="/tasks"
              aria-label="返回任务列表"
              className="inline-flex h-6 w-6 items-center justify-center rounded text-ra-text-tertiary hover:text-ra-text focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
            >
              ←
            </Link>
            {displayTask.issueNumber ? (
              <>
                <span className="text-xs text-ra-text-tertiary font-mono">
                  #{displayTask.issueNumber}
                </span>
                <span aria-hidden="true" className="text-ra-text-tertiary">
                  ·
                </span>
              </>
            ) : null}
            {!offlineApp && displayTask.branch !== displayTask.id && <span className="font-mono text-xs text-ra-text-tertiary truncate">
              {displayTask.branch}
            </span>}
          </div>
        </div>

        <div className="flex items-center gap-2 flex-wrap">
          {!savedVersion &&
            <Badge className={cn(awaitingReview ? "border-ra-status-warning/30 bg-ra-status-warning/10 text-ra-status-warning" : state.badge)}>
              <span role="img" aria-label={state.label} title={runtimeTitle(displayState)} className={cn("h-1.5 w-1.5 rounded-full", stateDotColor)} />
              <span title={runtimeTitle(displayState)}>{state.label}</span>
            </Badge>}
          {!quietRisk && <Badge className={cn(risk.badge)} dot={risk.dot}>
            {risk.label}
          </Badge>}
          {!quietPolicy && <Badge className="border-ra-border bg-ra-tertiary text-ra-text-secondary">
            {permissionModeLabel(displayTask.permissionProfile)}
          </Badge>}
          <button
            type="button"
            aria-label="编辑权限"
            onClick={() => {
              setEditorPolicy(profileToPolicy(displayTask.permissionProfile));
              setCustomEditorOpen(true);
            }}
            className={cn(
              // min-h-6 guarantees the 24px minimum target regardless of the
              // 14px icon vs 16px line box that made this button 22px tall.
              "inline-flex min-h-6 min-w-6 items-center justify-center rounded-md px-2 py-1 text-xs text-ra-text-tertiary",
              "hover:text-ra-text hover:bg-ra-tertiary",
              "focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent",
            )}
            title="编辑权限策略"
          >
            <FileText className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      </div>

      <div className="min-w-0">
        <h1 title={displayTitle(displayTask.title, 300)} className={cn("text-[20px] font-medium leading-7 text-ra-text", isDesktop ? "break-words" : "truncate")}>
          {displayTitle(displayTask.title)}
        </h1>
        {diskWait && <p role="status" data-testid="disk-status" className="mt-2 text-sm text-ra-status-warning">{diskWait}</p>}
        {!offlineApp && (displayTask.executor === "codex" || displayTask.executor === "claude_code") && displayTask.state === "READY_FOR_HUMAN" && (
          <p className="mt-2 text-sm text-ra-text-secondary">
            {taskReviewNotice()}
          </p>
        )}

      </div>

      {displayTask.draftPr ? (
        <div
          data-testid="task-draft-pr"
          className="flex items-center gap-2 rounded-lg border border-ra-border bg-ra-tertiary/30 px-3 py-2 text-sm"
        >
          <GitPullRequest className="h-4 w-4 text-ra-text-tertiary" aria-hidden="true" />
          <a
            href={displayTask.draftPr.url}
            target="_blank"
            rel="noreferrer"
            className="inline-flex items-center gap-1 text-ra-accent hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
          >
            PR #{displayTask.draftPr.number}
            <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
          </a>
          {recordedHead ? (
            <span className="font-mono text-xs text-ra-text-tertiary">
              记录版本 {recordedHead.slice(0, 8)}
            </span>
          ) : null}
        </div>
      ) : canPublish ? (
        <div className="flex items-center gap-2" data-testid="task-publication-action">
          <button
            type="button"
            aria-label="发布草稿 PR"
            disabled={publication.isPending}
            onClick={() => {
              if (!activeWindow) return;
              publication.mutate({
                windowId: activeWindow.id,
                title: displayTask.title,
                allowedPaths: changedPaths,
              });
            }}
            className={cn(
              "inline-flex items-center gap-2 rounded-md border border-ra-border px-3 py-1.5 text-sm font-medium text-ra-text",
              "hover:bg-ra-tertiary disabled:cursor-not-allowed disabled:opacity-50",
              "focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent",
            )}
          >
            <GitPullRequest className="h-4 w-4" aria-hidden="true" />
            {publication.isPending ? "正在发布草稿 PR…" : "发布草稿 PR"}
          </button>
        </div>
      ) : null}

      {publication.isError ? (
        <p role="alert" className="text-sm text-ra-status-error">
          {publication.error instanceof Error
            ? `发布草稿 PR 失败：${publication.error.message}`
            : "发布草稿 PR 失败"}
        </p>
      ) : null}

      <LocalDeliveryPanel key={displayTask.id} task={displayTask} projects={projects} saved={saved} eligible={eligible} canExport={canChooseLocal} />

      </header>

      {isDesktop ? (
        <DesktopWorkThread key={displayTask.id} task={displayTask} policy={policy} summary={threadSummary} initialPane={initialPane} />
      ) : (
        <div className="flex flex-col flex-1 overflow-hidden">
          <div
            role="tablist"
            aria-label="移动工作区"
            className="flex items-center gap-1 p-1 border-b border-ra-border overflow-x-auto"
          >
            <MobileTab
              id="activity"
              label="执行活动"
              selected={mobilePane === "activity"}
              onSelect={() => setMobilePane("activity")}
              testId="mobile-pane-activity"
            />
            {RIGHT_TABS.map((tab) => (
              <MobileTab
                key={tab.id}
                id={tab.id}
                label={tab.label}
                icon={tab.icon}
                selected={mobilePane === tab.id}
                onSelect={() => setMobilePane(tab.id)}
                testId={`right-tab-${tab.id}`}
              />
            ))}
          </div>

          <div
            role="tabpanel"
            id={`mobile-panel-${mobilePane}`}
            aria-labelledby={`mobile-tab-${mobilePane}`}
            className="flex-1 overflow-y-auto custom-scrollbar p-4 bg-ra-workspace"
            data-testid="right-panel-content"
            data-active-pane={mobilePane}
          >
            {mobilePane === "activity" ? threadSummary : null}
            {renderWorkspacePane(mobilePane, displayTask, policy)}
          </div>
        </div>
      )}

      {customEditorOpen ? (
        <CustomPolicyEditor
          open={customEditorOpen}
          policy={editorPolicy ?? profileToPolicy(displayTask.permissionProfile)}
          onChange={setEditorPolicy}
          onClose={() => setCustomEditorOpen(false)}
        />
      ) : null}
    </main>
  );
}

interface MobileTabProps {
  id: MobilePane;
  label: string;
  selected: boolean;
  onSelect: () => void;
  testId: string;
  icon?: React.ComponentType<React.SVGProps<SVGSVGElement>>;
}

function MobileTab({
  id,
  label,
  selected,
  onSelect,
  testId,
  icon: Icon,
}: MobileTabProps) {
  return (
    <button
      type="button"
      role="tab"
      id={`mobile-tab-${id}`}
      aria-selected={selected}
      aria-controls={`mobile-panel-${id}`}
      tabIndex={selected ? 0 : -1}
      onClick={onSelect}
      className={cn(
        "flex shrink-0 items-center gap-1.5 rounded-md px-3 py-1.5 text-sm font-medium",
        "focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent",
        selected
          ? "bg-ra-tertiary text-ra-text"
          : "text-ra-text-tertiary hover:text-ra-text hover:bg-ra-tertiary/50",
      )}
      data-testid={testId}
    >
      {Icon ? (
        <Icon className="h-4 w-4" aria-hidden="true" />
      ) : (
        <svg
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth="2"
          strokeLinecap="round"
          strokeLinejoin="round"
          className="h-4 w-4"
          aria-hidden="true"
        >
          <path d="M22 12h-4l-3 9L9 3l-3 9H2" />
        </svg>
      )}
      <span>{label}</span>
    </button>
  );
}

function Meta({ label, value }: { label: string; value: string }) {
  return (
    <div>
      <dt className="text-xs text-ra-text-tertiary">{label}</dt>
      <dd className="mt-0.5 text-sm text-ra-text-secondary">{value}</dd>
    </div>
  );
}

interface TaskDetailProps {
  task: Task | undefined;
  isLoading: boolean;
  isError: boolean;
  error?: unknown;
}
