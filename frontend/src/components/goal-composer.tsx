import {
  ArrowUp,
  ChevronDown,
  FolderOpen,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useBindings, useExecutors } from "@/hooks/use-model-access";
import { DesktopAssistants, useAssistantChoice } from "@/components/desktop-assistants";
import { isPlanOnlyFixture, type DesktopAssistantStatus } from "@/lib/platform-client";
import { listUsableExecutors, type UsableExecutorId } from "@/lib/usable-executors";
import { useChooseLocalProject, useRegisteredProjects } from "@/hooks/use-projects";
import type { StartGoalInput } from "@/lib/goal-start-operation";
import { cn } from "@/lib/cn";
import {
  formatModelGroupLabel,
  formatProviderOptionLabel,
  groupBindingsByModel,
} from "@/lib/model-binding-groups";
import { localProjects } from "@/lib/project-client";

interface SavedGoal { id: string; review: boolean }

interface GoalComposerProps {
  /** One-line form for the composer docked under a goal thread. */
  compact?: boolean;
  assistantStatus?: DesktopAssistantStatus;
  placeholder?: string;
  /** Changes when the Owner asks for a new goal: the text box takes focus. */
  focusKey?: unknown;
  busy: boolean;
  onSubmit: (input: StartGoalInput) => Promise<SavedGoal | void>;
  onSaved?: (goal: SavedGoal) => void;
  renderSubmissionError?: (error: Error) => ReactNode;
}

interface GoalComposerDraft extends StartGoalInput {
  desktopChoice?: boolean;
  confirmed: boolean;
}

const MAX_TEXTAREA_HEIGHT = 192;
const DRAFT_STORAGE_KEY = "nerelan.goal-composer.draft.v1";
const OPERATION_ID_PATTERN = /^[A-Za-z0-9._:-]{8,160}$/;

// A same-tab remount can observe the save for the exact draft it restored.
const savingDrafts = new Map<string, ReturnType<GoalComposerProps["onSubmit"]>>();

function createOperationId() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `goal-${Date.now()}-${Math.random().toString(36).slice(2, 12)}`;
}

function stripCodexLabelPrefix(raw: string): string {
  return raw
    .replace(/^ChatGPT\s*账号\s*[（(]Codex\s*CLI\s*登录[）)]\s*·\s*/i, "")
    .replace(/^ChatGPT\s*·\s*/i, "")
    .trim();
}

function bindingOptionLabel(binding: {
  bindingId: string;
  name?: string;
  modelId?: string;
  freeStatus?: "free" | "unconfirmed_free" | "paid" | "unknown";
}, compactSubscription = false): string {
  const raw = (compactSubscription ? (binding.modelId || binding.name || binding.bindingId) : (binding.name || binding.bindingId));
  const base = compactSubscription ? stripCodexLabelPrefix(raw) : raw;
  if (compactSubscription) {
    if (binding.freeStatus === "free") return `${base} · 免费`;
    return base;
  }
  if (binding.freeStatus === "free") return `${base} · 免费`;
  if (binding.freeStatus === "unconfirmed_free") return `${base} · 待确认免费`;
  if (binding.freeStatus === "unknown") return `${base} · 未知`;
  return base;
}

function freshDraft(): GoalComposerDraft {
  return {
    objective: "",
    repository: "dddd2024/Nerelan",
    executorKind: "opencode",
    teamMode: true,
    // An unpinned team lets the system route each task to a model.
    bindingRef: "",
    autonomyHours: 2,
    operationId: createOperationId(),
    confirmed: false,
  };
}

