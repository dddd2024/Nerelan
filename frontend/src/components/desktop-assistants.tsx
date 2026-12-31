import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate } from "react-router";
import { useCreateGoalDraft, usePlatformStatus } from "@/hooks/use-platform";
import { BINDINGS_QUERY_KEY, CONNECTIONS_QUERY_KEY, EXECUTORS_QUERY_KEY } from "@/hooks/use-model-access";
import { Check, Loader2 } from "lucide-react";
import { PlatformClientError, prepareDesktopAssistant, type PlatformGoal, type DesktopAssistant, type DesktopAssistantStatus } from "@/lib/platform-client";
import type { UsableExecutor, UsableExecutorId } from "@/lib/usable-executors";
import { listUsableExecutors } from "@/lib/usable-executors";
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

export function useAssistantChoice() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: prepareDesktopAssistant,
    retry: false,
    onSettled: async () => {
      await Promise.all([BINDINGS_QUERY_KEY, CONNECTIONS_QUERY_KEY, EXECUTORS_QUERY_KEY, ["platform", "status"]]
        .map((queryKey) => queryClient.invalidateQueries({ queryKey })));
    },
  });
}

function explain(error: Error) {
  const code = error instanceof PlatformClientError ? error.code : "";
  switch (code) {
    case "assistant_managed_login_unavailable": return "还没登录。请先在对应的应用里登录后再选，或换一个已登录的助手。你的需求和项目会保留。";
    case "assistant_disabled": return "你之前停用了这个账号。需要使用时，请先在设置里启用。";
    case "assistant_account_conflict": return "无法确定要用哪个账号。请到设置里确认，或在高级选项中指定。";
    case "assistant_estimate_unknown": return "暂时无法估算用量。请选择其他助手，或在“设置 → 高级配置”里选择账号支持的具体型号。";
    case "assistant_catalog_unavailable": return "暂时读不到 Codex 可用的模型，请确认 Codex 已登录后重试。";
    case "assistant_binding_unavailable": return "之前保存的模型当前不可用。请在设置里检查，或换一个助手。";
    case "assistant_busy": return "还在检查上一次选择，请稍等。";
    default: return "没有确认本次选择。请检查应用是否已安装并登录，再试一次。";
  }
}

function explainShort(error: Error) {
  const code = error instanceof PlatformClientError ? error.code : "";
  switch (code) {
    case "assistant_busy": return "正在处理上一次切换，请稍等。";
    case "assistant_managed_login_unavailable": return "当前执行器状态已变化，请到配置页重新检测。";
    case "assistant_disabled": return "当前执行器已停用，请到配置页启用。";
    case "assistant_account_conflict": return "有多个账号冲突，请到配置页确认。";
    case "assistant_estimate_unknown": return "暂时无法确认用量，请换一个模型或到配置页检查。";
    case "assistant_catalog_unavailable": return "暂时读不到可用模型，请稍后重试。";
    case "assistant_binding_unavailable": return "所选通道暂不可用，请到配置页重新检测。";
    default: return "切换失败，请稍后重试或到配置页检查。";
  }
}

