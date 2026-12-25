import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { fetchFilePreview } from "@/lib/task-client";
import { FilePlus, FileEdit, FileMinus, FileOutput, ChevronDown } from "lucide-react";
import type { ChangedFile } from "@/types";
import { cn } from "@/lib/cn";
import { DiffViewer } from "@/components/diff-viewer";

interface ChangesPanelProps {
  changes: ChangedFile[];
  taskId?: string;
  version?: string;
  taskState?: string;
  failureClassification?: string;
  hasLocalDraft?: boolean;
}

const STATUS_META: Record<
  ChangedFile["status"],
  { label: string; icon: React.ComponentType<React.SVGProps<SVGSVGElement>>; color: string }
> = {
  added: { label: "新增", icon: FilePlus, color: "text-ra-status-success" },
  modified: { label: "修改", icon: FileEdit, color: "text-ra-status-warning" },
  deleted: { label: "删除", icon: FileMinus, color: "text-ra-status-error" },
  renamed: { label: "重命名", icon: FileOutput, color: "text-ra-text-tertiary" },
};

/**
 * OpenHands ChangesTab / GitChanges adaptation.
 *
 * Upstream sources:
 *   frontend/src/routes/changes-tab.tsx (tag 1.8.0)
 *   — `flex flex-col items-center justify-center h-full
 *      text-tertiary-light` for status messages
 *   frontend/src/components/features/diff-viewer/file-diff-viewer.tsx
 *     (tag 1.8.0)
 *   — `border border-neutral-600 rounded-xl`, collapsible with chevron
 *   - status icon + path + expand/collapse chevron
 *   frontend/src/components/features/diff-viewer/empty-changes-message.tsx
 *   — icon + muted text center message
 *
 * Structurally ported: file list with border-b separators, status icon,
 * path, additions/deletions, and collapsible diff viewer. Panel surface
 * comes from `ra-workspace` with `border-ra-border`.
 *
 * Modifications: reverse-agent ChangedFile type; simple pre-based diff
 * viewer instead of Monaco Editor (no external dependency).
 * License: MIT (inherited from OpenHands)
 */
const unavailable: Record<string, string> = {
  binary: "这个文件是二进制内容或非 UTF-8 文本，不能按行显示。",
  protected: "这个文件可能包含私密内容，已隐藏正文。",
  too_large: "文件太大，无法在此处逐行展示。请在本机查看。",
  workspace_changed: "任务副本的起始版本已变化，无法准确对照。",
  not_ready: "任务还没有可供核对的最终改动。",
  unsupported: "这种文件暂不支持按行显示。",
  no_text_change: "没有文字行变化，可能只改了文件属性或换行格式。",
};

function FileChanges({ taskId, index, path, version }: {
  taskId: string; index: number; path: string; version?: string;
}) {
  const query = useQuery({
    queryKey: ["tasks", taskId, "file-preview", version, index, path],
    queryFn: ({ signal }) => fetchFilePreview(taskId, index, path, signal),
    retry: false, gcTime: 0, refetchOnWindowFocus: false,
  });
  if (query.isPending) return <p role="status" className="text-sm">正在读取改动…</p>;
  if (query.isError) return <p role="alert" className="text-sm">
    未能读取这份改动。<button type="button" className="underline" onClick={() => void query.refetch()}>重新读取</button>
  </p>;
  const result = query.data;
  if (result.reason) return <p role="status" className="text-sm">
    {unavailable[result.reason] ?? "找不到可核对的版本。文件统计已保留。"}
  </p>;
  return <div className="min-w-0 space-y-2">
    <p className="text-xs text-ra-text-secondary">
      {result.source === "saved" ? "保存时的改动" : result.source === "draft" ? "中断时保留的草稿，尚未通过检查" : "当前任务副本与开始时的对照，保存前仍可能变化"}
      {result.masked && " · 部分敏感文字已隐藏"}
    </p>
    {result.truncated && <p role="status" className="text-sm text-ra-status-warning">仅展示部分改动。其余内容请在本机查看。</p>}
    {result.diff && <DiffViewer diff={result.diff} />}
  </div>;
}

