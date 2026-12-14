import { PanelRight, X } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { Link } from "react-router";
import {
  BarChart2,
  ChevronRight,
  ExternalLink,
  ArrowLeft,
  Settings2,
  GitBranch,
  GitPullRequest,
  ShieldCheck,
} from "lucide-react";
import { TaskProgress } from "@/components/task-progress";
import { ChangesPanel } from "@/components/changes-panel";
import { CustomPolicyEditor } from "@/components/custom-policy-editor";
import { ErrorState } from "@/components/error-state";
import { EvidencePanel } from "@/components/evidence-panel";
import { LoadingState } from "@/components/loading-state";
import { LocalDeliveryPanel } from "@/components/local-delivery-panel";
import { PermissionsPanel } from "@/components/permissions-panel";
import { useBreakpoint } from "@/hooks/use-breakpoint";
import { usePlatformStatus } from "@/hooks/use-platform";
import { usePublishTask } from "@/hooks/use-task";
import { cn } from "@/lib/cn";
import { displayObjective, displayTitle } from "@/lib/display-title";
import { taskBlockerCopy, taskReviewNotice } from "@/lib/task-status-copy";
import { runtimeTitle } from "@/lib/runtime-labels";
import { taskProjectHref, taskProjectName } from "@/lib/task-project";
import {
  authorityStatusLabel,
  validationStatusLabel,
} from "@/lib/task-labels";
import {
  permissionModeLabel,
  riskTierStyle,
  runStateStyle,
} from "@/lib/format";
import { profileToPolicy } from "@/lib/profile-mapper";
import type { PolicyContract, Task } from "@/types";
import { AgentCanvasWorkbenchFrame } from "@/vendor/agent-canvas-v1.6.1/agent-canvas-workbench-frame";
import { ResizeHandle } from "@/vendor/agent-canvas-v1.6.1/resize-handle";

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

interface RightPanelProps {
  rightTab: WorkspacePane;
  setRightTab: (tab: WorkspacePane) => void;
  displayTask: Task;
  policy: ReturnType<typeof profileToPolicy>;
}

function renderWorkspacePane(
  pane: WorkspacePane,
  task: Task,
  policy: ReturnType<typeof profileToPolicy>,
) {
  switch (pane) {
    case "changes":
      return <ChangesPanel changes={task.changes} />;
    case "evidence":
      return <EvidencePanel evidence={task.evidence} />;
    case "authority":
      return <PermissionsPanel policy={policy} />;
  }
}

/** Keep the single tab stop reachable by arrows, Home and End. */
function movePane(event: React.KeyboardEvent<HTMLButtonElement>) {
  const list = event.currentTarget.closest('[role="tablist"]');
  if (!list) return;
  const items = Array.from(list.querySelectorAll<HTMLButtonElement>('button[role="tab"]'));
  const index = items.indexOf(event.currentTarget);
  if (index === -1) return;
  const next = event.key === "Home" ? 0 : event.key === "End" ? items.length - 1 :
    event.key === "ArrowRight" ? (index + 1) % items.length :
    event.key === "ArrowLeft" ? (index + items.length - 1) % items.length : -1;
  if (next === -1) return;
  event.preventDefault();
  items[next].click();
  items[next].focus();
}

/** Right-side navigation and content for the desktop two-pane workspace. */
function RightPanelTabList({
  rightTab,
  setRightTab,
}: Pick<RightPanelProps, "rightTab" | "setRightTab">) {
  return (
    <div
      role="tablist"
      aria-label="工作区分区"
      className="flex min-h-10 items-center gap-0.5 px-1.5 [container-type:inline-size]"
    >
      {RIGHT_TABS.map((tab) => {
        const TabIcon = tab.icon;
        const selected = rightTab === tab.id;
        return (
          <button
            key={tab.id}
            type="button"
            role="tab"
            id={`tab-${tab.id}`}
            aria-selected={selected}
            aria-controls={`tabpanel-${tab.id}`}
            tabIndex={selected ? 0 : -1}
            onKeyDown={movePane}
            onClick={() => setRightTab(tab.id)}
            className={cn(
              "flex h-8 items-center gap-1.5 rounded-md px-2.5 text-sm font-medium",
              "focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent",
              selected
                ? "bg-ra-tertiary text-ra-text"
                : "text-ra-text-tertiary hover:text-ra-text hover:bg-ra-tertiary/50",
            )}
            data-testid={`right-tab-${tab.id}`}
          >
            <TabIcon className="h-4 w-4" aria-hidden="true" />
            <span>{tab.label}</span>
          </button>
        );
      })}
    </div>
  );
}

