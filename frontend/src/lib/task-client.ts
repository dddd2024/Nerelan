import type { ActivityEvent, Task, TestStatus } from "@/types";
import { normalizeActivityEventType } from "@/lib/task-labels";
import { runDisplayState } from "@/lib/format";
import { CLIENT_CREDENTIAL_MISSING, isCredentialError } from "@/lib/http-errors";
import { functionalTestStatus, normalizeFunctionalValidation } from "@/lib/functional-validation";
export type ExecutorKind = "deterministic_fixture" | "opencode" | "codex" | "claude_code";

export interface BackendTaskCreatePayload {
  title: string;
  repository?: string;
  executor_kind?: ExecutorKind;
  model_profile_ref?: string;
  binding_ref?: string;
  permission_profile?: string;
  policy_ref?: string;
  workspace?: string;
  branch?: string;
  idempotency_key?: string;
}

export interface BackendTaskCreateResponse extends Record<string, unknown> {
  id: string;
  title: string;
  repository: string;
  status: string;
  state: string;
  executor_kind: string;
  execution_id: string;
  created_at: string;
  updated_at: string;
  goal_id?: string;
  window_id?: string;
  failure_classification?: string;
  failure_detail?: string;
  changed_files?: Array<Record<string, unknown>>;
  evidence?: Array<Record<string, unknown>>;
  events?: Array<Record<string, unknown>>;
  frontend_task?: Record<string, unknown>;
  publication?: Record<string, unknown> | null;
}

export interface BackendTaskListResponse extends Record<string, unknown> {
  tasks: Array<Record<string, unknown>>;
  total: number;
}

export type BackendTaskDetailResponse = BackendTaskCreateResponse;

export interface BackendTaskEventsResponse extends Record<string, unknown> {
  task_id: string;
  events: Array<Record<string, unknown>>;
}

export interface PublishTaskInput {
  windowId: string;
  title: string;
  allowedPaths: string[];
}

export interface BackendPublicationResponse extends Record<string, unknown> {
  task_id: string;
  status: string;
  branch: string;
  commit_sha: string;
  pr_number: number;
  pr_url: string;
  base_branch: string;
  failure_classification: string;
}

const API_BASE =
  import.meta.env.VITE_TASK_API_BASE ?? "http://127.0.0.1:8766";

const _VALID_TEST_STATUSES = new Set([
  "PASS",
  "FAIL",
  "RUNNING",
  "PENDING",
] as const);
const _VALID_RISK_TIERS = new Set(["R0", "R1", "R2", "R3"] as const);
const _VALID_AUTHORITY_STATUSES = new Set([
  "APPROVED",
  "CANDIDATE",
  "EXPIRED",
  "MISSING",
  "REVOKED",
] as const);
const _VALID_WORKFLOW_STATUSES = new Set([
  "SUCCESS",
  "FAILURE",
  "PENDING",
  "RUNNING",
  "NEUTRALIZED",
  "UNKNOWN",
] as const);

function _deriveTestStatus(raw: Record<string, unknown>): string {
  const validationExitCode = (raw as { validation_exit_code?: unknown }).validation_exit_code;
  if (
    typeof validationExitCode === "number" &&
    !Number.isNaN(validationExitCode) &&
    validationExitCode !== 0
  ) {
    return "FAIL";
  }
  const status = String((raw as { status?: string }).status ?? "");
  if (status === "VALIDATING") {
    return "RUNNING";
  }
  const ft = raw.frontend_task as Record<string, unknown> | undefined;
  const testStatus = String((ft ?? raw).testStatus ?? "");
  if (_VALID_TEST_STATUSES.has(testStatus as "PASS" | "FAIL" | "RUNNING" | "PENDING")) {
    return testStatus;
  }
  return "PENDING";
}

function _isMock() {
  const mode = import.meta.env.MODE;
  if (mode === "mock") return true;
  if (mode === "test") {
    return !import.meta.env.VITE_TASK_CLIENT_USE_HTTP;
  }
  return false;
}

