import { useState } from "react";
import type { EvidenceItem, EvidenceStatus } from "@/types";
import { Badge } from "@/components/badge";
import { CollapsibleSection } from "@/components/collapsible-section";
import { cn } from "@/lib/cn";
import { Copy } from "lucide-react";

interface EvidencePanelProps {
  evidence: EvidenceItem[];
  revealFirstFailure?: boolean;
}

const INVALID_REVIEW_OUTPUT = "ModelReviewInvalidOutput";
const MAX_REVIEW_DIAGNOSTIC_BYTES = 128 * 1024;
const UNKNOWN_REVIEW_REASON = "未保留可识别的审查回复诊断。";
const INVALID_REVIEW_REASONS: Readonly<Record<string, string>> = {
  "model_review_invalid_output:response_empty": "审查没有返回内容。",
  "model_review_invalid_output:response_too_large": "审查回复超过大小限制。",
  "model_review_invalid_output:finish_reason_length": "审查回复还没写完就达到长度限制。",
  "model_review_invalid_output:schema_mismatch": "审查回复缺少必要信息，或格式不符合要求。",
  "model_review_invalid_output:not_json": "没有读到可识别的审查结果。",
  "model_review_invalid_output:fenced_json": "审查结果被额外的代码块包住，无法读取。",
};

function invalidReviewReason(item: EvidenceItem): string {
  // The retained version-1 diagnostic may contain a provider reply. Bound the
  // serialized detail before parsing; only fixed local strings reach the UI.
  const detail = item.detail;
  if (typeof detail !== "string" || detail.length > MAX_REVIEW_DIAGNOSTIC_BYTES ||
      new TextEncoder().encode(detail).byteLength > MAX_REVIEW_DIAGNOSTIC_BYTES) {
    return UNKNOWN_REVIEW_REASON;
  }
  try {
    const parsed: unknown = JSON.parse(detail);
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) return UNKNOWN_REVIEW_REASON;
    if (!["version", "evidence_kind", "execution_id", "reason"].every(key => Object.hasOwn(parsed, key))) {
      return UNKNOWN_REVIEW_REASON;
    }
    const { version, evidence_kind, execution_id, reason } = parsed as Record<string, unknown>;
    if (version === 1 && evidence_kind === INVALID_REVIEW_OUTPUT && item.label.trim() &&
        execution_id === item.label && typeof reason === "string" && Object.hasOwn(INVALID_REVIEW_REASONS, reason)) {
      return INVALID_REVIEW_REASONS[reason];
    }
  } catch {
    // Earlier records need not have been structured.
  }
  return UNKNOWN_REVIEW_REASON;
}

function InvalidReviewRow({ item }: { item: EvidenceItem }) {
  return <p className="py-2.5 text-xs text-ra-text-secondary">{invalidReviewReason(item)}</p>;
}

const STATUS_STYLE: Record<EvidenceStatus, { badge: string; label: string }> = {
  pass: { badge: "border-ra-status-success/30 bg-ra-status-success/10 text-ra-status-success", label: "通过" },
  fail: { badge: "border-ra-status-error/30 bg-ra-status-error/10 text-ra-status-error", label: "失败" },
  pending: { badge: "border-ra-status-warning/30 bg-ra-status-warning/10 text-ra-status-warning", label: "待处理" },
  info: { badge: "border-ra-text-tertiary/30 bg-ra-text-tertiary/10 text-ra-text-tertiary", label: "信息" },
};

/**
 * OpenHands-style evidence panel.
 *
 * Upstream reference:
 *   frontend/src/components/features/chat/generic-event-message.tsx
 *     (tag 1.8.0) — collapsible expandable details pattern
 *   frontend/src/components/features/diff-viewer/file-diff-viewer.tsx
 *     — status indicator badge pattern
 *
 * Structurally ported: status badges with OpenHands color scheme
 * (green/yellow/red/grey), collapsible sections, raw JSON expandable.
 * Full SHA / truncated display with copy-to-clipboard pattern.
 *
 * Modifications: reverse-agent EvidenceItem type (authority, tests,
 * audit, budgets) replaces agent observation results.
 */
