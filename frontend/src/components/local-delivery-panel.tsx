import { useEffect, useRef, useState } from "react";
import { DeliveryActions } from "@/components/delivery-actions";
import { ContinueVersion } from "@/components/desktop-assistants";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, Copy, FolderGit2, Loader2, XCircle } from "lucide-react";
import { useDeliverLocal } from "@/hooks/use-projects";
import { cn } from "@/lib/cn";
import {
  LOCAL_DELIVERY_ELIGIBLE_STATUSES,
  LocalDeliveryRefusal,
  exportLocalVersion,
  previewLocalApp,
  lastTrialFailure,
  type TrialRow,
  type LocalVersion,
  type VersionRef,
  localProjects,
  type RegisteredProject,
  type LocalDeliveryReceipt,
} from "@/lib/project-client";
import type { Task } from "@/types";

const FAILURE_REASONS: Record<string, string> = {
  app_trial_incomplete: "本次没有保存为可用版本，做好的文件仍在。",
  validation_command_failed: "项目检查没有通过，未保存新版本。请查看下方的失败原因。",
  validation_commands_required: "请回到首页，点“选择本地项目”，重新选中此项目并设置保存前的检查。",
  no_deliverable_changes: "这次任务没有可以保存的改动。",
  worktree_missing: "这台电脑上找不到本次任务使用的项目副本，无法保存。",
  delivery_branch_already_exists: "交付分支已存在且内容不同：请在本地仓库里处理该分支后再交付。",
  delivery_branch_currently_checked_out: "交付分支正被本地仓库检出：切换到其他分支后再交付。",
  protected_or_invalid_delivery_branch: "交付分支名不可用：请在主机上检查分支设置。",
  delivery_identity_changed: "上次交付后任务内容已变化：请刷新任务后重新交付。",
  git_diff_check_failed: "改动没有通过 git diff --check（如行尾空白）：修复后重新执行任务再交付。",
};

function failureText(reason: string): string {
  return FAILURE_REASONS[reason] ?? `交付未完成（${reason || "原因未提供"}）。`;
}

/** Display eligibility only: the host still decides and refuses on its own checks. */
export function localDeliveryEligible(task: Pick<Task, "backendStatus" | "repository">, projects: Array<{ repository: string; mode: string }> | undefined): boolean {
  const repository = task.repository?.trim() ?? "";
  return Boolean(
    repository &&
      task.backendStatus && LOCAL_DELIVERY_ELIGIBLE_STATUSES.has(task.backendStatus) &&
      localProjects(projects).some((project) => project.repository === repository),
  );
}

/**
 * The browser surface cannot open host files safely (the trusted client only
 * forwards Task API requests), so artifact paths are shown for the Owner to
 * open on the host, with a copy affordance where the clipboard is available.
 */
function ArtifactPath({ label, path, testId }: { label: string; path: string; testId: string }) {
  const [copyResult, setCopyResult] = useState<"copying" | "copied" | "failed" | null>(null);
  const copying = useRef(false);
  if (!path) return null;
  const canCopy = typeof navigator !== "undefined" && typeof navigator.clipboard?.writeText === "function";
  const copyPath = async () => {
    if (copying.current) return;
    copying.current = true;
    setCopyResult("copying");
    try {
      await navigator.clipboard.writeText(path);
      setCopyResult("copied");
    } catch {
      setCopyResult("failed");
    } finally {
      copying.current = false;
    }
  };
  return (
    <div className="flex min-w-0 items-start gap-2" data-testid={testId}>
      <dt className="shrink-0 text-ra-text-tertiary">{label}：</dt>
      <dd className="min-w-0 flex-1 break-all font-mono text-ra-text-secondary">
        <span className="select-text">{path}</span>
        <span role="status" className="block break-normal font-sans">
          {!canCopy || copyResult === "failed" ? `无法自动复制${label}路径，请选中路径手动复制。`
            : copyResult === "copied" ? `已复制${label}路径。`
            : copyResult === "copying" ? `正在复制${label}路径…` : null}
        </span>
      </dd>
      {canCopy ? (
        <button
          type="button"
          aria-label={`复制${label}路径`}
          onClick={() => void copyPath()}
          className="inline-flex min-h-6 min-w-6 shrink-0 items-center justify-center rounded text-ra-text-tertiary hover:bg-ra-tertiary hover:text-ra-text focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
        >
          <Copy className="h-3.5 w-3.5" aria-hidden="true" />
        </button>
      ) : null}
    </div>
  );
}