async function _json<T>(response: Response): Promise<T> {
  const text = await response.text();
  if (!text) return {} as T;
  try {
    return JSON.parse(text) as T;
  } catch {
    throw new Error("服务返回了无法解析的响应。");
  }
}

function _array<T>(value: unknown): Array<T> {
  return Array.isArray(value) ? value : [];
}

/** Shared by the client and read hooks; safe to apply to an already normalized row. */
export function normalizeTaskActivity(value: unknown): ActivityEvent[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((row, index) => {
    if (!row || typeof row !== "object" || Array.isArray(row)) return [];
    const event = row as Record<string, unknown>;
    const rawType = event.type;
    const type = normalizeActivityEventType(rawType);
    const originalType = rawType === "UNKNOWN" ? event.sourceType : rawType;
    const sourceType = type === "UNKNOWN" && typeof originalType === "string"
      && originalType !== "UNKNOWN" && originalType ? originalType : undefined;
    return [{
      id: String(event.id ?? `a-${index}`),
      type,
      ...(sourceType ? { sourceType } : {}),
      timestamp: String(event.timestamp ?? ""),
      title: String(event.title ?? ""),
      description: String(event.description ?? ""),
      rawLog: String(event.rawLog ?? event.raw_log ?? ""),
      expanded: false,
    }];
  });
}

function _hasOwn(source: Record<string, unknown>, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(source, key);
}

function _governanceValue(
  source: Record<string, unknown>,
  raw: Record<string, unknown>,
  camelKey: string,
  snakeKey: string,
): unknown {
  if (_hasOwn(source, camelKey)) return source[camelKey];
  if (_hasOwn(source, snakeKey)) return source[snakeKey];
  if (source !== raw) {
    if (_hasOwn(raw, camelKey)) return raw[camelKey];
    if (_hasOwn(raw, snakeKey)) return raw[snakeKey];
  }
  return undefined;
}

function _issueNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isInteger(value) && value > 0
    ? value
    : null;
}

function _riskTier(value: unknown): "R0" | "R1" | "R2" | "R3" | "UNKNOWN" {
  return typeof value === "string" &&
    _VALID_RISK_TIERS.has(value as "R0" | "R1" | "R2" | "R3")
    ? (value as "R0" | "R1" | "R2" | "R3")
    : "UNKNOWN";
}

function _authorityStatus(
  value: unknown,
): "APPROVED" | "CANDIDATE" | "EXPIRED" | "MISSING" | "REVOKED" {
  return typeof value === "string" &&
    _VALID_AUTHORITY_STATUSES.has(
      value as "APPROVED" | "CANDIDATE" | "EXPIRED" | "MISSING" | "REVOKED",
    )
    ? (value as "APPROVED" | "CANDIDATE" | "EXPIRED" | "MISSING" | "REVOKED")
    : "MISSING";
}

function _workflowStatus(
  value: unknown,
): "SUCCESS" | "FAILURE" | "PENDING" | "RUNNING" | "NEUTRALIZED" | "UNKNOWN" {
  return typeof value === "string" &&
    _VALID_WORKFLOW_STATUSES.has(
      value as "SUCCESS" | "FAILURE" | "PENDING" | "RUNNING" | "NEUTRALIZED" | "UNKNOWN",
    )
    ? (value as "SUCCESS" | "FAILURE" | "PENDING" | "RUNNING" | "NEUTRALIZED" | "UNKNOWN")
    : "UNKNOWN";
}

