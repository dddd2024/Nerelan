import { useState } from "react";
import { Archive, FileText, Repeat } from "lucide-react";

export interface ArchivedEntry {
  path: string;
  size_bytes?: number;
}

export interface RepeatedActionSuggestion {
  action_key: string;
  label: string;
  count: number;
  prompt: string;
}

interface Props {
  archivedItems: ArchivedEntry[];
  cheatsheetCount: number;
  suggestion: RepeatedActionSuggestion | null;
  onRestore?: (path: string) => void;
  onDecision?: (actionKey: string, choice: "keep" | "skip") => void;
}

/**
 * Compact paper-print card for the three zero-model savings & safety helpers:
 * 1) Local 30-day archive/ viewer with one-click restore;
 * 2) Per-scenario <=25-line secret-filtered cheatsheet indicator;
 * 3) Repeated low-risk action confirmation with only two choices.
 */
export function SavingsArchiveCard({
  archivedItems,
  cheatsheetCount,
  suggestion,
  onRestore,
  onDecision,
}: Props) {
  const [open, setOpen] = useState(false);

  return (
    <section
      data-testid="savings-archive-card"
      aria-label="归档与省额度小助手"
      className="mt-4 rounded-lg border border-ra-border bg-ra-workspace px-3.5 py-2.5 text-xs text-ra-text-secondary"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
          <span className="inline-flex items-center gap-1.5">
            <Archive className="h-3.5 w-3.5 text-ra-text-tertiary" aria-hidden="true" />
            <span>本地归档（30 天）：{archivedItems.length} 项</span>
          </span>
          <span className="inline-flex items-center gap-1.5">
            <FileText className="h-3.5 w-3.5 text-ra-text-tertiary" aria-hidden="true" />
            <span>环境小抄（≤25 行，已拦截敏感信息）：{cheatsheetCount} 份</span>
          </span>
        </div>
        {archivedItems.length > 0 && (
          <button
            type="button"
            onClick={() => setOpen((prev) => !prev)}
            className="rounded border border-ra-border px-2 py-0.5 text-xs text-ra-text-secondary hover:bg-ra-tertiary"
          >
            {open ? "收起归档" : "查看归档"}
          </button>
        )}
      </div>

      {open && archivedItems.length > 0 && (
        <ul data-testid="archive-list" className="mt-2 space-y-1 border-t border-ra-border pt-2">
          {archivedItems.map((item) => (
            <li key={item.path} className="flex items-center justify-between gap-2">
              <span className="truncate font-mono text-[11px] text-ra-text-tertiary">{item.path}</span>
              <button
                type="button"
                onClick={() => onRestore?.(item.path)}
                className="shrink-0 rounded border border-ra-border px-2 py-0.5 text-[11px] text-ra-text hover:bg-ra-tertiary"
              >
                恢复
              </button>
            </li>
          ))}
        </ul>
      )}

      {suggestion && (
        <div
          data-testid="repeated-action-prompt"
          className="mt-2 flex flex-wrap items-center justify-between gap-2 border-t border-ra-border pt-2"
        >
          <span className="inline-flex items-center gap-1.5 text-ra-text">
            <Repeat className="h-3.5 w-3.5 text-ra-text-tertiary" aria-hidden="true" />
            <span>{suggestion.prompt}</span>
          </span>
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              onClick={() => onDecision?.(suggestion.action_key, "keep")}
              className="rounded border border-ra-border bg-ra-tertiary px-2 py-0.5 text-xs text-ra-text hover:bg-ra-light"
            >
              以后常用
            </button>
            <button
              type="button"
              onClick={() => onDecision?.(suggestion.action_key, "skip")}
              className="rounded border border-ra-border px-2 py-0.5 text-xs text-ra-text-tertiary hover:bg-ra-tertiary"
            >
              这次就算了
            </button>
          </div>
        </div>
      )}
    </section>
  );
}