export function DesktopAssistants({ inline, status, executors, selected, pending, disabled, error, onChoose }: {
  inline?: boolean;
  status: DesktopAssistantStatus;
  executors?: UsableExecutor[];
  selected?: string;
  pending?: UsableExecutorId;
  disabled: boolean;
  error?: Error | null;
  onChoose: (executor: UsableExecutorId) => void;
}) {
  const usableExecutors: UsableExecutor[] = executors ?? listUsableExecutors(status, undefined);

  if (usableExecutors.length === 0) {
    return (
      <div className="mx-3 mb-2 min-w-0">
        <div
          data-testid="executor-empty-guide"
          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-ra-border/70 bg-ra-base/50 px-3 py-2 text-xs text-ra-text-secondary"
        >
          <span>暂无可用执行器，请先完成本机配置。</span>
          <Link
            to="/settings/resources"
            className="inline-flex min-h-8 items-center font-medium text-ra-accent hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
          >
            去配置执行器
          </Link>
        </div>
        {error ? (
          <p role="alert" data-testid="executor-switch-error" className="mt-2 text-xs leading-5 text-ra-status-error">
            {explainShort(error)}
          </p>
        ) : null}
      </div>
    );
  }

  return (
    <fieldset disabled={disabled} className={inline ? "min-w-0" : "mx-3 mb-2 min-w-0"}>
      <legend className={inline ? "sr-only" : "mb-2 text-sm font-medium text-ra-text"}>选择执行器</legend>
      <div className="flex flex-wrap items-center gap-2">
        {usableExecutors.map(({ id, name }) => {
          const picked = id === selected;
          return (
            <button key={id} type="button" aria-pressed={picked}
              onClick={() => onChoose(id)}
              className={cn("inline-flex min-h-10 max-w-full flex-wrap items-center gap-x-2 rounded-lg border px-3 py-1.5 text-left text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent disabled:opacity-70",
                inline ? (picked ? "border-transparent bg-ra-accent/10 text-ra-accent" : "border-transparent text-ra-text-secondary hover:bg-ra-light")
                  : picked ? "border-ra-accent bg-ra-light text-ra-text" : "border-ra-border text-ra-text hover:bg-ra-light/60")}>
              {pending === id ? <Loader2 aria-hidden className="h-4 w-4 animate-spin" />
                : picked && <Check aria-hidden className="h-4 w-4 text-ra-accent" />}
              <span className="font-medium">{name}</span>
              {pending === id ? (
                <span className="text-xs text-ra-text-secondary">切换中…</span>
              ) : picked ? (
                <span className={inline ? "sr-only" : "text-xs text-ra-text-secondary"}>已选用</span>
              ) : null}
            </button>
          );
        })}
        <Link
          to="/settings/resources"
          data-testid="configure-executors-link"
          className="inline-flex min-h-8 items-center rounded-md px-2 text-xs text-ra-text-tertiary hover:bg-ra-light/60 hover:text-ra-text-secondary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
        >
          配置
        </Link>
      </div>
      {error ? (
        <p role="alert" data-testid="executor-switch-error" className="mt-2 text-xs leading-5 text-ra-status-error">
          {explainShort(error)}
        </p>
      ) : pending ? (
        <p role="status" className="mt-2 text-xs leading-5 text-ra-text-secondary">
          正在切换执行器，请稍等。
        </p>
      ) : null}
    </fieldset>
  );
}

const reason = {
  login: "没有检测到登录",
  model: "当前账号用不了所选模型",
  access: "助手未能验证账号",
  unavailable: "之前选的助手暂时不可用",
  unfinished: "助手没能完成这次修改",
  stopped: "你已停止这次任务",
  interrupted: "上次运行意外中断",

};