// A legacy display alias is safe only if re-quoting its UTF-8 bytes reproduces
// the stored Git path exactly. Never look up a display path at another index.
function historicalPath(raw: string, display: unknown): string {
  if (typeof display !== "string" || !raw.startsWith('"') || !/\\[0-7]{3}/.test(raw) ||
      /[\uD800-\uDFFF]/u.test(display)) return raw;
  let quoted = '"';
  for (const byte of new TextEncoder().encode(display)) {
    if (byte >= 7 && byte <= 13) quoted += "\\" + "abtnvfr"[byte - 7];
    else if (byte < 32 || byte >= 127) quoted += "\\" + byte.toString(8).padStart(3, "0");
    else quoted += (byte === 34 || byte === 92 ? "\\" : "") + String.fromCharCode(byte);
  }
  return quoted + '"' === raw ? display : raw;
}

function draftCapture(raw: Record<string, unknown>, nested: Record<string, unknown> | undefined): Task["draftCapture"] {
  if (raw.status !== "FAILED" && raw.status !== "BLOCKED") return undefined;
  const receipt = raw.change_capture as Record<string, unknown> | null;
  const rows = raw.changed_files;
  const displayed = nested?.changes;
  if (nested?.id !== raw.id || !Array.isArray(rows) || !Array.isArray(displayed) || displayed.length !== rows.length ||
      receipt?.source !== "local_draft" || receipt.count !== rows.length) return "unknown";

  // The preview endpoint addresses the original index. Both projections must agree in order.
  const paths = new Set<string>();
  for (const [index, row] of rows.entries()) {
    const other = displayed[index];
    if (typeof row?.path !== "string" || !row.path.trim() || paths.has(row.path) || row.path !== other?.path ||
        !["new", "added", "modified", "deleted", "renamed"].includes(row.status) ||
        (row.status === "new" ? "added" : row.status) !== other.status ||
        !Number.isSafeInteger(row.additions) || row.additions < 0 || row.additions !== other.additions ||
        !Number.isSafeInteger(row.deletions) || row.deletions < 0 || row.deletions !== other.deletions) return "unknown";
    paths.add(row.path);
  }
  const expected = rows.length ? "captured_partial" : "captured_empty";
  return receipt.state === expected ? expected : "unknown";
}

// A queue or quota wait can outlast an execution. Refresh visible waits slowly.
export const WAITING_TASK_REFRESH_MS = 15_000;

// Keep both task hooks in sync with the host's display states.
const TASK_STATES: Record<Task["state"], true> = {
  READY_FOR_HUMAN: true,
  RUNNING: true,
  QUEUED: true,
  NOT_DISPATCHED: true,
  INTERRUPTED: true,
  CANCELLED: true,
  QUOTA_WAIT: true,
  BLOCKED_EXTERNAL: true,
  REWORK_REQUIRED: true,
  FAILED_TERMINAL: true,
  WAITING_FOR_OWNER: true,
};

export function normalizeTaskState(value: unknown, backendStatus?: unknown, blocker?: unknown): Task["state"] {
  const display = runDisplayState({
    state: typeof value === "string" ? value : "",
    status: typeof backendStatus === "string" ? backendStatus : undefined,
    dispatch_wait: blocker,
  });
  return Object.hasOwn(TASK_STATES, display) ? display as Task["state"] : "WAITING_FOR_OWNER";
}

