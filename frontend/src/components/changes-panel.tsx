import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { fetchFilePreview } from "@/lib/task-client";
import { FilePlus, FileEdit, FileMinus, FileOutput, ChevronDown } from "lucide-react";
import type { ChangedFile, Task } from "@/types";
import { cn } from "@/lib/cn";
import { DiffViewer } from "@/components/diff-viewer";

export interface ChangesView {
  filter: string;
  open: Record<string, boolean>;
}

interface ChangesPanelProps {
  view?: ChangesView;
  onViewChange?: (view: ChangesView) => void;
  filesUrl?: string;
  changes: ChangedFile[];
  draftCapture?: Task["draftCapture"];
  previewUnavailable?: boolean;
  taskId?: string;
  version?: string;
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

export function ChangesPanel({ changes, taskId, version, draftCapture, previewUnavailable, view, onViewChange, filesUrl }: ChangesPanelProps) {
  const [local, setLocal] = useState<ChangesView>({ filter: "", open: {} });
  const { filter, open } = view ?? local;
  const update = onViewChange ?? setLocal;
  const term = filter.trim().toLowerCase();
  // File preview uses the original server index, even when the list is filtered.
  const visible = changes.map((file, index) => ({ file, index }))
    .filter(({ file }) => !term || file.path.toLowerCase().includes(term));

  if (changes.length === 0) {
    return (
      <div
        className="flex flex-col items-center justify-center h-full p-6 gap-3 text-center"
        data-testid="changes-empty"
      >
        <FileOutput className="h-8 w-8 text-ra-text-tertiary" />
        <p className="text-sm text-ra-text-secondary">
          {draftCapture === "captured_empty" ? "中断时快照未记录文件差异，工作尚未验收。"
            : draftCapture ? "未采集到最终文件清单，无法确认是否有改动。" : "暂无文件变更。"}
        </p>
      </div>
    );
  }

  const totalAdd = changes.reduce((s, c) => s + c.additions, 0);
  const totalDel = changes.reduce((s, c) => s + c.deletions, 0);

  return (
    <div data-testid="changes-panel" className="space-y-2">
      {draftCapture && <p className="text-sm text-ra-text-secondary">
        {draftCapture === "captured_partial" ? "以下是中断时快照记录的改动，尚未验收。"
          : "以下为历史记录，改动未经验证，文件清单可能不完整。部分文件可能无法预览。"}
      </p>}
      <div className="flex items-center gap-3 text-xs text-ra-text-tertiary">
        <span aria-live="polite">{term && visible.length + " / "}{changes.length} 个文件</span>
        {!term && <>
          <span className="text-ra-status-success">+{totalAdd}</span>
          <span className="text-ra-status-error">-{totalDel}</span>
        </>}
        {filesUrl && !changes.some(file => file.diff?.trim()) && (
          <a href={filesUrl} target="_blank" rel="noreferrer" className="inline-flex min-h-6 items-center text-ra-accent hover:underline">
            在 GitHub 查看差异
          </a>
        )}
        {view && (changes.length > 8 || filter) && (
          <input type="search" aria-label="筛选变更文件" placeholder="按文件名或路径筛选"
            className="ml-auto min-w-0 rounded-md border border-ra-border bg-ra-input px-3 py-2 text-ra-text"
            value={filter} onChange={event => update({ open, filter: event.currentTarget.value })} />
        )}
      </div>

      <div className="divide-y divide-ra-border rounded-xl border border-ra-border overflow-hidden">
        {visible.map(({ file: c, index }) => {
          const meta = STATUS_META[c.status];
          const Icon = meta.icon;
          const canOpen = !previewUnavailable || Boolean(c.diff?.trim());
          const isOpen = canOpen && open[c.path] === true;
          return (
            <div key={c.path} className="flex flex-col">
              <button
                type="button"
                disabled={!canOpen}
                aria-expanded={isOpen}
                aria-controls={`diff-${c.path}`}
                onClick={() =>
                  update({ filter, open: { ...open, [c.path]: !isOpen } })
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
                {canOpen && <ChevronDown
                  aria-hidden="true"
                  className={cn(
                    "h-4 w-4 text-ra-text-tertiary transition-transform",
                    isOpen && "rotate-180",
                  )}
                />}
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
