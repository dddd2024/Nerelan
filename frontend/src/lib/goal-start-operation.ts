import {
  PlatformClientError,
  activateOwnerWindow,
  createGoalDraftRecord,
  fetchGoal,
  fetchOwnerWindowCard,
  fetchPlatformStatus,
  ensureApprovedWindow,
  fetchApprovedPolicyIfConfigured,
  preflightOwnerWindow,
  approvedCheckerPlan,
  type ApprovedPolicyTemplate,
  startGoal as legacyStartGoal,
  type PlatformGoal,
  type PlatformWindow,
  type StartGoalInput as PlatformStartGoalInput,
} from "@/lib/platform-client";

export interface StartGoalInput extends PlatformStartGoalInput {
  operationId: string;
  continueFrom?: string;
  /** Requested draft configuration from a displayed host template; never authority. */
  checkerDraft?: { idempotencyKey: string; executorKind: "opencode"; orchestrationMode: "single"; bindingRef: "" };
}

type GoalStartStage = "CREATE" | "DRAFT" | "PLANNED" | "APPROVED";

interface GoalStartJournal {
  version: 1;
  operation_id: string;
  idempotency_key: string;
  input_fingerprint: string;
  goal_id: string;
  stage: GoalStartStage;
}

interface InFlightGoalStart {
  fingerprint: string;
  promise: Promise<PlatformGoal>;
}

const API_BASE = import.meta.env.VITE_TASK_API_BASE ?? "http://127.0.0.1:8766";
const JOURNAL_PREFIX = "nerelan.goal-start.operation.v1:";
const JOURNAL_FIELDS = new Set([
  "version",
  "operation_id",
  "idempotency_key",
  "input_fingerprint",
  "goal_id",
  "stage",
]);
const VALID_STAGES = new Set<GoalStartStage>([
  "CREATE",
  "DRAFT",
  "PLANNED",
  "APPROVED",
]);
const OPERATION_ID_PATTERN = /^[A-Za-z0-9._:-]{8,160}$/;
const GOAL_ID_PATTERN = /^[A-Za-z0-9._:-]{1,256}$/;
const inFlightGoalStarts = new Map<string, InFlightGoalStart>();

function isMock() {
  if (import.meta.env.MODE === "mock") return true;
  return import.meta.env.MODE === "test" && !import.meta.env.VITE_TASK_CLIENT_USE_HTTP;
}

function legacyInput(input: StartGoalInput): PlatformStartGoalInput {
  return {
    objective: input.objective,
    repository: input.repository,
    executorKind: input.executorKind,
    bindingRef: input.bindingRef,
    autonomyHours: input.autonomyHours,
    ...(input.teamMode ? { teamMode: true } : {}),
  };
}

function journalKey(operationId: string) {
  return `${JOURNAL_PREFIX}${operationId}`;
}

function fingerprintInput(input: StartGoalInput): string {
  const fields: unknown[] = [
    input.objective,
    input.repository,
    input.executorKind,
    input.bindingRef,
    input.autonomyHours,
    // Only team starts add a field, so starts journaled before team mode keep their fingerprint.
    ...(input.teamMode ? ["agent_team"] : []),
  ];
  if (input.continueFrom) fields.push(["continue_from", input.continueFrom]);
  if (input.checkerDraft) {
    const descriptor = input.checkerDraft;
    if (Object.keys(descriptor).sort().join(",") !== "bindingRef,executorKind,idempotencyKey,orchestrationMode"
      || !/^[A-Za-z0-9._:-]{8,160}$/.test(descriptor.idempotencyKey)
      || descriptor.executorKind !== "opencode" || descriptor.orchestrationMode !== "single" || descriptor.bindingRef !== "") {
      throw new GoalStartOperationError("goal_start_operation_input_mismatch");
    }
    fields.push([descriptor.idempotencyKey, descriptor.executorKind, descriptor.orchestrationMode, descriptor.bindingRef]);
  }
  const canonical = JSON.stringify(fields);
  let hash = 0x811c9dc5;
  for (let index = 0; index < canonical.length; index += 1) {
    hash ^= canonical.charCodeAt(index);
    hash = Math.imul(hash, 0x01000193);
  }
  return (hash >>> 0).toString(16).padStart(8, "0");
}