function _normalizeTask(raw: Record<string, unknown>) {
  const ft = raw.frontend_task as Record<string, unknown> | undefined;
  const source = ft ?? raw;
  const executor = String(source.executor ?? raw.executor_kind ?? "");
  const validationCommandId = String(source.validationCommandId ?? source.validation_command_id ?? raw.validation_command_id ?? "");
  const functionalRaw = source.functionalValidation ?? raw.functionalValidation;
  const functionalValidation = functionalRaw !== undefined || validationCommandId === "approved_functional_checks"
    ? normalizeFunctionalValidation(functionalRaw, executor) : undefined;
  // Older hosts projected a quota pause as Owner attention and placed
  // checkpoint JSON in the blocker. Require the explicit backend status.
  const legacyPause = raw.status === "QUOTA_WAIT" && source.state !== "QUOTA_WAIT";
  let nextAction = legacyPause ? "Check available quota before continuing" : (source.nextAction as string | undefined) ?? "";
  if (nextAction === "Waiting for executor dispatch") {
    if (raw.status === "INTERRUPTED") nextAction = "Check run history for recovery options";
    if (raw.status === "CANCELLED") nextAction = "";
  }
  const state = legacyPause ? "QUOTA_WAIT" : source.state ?? raw.status ?? "WAITING_FOR_OWNER";
  const title = String(source.title ?? raw.title ?? "");
  const id = String(source.id ?? raw.id ?? "");

  const permissionProfile =
    source.permissionProfile ??
    (raw as { permission_profile?: string }).permission_profile ??
    "ASK_FOR_APPROVAL";

  const evidence: Array<Record<string, unknown>> = _array(
    source.evidence ?? (raw.evidence as Array<Record<string, unknown>> | undefined),
  );
  const activity = source.activity ?? raw.events;
  const changes: Array<Record<string, unknown>> = _array(
    source.changes ??
      (raw.changed_files as Array<Record<string, unknown>> | undefined),
  );

  return {
    id,
    title,
    issueNumber: _issueNumber(
      _governanceValue(source, raw, "issueNumber", "issue_number"),
    ),
    state,
    riskTier: _riskTier(
      _governanceValue(source, raw, "riskTier", "risk_tier"),
    ),
    updatedAt: String(source.updatedAt ?? raw.updated_at ?? ""),
    blocker: legacyPause ? "quota_paused" : (source.blocker as string | undefined) ?? "",
    nextAction,
    permissionProfile: permissionProfile as
      | "ASK_FOR_APPROVAL"
      | "CONTROLLER_REVIEW"
      | "OWNER_CONTROL"
      | "CUSTOM",
    modelProfileId:
      (source.modelProfileId as string | undefined) ??
      (raw.model_profile_ref as string | undefined) ??
      undefined,
    bindingRef:
      (source.bindingRef as string | undefined) ??
      (raw.binding_ref as string | undefined) ??
      undefined,
    branch: String(source.branch ?? raw.branch ?? id),
    activity: normalizeTaskActivity(activity),
    changes: changes.map((c: Record<string, unknown>) => ({
      path: String(c.path ?? ""),
      status: (c.status as string) ?? "modified",
      additions: Number(c.additions ?? 0),
      deletions: Number(c.deletions ?? 0),
      diff: String(c.diff ?? ""),
    })),
    evidence: evidence.map((ev: Record<string, unknown>) => ({
      id: String(ev.id ?? ""),
      category: String(ev.category ?? "Info"),
      label: String(ev.label ?? ""),
      value: String(ev.value ?? ""),
      status: (ev.status as string) ?? "info",
      detail: String(ev.detail ?? ""),
      rawJson: String((ev as { raw_json_digest?: string }).raw_json_digest ?? ""),
    })),
    authorityStatus: _authorityStatus(
      _governanceValue(source, raw, "authorityStatus", "authority_status"),
    ),
    testStatus: functionalTestStatus(_deriveTestStatus(raw) as TestStatus, functionalValidation, validationCommandId),
    workflowStatus: _workflowStatus(
      _governanceValue(source, raw, "workflowStatus", "workflow_status"),
    ),
    executor:
      (source.executor as string | undefined) ??
      (raw.executor_kind as string | undefined) ??
      "",
    repository: String(raw.repository ?? ""),
    goal_id: raw.goal_id,
    savedCommit: raw.status === "READY_FOR_REVIEW" && state === "READY_FOR_HUMAN" && !raw.publication
      && functionalValidation?.status !== "FAILED" && typeof source.savedCommit === "string"
      && /^[a-f0-9]{40}$/.test(source.savedCommit) && !/^0+$/.test(source.savedCommit)
      ? source.savedCommit : undefined,
    window_id: raw.window_id,
    has_local_draft: raw.has_local_draft === true,
    desktop_stop: raw.desktop_stop,
    // The host's own status; local delivery eligibility is decided on it, not on the display state.
    backendStatus: typeof raw.status === "string" ? raw.status : "",
    executionId: String(source.executionId ?? source.execution_id ?? raw.execution_id ?? ""),
    failureClassification:
      (raw as { failure_classification?: string }).failure_classification ??
      "",
    validationCommandId,
    validationExitCode: (source.validationExitCode ?? source.validation_exit_code ?? raw.validation_exit_code) as number | undefined,
    functionalValidation,
    publication: raw.publication ?? null,
  } as Record<string, unknown>;
}

