import { useState } from "react";
import { RefreshCw, Sparkles } from "lucide-react";
import { useQueryClient } from "@tanstack/react-query";
import {
  BINDINGS_QUERY_KEY,
  CONNECTIONS_QUERY_KEY,
  EXECUTORS_QUERY_KEY,
  RESOURCES_QUERY_KEY,
  useConnections,
  useExecutors,
  useListConnectionModels,
} from "@/hooks/use-model-access";
import { usePlatformStatus } from "@/hooks/use-platform";
import { prepareDesktopAssistant } from "@/lib/platform-client";
import { assistantState } from "@/components/desktop-assistants";
import { listUsableExecutors } from "@/lib/usable-executors";
import { cn } from "@/lib/cn";

function executorStatusLabel(raw: string | undefined): string {
  switch (raw) {
    case "managed_login_ready": return "可用";
    case "managed_login_unavailable": return "未登录";
    case "cli_unavailable": return "未安装";
    case "cli_incompatible": return "版本不兼容";
    default: return "暂不可用";
  }
}

type StatusTone = "ok" | "pending" | "error" | "muted";

const TONE_BADGE_CLASS: Record<StatusTone, string> = {
  ok: "border-ra-status-success/40 text-ra-status-success",
  pending: "border-ra-status-warning/40 text-ra-status-warning",
  error: "border-ra-status-error/40 text-ra-status-error",
  muted: "border-ra-border text-ra-text-secondary",
};

interface ExecutorCardInfo {
  id: "codex" | "claude_code" | "opencode";
  name: string;
  badge: string;
  tone: StatusTone;
  detail: string;
  hint?: string;
}