function readDraft(): GoalComposerDraft {
  const fallback = freshDraft();
  if (typeof window === "undefined") return fallback;
  let raw: string | null;
  try {
    raw = window.sessionStorage.getItem(DRAFT_STORAGE_KEY);
  } catch {
    return fallback;
  }
  if (!raw) return fallback;

  try {
    const parsed = JSON.parse(raw) as Partial<GoalComposerDraft>;
    if (
      typeof parsed.objective !== "string" ||
      typeof parsed.repository !== "string" ||
      !["opencode", "codex", "claude_code", "deterministic_fixture"].includes(parsed.executorKind ?? "") ||
      typeof parsed.bindingRef !== "string" ||
      parsed.autonomyHours !== 2 ||
      typeof parsed.operationId !== "string" ||
      !OPERATION_ID_PATTERN.test(parsed.operationId) ||
      typeof parsed.confirmed !== "boolean" ||
      (parsed.teamMode !== undefined && typeof parsed.teamMode !== "boolean")
    ) {
      throw new Error("invalid_goal_composer_draft");
    }
    return {
      objective: parsed.objective.slice(0, 20_000),
      repository: parsed.repository.slice(0, 500),
      executorKind: parsed.executorKind as StartGoalInput["executorKind"],
      bindingRef: parsed.bindingRef.slice(0, 500),
      autonomyHours: 2,
      operationId: parsed.operationId,
      confirmed: parsed.confirmed,
      teamMode: parsed.teamMode === true,
      desktopChoice: parsed.desktopChoice === true,
    };
  } catch {
    try {
      window.sessionStorage.removeItem(DRAFT_STORAGE_KEY);
    } catch {
      // Session persistence is best-effort; the in-memory draft remains safe.
    }
    return fallback;
  }
}

function persistDraft(draft: GoalComposerDraft) {
  if (typeof window === "undefined") return;
  try {
    window.sessionStorage.setItem(DRAFT_STORAGE_KEY, JSON.stringify(draft));
  } catch {
    // Draft persistence must never block the user's in-memory editing.
  }
}

function clearPersistedDraft(operationId: string) {
  if (typeof window === "undefined") return;
  try {
    const raw = window.sessionStorage.getItem(DRAFT_STORAGE_KEY);
    const stored = raw ? JSON.parse(raw) as Partial<GoalComposerDraft> | null : null;
    if (stored?.operationId === operationId) window.sessionStorage.removeItem(DRAFT_STORAGE_KEY);
  } catch {
    // A stale UI draft cannot mutate server Goal identity.
  }
}

function resizeObjectiveTextarea(element: HTMLTextAreaElement) {
  element.style.height = "auto";
  if (element.scrollHeight > 0) {
    element.style.height = `${Math.min(element.scrollHeight, MAX_TEXTAREA_HEIGHT)}px`;
  }
}

function ComposerSelect({
  wrapperClassName,
  label,
  id,
  children,
  ...props
}: React.SelectHTMLAttributes<HTMLSelectElement> & { wrapperClassName?: string; label?: string }) {
  return (
    <div className={cn("relative flex min-w-0 flex-initial items-center gap-1.5", wrapperClassName)}>
      {label ? (
        <label
          htmlFor={id}
          className="shrink-0 text-[11px] font-medium text-ra-text-tertiary"
        >
          {label}
        </label>
      ) : null}
      <div className="relative min-w-[84px] flex-1">
        <select
          id={id}
          {...props}
          className={cn(
            "h-9 w-full appearance-none truncate rounded-lg border border-ra-border/70 bg-ra-base/50 py-0 pl-2.5 pr-7 text-xs leading-[34px] text-ra-text",
            "[-webkit-appearance:none] [&::-ms-expand]:hidden",
            "hover:border-ra-border-strong focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent disabled:opacity-60",
            props.className,
          )}
          style={{ WebkitAppearance: "none", appearance: "none", ...props.style }}
        >
          {children}
        </select>
        <ChevronDown
          aria-hidden="true"
          data-testid="goal-composer-select-chevron"
          className="pointer-events-none absolute right-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-ra-text-tertiary"
        />
      </div>
    </div>
  );
}

