import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Plus, Send, X } from "lucide-react";
import { PermissionSelector } from "@/components/permission-selector";
import { AuthorizationSummary } from "@/components/authorization-summary";
import { CustomPolicyEditor } from "@/components/custom-policy-editor";
import { useBindings } from "@/hooks/use-model-access";
import { useRepositories } from "@/hooks/use-repositories";
import type { Repository } from "@/hooks/use-repositories";
import { profileToPolicy } from "@/lib/profile-mapper";
import { useStartAutoRoutedGoal } from "@/hooks/use-auto-route";
import {
  autoRouteIsReady,
  autoRouteObjective,
  manualRouteNeedsBinding,
  manualRouteRepository,
  type AutoRoutedSubmission,
  type ManualRoutedSubmission,
  type TaskExecutorKind,
  type TaskRoutingMode,
} from "@/lib/task-routing";
import type { PolicyContract, PermissionMode } from "@/types";
import { cn } from "@/lib/cn";
import { taskCopy } from "@/lib/ui-locale";

interface ExecutorOption {
  value: TaskExecutorKind;
  label: string;
  description: string;
}

const EXECUTOR_OPTIONS: ExecutorOption[] = [
  {
    value: "opencode",
    label: "OpenCode (真实执行)",
    description: "OpenCode · 通过绑定选择模型",
  },
  {
    value: "claude_code",
    label: "Claude Code (Claude 账号)",
    description: "Claude Code · 使用已登录的 Claude 账号，仅单任务模式",
  },
  {
    value: "codex",
    label: "Codex (ChatGPT 账号)",
    description: "Codex · 使用已登录的 ChatGPT 账号，仅单任务模式",
  },
  {
    value: "deterministic_fixture",
    label: "Deterministic Fixture (测试)",
    description: "确定性模拟执行，仅用于测试",
  },
];

const FOCUSABLE =
  "button, [href], input, select, textarea, [tabindex]:not([tabindex='-1'])";

interface NewTaskComposerProps {
  open: boolean;
  onClose: () => void;
  /**
   * A deliberate manual pin.
   *
   * The caller creates the pinned Task from this submission. The automatic
   * path is not reported here: the composer starts that Goal itself, on the
   * agent-team channel the host actually routes by task traits.
   */
  onSubmit?: (input: ManualRoutedSubmission) => void | Promise<void>;
}

/**
 * New work composer (#1269).
 *
 * The host routes a model per task only on the agent-team Goal path
 * (`orchestration_mode = "agent_team"`, no pinned binding): the planner splits
 * the Goal and `model_router.select_model` picks a binding for every step,
 * recording it as `MODEL_SELECTED`. The single Task endpoint dispatches on
 * `executor_kind` and one pinned `binding_ref` and never consults the router.
 *
 * So the composer offers that agent-team path first and by default, and keeps
 * the pinned executor as an explicit advanced choice. It never labels a pinned
 * Task as "automatic".
 */