export function EvidencePanel({ evidence, revealFirstFailure = false }: EvidencePanelProps) {
  const [copiedId, setCopiedId] = useState<string | null>(null);

  if (evidence.length === 0) {
    return (
      <div
        data-testid="evidence-empty"
        className="flex flex-col items-center justify-center h-full p-6 text-center text-ra-text-tertiary"
      >
        <p className="text-sm">暂无证据记录。</p>
      </div>
    );
  }

  const firstFailure = revealFirstFailure
    ? evidence.find(item => item.status === "fail" && item.category !== INVALID_REVIEW_OUTPUT)
    : undefined;
  const categories = unique(evidence.map((e) => e.category));
  return (
    <div data-testid="evidence-panel" className="overflow-hidden rounded-lg border border-ra-border bg-ra-input divide-y divide-ra-border">
      <EvidenceSummary evidence={evidence} />
      {categories.map((cat) => {
        const items = evidence.filter((e) => e.category === cat);
        return (
          <CollapsibleSection
            key={cat}
            title={cat === INVALID_REVIEW_OUTPUT ? "审查回复诊断" : cat}
            defaultOpen={cat === firstFailure?.category}
            variant="row"
            summary={`${items.length} 项`}
          >
            <ul className="divide-y divide-ra-border">
              {items.map((item) => (
                <li key={item.id}>
                  {cat === INVALID_REVIEW_OUTPUT ? (
                    <InvalidReviewRow item={item} />
                  ) : (
                    <EvidenceRow
                      item={item}
                      copiedId={copiedId}
                      onCopy={(id) => setCopiedId(id)}
                    />
                  )}
                </li>
              ))}
            </ul>
          </CollapsibleSection>
        );
      })}
    </div>
  );
}

function EvidenceSummary({ evidence }: { evidence: EvidenceItem[] }) {
  const pass = evidence.filter((e) => e.status === "pass").length;
  const fail = evidence.filter((e) => e.status === "fail").length;
  const pending = evidence.filter((e) => e.status === "pending").length;
  return (
    <div className="flex flex-wrap items-center gap-2 bg-ra-light px-4 py-3 text-xs">
      <span className="font-medium text-ra-text-secondary">证据摘要</span>
      <Badge className="border-ra-status-success/30 bg-ra-status-success/10 text-ra-status-success">
        {pass} 通过
      </Badge>
      <Badge className="border-ra-status-error/30 bg-ra-status-error/10 text-ra-status-error">
        {fail} 失败
      </Badge>
      <Badge className="border-ra-status-warning/30 bg-ra-status-warning/10 text-ra-status-warning">
        {pending} 待处理
      </Badge>
    </div>
  );
}

function EvidenceRow({
  item,
  copiedId,
  onCopy,
}: {
  item: EvidenceItem;
  copiedId: string | null;
  onCopy: (id: string) => void;
}) {
  const [showRaw, setShowRaw] = useState(false);
  const style = STATUS_STYLE[item.status];
  const looksLikeSha = /^[0-9a-f]{6,}$/i.test(item.value);

  return (
    <div className="min-w-0 py-2.5">
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs font-medium text-ra-text-secondary">
          {item.label}
        </span>
        <Badge className={cn(style.badge)}>{style.label}</Badge>
      </div>
      <div className="mt-1 flex min-w-0 flex-wrap items-center gap-2">
        <span
          className={cn(
            "min-w-0 break-all font-mono text-xs text-ra-text-secondary",
            looksLikeSha && "truncate",
          )}
          title={looksLikeSha ? item.value : undefined}
        >
          {item.value}
        </span>
        {item.detail ? (
          <span className="text-xs text-ra-text-tertiary">· {item.detail}</span>
        ) : null}
        {looksLikeSha && item.rawJson && (
          <button
            type="button"
            aria-label="复制 SHA"
            onClick={() => {
              void navigator.clipboard.writeText(item.value);
              onCopy(item.id);
            }}
            className="ml-auto rounded p-0.5 text-ra-text-tertiary hover:text-ra-text hover:bg-ra-tertiary focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
            data-testid={`evidence-copy-${item.id}`}
          >
            <Copy className="h-3 w-3" />
          </button>
        )}
        {copiedId === item.id ? (
          <span className="text-xs text-ra-status-success" data-testid={`evidence-copied-${item.id}`}>
            已复制
          </span>
        ) : null}
      </div>
      {item.rawJson ? (
        <div className="mt-1">
          <button
            type="button"
            aria-expanded={showRaw}
            aria-controls={`raw-json-${item.id}`}
            onClick={() => setShowRaw((s) => !s)}
            className={cn(
              "text-xs font-medium text-ra-text-tertiary underline-offset-2 hover:underline",
              "focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent",
            )}
            data-testid={`evidence-raw-toggle-${item.id}`}
          >
            {showRaw ? "隐藏原始 JSON" : "显示原始 JSON"}
          </button>
          {showRaw ? (
            <pre
              id={`raw-json-${item.id}`}
              data-testid={`evidence-raw-${item.id}`}
              className="mt-1 overflow-x-auto rounded-md border border-ra-border bg-ra-input p-2 font-mono text-xs text-ra-text-secondary"
            >
              {item.rawJson}
            </pre>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

function unique<T>(arr: T[]): T[] {
  return Array.from(new Set(arr));
}
