import { Check, Loader2 } from "lucide-react";
import { PlatformClientError, type DesktopAssistant, type DesktopAssistantStatus } from "@/lib/platform-client";
import { cn } from "@/lib/cn";

const ASSISTANTS = { codex: "Codex", claude_code: "Claude Code" } as const;

export function assistantState(status: string) {
  switch (status) {
    case "managed_login_ready": return "已登录";
    case "managed_login_unavailable": return "还没登录";
    case "cli_unavailable": return "未检测到应用，请检查安装后重启 Nerelan";
    case "cli_incompatible": return "请检查应用版本和设置";
    default: return "暂时无法确认登录状态";
  }
}

function explain(error: Error) {
  const code = error instanceof PlatformClientError ? error.code : "";
  switch (code) {
    case "assistant_managed_login_unavailable": return "还没检测到登录。请在对应的应用里登录后再选。已选的助手不会改变。";
    case "assistant_disabled": return "你之前停用了这个账号。需要使用时，请先在设置里启用。";
    case "assistant_account_conflict": return "无法确定要用哪个账号。请到设置里确认，或在高级选项中指定。";
    case "assistant_estimate_unknown": return "暂时无法估算用量。请选择其他助手，或在“设置 → 高级配置”里选择账号支持的具体型号。";
    case "assistant_catalog_unavailable": return "暂时读不到 Codex 可用的模型，请确认 Codex 已登录后重试。";
    case "assistant_binding_unavailable": return "之前保存的模型当前不可用。请在设置里检查，或换一个助手。";
    case "assistant_busy": return "还在检查上一次选择，请稍等。";
    default: return "没有确认本次选择。请检查应用是否已安装并登录，再试一次。";
  }
}

export function DesktopAssistants({ status, selected, pending, disabled, error, onChoose }: {
  status: DesktopAssistantStatus;
  selected?: string;
  pending?: DesktopAssistant;
  disabled: boolean;
  error: Error | null;
  onChoose: (executor: DesktopAssistant) => void;
}) {
  return (
    <fieldset disabled={disabled} className="mx-3 mb-2 min-w-0">
      <legend className="mb-2 text-sm font-medium text-ra-text">选择 AI 助手</legend>
      <div className="flex flex-wrap gap-2">
        {(Object.keys(ASSISTANTS) as DesktopAssistant[]).map((key) => {
          const observed = status[key];
          if (!observed) return null;
          const name = ASSISTANTS[key];
          const picked = key === selected && observed === "managed_login_ready";
          return (
            <button key={key} type="button" aria-pressed={picked}
              onClick={() => onChoose(key)}
              className={cn("inline-flex min-h-10 max-w-full flex-wrap items-center gap-x-2 rounded-lg border px-3 py-1.5 text-left text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent disabled:opacity-70",
                picked ? "border-ra-accent bg-ra-light text-ra-text" : "border-ra-border text-ra-text hover:bg-ra-light/60")}>
              {pending === key ? <Loader2 aria-hidden className="h-4 w-4 animate-spin" />
                : picked && <Check aria-hidden className="h-4 w-4 text-ra-accent" />}
              <span className="font-medium">{name}</span>
              <span className="text-xs text-ra-text-secondary">
                {pending === key ? "检查中…" : picked ? "已选用" : assistantState(observed)}
              </span>
            </button>
          );
        })}
      </div>
      {error ? <p role="alert" className="mt-2 text-sm text-ra-status-error">{explain(error)}</p> : (
        <p role="status" className="mt-2 text-xs leading-5 text-ra-text-secondary">
          {pending ? "正在确认登录和可用选项，请稍等。"
            : "点选后会确认登录并保存设置。还没登录？请先在对应的应用里登录。"}
        </p>
      )}
    </fieldset>
  );
}
