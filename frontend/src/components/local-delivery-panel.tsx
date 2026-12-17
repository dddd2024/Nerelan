import { useEffect, useState } from "react";
import { useNavigate } from "react-router";
import { useCreateGoalDraft } from "@/hooks/use-platform";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, Copy, FolderGit2, Loader2, XCircle } from "lucide-react";
import { useDeliverLocal } from "@/hooks/use-projects";
import { cn } from "@/lib/cn";
import {
  LOCAL_DELIVERY_ELIGIBLE_STATUSES,
  LocalDeliveryRefusal,
  exportLocalVersion,
  previewLocalApp,
  type LocalVersion,
  localProjects,
  type RegisteredProject,
  type LocalDeliveryReceipt,
} from "@/lib/project-client";
import type { Task } from "@/types";

const FAILURE_REASONS: Record<string, string> = {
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
  if (!path) return null;
  const canCopy = typeof navigator !== "undefined" && Boolean(navigator.clipboard);
  return (
    <div className="flex min-w-0 items-start gap-2" data-testid={testId}>
      <dt className="shrink-0 text-ra-text-tertiary">{label}：</dt>
      <dd className="min-w-0 flex-1 break-all font-mono text-ra-text-secondary">{path}</dd>
      {canCopy ? (
        <button
          type="button"
          aria-label={`复制${label}路径`}
          onClick={() => void navigator.clipboard.writeText(path).catch(() => undefined)}
          className="inline-flex min-h-6 min-w-6 shrink-0 items-center justify-center rounded text-ra-text-tertiary hover:bg-ra-tertiary hover:text-ra-text focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
        >
          <Copy className="h-3.5 w-3.5" aria-hidden="true" />
        </button>
      ) : null}
    </div>
  );
}

function VersionActions({ receipt, task, offline }: { receipt: LocalDeliveryReceipt; task: Task; offline: boolean }) {
  const navigate = useNavigate();
  const followup = useCreateGoalDraft();
  const [editing, setEditing] = useState(false);
  const [change, setChange] = useState("");
  const [operation, setOperation] = useState("");
  const assistant = task.executor === "codex" || task.executor === "claude_code" ? task.executor : null;
  const preview = useMutation({ mutationFn: () => previewLocalApp(receipt), retry: false });
  function continueEditing() {
    if (!assistant || !task.bindingRef || change.trim().length < 8 || followup.isPending) return;
    followup.mutate({
      objective: change.trim(), continueFrom: task.id, repository: receipt.repository,
      operationId: operation, autonomyHours: 2, executorKind: assistant, bindingRef: task.bindingRef,
    }, { onSuccess: goal => navigate("/approvals?goal=" + encodeURIComponent(goal.id)) });
  }
  const save = useMutation({
    mutationFn: (version: LocalVersion) => exportLocalVersion(receipt, version),
    retry: false,
  });
  const result = save.data;
  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap items-center gap-2">
        {offline && <button type="button" disabled={preview.isPending} onClick={() => preview.mutate()}
          className="min-h-9 rounded-lg bg-ra-accent px-3 text-sm font-medium text-ra-base hover:bg-ra-accent-hover disabled:opacity-50">
          {preview.isPending ? "正在打开…" : "打开试用"}
        </button>}
        {assistant && task.bindingRef && <button type="button" aria-expanded={editing} disabled={followup.isPending}
          onClick={() => setEditing(value => !value)}
          className="min-h-9 rounded-lg border border-ra-border px-3 text-sm text-ra-text hover:bg-ra-tertiary">
          {editing ? "收起修改" : "继续修改"}
        </button>}
        {(["saved", "original"] as const).filter(version => version === "saved" || !receipt.firstVersion).map(version => (
          <button key={version} type="button" disabled={save.isPending} onClick={() => save.mutate(version)}
            className={cn("min-h-9 rounded-lg px-3 text-sm focus-visible:outline-2 focus-visible:outline-offset-2 disabled:opacity-50",
              version === "saved" && !offline ? "bg-ra-accent text-ra-base hover:bg-ra-accent-hover" : "border border-ra-border text-ra-text hover:bg-ra-tertiary")}>
            {version === "saved" ? "取出新版" : "取回改动前的版本"}
          </button>
        ))}
      </div>
      {preview.isError && <p role="alert" className="text-sm text-ra-status-error">打开失败，请重新打开桌面程序，或取出新版后查看。</p>}
      {preview.isSuccess && <p role="status" className="text-sm">已在独立的离线窗口打开。试用后回到这里继续修改。</p>}
      {editing && <div className="space-y-2 pt-1 text-sm">
        <label className="block">还需要怎么改？
          <textarea className="mt-1 block w-full rounded-lg border border-ra-border bg-ra-input px-3 py-2"
            rows={3} maxLength={20000} value={change} disabled={followup.isPending}
            placeholder="写下你试用后想调整的地方，至少 8 个字。"
            onChange={event => { setChange(event.target.value); setOperation(crypto.randomUUID()); }} />
        </label>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="text-xs text-ra-text-secondary">用上次的 {assistant === "codex" ? "Codex" : "Claude Code"} 从此版本继续。确认计划后才会执行。</p>
          <button type="button" disabled={followup.isPending || change.trim().length < 8}
            className="min-h-9 rounded-lg bg-ra-accent px-3 text-ra-base disabled:opacity-50" onClick={continueEditing}>
            查看修改计划
          </button>
        </div>
        {followup.isError && <p role="alert" className="text-ra-status-error">未能确认新需求是否保存，请先检查最近目标。</p>}
      </div>}
      {save.isError ? <p role="alert" className="text-sm text-ra-status-error">{save.error.message}</p> : (
        <div role="status" className="break-all leading-5 text-ra-text-secondary">
          {save.isPending ? "请在系统窗口选择位置，等待复制完成。" : result ? <>
            <p>{result.version === "saved" ? "新版" : "原版"}{result.opened ? "文件夹已打开" : "已取出，请打开文件夹"} · {result.folder}</p>
            {offline && <p>在文件夹里双击 index.html 即可使用。</p>}
            {result.launcher && <p>如果你信任这个项目，可以双击「{result.launcher}」试用。</p>}
          </> : offline ? "试用时只选择愿意交给这个工具处理的文件。需要保留副本时，请点“取出新版”。" : "选择位置后会把该版本的项目文件放进新文件夹并打开。不会覆盖原文件或自动运行程序。"}
        </div>
      )}
    </div>
  );
}

