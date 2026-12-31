import {
  ArrowUp,
  ChevronDown,
  FilePenLine,
  Keyboard,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useBindings, useExecutors } from "@/hooks/use-model-access";
import { DesktopAssistants, useAssistantChoice } from "@/components/desktop-assistants";
import { isPlanOnlyFixture, type DesktopAssistantStatus } from "@/lib/platform-client";
import { listUsableExecutors, type UsableExecutorId } from "@/lib/usable-executors";
import { useChooseLocalProject, useFolderConfirmation, useRegisteredProjects } from "@/hooks/use-projects";
import type { StartGoalInput } from "@/lib/goal-start-operation";
import { cn } from "@/lib/cn";
import {
  formatModelGroupLabel,
  formatProviderOptionLabel,
  groupBindingsByModel,
} from "@/lib/model-binding-groups";
import { DEFAULT_PROJECT, ProjectTarget } from "@/components/project-target";
import { localProjects } from "@/lib/project-client";

interface SavedGoal { id: string; review: boolean }

interface GoalComposerProps {
  /** One-line form for the composer docked under a goal thread. */
  compact?: boolean;
  assistantStatus?: DesktopAssistantStatus;
  launchHold?: string;
  placeholder?: string;
  /** Changes when the Owner asks for a new goal: the text box takes focus. */
  focusKey?: unknown;
  busy: boolean;
  onSubmit: (input: StartGoalInput) => Promise<SavedGoal | void>;
  onSaveDraft?: (input: StartGoalInput) => Promise<SavedGoal>;
  onSaved?: (goal: SavedGoal) => void;
  renderSubmissionError?: (error: Error) => ReactNode;
}

interface UnconfirmedDesktopChoice {
  executor: Exclude<UsableExecutorId, "opencode">;
  attemptId: string;
}

interface GoalComposerDraft extends StartGoalInput {
  newTool?: boolean;
  desktopChoice?: boolean;
  unconfirmedDesktopChoice?: UnconfirmedDesktopChoice;
  confirmed: boolean;
}

const MAX_TEXTAREA_HEIGHT = 192;
const DRAFT_STORAGE_KEY = "nerelan.goal-composer.draft.v1";
const OPERATION_ID_PATTERN = /^[A-Za-z0-9._:-]{8,160}$/;

// A same-tab remount can observe the save for the exact draft it restored.
const savingDrafts = new Map<string, {
  promise: ReturnType<GoalComposerProps["onSubmit"]>;
  draftOnly: boolean;
}>();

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
    repository: DEFAULT_PROJECT,
    executorKind: "opencode",
    teamMode: true,
    // An unpinned team lets the system route each task to a model.
    bindingRef: "",
    autonomyHours: 2,
    operationId: createOperationId(),
    confirmed: false,
  };
}

