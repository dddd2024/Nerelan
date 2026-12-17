import { useEffect, useState } from "react";
import { useQuery, useMutation, useMutationState, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router";
import { AlertTriangle, CheckCircle2, Loader2, Play } from "lucide-react";
import {
  activateOwnerWindow,
  fetchGoal,
  fetchOwnerWindowCard,
  isPlanOnlyFixture,
  preflightOwnerWindow,
  PlatformClientError,
  type OwnerWindowCard,
  type OwnerWindowPreflightResult,
  type PlatformGoal,
} from "@/lib/platform-client";
import { cn } from "@/lib/cn";
import { explainPaidGateway } from "@/lib/runtime-labels";

const CHECK_LABELS: Record<string, string> = {
  request: "窗口参数",
  leftover_claims: "没有残留的执行占用",
  goals: "目标可以执行",
  model_pool: "有可用的模型",
  routing: "每一步都选得到模型",
};

const REASONS: Record<string, string> = {
  owner_window_old_active_claims_hold: "上一个窗口还留着执行占用：等它结束，或在终端里先清理。",
  owner_window_goal_not_admissible: "目标不在可执行状态：只有已生成计划、还没开始执行的目标能启动。",
  owner_window_pool_empty: "没有一个模型绑定可用：请在设置里启用至少一个。",
  owner_window_task_unroutable: "有一步找不到合适的模型：请启用更强的模型，或改计划。",
  owner_window_task_unbound: "有一步没有可用的模型绑定。",
  owner_window_pinned_binding_outside_pool: "目标指定的模型不在本窗口可用的模型里。",
  owner_window_max_tasks_below_planned_tasks: "任务上限小于计划的步数。",
  owner_window_requires_one_repository: "一次只能启动同一个仓库的目标。",
  research_goal_source_conflict: "目标的来源不一致，不能放在同一个执行窗口。",
  owner_window_capability_missing: "计划里有一步需要的能力不在窗口里。",
  owner_window_scope_too_large: "一次启动的范围太大。",
  separate_run_cost_cap_mismatch: "同时进行的运行共用一个费用上限：请用相同的上限。",
};

function reasonText(reason: string): string {
  const code = reason.split(":", 1)[0];
  return REASONS[code] ?? reason;
}

function isAmbiguousActivationError(error: unknown): boolean {
  if (!(error instanceof PlatformClientError) || error.status === 401 || error.status === 403) return false;
  return error.status === 0 || error.status >= 500
    || (error.status >= 200 && error.status < 300);
}

function confirmsLaunch(fresh: PlatformGoal | null, expected: PlatformGoal): boolean {
  return !!fresh && fresh.id === expected.id && !!expected.repository && fresh.repository === expected.repository
    && fresh.revision === expected.revision && typeof fresh.window_id === "string" && !!fresh.window_id.trim()
    && (fresh.status === "RUNNING" || fresh.status === "COMPLETED");
}

function tokens(value: number) {
  return value >= 1_000_000 ? `${(value / 1_000_000).toFixed(value % 1_000_000 ? 1 : 0)}M` : value.toLocaleString("zh-CN");
}

function boundsText(card: OwnerWindowCard) {
  const r = card.request;
  if (r.continuous) return `持续运行，直到你停止 · 同时 ${r.max_concurrent} 个任务`;
  const hours = r.hours >= 48 ? `${Math.round(r.hours / 24)} 天` : `${r.hours} 小时`;
  return [`时长 ${hours}`, `最多 ${r.max_tasks} 个任务`, `每步最多重试 ${r.max_retries} 次`, `同时 ${r.max_concurrent} 个`,
    r.max_token_units ? `Token 上限 ${tokens(r.max_token_units)}` : "Token 不设上限"].join(" · ");
}

/** "- goal T001: free (provider/model, reason)" → "T001 → provider/model（免费）". */
function previewLine(line: string): string {
  const match = /^-\s*\S+\s+(\S+):\s*(\w+)\s*\(([^,)]+)/.exec(line);
  if (!match) return line.replace(/^-\s*/, "");
  const [, task, cost, model] = match;
  const costLabel = cost === "free" ? "免费" : cost === "subscription" ? "订阅额度" : cost === "paid" ? "付费" : cost;
  return `${task} → ${model}（${costLabel}）`;
}

const COST_LABELS: Record<string, string> = { free: "免费", subscription: "订阅额度", paid: "付费" };

/** Start authorizes only the plan on screen: every checked goal must be at the revision shown. */
export function scopeMatchesGoal(report: OwnerWindowPreflightResult | undefined, goal: PlatformGoal): boolean {
  const goals = report?.scope?.goals ?? [];
  return goals.length > 0 && goals.every((entry) => entry.id !== goal.id || entry.revision === goal.revision)
    && goals.some((entry) => entry.id === goal.id);
}

function terminalCommand(card: OwnerWindowCard) {
  const r = card.request;
  const landing = r.capabilities.includes("land_reviewed_pr");
  const capabilities = r.capabilities.filter((capability) => capability !== "land_reviewed_pr");
  return ["python -m reverse_agent.platform_v1.owner_window", ...r.goal_ids.map((id) => `--goal ${id}`),
    ...(r.continuous ? ["--continuous", ...(r.separate_run ? ["--separate-run"] : [])] : [`--hours ${r.hours}`, `--max-tasks ${r.max_tasks}`]), `--max-concurrent ${r.max_concurrent}`,
    `--max-retries ${r.max_retries}`, ...capabilities.map((capability) => `--capability ${capability}`),
    ...(landing ? ["--land-reviewed-pr"] : []),
    ...(r.max_token_units ? [`--max-token-units ${r.max_token_units}`] : [])].join(" ");
}

/**
 * The confirmation card (Owner decision 2026-11-09): pick a preset, read the
 * host's preflight, and Start activates the window. The host checks the card
 * digest against the scope it rereads; Start never sends anything the card did
 * not show. In the Owner's strict mode the card shows the terminal command.
 */
export function StartCard({ goal }: { goal: PlatformGoal }) {
  if (isPlanOnlyFixture(goal.executor_kind)) {
    return (
      <p role="status" className="text-sm text-ra-text-secondary">
        无模型演练只能审阅计划，不能启动运行。需要执行时，请编辑目标配置并选择其他执行模式。
      </p>
    );
  }
  // Each plan owns its activation and readback callbacks. Unmounting detaches late replies.
  return <PlanStart key={JSON.stringify([goal.id, goal.repository, goal.revision])} goal={goal} />;
}

function PlanStart({ goal }: { goal: PlatformGoal }) {
  const [preset, setPreset] = useState("");
  const [concurrency, setConcurrency] = useState<number | null>(null);
  const [separateRun, setSeparateRun] = useState(false);
  const [notice, setNotice] = useState("");
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const cardQuery = useQuery({
    queryKey: ["owner-window-card", goal.id, goal.revision, preset],
    queryFn: () => fetchOwnerWindowCard([goal.id], preset),
    staleTime: 30_000, retry: false,
  });
  const rawCard = cardQuery.data;
  const card = rawCard && {
    ...rawCard, request: {
      ...rawCard.request,
      ...(rawCard.request.continuous && concurrency !== null ? { max_concurrent: concurrency } : {}),
      ...(separateRun && rawCard.request.continuous ? { separate_run: true } : {}),
    },
  };
  const preflightQuery = useQuery<OwnerWindowPreflightResult>({
    queryKey: ["owner-window-preflight", goal.id, goal.revision, card?.preset, card?.request],
    queryFn: () => preflightOwnerWindow(card!.request),
    enabled: Boolean(card), staleTime: 15_000, retry: false,
  });
  const report = preflightQuery.data;
  // Editing a plan or switching pages can temporarily unmount this card.
  // Keep the in-flight request and a lost acknowledgement tied to this revision.
  const activationKey = ["owner-window-activation", goal.id, goal.repository, goal.revision];
  const last = useMutationState({
    filters: { mutationKey: activationKey, exact: true },
    select: ({ state }) => isAmbiguousActivationError(state.error) ? "unconfirmed" : state.status,
  }).at(-1);
  const start = useMutation({
    mutationKey: activationKey,
    mutationFn: async () => {
      const window = await activateOwnerWindow(card!.request, report!.card_digest!);
      if (typeof window?.id !== "string" || !window.id.trim()) {
        // A successful transport with an unreadable receipt is still ambiguous.
        throw new PlatformClientError(0, "invalid_response", "invalid_response");
      }
      return window;
    },
    retry: false,
    onError: (error) => {
      if (error instanceof PlatformClientError && error.code === "owner_window_scope_changed") {
        setNotice("你确认之后范围变了（计划、模型或参数），已重新检查，请再看一遍再开始。");
        // Reload the goal itself, not only the check: Start must never authorize a plan not on screen.
        void queryClient.invalidateQueries({ queryKey: ["goals", goal.id] });
        void queryClient.invalidateQueries({ queryKey: ["owner-window-card", goal.id] });
        void preflightQuery.refetch();
      }
    },
  });
  const pending = last === "unconfirmed" || isAmbiguousActivationError(start.error);
  const locked = pending || last === "pending" || last === "success" || start.isPending || start.isSuccess;
  // A manual GET must not reuse a cached Goal or an in-flight read from before Start.
  const check = useMutation({ mutationFn: () => fetchGoal(goal.id), retry: false });
  const openGoal = () => {
    void queryClient.invalidateQueries({ queryKey: ["goals"] });
    void queryClient.invalidateQueries({ queryKey: ["platform"] });
    navigate(`/?goal=${encodeURIComponent(goal.id)}`);
  };

  function activate() {
    // The cache changes synchronously. A second click can precede React's disabled render.
    const latest = queryClient.getMutationCache().findAll({ mutationKey: activationKey, exact: true }).at(-1)?.state;
    if (!canStart || latest?.status === "pending" || latest?.status === "success"
        || isAmbiguousActivationError(latest?.error)) return;
    setNotice("");
    start.mutate(undefined, { onSuccess: openGoal });
  }

  const failed = report?.checks.filter((check) => !check.ok) ?? [];
  const offerTrial = Boolean(card?.request.continuous && card.presets.trial
    && failed.length === 1 && failed[0].reason === "research_goal_local_only"
    && report?.warnings?.some((warning) => warning.warning === "research_goal_local_only"));
  const canPublish = report?.ok && card?.request.capabilities.includes("open_draft_pr");
  const repositoryBlocked = failed.some((check) => check.reason.split(":", 1)[0] === "owner_window_requires_one_repository");
  const terminal = card?.confirmation === "terminal" || report?.confirmation === "terminal";
  const stale = Boolean(report?.scope) && !scopeMatchesGoal(report, goal);
  const canStart = Boolean(card && report?.ok && report.card_digest && scopeMatchesGoal(report, goal)
    && !terminal && !locked);
  useEffect(() => {
    // The host checked a newer plan than the one shown: bring the shown plan up to date.
    if (stale) void queryClient.invalidateQueries({ queryKey: ["goals", goal.id] });
  }, [stale, queryClient, goal.id, report?.card_digest]);

  return (
    <section data-testid="start-card" aria-label="开始执行" className="mt-6 rounded-2xl border border-ra-border bg-ra-light/30 p-4">
      <h3 className="text-sm font-medium text-ra-text">开始执行</h3>
      <p className="mt-1 text-xs text-ra-text-secondary">
        {card?.request.continuous
          ? "开始后持续处理任务，直到你停止。账户额度不足时会等待或换用可用账户。"
          : "预检通过后点「开始」。窗口到期、任务数或 Token 用完就会停下。"}
        {report?.scope?.research_local_only
          ? "本地科研结果只保存到本地，不会开 PR。"
          : canPublish && (card?.request.capabilities.includes("land_reviewed_pr")
            ? "符合发布条件的变更在独立审查与门禁通过后自动合并。"
            : "符合发布条件时只开 Draft PR。")}
        不用付费 API。
      </p>
      {goal.repository ? (
        <p data-testid="start-repository" className="mt-1 text-xs text-ra-text-tertiary">仓库：{goal.repository}</p>
      ) : null}

      {cardQuery.isError ? (
        <p role="alert" className="mt-3 text-sm text-ra-status-error">{(cardQuery.error as Error).message}</p>
      ) : null}

      {card ? (
        <>
          {(!card.request.continuous || offerTrial) && <div role="radiogroup" aria-label="执行窗口" className="mt-3 flex flex-wrap gap-2">
            {Object.entries(card.presets).map(([name, values]) => (
              <button key={name} type="button" role="radio" aria-checked={card.preset === name}
                disabled={locked} data-testid={`start-preset-${name}`}
                onClick={() => { setNotice(""); setPreset(name); }}
                className={cn("rounded-lg border px-3 py-1.5 text-sm",
                  card.preset === name ? "border-ra-accent bg-ra-accent/10 text-ra-text" : "border-ra-border text-ra-text-secondary hover:bg-ra-tertiary")}>
                {values.label ?? name}
              </button>
            ))}
          </div>}
          {card.request.continuous && <label className="mt-3 flex items-center gap-2 text-sm text-ra-text-secondary">
            同时执行
            <select aria-label="同时执行的任务数" disabled={locked} value={card.request.max_concurrent}
              onChange={(event) => setConcurrency(Number(event.target.value))}
              className="rounded border border-ra-border bg-ra-base px-2 py-1">
              {Array.from({ length: 8 }, (_, index) => index + 1).map((value) => <option key={value} value={value}>{value}</option>)}
            </select>
            个任务
          </label>}
          {card.request.continuous && <label className="mt-2 flex items-center gap-2 text-sm text-ra-text-secondary">
            <input type="checkbox" data-testid="start-separate-run" disabled={locked} checked={separateRun}
              onChange={(event) => { setNotice(""); setSeparateRun(event.target.checked); }} />
            另开一个独立的运行（不加入已有运行，并发总数和费用上限共用）
          </label>}
          <p data-testid="start-bounds" className="mt-2 text-xs text-ra-text-secondary">{boundsText(card)}</p>
        </>
      ) : cardQuery.isPending ? (
        <p className="mt-3 flex items-center gap-2 text-xs text-ra-text-tertiary"><Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />正在读取执行窗口选项…</p>
      ) : null}

      {preflightQuery.isFetching && !report ? (
        <p className="mt-3 flex items-center gap-2 text-xs text-ra-text-tertiary"><Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />主机正在检查能不能启动…</p>
      ) : null}
      {preflightQuery.isError ? (
        <p role="alert" className="mt-3 text-sm text-ra-status-error">{(preflightQuery.error as Error).message}</p>
      ) : null}

      {report ? (
        <div data-testid="start-preflight" className="mt-3 space-y-2">
          {failed.length === 0 ? (
            <p className="flex items-center gap-2 text-sm text-ra-status-running">
              <CheckCircle2 className="h-4 w-4" aria-hidden="true" />{locked ? "启动前检查已通过。" : "检查通过，可以开始。"}
            </p>
          ) : (
            <ul className="space-y-1">
              {failed.map((check) => (
                <li key={check.check} data-testid={`start-check-${check.check}`} className="flex items-start gap-2 text-sm text-ra-status-error" title={check.reason}>
                  <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
                  <span>{check.reason === "research_goal_local_only"
                    ? "本地科研目标不能新开带自动合并权限的窗口。"
                    : `${CHECK_LABELS[check.check] ?? check.check}：${reasonText(check.reason)}`}</span>
                </li>
              ))}
            </ul>
          )}
          {repositoryBlocked ? (
            <p role="status" data-testid="start-blocked-one-repository" className="text-xs text-ra-status-warning">
              {goal.repository || "这个仓库"} 的目标无法加入其他仓库的运行。
              {card?.request.continuous && !separateRun
                ? "可勾选「另开一个独立的运行」，与现有运行共用并发和费用上限。"
                : "请检查运行范围，或等当前运行结束后再试。"}
            </p>
          ) : null}
          {report.warnings?.filter((warning) => warning.warning !== "research_goal_local_only" || offerTrial).map((warning) => (
            <p key={`${warning.warning}-${warning.goal_id ?? ""}`} className="text-xs text-ra-status-warning">
              {warning.warning === "goal_unpublishable"
                ? "注意：计划里没有把检查过的结果交给审查的步骤，完成后不会自动开 Draft PR。"
                : warning.detail ?? warning.warning}
            </p>
          ))}
          {stale ? (
            <p role="status" data-testid="start-stale" className="text-xs text-ra-status-warning">
              计划刚被修改过，页面上的计划还不是主机检查的那一版：正在刷新，刷新后再开始。
            </p>
          ) : null}
          {!card?.request.continuous && report.scope?.pool?.length ? (
            <div data-testid="start-pool" className="text-xs text-ra-text-secondary">
              <p>本窗口可以用这些模型（{report.scope.pool.length} 个），执行时会在其中挑选：</p>
              <ul className="mt-1 space-y-0.5">
                {report.scope.pool.map((entry) => (
                  <li key={entry.binding}>
                    {entry.model || entry.binding} · {entry.executor}（{COST_LABELS[entry.cost] ?? entry.cost}{entry.weekly_paced ? "，按周配额节奏" : ""}）
                  </li>
                ))}
              </ul>
              {report.scope.pool_skipped?.length ? (
                <p data-testid="start-pool-skipped" className="mt-1 text-ra-text-tertiary">
                  不会使用：{explainPaidGateway(report.scope.pool_skipped.join("、"))}
                </p>
              ) : null}
            </div>
          ) : null}
          {!card?.request.continuous && report.preview.length > 0 ? (
            <details className="text-xs text-ra-text-tertiary">
              <summary className="cursor-pointer select-none hover:text-ra-text-secondary">每一步预计用的模型（{report.preview.length}）</summary>
              <ul className="mt-1 space-y-0.5" data-testid="start-preview">
                {report.preview.map((line) => <li key={line}>{previewLine(line)}</li>)}
              </ul>
            </details>
          ) : null}
        </div>
      ) : null}

      {notice ? <p role="status" className="mt-3 text-sm text-ra-status-warning">{notice}</p> : null}
      {pending ? (
        <div data-testid="start-pending" className="mt-3 space-y-2">
          <p role="status" className="text-sm text-ra-status-warning">
            尚未收到启动确认。目标可能已经开始执行。
          </p>
          <button type="button" data-testid="start-check" disabled={check.isPending}
            onClick={() => check.mutate(undefined, {
              onSuccess: (fresh) => { if (confirmsLaunch(fresh, goal)) openGoal(); },
            })}
            className="inline-flex items-center gap-2 rounded-lg border border-ra-border px-3 py-1.5 text-sm text-ra-text-secondary hover:bg-ra-tertiary disabled:opacity-50">
            {check.isPending ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> : null}
            查看启动结果
          </button>
          {check.isError || (check.isSuccess && !confirmsLaunch(check.data, goal)) ? (
            <p role="status" data-testid="start-check-notice" className="text-xs text-ra-status-warning">
              {check.isError ? "暂时读不到目标状态，请稍后再查。" : "还没有确认这版计划的启动结果，请稍后再查。"}
            </p>
          ) : null}
        </div>
      ) : null}
      {start.isError && !pending && !(start.error instanceof PlatformClientError && start.error.code === "owner_window_scope_changed") ? (
        <p role="alert" data-testid="start-error" className="mt-3 text-sm text-ra-status-error">{(start.error as Error).message}</p>
      ) : null}

      {terminal && card ? (
        <div data-testid="start-terminal" className="mt-3 text-xs text-ra-text-secondary">
          <p>设置里打开了严格确认：请在主机终端运行下面的命令，并输入它显示的确认码。</p>
          <code className="mt-1 block break-all rounded-lg border border-ra-border bg-ra-base p-2 font-mono">{terminalCommand(card)}</code>
        </div>
      ) : (
        <button type="button" data-testid="start-button" disabled={!canStart} onClick={activate}
          className="mt-4 inline-flex items-center gap-2 rounded-lg bg-ra-accent px-4 py-2 text-sm font-medium text-ra-base disabled:opacity-50">
          {start.isPending ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> : <Play className="h-4 w-4" aria-hidden="true" />}
          {start.isPending ? "正在启动…" : "开始"}
        </button>
      )}
    </section>
  );
}
