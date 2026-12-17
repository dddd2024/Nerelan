import { cn } from "@/lib/cn";

interface DiffViewerProps {
  diff: string;
  className?: string;
  defaultExpanded?: boolean;
}

/**
 * OpenHands FileDiffViewer structural port (simplified).
 *
 * Upstream source:
 *   frontend/src/components/features/diff-viewer/file-diff-viewer.tsx
 *     (tag 1.8.0)
 *   - `bg-neutral-900` for diff editor background
 *   - green (#014b01AA) for insertions, red (#750000AA) for deletions
 *   - monospace font-mono
 *   - hunk headers, meta lines, context lines
 *
 * Structurally ported: same line classification (add/del/hunk/meta/ctx),
 * but the upstream fixed green/red/amber scheme is expressed through
 * `ra-status-*` tokens so both themes keep the same semantics.
 *
 * Modifications: simplified to text-based diff viewer; no view-mode
 * toggle or file status icon (handled by ChangesPanel parent).
 * License: MIT (inherited from OpenHands)
 */
export function DiffViewer({ diff, className, defaultExpanded = false }: DiffViewerProps) {
  let before = 0, after = 0, inHunk = false;
  const lines = diff.replace(/\r\n/g, "\n").replace(/\n$/, "").split("\n").map((line) => {
    const header = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
    if (header) {
      before = Number(header[1]);
      after = Number(header[2]);
      inHunk = true;
      return { kind: "hunk", line, left: "", right: "" };
    }
    if (!inHunk || !/^[ +-]/.test(line)) {
      return { kind: "meta", line: line === "\\ No newline at end of file" ? "文件末尾没有换行" : line,
        left: "", right: "" };
    }
    const kind = line[0] === "+" ? "add" : line[0] === "-" ? "del" : "context";
    return { kind, line, left: kind === "add" ? "" : before++, right: kind === "del" ? "" : after++ };
  });

  return (
    <div className={cn("max-w-full overflow-x-auto rounded-lg border border-ra-border bg-ra-input", className)}
      role="region" aria-label="逐行改动" data-testid="diff-viewer" data-expanded={defaultExpanded ? "true" : "false"}>
      <div className="flex flex-wrap items-center border-b border-ra-border py-1.5 text-xs text-ra-text-secondary">
        <span className="w-12 pr-2 text-right">原行号</span><span className="mr-2 w-12 pr-2 text-right">新行号</span><span className="mr-3 text-ra-status-error">− 删除</span><span className="text-ra-status-success">+ 新增</span>
      </div>
      <pre className="min-w-0 font-mono text-xs leading-6 text-ra-text-secondary">
        {lines.map(({ kind, line, left, right }, i) => (
          <span key={i} className={cn(
            "flex whitespace-pre",
            kind === "add" && "bg-ra-status-success/15 text-ra-status-success",
            kind === "del" && "bg-ra-status-error/15 text-ra-status-error",
            kind === "hunk" && "bg-ra-text-tertiary/15 text-ra-text-tertiary",
            kind === "meta" && "text-ra-text-tertiary",
          )}>
            {kind === "hunk" || kind === "meta"
              ? <span className="px-2" title={line}>{kind === "hunk" ? "···" : line}</span>
              : <>
                <span className="mr-2 flex shrink-0 select-none border-r border-ra-border bg-ra-input text-right tabular-nums text-ra-text-tertiary">
                  <span className="w-12 pr-2">{left}</span><span className="w-12 pr-2">{right}</span>
                </span>
                <span className="min-w-0 whitespace-pre-wrap break-all pr-3">{line}</span>
              </>}
          </span>
        ))}
      </pre>
    </div>
  );
}
