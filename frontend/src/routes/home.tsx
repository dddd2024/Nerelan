import { useGoalDisplayNames } from "@/lib/goal-display-names";
import { GoalDisplayNameEditor } from "@/components/goal-display-name-editor";
import { ArrowLeft, ChevronDown, ExternalLink, CheckCircle2 } from "lucide-react";
import { useMemo } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router";
import { StopLocalTask } from "@/components/stop-local-task";
import { taskProjectHref } from "@/lib/task-project";
import { ProjectLinks, projectDestination, projectName, splitProjects } from "@/components/project-links";
import { useRegisteredProjects } from "@/hooks/use-projects";
import { VersionActions } from "@/components/local-delivery-panel";
import { GoalComposer } from "@/components/goal-composer";
import { AssistantRecovery } from "@/components/desktop-assistants";
import { firstStoppedAttempt, mergeTimelineSteps } from "@/components/goal-timeline";
import { GoalThread } from "@/components/goal-thread";
import { SettlementCard, formatDurationMs } from "@/components/settlement-card";
import { EXECUTOR_LABELS } from "@/components/goal-progress";
import { functionalStatusLabel, normalizeFunctionalValidation } from "@/lib/functional-validation";
import { isReadOnlyAnalysisRequest } from "@/lib/read-only-intent";
import { failureText } from "@/lib/run-explain";
import { runtimeMessage } from "@/lib/runtime-labels";
import { ErrorState } from "@/components/error-state";
import { LoadingState } from "@/components/loading-state";
import { UnattendedStatus } from "@/components/unattended-status";
import { useAccountPool, useGoal, useGoalTimeline, useGoals, usePlatformStatus, useCreateGoalDraft, useStartGoal } from "@/hooks/use-platform";
import { GoalStartOperationError, type StartGoalInput } from "@/lib/goal-start-operation";
import { cn } from "@/lib/cn";
import { recentGoals } from "@/components/sidebar";
import { GOAL_TONE_DOT, GOAL_TONE_TEXT, goalLink, goalState, goalTitle, issueRef, saveChecks, savedGoal } from "@/lib/goal-view";
import { homeResetSignalLine } from "@/lib/home-reset-signal";
import { diskHoldLine, taskDiskHoldLine } from "@/lib/disk-status";
import { PlatformClientError } from "@/lib/platform-client";

function relativeTime(value: string) {
  const seconds = Math.max(0, Math.floor((Date.now() - new Date(value).getTime()) / 1000));
  if (seconds < 60) return "刚刚";
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟前`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} 小时前`;
  return `${Math.floor(seconds / 86400)} 天前`;
}

function ReadFeedback({ query, label }: {
  query: { data: unknown; isPending: boolean; isError: boolean; error: unknown; dataUpdatedAt?: number; refetch: () => unknown };
  label: string;
}) {
  if (query.isPending) return <LoadingState label={`正在加载${label}…`} />;
  if (!query.isError) return null;
  const failure = query.error instanceof PlatformClientError ? query.error : undefined;
  if (failure?.errorClass === "cancelled") return null;
  return <ErrorState
    title={query.data === undefined ? `${label}加载失败` : `${label}更新失败，显示上次内容`}
    error={query.error}
    onRetry={() => void query.refetch()}
  >
    {query.dataUpdatedAt ? <p className="text-xs">上次成功更新：{new Date(query.dataUpdatedAt).toLocaleTimeString()}。</p> : null}
    {failure?.retryable && <p className="text-xs">页面处于前台时会在 30 秒内自动重试；当前内容会保留。</p>}
    {failure?.diagnostics && <details className="text-xs">
      <summary>请求详情</summary>
      <p>{failure.diagnostics.method} {failure.diagnostics.route} · {failure.diagnostics.elapsedMs} 毫秒 · HTTP {failure.status || "未收到响应"}</p>
      <p>错误分类：{failure.errorClass === "network_error" ? "UNKNOWN" : failure.errorClass || "UNKNOWN"} · {failure.code} · {failure.retryable ? "可重试" : "不自动重试"}</p>
      {failure.diagnostics.requestId && <p>请求编号：{failure.diagnostics.requestId}</p>}
      {failure.diagnostics.serverElapsedMs !== undefined && <p>服务处理：{failure.diagnostics.serverElapsedMs} 毫秒</p>}
    </details>}
  </ErrorState>;
}