export function ChangesPanel({ changes, taskId, version, taskState, failureClassification, hasLocalDraft }: ChangesPanelProps) {
  const [open, setOpen] = useState<Record<string, boolean>>({});

  if (changes.length === 0) {
    const interruptedOrTimeout = Boolean(
      hasLocalDraft
      || (taskState && ["INTERRUPTED", "FAILED", "FAILED_TERMINAL", "BLOCKED", "BLOCKED_EXTERNAL"].includes(taskState))
      || (failureClassification && /timeout|interrupt|stall/i.test(failureClassification)),
    );
    return (
      <div
        className="flex flex-col items-center justify-center h-full p-6 gap-2.5 text-center"
        data-testid="changes-empty"
      >
        <FileOutput className="h-8 w-8 text-ra-text-tertiary" />
        <p className="text-sm font-medium text-ra-text-secondary">
          {interruptedOrTimeout ? "变更证据未采集或状态未知" : "暂无文件变更。"}
        </p>
        {interruptedOrTimeout ? (
          <p className="max-w-sm text-xs leading-5 text-ra-text-tertiary">
            任务在完成前超时、中断或失败，当前无法确认工作区是否已有部分未提交修改；请在重试前先核查保留的工作区。
          </p>
        ) : null}
      </div>
    );
  }

  const totalAdd = changes.reduce((s, c) => s + c.additions, 0);
  const totalDel = changes.reduce((s, c) => s + c.deletions, 0);

  return (
    <div data-testid="changes-panel" className="space-y-2">
      <div className="flex items-center gap-3 text-xs text-ra-text-tertiary">
        <span>{changes.length} 个文件</span>
        <span className="text-ra-status-success">+{totalAdd}</span>
        <span className="text-ra-status-error">-{totalDel}</span>
      </div>

      <div className="divide-y divide-ra-border rounded-xl border border-ra-border overflow-hidden">
        {changes.map((c, index) => {
          const meta = STATUS_META[c.status];
          const Icon = meta.icon;
          const isOpen = open[c.path] === true;
          return (
            <div key={c.path} className="flex flex-col">
              <button
                type="button"
                aria-expanded={isOpen}
                aria-controls={`diff-${c.path}`}
                onClick={() =>
                  setOpen((p) => ({ ...p, [c.path]: p[c.path] !== true }))
                }
                className={cn(
                  "flex w-full items-center gap-2 px-3 py-2 text-left",
                  "text-ra-text-secondary hover:bg-ra-tertiary",
                  "focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent focus-visible:ring-inset",
                )}
                data-testid={`changes-file-${c.path}`}
              >
                <Icon
                  aria-hidden="true"
                  className={cn("h-4 w-4 shrink-0", meta.color)}
                />
                <span className="flex-1 truncate font-mono text-xs text-ra-text-secondary">
                  {c.path}
                </span>
                <span className="text-xs text-ra-status-success">+{c.additions}</span>
                <span className="text-xs text-ra-status-error">
                  -{c.deletions}
                </span>
                <ChevronDown
                  aria-hidden="true"
                  className={cn(
                    "h-4 w-4 text-ra-text-tertiary transition-transform",
                    isOpen && "rotate-180",
                  )}
                />
              </button>
              {isOpen ? (
                <div
                  id={`diff-${c.path}`}
                  className="border-t border-ra-border p-3"
                >
                  {c.diff ? <DiffViewer diff={c.diff} />
                    : taskId ? <FileChanges taskId={taskId} index={index} path={c.path} version={version} />
                    : <p className="text-sm">没有可显示的逐行改动。</p>}
                </div>
              ) : null}
            </div>
          );
        })}
      </div>
    </div>
  );
}