export function GoalComposer({
  busy,
  onSubmit,
  onSaved,
  renderSubmissionError,
  compact = false,
  assistantStatus,
  placeholder = "让 Nerelan 做点什么…",
  focusKey,
}: GoalComposerProps) {
  const [draft, setDraft] = useState<GoalComposerDraft>(readDraft);
  const [restoredSave, setRestoredSave] = useState(() => {
    const promise = savingDrafts.get(draft.operationId);
    return promise ? { operationId: draft.operationId, promise } : null;
  });
  const [bindingTouched, setBindingTouched] = useState(false);
  const [submissionError, setSubmissionError] = useState<{ operationId: string; error: Error } | null>(null);
  const draftRef = useRef(draft);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    if (focusKey) textareaRef.current?.focus();
  }, [focusKey]);

  const bindingsQuery = useBindings();
  const executorsQuery = useExecutors();
  const projectsQuery = useRegisteredProjects();
  const picker = useChooseLocalProject();
  const assistant = useAssistantChoice();
  const usableExecutors = useMemo(
    () => listUsableExecutors(assistantStatus, executorsQuery.data),
    [assistantStatus, executorsQuery.data],
  );
  const showAssistants = !compact && Boolean(assistantStatus && Object.keys(assistantStatus).length > 0);
  const pickingRef = useRef(false);
  // Host-registered local projects; picking one keeps its exact owner/repo identity.
  const registeredLocalProjects = useMemo(() => localProjects(projectsQuery.data), [projectsQuery.data]);
  const selectedLocalProject = registeredLocalProjects.find(
    (project) => project.repository === draft.repository.trim(),
  );
  const allBindings = useMemo(
    () => (bindingsQuery.data ?? []).filter((binding) => binding.enabled && !binding.dispatchBlock),
    [bindingsQuery.data],
  );
  const usableBindings = useMemo(
    () => allBindings.filter((binding) => binding.executorId === (
      draft.executorKind === "codex" || draft.executorKind === "claude_code" ? draft.executorKind : "opencode")),
    [allBindings, draft.executorKind],
  );

  const isOpenCode = draft.executorKind !== "codex" && draft.executorKind !== "claude_code";
  const displayedNonOpenCodeBindings = useMemo(() => {
    if (isOpenCode) return [];
    const seen = new Map<string, typeof usableBindings[number]>();
    for (const binding of usableBindings) {
      const key = bindingOptionLabel(binding, true).toLowerCase();
      const existing = seen.get(key);
      if (!existing || binding.bindingId === draft.bindingRef) {
        seen.set(key, binding);
      }
    }
    return [...seen.values()];
  }, [isOpenCode, usableBindings, draft.bindingRef]);
  const modelGroups = useMemo(
    () => (isOpenCode ? groupBindingsByModel(usableBindings) : []),
    [isOpenCode, usableBindings],
  );
  const activeModelGroup = useMemo(() => {
    if (!isOpenCode || draft.teamMode || !draft.bindingRef) return undefined;
    return modelGroups.find((group) =>
      group.providers.some((option) => option.binding.bindingId === draft.bindingRef),
    );
  }, [isOpenCode, draft.teamMode, draft.bindingRef, modelGroups]);

  const replaceDraft = useCallback((next: GoalComposerDraft, persist = true) => {
    draftRef.current = next;
    setDraft(next);
    if (persist) persistDraft(next);
  }, []);

  const clearSavedDraft = useCallback((operationId: string) => {
    const textarea = textareaRef.current;
    if (!textarea || draftRef.current.operationId !== operationId) return false;
    replaceDraft(freshDraft(), false);
    textarea.style.height = "auto";
    return true;
  }, [replaceDraft]);

  const reportSubmissionError = useCallback((operationId: string, reason: unknown) => {
    // A rejection belongs only to the live composer displaying that exact draft.
    if (!textareaRef.current || draftRef.current.operationId !== operationId) return;
    setSubmissionError({ operationId, error: reason instanceof Error ? reason : new Error("目标提交失败。") });
  }, []);

  useEffect(() => {
    if (!restoredSave) return;
    let active = true;
    void restoredSave.promise.then(
      () => {
        if (!active) return;
        clearSavedDraft(restoredSave.operationId);
        setRestoredSave(null);
      },
      (error) => {
        if (!active) return;
        reportSubmissionError(restoredSave.operationId, error);
        setRestoredSave(null);
      },
    );
    return () => { active = false; };
  }, [clearSavedDraft, reportSubmissionError, restoredSave]);

  // Only a fresh, untouched draft may receive a desktop default.
  // Restored drafts (including legacy choices) have a boolean desktopChoice.
  useEffect(() => {
    const current = draftRef.current;
    if (!showAssistants || current.desktopChoice !== undefined || current.objective !== ""
        || busy || restoredSave || savingDrafts.has(current.operationId)
        || assistant.isPending || assistant.isError || picker.isPending || pickingRef.current
        || usableExecutors.length === 0) return;
    const first = usableExecutors[0].id;
    const firstBinding = first === "codex"
      ? undefined
      : allBindings.find((binding) => binding.executorId === first);
    replaceDraft({
      ...draftRef.current,
      executorKind: first,
      teamMode: first === "opencode" && !firstBinding,
      bindingRef: firstBinding?.bindingId ?? "",
      desktopChoice: true,
    });
  }, [showAssistants, usableExecutors, allBindings, draft.desktopChoice, draft.executorKind, draft.operationId,
    busy, restoredSave, assistant.isPending, assistant.isError, picker.isPending, replaceDraft]);

  /*
   * Default the binding to one that exists rather than to a remembered name.
   * Runs once, and never overwrites a binding the user typed themselves.
   */
  useEffect(() => {
    if (draft.teamMode || draft.executorKind === "deterministic_fixture" || draft.executorKind === "codex" || bindingTouched || bindingsQuery.data === undefined) return;
    const usable = usableBindings[0];
    if (!usable || draftRef.current.bindingRef) return;
    replaceDraft({ ...draftRef.current, bindingRef: usable.bindingId });
  }, [draft.teamMode, draft.executorKind, bindingTouched, bindingsQuery.data, usableBindings, replaceDraft]);

  function editDraft(patch: Partial<GoalComposerDraft>) {
    const current = draftRef.current;
    replaceDraft({
      ...current,
      ...patch,
      // Any deliberate edit retires pristine-default eligibility without
      // changing the existing meaning of an explicit desktop selection.
      desktopChoice: patch.desktopChoice ?? (patch.bindingRef !== undefined ? false : current.desktopChoice ?? false),
      operationId: createOperationId(),
    });
  }

  const planOnly = !draft.teamMode && isPlanOnlyFixture(draft.executorKind);
  const executionSummary = draft.teamMode
    ? "自动选择执行方式和模型"
    : `${{
          opencode: "OpenCode：规划 → 编码 → 审查",
          claude_code: "Claude Code 单任务（Claude 账号）",
          codex: "Codex 单任务（ChatGPT 账号）",
          deterministic_fixture: "无模型演练（只验证平台流程）",
        }[draft.executorKind]}${draft.executorKind !== "deterministic_fixture"
          ? ` · 模型绑定：${draft.bindingRef || "未选择"}` : ""}`;
  const needsBinding = draft.executorKind !== "deterministic_fixture" && draft.executorKind !== "codex" && !draft.teamMode;
  const bindingMissing = needsBinding && draft.bindingRef.trim().length === 0;
  const objectiveLength = draft.objective.trim().length;
  const repositoryReady = draft.repository.includes("/");
  const selecting = picker.isPending || assistant.isPending;
  const needsAssistant = Boolean(selectedLocalProject?.offlineApp && !draft.desktopChoice);
  // A failed explicit choice must not fall through to the previous route.
  const choiceFailed = assistant.isError;
  const signedOut = draft.desktopChoice && (draft.executorKind === "codex" || draft.executorKind === "claude_code")
    && assistantStatus?.[draft.executorKind] === "managed_login_unavailable";
  const selectedExecutorUnavailable = showAssistants && !draft.teamMode && draft.executorKind !== "deterministic_fixture"
    && !usableExecutors.some((item) => item.id === draft.executorKind);
  const saving = busy || restoredSave?.operationId === draft.operationId;
  const ready =
    objectiveLength >= 1 && !needsAssistant &&
    repositoryReady &&
    !bindingMissing && !choiceFailed && !signedOut && !selectedExecutorUnavailable &&
    !saving && !selecting;

  /*
   * A disabled submit button with no stated reason is a dead end: the user
   * cannot tell whether the app is broken or waiting for something. Surface
   * the first unmet requirement, but only once the user has actually started
   * typing — an idle composer stays quiet (`#448` §9 state-aware actions,
   * §10 exception-driven UI).
   *
   * The missing-binding case is deliberately not repeated here: the options
   * row already states it next to the binding field itself.
   */
  const blockedReason = saving
    ? "正在创建目标…"
    : needsAssistant ? "请选择执行器（Codex 或 Claude Code）。"
    : objectiveLength === 0
      ? null
      : selectedExecutorUnavailable
        ? "已选执行器暂不可用，请重新选择执行器或到设置里检查。"
      : (choiceFailed || signedOut)
        ? "当前通道不可用，请换一个执行器或到设置里检查。"
        : !repositoryReady
          ? "仓库需要写成 owner/name 的形式。"
          : null;

  function pickProject(create: boolean) {
    if (busy || selecting || pickingRef.current) return;
    pickingRef.current = true;
    picker.mutate(create ? draftRef.current.operationId : undefined, {
      onSuccess: (project) => {
        if (project) editDraft({ repository: project.repository });
      },
      onSettled: () => { pickingRef.current = false; },
    });
  }

  function chooseExecutor(executor: UsableExecutorId) {
    if (executor === "opencode") {
      assistant.reset();
      const firstBinding = allBindings.find((binding) => binding.executorId === "opencode");
      setBindingTouched(false);
      editDraft({
        executorKind: "opencode",
        teamMode: !firstBinding,
        bindingRef: firstBinding?.bindingId ?? "",
        desktopChoice: true,
      });
      return;
    }
    assistant.mutate(executor, {
      onSuccess: ({ executor: chosen, bindingRef }) => {
        setBindingTouched(chosen !== "codex");
        editDraft({
          teamMode: false,
          executorKind: chosen,
          bindingRef: chosen === "codex" ? "" : bindingRef,
          desktopChoice: true,
        });
      },
    });
  }

  const form = (
    <form
      className="rounded-xl border border-ra-border-strong bg-ra-input shadow-[var(--ra-shadow-1)] transition-[border-color,box-shadow] focus-within:border-ra-accent"
      onSubmit={async (event) => {
        event.preventDefault();
        if (!ready) return;
        const submitted: StartGoalInput = {
          objective: draftRef.current.objective.trim(),
          repository: draftRef.current.repository.trim(),
          executorKind: draftRef.current.executorKind,
          bindingRef: draftRef.current.bindingRef,
          autonomyHours: 2,
          operationId: draftRef.current.operationId,
          ...(draftRef.current.teamMode ? { teamMode: true } : {}),
        };

        if (savingDrafts.has(submitted.operationId)) return;
        setSubmissionError(null);
        let saved: SavedGoal | void;
        try {
          const promise = onSubmit(submitted);
          savingDrafts.set(submitted.operationId, promise);
          saved = await promise;
        } catch (error) {
          reportSubmissionError(submitted.operationId, error);
          return;
        } finally {
          savingDrafts.delete(submitted.operationId);
        }

        // Only this operation owns its persisted draft. A newer edit or
        // another page keeps its input and location; only the live original
        // composer may open the saved result.
        clearPersistedDraft(submitted.operationId);
        if (clearSavedDraft(submitted.operationId) && saved) onSaved?.(saved);
      }}
    >
      <div className="px-3 pt-3">
        <label htmlFor="goal-objective" className="sr-only">
          描述最终目标
        </label>
        <textarea
          ref={textareaRef}
          id="goal-objective"
          value={draft.objective}
          onChange={(event) => {
            editDraft({ objective: event.target.value });
            resizeObjectiveTextarea(event.target);
          }}
          onKeyDown={(event) => {
            // IME composition uses Enter to commit a candidate, not to send.
            // Safari reports the committing keydown with isComposing false and keyCode 229.
            if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing || event.keyCode === 229) return;
            event.preventDefault();
            if (ready) event.currentTarget.form?.requestSubmit();
          }}
          placeholder={placeholder}
          rows={compact ? 1 : 2}
          className="block max-h-48 min-h-9 w-full resize-none overflow-y-auto bg-transparent px-2 py-2 text-[16px] leading-6 text-ra-text placeholder:text-ra-text-tertiary focus:outline-none"
        />

      </div>
      {showAssistants && (
        <DesktopAssistants
          status={assistantStatus ?? {}}
          executors={usableExecutors}
          selected={
            draft.desktopChoice
            && usableExecutors.some((item) => item.id === draft.executorKind)
            && (draft.executorKind === "opencode" || draft.executorKind === "codex" || Boolean(draft.bindingRef))
              ? draft.executorKind
              : undefined
          }
          disabled={busy || selecting}
          pending={assistant.isPending ? assistant.variables : undefined}
          error={assistant.error}
          onChoose={chooseExecutor}
        />
      )}
      <div className="flex flex-wrap items-center gap-2 border-t border-ra-border/60 px-3 py-2.5">
        {!compact && isOpenCode && (
          <>
            <ComposerSelect
              id="goal-composer-model-select"
              label="模型"
              aria-label="模型"
              aria-describedby="goal-composer-selector-help"
              data-testid="goal-composer-model-select"
              wrapperClassName="max-w-full sm:max-w-[260px]"
              title={activeModelGroup ? formatModelGroupLabel(activeModelGroup) : "默认"}
              disabled={busy || selecting || draft.executorKind === "deterministic_fixture"}
              value={activeModelGroup?.key ?? ""}
              onChange={(event) => {
                assistant.reset();
                const value = event.target.value;
                if (!value) {
                  setBindingTouched(false);
                  editDraft({
                    teamMode: draft.executorKind === "opencode",
                    bindingRef: "",
                    desktopChoice: showAssistants ? draft.desktopChoice : false,
                  });
                  return;
                }
                const group = modelGroups.find((item) => item.key === value);
                const firstProvider = group?.providers[0];
                if (!firstProvider) return;
                setBindingTouched(true);
                editDraft({
                  teamMode: false,
                  bindingRef: firstProvider.binding.bindingId,
                  desktopChoice: showAssistants ? draft.desktopChoice : false,
                });
              }}
            >
              <option value="">默认</option>
              {modelGroups.map((group) => (
                <option key={group.key} value={group.key}>
                  {formatModelGroupLabel(group)}
                </option>
              ))}
            </ComposerSelect>
            {activeModelGroup && (
              <ComposerSelect
                id="goal-composer-provider-select"
                label="供应商"
                aria-label="供应商"
                aria-describedby="goal-composer-selector-help"
                data-testid="goal-composer-provider-select"
                wrapperClassName="max-w-full sm:max-w-[240px]"
                title={(() => {
                  const activeProvider = activeModelGroup.providers.find(
                    (option) => option.binding.bindingId === draft.bindingRef,
                  );
                  return activeProvider ? formatProviderOptionLabel(activeProvider) : undefined;
                })()}
                disabled={busy || selecting || draft.executorKind === "deterministic_fixture"}
                value={draft.bindingRef}
                onChange={(event) => {
                  assistant.reset();
                  const value = event.target.value;
                  if (!value) return;
                  setBindingTouched(true);
                  editDraft({
                    teamMode: false,
                    bindingRef: value,
                    desktopChoice: showAssistants ? draft.desktopChoice : false,
                  });
                }}
              >
                {activeModelGroup.providers.map((option) => (
                  <option key={option.binding.bindingId} value={option.binding.bindingId}>
                    {formatProviderOptionLabel(option)}
                  </option>
                ))}
              </ComposerSelect>
            )}
          </>
        )}
        {!compact && !isOpenCode && (
          <ComposerSelect
            id="goal-composer-model-select"
            label="模型"
            aria-label="模型"
            aria-describedby="goal-composer-selector-help"
            data-testid="goal-composer-model-select"
            wrapperClassName="max-w-full sm:max-w-[260px]"
            title={(() => {
              if (draft.teamMode) return "默认";
              const current = usableBindings.find((b) => b.bindingId === draft.bindingRef);
              return current ? bindingOptionLabel(current, true) : "默认";
            })()}
            disabled={busy || selecting || draft.executorKind === "deterministic_fixture"}
            value={draft.teamMode ? "" : usableBindings.some((b) => b.bindingId === draft.bindingRef) ? draft.bindingRef : ""}
            onChange={(event) => {
              assistant.reset();
              const value = event.target.value;
              if (!value) {
                setBindingTouched(false);
                editDraft({
                  teamMode: false,
                  bindingRef: "",
                  desktopChoice: showAssistants ? draft.desktopChoice : false,
                });
              } else {
                setBindingTouched(true);
                editDraft({
                  teamMode: false,
                  bindingRef: value,
                  desktopChoice: showAssistants ? draft.desktopChoice : false,
                });
              }
            }}
          >
            <option value="">默认</option>
            {displayedNonOpenCodeBindings.map((binding) => (
              <option key={binding.bindingId} value={binding.bindingId}>
                {bindingOptionLabel(binding, true)}
              </option>
            ))}
          </ComposerSelect>
        )}
        {!compact && projectsQuery.canChooseLocal && (
          <button type="button" disabled={busy || selecting}
            aria-label="选择本地项目"
            title={selectedLocalProject ? selectedLocalProject.repoDir : draft.repository}
            className="inline-flex min-h-9 max-w-[160px] shrink-0 items-center gap-1 rounded-lg px-2 text-xs text-ra-text hover:bg-ra-light/60 focus-visible:ring-2 focus-visible:ring-ra-accent"
            onClick={() => pickProject(false)}>
            <FolderOpen aria-hidden className="h-4 w-4 shrink-0" />
            <span className="truncate">
              {selectedLocalProject?.offlineApp
                ? "离线小工具"
                : (selectedLocalProject?.repoDir.split(/[\\/]/).pop()
                  || draft.repository.split("/").pop()
                  || "选择项目")}
            </span>
          </button>
        )}
        <span
          data-testid="goal-composer-execution-summary"
          className={cn(
            "flex-1 text-xs text-ra-text-tertiary",
            !compact && !projectsQuery.canChooseLocal
              ? "min-w-fit whitespace-nowrap"
              : "min-w-0 truncate",
          )}
          title={executionSummary}
        >
          {(!compact && !projectsQuery.canChooseLocal)
            ? `${draft.repository.split("/").pop() || draft.repository}`
            : ""}
        </span>
        <button
          type="submit"
          disabled={!ready}
          aria-label={
            showAssistants && !planOnly
              ? draft.teamMode
                ? "下一步，保存需求并查看计划"
                : "开始，直接创建并启动单任务"
              : "创建并审阅目标"
          }
          aria-describedby={blockedReason ? "goal-composer-blocked" : undefined}
          title={
            blockedReason ?? (showAssistants && !planOnly
              ? draft.teamMode
                ? "保存需求并查看计划"
                : "直接创建并启动单任务"
              : "创建并审阅目标")
          }
          className={cn(
            "inline-flex h-10 shrink-0 items-center justify-center rounded-lg transition",
            showAssistants ? "gap-1.5 px-4 text-sm font-medium" : "w-10",
            ready
              ? "bg-ra-accent text-ra-base hover:bg-ra-accent-hover"
              : "bg-ra-tertiary/60 text-ra-text-tertiary",
          )}
        >
          {showAssistants && <span>{draft.teamMode || planOnly ? "下一步" : "开始"}</span>}
          <ArrowUp className="h-4 w-4" aria-hidden="true" />
        </button>
      </div>

      {!compact && (
        <p
          id="goal-composer-selector-help"
          data-testid="goal-composer-selector-help"
          className="px-3 pb-2 text-[11px] leading-4 text-ra-text-tertiary [overflow-wrap:anywhere]"
        >
          {draft.teamMode
            ? draft.executorKind === "deterministic_fixture"
              ? "“默认”会自动选择执行方式与模型（多 Agent 分工）；当前模型选择器不可操作。"
              : isOpenCode
                ? "“默认”会自动选择执行方式与模型；选定模型后可继续选择对应供应商。"
                : "“默认”会自动选择执行方式与模型（多 Agent 分工）。"
            : draft.executorKind === "deterministic_fixture"
              ? "确定性测试模式，不选择真实模型或供应商。"
              : isOpenCode
                ? activeModelGroup
                  ? (() => {
                    const provider = activeModelGroup.providers.find((option) => option.binding.bindingId === draft.bindingRef);
                    const current = provider ? formatProviderOptionLabel(provider) : "供应商未知";
                    return `当前：${activeModelGroup.label} · ${current}。模型列表的“免费”表示存在已确认免费的供应商；所选供应商以当前显示为准。供应商决定调用通道；“待确认免费”尚未核实，“未知”表示费用未确认，均不等于免费。`;
                  })()
                  : draft.bindingRef
                    ? `当前绑定不在可用列表：${draft.bindingRef}，模型和供应商状态未知。`
                    : "选定模型后可继续选择对应供应商。"
                : draft.bindingRef
                  ? (() => {
                    const current = usableBindings.find((b) => b.bindingId === draft.bindingRef);
                    return current
                      ? `当前指定模型：${bindingOptionLabel(current, true)}`
                      : `当前绑定不在可用列表：${draft.bindingRef}，模型状态未知。`;
                  })()
                  : draft.executorKind === "claude_code"
                    ? "Claude Code 需要可用的模型绑定；请先选择模型。"
                    : "“默认”使用本地 Codex CLI 的默认模型。"}
        </p>
      )}
      {showAssistants && selectedLocalProject?.mode === "directory" && (
        <p data-testid="non-git-directory-notice" className="px-3 pb-2 text-xs text-ra-text-tertiary">
          当前为普通文件夹（未启用 Git），不会向原目录写入 .git；Git 草稿与回滚功能需先启用 Git。
        </p>
      )}
      {showAssistants && selectedLocalProject && (
        <div className="px-3 pb-3 text-xs leading-5 text-ra-text-secondary">
          <details>
            <summary className="cursor-pointer">查看文件夹和保存前的检查</summary>
            <p className="break-all">{selectedLocalProject.repoDir} · {selectedLocalProject.validationLabel}</p>
          </details>
        </div>
      )}
      {picker.error ? (
        <p role="alert" className="px-3 pb-2 text-xs text-ra-status-warning">{picker.error.message}</p>
      ) : null}
      {planOnly && (
        <p role="status" className="px-3 pb-2 text-xs text-ra-text-secondary">
          无模型演练可以保存草稿、生成和审阅计划，但不能启动运行。
        </p>
      )}
      {blockedReason ? (
        <p
          id="goal-composer-blocked"
          data-testid="goal-composer-blocked"
          className="px-3 pb-2 text-xs text-ra-text-tertiary"
        >
          {blockedReason}
        </p>
      ) : null}
      {bindingMissing ? (
        <p
          role="status"
          data-testid="goal-composer-binding-hint"
          className="px-3 pb-2 text-xs text-ra-status-warning"
        >
          {bindingsQuery.isLoading
            ? "正在获取可用的模型绑定…"
            : draft.executorKind === "codex"
              ? "请点击上方 Codex 以确认并准备模型绑定。"
              : draft.executorKind === "claude_code"
                ? "请点击上方 Claude Code 以确认并准备模型绑定。"
                : "没有可用的 OpenCode 绑定。请先在设置页创建连接与绑定。"}
        </p>
      ) : null}
    </form>
  );

  return <>
    {form}
    {submissionError?.operationId === draft.operationId && renderSubmissionError?.(submissionError.error)}
  </>;
}
