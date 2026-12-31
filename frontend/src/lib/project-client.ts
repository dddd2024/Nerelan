import { httpErrorMessage } from "@/lib/http-errors";
import type { Task } from "@/types";

/**
 * Registered project workspaces and local delivery, both owned by the host.
 * The browser lists what the host registered and asks it to deliver; it never
 * supplies a worktree path, validation commands or an unvalidated override.
 */
export interface RegisteredProject {
  repository: string;
  repoDir: string;
  mode: string;
  defaultBranch: string;
  validationLabel?: string;
  hasDeliveryCheck?: boolean;
  offlineApp?: boolean;
  appTitle?: string;
  hasWorkHistory?: boolean;
}

export interface TrialRow {
  state: "passed" | "failed" | "untested";
  name: string;
  detail: string;
}

export function trialRows(rows: unknown): TrialRow[] {
  return Array.isArray(rows) ? rows.filter(row =>
    row && ["passed", "failed", "untested"].includes(row.state)
    && typeof row.name === "string" && typeof row.detail === "string") : [];
}

export function lastTrialFailure(task: Task): TrialRow[] {
  const last = [...task.evidence].reverse().find(row => row.category === "ValidationCommand");
  if (!last?.detail) return [];
  try {
    const check = JSON.parse(last.detail);
    return check.returncode === 1 ? trialRows(check.trials) : [];
  } catch { return []; }
}

export interface LocalDeliveryValidation {
  trials?: TrialRow[];
  command: string[];
  returncode: number;
  durationMs: number;
  stdoutExcerpt: string;
  stderrExcerpt: string;
}

/** The host's delivery receipt, as returned by POST /api/tasks/{id}/deliver-local. */
export interface LocalDeliveryReceipt {
  status: "DELIVERED" | "FAILED";
  reason: string;
  goalId: string;
  taskId: string;
  repository: string;
  branch: string;
  commitSha: string;
  firstVersion?: boolean;
  patchPath: string;
  manifestPath: string;
  changedFiles: string[];
  validations: LocalDeliveryValidation[];
}

/** A refusal before any delivery ran (not deliverable, busy, unregistered, no credential). */
export class LocalDeliveryRefusal extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = "LocalDeliveryRefusal";
    this.status = status;
    this.code = code;
  }
}

/** Backend statuses POST /deliver-local accepts; anything else is refused by the host. */
export const LOCAL_DELIVERY_ELIGIBLE_STATUSES = new Set(["READY_FOR_REVIEW", "COMPLETED"]);

const API_BASE =
  import.meta.env.VITE_TASK_API_BASE ?? "http://127.0.0.1:8766";

function _isMock() {
  const mode = import.meta.env.MODE;
  if (mode === "mock") return true;
  if (mode === "test") {
    return !import.meta.env.VITE_TASK_CLIENT_USE_HTTP;
  }
  return false;
}

async function _json(response: Response): Promise<Record<string, unknown>> {
  const text = await response.text();
  if (!text) return {};
  try {
    const parsed = JSON.parse(text) as unknown;
    return parsed && typeof parsed === "object" && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>) : {};
  } catch {
    throw new Error("服务返回了无法解析的响应。");
  }
}