export function AssistantRecovery({ goal, status }: { goal: PlatformGoal; status: DesktopAssistantStatus }) {
  const choice = useAssistantChoice();
  const draft = useCreateGoalDraft();
  const navigate = useNavigate();
  const recovery = goal.assistant_recovery;
  if (!recovery || goal.status !== "BLOCKED") return null;
  const busy = choice.isPending || draft.isPending;
  const rejected = recovery.issue === "model";
  const failedExecutor = recovery.failed_executor ?? goal.executor_kind;
  const failedBinding = recovery.failed_binding ?? goal.binding_ref;
  const hasAlternative = Object.entries(status).some(([key, state]) =>
    key !== failedExecutor && state === "managed_login_ready");

  function choose(executor: DesktopAssistant) {
    if (busy || !recovery) return;
    draft.reset();
    choice.mutate(executor, {
      onSuccess: ({ bindingRef }) => {
        if (rejected && bindingRef === failedBinding) return;
        draft.mutate({
          objective: goal.objective, repository: goal.repository, executorKind: executor,
          continueFrom: recovery.source_task_id,
          bindingRef, autonomyHours: 2, operationId: `${recovery.source_task_id ? "resume" : "switch"}-${recovery.task_id}-${executor}`,
        }, { onSuccess: (next) => navigate(`/approvals?goal=${encodeURIComponent(next.id)}`) });
      },
    });
  }

  return (
    <section aria-label="换助手继续">
      <h3 className="font-medium text-ra-text">{reason[recovery.issue]}{recovery.issue === "stopped" || recovery.issue === "interrupted" ? "。可以接着做。" : "，已停止，不会自动重试。"}</h3>
      <p className="mt-1 leading-6 text-ra-text-secondary">
        {recovery.file_count
          ? `已保留 ${recovery.file_count} 个文件的改动。接着做时会带上这份草稿，完成后一起检查。`
          : recovery.file_count === 0 ? "中断前还没有写入改动，会从上次选定的版本重新开始。"
          : "换助手会保留原需求和项目，从已保存的版本开始。"}确认后才会运行。
      </p>
      <div className="mt-3 flex flex-wrap gap-2">
        {(Object.keys(ASSISTANTS) as DesktopAssistant[]).map((key) => {
          if (!status[key] || (rejected && hasAlternative && key === failedExecutor)) return null;
          const ready = status[key] === "managed_login_ready";
          return (
            <button key={key} type="button" disabled={busy} onClick={() => choose(key)}
              className={cn("inline-flex min-h-10 items-center gap-2 rounded-lg border px-3 focus-visible:ring-2 focus-visible:ring-ra-accent disabled:opacity-60",
                ready ? "border-ra-accent bg-ra-light text-ra-text" : "border-ra-border text-ra-text-secondary")}>
              {busy && choice.variables === key && <Loader2 aria-hidden className="h-4 w-4 animate-spin" />}
              {key === failedExecutor ? recovery.file_count !== undefined && ready && !rejected ? "继续用" : "重新检查" : "换用"} {ASSISTANTS[key]}
              {!ready && <span className="text-xs">{assistantState(status[key])}</span>}
            </button>
          );
        })}
      </div>
      {rejected && !hasAlternative && <p className="mt-2 text-xs text-ra-text-secondary">
        请先登录其他助手，或在设置里换个模型后重新检查。
      </p>}
      {choice.error && <p role="alert" className="mt-2 text-ra-status-error">{explain(choice.error)}</p>}
      {rejected && choice.data?.bindingRef === failedBinding && <p role="alert">这个选择仍会使用刚才被拒绝的模型，请换一个助手。</p>}
      {draft.isError && <p role="alert">没能确认起始版本，已停止。原任务记录还在。</p>}
    </section>
  );
}

export function ContinueVersion({ taskId, repository }: { taskId: string; repository: string }) {
  const [objective, setObjective] = useState("");
  const [operation, setOperation] = useState(() => crypto.randomUUID());
  const assistants = usePlatformStatus().data?.desktop_assistants;
  const choice = useAssistantChoice();
  const draft = useCreateGoalDraft();
  const navigate = useNavigate();
  const busy = choice.isPending || draft.isPending;
  const selected = choice.data;
  return (
    <div className="mt-2 space-y-3 rounded-lg border border-ra-border bg-ra-base p-3">
      <label className="block text-sm font-medium text-ra-text">接下来想怎么改？
        <textarea className="mt-2 block min-h-20 w-full resize-y rounded-lg border border-ra-border bg-ra-base p-2 font-normal"
          maxLength={20000} value={objective} disabled={busy}
          onChange={(event) => { setObjective(event.target.value); setOperation(crypto.randomUUID()); }} />
      </label>
      <p className="text-ra-text-secondary">从这次保存的版本开始。试用时临时改过的内容不会一起带入，旧版本仍然保留。</p>
      {assistants ? <DesktopAssistants status={assistants} selected={selected?.executor}
        error={choice.error}
        disabled={busy} pending={choice.isPending ? choice.variables : undefined}
        onChoose={(executor) => {
          if (executor === "opencode") return;
          setOperation(crypto.randomUUID());
          choice.mutate(executor);
        }} />
        : <p>暂时读不到这台电脑上的助手。请检查桌面服务。</p>}
      <button type="button" disabled={busy || !selected || objective.trim().length < 8}
        className="min-h-9 rounded-lg bg-ra-accent px-3 text-sm text-ra-base disabled:opacity-50"
        onClick={() => {
          if (!selected || busy) return;
          draft.mutate({ objective: objective.trim(), repository, executorKind: selected.executor,
            bindingRef: selected.bindingRef, autonomyHours: 2, operationId: operation, continueFrom: taskId },
          { onSuccess: (result) => navigate(`/approvals?goal=${encodeURIComponent(result.id)}`) });
        }}>下一步，确认修改</button>
      {objective.trim().length < 8 && <span className="ml-2">请写至少 8 个字</span>}
      {draft.isError && <p role="alert">未能确认这个版本，没有开始新任务。请检查项目和保存记录。</p>}
    </div>
  );
}