// A temporary transport failure and a credential refusal have different cache semantics.
export class TaskListReadError extends Error {
  constructor(readonly status: number, message: string, options?: ErrorOptions) {
    super(message, options);
    this.name = "TaskListReadError";
  }
}

export async function fetchTasks(): Promise<Record<string, unknown>[]> {
  if (_isMock()) {
    const { FIXTURE_TASKS } = await import("@/fixtures/tasks");
    return ((FIXTURE_TASKS as unknown as Array<Record<string, unknown>>) ?? []).map(
      _normalizeTask,
    );
  }
  let response: Response;
  try {
    response = await fetch(`${API_BASE}/api/tasks`, {
      headers: { Accept: "application/json" },
    });
  } catch (error) {
    // Restrict this to fetch; JSON or normalization errors are not network failures.
    if (!(error instanceof TypeError)) throw error;
    throw new TaskListReadError(0, error.message, { cause: error });
  }
  if (!response.ok) {
    throw new TaskListReadError(response.status, isCredentialError(response.status) ? CLIENT_CREDENTIAL_MISSING : `读取任务列表失败（HTTP ${response.status}）。`);
  }
  const payload = (await _json<BackendTaskListResponse>(response)) as Record<
    string,
    unknown
  >;
  if (!Array.isArray(payload.tasks)) throw new Error("任务列表格式无效。");
  return _array<Record<string, unknown>>(payload.tasks).map(_normalizeTask);
}

interface FilePreview {
  task_id: string;
  path: string;
  source: "workspace" | "saved" | "draft" | "";
  version?: string;
  diff: string;
  reason: string;
  masked?: boolean;
  truncated?: boolean;
}

export async function fetchFilePreview(taskId: string, index: number, path: string, signal: AbortSignal): Promise<FilePreview> {
  if (_isMock()) return { task_id: taskId, path, diff: "", source: "", reason: "unavailable" };
  const response = await fetch(`${API_BASE}/api/tasks/${encodeURIComponent(taskId)}/changes/${index}`, {
    headers: { Accept: "application/json" }, cache: "no-store", signal,
  });
  if (!response.ok) throw new Error("读取改动失败");
  const data = await _json<FilePreview>(response);
  if (data.task_id !== taskId || data.path !== path || typeof data.diff !== "string") {
    throw new Error("改动列表已更新");
  }
  return data;
}

export async function fetchTask(taskId: string) {
  if (!taskId) throw new Error("taskId is required");
  if (_isMock()) {
    const { findFixtureTask } = await import("@/fixtures/tasks");
    const found = findFixtureTask(taskId);
    if (!found) throw new Error(`未找到该任务（${taskId}）。它可能已被移除。`);
    return _normalizeTask(found as unknown as Record<string, unknown>);
  }
  const response = await fetch(`${API_BASE}/api/tasks/${taskId}`, {
    method: "GET",
    headers: { Accept: "application/json" },
  });
  if (!response.ok) {
    throw new Error(
      response.status === 404
        ? `未找到该任务（${taskId}）。它可能已被移除。`
        : isCredentialError(response.status)
          ? CLIENT_CREDENTIAL_MISSING
          : `读取任务失败（HTTP ${response.status}）。`,
    );
  }
  const payload = (await _json<BackendTaskDetailResponse>(response)) as Record<
    string,
    unknown
  >;
  const nested = payload.frontend_task as Record<string, unknown> | undefined;
  if (payload.id !== taskId || (nested?.id !== undefined && nested.id !== taskId)) {
    throw new Error("返回的任务标识缺失或与请求不符。");
  }
  const capture = draftCapture(payload, nested);
  const rows = payload.changed_files;
  // The preview endpoint addresses stored indices. Discard inline historical
  // diffs and let fetchFilePreview check the response task and path on click.
  if (capture === "unknown" && Array.isArray(rows) && rows.length && rows.every(row => typeof row?.path === "string")) {
    const displayed = Array.isArray(nested?.changes) ? nested.changes : [];
    const changes = rows.map((row, index) => ({
      path: historicalPath(row.path, displayed[index]?.path),
      status: row.status === "new" ? "added" : row.status,
      additions: row.additions, deletions: row.deletions,
    }));
    return { ..._normalizeTask({ ...payload, frontend_task: { ...(nested ?? payload), changes } }), draftCapture: capture };
  }
  return { ..._normalizeTask(payload), draftCapture: capture };
}