function _text(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function _code(payload: Record<string, unknown>, fallback: string): string {
  const code = payload.error;
  return typeof code === "string" && /^[A-Za-z0-9_.:-]{1,160}$/.test(code) ? code : fallback;
}

const REFUSAL_MESSAGES: Record<string, string> = {
  task_not_deliverable: "只有待审查或已完成的任务可以交付到本地。",
  local_delivery_in_progress: "这个任务正在交付中，请等它结束后刷新页面查看结果。",
  repository_workspace_unconfigured: "主机还没有登记这个仓库的本地工作区：请先在主机上登记该项目。",
  project_registry_unconfigured: "主机没有配置项目登记表：请在主机上配置后再交付。",
  repository_workspace_mismatch: "登记的本地目录与任务的仓库身份不一致：请在主机上检查项目登记。",
  repository_workspace_invalid: "登记的本地目录不可用：请在主机上检查该项目的目录。",
  invalid_task_worktree_path: "主机找不到这个任务的工作区，无法交付。",
};

export function localDeliveryRefusalMessage(status: number, code: string): string {
  return REFUSAL_MESSAGES[code] ?? httpErrorMessage(status, code);
}

export interface RegisteredProjectCatalog {
  projects: RegisteredProject[];
  canChooseLocal: boolean;
}

export async function fetchProjectCatalog(): Promise<RegisteredProjectCatalog> {
  if (_isMock()) return { projects: [], canChooseLocal: false };
  const response = await fetch(`${API_BASE}/api/projects`, {
    headers: { Accept: "application/json" },
  });
  const payload = await _json(response).catch(() => ({} as Record<string, unknown>));
  if (!response.ok) {
    throw new Error(httpErrorMessage(response.status, _code(payload, "")));
  }
  if (!Array.isArray(payload.projects)) throw new Error("服务返回的项目列表格式不正确。");
  const registered = payload.projects
    .filter((entry): entry is Record<string, unknown> => Boolean(entry) && typeof entry === "object")
    .map((entry) => ({
      repository: _text(entry.repository),
      repoDir: _text(entry.repo_dir),
      mode: _text(entry.mode),
      defaultBranch: _text(entry.default_branch),
      ...(entry.validation_profile === "offline_html" && { offlineApp: true, appTitle: _text(entry.app_title),
        hasWorkHistory: entry.has_work_history === true }),
      ...(typeof entry.validation_label === "string" && {
        validationLabel: entry.validation_label,
        hasDeliveryCheck: Boolean(entry.validation_profile || (Array.isArray(entry.validation_commands) && entry.validation_commands.length)),
      }),
    }))
    .filter((project) => project.repository.includes("/"));
  return { canChooseLocal: payload.can_choose_local === true, projects: registered };
}

export async function fetchRegisteredProjects(): Promise<RegisteredProject[]> {
  return (await fetchProjectCatalog()).projects;
}

const PICKER_MESSAGES: Record<string, string> = {
  project_picker_unavailable: "系统项目选择窗口不可用，请确认正在使用桌面主机，或手动填写已登记的仓库。",
  project_picker_busy: "已有项目选择窗口打开，请先在系统窗口完成或取消选择。",
  project_picker_timeout: "项目选择已超时，请关闭旧窗口后重试。",
  repository_workspace_invalid: "请选择可用的 Git 项目根目录，包含 .git 的那一层。",
  project_workspace_conflict: "与已有登记冲突。若已设置检查，请重新选择并沿用已有检查。",
  app_create_failed: "无法创建小工具，请检查本机存储空间和 Git 安装情况。",
  app_location_invalid: "小工具的保存位置不可用。原有文件已保留。",
  local_project_head_required: "所选 Git 项目尚无提交，请先创建一次提交后重试。",
  project_validation_unavailable: "验证配置不可用，请检查本机测试工具。",
};

export async function chooseLocalProject(createId?: string): Promise<RegisteredProject | null> {
  if (_isMock()) throw new Error(PICKER_MESSAGES.project_picker_unavailable);
  let response: Response;
  try {
    const action = createId ? "create-app" : "choose-local";
    response = await fetch(`${API_BASE}/api/projects/${action}`, {
      method: "POST",
      headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify(createId ? { operation_id: createId } : {}),
    });
  } catch {
    throw new Error("无法连接主机，请检查桌面服务后重试。");
  }
  const payload = await _json(response).catch(() => {
    throw new Error("主机响应无法读取，请重试或检查主机版本。");
  });
  if (!response.ok) {
    throw new Error(PICKER_MESSAGES[_code(payload, "")] ?? "选择项目失败，请检查主机状态后重试。");
  }
  if (payload.project === null) return null;
  const project = payload.project;
  if (!project || typeof project !== "object" || Array.isArray(project)) {
    throw new Error("主机返回的项目无效，请重试或检查主机版本。");
  }
  const entry = project as Record<string, unknown>;
  if (typeof entry.repository !== "string" || !/^[^\s/]+\/[^\s/]+$/.test(entry.repository)
      || typeof entry.repo_dir !== "string" || !entry.repo_dir.trim()
      || (entry.mode !== "local" && entry.mode !== "directory")
      || typeof entry.default_branch !== "string" || !entry.default_branch.trim()
      || typeof payload.validation_label !== "string" || !payload.validation_label.trim()) {
    throw new Error("主机返回的项目无效，请重试或检查主机版本。");
  }
  return {
    repository: entry.repository, repoDir: entry.repo_dir, mode: entry.mode, defaultBranch: entry.default_branch,
    validationLabel: payload.validation_label,
    ...(entry.validation_profile === "offline_html" && { offlineApp: true, hasDeliveryCheck: true }),
  };
}

/** Registered local-mode or non-Git directory-mode projects; identity is the exact registered owner/repo. */
export function localProjects<T extends Pick<RegisteredProject, "mode">>(projects: T[] | undefined): T[] {
  return (projects ?? []).filter((project) => project.mode === "local" || project.mode === "directory");
}

function _receipt(payload: Record<string, unknown>): LocalDeliveryReceipt | null {
  const status = payload.status;
  if (status !== "DELIVERED" && status !== "FAILED") return null;
  const validations = Array.isArray(payload.validations) ? payload.validations : [];
  return {
    status: status as LocalDeliveryReceipt["status"],
    reason: _text(payload.reason),
    goalId: _text(payload.goal_id),
    taskId: _text(payload.task_id),
    repository: _text(payload.repository),
    branch: _text(payload.branch),
    commitSha: _text(payload.commit_sha),
    ...(payload.first_version === true && { firstVersion: true }),
    patchPath: _text(payload.patch_path),
    manifestPath: _text(payload.manifest_path),
    changedFiles: (Array.isArray(payload.changed_files) ? payload.changed_files : [])
      .filter((path): path is string => typeof path === "string"),
    validations: validations
      .filter((entry): entry is Record<string, unknown> => Boolean(entry) && typeof entry === "object")
      .map((entry) => ({
        command: (Array.isArray(entry.command) ? entry.command : []).map(String),
        returncode: typeof entry.returncode === "number" ? entry.returncode : -1,
        durationMs: typeof entry.duration_ms === "number" ? entry.duration_ms : 0,
        stdoutExcerpt: _text(entry.stdout_excerpt),
        stderrExcerpt: _text(entry.stderr_excerpt),
        ...(Array.isArray(entry.trials) && { trials: trialRows(entry.trials) }),
      })),
  };
}

export function savedLocalDelivery(task: Pick<Task, "id" | "repository" | "evidence">): LocalDeliveryReceipt | null {
  for (const item of task.evidence) {
    if (item.category !== "LocalDelivery" || !item.detail) continue;
    try {
      const payload = JSON.parse(item.detail);
      if (!payload || typeof payload !== "object" || Array.isArray(payload)) continue;
      const receipt = _receipt({ ...payload, status: "DELIVERED", reason: "local_delivery_succeeded" });
      if (receipt && receipt.taskId === task.id && receipt.repository === task.repository
          && receipt.branch && receipt.branch === item.label
          && /^[a-f0-9]{40}$/.test(receipt.commitSha) && receipt.commitSha === item.value) return receipt;
    } catch {
      // A malformed evidence detail cannot be displayed as a delivery result.
    }
  }
  return null;
}


// Keep only the original opaque ID in the private tab, never the confirmation.
function attemptKey(taskId: string) {
  return JSON.stringify(["delivery-attempt", API_BASE, taskId]);
}

export function savedAttempt(taskId: string): string | null {
  try {
    const value = sessionStorage.getItem(attemptKey(taskId));
    return value && /^[a-zA-Z0-9_-]{16,96}$/.test(value) ? value : null;
  } catch {
    return null;
  }
}

function startAttempt(taskId: string) {
  try {
    const key = attemptKey(taskId);
    if (sessionStorage.getItem(key) === null) sessionStorage.setItem(key, crypto.randomUUID());
    const id = savedAttempt(taskId);
    if (id) return id;
  } catch { /* Storage must survive a reload before Save can be sent. */ }
  throw new LocalDeliveryRefusal(409, "attempt_unavailable", "此窗口无法保留保存编号，未发起保存。");
}

export type RecoveryConfirmation = { nonce: string; binding: string };
const digest = (value: unknown) => typeof value === "string" && /^[0-9a-f]{64}$/.test(value);

export async function deliveryStatus(taskId: string, signal: AbortSignal) {
  if (_isMock()) return "MANUAL_HOLD";
  const response = await fetch(`${API_BASE}/api/tasks/${encodeURIComponent(taskId)}/delivery-status`,
    { signal, cache: "no-store" });
  if (response.status !== 200) throw new Error("status_unavailable");
  const data = await _json(response);
  if (data.state === "CANDIDATE_HEAD" && data.binding === "EXPLICIT" && data.index === "MATCH"
      && (data.target === "ABSENT" || data.target === "MATCH") && digest(data.observation_digest)) {
    return "CANDIDATE_HEAD";
  }
  if (Object.keys(data).length === 1 && (data.state === "NO_INTENT" || data.state === "RECORDED"
      || data.state === "LEGACY")) return data.state;
  return "MANUAL_HOLD";
}

export async function recoverDelivery(taskId: string, attempt: string, confirm?: RecoveryConfirmation) {
  if (_isMock() || !attempt || savedAttempt(taskId) !== attempt) throw new Error("attempt_unavailable");
  const response = await fetch(`${API_BASE}/api/tasks/${encodeURIComponent(taskId)}/delivery-recovery`, {
    method: "POST", headers: { Accept: "application/json", "Content-Type": "application/json" },
    body: JSON.stringify(confirm
      ? { action: "resume", save_attempt_id: attempt, confirm: true, nonce: confirm.nonce, binding: confirm.binding }
      : { action: "prepare", save_attempt_id: attempt }),
  });
  const data = await _json(response);
  if (response.status !== 200) throw new Error(_code(data, "unavailable"));
  if (confirm && data.status === "DELIVERED" && /^[a-f0-9]{40}(?:[a-f0-9]{24})?$/.test(_text(data.commit_sha))) {
    return null;
  }
  if (!confirm && data.state === "CONFIRM_REQUIRED" && digest(data.nonce) && digest(data.binding)) {
    return { nonce: _text(data.nonce), binding: _text(data.binding) };
  }
  throw new Error("unavailable");
}

/**
 * Ask the host to deliver the task's worktree into the registered local
 * repository. A FAILED receipt (HTTP 409 with a status) is returned, not
 * thrown: it is the host's account of what ran. Only a refusal throws.
 */
export async function deliverLocalTask(taskId: string): Promise<LocalDeliveryReceipt> {
  if (!taskId) throw new Error("taskId is required");
  if (_isMock()) {
    throw new LocalDeliveryRefusal(0, "local_delivery_unavailable", "演示模式不连接主机，无法交付到本地。");
  }
  const response = await fetch(`${API_BASE}/api/tasks/${encodeURIComponent(taskId)}/deliver-local`, {
    method: "POST",
    headers: { Accept: "application/json", "Content-Type": "application/json" },
    body: JSON.stringify({ save_attempt_id: startAttempt(taskId) }),
  });
  const payload = await _json(response).catch(() => ({} as Record<string, unknown>));
  const receipt = response.ok || response.status === 409 ? _receipt(payload) : null;
  if (receipt) return receipt;
  const code = _code(payload, response.ok ? "invalid_response" : "local_delivery_failed");
  throw new LocalDeliveryRefusal(response.status, code, localDeliveryRefusalMessage(response.status, code));
}


export type LocalVersion = "saved" | "original" | "try";

export type VersionRef = Pick<LocalDeliveryReceipt, "taskId" | "repository" | "commitSha"> & { baseSha?: string; firstVersion?: boolean };

export async function exportLocalVersion(receipt: VersionRef, version: LocalVersion) {
  if (_isMock()) throw new Error("演示模式无法取出本机文件。");
  const unconfirmed = version === "try" ? "无法确认是否已启动。请先检查是否已有试用窗口。" : "暂时无法确认是否取出成功。请先查看选择的位置，避免重复操作。";
  const response = await fetch(`${API_BASE}/api/tasks/${encodeURIComponent(receipt.taskId)}/export-local`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ version }),
  }).catch(() => { throw new Error(unconfirmed); });
  const payload = await _json(response).catch(() => ({} as Record<string, unknown>));
  if (!response.ok) {
    const reasons: Record<string, string> = {
      local_trial_unsupported: "只支持项目顶层有一个 .pyw 启动文件的软件。你仍可取出新版，按项目说明打开。",
      local_trial_failed: "未能打开试用。可以先取出新版，检查电脑上是否安装了程序需要的工具。",
      local_trial_unverified: "没有通过保存检查的记录，暂时不能直接试用。",
      local_trial_closed: "程序刚启动就退出了。可以取出新版，检查运行条件。",
      local_version_exists: "这个位置已有同名文件夹，里面的内容已保留。请选其他位置。",
      local_version_destination: "请选择原项目和 Nerelan 工作目录以外的本机文件夹。",
      local_version_unavailable: "无法核对保存记录，请检查项目和保存版本是否仍在这台电脑上。",
      local_version_unsupported: "这个版本包含暂不支持的文件类型，无法完整取出。",
      local_version_failed: "未能取出完整版本。请检查项目文件、保存位置和剩余空间。",
      project_picker_busy: "请先完成已打开的文件夹选择。",
      project_picker_timeout: "选择文件夹已超时，请重新选择。",
      project_picker_unavailable: "请通过 Windows 桌面启动 Nerelan 后再试。",
    };
    throw new Error(reasons[_code(payload, "")] ?? unconfirmed);
  }
  if (payload.cancelled === true) return null;
  const sha = _text(payload.commit_sha);
  if (payload.task_id !== receipt.taskId || payload.version !== version || !_text(payload.folder)
      || !/^[a-f0-9]{40}$/.test(sha) || (version !== "original" && sha !== receipt.commitSha)
      || (version === "original" && receipt.baseSha && sha !== receipt.baseSha)) {
    throw new Error(unconfirmed);
  }
  return { folder: _text(payload.folder), opened: payload.opened === true, launcher: _text(payload.launcher), version };
}


