import { useLayoutEffect, useRef, useState } from "react";
import { Link } from "react-router";
import {
  BarChart2,
  ChevronRight,
  ExternalLink,
  FileCode2,
  ArrowLeft,
  History,
  GitBranch,
  GitPullRequest,
  ShieldCheck,
} from "lucide-react";
import { ActivityStream } from "@/components/activity-stream";
import { DiffViewer } from "@/components/diff-viewer";
import { FunctionalValidationView } from "@/components/functional-validation";
import { normalizeFunctionalValidation, functionalStatusLabel } from "@/lib/functional-validation";
import { uiLocale } from "@/lib/ui-locale";
import "./task-review-bench.css";
import { CustomPolicyEditor } from "@/components/custom-policy-editor";
import { ErrorState } from "@/components/error-state";
import { EvidencePanel } from "@/components/evidence-panel";
import { LoadingState } from "@/components/loading-state";
import { LocalDeliveryPanel } from "@/components/local-delivery-panel";
import { PermissionsPanel } from "@/components/permissions-panel";
import { usePlatformStatus } from "@/hooks/use-platform";
import { usePublishTask } from "@/hooks/use-task";
import { cn } from "@/lib/cn";
import { displayObjective, displayTitle } from "@/lib/display-title";
import { taskBlockerCopy, taskActionCopy } from "@/lib/task-status-copy";
import { runtimeMessage } from "@/lib/runtime-labels";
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

import type { ChangedFile } from "@/types";

type Pane = "changes" | "evidence" | "activity" | "authority";
const PANES = [
  { id: "changes", zh: "改动", en: "Changes", Icon: GitBranch },
  { id: "evidence", zh: "检查与证据", en: "Checks", Icon: BarChart2 },
  { id: "activity", zh: "执行记录", en: "Activity", Icon: History },
  { id: "authority", zh: "授权", en: "Access", Icon: ShieldCheck },
] as const;