function DeliveryReceipt({ receipt, canExport, task, offline }: {
  receipt: LocalDeliveryReceipt; canExport: boolean; task: Task; offline: boolean;
}) {
  const delivered = receipt.status === "DELIVERED";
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
      {delivered && <p className="text-sm" data-testid="local-save-check">
        {checksPassed ? offline ? "页面结构和脚本语法检查通过。" : "保存前的项目检查已通过。" : receipt.validations.length ? "保存记录中有未通过的检查，请查看详情。" : "保存记录中没有项目检查结果。"}
        {offline ? "请试用后确认功能是否符合要求。" : "打开原文件夹时，看到的可能仍是旧版本。"}
      </p>}
      {delivered && canExport && <VersionActions key={receipt.commitSha} receipt={receipt} task={task} offline={offline} />}
      <details key={receipt.status} open={!delivered || !checksPassed} className="space-y-2">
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
          <ArtifactPath label="补丁" path={receipt.patchPath} testId="local-delivery-patch-path" />
          <ArtifactPath label="交付清单" path={receipt.manifestPath} testId="local-delivery-manifest-path" />
        </dl>
        {receipt.patchPath || receipt.manifestPath ? (
          <p data-testid="local-delivery-open-hint" className="text-ra-text-tertiary">
            复制路径，在这台电脑的文件管理器或编辑器中打开。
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
  const queryClient = useQueryClient();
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
  if (!eligible && !saved) return null;
  const project = localProjects(projects).find((entry) => entry.repository === task.repository);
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
          {delivery.isPending ? "正在检查并保存…" : outcomeUnknown ? "重新尝试保存" : "检查并保存到本机"}
        </button> : null}
        <span className="min-w-0 truncate text-xs text-ra-text-tertiary" title={task.repository}>
          {project?.offlineApp ? "本机离线小工具" : project?.repoDir || task.repository}
        </span>
      </div>
      {eligible && !saved && !delivery.data ? (
        <p className="mt-1 text-xs text-ra-text-tertiary">{project?.offlineApp
          ? "保存前会检查网页结构和脚本语法。保存后点“打开试用”，检查功能是否符合要求。"
          : "将在这台电脑上运行项目检查，通过后单独保存新版本。"}</p>
      ) : null}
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
      {receipt ? <DeliveryReceipt receipt={receipt} canExport={canExport} task={task} offline={Boolean(project?.offlineApp)} /> : null}
    </section>
  );
}