export function VersionActions({ receipt, view = "detail", canTry = true, offline = false }: {
  receipt: VersionRef;
  view?: "detail" | "current" | "older" | "original" | "goal";
  canTry?: boolean;
  offline?: boolean;
}) {
  const [editing, setEditing] = useState(false);
  const preview = useMutation({ mutationFn: () => previewLocalApp(receipt), retry: false });
  const save = useMutation({
    mutationFn: (version: LocalVersion) => exportLocalVersion(receipt, version),
    retry: false,
  });
  const result = save.data;
  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap items-center gap-2">
        {canTry && (view === "current" || view === "detail" || ((view === "goal" || view === "older") && offline)) && <button type="button" className="min-h-9 rounded-lg bg-ra-accent px-3 text-sm font-medium text-ra-base disabled:opacity-50"
          disabled={save.isPending || preview.isPending} onClick={event => {
            if (event.detail > 1) return;
            if (offline) preview.mutate();
            else save.mutate("try");
          }}>
          {preview.isPending ? "正在打开…" : view === "goal" || view === "older" ? "打开这版试用" : "打开试用"}</button>}
        {view !== "original" && view !== "goal" && <button type="button" aria-expanded={editing} className="min-h-9 rounded-lg border border-ra-border px-3 text-sm text-ra-text hover:bg-ra-light"
          onClick={() => setEditing(!editing)}>{editing ? "收起" : view === "older" ? "从这版继续改" : "在这个版本上继续改"}</button>}
        {view !== "goal" && (["saved", "original"] as const).filter(version =>
          view === "detail" ? version === "saved" || !receipt.firstVersion : (view === "original" ? version === "original" : version === "saved")).map(version => (
          <button key={version} type="button" disabled={save.isPending} onClick={() => save.mutate(version)}
            className={cn("min-h-9 rounded-lg px-3 text-sm focus-visible:outline-2 focus-visible:outline-offset-2 disabled:opacity-50",
              "text-ra-text-secondary hover:bg-ra-tertiary")}>
            {view === "older" ? "取回这版" : view === "original" ? "取回原版" : version === "saved" ? "取出新版" : "取回改动前的版本"}
          </button>
        ))}
      </div>
      {preview.isError && <p role="alert" className="text-sm text-ra-status-error">{view === "goal" ? "未能确认打开结果，请先查看试用窗口或版本详情。" : "打开失败，请重新打开桌面程序，或取出新版后查看。"}</p>}
      {preview.isSuccess && <p role="status" className="text-sm">{view === "goal" ? "已在离线窗口打开本次保存版。" : "已在独立的离线窗口打开。试用后回到这里继续修改。"}</p>}
      {save.isError ? <p role="alert" className="text-sm text-ra-status-error">{save.error.message}</p> : (
        <div role="status" className="break-all leading-5 text-ra-text-secondary">
          {save.isPending ? (save.variables === "try" ? "请在电脑上确认是否运行这个项目。" : "请在系统窗口选择位置，等待复制完成。")
            : result?.version === "try" ? <>已启动「{result.launcher}」。试用的是单独的副本。</>
            : result ? <>
            <p>{view === "older" ? "这个版本" : result.version === "saved" ? "新版" : "原版"}{result.opened ? "文件夹已打开" : "已取出，请打开文件夹"} · {result.folder}</p>
            {result.launcher && <p>如果你信任这个项目，可以双击「{result.launcher}」试用。</p>}
          </> : save.isSuccess ? "已取消，不会覆盖原文件。" : view === "detail" && !offline ? "试用前会请你确认。取出文件时会新建文件夹，不会覆盖原项目。" : null}
        </div>
      )}
      {editing && <ContinueVersion taskId={receipt.taskId} repository={receipt.repository} />}
    </div>
  );
}

export function TrialReport({ rows }: { rows: TrialRow[] }) {
  if (!rows.length) return null;
  const failed = rows.filter(row => row.state === "failed");
  const untested = rows.filter(row => row.state === "untested");
  const passed = rows.filter(row => row.state === "passed");
  return (
    <section aria-label="自动试用结果" className="my-3 space-y-2 border-y border-ra-border/70 py-3 text-sm">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 font-medium">
        <h3 className="text-ra-text">自动试用</h3>
        <span className="text-ra-status-success">通过 {passed.length} 项</span>
        <span className={failed.length ? "text-ra-status-error" : "text-ra-text-secondary"}>有问题 {failed.length} 项</span>
        <span className="text-ra-text-secondary">未测 {untested.length} 项</span>
      </div>
      {[...failed, ...untested].map((row, index) => (
        <p key={index} className="break-words leading-5 text-ra-text-secondary">
          <strong className={cn("mr-2 font-medium", row.state === "failed" ? "text-ra-status-error" : "text-ra-text")}>
            {row.state === "failed" ? "有问题" : "未测"} · {row.name}
          </strong>{row.detail}
        </p>
      ))}
      {passed.length > 0 && <details>
        <summary className="cursor-pointer text-xs text-ra-text-secondary">查看通过的项目</summary>
        <ul className="mt-2 space-y-1.5">
          {passed.map((row, index) => <li key={index} className="flex gap-2">
            <CheckCircle2 aria-hidden className="mt-0.5 size-4 shrink-0 text-ra-status-success" />
            <span className="break-words text-ra-text-secondary"><span className="mr-2 text-ra-text">{row.name}</span>{row.detail}</span>
          </li>)}
        </ul>
      </details>}
    </section>
  );
}

