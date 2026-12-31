import { ChevronUp, Layers } from "lucide-react";
import type { PlatformStatus } from "@/lib/platform-client";
import { cn } from "@/lib/cn";

const revision = (value: unknown) =>
  typeof value === "string" && /^[0-9a-f]{40}$/.test(value) ? value : null;

export const dailyClient = revision(import.meta.env.VITE_NERELAN_DAILY_SHA);

export function DailyVersion({ client = dailyClient, host, unavailable, collapsed }: {
  client?: string | null;
  host?: PlatformStatus["daily"];
  unavailable: boolean;
  collapsed: boolean;
}) {
  const frontend = revision(client);
  if (!frontend && !host) return null;
  const running = unavailable ? null : revision(host?.running);
  const latest = unavailable ? null : revision(host?.latest);
  const matched = running && running === frontend;
  const current = matched && running === latest;
  const label = unavailable ? "连接中断" : !host ? "正在核对" :
    !matched ? "版本未核对" : !latest ? "验收记录未知" : current ? "已是最新" : "版本不同";
  return (
    <details className="group relative" data-testid="daily-version"
      data-daily-ready={matched && latest ? running : frontend && running && !matched ? "mismatch" : undefined}>
      <summary aria-label={"日常版 · " + label} title="查看日常版版本与更新方式"
        className="cursor-pointer list-none rounded-lg p-2 hover:bg-ra-tertiary focus-visible:ring-2 focus-visible:ring-ra-accent [&::-webkit-details-marker]:hidden">
        <span className={cn("flex items-center gap-2 text-sm font-medium text-ra-text", collapsed && "justify-center")}>
          <Layers className="size-4 shrink-0 text-ra-accent" aria-hidden />
          {!collapsed && <>日常版
            <span className={cn("ml-auto text-xs", current ? "text-ra-status-success" : "text-ra-status-warning")}>{label}</span>
            <ChevronUp className="size-3.5 text-ra-text-secondary group-open:rotate-180" aria-hidden />
          </>}
        </span>
        {!collapsed && <span className="mt-1.5 grid gap-1 text-xs text-ra-text-secondary">
          <span className="flex justify-between">当前运行<code>{matched ? running.slice(0, 8) : "待核对"}</code></span>
          <span className="flex justify-between">最新已验收<code>{latest?.slice(0, 8) ?? "待核对"}</code></span>
        </span>}
      </summary>
      <div className="absolute bottom-full left-0 z-30 mb-2 w-80 rounded-xl border border-ra-border bg-ra-input p-4 text-[13px] leading-5 text-ra-text shadow-[var(--ra-shadow-2)]">
        <strong>日常版 · 独立任务数据</strong>
        <dl className="my-3 grid gap-2">
          {([["当前客户端", frontend], ["运行中的后台", running], ["最新已验收", latest]] as const).map(([name, sha]) =>
            <div key={name}><dt className="text-ra-text-secondary">{name}</dt>
              <dd className="break-all font-mono text-xs">{sha ?? "待核对"}</dd></div>)}
        </dl>
        {!matched && <p className="mb-2 text-ra-status-warning">暂时无法确认版本一致。请先核对运行状态，避免重复提交。</p>}
        <p>在 Windows 开始菜单搜索「Nerelan 版本管理」可升级或回滚。切换前请先结束任务并关闭日常版窗口。</p>
      </div>
    </details>
  );
}