function isUnconfirmedDesktopChoice(value: unknown): value is UnconfirmedDesktopChoice {
  if (!value || typeof value !== "object") return false;
  const choice = value as Partial<UnconfirmedDesktopChoice>;
  return (choice.executor === "codex" || choice.executor === "claude_code")
    && typeof choice.attemptId === "string" && OPERATION_ID_PATTERN.test(choice.attemptId);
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
      (parsed.teamMode !== undefined && typeof parsed.teamMode !== "boolean") ||
      (parsed.unconfirmedDesktopChoice !== undefined && !isUnconfirmedDesktopChoice(parsed.unconfirmedDesktopChoice))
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
      ...(parsed.newTool === true && { newTool: true }),
      desktopChoice: parsed.desktopChoice === true,
      ...(parsed.unconfirmedDesktopChoice !== undefined && { unconfirmedDesktopChoice: parsed.unconfirmedDesktopChoice }),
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

function persistDraft(draft: GoalComposerDraft): boolean {
  if (typeof window === "undefined") return false;
  try {
    window.sessionStorage.setItem(DRAFT_STORAGE_KEY, JSON.stringify(draft));
    return true;
  } catch {
    // Ordinary draft editing is best-effort. Native choice receipts must be durable.
    return false;
  }
}

function ownsPersistedDesktopChoice(draft: GoalComposerDraft, attempt: UnconfirmedDesktopChoice): boolean {
  if (typeof window === "undefined") return false;
  try {
    const raw = window.sessionStorage.getItem(DRAFT_STORAGE_KEY);
    const stored = raw ? JSON.parse(raw) as Partial<GoalComposerDraft> | null : null;
    return stored?.operationId === draft.operationId
      && stored?.unconfirmedDesktopChoice?.attemptId === attempt.attemptId
      && stored?.unconfirmedDesktopChoice?.executor === attempt.executor;
  } catch {
    return false;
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
  onSaveDraft,
  onSaved,
  renderSubmissionError,
  compact = false,
  assistantStatus,
  launchHold,
  placeholder,
  focusKey,
}: GoalComposerProps) {
  const [draft, setDraft] = useState<GoalComposerDraft>(readDraft);
  const [restoredSave, setRestoredSave] = useState(() => {
    const pending = savingDrafts.get(draft.operationId);
    return pending ? { operationId: draft.operationId, ...pending } : null;
  });
  const [bindingTouched, setBindingTouched] = useState(false);
  const [choiceStorageError, setChoiceStorageError] = useState(false);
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
  const folder = useFolderConfirmation();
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
    return !persist || persistDraft(next);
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
    if (!showAssistants || current.desktopChoice !== undefined || current.unconfirmedDesktopChoice || current.objective !== ""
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
  }, [showAssistants, usableExecutors, allBindings, draft.desktopChoice, draft.unconfirmedDesktopChoice,
    draft.executorKind, draft.operationId, busy, restoredSave, assistant.isPending, assistant.isError, picker.isPending, replaceDraft]);

  /*
   * Default the binding to one that exists rather than to a remembered name.
   * Runs once, and never overwrites a binding the user typed themselves.
   */
  useEffect(() => {
    if (draftRef.current.unconfirmedDesktopChoice || draft.teamMode || draft.executorKind === "deterministic_fixture"
        || draft.executorKind === "codex" || bindingTouched || bindingsQuery.data === undefined) return;
    const usable = usableBindings[0];
    if (!usable || draftRef.current.bindingRef) return;
    replaceDraft({ ...draftRef.current, bindingRef: usable.bindingId });
  }, [draft.unconfirmedDesktopChoice, draft.teamMode, draft.executorKind, bindingTouched, bindingsQuery.data, usableBindings, replaceDraft]);

  function editDraft(patch: Partial<GoalComposerDraft>): boolean {
    const current = draftRef.current;
    const next: GoalComposerDraft = {
      ...current,
      ...patch,
      // Any deliberate edit retires pristine-default eligibility without
      // changing the existing meaning of an explicit desktop selection.
      desktopChoice: patch.desktopChoice ?? (patch.bindingRef !== undefined ? false : current.desktopChoice ?? false),
      operationId: createOperationId(),
    };
    // A deliberate alternative route, like a native receipt, must retire the
    // marker durably before the submit gate opens. Ordinary edits remain best-effort.
    if (current.unconfirmedDesktopChoice && !next.unconfirmedDesktopChoice) {
      if (!textareaRef.current || busy || selecting) return false;
      if (!persistDraft(next)) {
        setChoiceStorageError(true);
        return false;
      }
      replaceDraft(next, false);
      setChoiceStorageError(false);
    } else {
      const saved = replaceDraft(next);
      if (patch.repository !== undefined) return saved;
    }
    return true;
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
  const newTool = draft.newTool === true;
  const folderError = !newTool && folder.pending && !picker.isPending;
  const canCreate = showAssistants && projectsQuery.canChooseLocal;
  const needsAssistant = newTool
    ? !canCreate || !draft.desktopChoice || draft.teamMode || isOpenCode
    : selectedLocalProject?.offlineApp && !draft.desktopChoice;
  const projectUnavailable = !newTool && draft.repository.startsWith("local/")
    && !projectsQuery.data?.some(project => project.repository === draft.repository);
  // A rejected or unconfirmed native choice must not fall through to the previous route, even after remount.
  const unconfirmedChoice = draft.unconfirmedDesktopChoice;
  const choiceFailed = assistant.isError || Boolean(unconfirmedChoice);
  const signedOut = draft.desktopChoice && (draft.executorKind === "codex" || draft.executorKind === "claude_code")
    && assistantStatus?.[draft.executorKind] === "managed_login_unavailable";
  const selectedExecutorUnavailable = showAssistants && !draft.teamMode && draft.executorKind !== "deterministic_fixture"
    && !usableExecutors.some((item) => item.id === draft.executorKind);
  const saving = busy || restoredSave?.operationId === draft.operationId;
  const storing = savingDrafts.get(draft.operationId)?.draftOnly === true;
  const ready =
    objectiveLength >= 1 && !needsAssistant &&
    repositoryReady && !projectUnavailable && !folderError &&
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
  const blockedReason = storing
    ? "正在保存草稿，请先别关窗。不会启动任务。"
    : saving
    ? "正在创建目标…"
    : choiceStorageError ? "无法保存或确认本次执行器选择，请检查浏览器存储后重新选择。"
    : unconfirmedChoice
      ? assistant.isPending
        ? "正在确认执行器…"
        : `执行器切换尚未确认（${unconfirmedChoice.executor === "codex" ? "Codex" : "Claude Code"}），请重新选择执行器。`
    : newTool && !canCreate ? "请在桌面版连接本机服务后创建工具。"
    : projectUnavailable ? "暂时无法确认项目，请检查本机连接或重新选择文件夹。"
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

  function selectFolder(repository: string) {
    // Do not release the marker if a reload would still restore the old target.
    const saved = editDraft({ repository, newTool: false });
    folder.record(!saved);
  }

  function pickProject() {
    if (busy || selecting || pickingRef.current) return;
    const retry = folder.pending;
    if (!folder.record(true)) return;
    pickingRef.current = true;
    picker.mutate(undefined, {
      onSuccess: (project) => {
        if (project) selectFolder(project.repository);
        else if (!retry) folder.record(false);
      },
      onSettled: () => { pickingRef.current = false; },
    });
  }

  function returnToAutomaticTeam() {
    const current = draftRef.current;
    if (busy || selecting || !current.unconfirmedDesktopChoice || !current.teamMode
        || current.executorKind !== "opencode") return;
    assistant.reset();
    if (editDraft({
      teamMode: true,
      bindingRef: "",
      desktopChoice: current.desktopChoice ?? false,
      unconfirmedDesktopChoice: undefined,
    })) setBindingTouched(false);
  }

  function chooseExecutor(executor: UsableExecutorId) {
    if (busy || selecting) return;
    if (executor === "opencode") {
      assistant.reset();
      const firstBinding = allBindings.find((binding) => binding.executorId === "opencode");
      if (editDraft({
        executorKind: "opencode",
        teamMode: !firstBinding,
        bindingRef: firstBinding?.bindingId ?? "",
        desktopChoice: true,
        unconfirmedDesktopChoice: undefined,
      })) setBindingTouched(false);
      return;
    }
    setChoiceStorageError(false);

    // Retire the previous operation before the POST. A lost response or a
    // late receipt after remount must never authorize the previous route.
    const attempt: UnconfirmedDesktopChoice = { executor, attemptId: createOperationId() };
    const current = draftRef.current;
    const pending: GoalComposerDraft = {
      ...current,
      desktopChoice: current.desktopChoice ?? false,
      unconfirmedDesktopChoice: attempt,
      operationId: attempt.attemptId,
    };
    const persisted = persistDraft(pending);
    replaceDraft(pending, false);
    if (!persisted || !ownsPersistedDesktopChoice(pending, attempt)) {
      setChoiceStorageError(true);
      return;
    }

    assistant.mutate(executor, {
      onSuccess: ({ executor: chosen, bindingRef }) => {
        const latest = draftRef.current;
        if (!textareaRef.current || chosen !== attempt.executor
            || latest.unconfirmedDesktopChoice?.attemptId !== attempt.attemptId
            || latest.unconfirmedDesktopChoice?.executor !== chosen) return;
        // The live, exact attempt must still own the persisted draft. A same-
        // executor retry, another view, or an unpersisted edit cannot be overwritten.
        if (!ownsPersistedDesktopChoice(latest, attempt)) {
          setChoiceStorageError(true);
          return;
        }
        const resolved: GoalComposerDraft = {
          ...latest,
          teamMode: false,
          executorKind: chosen,
          bindingRef: chosen === "codex" ? "" : bindingRef,
          desktopChoice: true,
          unconfirmedDesktopChoice: undefined,
          operationId: createOperationId(),
        };
        if (!persistDraft(resolved)) {
          setChoiceStorageError(true);
          return;
        }
        setBindingTouched(chosen !== "codex");
        replaceDraft(resolved, false);
      },
    });
  }

  const saveDraft = showAssistants && !draft.teamMode && !planOnly ? onSaveDraft : undefined;

  async function submitTool(input: StartGoalInput, send: GoalComposerProps["onSubmit"]) {
    // The host reuses this operation's empty seed after a lost response. Never
    // dispatch to the previous project or launch after leaving this draft.
    const project = await picker.mutateAsync(input.operationId);
    if (!project?.offlineApp || project.mode !== "local" || !project.repository.startsWith("local/nerelan-app-")) {
      throw new Error("未能确认新工具的保存位置，尚未启动。请重试。");
    }
    if (!textareaRef.current || draftRef.current.operationId !== input.operationId) {
      throw new Error("需求已切换，尚未启动。请确认当前内容后再开始。");
    }
    return send({ ...input, repository: project.repository });
  }

  // Both actions own the same draft and picker operation. A save can never
  // fall through to the direct start handler, even after a delayed response.
  async function submit(send: GoalComposerProps["onSubmit"]) {
    if (!ready || pickingRef.current || draftRef.current.unconfirmedDesktopChoice) return;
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
      const promise = newTool ? submitTool(submitted, send) : send(submitted);
      savingDrafts.set(submitted.operationId, { promise, draftOnly: send === onSaveDraft });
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
  }

  const showActions = showAssistants && !planOnly && !needsAssistant;
  // A price warning or an unavailable binding must remain next to the selector.
  const foldHelp = showActions && !activeModelGroup &&
    (!draft.bindingRef || usableBindings.some(item => item.bindingId === draft.bindingRef));
  const modelHelp = !compact && !(newTool && isOpenCode) && (
    <p
      id="goal-composer-selector-help"
      data-testid="goal-composer-selector-help"
      className={cn("px-3 pb-2 text-ra-text-tertiary [overflow-wrap:anywhere]",
        showAssistants ? "text-xs" : "text-[11px]", "leading-4")}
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
  );

  const form = (
    <form
      className={cn("border border-ra-border-strong bg-ra-input shadow-[var(--ra-shadow-1)] transition-[border-color,box-shadow] focus-within:border-ra-accent",
        showAssistants ? "rounded-2xl" : "rounded-xl")}
      onSubmit={(event) => {
        event.preventDefault();
        void submit(onSubmit);
      }}
    >
      <div className={showAssistants ? "px-3 py-3 [&_textarea]:min-h-28" : "px-3 pt-3"}>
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
            if (saveDraft && event.ctrlKey && !event.shiftKey && !event.altKey && event.key.toLowerCase() === "s") {
              event.preventDefault();
              if (!event.repeat && !event.nativeEvent.isComposing && event.keyCode !== 229) void submit(saveDraft);
              return;
            }
            // IME composition uses Enter to commit a candidate, not to send.
            // Safari reports the committing keydown with isComposing false and keyCode 229.
            if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing || event.keyCode === 229) return;
            event.preventDefault();
            if (ready && !draftRef.current.unconfirmedDesktopChoice) event.currentTarget.form?.requestSubmit();
          }}
          aria-keyshortcuts={saveDraft ? "Control+S Enter Shift+Enter" : "Enter Shift+Enter"}
          placeholder={placeholder ?? (newTool ? "想做什么工具？写下它要处理的内容和你想看到的结果…"
            : showAssistants ? "描述想改的地方，以及怎样才算做好…" : "让 Nerelan 做点什么…")}
          rows={compact ? 1 : showAssistants ? 4 : 2}
          readOnly={newTool && picker.isPending}
          className="block max-h-48 min-h-9 w-full resize-none overflow-y-auto bg-transparent px-2 py-2 text-[16px] leading-6 text-ra-text placeholder:text-ra-text-tertiary focus:outline-none"
        />

      </div>
      {!compact && (projectsQuery.canChooseLocal || newTool) && (
        <ProjectTarget repository={draft.repository} projects={registeredLocalProjects}
          offline={newTool} canCreate={canCreate} disabled={busy || selecting}
          picking={picker.isPending} onPick={pickProject}
          onMode={next => { picker.reset(); editDraft({ newTool: next }); }}
          onSelect={repository => { picker.reset(); selectFolder(repository); }} />
      )}
      <div className="flex flex-wrap items-center gap-2 border-t border-ra-border/60 px-3 py-2.5">
        {showAssistants && (
          <DesktopAssistants inline
            status={assistantStatus ?? {}}
            executors={newTool ? usableExecutors.filter(item => item.id !== "opencode") : usableExecutors}
            selected={
              !unconfirmedChoice && draft.desktopChoice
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
        {!compact && !newTool && isOpenCode && (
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
                  if (editDraft({
                    teamMode: draft.executorKind === "opencode",
                    bindingRef: "",
                    desktopChoice: showAssistants ? draft.desktopChoice : false,
                    ...(draft.executorKind === "opencode" && { unconfirmedDesktopChoice: undefined }),
                  })) setBindingTouched(false);
                  return;
                }
                const group = modelGroups.find((item) => item.key === value);
                const firstProvider = group?.providers[0];
                if (!firstProvider) return;
                if (editDraft({
                  teamMode: false,
                  bindingRef: firstProvider.binding.bindingId,
                  desktopChoice: showAssistants ? draft.desktopChoice : false,
                  unconfirmedDesktopChoice: undefined,
                })) setBindingTouched(true);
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
                  if (!value || !activeModelGroup.providers.some((option) => option.binding.bindingId === value)) return;
                  if (editDraft({
                    teamMode: false,
                    bindingRef: value,
                    desktopChoice: showAssistants ? draft.desktopChoice : false,
                    unconfirmedDesktopChoice: undefined,
                  })) setBindingTouched(true);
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
        <span
          data-testid="goal-composer-execution-summary"
          className={cn(
            "flex-1 text-xs text-ra-text-tertiary",
            saveDraft && "empty:hidden",
            !compact && !projectsQuery.canChooseLocal
              ? "min-w-fit whitespace-nowrap"
              : "min-w-0 truncate",
          )}
          title={executionSummary}
        >
          {newTool && !canCreate ? "新建离线工具" : !compact && !projectsQuery.canChooseLocal
            ? `${draft.repository.split("/").pop() || draft.repository}`
            : ""}
        </span>
        <div className={saveDraft ? "ml-auto inline-flex shrink-0 items-center gap-2" : "contents"}>
          {saveDraft && (
            <button type="button" disabled={!ready} onClick={() => void submit(saveDraft)}
              aria-keyshortcuts="Control+S" aria-describedby={blockedReason ? "goal-composer-blocked" : undefined}
              title={blockedReason ?? "保存需求，稍后再开始（Ctrl + S）"}
              className="inline-flex h-10 shrink-0 items-center gap-1.5 rounded-lg border border-ra-border px-3 text-sm font-medium text-ra-text hover:bg-ra-light focus-visible:outline-2 focus-visible:outline-ra-accent disabled:opacity-60">
              <FilePenLine className="size-4" aria-hidden />{storing ? "保存中…" : "存草稿"}
            </button>
          )}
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
                  : "直接创建并启动单任务，会使用所选账号的额度"
                : "创建并审阅目标")
            }
            className={cn(
              "inline-flex h-10 shrink-0 items-center justify-center rounded-lg transition",
              showAssistants ? "gap-1.5 px-4 text-sm font-medium" : "w-10",
              saveDraft && "px-3",
              ready
                ? "bg-ra-accent text-ra-base hover:bg-ra-accent-hover"
                : "bg-ra-tertiary/60 text-ra-text-tertiary",
            )}
          >
            {showAssistants && <span>
              {!storing && (saving || (newTool && picker.isPending)) ? "正在准备…" : draft.teamMode || planOnly ? "下一步" : "开始"}
            </span>}
            <ArrowUp className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>
      </div>

      {!foldHelp && modelHelp}
      {showAssistants && !newTool && selectedLocalProject?.mode === "directory" && (
        <p data-testid="non-git-directory-notice" className="px-3 pb-2 text-xs text-ra-text-tertiary">
          当前为普通文件夹（未启用 Git），不会向原目录写入 .git；Git 草稿与回滚功能需先启用 Git。
        </p>
      )}
      {showAssistants && !newTool && selectedLocalProject && (
        <div className="px-3 pb-3 text-xs leading-5 text-ra-text-secondary">
          <details>
            <summary className="cursor-pointer">查看文件夹和保存前的检查</summary>
            <p className="break-all">{selectedLocalProject.repoDir} · {selectedLocalProject.validationLabel}</p>
          </details>
        </div>
      )}
      {folderError ? (
        <p role="alert" className="px-3 pb-2 text-sm text-ra-status-warning">
          {folder.storageError ? "无法保存文件夹选择，请检查浏览器存储设置。"
            : picker.error?.message ?? "上次选择未确认，请重新选择文件夹或确认仍用原项目。"}
          <button type="button" className="ml-2 underline" disabled={busy || selecting}
            onClick={() => { picker.reset(); folder.record(false); }}>仍用原项目</button>
        </p>
      ) : null}
      {planOnly && (
        <p role="status" className="px-3 pb-2 text-xs text-ra-text-secondary">
          无模型演练可以保存草稿、生成和审阅计划，但不能启动运行。
        </p>
      )}
      {saving && !storing && !draft.teamMode && showActions && launchHold && (
        <p role="status" className="px-3 pb-2 text-sm text-ra-status-warning">{launchHold}</p>
      )}
      {blockedReason ? (
        <p
          role="status"
          id="goal-composer-blocked"
          data-testid="goal-composer-blocked"
          className="px-3 pb-2 text-xs text-ra-text-tertiary"
        >
          {blockedReason}
        </p>
      ) : null}
      {!compact && !newTool && unconfirmedChoice && draft.teamMode && draft.executorKind === "opencode" && (
        <div className="px-3 pb-2">
          <button
            type="button"
            disabled={busy || selecting}
            onClick={returnToAutomaticTeam}
            className="text-xs font-medium text-ra-accent hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent disabled:opacity-60"
          >
            继续使用自动分配
          </button>
        </div>
      )}
      {bindingMissing && !needsAssistant ? (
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
    {showActions && (
      <div className="mt-1 px-1 text-xs leading-5 text-ra-text-secondary">
        <details>
          <summary aria-label="快捷键和模型说明" title="快捷键和模型说明"
            className="ml-auto flex min-h-7 w-8 cursor-pointer list-none items-center justify-center rounded-md text-ra-text-tertiary hover:bg-ra-tertiary focus-visible:outline-2 [&::-webkit-details-marker]:hidden">
            <Keyboard aria-hidden className="size-4" />
          </summary>
          <p className="px-3 pb-1">{newTool && "将创建独立项目。"}{draft.teamMode ? "下一步先查看计划" : saveDraft ? "存草稿不执行，开始会使用所选账号的额度" : "开始会使用所选账号的额度"}</p>
          <p className="px-3 pb-1">{saveDraft && "Ctrl + S 存草稿 · "}Enter {draft.teamMode ? "继续" : "开始"} · Shift + Enter 换行</p>
          {foldHelp && modelHelp}
        </details>
      </div>
    )}
    {submissionError?.operationId === draft.operationId && renderSubmissionError?.(submissionError.error)}
  </>;
}