const RECENT_GOAL_LIMIT = 5;

/** "本次运行还剩约 23 小时 · 已开始 1/30 个任务". */
function windowLine(window: { continuous?: boolean; expires_at: string; tasks_started?: number; tasks_completed: number; max_tasks: number }): string {
  if (window.continuous) return "持续运行中，直到你停止";
  const hours = Math.max(0, Math.round((new Date(window.expires_at).getTime() - Date.now()) / 3_600_000));
  const left = hours >= 1 ? `还剩约 ${hours} 小时` : "即将到期";
  const started = window.tasks_started ?? window.tasks_completed;
  return `本次运行${left} · 已开始 ${Math.min(started, window.max_tasks)}/${window.max_tasks} 个任务`;
}

/** "task_unsuccessful:task-…" reads as a sentence; the raw code stays in the tooltip. */
function coordinatorNotice(code: string): string {
  const message = runtimeMessage(code);
  return message.nextStep ? `${message.label}：${message.nextStep}` : `调度需要处理：${code}`;
}

export function HomePage() {
  const names = useGoalDisplayNames();
  const statusQuery = usePlatformStatus();
  const goalsQuery = useGoals();
  const createDraft = useCreateGoalDraft();
  const startDirectGoal = useStartGoal();
  const startBusy = createDraft.isPending || startDirectGoal.isPending;
  const navigate = useNavigate();
  const location = useLocation();
  const newGoalRequest = (location.state as { newGoal?: number } | null)?.newGoal;
  const goals = useMemo(() => goalsQuery.data ?? [], [goalsQuery.data]);
  const [searchParams, setSearchParams] = useSearchParams();
  const selectedId = searchParams.get("goal") || undefined;
  const setSelectedId = (goalId: string) => setSearchParams((previous) => {
    const next = new URLSearchParams(previous);
    next.set("goal", goalId);
    return next;
  });

  const detailQuery = useGoal(selectedId, "snapshot");
  const timelineQuery = useGoalTimeline(selectedId);
  const detailGoal = detailQuery.data;
  const activeTask = detailGoal?.task_links?.find((link) => link.desktop_stop);
  const detailState = detailGoal ? goalState(detailGoal) : null;
  const detailIssue = detailGoal ? issueRef(detailGoal) : null;
  const singleResult = detailGoal?.status === "COMPLETED" && detailGoal.task_links?.length === 1
    && detailGoal.task_links[0].status === "READY_FOR_REVIEW" ? detailGoal.task_links[0].task_id : null;
  const { data: catalog, canChooseLocal } = useRegisteredProjects();
  const { projects, remaining } = useMemo(() => splitProjects(goals, catalog), [goals, catalog]);
  const recent = recentGoals(remaining, canChooseLocal ? undefined : RECENT_GOAL_LIMIT);
  // A saved goal can be older than the current page of recent projects.
  const localProject = catalog?.find(project => (project.mode === "local" || project.mode === "directory")
    && project.repository === detailGoal?.repository);
  const saved = useMemo(() => detailGoal && savedGoal(detailGoal), [detailGoal]);
  const settlementCard = useMemo(() => {
    if (!detailGoal || !["COMPLETED", "BLOCKED", "INVALIDATED"].includes(detailGoal.status)) return null;
    const steps = timelineQuery.data?.steps ?? [];
    const lastStep = [...steps].reverse().find((s) => s.attempts.length > 0) ?? steps[steps.length - 1];
    const lastAttempt = lastStep?.attempts[lastStep.attempts.length - 1];
    const changedSet = new Set<string>();
    for (const step of steps) {
      const withFiles = [...step.attempts].reverse().find((a) => (a.changed_files ?? []).length > 0);
      for (const file of withFiles?.changed_files ?? []) if (file.path) changedSet.add(file.path);
    }
    const changedCount = changedSet.size;
    const readOnly = isReadOnlyAnalysisRequest(detailGoal.title || detailGoal.objective);
    const executorRaw = lastAttempt?.executor_kind ?? detailGoal.executor_kind;
    const executor = EXECUTOR_LABELS[executorRaw] ?? executorRaw;
    const model = lastAttempt?.binding_ref || detailGoal.binding_ref || undefined;
    const startedMs = lastAttempt?.started_at ? Date.parse(lastAttempt.started_at) : NaN;
    const endedMs = lastAttempt?.updated_at ? Date.parse(lastAttempt.updated_at) : NaN;
    const durationLabel = Number.isFinite(startedMs) && Number.isFinite(endedMs) && endedMs >= startedMs
      ? formatDurationMs(endedMs - startedMs)
      : undefined;
    if (saved) return (
      <section aria-label="本次保存记录" className="flex min-w-0 flex-1 flex-wrap items-start justify-between gap-2">
        <details className="group min-w-0 flex-1 basis-56">
          <summary className="flex min-h-9 w-fit cursor-pointer list-none items-center gap-2 rounded text-sm font-medium text-ra-text focus-visible:outline-2 [&::-webkit-details-marker]:hidden">
            <CheckCircle2 aria-hidden className="size-4 text-ra-status-success" />
            已保存到本机
            <span className="text-xs font-normal text-ra-text-secondary">
              {saved.trials?.untested ? `${saved.trials.untested} 项未测` : "请试用确认"}
            </span>
            <ChevronDown aria-hidden className="size-4 text-ra-text-tertiary group-open:rotate-180" />
          </summary>
          <p className="text-sm leading-5 text-ra-text-secondary">{saveChecks(saved)}</p>
          <p className="mt-1 flex flex-wrap items-center gap-2 text-xs text-ra-text-secondary">
            <code className="rounded bg-ra-light px-2 py-0.5 text-xs" title={saved.commit_sha}>{saved.commit_sha.slice(0, 8)}</code>
            {lastAttempt?.task_id === saved.taskId && durationLabel && <>{durationLabel} · </>}实扣未知
          </p>
        </details>
        {saved.trials && canChooseLocal && localProject?.offlineApp && localProject.mode === "local" &&
          <VersionActions key={saved.taskId + saved.commit_sha} view="goal" offline
            receipt={{ taskId: saved.taskId, repository: detailGoal.repository, commitSha: saved.commit_sha }} />}
      </section>
    );
    const proof = lastStep?.functional_validation
      ? normalizeFunctionalValidation(lastStep.functional_validation, executorRaw)
      : null;
    const verification = proof
      ? functionalStatusLabel(proof.status)
      : lastAttempt?.validation
        ? `${lastAttempt.validation.command_id} · ${
          lastAttempt.validation.status === "SUCCESS" || lastAttempt.validation.status === "PASSED"
            ? "通过"
            : lastAttempt.validation.status === "FAILURE" || lastAttempt.validation.status === "FAILED"
              ? "未通过"
              : "未验证"
        }`
        : "未运行";
    const isOk = detailGoal.status === "COMPLETED";
    const reasonAttempt = firstStoppedAttempt(mergeTimelineSteps(detailGoal, timelineQuery.data)) ?? lastAttempt;
    const failureInfo = (reasonAttempt?.failure || reasonAttempt?.status === "INTERRUPTED")
      ? failureText(reasonAttempt.failure, reasonAttempt.status)
      : null;
    const whatTitle = isOk
      ? (changedCount > 0
        ? `完成：改了 ${changedCount} 个文件`
        : readOnly
          ? "只读分析完成（未修改工作区文件）"
          : "已完成（无文件改动）")
      : failureInfo?.label
        ? `停下了：${failureInfo.label}`
        : (detailState?.label || "已停下");
    const whatDetail = isOk
      ? (readOnly && changedCount === 0 ? "已输出分析结果，工作区保持干净。" : undefined)
      : failureInfo?.nextStep;
    return (
      <SettlementCard
        testId="goal-settlement-card"
        className="mb-3 mt-3"
        tone={isOk ? "ok" : "error"}
        whatTitle={whatTitle}
        whatDetail={whatDetail}
        verification={verification}
        executor={executor}
        model={model}
        durationLabel={durationLabel}
        tokens={null}
        retryHref="/"
        retryLabel="换模型新开"
        backHref="/goals"
        backLabel="返回目标列表"
      />
    );
  }, [detailGoal, detailState?.label, timelineQuery.data, saved, canChooseLocal, localProject]);
  const platform = statusQuery.data;
  const disk = statusQuery.isSuccess && !statusQuery.isPaused ? platform?.coordinator.disk : null;
  const queueHold = detailGoal?.status === "RUNNING" && !detailQuery.isError
    ? taskDiskHoldLine(disk, detailGoal.task_links?.filter(link => link.status === "QUEUED").map(link => link.task_id) ?? [])
    : "";
  const accountPool = useAccountPool().data;
  // The goal's own window: several continuous runs can be active at once.
  const activeWindow = platform?.autonomy.active_windows?.find((window) => window.id === detailGoal?.window_id)
    ?? platform?.autonomy.active_window;
  const coordinatorError = platform?.coordinator.last_error;

  const coordinatorStatus = platform ? (
    <span
      data-testid="coordinator-status"
      className={cn(
        platform.coordinator.enabled && !statusQuery.isError
          ? "sr-only"
          : cn("inline-flex items-center gap-1.5 text-xs", statusQuery.isError ? "text-ra-status-error" : "text-ra-text-secondary"),
      )}
    >
      {statusQuery.isError ? "暂时无法读取运行状态" : platform.coordinator.enabled ? "自动执行服务在线" : "本地服务已连接，自动执行尚未运行"}
    </span>
  ) : null;

  const notices = (
    <>
      <ReadFeedback query={statusQuery} label="平台状态" />
      {coordinatorError && detailGoal?.status === "RUNNING" && (
        <div
          role="alert"
          className="mb-4 flex items-start gap-3 rounded-lg border border-ra-status-error/30 bg-ra-status-error/10 px-3.5 py-2.5 text-sm text-ra-status-error"
        >
          <span
            className="mt-1.5 h-2 w-2 shrink-0 rounded-full bg-ra-status-error"
            aria-hidden="true"
          />
          <span title={coordinatorError}>{coordinatorNotice(coordinatorError)}</span>
        </div>
      )}
    </>
  );

  async function saveForReview(input: StartGoalInput) {
    const goal = await createDraft.mutateAsync(input);
    return { id: goal.id, review: true };
  }

  const composer = (
    <section data-testid="goal-composer-section">
      <GoalComposer
        assistantStatus={platform?.desktop_assistants}
        launchHold={diskHoldLine(disk)}
        busy={startBusy}
        focusKey={newGoalRequest}
        onSaveDraft={saveForReview}
        onSubmit={async (input) => {
          const directLaunch = Boolean(platform?.desktop_assistants)
            && !input.teamMode
            && input.executorKind !== "deterministic_fixture";
          if (directLaunch) {
            const goal = await startDirectGoal.mutateAsync(input);
            return { id: goal.id, review: false };
          }
          return saveForReview(input);
        }}
        onSaved={(goal) => {
          if (goal.review) navigate(`/approvals?goal=${encodeURIComponent(goal.id)}`);
          else setSelectedId(goal.id);
        }}
        renderSubmissionError={(error) => {
          const failedGoalId = error instanceof GoalStartOperationError ? error.goalId : "";
          return (
            <div role="alert" className="mt-2 flex flex-wrap items-center gap-2 text-sm text-ra-status-error">
              <span>{error.message}</span>
              {failedGoalId && (
                <Link
                  to={`/approvals?goal=${encodeURIComponent(failedGoalId)}`}
                  className="text-xs underline underline-offset-2 hover:text-ra-text"
                >
                  前往目标详情处理
                </Link>
              )}
            </div>
          );
        }}
      />
    </section>
  );

  if (!selectedId) {
    const resetSignal = homeResetSignalLine(accountPool);
    return (
      <main
        data-testid="platform-home"
        className="flex min-h-full flex-col bg-ra-workspace"
      >
        <div className={cn("mx-auto w-full max-w-[824px] px-4 py-10 sm:px-8",
          canChooseLocal ? "sm:pt-[clamp(3rem,26vh,17rem)]" : "sm:pt-[clamp(4rem,20vh,12rem)]")}>
          <h1 className={canChooseLocal ? "sr-only" : "mb-5 text-[26px] font-medium leading-tight tracking-[-0.02em] text-ra-text sm:text-[30px]"}>新建目标</h1>
          {composer}
          {(!canChooseLocal || statusQuery.isError) && coordinatorStatus}
          {(statusQuery.isError || statusQuery.isPending) && <ReadFeedback query={statusQuery} label="平台状态" />}
          {(!canChooseLocal || resetSignal !== "暂无重置信息") && <p
            data-testid="home-reset-signal"
            className="mt-3 px-1 text-[13px] text-ra-text-tertiary"
          >
            {resetSignal}
          </p>}
          <ProjectLinks projects={projects} desktop={canChooseLocal} />

          {((!projects.length && (!canChooseLocal || !goalsQuery.isSuccess)) || recent.length > 0 || goalsQuery.isError) && <section
            data-testid="recent-goals-section"
            aria-label="最近目标"
            className="mt-9 border-t border-ra-border pt-5"
          >
            <div className="mb-2 flex items-center justify-between gap-3">
              <h2 className="text-sm font-semibold text-ra-text">最近目标</h2>
              <Link to="/goals" className="inline-flex min-h-6 items-center rounded px-1 text-xs text-ra-text-tertiary hover:text-ra-text focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent">所有目标</Link>
            </div>

            <ReadFeedback query={goalsQuery} label="目标列表" />
            {goalsQuery.isSuccess && recent.length === 0 && (
              <p className="px-2.5 py-3 text-sm text-ra-text-tertiary">还没有目标。</p>
            )}
            <div className="flex flex-col gap-0.5">
              {recent.map((goal) => {
                const state = goalState(goal);
                return (
                <button
                  type="button"
                  key={goal.id}
                  data-testid={`recent-goal-${goal.id}`}
                  onClick={() => navigate(goalLink(goal))}
                  className="flex min-h-14 w-full items-center gap-3 rounded-md px-2.5 py-2.5 text-left transition-colors hover:bg-ra-tertiary focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
                >
                  <span aria-hidden="true" className={cn("h-2 w-2 shrink-0 rounded-full", GOAL_TONE_DOT[state.tone])} />
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-[15px] font-medium text-ra-text" title={goalTitle(goal, 300, names.get(goal.id))}>
                      {goalTitle(goal, 80, names.get(goal.id))}
                    </span>
                    <span data-testid={`goal-progress-line-${goal.id}`} className={cn("block truncate text-xs", GOAL_TONE_TEXT[state.tone])}>
                      {state.label}{state.detail ? `：${state.detail}` : ""}
                    </span>
                  </span>
                  <span className="w-16 shrink-0 text-right text-xs tabular-nums text-ra-text-tertiary">
                    {relativeTime(goal.updated_at)}
                  </span>
                </button>
                );
              })}
            </div>
          </section>}
        </div>
      </main>
    );
  }

  return (
    <main
      data-testid="platform-home"
      className="flex h-full min-h-0 flex-col bg-ra-workspace"
    >
      {platform && detailGoal?.status === "RUNNING" && detailGoal.window_id === platform.autonomy.active_window?.id &&
        <UnattendedStatus status={platform} quietWhenRunning />}
      <header
        data-testid="active-goal-header"
        className="flex min-h-16 shrink-0 items-center gap-3 border-b border-ra-border px-4 py-3 sm:px-6"
      >
        <Link
          to="/"
          aria-label="返回新目标"
          data-testid="goal-thread-back"
          className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-ra-text-tertiary hover:bg-ra-tertiary hover:text-ra-text focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
        >
          <ArrowLeft className="h-4 w-4" aria-hidden="true" />
        </Link>
        <div className="min-w-0 flex-1">
          <h1 className="truncate text-[18px] font-semibold leading-6 text-ra-text" title={detailGoal ? goalTitle(detailGoal, 300, names.get(detailGoal.id)) : undefined}>
            {detailGoal ? goalTitle(detailGoal, 120, names.get(detailGoal.id)) : "目标"}
          </h1>
          {detailGoal ? (
            <p className="flex min-w-0 items-center gap-2 truncate text-xs text-ra-text-tertiary">
              {detailIssue ? (
                <a href={detailIssue.url} target="_blank" rel="noreferrer" data-testid="goal-issue-link"
                  className="inline-flex items-center gap-0.5 hover:text-ra-text focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent">
                  Issue #{detailIssue.number}<ExternalLink className="h-3 w-3" aria-hidden="true" />
                </a>
              ) : null}
              {localProject ? <Link to={taskProjectHref(localProject.repository)!} className="truncate hover:underline">
                {projectName(localProject)} · {projectDestination(localProject)}
              </Link> : <span className="truncate">{detailGoal.repository}</span>}
            </p>
          ) : null}
        </div>
        <div className="flex shrink-0 flex-wrap items-center justify-end gap-x-3 gap-y-1 text-xs">
          {detailState && !saved ? (
            <span
              data-testid="goal-state-label"
              className={cn("inline-flex items-center gap-1.5 font-medium", GOAL_TONE_TEXT[detailState.tone])}
            >
              <span aria-hidden="true" className={cn("h-1.5 w-1.5 rounded-full", GOAL_TONE_DOT[detailState.tone])} />
              {detailState.label}
            </span>
          ) : null}
          {singleResult && (
            <Link to={`/tasks/${encodeURIComponent(singleResult)}`} state={saved ? { changesFor: singleResult } : undefined} data-testid="open-task-result"
              className={cn("inline-flex min-h-9 items-center rounded-lg px-3 text-sm focus-visible:outline-2",
                saved ? "text-ra-text-secondary hover:bg-ra-tertiary" : "bg-ra-accent text-ra-base hover:bg-ra-accent-hover")}>
              {saved ? "版本详情" : "查看成果"}
            </Link>
          )}
          {activeWindow && detailGoal?.window_id === activeWindow.id ? (
            <span
              data-testid="autonomy-status"
              className="hidden text-ra-text-tertiary sm:inline"
              title="到达本次运行的时间、任务数或用量上限时，系统会停止安排新任务"
            >
              {windowLine(activeWindow)}
            </span>
          ) : null}
          {detailGoal && <GoalDisplayNameEditor key={detailGoal.id} goalId={detailGoal.id} original={detailGoal.title} name={names.get(detailGoal.id)} />}
          {coordinatorStatus}
        </div>
      </header>

      {detailGoal ? (
        // The active goal is a read-only conversation with an evidence side panel.
        <section data-testid="current-execution-section" aria-label="当前执行" className="flex min-h-0 flex-1 flex-col">
          <div data-testid="active-goal-stream" className="flex min-h-0 flex-1 flex-col">
            <div className="custom-scrollbar mx-auto max-h-[40vh] w-full max-w-[808px] shrink-0 overflow-y-auto px-4 sm:px-6 empty:hidden">
              {notices}
              {queueHold && <p role="status" data-testid="disk-status" className="py-2 text-sm text-ra-status-warning">{queueHold}</p>}
              {activeTask?.desktop_stop && <StopLocalTask key={activeTask.task_id} taskId={activeTask.task_id} state={activeTask.desktop_stop} />}
              <ReadFeedback query={detailQuery} label="目标详情" />
              <ReadFeedback query={timelineQuery} label="执行过程" />
              {!saved && settlementCard}
            </div>
            <GoalThread
              key={detailGoal.id}
              goal={detailGoal}
              savedResult={saved ? settlementCard : null}
              timeline={timelineQuery.data}
              observationFresh={timelineQuery.isSuccess && !timelineQuery.isError && !timelineQuery.isPaused && !detailQuery.isError}
              observedAt={timelineQuery.dataUpdatedAt}
              hideStopCard={Boolean(settlementCard && detailGoal.status !== "COMPLETED")}
            >
              {detailGoal.assistant_recovery && platform?.desktop_assistants && (
                <AssistantRecovery key={detailGoal.id} goal={detailGoal} status={platform.desktop_assistants} />
              )}
            </GoalThread>
          </div>
        </section>
      ) : (
        <div className="min-h-0 flex-1 overflow-y-auto custom-scrollbar">
          <div className="mx-auto w-full max-w-[760px] px-4 py-5 sm:px-6">
            {notices}
            <section data-testid="current-execution-section" aria-label="当前执行">
              {detailQuery.isError ? (
                <div className="py-10 text-center">
                  <p role="alert" className="text-sm text-ra-status-error">
                    当前所选目标的执行进度暂时无法加载，请重试。
                  </p>
                  <button
                    type="button"
                    onClick={() => void detailQuery.refetch()}
                    disabled={detailQuery.isFetching}
                    className="mt-4 rounded-lg border border-ra-border px-3 py-2 text-xs text-ra-text-secondary transition hover:bg-ra-light/50 focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent disabled:cursor-wait disabled:opacity-60"
                  >
                    {detailQuery.isFetching ? "正在重试…" : "重试加载当前目标"}
                  </button>
                </div>
              ) : (
                <div role="status" aria-live="polite" className="py-12 text-center text-sm text-ra-text-tertiary">
                  正在加载所选目标的执行进度…
                </div>
              )}
            </section>
          </div>
        </div>
      )}
    </main>
  );
}