export async function fetchTaskEvents(
  taskId: string,
): Promise<Array<Record<string, unknown>>> {
  if (!taskId) return [];
  if (_isMock()) return [];
  const response = await fetch(
    `${API_BASE}/api/tasks/${taskId}/events`,
    {
      headers: { Accept: "application/json" },
    },
  );
  if (!response.ok) {
    throw new Error(`读取任务事件失败（HTTP ${response.status}）。`);
  }
  const payload = (await _json<BackendTaskEventsResponse>(response)) as Record<
    string,
    unknown
  >;
  return _array(payload.events);
}

export async function executeTask(taskId: string): Promise<Record<string, unknown>> {
  if (!taskId) throw new Error("taskId is required");
  if (_isMock()) {
    return {
      id: taskId,
      title: "mock task",
      issueNumber: null,
      state: "READY_FOR_HUMAN",
      riskTier: "UNKNOWN",
      updatedAt: new Date().toISOString(),
      nextAction: "mock fixture execution",
      permissionProfile: "ASK_FOR_APPROVAL",
      branch: taskId,
      activity: [
        { id: "e-1", type: "DISCOVERED", timestamp: "", title: "Task queued", description: "", expanded: false },
        { id: "e-2", type: "WORKSPACE_READY", timestamp: "", title: "Workspace ready", description: "", expanded: false },
        { id: "e-3", type: "EXECUTOR_RUNNING", timestamp: "", title: "Executor running", description: "", expanded: false },
        { id: "e-4", type: "VALIDATED", timestamp: "", title: "Validation passed", description: "", expanded: false },
      ],
      changes: [
        { path: "fixture.txt", status: "modified", additions: 1, deletions: 0, diff: "" },
      ],
      evidence: [
        { id: "ev-1", category: "Validation", label: "git_diff_check", value: "0", status: "pass", detail: "", rawJson: "" },
        { id: "ev-2", category: "Executor", label: "executor_kind", value: "deterministic_fixture", status: "pass", detail: "", rawJson: "" },
      ],
      authorityStatus: "MISSING",
      testStatus: "PASS",
      workflowStatus: "UNKNOWN",
      executor: "fixture/provider-free",
    };
  }
  const response = await fetch(`${API_BASE}/api/tasks/${taskId}/execute`, {
    method: "POST",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({}),
  });
  if (!response.ok) {
    const payload = await _json<Record<string, unknown>>(response).catch(
      () => ({}),
    );
    throw new Error(
      `启动任务失败（HTTP ${response.status}）${(payload as {
        error?: string;
      }).error ? `：${(payload as { error?: string }).error}` : "。"}`,
    );
  }
  const payload = (await _json<BackendTaskCreateResponse>(response)) as Record<
    string,
    unknown
  >;
  return _normalizeTask(payload);
}

