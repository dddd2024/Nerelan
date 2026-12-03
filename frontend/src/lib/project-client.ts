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
}

export interface LocalDeliveryValidation {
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

export async function fetchRegisteredProjects(): Promise<RegisteredProject[]> {
  if (_isMock()) return [];
  const response = await fetch(`${API_BASE}/api/projects`, {
    headers: { Accept: "application/json" },
  });
  const payload = await _json(response).catch(() => ({} as Record<string, unknown>));
  if (!response.ok) {
    throw new Error(httpErrorMessage(response.status, _code(payload, "")));
  }
  const projects = Array.isArray(payload.projects) ? payload.projects : [];
  return projects
    .filter((entry): entry is Record<string, unknown> => Boolean(entry) && typeof entry === "object")
    .map((entry) => ({
      repository: _text(entry.repository),
      repoDir: _text(entry.repo_dir),
      mode: _text(entry.mode),
      defaultBranch: _text(entry.default_branch),
    }))
    .filter((project) => project.repository.includes("/"));
}

/** Registered local-mode projects; identity is the exact registered owner/repo. */
export function localProjects<T extends Pick<RegisteredProject, "mode">>(projects: T[] | undefined): T[] {
  return (projects ?? []).filter((project) => project.mode === "local");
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
    body: JSON.stringify({}),
  });
  const payload = await _json(response).catch(() => ({} as Record<string, unknown>));
  const receipt = response.ok || response.status === 409 ? _receipt(payload) : null;
  if (receipt) return receipt;
  const code = _code(payload, response.ok ? "invalid_response" : "local_delivery_failed");
  throw new LocalDeliveryRefusal(response.status, code, localDeliveryRefusalMessage(response.status, code));
}