export function ExecutorStatusPanel({ className }: { className?: string }) {
  const queryClient = useQueryClient();
  const statusQuery = usePlatformStatus();
  const executorsQuery = useExecutors();
  const connectionsQuery = useConnections();
  const listConnectionModelsMutation = useListConnectionModels();

  const [rechecking, setRechecking] = useState(false);
  const [refreshingModels, setRefreshingModels] = useState(false);
  const [actionMessage, setActionMessage] = useState<{ text: string; tone: "ok" | "error" | "muted" } | null>(null);

  const status = statusQuery.data?.desktop_assistants;
  const executors = executorsQuery.data ?? [];
  const usableSet = new Set(listUsableExecutors(status, executorsQuery.data).map((item) => item.id));

  const buildDesktopCard = (key: "codex" | "claude_code"): ExecutorCardInfo => {
    const name = key === "codex" ? "Codex" : "Claude Code";
    const rawStatus = status?.[key];
    const executorEntry = executors.find((item) => item.executorId === key);

    if (statusQuery.isPending && executorsQuery.isPending) {
      return { id: key, name, badge: "检测中…", tone: "muted", detail: "正在检测本机状态…" };
    }
    if (statusQuery.isError && executorsQuery.isError) {
      return { id: key, name, badge: "状态读取失败", tone: "error", detail: "无法读取执行器状态，请点击「重新检测」重试。" };
    }
    if (rawStatus) {
      const usable = usableSet.has(key);
      const tone: StatusTone = usable
        ? "ok"
        : rawStatus === "managed_login_unavailable"
          ? "pending"
          : rawStatus === "cli_unavailable" || rawStatus === "cli_incompatible"
            ? "error"
            : "muted";
      const hint =
        rawStatus === "managed_login_unavailable"
          ? `${key === "codex" ? "先用 ChatGPT 账号登录 Codex。" : "先打开 Claude Code，用 Claude 账号登录。"}登录后点击上方“重新检测”。`
          : rawStatus === "cli_unavailable"
            ? `${key === "codex" ? "请先安装 Codex CLI。" : "请先安装 Claude Code CLI。"}安装完成后点击上方“重新检测”。`
            : undefined;
      return {
        id: key,
        name,
        badge: usable ? "可用" : executorStatusLabel(rawStatus),
        tone,
        detail: assistantState(rawStatus),
        hint,
      };
    }

    if (usableSet.has(key)) {
      return { id: key, name, badge: "可用", tone: "ok", detail: "执行器报告可用。" };
    }
    if (executorEntry) {
      const label = executorStatusLabel(executorEntry.readinessStatus);
      return {
        id: key,
        name,
        badge: executorEntry.operational ? "可用" : label,
        tone: executorEntry.operational ? "ok" : "muted",
        detail: executorEntry.operational ? "执行器报告可用。" : "暂不可用，请检查安装与登录状态后重试。",
      };
    }
    return {
      id: key,
      name,
      badge: executorsQuery.isPending ? "检测中…" : executorsQuery.isError ? "状态读取失败" : "未安装或不可用",
      tone: executorsQuery.isError ? "error" : "muted",
      detail: executorsQuery.isPending
        ? "正在读取执行器状态…"
        : executorsQuery.isError
          ? "无法读取执行器状态，请点击「重新检测」重试。"
          : `请确认本机已安装并登录 ${name} 后点击“重新检测”。`,
    };
  };

  const buildOpenCodeCard = (): ExecutorCardInfo => {
    if (executorsQuery.isPending) {
      return { id: "opencode", name: "OpenCode", badge: "检测中…", tone: "muted", detail: "正在检测本机 OpenCode CLI…" };
    }
    if (executorsQuery.isError) {
      return { id: "opencode", name: "OpenCode", badge: "状态读取失败", tone: "error", detail: "无法读取 OpenCode 状态，请点击「重新检测」重试。" };
    }
    if (usableSet.has("opencode")) {
      return { id: "opencode", name: "OpenCode", badge: "可用", tone: "ok", detail: "可执行已绑定的模型连接。" };
    }
    return {
      id: "opencode",
      name: "OpenCode",
      badge: "未安装或不可用",
      tone: "muted",
      detail: "请确认本机已安装 OpenCode CLI 后重启 Nerelan 重新检测。",
    };
  };

  const cards: ExecutorCardInfo[] = [
    buildDesktopCard("codex"),
    buildDesktopCard("claude_code"),
    buildOpenCodeCard(),
  ];

  const recheck = async () => {
    if (rechecking) return;
    setRechecking(true);
    setActionMessage(null);
    try {
      const targets = (["codex", "claude_code"] as const).filter((key) => Boolean(status?.[key]));
      for (const key of targets) {
        try {
          await prepareDesktopAssistant(key);
        } catch {
          // Host still records the updated readiness observation before returning 409.
        }
      }
      await Promise.all([statusQuery.refetch(), executorsQuery.refetch()]);
      setActionMessage({ text: "已完成执行器重新检测。", tone: "ok" });
    } catch (cause) {
      setActionMessage({
        text: cause instanceof Error ? cause.message : "重新检测失败，请稍后重试。",
        tone: "error",
      });
    } finally {
      setRechecking(false);
    }
  };

  const refreshModels = async () => {
    if (refreshingModels) return;
    setRefreshingModels(true);
    setActionMessage(null);
    try {
      let connections = connectionsQuery.data ?? [];
      if (connections.length === 0 && !connectionsQuery.isSuccess) {
        const refreshed = await connectionsQuery.refetch();
        connections = refreshed.data ?? [];
      }
      const enabledConnections = connections.filter((conn) => conn.enabled);
      if (enabledConnections.length === 0) {
        setActionMessage({
          text: connectionsQuery.isError
            ? "无法读取本地连接，无法刷新模型。请检查模型控制服务（8765）后重试。"
            : "当前没有启用的本地连接，无法刷新模型。",
          tone: connectionsQuery.isError ? "error" : "muted",
        });
        return;
      }

      let okCount = 0;
      let totalModels = 0;
      let totalCreated = 0;
      let firstError: string | null = null;

      for (const conn of enabledConnections) {
        try {
          const result = await listConnectionModelsMutation.mutateAsync(conn.connectionId);
          if (result.ok) {
            okCount += 1;
            totalModels += result.models.length;
            totalCreated += result.autoBound?.created.length ?? 0;
          } else if (!firstError) {
            firstError = result.message || `${conn.name || conn.connectionId} 未返回模型列表`;
          }
        } catch (cause) {
          if (!firstError) {
            firstError = cause instanceof Error ? cause.message : `${conn.name || conn.connectionId} 刷新失败`;
          }
        }
      }

      await Promise.all([
        queryClient.invalidateQueries({ queryKey: CONNECTIONS_QUERY_KEY }),
        queryClient.invalidateQueries({ queryKey: BINDINGS_QUERY_KEY }),
        queryClient.invalidateQueries({ queryKey: RESOURCES_QUERY_KEY }),
        queryClient.invalidateQueries({ queryKey: EXECUTORS_QUERY_KEY }),
      ]);

      if (okCount > 0) {
        const syncNote = totalCreated > 0 ? `，自动绑定 ${totalCreated} 个新模型` : "";
        const partialNote = firstError ? `（部分连接未完成：${firstError}）` : "";
        setActionMessage({
          text: `已刷新 ${okCount}/${enabledConnections.length} 个连接，发现 ${totalModels} 个模型${syncNote}${partialNote}。`,
          tone: firstError ? "muted" : "ok",
        });
      } else {
        setActionMessage({
          text: `刷新模型失败：${firstError ?? "上游未返回可用模型"}`,
          tone: "error",
        });
      }
    } finally {
      setRefreshingModels(false);
    }
  };

  return (
    <section
      data-testid="executor-status-panel"
      aria-labelledby="executor-status-panel-heading"
      className={cn("rounded-lg border border-ra-border px-3.5 py-3.5", className)}
    >
      <div className="flex flex-wrap items-center justify-between gap-2.5">
        <div className="min-w-0">
          <h2 id="executor-status-panel-heading" className="text-sm font-medium text-ra-text">
            本机执行器状态
          </h2>
          <p className="mt-0.5 text-xs text-ra-text-secondary">
            这里集中显示 Codex / Claude Code / OpenCode 的真实检测状态；首页只展示当前可用的执行器。
          </p>
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-2">
          <button
            type="button"
            data-testid="recheck-executors"
            disabled={rechecking}
            onClick={() => void recheck()}
            className="inline-flex min-h-8 items-center gap-1.5 rounded-md border border-ra-border bg-ra-base px-2.5 text-xs font-medium text-ra-text hover:bg-ra-light/60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent disabled:opacity-60"
          >
            <RefreshCw className={cn("h-3.5 w-3.5", rechecking && "animate-spin")} aria-hidden="true" />
            {rechecking ? "检测中…" : "重新检测"}
          </button>
          <button
            type="button"
            data-testid="refresh-models-button"
            disabled={refreshingModels}
            onClick={() => void refreshModels()}
            className="inline-flex min-h-8 items-center gap-1.5 rounded-md border border-ra-border bg-ra-base px-2.5 text-xs font-medium text-ra-text hover:bg-ra-light/60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent disabled:opacity-60"
          >
            <Sparkles className={cn("h-3.5 w-3.5", refreshingModels && "animate-pulse")} aria-hidden="true" />
            {refreshingModels ? "刷新中…" : "刷新模型"}
          </button>
        </div>
      </div>

      {actionMessage && (
        <p
          data-testid="refresh-models-status"
          role={actionMessage.tone === "error" ? "alert" : "status"}
          className={cn(
            "mt-2 text-xs leading-5",
            actionMessage.tone === "error"
              ? "text-ra-status-error"
              : actionMessage.tone === "ok"
                ? "text-ra-status-running"
                : "text-ra-text-secondary",
          )}
        >
          {actionMessage.text}
        </p>
      )}

      <ul className="mt-3 grid grid-cols-1 gap-2.5 sm:grid-cols-3">
        {cards.map((card) => (
          <li
            key={card.id}
            data-testid={`executor-status-card-${card.id}`}
            className="flex min-w-0 flex-col gap-1 rounded-md border border-ra-border/70 bg-ra-base/40 px-3 py-2.5"
          >
            <div className="flex items-center justify-between gap-2">
              <h3 className="truncate text-sm font-medium text-ra-text">{card.name}</h3>
              <span
                className={cn(
                  "inline-flex shrink-0 rounded border px-1.5 py-0.5 text-[11px] font-medium",
                  TONE_BADGE_CLASS[card.tone],
                )}
              >
                {card.badge}
              </span>
            </div>
            <p className="text-xs leading-5 text-ra-text-secondary">{card.detail}</p>
            {card.hint && (
              <p className="text-xs leading-5 text-ra-text-tertiary">{card.hint}</p>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}