export async function previewLocalApp(receipt: VersionRef) {
  if (_isMock()) throw new Error("请在桌面应用里打开试用。");
  const response = await fetch(`${API_BASE}/api/tasks/${encodeURIComponent(receipt.taskId)}/preview-local`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
  });
  const result = await _json(response);
  if (!response.ok || result.opened !== true || result.commit_sha !== receipt.commitSha || result.task_id !== receipt.taskId) {
    throw new Error("未能确认试用窗口已打开。请检查桌面程序或取出新版。");
  }
}

export interface ProjectItem {
  task_id: string | null;
  goal_id: string | null;
  title: string;
  updated_at: string;
  file_count?: number;
  trials?: TrialRow[];
}

export interface SavedVersion extends ProjectItem {
  task_id: string;
  commit_sha: string;
  base_sha: string;
  can_try?: boolean;
  number: number;
  checked: boolean;
}

export interface ProjectOverview {
  repository: string;
  current: SavedVersion | null;
  original: SavedVersion | null;
  older: SavedVersion[];
  unfinished: Array<ProjectItem & { kind: "draft" | "plan" | "active" | "unsaved" | "retry"; can_continue?: boolean }>;
  unavailable: number;
}

export const projectVersionsKey = (repository: string) => ["project-versions", repository] as const;

export async function fetchProjectVersions(repository: string, signal?: AbortSignal): Promise<ProjectOverview> {
  const response = await fetch(`${API_BASE}/api/projects/versions?repository=${encodeURIComponent(repository)}`,
    { headers: { Accept: "application/json" }, cache: "no-store", signal });
  if (!response.ok) throw new Error("暂时读不到项目版本，请检查项目文件夹是否还在。");
  const result = await _json(response);
  if (result.repository !== repository || !Array.isArray(result.older) || !Array.isArray(result.unfinished)) {
    throw new Error("无法核对此项目的保存记录。");
  }
  return result as unknown as ProjectOverview;
}