export class GoalStartOperationError extends Error {
  readonly code: string;
  readonly goalId: string;

  constructor(code: string, goalId = "") {
    const message =
      code === "active_window_repository_conflict"
        ? "当前自治窗口属于其他仓库，请先完成或结束该窗口后再继续此目标。"
        : code === "goal_start_blocked"
          ? "该目标已进入阻塞状态；请处理现有目标，不要创建替代目标。"
          : code === "goal_start_invalidated"
            ? "该目标已失效；请先审查现有目标状态，再决定后续操作。"
            : code === "goal_start_operation_input_mismatch"
              ? "恢复中的目标与当前草稿不匹配；请保留当前草稿并重新提交。"
              : code === "goal_start_journal_invalid"
                ? "目标启动恢复信息无效；已停止自动恢复以避免创建重复目标。"
                : code === "goal_start_storage_unavailable"
                  ? "浏览器无法保存目标启动恢复信息；已停止启动以避免重复目标。"
                  : "目标启动状态无法安全恢复，请审查现有目标后重试。";
    super(message);
    this.name = "GoalStartOperationError";
    this.code = code;
    this.goalId = goalId;
  }
}

function storage(): Storage {
  if (typeof window === "undefined") {
    throw new GoalStartOperationError("goal_start_storage_unavailable");
  }
  try {
    return window.localStorage;
  } catch {
    throw new GoalStartOperationError("goal_start_storage_unavailable");
  }
}

function isValidJournal(value: unknown, operationId: string): value is GoalStartJournal {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const record = value as Record<string, unknown>;
  if (Object.keys(record).some((key) => !JOURNAL_FIELDS.has(key))) return false;
  return (
    record.version === 1 &&
    record.operation_id === operationId &&
    typeof record.idempotency_key === "string" &&
    record.idempotency_key === `ui-goal-${operationId}` &&
    typeof record.input_fingerprint === "string" &&
    /^[0-9a-f]{8}$/.test(record.input_fingerprint) &&
    typeof record.goal_id === "string" &&
    (record.goal_id === "" || GOAL_ID_PATTERN.test(record.goal_id)) &&
    typeof record.stage === "string" &&
    VALID_STAGES.has(record.stage as GoalStartStage)
  );
}

function readJournal(operationId: string): GoalStartJournal | null {
  let raw: string | null;
  try {
    raw = storage().getItem(journalKey(operationId));
  } catch (error) {
    if (error instanceof GoalStartOperationError) throw error;
    throw new GoalStartOperationError("goal_start_storage_unavailable");
  }
  if (raw === null) return null;
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    throw new GoalStartOperationError("goal_start_journal_invalid");
  }
  if (!isValidJournal(parsed, operationId)) {
    throw new GoalStartOperationError("goal_start_journal_invalid");
  }
  return parsed;
}

function writeJournal(journal: GoalStartJournal): void {
  try {
    storage().setItem(journalKey(journal.operation_id), JSON.stringify(journal));
  } catch (error) {
    if (error instanceof GoalStartOperationError) throw error;
    throw new GoalStartOperationError("goal_start_storage_unavailable");
  }
}

function clearJournal(operationId: string): void {
  try {
    storage().removeItem(journalKey(operationId));
  } catch {
    // The server Goal is already authoritative; a stale journal can only
    // reconcile to that same Goal on the next attempt.
  }
}

function ensureJournal(input: StartGoalInput, fingerprint: string): GoalStartJournal {
  if (!OPERATION_ID_PATTERN.test(input.operationId)) {
    throw new GoalStartOperationError("goal_start_journal_invalid");
  }
  const existing = readJournal(input.operationId);
  if (existing) {
    if (existing.input_fingerprint !== fingerprint) {
      throw new GoalStartOperationError(
        "goal_start_operation_input_mismatch",
        existing.goal_id,
      );
    }
    return existing;
  }
  const created: GoalStartJournal = {
    version: 1,
    operation_id: input.operationId,
    idempotency_key: `ui-goal-${input.operationId}`,
    input_fingerprint: fingerprint,
    goal_id: "",
    stage: "CREATE",
  };
  writeJournal(created);
  return created;
}

