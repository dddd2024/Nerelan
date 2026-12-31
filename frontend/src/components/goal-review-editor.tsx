import { AgentPlanButton } from "@/components/agent-plan-button";
import { useEffect, useMemo, useState, type ReactNode } from "react";
import { useBindings } from "@/hooks/use-model-access";
import { useRegisteredProjects } from "@/hooks/use-projects";
import { useRepositories } from "@/hooks/use-repositories";
import type { GoalConfigurationInput, GoalPlanInput } from "@/lib/goal-continuation-operation";
import type { PlatformGoal } from "@/lib/platform-client";
import { FUNCTIONAL_PROFILES, functionalChecksError } from "@/lib/functional-validation";
import { localProjects } from "@/lib/project-client";
import type { FunctionalCheckInput } from "@/types";

interface Props {
  goal: PlatformGoal;
  busy: boolean;
  draftAction?: ReactNode;
  onEditingChange: (editing: boolean) => void;
  /** ``issue`` names the first unmet requirement when not ready. */
  onConfigurationReady: (ready: boolean, issue?: string) => void;
  onSaveConfiguration: (goal: PlatformGoal, input: GoalConfigurationInput) => Promise<unknown>;
  onSavePlan: (goal: PlatformGoal, input: GoalPlanInput) => Promise<unknown>;
}

function configuration(goal: PlatformGoal): GoalConfigurationInput {
  return { objective: goal.objective, repository: goal.repository, executor_kind: goal.executor_kind,
    orchestration_mode: goal.orchestration_mode, binding_ref: goal.binding_ref };
}

const fieldClass = "mt-1 w-full rounded-lg border border-ra-border bg-ra-base px-3 py-2 text-sm text-ra-text";
const buttonClass = "rounded-lg border border-ra-border px-3 py-2 text-sm text-ra-text disabled:opacity-50";

