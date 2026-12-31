import { useCallback, useState } from "react";
import { CircleCheck, ClipboardList, ShieldCheck } from "lucide-react";
import { Link, useSearchParams } from "react-router";
import { GoalReviewEditor } from "@/components/goal-review-editor";
import { ErrorState } from "@/components/error-state";
import { PageHeader, PageSurface } from "@/components/page-header";
import type { GoalConfigurationInput, GoalPlanInput } from "@/lib/goal-continuation-operation";
import {
  useGoalContinuationState,
  usePlanExistingGoal,
  useSaveGoalConfiguration,
  useSaveGoalPlan,
} from "@/hooks/use-goal-continuation";
import { useRegisteredProjects } from "@/hooks/use-projects";
import { useGoal, useGoalDetailDenied, useGoals } from "@/hooks/use-platform";
import { StartCard } from "@/components/start-card";
import { cn } from "@/lib/cn";
import { PlanSteps } from "@/components/plan-steps";
import { goalTitle, issueRef, objectiveText } from "@/lib/goal-view";
import { bindingLabel, executionModeLabel } from "@/lib/goal-labels";
import { PlatformClientError, type GoalStatus, type PlatformGoal } from "@/lib/platform-client";

const PENDING_STATUSES = new Set<GoalStatus>(["DRAFT", "PLANNED", "APPROVED"]);

/*
 * Empty-state navigation actions. Both keep a 24px minimum hit area so the
 * affordances stay reachable by touch (`#448` §12 / accessibility baseline).
 */
const APPROVAL_ACTION_CLASS = cn(
  "inline-flex min-h-9 items-center justify-center rounded-lg bg-ra-accent px-3.5 py-2 text-sm font-medium text-ra-base transition-colors hover:bg-ra-accent-hover",
  "focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent",
);

const APPROVAL_SECONDARY_CLASS = cn(
  "inline-flex min-h-9 items-center justify-center rounded-lg border border-ra-border px-3.5 py-2 text-sm font-medium text-ra-text-secondary transition-colors hover:bg-ra-light",
  "focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent",
);

const STATUS_LABELS: Record<GoalStatus, string> = {
  DRAFT: "草稿",
  PLANNED: "待审批",
  APPROVED: "已批准，待启动",
  RUNNING: "运行中",
  COMPLETED: "执行完成，待审查",
  BLOCKED: "已阻塞",
  INVALIDATED: "已失效",
  SUPERSEDED: "来源 Issue 已关闭",
};