function stageForGoal(goal: PlatformGoal): GoalStartStage {
  if (goal.status === "DRAFT") return "DRAFT";
  if (goal.status === "PLANNED") return "PLANNED";
  if (goal.status === "APPROVED") return "APPROVED";
  return "APPROVED";
}

function updateJournalGoal(
  journal: GoalStartJournal,
  goal: PlatformGoal,
): GoalStartJournal {
  const updated: GoalStartJournal = {
    ...journal,
    goal_id: goal.id,
    stage: stageForGoal(goal),
  };
  writeJournal(updated);
  return updated;
}

/** A lost receipt cannot tell the composer whether the server saved the draft. */
export class GoalDraftReceiptError extends Error {
  constructor(cause: unknown) {
    super("未收到创建确认，目标可能已经保存。输入已保留；如果未更改原提交内容，可再次点击提交按钮重试。", { cause });
    this.name = "GoalDraftReceiptError";
  }
}

async function request<T>(path: string, init?: RequestInit, ordinaryDraftReceipt = false): Promise<T> {
  let response: Response | undefined;
  let text: string;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      ...init,
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
        ...init?.headers,
      },
    });
    text = await response.text();
  } catch (error) {
    // Only the ordinary draft POST can report this particular recovery hint.
    // A received HTTP error, parse failure, journal failure or direct launch is different.
    if (ordinaryDraftReceipt && (!response || response.ok)) {
      throw new GoalDraftReceiptError(error);
    }
    throw error;
  }
  const payload = text
    ? (JSON.parse(text) as T & { error?: string })
    : ({} as T & { error?: string });
  if (!response.ok) {
    const code =
      typeof payload.error === "string" ? payload.error : "platform_request_failed";
    throw new PlatformClientError(response.status, code);
  }
  return payload;
}

async function ensureWindow(input: StartGoalInput, goalId: string): Promise<PlatformWindow> {
  try { return await ensureApprovedWindow(input.repository, { autonomyHours: input.autonomyHours, operationId: input.operationId }); } catch (error) {
    if (error instanceof PlatformClientError && error.code === "active_window_repository_conflict") throw new GoalStartOperationError("active_window_repository_conflict", goalId);
    throw error;
  }
}

export interface GoalStartTimings {
  preflight_ms: number;
  create_goal_ms: number;
  plan_ms: number;
  approve_ms: number;
  window_ms: number;
  launch_ms: number;
  reconcile_ms: number;
  total_ms: number;
}

let lastTimings: GoalStartTimings | null = null;

export function lastGoalStartTimings(): GoalStartTimings | null {
  return lastTimings;
}

function nowMs(): number {
  return typeof performance !== "undefined" && typeof performance.now === "function"
    ? performance.now()
    : Date.now();
}