function DeliveryReceipt({ receipt, canExport, offline }: {
  receipt: LocalDeliveryReceipt; canExport: boolean; offline: boolean;
}) {
  const delivered = receipt.status === "DELIVERED";
  const trials = receipt.validations.flatMap(check => check.trials ?? []);
  const checksPassed = receipt.validations.length > 0 && receipt.validations.every(check => check.returncode === 0);
  return (
    <div data-testid="local-delivery-receipt" data-status={receipt.status} className="mt-2 space-y-2 text-xs">
      <p
        role={delivered ? "status" : "alert"}
        className={cn("flex items-start gap-1.5 text-sm", delivered ? "text-ra-status-running" : "text-ra-status-error")}
      >
        {delivered
          ? <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
          : <XCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />}
        <span title={receipt.reason}>
          {delivered ? receipt.firstVersion ? "小工具已保存在本机。" : "新版本已单独保存在本机，原版本仍保留。" : failureText(receipt.reason)}
        </span>
      </p>
      <TrialReport rows={trials} />
      {delivered && !trials.length && <p className="text-sm" data-testid="local-save-check">
        {checksPassed ? offline ? "页面结构和脚本语法检查通过。" : "保存前的项目检查已通过。" : receipt.validations.length ? "保存记录中有未通过的检查，请查看详情。" : "保存记录中没有项目检查结果。"}
        {offline ? "请试用后确认功能是否符合要求。" : "打开原文件夹时，看到的可能仍是旧版本。"}
      </p>}
      {delivered && canExport && <VersionActions key={receipt.commitSha} receipt={receipt} offline={offline} />}
      <details key={receipt.status} open={!trials.length && (!delivered || !checksPassed)} className="space-y-2">
        <summary className="min-h-6 cursor-pointer text-sm">查看保存位置、改动文件和检查记录</summary>
        <dl className="space-y-1">
          {receipt.branch ? (
            <div className="flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-1" data-testid="local-delivery-branch">
              <dt className="text-ra-text-tertiary">分支：</dt>
              <dd className="min-w-0 max-w-full break-all font-mono text-ra-text-secondary">{receipt.branch}</dd>
              {receipt.commitSha ? <dd className="font-mono text-ra-text-tertiary">{receipt.commitSha.slice(0, 8)}</dd> : null}
            </div>
          ) : null}
          {receipt.changedFiles.length ? (
            <div className="flex items-baseline gap-2">
              <dt className="shrink-0 text-ra-text-tertiary">变更文件（{receipt.changedFiles.length}）</dt>
              <dd className="min-w-0 break-all text-ra-text-secondary">{receipt.changedFiles.join("、")}</dd>
            </div>
          ) : null}
          {/* Remount on receipt identity changes: an old asynchronous copy must not update a new row. */}
          <ArtifactPath key={JSON.stringify([receipt.taskId, receipt.commitSha, "patch", receipt.patchPath])}
            label="补丁" path={receipt.patchPath} testId="local-delivery-patch-path" />
          <ArtifactPath key={JSON.stringify([receipt.taskId, receipt.commitSha, "manifest", receipt.manifestPath])}
            label="交付清单" path={receipt.manifestPath} testId="local-delivery-manifest-path" />
        </dl>
        {receipt.patchPath || receipt.manifestPath ? (
          <p data-testid="local-delivery-open-hint" className="text-ra-text-tertiary">
            复制路径（也可选中后手动复制），在这台电脑的文件管理器或编辑器中打开。
          </p>
        ) : null}
        {receipt.validations.length ? (
          <ul data-testid="local-delivery-validations" aria-label="交付校验" className="space-y-1">
            {receipt.validations.map((validation, index) => {
              const passed = validation.returncode === 0;
              return (
                <li key={`${index}-${validation.command.join(" ")}`} data-testid={`local-delivery-validation-${index}`} className="space-y-0.5">
                  <p className={cn(passed ? "text-ra-text-secondary" : "text-ra-status-error")}>
                    {passed ? "通过" : `失败（退出码 ${validation.returncode}）`} ·{" "}
                    <code className="font-mono">{validation.command.join(" ")}</code> · {validation.durationMs} 毫秒
                  </p>
                  {validation.stdoutExcerpt || validation.stderrExcerpt ? (
                    <pre className="max-h-40 overflow-auto whitespace-pre-wrap rounded border border-ra-border bg-ra-base p-2 font-mono text-ra-text-tertiary">
                      {passed ? validation.stdoutExcerpt || validation.stderrExcerpt : validation.stderrExcerpt || validation.stdoutExcerpt}
                    </pre>
                  ) : null}
                </li>
              );
            })}
          </ul>
        ) : null}
      </details>
    </div>
  );
}