export function NewTaskComposer({
  open,
  onClose,
  onSubmit,
}: NewTaskComposerProps) {
  const [routingMode, setRoutingMode] = useState<TaskRoutingMode>("auto");
  const [title, setTitle] = useState("");
  const [objective, setObjective] = useState("");
  const [executorChoice, setExecutorChoice] = useState<TaskExecutorKind>("opencode");
  const [selectedBindingId, setSelectedBindingId] = useState("");
  const [selectedRepositoryUrl, setSelectedRepositoryUrl] = useState("");
  const [permissionMode, setPermissionMode] = useState<PermissionMode>(
    "ASK_FOR_APPROVAL",
  );
  const [customPolicy, setCustomPolicy] = useState<PolicyContract | null>(null);
  const [showCustomEditor, setShowCustomEditor] = useState(false);
  const [dataReceived, setDataReceived] = useState(false);
  const [repoDataReceived, setRepoDataReceived] = useState(false);
  const [userInteracted, setUserInteracted] = useState(false);
  const [starting, setStarting] = useState(false);
  const [startError, setStartError] = useState<string | null>(null);

  const dialogRef = useRef<HTMLDivElement>(null);
  const previouslyFocused = useRef<HTMLElement | null>(null);
  const onCloseRef = useRef(onClose);

  // `onClose` is usually a fresh arrow on every parent render. The focus
  // effect must not depend on it, or it would re-run on every state change,
  // steal the focus back to the first field and lose the element the focus
  // has to be returned to.
  useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);

  const startAutoGoal = useStartAutoRoutedGoal();

  const manualMode = routingMode === "manual";
  const isOpenCode = executorChoice !== "deterministic_fixture";
  const needsRepository = !manualMode || isOpenCode;
  const needsBinding = manualMode && manualRouteNeedsBinding(executorChoice);

  const bindingsQuery = useBindings({ enabled: manualMode });
  const reposQuery = useRepositories({ enabled: needsRepository });
  const executorBindings = useMemo(
    () =>
      (bindingsQuery.data ?? []).filter(
        (b) => b.enabled && !b.dispatchBlock && b.executorId === executorChoice,
      ),
    [bindingsQuery.data, executorChoice],
  );
  const repositories: Repository[] = useMemo(
    () => (Array.isArray(reposQuery.data) ? reposQuery.data : []),
    [reposQuery.data],
  );

  useEffect(() => {
    if (dataReceived || userInteracted || !manualMode) {
      return;
    }
    if (bindingsQuery.data === undefined) {
      return;
    }
    const usable = executorBindings.length > 0 ? executorBindings[0] : null;
    if (usable) {
      setSelectedBindingId(usable.bindingId);
    }
    setDataReceived(true);
  }, [
    bindingsQuery.data,
    executorBindings,
    dataReceived,
    userInteracted,
    manualMode,
  ]);

  useEffect(() => {
    if (repoDataReceived || userInteracted || !needsRepository) return;
    if (reposQuery.data === undefined) return;
    if (repositories.length > 0) {
      setSelectedRepositoryUrl(repositories[0].html_url);
    }
    setRepoDataReceived(true);
  }, [
    reposQuery.data,
    repositories,
    repoDataReceived,
    userInteracted,
    needsRepository,
  ]);

  /* The composer is a modal: it takes the focus, keeps it, and gives it back
     on close. Escape closes it, and Tab never leaves the dialog. */
  useEffect(() => {
    if (!open) return;
    previouslyFocused.current = document.activeElement as HTMLElement | null;
    const node = dialogRef.current;
    node?.querySelector<HTMLElement>(FOCUSABLE)?.focus();

    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onCloseRef.current();
        return;
      }
      if (event.key !== "Tab" || !node) return;
      const items = Array.from(node.querySelectorAll<HTMLElement>(FOCUSABLE)).filter(
        (element) => !element.hasAttribute("disabled"),
      );
      if (items.length === 0) return;
      const first = items[0];
      const last = items[items.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", onKey);
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      document.removeEventListener("keydown", onKey);
      document.body.style.overflow = previousOverflow;
      previouslyFocused.current?.focus?.();
    };
  }, [open]);

  const handlePermissionChange = useCallback(
    (mode: PermissionMode) => {
      if (mode === "CUSTOM") {
        setPermissionMode("CUSTOM");
        setShowCustomEditor(true);
      } else {
        setPermissionMode(mode);
        setCustomPolicy(null);
      }
    },
    [],
  );

  const handleCustomPolicyChange = useCallback(
    (updated: PolicyContract) => {
      setCustomPolicy(updated);
    },
    [],
  );

  const handleCustomEditorClose = useCallback(() => {
    setShowCustomEditor(false);
  }, []);

  const handleRepositoryChange = useCallback(
    (event: React.ChangeEvent<HTMLSelectElement>) => {
      setUserInteracted(true);
      setSelectedRepositoryUrl(event.target.value);
    },
    [],
  );

  const handleRoutingModeChange = useCallback((mode: TaskRoutingMode) => {
    setRoutingMode(mode);
    // Switching the routing mode is not a binding or repository choice.
    // Marking the form as touched here would suppress the automatic
    // pre-selection of the first usable binding and repository, which the
    // advanced path depends on.
  }, []);

  if (!open) return null;

  const policy: PolicyContract = customPolicy
    ? customPolicy
    : profileToPolicy(permissionMode);

  const selectedBinding = executorBindings.find(
    (b) => b.bindingId === selectedBindingId,
  );

  const selectedRepository = repositories.find(
    (r) => r.html_url === selectedRepositoryUrl,
  );

  const autoObjective = autoRouteObjective(title, objective);
  const autoReady = autoRouteIsReady(title, objective, selectedRepository?.full_name ?? "");
  const manualBindingReady =
    !needsBinding ||
    (executorBindings.length > 0 &&
      executorBindings.some((b) => b.bindingId === selectedBindingId));
  const manualReady =
    !needsRepository ||
    (executorChoice === "codex" || executorChoice === "claude_code"
      ? Boolean(selectedRepository?.full_name)
      : Boolean(selectedRepositoryUrl.trim()));
  const canSubmit = manualMode
    ? Boolean(title.trim() && manualBindingReady && manualReady)
    : Boolean(title.trim() && autoReady && !starting);

  const blockedReason = !title.trim()
    ? null
    : manualMode
      ? !manualBindingReady
        ? "高级模式需要选择一个可用的模型绑定。"
        : !manualReady
          ? "请选择要执行的仓库。"
          : null
      : autoReady
        ? null
        : `任务目标至少需要 8 个字，当前 ${autoObjective.length} 个。`;

  const handleSubmit = async () => {
    if (!canSubmit) return;
    const idempotencyKey = crypto.randomUUID();
    if (manualMode) {
      const submission: ManualRoutedSubmission = {
        routingMode: "manual",
        title: title.trim(),
        executorKind: executorChoice,
        bindingRef: needsBinding ? selectedBindingId : undefined,
        repository: manualRouteRepository(
          executorChoice,
          selectedRepositoryUrl,
          selectedRepository?.full_name,
        ),
        permissionProfile: permissionMode,
        policy,
        idempotencyKey,
      };
      void onSubmit?.(submission);
      onClose();
      return;
    }
    const submission: AutoRoutedSubmission = {
      routingMode: "auto",
      title: title.trim(),
      objective: autoObjective,
      repository: selectedRepository?.full_name ?? "",
      permissionProfile: permissionMode,
      policy,
      idempotencyKey,
    };
    setStarting(true);
    setStartError(null);
    try {
      await startAutoGoal.mutateAsync(submission);
      onClose();
    } catch (cause) {
      setStartError(
        cause instanceof Error ? cause.message : "启动失败，请重试或改用手动模式。",
      );
    } finally {
      setStarting(false);
    }
  };

  return (
    <div
      data-testid="new-task-composer"
      className="fixed inset-0 z-[100] flex items-end justify-center bg-black/30 p-0 sm:items-center sm:p-4"
    >
      <button
        type="button"
        aria-label="关闭"
        tabIndex={-1}
        onClick={onClose}
        className="absolute inset-0"
      />
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="new-task-composer-title"
        data-testid="new-task-composer-content"
        className={cn(
          "relative flex w-full max-w-2xl flex-col",
          "max-h-[92vh] overflow-y-auto rounded-t-2xl sm:rounded-2xl",
          "border border-ra-border bg-ra-sidebar p-4 pt-3 shadow-[var(--ra-shadow-3)]",
        )}
      >
        <div className="flex w-full items-center gap-2">
          <Plus className="h-4 w-4 text-ra-accent" aria-hidden="true" />
          <h2
            id="new-task-composer-title"
            className="text-sm font-semibold text-ra-text-secondary"
          >
            新建任务
          </h2>
          <button
            type="button"
            aria-label="关闭"
            onClick={onClose}
            className="ml-auto rounded-md p-1 text-ra-text-tertiary hover:bg-ra-tertiary hover:text-ra-text focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>

        <div className="mt-3 w-full">
          <label
            htmlFor="task-title"
            className="mb-1 block text-xs text-ra-text-tertiary"
          >
            任务标题
          </label>
          <input
            id="task-title"
            type="text"
            value={title}
            onChange={(event) => {
              setTitle(event.target.value);
            }}
            placeholder="描述您的任务…"
            className={cn(
              "w-full rounded-md border border-ra-border bg-ra-input",
              "px-3 py-1.5 text-sm text-ra-text placeholder-ra-text-tertiary",
              "focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent",
            )}
            data-testid="task-title-input"
          />
        </div>

        {!manualMode && (
          <div className="mt-3 w-full">
            <label
              htmlFor="task-objective"
              className="mb-1 block text-xs text-ra-text-tertiary"
            >
              任务目标
            </label>
            <textarea
              id="task-objective"
              rows={3}
              value={objective}
              onChange={(event) => {
                setObjective(event.target.value);
              }}
              placeholder="说明要完成什么、怎么算完成（规划器会据此拆分步骤）"
              className={cn(
                "w-full resize-y rounded-md border border-ra-border bg-ra-input",
                "px-3 py-2 text-sm text-ra-text placeholder-ra-text-tertiary",
                "focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent",
              )}
              data-testid="task-objective-input"
            />
            <p className="mt-1 text-xs text-ra-text-tertiary">
              留空时用上面的标题作为目标。
            </p>
          </div>
        )}

        <div className="mt-3 w-full" data-testid="task-routing-mode">
          <span className="mb-1 block text-xs text-ra-text-tertiary">路由方式</span>
          <div className="flex flex-col gap-1">
            <label
              htmlFor="task-routing-auto"
              data-testid="routing-option-auto"
              className={cn(
                "flex cursor-pointer flex-col gap-1 rounded-md border px-3 py-2",
                "border-ra-border focus-within:ring-2 focus-within:ring-ra-accent",
                routingMode === "auto" ? "border-ra-accent bg-ra-tertiary" : "bg-ra-input",
              )}
            >
              <span className="flex items-start gap-2">
                <input
                  id="task-routing-auto"
                  type="radio"
                  name="task-routing"
                  value="auto"
                  checked={routingMode === "auto"}
                  onChange={() => handleRoutingModeChange("auto")}
                  className="mt-0.5"
                />
                <span className="text-sm text-ra-text">自动路由（推荐）</span>
              </span>
              <span className="pl-6 text-xs text-ra-text-tertiary">
                规划器拆分步骤，每一步按任务类型和难度选模型，并记录实际使用的模型。
              </span>
            </label>
            <label
              htmlFor="task-routing-manual"
              data-testid="routing-option-manual"
              className={cn(
                "flex cursor-pointer flex-col gap-1 rounded-md border px-3 py-2",
                "border-ra-border focus-within:ring-2 focus-within:ring-ra-accent",
                routingMode === "manual" ? "border-ra-accent bg-ra-tertiary" : "bg-ra-input",
              )}
            >
              <span className="flex items-start gap-2">
                <input
                  id="task-routing-manual"
                  type="radio"
                  name="task-routing"
                  value="manual"
                  checked={routingMode === "manual"}
                  onChange={() => handleRoutingModeChange("manual")}
                  className="mt-0.5"
                />
                <span className="text-sm text-ra-text">高级：手动指定执行器</span>
              </span>
              <span className="pl-6 text-xs text-ra-text-tertiary">
                固定一个执行器和模型绑定；主机不会为这一步重新选模型。
              </span>
            </label>
          </div>
          <p
            className="mt-2 rounded-md border border-ra-border bg-ra-base/40 px-3 py-2 text-xs leading-5 text-ra-text-tertiary"
            data-testid="routing-note"
          >
            {manualMode
              ? "手动模式只运行单个任务，绑定固定不变；需要按步骤动态选模型时请用自动路由。"
              : "自动路由走的是多智能体目标通道：主机按每一步的类型、难度和上下文选择模型，运行记录里会写明实际使用的绑定。"}
          </p>
        </div>

        {manualMode && (
          <div className="mt-3 w-full" data-testid="executor-selector">
            <span className="mb-1 block text-xs text-ra-text-tertiary">执行器</span>
            <div className="flex flex-col gap-1">
              {EXECUTOR_OPTIONS.map((option) => (
                <label
                  key={option.value}
                  data-testid={`executor-option-${option.value}`}
                  aria-label={option.label}
                  className={cn(
                    "flex cursor-pointer items-start gap-2 rounded-md border px-3 py-2",
                    "border-ra-border focus-within:ring-2 focus-within:ring-ra-accent",
                    executorChoice === option.value
                      ? "border-ra-accent bg-ra-tertiary"
                      : "bg-ra-input",
                  )}
                >
                  <input
                    type="radio"
                    name="task-executor"
                    value={option.value}
                    checked={executorChoice === option.value}
                    onChange={() => {
                      setExecutorChoice(option.value);
                      setSelectedBindingId("");
                      setUserInteracted(true);
                    }}
                    className="mt-0.5"
                  />
                  <span className="flex flex-col">
                    <span className="text-sm text-ra-text">{option.label}</span>
                    <span className="text-xs text-ra-text-tertiary">
                      {option.description}
                    </span>
                  </span>
                </label>
              ))}
            </div>
          </div>
        )}

        {manualMode && isOpenCode && (
          <div className="mt-3 w-full">
            <p
              data-testid="opencode-model-note"
              className="mb-3 rounded-md border border-ra-border bg-ra-base/40 px-3 py-2 text-xs leading-5 text-ra-text-tertiary"
            >
              {executorChoice === "codex" || executorChoice === "claude_code"
                ? "实际模型由所选绑定决定，使用已有 CLI 账号登录；不自动切换其他执行器。"
                : "实际模型由所选绑定决定；启动参数仅用于空绑定兼容。"}
            </p>
            <div className="mb-3 w-full">
              <label
                htmlFor="task-opencode-binding"
                className="mb-1 block text-xs text-ra-text-tertiary"
              >
                模型绑定
              </label>
              <div className="flex flex-col gap-1">
                <select
                  id="task-opencode-binding"
                  aria-label="模型绑定"
                  value={selectedBindingId}
                  onChange={(event) => {
                    setUserInteracted(true);
                    setSelectedBindingId(event.target.value);
                  }}
                  disabled={bindingsQuery.isLoading || executorBindings.length === 0}
                  data-testid="task-opencode-binding-select"
                  className={cn(
                    "w-full rounded-md border border-ra-border bg-ra-input",
                    "px-3 py-1.5 text-sm text-ra-text",
                    "focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent",
                    "disabled:cursor-not-allowed disabled:opacity-50",
                  )}
                >
                  {bindingsQuery.isLoading && <option value="">正在加载…</option>}
                  {!bindingsQuery.isLoading && executorBindings.length === 0 && (
                    <option value="">请先在设置中创建模型绑定</option>
                  )}
                  {executorBindings.map((binding) => (
                    <option key={binding.bindingId} value={binding.bindingId}>
                      {binding.name} · {binding.modelId}
                    </option>
                  ))}
                </select>
              </div>
              {bindingsQuery.isError && (
                <p role="alert" className="mt-1 text-xs text-ra-status-error">
                  绑定加载失败
                </p>
              )}
              {!bindingsQuery.isLoading && executorBindings.length === 0 && (
                <p
                  className="mt-1 text-xs text-ra-status-warning"
                  data-testid="no-binding-hint"
                >
                  没有可用的模型绑定，请前往设置创建。
                </p>
              )}
              {selectedBinding && (
                <p
                  className="mt-1 text-xs text-ra-text-tertiary"
                  data-testid="selected-binding-info"
                >
                  已选：{selectedBinding.name} · {selectedBinding.modelId}
                </p>
              )}
            </div>
          </div>
        )}

        {needsRepository && (
          <div className="mt-3 w-full">
            <label
              htmlFor="task-opencode-repository"
              className="mb-1 block text-xs text-ra-text-tertiary"
            >
              GitHub 仓库
            </label>
            <div className="flex flex-col gap-1">
              <select
                id="task-opencode-repository"
                aria-label="GitHub 仓库"
                value={selectedRepositoryUrl}
                onChange={handleRepositoryChange}
                disabled={reposQuery.isLoading}
                data-testid="task-opencode-repository-select"
                className={cn(
                  "w-full rounded-md border border-ra-border bg-ra-input",
                  "px-3 py-1.5 text-sm text-ra-text",
                  "focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent",
                  "disabled:cursor-not-allowed disabled:opacity-50",
                )}
              >
                {reposQuery.isLoading && (
                  <option value="">正在加载仓库列表…</option>
                )}
                {!reposQuery.isLoading && repositories.length === 0 && (
                  <option value="">
                    无法加载仓库列表，请确认 GitHub 登录状态
                  </option>
                )}
                {repositories.map((repo) => (
                  <option key={repo.full_name} value={repo.html_url}>
                    {repo.full_name}{repo.is_private ? " (私有)" : " (公开)"}
                  </option>
                ))}
              </select>
            </div>
            {reposQuery.isError && (
              <p
                role="alert"
                className="mt-1 text-xs text-ra-status-error"
                data-testid="repository-discovery-error"
              >
                仓库发现失败：{reposQuery.error?.message ?? "未知错误"}。请确认 GitHub CLI 已登录。
              </p>
            )}
            {!reposQuery.isLoading && repositories.length === 0 && (
              <p
                className="mt-1 text-xs text-ra-status-warning"
                data-testid="no-repositories-hint"
              >
                未找到可用的 GitHub 仓库，请确认 GitHub 登录状态。
              </p>
            )}
            {selectedRepository && (
              <p
                className="mt-1 text-xs text-ra-text-tertiary"
                data-testid="selected-repository-info"
              >
                已选：{selectedRepository.full_name} · {selectedRepository.visibility}
              </p>
            )}
          </div>
        )}

        <div className="mt-3 flex w-full flex-col gap-2">
          <PermissionSelector
            value={permissionMode}
            onChange={handlePermissionChange}
            label="权限配置"
            id="permission-mode-composer"
          />
        </div>

        <AuthorizationSummary policy={policy} />

        {startError && (
          <p
            role="alert"
            data-testid="start-error"
            className="mt-3 w-full rounded-md border border-ra-status-error/40 bg-ra-status-error/5 px-3 py-2 text-xs leading-5 text-ra-status-error"
          >
            {startError}
          </p>
        )}

        <div className="mt-3 flex w-full items-center justify-between border-t border-ra-border pt-3">
          <span className="text-xs text-ra-text-tertiary">
            {blockedReason ?? permissionModeLabel(permissionMode)}
          </span>
          <button
            type="button"
            data-testid="submit-new-task"
            onClick={() => {
              void handleSubmit();
            }}
            disabled={!canSubmit}
            className={cn(
              "flex size-[35px] items-center justify-center rounded-full",
              "border border-ra-text-secondary",
              "hover:bg-ra-tertiary disabled:cursor-not-allowed disabled:opacity-50",
              "focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent",
            )}
          >
            <Send
              className={cn(
                "h-4 w-4",
                canSubmit ? "text-ra-text" : "text-ra-text-tertiary",
              )}
              aria-hidden="true"
            />
          </button>
        </div>
      </div>

      {showCustomEditor && (
        <CustomPolicyEditor
          open={showCustomEditor}
          policy={customPolicy || profileToPolicy("CUSTOM")}
          onChange={handleCustomPolicyChange}
          onClose={handleCustomEditorClose}
        />
      )}
    </div>
  );
}

function permissionModeLabel(mode: PermissionMode): string {
  switch (mode) {
    case "ASK_FOR_APPROVAL":
      return taskCopy().askBeforeActing;
    case "CONTROLLER_REVIEW":
      return "主控代审";
    case "OWNER_CONTROL":
      return "Owner托管";
    case "CUSTOM":
      return "自定义";
  }
}