async function runGoalStart(
  input: StartGoalInput,
  fingerprint: string,
  draftOnly = false,
): Promise<PlatformGoal> {
  const startedAt = nowMs();
  const timings: GoalStartTimings = {
    preflight_ms: 0,
    create_goal_ms: 0,
    plan_ms: 0,
    approve_ms: 0,
    window_ms: 0,
    launch_ms: 0,
    reconcile_ms: 0,
    total_ms: 0,
  };
  let journal = ensureJournal(input, fingerprint);
  let goal: PlatformGoal | undefined;
  let template: ApprovedPolicyTemplate | null = null;
  if (journal.goal_id) {
    goal = await fetchGoal(journal.goal_id);
    if (goal.id !== journal.goal_id || goal.repository !== input.repository || goal.objective !== input.objective) {
      throw new GoalStartOperationError("goal_start_unexpected_state", journal.goal_id);
    }
    if (draftOnly) return goal;
    // Reconcile an already committed launch through an authenticated read.
    // RUNNING means launched, not that execution has completed.
    if (goal.status === "RUNNING" || goal.status === "COMPLETED") {
      clearJournal(input.operationId);
      return goal;
    }
    if (goal.status === "BLOCKED") throw new GoalStartOperationError("goal_start_blocked", goal.id);
    if (goal.status === "INVALIDATED") throw new GoalStartOperationError("goal_start_invalidated", goal.id);
  }
  if (!draftOnly) {
    const t0 = nowMs();
    template = await fetchApprovedPolicyIfConfigured();
    timings.preflight_ms = Math.round(nowMs() - t0);
  }
  const checkerPlan = approvedCheckerPlan(template);
  const checkerDraft = draftOnly ? input.checkerDraft : undefined;
  if (template && template.policy.repository !== input.repository) throw new GoalStartOperationError("active_window_repository_conflict", journal.goal_id);

  let platform: Awaited<ReturnType<typeof fetchPlatformStatus>> | null = null;
  if (!goal && !draftOnly) {
    const tStatus = nowMs();
    platform = await fetchPlatformStatus();
    timings.preflight_ms += Math.round(nowMs() - tStatus);
  }

  if (!goal) {
    if (!draftOnly && platform) {
      const active = platform.autonomy.active_window;
      if (active && !active.repositories.includes(input.repository)) {
        throw new GoalStartOperationError("active_window_repository_conflict");
      }
    }
    const tCreate = nowMs();
    goal = await request<PlatformGoal>("/api/goals", {
      method: "POST",
      body: JSON.stringify({
        objective: input.objective,
        repository: input.repository,
        ...(input.continueFrom ? { continue_from: input.continueFrom } : {}),
        idempotency_key: checkerDraft?.idempotencyKey ?? (checkerPlan ? template!.goal_idempotency_key : journal.idempotency_key),
        executor_kind: checkerDraft?.executorKind ?? (checkerPlan || input.teamMode ? "opencode" : input.executorKind),
        orchestration_mode:
          checkerDraft?.orchestrationMode ?? (checkerPlan ? "single" : input.teamMode ? "agent_team" : "single"),
        binding_ref: checkerDraft?.bindingRef ?? (checkerPlan || input.teamMode ? ""
          : input.executorKind !== "deterministic_fixture" ? input.bindingRef : ""),
      }),
    }, draftOnly && !checkerDraft && !input.continueFrom);
    timings.create_goal_ms = Math.round(nowMs() - tCreate);
    journal = updateJournalGoal(journal, goal);
  }

  if (draftOnly) {
    timings.total_ms = Math.round(nowMs() - startedAt);
    lastTimings = timings;
    return goal;
  }

  for (let step = 0; step < 8; step += 1) {
    if (goal.status === "RUNNING" || goal.status === "COMPLETED") {
      clearJournal(input.operationId);
      timings.total_ms = Math.round(nowMs() - startedAt);
      lastTimings = timings;
      return goal;
    }
    if (goal.status === "BLOCKED") {
      throw new GoalStartOperationError("goal_start_blocked", goal.id);
    }
    if (goal.status === "INVALIDATED") {
      throw new GoalStartOperationError("goal_start_invalidated", goal.id);
    }
    if (goal.status === "DRAFT") {
      const tPlan = nowMs();
      goal = await request<PlatformGoal>(
        `/api/goals/${encodeURIComponent(goal.id)}/plan`,
        {
          method: "POST",
          body: JSON.stringify({ ...checkerPlan, expected_revision: goal.revision }),
        },
      );
      timings.plan_ms += Math.round(nowMs() - tPlan);
      journal = updateJournalGoal(journal, goal);
      continue;
    }
    if (goal.status === "PLANNED") {
      if (!template) {
        // Reuse the verified StartCard "once" activation flow (card -> preflight -> activate
        // with card_digest) instead of legacy /api/windows/activate without a digest.
        const tWin = nowMs();
        let card = await fetchOwnerWindowCard([goal.id]);
        if (card.confirmation === "terminal") {
          throw new PlatformClientError(409, "owner_selection_confirmation_unavailable");
        }
        if (card.preset !== "once") {
          if (!Object.hasOwn(card.presets ?? {}, "once")) {
            throw new PlatformClientError(409, "owner_window_preset_invalid");
          }
          card = await fetchOwnerWindowCard([goal.id], "once");
        }
        if (card.confirmation === "terminal") {
          throw new PlatformClientError(409, "owner_selection_confirmation_unavailable");
        }
        if (card.preset !== "once" || card.request.once !== true) {
          throw new PlatformClientError(409, "owner_window_preset_invalid");
        }
        const report = await preflightOwnerWindow(card.request);
        if (!report.ok || !report.card_digest) {
          throw new GoalStartOperationError("goal_start_blocked", goal.id);
        }
        timings.window_ms += Math.round(nowMs() - tWin);
        const tLaunch = nowMs();
        await activateOwnerWindow(card.request, report.card_digest);
        timings.launch_ms += Math.round(nowMs() - tLaunch);
        const tRec = nowMs();
        goal = await fetchGoal(goal.id);
        timings.reconcile_ms += Math.round(nowMs() - tRec);
        if (goal.status === "RUNNING" || goal.status === "COMPLETED") {
          clearJournal(input.operationId);
          timings.total_ms = Math.round(nowMs() - startedAt);
          lastTimings = timings;
          return goal;
        }
        continue;
      }
      const tApprove = nowMs();
      goal = await request<PlatformGoal>(
        `/api/goals/${encodeURIComponent(goal.id)}/approve`,
        {
          method: "POST",
          body: JSON.stringify({ expected_revision: goal.revision }),
        },
      );
      timings.approve_ms += Math.round(nowMs() - tApprove);
      journal = updateJournalGoal(journal, goal);
      continue;
    }
    if (goal.status === "APPROVED") {
      const tWin = nowMs();
      const window = await ensureWindow(input, goal.id);
      timings.window_ms += Math.round(nowMs() - tWin);
      const tLaunch = nowMs();
      const launched: PlatformGoal = await request<PlatformGoal>(
        `/api/goals/${encodeURIComponent(goal.id)}/launch`,
        {
          method: "POST",
          body: JSON.stringify({
            expected_revision: goal.revision,
            window_id: window.id,
          }),
        },
      );
      timings.launch_ms += Math.round(nowMs() - tLaunch);
      if (launched && (launched.status === "RUNNING" || launched.status === "COMPLETED")) {
        goal = launched;
      } else {
        const tRec = nowMs();
        goal = await fetchGoal(goal.id);
        timings.reconcile_ms += Math.round(nowMs() - tRec);
      }
      continue;
    }
  }

  throw new GoalStartOperationError("goal_start_unexpected_state", goal.id);
}

