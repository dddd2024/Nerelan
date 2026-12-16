import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, Copy, FolderGit2, Loader2, XCircle } from "lucide-react";
import { useDeliverLocal, useRegisteredProjects } from "@/hooks/use-projects";
import { cn } from "@/lib/cn";
import {
  LOCAL_DELIVERY_ELIGIBLE_STATUSES,
  LocalDeliveryRefusal,
  localProjects,
  savedLocalDelivery,
  type LocalDeliveryReceipt,
} from "@/lib/project-client";
import type { Task } from "@/types";

const FAILURE_REASONS: Record<string, string> = {
  validation_command_failed: "主机登记的校验命令没有通过：查看下方校验输出，修复后重新执行任务再交付。",
  validation_commands_required: "主机没有为这个项目登记校验命令：请在主机的项目登记里配置后再交付。",
  no_deliverable_changes: "任务工作区里没有可交付的改动。",
  worktree_missing: "主机上已找不到这个任务的工作区，无法交付。",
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
  const [copyResult, setCopyResult] = useState<"copied" | "failed" | null>(null);
  const copying = useRef(false);
  if (!path) return null;
  const canCopy = typeof navigator !== "undefined" && Boolean(navigator.clipboard);
  const copyPath = async () => {
    if (copying.current) return;
    copying.current = true;
    setCopyResult(null);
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
          {copyResult === "copied" ? `已复制${label}路径。`
            : copyResult === "failed" ? `无法自动复制${label}路径，请选中路径手动复制。` : null}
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

function DeliveryReceipt({ receipt }: { receipt: LocalDeliveryReceipt }) {
  const delivered = receipt.status === "DELIVERED";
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
          {delivered ? "已交付到本地仓库的新分支，可在本地审查后合并。" : failureText(receipt.reason)}
        </span>
      </p>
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
            <dt className="text-ra-text-tertiary">变更文件：</dt>
            <dd className="text-ra-text-secondary">{receipt.changedFiles.length} 个</dd>
          </div>
        ) : null}
        <ArtifactPath key={`patch:${receipt.patchPath}`} label="补丁" path={receipt.patchPath} testId="local-delivery-patch-path" />
        <ArtifactPath key={`manifest:${receipt.manifestPath}`} label="交付清单" path={receipt.manifestPath} testId="local-delivery-manifest-path" />
      </dl>
      {receipt.patchPath || receipt.manifestPath ? (
        <p data-testid="local-delivery-open-hint" className="text-ra-text-tertiary">
          复制或手动选中路径，在主机的文件管理器或编辑器中打开。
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
                {!passed && (validation.stderrExcerpt || validation.stdoutExcerpt) ? (
                  <pre className="max-h-40 overflow-auto whitespace-pre-wrap rounded border border-ra-border bg-ra-base p-2 font-mono text-ra-text-tertiary">
                    {validation.stderrExcerpt || validation.stdoutExcerpt}
                  </pre>
                ) : null}
              </li>
            );
          })}
        </ul>
      ) : null}
    </div>
  );
}

export function LocalDeliveryPanel({ task }: { task: Task }) {
  return <TaskLocalDelivery key={task.id} task={task} />;
}

function TaskLocalDelivery({ task }: { task: Task }) {
  const projectsQuery = useRegisteredProjects();
  const delivery = useDeliverLocal();
  const queryClient = useQueryClient();
  const saved = savedLocalDelivery(task);
  const receipt = saved ?? delivery.data;
  const error = delivery.error;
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
  const eligible = localDeliveryEligible(task, projectsQuery.data);
  if (!eligible && !saved) return null;
  const project = localProjects(projectsQuery.data).find((entry) => entry.repository === task.repository);
  return (
    <section data-testid="task-local-delivery" aria-label="交付到本地" className="rounded-lg border border-ra-border bg-ra-tertiary/30 px-3 py-2">
      <div className="flex flex-wrap items-center gap-2">
        {eligible && !saved && delivery.data?.status !== "DELIVERED" ? <button
          type="button"
          data-testid="task-local-delivery-action"
          disabled={delivery.isPending}
          onClick={() => delivery.mutate({ taskId: task.id, repository: task.repository ?? "" })}
          className={cn(
            "inline-flex items-center gap-2 rounded-md border border-ra-border px-3 py-1.5 text-sm font-medium text-ra-text",
            "hover:bg-ra-tertiary disabled:cursor-not-allowed disabled:opacity-50",
            "focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent",
          )}
        >
          {delivery.isPending
            ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
            : <FolderGit2 className="h-4 w-4" aria-hidden="true" />}
          {delivery.isPending ? "正在交付到本地…" : outcomeUnknown ? "重试交付" : "交付到本地仓库"}
        </button> : null}
        <span className="min-w-0 truncate text-xs text-ra-text-tertiary" title={project?.repoDir}>
          {task.repository}{project?.repoDir ? ` · ${project.repoDir}` : ""}
        </span>
      </div>
      {eligible && !saved && !delivery.data ? (
        <p className="mt-1 text-xs text-ra-text-tertiary">主机校验通过后会创建本地交付分支。</p>
      ) : null}
      {outcomeUnknown ? (
        <p role="status" data-testid="local-delivery-pending-receipt" className="mt-2 text-sm text-ra-status-warning">
          主机尚未确认交付结果。此处会刷新任务收据。
        </p>
      ) : null}
      {error && !outcomeUnknown && !saved ? (
        <p role="alert" data-testid="local-delivery-error" className="mt-2 text-sm text-ra-status-error">
          {error.message}
        </p>
      ) : null}
      {receipt ? <DeliveryReceipt receipt={receipt} /> : null}
    </section>
  );
}