export function TaskDetail(props: TaskDetailProps) {
  return <TaskReviewBench key={props.task?.id ?? ""} {...props} />;
}
function TaskReviewBench({ task, isLoading, isError, error }: TaskDetailProps) {
  const [selected, setSelected] = useState<Pane | null>(null);
  const [policyOpen, setPolicyOpen] = useState(false);
  const [editorPolicy, setEditorPolicy] = useState<PolicyContract | null>(null);
  const editRef = useRef<HTMLButtonElement>(null);
  const scrollHost = useRef<HTMLElement>(null);
  const scrollByPane = useRef<Partial<Record<Pane, number>>>({});
  const ready = task?.state === "READY_FOR_HUMAN";
  const blocked = Boolean(task && ["BLOCKED_EXTERNAL", "REWORK_REQUIRED", "FAILED_TERMINAL", "WAITING_FOR_OWNER"].includes(task.state));
  const proof = normalizeFunctionalValidation(task?.functionalValidation, task?.executor);
  const hasFunctionalDetails = proof.status !== "UNVERIFIED" ||
    Boolean(proof.checks?.length || proof.reason || proof.contract_digest || proof.result_digest || proof.run_id);
  const hasChecks = Boolean(task?.evidence.length || hasFunctionalDetails);
  const pane: Pane = selected ?? (ready && task?.changes.some((file) => Boolean(file.path))
    ? "changes" : blocked && hasChecks ? "evidence" : "activity");
  useLayoutEffect(() => {
    // The scroll container is shared, but each panel is a separate reading location.
    if (scrollHost.current) scrollHost.current.scrollTop = scrollByPane.current[pane] ?? 0;
  }, [pane]);
  const platformStatus = usePlatformStatus();
  const publication = usePublishTask(task?.id ?? "");
  const publishInFlight = useRef(false);
  const locale = uiLocale();
  const en = locale === "en";
  const t = (zh: string, english: string) => en ? english : zh;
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
  const lastPublishError = !displayTask.draftPr ? displayTask.draftPublicationFailure : undefined;
  const publishError = !displayTask.draftPr && publication.isError;
  const actionLabel = publication.isPending ? t("正在发布草稿 PR…", "Publishing draft PR…")
    : lastPublishError || publishError ? t("重试发布草稿 PR", "Retry draft PR") : t("发布草稿 PR", "Publish draft PR");
  const publishDetails = publishError && publication.error instanceof Error
    ? publication.error.message : lastPublishError?.classification;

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


  const head = displayTask.draftPr?.headSha ?? "";
  const recordedHead = /^[0-9a-f]{40}$/i.test(head) ? head.toLowerCase() : "";
  const reviewDiffUrl = githubPrFilesUrl(displayTask.draftPr, displayTask.repository);
  const stale = Boolean(proof.verified && displayTask.draftPr && proof.head !== recordedHead);
  const failed = displayTask.testStatus === "FAIL" || proof.status === "FAILED";
  const verification = failed ? t("测试未通过", "Tests failed") : stale ? t("测试未与此 PR 版本核对", "Tests not verified for this PR revision")
    : ready && proof.verified ? t("功能测试通过", "Functional tests passed") : proof.status === "FIXTURE_VERIFIED"
      ? functionalStatusLabel(proof.status, locale) : ready ? t("功能尚未验证", "Functional tests not verified") : "";
  const failure = displayTask.failureClassification ? runtimeMessage(displayTask.failureClassification) : undefined;
  const reason = blocked ? (!en && failure?.nextStep ? failure.label
    : displayTask.blocker ? taskBlockerCopy(displayTask.blocker, locale) : "") : "";
  const next = blocked ? (displayTask.nextAction ? taskActionCopy(displayTask.nextAction, locale) : !en ? failure?.nextStep : "") : "";
  const tab = (id: Pane, moveFocus = true) => {
    if (pane !== id && scrollHost.current) {
      scrollByPane.current[pane] = scrollHost.current.scrollTop;
    }
    setSelected(id);
    if (moveFocus) {
      requestAnimationFrame(() => document.getElementById("bench-tab-" + id)?.focus({ preventScroll: true }));
    }
  };

  return <main data-testid="task-detail" className="review-bench" ref={scrollHost}>
    <div className="bench-page">
      <header data-testid="task-detail-header">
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

        <div className="bench-title-row"><h1>{displayTitle(displayTask.title)}</h1>
      {displayTask.draftPr ? (
        <div
          data-testid="task-draft-pr"
          className="bench-pr"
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
          {recordedHead && <span className="text-xs text-ra-text-secondary" title={head} data-testid="task-draft-pr-version">
            {t("记录版本", "Recorded revision")} <code>{recordedHead.slice(0, 8)}</code>
          </span>}
        </div>
      ) : canPublish ? (
        <div className="flex items-center gap-2" data-testid="task-publication-action">
          <button
            type="button"
            disabled={publication.isPending}
            onClick={() => {
              if (!canPublish || !activeWindow || publishInFlight.current) return;
              publishInFlight.current = true;
              void publication.mutateAsync({
                windowId: activeWindow.id,
                title: displayTask.title,
                allowedPaths: changedPaths,
              }).catch(() => undefined).finally(() => { publishInFlight.current = false; });
            }}
            className={cn(
              "inline-flex items-center gap-2 rounded-md border border-ra-border px-3 py-1.5 text-sm font-medium text-ra-text",
              "hover:bg-ra-tertiary disabled:cursor-not-allowed disabled:opacity-50",
              "focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent",
            )}
          >
            <GitPullRequest className="h-4 w-4" aria-hidden="true" />
            {actionLabel}
          </button>
        </div>
      ) : null}



        </div>
        <div className="bench-status" data-testid="task-level-one-meta">
          <span className={blocked ? "bench-blocked" : ready ? "bench-ready" : ""}><i aria-hidden="true"/>{en ? ({ READY_FOR_HUMAN: "Waiting for review", RUNNING: "Running", BLOCKED_EXTERNAL: "Blocked", REWORK_REQUIRED: "Needs rework", FAILED_TERMINAL: "Failed", WAITING_FOR_OWNER: "Waiting for the owner" })[displayTask.state] : state.label}</span>
          {verification && (hasChecks
            ? <button type="button" onClick={() => tab("evidence")} data-testid="work-verification">{verification}</button>
            : <small className="text-[13px] text-ra-text-secondary" data-testid="work-verification">{verification}</small>)}
        </div>
        {reason || next ? <div className="bench-reason">
          {reason && <p title={displayTask.blocker || displayTask.failureClassification}>{reason}</p>}{next && next !== reason && <p>{next}</p>}
        </div> : null}
        {(lastPublishError || publishError) && (
          <div className="mt-2 text-sm" data-testid="task-publication-feedback">
            <p role="alert" className="font-medium text-ra-status-error">
              {publishError ? t("发布草稿 PR 失败", "Could not publish draft PR")
                : t("上次发布草稿 PR 失败", "The last draft PR publication failed")}
            </p>
            {publishDetails && <details className="mt-0.5 text-xs text-ra-text-secondary">
              <summary className="min-h-6 w-fit cursor-pointer py-1">{t("错误详情", "Error details")}</summary>
              <code className="break-all">{publishDetails}</code>
            </details>}
          </div>
        )}
        <LocalDeliveryPanel task={displayTask} />
      </header>
      <div role="tablist" aria-label={t("任务工作区", "Task workspace")} className="bench-tabs">
        {PANES.map(({id,zh,en:english,Icon},i) => <button type="button" key={id} id={"bench-tab-" + id}
          role="tab" tabIndex={pane === id ? 0 : -1} aria-selected={pane === id} aria-controls={"bench-panel-" + id}
          onClick={() => tab(id, false)} onKeyDown={(event) => {
            const n = PANES.length;
            const at = event.key === "Home" ? 0 : event.key === "End" ? n - 1
              : event.key === "ArrowLeft" ? (i + n - 1) % n : event.key === "ArrowRight" ? (i + 1) % n : -1;
            if (at >= 0) { event.preventDefault(); tab(PANES[at].id); }
          }}><Icon size={16} aria-hidden="true" />{t(zh,english)}</button>)}
      </div>
      {PANES.map(({id}) => <section key={id} role="tabpanel" className="bench-content" id={"bench-panel-" + id} hidden={id !== pane}
        aria-labelledby={"bench-tab-" + id}>
        {id === "changes" ? <ReviewFiles files={displayTask.changes} en={en} reviewDiffUrl={reviewDiffUrl} />
        : id === "evidence" ? <>
          {hasFunctionalDetails && displayTask.functionalValidation && <details className="bench-meta">
            <summary>{stale ? t("旧版本测试", "Tests from earlier revision") : t("功能测试详情", "Functional test details")}</summary>
            <FunctionalValidationView evidence={displayTask.functionalValidation} executor={displayTask.executor} locale={locale} />
          </details>}
          {(displayTask.evidence.length > 0 || !hasFunctionalDetails) && <EvidencePanel evidence={displayTask.evidence} revealFirstFailure />}
        </> : id === "activity" ? <><ActivityStream events={displayTask.activity} showAllOnOpen />{threadSummary}</>
          : <><div className="bench-permission"><span>{risk.label} · {authorityStatusLabel(displayTask.authorityStatus)}</span>
              <button type="button" className="bench-pr" ref={editRef} onClick={() => {
                setEditorPolicy(profileToPolicy(displayTask.permissionProfile)); setPolicyOpen(true);
              }}>{t("编辑权限", "Edit permissions")}</button></div>
            <PermissionsPanel policy={policy}/></>}
      </section>)}
    </div>
    {policyOpen && <CustomPolicyEditor open policy={editorPolicy ?? policy} onChange={setEditorPolicy} onClose={() => {
      setPolicyOpen(false);
      requestAnimationFrame(() => editRef.current?.focus());
    }}/>}
  </main>;
}