export function startGoal(input: StartGoalInput): Promise<PlatformGoal> {
  return startOperation(input, false);
}

export function createGoalDraft(input: StartGoalInput): Promise<PlatformGoal> {
  return startOperation(input, true);
}

function startOperation(input: StartGoalInput, draftOnly: boolean): Promise<PlatformGoal> {
  if (isMock()) {
    return draftOnly
      ? createGoalDraftRecord(legacyInput(input), input.operationId)
      : legacyStartGoal(legacyInput(input));
  }

  const fingerprint = fingerprintInput(input);
  const flightKey = draftOnly ? `draft:${input.operationId}` : input.operationId;
  const existing = inFlightGoalStarts.get(flightKey);
  if (existing) {
    if (existing.fingerprint !== fingerprint) {
      return Promise.reject(
        new GoalStartOperationError("goal_start_operation_input_mismatch"),
      );
    }
    return existing.promise;
  }

  const promise = runGoalStart(input, fingerprint, draftOnly);
  inFlightGoalStarts.set(flightKey, { fingerprint, promise });
  const cleanup = () => {
    const current = inFlightGoalStarts.get(flightKey);
    if (current?.promise === promise) {
      inFlightGoalStarts.delete(flightKey);
    }
  };
  void promise.then(cleanup, cleanup);
  return promise;
}