export function LocalDeliveryPanel({ task, projects, saved, eligible, canExport }: {
  canExport: boolean;
  task: Task;
  projects?: RegisteredProject[];
  saved: LocalDeliveryReceipt | null;
  eligible: boolean;
}) {
  const delivery = useDeliverLocal();
  const sending = useRef(false);
  const queryClient = useQueryClient();
  const receipt = saved ?? delivery.data;
  const error = delivery.error;
  const previous = !receipt && !delivery.isPending ? lastTrialFailure(task) : [];
  const outcomeUnknown = Boolean(error) && !receipt && (
    !(error instanceof LocalDeliveryRefusal)
    || [408, 502, 503, 504].includes(error.status) || error.code === "local_delivery_in_progress"
  );
  useEffect(() => {
    if (!outcomeUnknown) return;
    const interval = window.setInterval(() => {
      void queryClient.invalidateQueries({ queryKey: ["tasks", task.id] }, { cancelRefetch: false });
    }, 4000);
    return () => window.clearInterval(interval);
  }, [outcomeUnknown, queryClient, task.id]);
  if (!eligible && !saved) return null;
  const project = localProjects(projects).find((entry) => entry.repository === task.repository);
  return (
    <section data-testid="task-local-delivery" aria-label="交付到本地" className="rounded-lg border border-ra-border bg-ra-tertiary/30 px-3 py-2">
      <div className="flex flex-wrap items-center gap-2">
        {eligible && !saved && delivery.data?.status !== "DELIVERED" ? (
          <DeliveryActions key={task.id} taskId={task.id} repository={task.repository ?? ""} saving={delivery.isPending} unknown={outcomeUnknown}>
            <button
              type="button"
              data-testid="task-local-delivery-action"
              disabled={delivery.isPending}
              onClick={() => {
                if (sending.current) return;
                sending.current = true;
                delivery.mutate({ taskId: task.id, repository: task.repository ?? "" }, {
                  onSettled: () => { sending.current = false; },
                });
              }}
              className={cn(
                "inline-flex items-center gap-2 rounded-md border border-ra-border px-3 py-1.5 text-sm font-medium text-ra-text",
                "hover:bg-ra-tertiary disabled:cursor-not-allowed disabled:opacity-50",
                "focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent",
              )}
            >
              {delivery.isPending
                ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                : <FolderGit2 className="h-4 w-4" aria-hidden="true" />}
              {delivery.isPending ? (project?.offlineApp ? "正在后台打开网页并试用…" : "正在检查并保存…")
                : "检查并保存到本机"}
            </button>
            {!delivery.data && !delivery.isPending && !previous.length ? (
              <p className="mt-1 text-xs text-ra-text-tertiary">{project?.offlineApp
                ? "保存前会在后台打开网页，用示例试一遍。发现问题会保留文件，暂不替换可用版本。"
                : "将在这台电脑上运行项目检查，通过后单独保存新版本。"}</p>
            ) : null}
          </DeliveryActions>
        ) : null}
        {(!saved || !project?.offlineApp) &&
          <span className="min-w-0 truncate text-xs text-ra-text-tertiary" title={task.repository}>
            {project?.offlineApp ? "本机离线小工具" : project?.repoDir || task.repository}
          </span>}
      </div>
      {!!previous.length && project?.offlineApp && <>
        <p className="mt-2 text-sm">上次没有保存为可用版本，做好的文件仍在。</p>
        <TrialReport rows={previous} />
      </>}
      {outcomeUnknown ? (
        <p role="status" data-testid="local-delivery-pending-receipt" className="mt-2 text-sm text-ra-status-warning">
          还没收到保存结果，正在自动查询。请先查看任务记录，避免重复保存。
        </p>
      ) : null}
      {error && !outcomeUnknown && !saved ? (
        <p role="alert" data-testid="local-delivery-error" className="mt-2 text-sm text-ra-status-error">
          {error.message}
        </p>
      ) : null}
      {receipt ? <DeliveryReceipt receipt={receipt} canExport={canExport} offline={Boolean(project?.offlineApp)} /> : null}
    </section>
  );
}