/** A publication receipt identifies a PR; it does not tell us its current status. */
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

function ReviewFiles({ files, en, reviewDiffUrl }: {
  files: ChangedFile[];
  en: boolean;
  reviewDiffUrl?: string;
}) {
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [query, setQuery] = useState("");
  const firstDiff = files.findIndex((file) => Boolean(file.diff?.trim()));
  if (files.length === 0) return <p className="bench-empty" data-testid="changes-empty">{en ? "No file changes recorded." : "暂无文件改动。"}</p>;
  const term = query.trim().toLowerCase();
  const visible = files.map((file, index) => ({ file, index })).filter(({ file }) =>
    !term || file.path.toLowerCase().includes(term),
  );
  const plus = files.reduce((sum, file) => sum + file.additions, 0);
  const minus = files.reduce((sum, file) => sum + file.deletions, 0);
  const count = term
    ? en ? `${visible.length} of ${files.length} changed files` : `${visible.length} / ${files.length} 个文件`
    : en ? files.length + (files.length === 1 ? " changed file" : " changed files") : files.length + " 个文件有改动";
  return <div data-testid="changes-panel">
    <div className="bench-file-tools">
      <div className="bench-totals"><h2 aria-live="polite">{count}</h2>
        {!term && plus > 0 && <span className="text-ra-status-success">+{plus}</span>}
        {!term && minus > 0 && <span className="text-ra-status-error">−{minus}</span>}
      </div>
      {(files.length > 8 || query) && <input className="bench-file-filter" type="search"
        aria-label={en ? "Filter changed files" : "筛选变更文件"}
        placeholder={en ? "Filter by name or path" : "按文件名或路径筛选"}
        value={query} onChange={(event) => setQuery(event.currentTarget.value)} />}
    </div>
    {firstDiff < 0 && <p className="bench-file-note" data-testid="changes-metadata-only">
      {en ? "Only the changed file list is available." : "当前只收到变更文件清单。"}
      {reviewDiffUrl && <>{" "}
        <a href={reviewDiffUrl} target="_blank" rel="noreferrer"
          className="inline-flex min-h-6 items-center gap-1 text-ra-accent underline-offset-2 hover:underline">
          {en ? "View diff on GitHub" : "在 GitHub 查看差异"}
          <ExternalLink size={13} aria-hidden="true" />
        </a>
      </>}
    </p>}
    {visible.length === 0 ? <p className="bench-empty">{en ? "No files match the filter." : "没有匹配的文件。"}</p>
      : <div className="bench-files">{visible.map(({ file, index: i }) => {
      const hasDiff = Boolean(file.diff?.trim());
      const open = hasDiff && (expanded[file.path] ?? i === firstDiff);
      const testId = "changes-file-" + file.path;
      const row = <>
        {hasDiff ? <ChevronRight size={16} aria-hidden="true" /> : <FileCode2 size={16} aria-hidden="true" />}
        <code>{file.path}</code>
        {!hasDiff && firstDiff !== -1 && <span className="text-ra-text-tertiary">{en ? "Diff unavailable" : "差异未提供"}</span>}
        {file.additions > 0 && <span className="text-ra-status-success">+{file.additions}</span>}
        {file.deletions > 0 && <span className="text-ra-status-error">−{file.deletions}</span>}
      </>;
      return <div key={file.path + ":" + i}>
        {hasDiff ? <>
          <button type="button" aria-expanded={open} aria-controls={"bench-diff-" + i} data-testid={testId}
            className="bench-file" onClick={() => setExpanded((prior) => ({...prior,[file.path]: !open}))}>
            {row}
          </button>
          <div id={"bench-diff-" + i} hidden={!open}>{open && <DiffViewer diff={file.diff} className="bench-diff" />}</div>
        </> : <div data-testid={testId} className="bench-file bench-file-static">{row}</div>}
      </div>;
    })}</div>}
  </div>;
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