function formatProjectName(
  repository: string,
  localProject?: { offlineApp?: boolean; repoDir?: string },
): string {
  if (localProject?.offlineApp) return "本机离线小工具";
  if (localProject?.repoDir) {
    const base = localProject.repoDir.split(/[\\/]/).filter(Boolean).pop();
    if (base) return base;
  }
  return repository.replace(/^local\//, "").replace(/-[0-9a-f]{12}$/i, "") || repository;
}

function compactExecutorLabel(goal: PlatformGoal): string {
  switch (goal.executor_kind) {
    case "codex": return "Codex";
    case "claude_code": return "Claude Code";
    case "deterministic_fixture": return "确定性演练";
    default: return goal.orchestration_mode === "agent_team" ? "OpenCode 团队" : "OpenCode";
  }
}

function compactModelLabel(goal: PlatformGoal): string {
  if (goal.binding_ref?.startsWith("codex-auto-")) return "本机 Codex";
  if (goal.executor_kind === "codex" && !goal.binding_ref) return "默认模型";
  return bindingLabel(goal);
}

function isSameText(a: string, b: string): boolean {
  return a.replace(/\s+/g, " ").trim() === b.replace(/\s+/g, " ").trim();
}

function GoalDetail({
  goal,
  onPlan,
  pending,
  error,
  onSaveConfiguration,
  onSavePlan,
}: {
  goal: PlatformGoal;
  onPlan: () => void;
  pending: boolean;
  error: unknown;
  onSaveConfiguration: (goal: PlatformGoal, input: GoalConfigurationInput) => Promise<unknown>;
  onSavePlan: (goal: PlatformGoal, input: GoalPlanInput) => Promise<unknown>;
}) {
  const [editing, setEditing] = useState(false);
  const [configurationReady, setConfigurationReady] = useState(goal.executor_kind === "deterministic_fixture");
  const [configurationIssue, setConfigurationIssue] = useState("");
  const onConfigurationReady = useCallback((ready: boolean, issue?: string) => {
    setConfigurationReady(ready);
    setConfigurationIssue(issue ?? "");
  }, []);
  const projects = useRegisteredProjects();
  const localProject = projects.data?.find(
    (item) => item.mode === "local" && item.repository === goal.repository,
  );
  const canPlan = goal.status === "DRAFT";
  const cardStart = goal.status === "PLANNED";
  const issue = issueRef(goal);
  const legacyApproved = goal.status === "APPROVED";

  const desktopReview = projects.canChooseLocal && !goal.task_links?.length && !issue
    && goal.orchestration_mode === "single" && goal.executor_kind !== "deterministic_fixture"
    && (canPlan || (cardStart && goal.uses_default_plan_text && goal.tasks.length === 1));
  const desktopDraft = desktopReview && canPlan;
  const ReviewIcon = desktopDraft ? CircleCheck : ClipboardList;
  const planButton = canPlan && (
    <button
      type="button"
      data-testid="approval-plan-button"
      disabled={pending || editing || !configurationReady}
      onClick={onPlan}
      className="rounded-lg bg-ra-accent px-4 py-2 text-sm font-medium text-ra-base disabled:opacity-50"
    >
      生成计划
    </button>
  );

  const displayTitle = goalTitle(goal, 160);
  const fullObjective = (objectiveText(goal) || goal.objective || "").trim();
  const showObjective = Boolean(fullObjective) && !isSameText(fullObjective, displayTitle) && !isSameText(fullObjective, goal.title || "");
  const projectDisplayName = formatProjectName(goal.repository, localProject);

  return (
    <section
      data-testid="approval-goal-detail"
      className={cn("@container min-w-0 break-words rounded-2xl border border-ra-border",
        desktopReview ? "bg-ra-input p-6 shadow-[var(--ra-shadow-1)]" : "bg-ra-base p-5")}
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          {issue ? (
            <p className="text-xs font-medium text-ra-text-tertiary">
              <a href={issue.url} target="_blank" rel="noreferrer" className="hover:text-ra-text focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent">
                目标 · 来自 Issue #{issue.number}
              </a>
            </p>
          ) : null}
          {desktopReview ? (
            <h2 className="flex items-center gap-2 text-lg font-semibold text-ra-text">
              <ReviewIcon aria-hidden className="size-5 text-ra-accent" />
              {desktopDraft ? (editing ? "编辑需求" : "草稿已保存") : "确认本次需求"}
            </h2>
          ) : <h2 className="mt-0.5 text-xl font-semibold text-ra-text" title={goal.title}>{displayTitle}</h2>}
          {goal.local_source && <p className="mt-2 text-sm text-ra-text" data-testid="local-start">
            {goal.local_source.draft_tree ? "继续未完成的草稿，之前的改动也会一起检查。" : "在之前保存的版本上继续修改。"}
            原版本会保留。<span className="ml-2 text-xs text-ra-text-tertiary">版本 {goal.local_source.base_sha.slice(0, 8)}</span>
          </p>}
          {desktopReview ? ((!editing || !desktopDraft) && <div className="mt-3 max-w-[52rem] text-base leading-7 text-ra-text">
            {goal.title && !goal.objective.replace(/\s+/g, " ").startsWith(goal.title.replace(/\.{3}$/, "")) && <p className="font-medium">{displayTitle}</p>}
            <p className="whitespace-pre-wrap">{goal.objective}</p>
          </div>) : showObjective ? (
            <details className="group mt-2">
              <summary className="cursor-pointer list-none focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent [&::-webkit-details-marker]:hidden">
                <p className="ra-measure line-clamp-6 whitespace-pre-line text-sm leading-6 text-ra-text-secondary group-open:line-clamp-none">
                  {fullObjective}
                </p>
                <span className="mt-1 inline-block text-xs text-ra-text-tertiary group-open:hidden">展开全文</span>
              </summary>
            </details>
          ) : null}
        </div>
        <span className="rounded-full bg-ra-light px-2.5 py-1 text-xs text-ra-text-secondary">
          {desktopDraft ? "尚未执行" : STATUS_LABELS[goal.status]}
        </span>
      </div>

      <p
        data-testid="approval-compact-summary"
        className="mt-3 text-xs text-ra-text-secondary"
        title={`${executionModeLabel(goal)} · ${goal.binding_ref || "default"} · ${localProject?.repoDir || goal.repository}`}
      >
        {desktopReview && goal.binding_ref?.startsWith("codex-auto-") ? "本机 Codex" :
          <>{compactExecutorLabel(goal)} · {compactModelLabel(goal)}</>} · {projectDisplayName}
      </p>

      {desktopDraft && !editing && (
        <p className="mt-4 border-t border-ra-border pt-4 text-sm leading-6 text-ra-text-secondary">
          可以关窗，稍后从“目标”继续。生成计划后，还需你确认才会执行。
        </p>
      )}
      <GoalReviewEditor goal={goal} busy={pending} onEditingChange={setEditing}
        draftAction={desktopDraft ? planButton : undefined}
        onConfigurationReady={onConfigurationReady} onSaveConfiguration={onSaveConfiguration} onSavePlan={onSavePlan} />
      {!configurationReady && canPlan && <p className="mt-3 text-sm text-ra-text-secondary">
        {configurationIssue || "暂时无法开始。请确认选好了项目和助手。"}
      </p>}

      <div className={cn(desktopReview && cardStart && !editing && "grid min-w-0 items-start gap-x-6 @min-[48rem]:grid-cols-[minmax(0,1fr)_minmax(19rem,40%)]")}>
        <div className="min-w-0 empty:hidden">
          {goal.status !== "DRAFT" && (
            <div className="mt-6">
              <p className="text-xs font-medium uppercase tracking-[0.16em] text-ra-text-tertiary">
                当前计划
              </p>
              <PlanSteps goal={goal} offlineApp={localProject?.offlineApp} deliveryCheck={localProject?.hasDeliveryCheck ? localProject.validationLabel : undefined} />
            </div>
          )}

          {goal.acceptance_criteria.length > 0 && goal.status !== "DRAFT" && (
            <div className="mt-5">
              <p className="text-xs font-medium uppercase tracking-[0.16em] text-ra-text-tertiary">
                怎么确认做完了
              </p>
              <ul className="mt-2 space-y-2 text-sm text-ra-text-secondary">
                {(goal.uses_default_plan_text ? [
                  "能演示你提出的需求已经实现。",
                  "在本次实际修改的版本上通过相关检查。",
                  "只改允许改的文件，只做你授权的操作。",
                ] : goal.acceptance_criteria).map((criterion) => (
                  <li key={criterion} className="flex gap-2">
                    <span aria-hidden="true">•</span>
                    <span>{criterion}</span>
                  </li>
                ))}
              </ul>
            </div>
          )}

          {error !== null && (
            <p
              role="alert"
              data-testid="approval-error"
              className="mt-5 rounded-xl border border-ra-status-error/20 bg-ra-status-error/5 px-3 py-2 text-sm text-ra-status-error"
            >
              {mutationMessage(error)}
            </p>
          )}
        </div>
        {cardStart && !editing ? <StartCard goal={goal} localFolder={localProject?.offlineApp ? "本机离线小工具" : localProject?.repoDir} /> : null}
      </div>

      <div className="mt-6 flex flex-wrap items-end gap-3 empty:hidden">
        {!desktopDraft && planButton}
        {legacyApproved && (
          <p data-testid="approval-legacy-approved" className="text-sm text-ra-text-secondary">
            这个目标是按旧流程批准的，执行窗口只接受「计划已生成、尚未批准」的目标。
            编辑目标配置并保存后会回到草稿，重新生成计划就能在这里开始执行。
          </p>
        )}
        {!canPlan && !cardStart && !legacyApproved && (
          <p className="text-sm text-ra-text-tertiary">
            当前状态只读；此页面不会对该 Goal 执行新的审批动作。
          </p>
        )}
      </div>
    </section>
  );
}

/**
 * Server-truth continuation surface for Inbox-promoted and other existing Goals.
 * The browser selects a Goal identity; lifecycle state stays owned by TaskStore.
 */
function mutationMessage(error: unknown) {
  if (error instanceof Error) return error.message;
  return "目标操作未完成，请读取最新状态后重试。";
}

export function ApprovalsPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const goalsQuery = useGoals();
  const planMutation = usePlanExistingGoal();
  const configurationMutation = useSaveGoalConfiguration();
  const editPlanMutation = useSaveGoalPlan();

  const pendingGoals = (goalsQuery.data ?? []).filter((goal) =>
    PENDING_STATUSES.has(goal.status),
  );
  const requestedGoalId = searchParams.get("goal") ?? "";
  const selectedGoalId = requestedGoalId || pendingGoals[0]?.id;
  const selectedGoalQuery = useGoal(selectedGoalId);
  // A denied refetch can leave the previous successful response in the query cache.
  const readError = selectedGoalQuery.error;
  const denied = readError instanceof PlatformClientError && (readError.status === 401 || readError.status === 403);
  const invalidSnapshot = useGoalDetailDenied(selectedGoalId);
  const selectedGoal = denied || invalidSnapshot ? undefined : selectedGoalQuery.data;
  /*
   * `#448` §10 — the queue and the detail pane are two different states, and
   * only the combination of "no pending Goal" *and* "no Goal selected" is the
   * genuinely empty one. A deep link (`?goal=…`) to a Goal that already left
   * the queue still owns a right-hand pane with live server state.
   */
  const hasPendingGoals = pendingGoals.length > 0;
  const showPendingSidebar = hasPendingGoals && !requestedGoalId;
  const hasNothingToShow = !hasPendingGoals && !selectedGoalId;
  const { pending, error, beginGoalOperation } = useGoalContinuationState(selectedGoalId);

  const selectGoal = (goalId: string) => {
    setSearchParams({ goal: goalId });
  };

  return (
    <PageSurface data-testid="approvals-page" measureClassName="max-w-[1080px]">
      <PageHeader
        title="审批与继续"
        icon={ShieldCheck}
      />

        {goalsQuery.isLoading && (
          <p className="text-sm text-ra-text-tertiary">正在读取待处理目标…</p>
        )}
        {goalsQuery.error && (
          <ErrorState
            title="待处理目标加载失败"
            error={goalsQuery.error}
            onRetry={() => void goalsQuery.refetch()}
          />
        )}

        {!goalsQuery.isLoading && (goalsQuery.data !== undefined || !goalsQuery.error)
          && (hasNothingToShow ? (
            /*
             * One empty state, not two.
             *
             * The previous layout kept the two-pane grid for an empty queue, so
             * a first-time visitor saw a narrow "0 项" card *and* a large
             * dashed panel instructing them to "选择一个待处理 Goal" — an
             * instruction for an action that was impossible, because there was
             * nothing to select (`#448` §10: normal state stays quiet and must
             * not be dressed up as an exception).
             *
             * The collapse is gated on "nothing pending AND nothing selected":
             * a deep link to a Goal that has already left the queue must keep
             * rendering that Goal's real state (`#448` §9 forbids hiding live
             * server truth), so only the truly empty case is replaced.
             */
            <div
              data-testid="approval-empty"
              className="rounded-2xl border border-dashed border-ra-border px-6 py-12 text-center"
            >
              <ShieldCheck className="mx-auto h-6 w-6 text-ra-text-tertiary" aria-hidden="true" />
              <p className="mt-3 text-sm font-medium text-ra-text">当前没有待处理的目标</p>
              <p className="mx-auto mt-1.5 max-w-md text-sm leading-6 text-ra-text-secondary">
                待生成计划、待确认或需要重新规划的目标会出现在这里。
              </p>
              <div className="mt-5 flex flex-wrap items-center justify-center gap-2">
                <Link to="/goals" className={APPROVAL_ACTION_CLASS}>查看所有目标</Link>
                <Link to="/inbox" className={APPROVAL_SECONDARY_CLASS}>打开想法收件箱</Link>
              </div>
            </div>
          ) : (
          <div
            className={cn(
              "grid min-w-0 grid-cols-1 gap-5",
              showPendingSidebar && "lg:grid-cols-[280px_minmax(0,1fr)]",
            )}
          >
            {showPendingSidebar && (
            <aside className="min-w-0 rounded-2xl border border-ra-border bg-ra-light/20 p-3">
              <div className="flex items-center justify-between px-2 py-1">
                <h2 className="text-sm font-medium text-ra-text">待处理</h2>
                <span className="text-xs text-ra-text-tertiary">
                  {pendingGoals.length} 项
                </span>
              </div>
              <div className="mt-2 space-y-1" data-testid="approval-pending-list">
                {pendingGoals.map((goal) => (
                  <button
                    key={goal.id}
                    type="button"
                    onClick={() => selectGoal(goal.id)}
                    data-testid={`approval-goal-${goal.id}`}
                    className={cn(
                      "w-full rounded-xl px-3 py-3 text-left",
                      selectedGoalId === goal.id
                        ? "bg-ra-light text-ra-text"
                        : "text-ra-text-secondary hover:bg-ra-light/50",
                    )}
                  >
                    <span className="block truncate text-sm font-medium" title={goal.title}>{goalTitle(goal)}</span>
                    <span className="mt-1 block text-xs text-ra-text-tertiary">
                      {STATUS_LABELS[goal.status]}
                    </span>
                  </button>
                ))}
              </div>
            </aside>
            )}

            <div className="min-w-0">
              {!hasPendingGoals && selectedGoalId && (
                <p className="mb-3 text-sm text-ra-text-tertiary">
                  该目标当前不在待处理队列中，下面显示它的最新状态（只读）。
                </p>
              )}
              {(selectedGoalQuery.isLoading || (invalidSnapshot && selectedGoalQuery.isFetching)) && selectedGoalId && (
                <p className="text-sm text-ra-text-tertiary">正在读取目标…</p>
              )}
              {(selectedGoalQuery.error || (invalidSnapshot && !selectedGoalQuery.isFetching)) && (
                <ErrorState
                  title={selectedGoalQuery.error ? "目标详情加载失败" : "请重新读取目标详情"}
                  error={selectedGoalQuery.error}
                  onRetry={() => void selectedGoalQuery.refetch({ cancelRefetch: false })}
                />
              )}
              {selectedGoalQuery.isSuccess && selectedGoal && selectedGoal.id === selectedGoalId && !PENDING_STATUSES.has(selectedGoal.status) &&
                selectedGoal.task_links?.some((link) => link.task_id) && (
                  <Link to={`/?goal=${encodeURIComponent(selectedGoal.id)}`} className={cn(APPROVAL_SECONDARY_CLASS, "mb-3")}>
                    查看执行记录
                  </Link>
                )}
              {selectedGoal && (
                <GoalDetail
                  key={selectedGoal.id}
                  goal={selectedGoal}
                  pending={pending}
                  error={error}
                  onSaveConfiguration={(goal, input) => {
                    if (!beginGoalOperation(goal.id)) return Promise.reject(new Error("此目标仍在处理中，请稍候。"));
                    return configurationMutation.mutateAsync({ goal, input });
                  }}
                  onSavePlan={(goal, input) => {
                    if (!beginGoalOperation(goal.id)) return Promise.reject(new Error("此目标仍在处理中，请稍候。"));
                    return editPlanMutation.mutateAsync({ goal, input });
                  }}
                  onPlan={() => {
                    if (!beginGoalOperation(selectedGoal.id)) return;
                    planMutation.mutate({ goal: selectedGoal });
                  }}
                />
              )}
              {!selectedGoal && !invalidSnapshot && selectedGoalId && !selectedGoalQuery.isLoading && !selectedGoalQuery.error && (
                <div className="rounded-2xl border border-dashed border-ra-border py-16 text-center text-sm text-ra-text-tertiary">
                  无法显示该目标：服务没有返回它的内容。
                </div>
              )}
            </div>
          </div>
          ))}
    </PageSurface>
  );
}