export async function createTask(
  input: Record<string, unknown>,
): Promise<Record<string, unknown>> {
  if (_isMock()) {
    const timestamp = Date.now();
    const title = String((input as { title?: string }).title ?? "mock task");
    return {
      id: `mock-${timestamp}`,
      title,
      issueNumber: null,
      state: "WAITING_FOR_OWNER",
      riskTier: "UNKNOWN",
      updatedAt: new Date().toISOString(),
      nextAction: "mock backend task plane",
      permissionProfile: "ASK_FOR_APPROVAL",
      branch: "",
      activity: [],
      changes: [],
      evidence: [],
      authorityStatus: "MISSING",
      testStatus: "PENDING",
      workflowStatus: "UNKNOWN",
      executor: "fixture/provider-free",
    };
  }
  const inputExecutor = (input as { executor_kind?: ExecutorKind }).executor_kind;
  const allowedExecutors: Record<string, true> = {
    deterministic_fixture: true,
    opencode: true,
    codex: true,
    claude_code: true,
  };
  const executorKind: ExecutorKind =
    inputExecutor && allowedExecutors[inputExecutor]
      ? inputExecutor
      : "deterministic_fixture";

  const body: Record<string, unknown> = {
    title: (input as { title?: string }).title ?? "untitled",
    executor_kind: executorKind,
    model_profile_ref: (input as { model_profile_ref?: string }).model_profile_ref ?? "",
    binding_ref: (input as { binding_ref?: string }).binding_ref ?? "",
    permission_profile: (input as { permission_profile?: string }).permission_profile ?? "ASK_FOR_APPROVAL",
    policy_ref: (input as { policy_ref?: string }).policy_ref ?? "",
    workspace: (input as { workspace?: string }).workspace ?? "",
    branch: (input as { branch?: string }).branch ?? "",
  };
  const repoValue = (input as { repository?: string }).repository;
  if (repoValue) {
    body.repository = repoValue;
  }
  if ((input as { idempotency_key?: string }).idempotency_key) {
    body.idempotency_key = (input as { idempotency_key?: string }).idempotency_key;
  }
  const response = await fetch(`${API_BASE}/api/tasks`, {
    method: "POST",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
    },
    body: JSON.stringify(body),
  });
  if (!response.ok) {
    const payload = await _json<Record<string, unknown>>(response).catch(
      () => ({}),
    );
    throw new Error(
      `创建任务失败（HTTP ${response.status}）${(payload as {
        error?: string;
      }).error ? `：${(payload as { error?: string }).error}` : "。"}`,
    );
  }
  const payload = (await _json<BackendTaskCreateResponse>(response)) as Record<
    string,
    unknown
  >;
  return _normalizeTask(payload);
}

export async function publishTask(
  taskId: string,
  input: PublishTaskInput,
): Promise<BackendPublicationResponse> {
  if (!taskId) throw new Error("taskId is required");
  if (!input.windowId) throw new Error("windowId is required");
  const allowedPaths = input.allowedPaths.filter((path) => path.trim().length > 0);
  if (allowedPaths.length === 0) throw new Error("allowedPaths is required");

  if (_isMock()) {
    return {
      task_id: taskId,
      status: "COMPLETE",
      branch: `agent/task-${taskId}`,
      commit_sha: "mock-publication-head",
      pr_number: 1,
      pr_url: "https://github.com/dddd2024/Nerelan/pull/1",
      base_branch: "main",
      failure_classification: "",
    };
  }

  const response = await fetch(`${API_BASE}/api/tasks/${taskId}/publish`, {
    method: "POST",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      window_id: input.windowId,
      base_branch: "main",
      allowed_paths: allowedPaths,
      title: input.title,
      body: "",
    }),
  });
  if (!response.ok) {
    const payload = await _json<Record<string, unknown>>(response).catch(
      () => ({}),
    );
    const code = String((payload as { error?: string }).error ?? "publish_failed");
    throw new Error(`发布任务失败（HTTP ${response.status}）：${code}`);
  }
  return _json<BackendPublicationResponse>(response);
}