function RightPanelContent({
  rightTab,
  displayTask,
  policy,
}: Omit<RightPanelProps, "setRightTab">) {
  return (
    <div
      role="tabpanel"
      id={`tabpanel-${rightTab}`}
      aria-labelledby={`tab-${rightTab}`}
      className="h-full overflow-y-auto custom-scrollbar"
      data-testid="right-panel-content"
      data-active-pane={rightTab}
    >
      <div className="p-4">
        {renderWorkspacePane(rightTab, displayTask, policy)}
      </div>
    </div>
  );
}

/**
 * OpenHands ConversationMain + root-layout adaptation for task detail.
 *
 * Desktop (1024px+): resizable Activity / secondary-workspace split.
 * Mobile and tablet (<1024px): one reversible selector controlling exactly
 * one of Activity, Changed Files, Evidence and Authority.
 */
export function TaskDetail({ task, isLoading, isError, error }: TaskDetailProps) {
  const [sideOpen, setSideOpen] = useState(false);
  const [rightTab, setRightTab] = useState<WorkspacePane>("changes");
  const [mobilePane, setMobilePane] = useState<MobilePane>("activity");
  const [customEditorOpen, setCustomEditorOpen] = useState(false);
  const [editorPolicy, setEditorPolicy] = useState<PolicyContract | null>(null);
  const [leftWidth, setLeftWidth] = useState(() => typeof window !== "undefined" && window.innerWidth >= 1280 ? 65 : 55);
  const [isDragging, setIsDragging] = useState(false);

  const breakpoint = useBreakpoint();
  const isDesktop = breakpoint === "desktop";
  const splitContainerRef = useRef<HTMLDivElement>(null);
  const detailRef = useRef<HTMLElement>(null);
  const platformStatus = usePlatformStatus();
  const publication = usePublishTask(task?.id ?? "");

  const closeSide = useCallback(() => {
    setSideOpen(false);
    requestAnimationFrame(() => document.getElementById("workspace-opener")?.focus());
  }, []);

  useEffect(() => {
    if (!isDesktop || !sideOpen || customEditorOpen) return;
    const onEscape = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented || !(event.target instanceof Node) ||
        !detailRef.current?.contains(event.target)) return;
      event.preventDefault();
      closeSide();
    };
    document.addEventListener("keydown", onEscape);
    return () => document.removeEventListener("keydown", onEscape);
  }, [isDesktop, sideOpen, customEditorOpen, closeSide]);

  useEffect(() => {
    if (!isDragging) return;

    const handleMouseMove = (event: MouseEvent) => {
      const splitContainer = splitContainerRef.current;
      if (!splitContainer) return;
      const rect = splitContainer.getBoundingClientRect();
      if (rect.width <= 0) return;
      setLeftWidth(clampWidth(((event.clientX - rect.left) / rect.width) * 100));
    };
    const stopDragging = () => setIsDragging(false);

    document.addEventListener("mousemove", handleMouseMove);
    document.addEventListener("mouseup", stopDragging);
    return () => {
      document.removeEventListener("mousemove", handleMouseMove);
      document.removeEventListener("mouseup", stopDragging);
    };
  }, [isDragging]);

  const handleResizeKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    switch (event.key) {
      case "ArrowLeft":
        setLeftWidth((width) => clampWidth(width - 5));
        event.preventDefault();
        break;
      case "ArrowRight":
        setLeftWidth((width) => clampWidth(width + 5));
        event.preventDefault();
        break;
      case "Home":
        setLeftWidth(30);
        event.preventDefault();
        break;
      case "End":
        setLeftWidth(80);
        event.preventDefault();
        break;
    }
  };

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

  const state = runStateStyle(displayTask.state);
  const risk = riskTierStyle(displayTask.riskTier);
  const policy = profileToPolicy(displayTask.permissionProfile);
  const activeWindow = platformStatus.data?.autonomy?.active_window ?? null;
  const changedPaths = Array.from(
    new Set(displayTask.changes.map((change) => change.path).filter(Boolean)),
  );
  const taskRepository = displayTask.repository ?? "";
  const publicationUsesHttp =
    import.meta.env.MODE !== "mock" &&
    !(import.meta.env.MODE === "test" && !import.meta.env.VITE_TASK_CLIENT_USE_HTTP);
  const windowCanPublish = Boolean(
    activeWindow &&
      activeWindow.status === "ACTIVE" &&
      activeWindow.capabilities.includes("open_draft_pr") &&
      activeWindow.repositories.includes(taskRepository),
  );
  const canPublish =
    publicationUsesHttp &&
    displayTask.state === "READY_FOR_HUMAN" &&
    changedPaths.length > 0 &&
    !displayTask.draftPr &&
    windowCanPublish;


  const stateDotColor = displayTask.state === "READY_FOR_HUMAN" ? "bg-ra-status-warning" : state.dot;
  const objective = displayObjective(displayTask.title);

  /*
   * Thread opening: what was asked and where it stands, ahead of the activity
   * stream, so the header stays one compact row and the conversation pane owns
   * the reading flow.
   */
  const threadSummary = (
    <section
      aria-label="任务摘要"
      data-testid="task-supporting-details"
      className="mt-5 flex flex-col gap-2 pt-2 pb-4"
    >
      <div className="flex flex-wrap items-start gap-x-5 gap-y-1">
        {objective ? (
          <details className="group min-w-0 open:w-full [overflow-wrap:anywhere]" data-testid="task-objective-disclosure">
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

      <details className="group min-w-0 text-xs open:w-full" data-testid="task-diagnostics">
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
        <dl className="mt-2 grid grid-cols-1 gap-x-5 gap-y-2 sm:grid-cols-2">
          {displayTask.branch ? <Meta label="分支" value={displayTask.branch} /> : null}
          {displayTask.issueNumber ? <Meta label="关联议题" value={`#${displayTask.issueNumber}`} /> : null}
          {!taskProjectHref(displayTask.repository) && <div data-testid="task-project-unassigned"><Meta label="项目" value="未归属" /></div>}
          {!displayTask.goalId && <div data-testid="task-goal-unavailable"><Meta label="目标" value="目标关联未提供" /></div>}
          <Meta label="权限" value={permissionModeLabel(displayTask.permissionProfile)} />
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
          {displayTask.nextAction ? (
            <Meta label="原始下一步" value={displayTask.nextAction} />
          ) : null}
          {displayTask.blocker && displayTask.blocker !== taskBlockerCopy(displayTask.blocker) ? (
            <Meta label="原始阻塞原因" value={displayTask.blocker} />
          ) : null}
        </dl>
      </details>

      </div>

    </section>
  );

  const narrative = (
    <TaskProgress
      key={displayTask.id}
      task={displayTask}
      supporting={threadSummary}
      title={isDesktop ? displayTitle(displayTask.title) : undefined}
      openPane={(pane) => {
        if (isDesktop) { setRightTab(pane); setSideOpen(true); }
        else setMobilePane(pane);
        requestAnimationFrame(() => document.getElementById((isDesktop ? "tab-" : "mobile-tab-") + pane)?.focus());
      }}
    />
  );

  return (
    <main
      data-testid="task-detail"
      className="reader folio flex h-full min-h-0 flex-col"
      data-panel={isDesktop && sideOpen ? "open" : "closed"}
      ref={detailRef}
    >
      <header className="flex max-h-[46%] shrink-0 flex-col gap-2 overflow-y-auto border-b border-ra-border px-4 py-3 md:px-7 md:py-4" data-testid="task-detail-header">
        <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
          <nav aria-label="任务归属" className="flex min-w-0 items-center gap-2 text-[13px] text-ra-text-tertiary" data-testid="task-project-context">
            <Link to="/tasks" aria-label="返回任务列表"
                  className="inline-flex min-h-8 shrink-0 items-center gap-1.5 hover:text-ra-text">
              <ArrowLeft className="size-4" aria-hidden="true" />任务
            </Link>
            {taskProjectHref(displayTask.repository) ? (
              <><span aria-hidden="true">/</span>
              <Link to={taskProjectHref(displayTask.repository)!} title={displayTask.repository}
                data-testid="task-project-link" className="min-w-0 max-w-60 truncate hover:text-ra-text">
                {taskProjectName(displayTask.repository)}
              </Link></>
            ) : null}
            {displayTask.goalId ? (
              <><span aria-hidden="true">/</span>
              <Link to={`/approvals?goal=${encodeURIComponent(displayTask.goalId)}`}
                data-testid="task-goal-link" className="min-w-0 max-w-44 truncate hover:text-ra-text">
                目标 {displayTask.goalId}
              </Link></>
            ) : null}
          </nav>
          <div className="flex shrink-0 items-center gap-3 text-xs text-ra-text-tertiary">
            <span className={cn("sr-only",
              displayTask.state === "READY_FOR_HUMAN" && "text-ra-status-warning"
            )} title={runtimeTitle(displayTask.state)}>
              <span aria-hidden="true" className={cn("size-1.5 rounded-full", stateDotColor)} />
              {state.label}
            </span>
            <button type="button" aria-label="编辑权限" title={permissionModeLabel(displayTask.permissionProfile)}
              onClick={() => {
                setEditorPolicy(profileToPolicy(displayTask.permissionProfile));
                setCustomEditorOpen(true);
              }}
              className="inline-flex min-h-8 items-center gap-1.5 rounded-md text-ra-text-secondary hover:text-ra-text">
              <Settings2 className="size-3.5" aria-hidden="true" />
              <span>{risk.label}</span>
            </button>
            {isDesktop && (
              <button id="workspace-opener" className="folio-open" type="button"
                aria-expanded={sideOpen}
                aria-controls="desktop-right-panel"
                onClick={() => {
                  if (sideOpen) closeSide();
                  else {
                    setSideOpen(true);
                    requestAnimationFrame(() => document.getElementById("tab-" + rightTab)?.focus());
                  }
                }}>
                {sideOpen ? <X size={16} /> : <PanelRight size={16} />}
                {sideOpen ? "收起侧栏" : "文件、证据与授权"}
              </button>
            )}
          </div>
        </div>
        {!isDesktop && <h1 title={displayTitle(displayTask.title)} className="text-xl font-semibold leading-8 tracking-[-0.015em] text-ra-text [overflow-wrap:anywhere] sm:text-[22px]">
          {displayTitle(displayTask.title)}
        </h1>}
        {(displayTask.executor === "codex" || displayTask.executor === "claude_code") && displayTask.state === "READY_FOR_HUMAN" && (
          <p className="text-sm text-ra-text-secondary">{taskReviewNotice()}</p>
        )}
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
            Draft PR #{displayTask.draftPr.number}
            <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
          </a>
          {displayTask.draftPr.headSha ? (
            <span className="font-mono text-xs text-ra-text-tertiary">
              {displayTask.draftPr.headSha.slice(0, 8)}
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

      <LocalDeliveryPanel task={displayTask} />

      </header>

      {isDesktop ? (
        <AgentCanvasWorkbenchFrame
          primaryLabel="执行活动"
          secondaryLabel="任务工作台"
          containerRef={splitContainerRef}
          leftWidth={leftWidth}
          isDragging={isDragging}
          primaryHeader={
            <div className="flex min-w-0 items-center gap-2 px-4">
              <span className="text-sm font-semibold text-ra-text">执行活动</span>
            </div>
          }
          primaryPane={narrative}
          resizeHandle={
            <ResizeHandle
              onMouseDown={(event) => {
                event.preventDefault();
                setIsDragging(true);
              }}
              onKeyDown={handleResizeKeyDown}
              value={leftWidth}
              min={30}
              max={80}
              controls="desktop-left-panel desktop-right-panel"
              isDragging={isDragging}
            />
          }
          secondaryTabs={
            <RightPanelTabList
              rightTab={rightTab}
              setRightTab={setRightTab}
            />
          }
          secondaryPane={
            <RightPanelContent
              rightTab={rightTab}
              displayTask={displayTask}
              policy={policy}
            />
          }
        />
      ) : (
        <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
          <div
            role="tablist"
            aria-label="移动工作区"
            className="grid shrink-0 grid-cols-[1.2fr_1.2fr_1fr_1fr] items-center border-b border-ra-border"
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
            className="min-h-0 flex-1 overflow-y-auto custom-scrollbar p-4 bg-ra-workspace"
            data-testid="right-panel-content"
            data-active-pane={mobilePane}
          >
            {mobilePane === "activity" ? narrative : renderWorkspacePane(mobilePane, displayTask, policy)}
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
      onKeyDown={movePane}
      onClick={onSelect}
      className={cn(
        "flex min-w-0 items-center justify-center gap-1.5 py-1.5 text-[13px] font-medium max-[470px]:[&_svg]:hidden",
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

function clampWidth(width: number) {
  return Math.max(30, Math.min(80, width));
}

function Meta({ label, value }: { label: string; value: string }) {
  return (
    <div>
      <dt className="text-xs text-ra-text-tertiary">{label}</dt>
      <dd className="mt-0.5 text-sm text-ra-text-secondary [overflow-wrap:anywhere]">{value}</dd>
    </div>
  );
}

interface TaskDetailProps {
  task: Task | undefined;
  isLoading: boolean;
  isError: boolean;
  error?: unknown;
}