export function GoalReviewEditor({ goal, busy, draftAction, onEditingChange, onConfigurationReady, onSaveConfiguration, onSavePlan }: Props) {
  const [mode, setMode] = useState<"configuration" | "plan" | null>(null);
  const [base, setBase] = useState(goal);
  const [draft, setDraft] = useState(() => configuration(goal));
  const [tasks, setTasks] = useState(() => structuredClone(goal.tasks));
  const [criteria, setCriteria] = useState(goal.acceptance_criteria.join("\n"));
  const [error, setError] = useState("");
  const bindingsQuery = useBindings();
  const repositoriesQuery = useRepositories({ enabled: goal.executor_kind !== "deterministic_fixture" || (mode === "configuration" && draft.executor_kind !== "deterministic_fixture") });
  const projectsQuery = useRegisteredProjects();
  const bindings = (bindingsQuery.data ?? []).filter((binding) => binding.enabled && binding.executorId === draft.executor_kind);
  const repositories = repositoriesQuery.data ?? [];
  // Host-registered local Git projects. Their identity is the exact registered owner/repo.
  const registeredLocalProjects = useMemo(() => localProjects(projectsQuery.data), [projectsQuery.data]);
  const registeredLocalRepositories = useMemo(
    () => new Set(registeredLocalProjects.map((project) => project.repository)),
    [registeredLocalProjects],
  );
  // Every repository this host can serve here: the GitHub catalog plus registered local projects.
  const repositoryOptions = useMemo(() => {
    const seen = new Set<string>();
    const options: { value: string; label: string }[] = [];
    for (const repository of repositoriesQuery.data ?? []) {
      if (seen.has(repository.full_name)) continue;
      seen.add(repository.full_name);
      options.push({ value: repository.full_name, label: repository.full_name });
    }
    for (const project of registeredLocalProjects) {
      if (seen.has(project.repository)) continue;
      seen.add(project.repository);
      const cleanName = project.repoDir?.split(/[\\/]/).filter(Boolean).pop()
        || project.repository.replace(/^local\//, "").replace(/-[0-9a-f]{12}$/i, "");
      options.push({ value: project.repository, label: `${cleanName} · 本地项目` });
    }
    return options;
  }, [repositoriesQuery.data, registeredLocalProjects]);
  const editable = ["DRAFT", "PLANNED", "APPROVED"].includes(goal.status) && !goal.task_links?.length;
  const stale = base.revision !== goal.revision || base.status !== goal.status;
  const isOpenCode = draft.executor_kind !== "deterministic_fixture";
  // Native CLI executors (Codex, Claude Code) run single-mode only; the store rejects anything else.
  const nativeSingleOnly = draft.executor_kind === "codex" || draft.executor_kind === "claude_code";
  // In a multi-agent team every task routes through the Agent team roster by role.
  const teamMode = draft.orchestration_mode === "agent_team";
  /*
   * A repository identity is usable when the GitHub catalog lists it, or when the host
   * registered it as a local Git project. A registered local project stays usable when
   * the GitHub listing is unavailable; an unregistered name is refused, never guessed.
   */
  const repositoryUsable = (identity: string) =>
    registeredLocalRepositories.has(identity.trim())
    || (!repositoriesQuery.isError && repositories.some((repository) => repository.full_name === identity));
  const configurationValid = draft.objective.trim().length > 0 && draft.repository.includes("/")
    && (!nativeSingleOnly || draft.orchestration_mode !== "sequential_team")
    && (!isOpenCode || (!bindingsQuery.isError
      && (teamMode || bindings.some((binding) => binding.bindingId === draft.binding_ref))
      && repositoryUsable(draft.repository)));
  const planValid = tasks.length > 0 && tasks.every((task) => task.title.trim() && task.instruction?.trim())
    && tasks.every((task) => !functionalChecksError(task.validation_checks))
    && tasks.every((task) => !task.artifact_input || (task.dependencies.includes(task.artifact_input.plan_task_id)
      && task.artifact_input.plan_task_id !== task.id && Boolean(task.validation_checks?.length)
      && tasks.some((source) => source.id === task.artifact_input?.plan_task_id && source.validation_checks?.length)))
    && criteria.split("\n").some((line) => line.trim());
  const currentConfigurationReady = goal.executor_kind === "deterministic_fixture"
    || (!bindingsQuery.isError
      // An unpinned Agent team routes each task by role, as configurationValid already allows.
      && ((goal.orchestration_mode === "agent_team" && !goal.binding_ref)
        || bindings.some((binding) => binding.bindingId === goal.binding_ref))
      && repositoryUsable(goal.repository));

  useEffect(() => { onEditingChange(mode !== null); }, [mode, onEditingChange]);
  const currentGitHubRepository = repositories.some((repository) => repository.full_name === goal.repository);
  const currentLocalProject = registeredLocalRepositories.has(goal.repository.trim());
  const configurationIssue = currentConfigurationReady ? ""
    : repositoriesQuery.isError && !currentLocalProject ? (repositoriesQuery.error?.message || "主机读不到 GitHub 仓库列表。")
    : bindingsQuery.isError ? "读不到模型绑定列表，请稍后重试。"
    : !currentGitHubRepository && projectsQuery.isPending ? "正在读取仓库和模型绑定…"
    : !currentGitHubRepository && projectsQuery.isError ? "主机读不到本地项目列表，请稍后重试。"
    : repositoriesQuery.isSuccess && !currentLocalProject && !currentGitHubRepository
      ? `仓库 ${goal.repository} 不在主机可用的仓库里：请编辑目标改用可用仓库，在主机上登记该项目，或确认 GitHub 账号有权限。`
    : bindingsQuery.isSuccess && goal.binding_ref && !bindings.some((binding) => binding.bindingId === goal.binding_ref)
      ? `模型绑定 ${goal.binding_ref} 不可用：请在设置里启用它，或编辑目标改用其他绑定。`
    : bindingsQuery.isSuccess && !goal.binding_ref && goal.orchestration_mode !== "agent_team"
      ? "这个目标还没有选择模型绑定：请编辑目标选择一个。"
    : repositoriesQuery.isPending || bindingsQuery.isPending ? "正在读取仓库和模型绑定…"
    : "当前执行配置尚不可用，请编辑目标配置并核对仓库和模型绑定。";
  useEffect(() => { onConfigurationReady(currentConfigurationReady, configurationIssue); },
    [currentConfigurationReady, configurationIssue, onConfigurationReady]);

  function reload(nextMode = mode) {
    setBase(structuredClone(goal));
    setDraft(configuration(goal));
    setTasks(structuredClone(goal.tasks));
    setCriteria(goal.acceptance_criteria.join("\n"));
    setError("");
    setMode(nextMode);
  }

  async function save() {
    if (stale || !editable || busy) return;
    setError("");
    try {
      if (mode === "configuration") {
        if (!configurationValid) return;
        await onSaveConfiguration(base, { ...draft, objective: draft.objective.trim() });
      } else {
        if (!planValid || goal.status !== "PLANNED") return;
        await onSavePlan(base, { tasks, acceptance_criteria: criteria.split("\n").map((line) => line.trim()).filter(Boolean) });
      }
      setMode(null);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "保存失败，本地修改已保留。");
    }
  }

  function updateChecks(index: number, checks: FunctionalCheckInput[]) {
    setTasks(tasks.map((task, item) => item === index ? { ...task, validation_checks: checks } : task));
  }

  const Settings = draftAction ? "details" : "div";
  return <div className="mt-5" data-testid="goal-review-editor">
    {!mode && editable && <div className="flex flex-wrap gap-2">
      {draftAction}
      <button type="button" className={buttonClass} disabled={busy} onClick={() => reload("configuration")}>
        {draftAction ? "编辑需求" : "编辑目标配置"}
      </button>
      {goal.status === "PLANNED" && <button type="button" className={buttonClass} disabled={busy} onClick={() => reload("plan")}>编辑当前计划</button>}
      {goal.orchestration_mode === "agent_team" && <AgentPlanButton goal={goal} busy={busy} />}
    </div>}
    {mode && <div className="space-y-4 rounded-xl border border-ra-border bg-ra-light/20 p-4">
      {!draftAction && <p className="text-sm font-medium">{mode === "configuration" ? "目标配置" : "计划内容"} · 版本 {base.revision}</p>}
      {!draftAction && <p className="text-xs text-ra-text-secondary">保存修改后需要重新审阅。编辑期间不会批准或启动目标。</p>}
      {(stale || !editable) && <div role="alert" className="text-sm text-ra-status-warning">
        目标状态已更新，本地输入仍保留。请重新载入后核对修改。
        <button type="button" className={`${buttonClass} ml-2`} disabled={busy} onClick={() => reload()}>放弃本地修改并重新载入</button>
      </div>}
      {mode === "configuration" ? <>
        <label className="block text-sm">{draftAction ? "需求内容" : "目标规格"}
          <textarea aria-label={draftAction ? "需求内容" : "目标规格"} className={fieldClass} value={draft.objective}
            onKeyDown={event => {
              if (draftAction && event.ctrlKey && !event.altKey && !event.shiftKey && event.key.toLowerCase() === "s") {
                event.preventDefault();
                if (!event.repeat && !event.nativeEvent.isComposing && event.keyCode !== 229) void save();
              }
            }}
            onChange={(event) => setDraft({ ...draft, objective: event.target.value })} disabled={busy} rows={draftAction ? 5 : 3} />
        </label>
        <Settings className="space-y-4">
          {draftAction && <summary className="cursor-pointer text-sm font-medium text-ra-text-secondary">
            {configurationValid || !draft.objective.trim() ? "助手与项目设置" : "请核对助手与项目设置"}
          </summary>}
          <label className="block text-sm">执行器<select aria-label="目标执行器" className={fieldClass} value={draft.executor_kind} disabled={busy}
            onChange={(event) => { const executor = event.target.value as PlatformGoal["executor_kind"];
              setDraft({ ...draft, executor_kind: executor, orchestration_mode: "single", binding_ref: "" }); }}>
            <option value="deterministic_fixture">确定性测试（无模型）</option><option value="opencode">OpenCode</option><option value="codex">Codex（单任务）</option><option value="claude_code">Claude Code（单任务）</option>
          </select></label>
          {isOpenCode ? <>
            <label className="block text-sm">仓库<select aria-label="目标仓库" className={fieldClass} value={draft.repository} disabled={busy || repositoriesQuery.isPending}
              onChange={(event) => setDraft({ ...draft, repository: event.target.value })}>
              <option value="">选择仓库</option>
              {draft.repository && !repositoryOptions.some((option) => option.value === draft.repository)
                && <option value={draft.repository} disabled>{draft.repository}（未在当前列表中找到）</option>}
              {repositoryOptions.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
            </select></label>
            <label className="block text-sm">模型绑定<select aria-label="目标模型绑定" className={fieldClass} value={draft.binding_ref} disabled={busy || bindingsQuery.isPending}
              onChange={(event) => setDraft({ ...draft, binding_ref: event.target.value })}>
              <option value="">选择模型绑定</option>
              {draft.binding_ref && !bindings.some((binding) => binding.bindingId === draft.binding_ref)
                && <option value={draft.binding_ref} disabled>{draft.binding_ref}（不可用）</option>}
              {bindings.map((binding) => <option key={binding.bindingId} value={binding.bindingId}>{binding.name} · {binding.modelId}</option>)}
            </select></label>
            <label className="block text-sm">协作方式<select aria-label="目标协作方式" className={fieldClass} value={draft.orchestration_mode} disabled={busy}
              onChange={(event) => setDraft({ ...draft, orchestration_mode: event.target.value as PlatformGoal["orchestration_mode"] })}>
              <option value="single">单 Agent</option>
              {!nativeSingleOnly && <option value="sequential_team">同一任务中的多 Agent 协作</option>}
              <option value="agent_team">多 Agent 分工（按 Agent 团队派发）</option>
            </select></label>
            {repositoriesQuery.isError && <p role="alert">仓库列表读取失败。<button type="button" onClick={() => void repositoriesQuery.refetch()}>重试仓库列表</button></p>}
            {bindingsQuery.isError && <p role="alert">模型绑定读取失败。<button type="button" onClick={() => void bindingsQuery.refetch()}>重试模型绑定</button></p>}
            {(bindingsQuery.isPending || repositoriesQuery.isPending) && <p className="text-sm">正在读取仓库与模型绑定…</p>}
            {!bindingsQuery.isPending && !bindingsQuery.isError && bindings.length === 0 && <p className="text-sm">暂无可用的 OpenCode 模型绑定，请先在设置中配置。</p>}
            {!repositoriesQuery.isPending && !repositoriesQuery.isError && repositoryOptions.length === 0 && <p className="text-sm">暂无可选仓库。</p>}
          </> : <label className="block text-sm">仓库<input aria-label="目标仓库" className={fieldClass} value={draft.repository} disabled={busy}
            onChange={(event) => setDraft({ ...draft, repository: event.target.value })} /></label>}
        </Settings>
      </> : <>
        {tasks.map((task, index) => <fieldset key={task.id} className="space-y-2 rounded-lg border border-ra-border p-3">
          <legend className="text-xs">{task.id} · 前置任务：{task.dependencies.join("、") || "无"}</legend>
          <label className="block text-sm">任务名称<input aria-label={`任务 ${task.id} 名称`} className={fieldClass} value={task.title} disabled={busy}
            onChange={(event) => setTasks(tasks.map((entry, item) => item === index ? { ...entry, title: event.target.value } : entry))} /></label>
          <label className="block text-sm">任务说明<textarea aria-label={`任务 ${task.id} 说明`} className={fieldClass} value={task.instruction ?? ""} disabled={busy} rows={4}
            onChange={(event) => setTasks(tasks.map((entry, item) => item === index ? { ...entry, instruction: event.target.value } : entry))} /></label>
          {Boolean(task.allowed_paths?.length) && <p className="text-sm">允许修改：{task.allowed_paths?.join("、")}</p>}
          {goal.orchestration_mode === "agent_team" && <label className="block text-sm">负责 Agent<select aria-label={`任务 ${task.id} 负责 Agent`} className={fieldClass}
            value={task.agent_role ?? ""} disabled={busy}
            onChange={(event) => setTasks(tasks.map((entry, item) => {
              if (item !== index) return entry;
              const next = { ...entry };
              if (event.target.value) next.agent_role = event.target.value;
              else delete next.agent_role;
              return next;
            }))}>
            <option value="">默认（常规编码）</option><option value="planner">规划者</option><option value="complex">复杂编码</option>
            <option value="coder">常规编码</option><option value="simple">简单任务</option><option value="reviewer">审查者</option>
          </select></label>}
          <label className="block text-sm">输入产物<select aria-label={`任务 ${task.id} 输入产物`} className={fieldClass}
            value={task.artifact_input?.plan_task_id ?? ""} disabled={busy}
            onChange={(event) => setTasks(tasks.map((entry, item) => item === index ? { ...entry,
              artifact_input: event.target.value ? { plan_task_id: event.target.value } : null } : entry))}>
            <option value="">不使用前置任务产物</option>
            {tasks.filter((source) => source.id !== task.id && task.dependencies.includes(source.id)).map((source) =>
              <option key={source.id} value={source.id} disabled={!source.validation_checks?.length}>{source.id} · {source.title}</option>)}
          </select></label>
          <p className="text-xs text-ra-text-secondary">选择后，本任务将使用该前置任务已通过检查的代码产物。双方都需要功能检查；仅验证任务不会修改输入。</p>
          {task.artifact_input && (!task.validation_checks?.length || !tasks.some((source) => source.id === task.artifact_input?.plan_task_id && source.validation_checks?.length))
            && <p role="alert" className="text-xs text-ra-status-error">输入任务和当前任务都需要功能检查。</p>}
          <div className="space-y-2">
            <p className="text-sm font-medium">功能检查</p>
            <p className="text-xs text-ra-text-secondary">选择任务完成后必须通过的检查。目录相对于仓库根目录；保存后须重新审阅计划。</p>
            {(task.validation_checks ?? []).map((check, checkIndex, checks) => <div key={checkIndex} className="flex flex-wrap items-end gap-2">
              <label className="min-w-0 flex-1 text-xs">检查类型<select aria-label={`任务 ${task.id} 检查 ${checkIndex + 1} 类型`} className={fieldClass} value={check.profile_id} disabled={busy}
                onChange={(event) => updateChecks(index, checks.map((entry, item) => item === checkIndex ? (({ targets: _targets, ...rest }) => ({ ...rest, profile_id: event.target.value as FunctionalCheckInput["profile_id"] }))(entry) : entry))}>
                {Object.entries(FUNCTIONAL_PROFILES).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
              </select></label>
              <label className="min-w-0 flex-1 text-xs">检查目录<input aria-label={`任务 ${task.id} 检查 ${checkIndex + 1} 目录`} className={fieldClass} value={check.working_directory} disabled={busy}
                onChange={(event) => updateChecks(index, checks.map((entry, item) => item === checkIndex ? { ...entry, working_directory: event.target.value } : entry))} /></label>
              {check.profile_id === "python_pytest" && <label className="min-w-0 flex-[2] text-xs">测试文件（可选，逗号分隔；留空则运行目录下全部测试）<input aria-label={`任务 ${task.id} 检查 ${checkIndex + 1} 测试文件`} className={fieldClass}
                value={(check.targets ?? []).join(", ")} disabled={busy}
                onChange={(event) => updateChecks(index, checks.map((entry, item) => {
                  if (item !== checkIndex) return entry;
                  const targets = event.target.value.split(",").map((value) => value.trim()).filter(Boolean);
                  const next: FunctionalCheckInput = { ...entry, targets };
                  if (!targets.length) delete next.targets;
                  return next;
                }))} /></label>}
              <button type="button" className={buttonClass} aria-label={`移除任务 ${task.id} 检查 ${checkIndex + 1}`} disabled={busy}
                onClick={() => updateChecks(index, checks.filter((_, item) => item !== checkIndex))}>移除</button>
            </div>)}
            {functionalChecksError(task.validation_checks) && <p role="alert" className="text-xs text-ra-status-error">{functionalChecksError(task.validation_checks)}</p>}
            <button type="button" className={buttonClass} aria-label={`添加任务 ${task.id} 功能检查`} disabled={busy || (task.validation_checks?.length ?? 0) >= 8}
              onClick={() => updateChecks(index, [...(task.validation_checks ?? []), { profile_id: "python_pytest", working_directory: "." }])}>添加功能检查</button>
          </div>
        </fieldset>)}
        <label className="block text-sm">验收标准（每行一项）<textarea aria-label="计划验收标准" className={fieldClass} value={criteria} disabled={busy} rows={4}
          onChange={(event) => setCriteria(event.target.value)} /></label>
      </>}
      {error && <p role="alert" className="text-sm text-ra-status-error">{error}</p>}
      <div className="flex flex-wrap gap-2">
        <button type="button" className={buttonClass} disabled={busy || stale || !editable || (mode === "configuration" ? !configurationValid : !planValid)} onClick={() => void save()}>
          {draftAction ? "保存草稿" : mode === "configuration" ? "保存目标配置" : "保存计划修改"}
        </button>
        <button type="button" className={buttonClass} disabled={busy} onClick={() => setMode(null)}>取消编辑</button>
      </div>
    </div>}
  </div>;
}
