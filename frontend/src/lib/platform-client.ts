import type { FunctionalCheckInput, FunctionalValidation, PolicyContract } from "@/types";
import { httpErrorMessage } from "@/lib/http-errors";
import { policySchema } from "@/schemas/policy";
import { serializePolicy } from "@/lib/policy-serializer";

export interface ApprovedPolicyTemplate {
  available: true;
  policy_id: string;
  policy_revision: number;
  policy: PolicyContract;
  policy_digest: string;
  window_id: string;
  confirmation_provenance: { confirmation_mode: string; personally_human: boolean; controller_identity: string };
  supported_operations: string[];
  validation_command_id: string;
  instance: { id: string; kind: string };
  goal_idempotency_key: string;
  plan_task_id: string;
  task_budget: { max_tasks: number; max_retries: number; max_concurrent_tasks: number; model_call_limit: number; provider_call_limit: number; github_write_limit: number };
}

export async function fetchApprovedPolicy(): Promise<ApprovedPolicyTemplate> {
  const template = await request<ApprovedPolicyTemplate | { available: false; reason: string }>("/api/windows/policy");
  if (!template.available) throw new PlatformClientError(409, template.reason || "delegated_policy_authority_unavailable");
  policySchema.parse(template.policy);
  if (!template.policy_id || !Number.isInteger(template.policy_revision) || template.policy_revision < 1 || !/^[a-f0-9]{64}$/.test(template.policy_digest)
    || template.confirmation_provenance?.confirmation_mode !== "DELEGATED_CONTROLLER" || template.confirmation_provenance.personally_human !== false) {
    throw new PlatformClientError(409, "delegated_policy_template_invalid");
  }
  return template;
}

const POLICY_UNAVAILABLE_CODES = new Set(["delegated_policy_authority_unavailable", "trusted_policy_unavailable"]);

/** The delegated template when the host pins one; null for the default owner launch. */
export async function fetchApprovedPolicyIfConfigured(): Promise<ApprovedPolicyTemplate | null> {
  try {
    return await fetchApprovedPolicy();
  } catch (error) {
    if (error instanceof PlatformClientError && error.status === 409 && POLICY_UNAVAILABLE_CODES.has(error.code)) return null;
    throw error;
  }
}

export interface OwnerWindowRequest {
  autonomyHours: number;
  operationId: string;
}

/** Owner-confirmed window for the default launch, as on main before delegated pins existed. */
async function ensureOwnerWindow(repository: string, owner: OwnerWindowRequest): Promise<PlatformWindow> {
  const current = (await fetchPlatformStatus()).autonomy.active_window;
  if (current) {
    if (!current.repositories.includes(repository)) throw new PlatformClientError(409, "active_window_repository_conflict");
    return current;
  }
  const starts = new Date();
  const expires = new Date(starts.getTime() + owner.autonomyHours * 60 * 60 * 1000);
  return request<PlatformWindow>("/api/windows/activate", { method: "POST", body: JSON.stringify({
    policy_id: `owner-ui-${owner.operationId}`, policy_revision: 1, owner_identity: "local-owner",
    starts_at: starts.toISOString(), expires_at: expires.toISOString(), repositories: [repository],
    capabilities: ["execute_task", "resume_task", "reconcile_task", "validate_task", "open_draft_pr"],
    max_concurrent_tasks: 2, max_tasks: 20, max_retries: 1, confirmation: "ACTIVATE",
  }) });
}

export async function ensureApprovedWindow(repository: string, owner?: OwnerWindowRequest): Promise<PlatformWindow> {
  const template = owner ? await fetchApprovedPolicyIfConfigured() : await fetchApprovedPolicy();
  if (!template) return ensureOwnerWindow(repository, owner!);
  if (template.policy.repository !== repository) throw new PlatformClientError(409, "active_window_repository_conflict");
  const startsAt = Date.parse(template.policy.autonomousWindow.startsAt);
  const expiresAt = Date.parse(template.policy.autonomousWindow.expiresAt);
  const matches = (window: PlatformWindow) => window.id === template.window_id
    && window.policy_id === template.policy_id && window.policy_revision === template.policy_revision
    && (window.canonical_policy_digest ?? window.policy_digest_sha256 ?? window.policy_digest) === template.policy_digest
    && window.repositories.length === 1 && window.repositories[0] === repository
    && window.status === "ACTIVE" && Number.isFinite(startsAt) && Number.isFinite(expiresAt)
    && startsAt <= Date.now() && Date.now() < expiresAt
    && Number.isFinite(Date.parse(window.expires_at)) && Date.parse(window.expires_at) === expiresAt;
  const current = (await fetchPlatformStatus()).autonomy.active_window;
  if (current) {
    if (!matches(current)) throw new PlatformClientError(409, current.repositories.includes(repository) ? "active_window_policy_conflict" : "active_window_repository_conflict");
    return current;
  }
  try {
    const window = await request<PlatformWindow>("/api/windows/activate", { method: "POST", body: JSON.stringify({
      policy_id: template.policy_id, policy_revision: template.policy_revision,
      policy: JSON.parse(serializePolicy(template.policy)),
    }) });
    if (!matches(window)) throw new PlatformClientError(409, "active_window_policy_conflict");
    return window;
  } catch (error) {
    if (error instanceof PlatformClientError && (error.status === 409 || error.code.includes("active_window"))) {
      const refreshed = (await fetchPlatformStatus()).autonomy.active_window;
      if (refreshed) {
        if (!matches(refreshed)) throw new PlatformClientError(409, refreshed.repositories.includes(repository) ? "active_window_policy_conflict" : "active_window_repository_conflict");
        return refreshed;
      }
    }
    throw error;
  }
}

export function approvedCheckerPlan(template: ApprovedPolicyTemplate | null) {
  if (!template || template.supported_operations.length !== 1 || template.supported_operations[0] !== "validate_task") return null;
  if (!template.goal_idempotency_key || !template.plan_task_id || template.validation_command_id !== "git_diff_check") throw new PlatformClientError(409, "delegated_policy_template_invalid");
  return {
    tasks: [{ id: template.plan_task_id, title: "检查批准路径的补丁格式", instruction: "仅运行固定 git_diff_check；这是补丁卫生检查，不是编码或功能验收", capability: "validate_task", validation_command_id: template.validation_command_id, dependencies: [] }],
    acceptance_criteria: ["固定 git_diff_check 成功；仅证明批准路径的补丁格式检查，不代表编码、功能验收或发布"],
  };
}

export type GoalStatus =
  | "DRAFT"
  | "PLANNED"
  | "APPROVED"
  | "RUNNING"
  | "COMPLETED"
  | "BLOCKED"
  | "INVALIDATED"
  | "SUPERSEDED";

export interface PlatformGoal {
  id: string;
  uses_default_plan_text?: boolean;
  assistant_recovery?: { task_id: string; issue: "login" | "model" | "access" | "unavailable" | "unfinished" | "interrupted" | "stopped";
    source_task_id?: string; file_count?: number; failed_executor?: DesktopAssistant; failed_binding?: string };
  local_source?: { source_task_id: string; base_sha: string; draft_tree: string };
  title: string;
  objective: string;
  repository: string;
  status: GoalStatus;
  revision: number;
  spec_markdown: string;
  plan_markdown: string;
  tasks: Array<{ id: string; title: string; instruction?: string; capability?: string; validation_command_id?: string; dependencies: string[]; validation_checks?: FunctionalCheckInput[]; artifact_input?: { plan_task_id: string } | null; agent_role?: string; allowed_paths?: string[] }>;
  acceptance_criteria: string[];
  artifact_digest: string;
  executor_kind: "opencode" | "codex" | "claude_code" | "deterministic_fixture";
  orchestration_mode: "single" | "sequential_team" | "agent_team";
  binding_ref: string;
  window_id: string;
  created_at: string;
  updated_at: string;
  completion_scope?: "EXECUTION_ONLY";
  remote_acceptance?: "NOT_OBSERVED";
  stop_reason?: "source_issue_closed";
  task_links?: PlatformGoalTaskLink[];
}

/** A receipt from the local save. Opening still verifies the Git version. */
export interface RecordedLocalSave {
  commit_sha: string;
  trials?: { passed: number; untested: number };
}

export interface PlatformGoalTaskLink {
  local_save?: RecordedLocalSave;
  desktop_stop?: "available" | "stopping";
  task_id: string;
  plan_task_id: string;
  status: string;
  title: string;
  executor_kind?: PlatformGoal["executor_kind"];
  /** Saved Binding that ran this task (multi-agent goals mix several). */
  binding_ref?: string;
  functional_validation?: FunctionalValidation;
  publication?: PlatformAgentRun["publication"];
  /** Why the host will not publish this finished task as a Draft PR ("" when it can). */
  publication_blocked?: string;
  /** Newest public event of this task (live progress while it runs). */
  activity?: PlatformTaskActivity | null;
  /** Why this task stopped, when it did. */
  failure?: PlatformTaskFailure | null;
  /** Earlier attempts of the same plan task, oldest first. */
  attempts?: PlatformTaskAttempt[];
}

/** A quota window that started over, as the account's own readings show it. */
export interface QuotaReset {
  account_ref: string;
  provider: string;
  window: string;
  /** early: before the stated reset time; scheduled: at it. */
  kind: "early" | "scheduled";
  used_before: number;
  used_after: number;
  observed_at: string;
  previous_resets_at: string;
  resets_at: string | null;
}

/** GET /api/goals/<id>/timeline: one goal as one conversation. */
export interface PlatformGoalTimeline {
  goal: Pick<PlatformGoal, "id" | "title" | "objective" | "status" | "repository"> & Record<string, unknown>;
  plan: Array<{ plan_task_id: string; title: string; role: string; instruction: string }>;
  steps: PlatformTimelineStep[];
  landing?: {
    phase: string;
    pr_number: number;
    parking_reason: string;
  } | null;
  awaiting_landing?: boolean;
  /** Quota resets of the accounts this goal runs on. */
  quota_resets?: QuotaReset[];
  /** Whether the Owner can retry a stopped step now (Owner decision 2026-11-12 A). */
  retry?: PlatformRetryOptions;
}

export interface PlatformRetryOptions {
  available: boolean;
  /** Why not, e.g. owner_retry_no_active_window. */
  reason: string;
  revision: number;
  /** Models the Owner confirmed for the window; empty when only the automatic choice is offered. */
  pool: Array<{ binding_ref: string; model_id: string; executor_id: string }>;
  /** Free retries left per plan step for failures that were not the model's (decision B). */
  automatic_retries_left: Record<string, number>;
  routing_retries_left: number;
}

export interface PlatformTimelineStep {
  local_save?: RecordedLocalSave;
  plan_task_id: string;
  title: string;
  status: string;
  functional_validation?: FunctionalValidation;
  publication?: PlatformAgentRun["publication"];
  publication_blocked?: string;
  attempts: PlatformTimelineAttempt[];
}

export interface PlatformTimelineAttempt {
  index: number;
  task_id: string;
  status: string;
  executor_kind?: string;
  binding_ref?: string;
  started_at?: string;
  updated_at?: string;
  retry_reason?: string;
  failure?: PlatformTaskFailure | null;
  events: PlatformRunActivityEvent[];
  events_total: number;
  events_truncated: boolean;
  changed_files: PlatformRunChangedFile[];
  validation?: { command_id: string; status: string; exit_code?: number | null } | null;
  /** Only on the current attempt. */
  live?: { state: string; last_activity_at?: string; stage?: string } | null;
  /** The agent's own sentences kept from its exit evidence (runs before live progress). */
  narration?: Array<{ timestamp: string; text: string }>;
  /** Tool calls recorded at exit; their details were not kept for older runs. */
  tool_actions?: number;
  /** The agent's final response. Table offsets refer to this exact public text. */
  summary?: string;
  summary_tables?: Array<{ start: number; end: number; rows: string[][] }>;
}

export interface PlatformTaskActivity {
  type: string;
  title: string;
  description: string;
  timestamp: string;
}

export interface PlatformTaskFailure {
  classification: string;
  detail: string;
  /** The host's own last explanation, e.g. "OpenCode stalled: ...". */
  message: string;
  /** Exact public event identity for that explanation, when available. */
  event_id?: string;
}

export interface PlatformTaskAttempt {
  task_id: string;
  status: string;
  executor_kind?: string;
  binding_ref?: string;
  updated_at?: string;
  retry_reason?: string;
  failure?: PlatformTaskFailure | null;
}

export interface PlatformWindow {
  continuous?: boolean;
  id: string;
  policy_id: string;
  policy_revision?: number;
  canonical_policy_digest?: string;
  policy_digest?: string;
  policy_digest_sha256?: string;
  status: string;
  expires_at: string;
  starts_at?: string;
  updated_at?: string;
  stop_reason?: string;
  repositories: string[];
  capabilities: string[];
  max_tasks: number;
  tasks_started: number;
  tasks_completed: number;
  max_token_units: number;
  max_cost_micro_units: number;
  per_task_token_reservation: number;
  per_task_cost_reservation: number;
  provider_quota_state: "NOT_CONFIGURED" | "OBSERVED" | "UNKNOWN";
  enforcement_class: UsageEnforcementClass;
  observed_token_units: number;
  observed_cost_micro_units: number;
  unknown_observation_count: number;
}

export type UsageEnforcementClass =
  | "HARD_ADMISSION_ENFORCED"
  | "POST_RUN_OBSERVED"
  | "USAGE_UNKNOWN";

export interface PlatformUsageRole {
  role: string;
  input_units: number;
  output_units: number;
  reasoning_units: number;
  cache_read_units: number;
  cache_write_units: number;
  cost_micro_units: number;
  observation_count: number;
  unknown_observation_count: number;
  provenance_ids: string[];
}

export interface PlatformUsageSummary {
  status: "OBSERVED" | "USAGE_UNKNOWN";
  cost_coverage?: "observed" | "partial" | "unknown";
  input_units: number;
  output_units: number;
  reasoning_units: number;
  cache_read_units: number;
  cache_write_units: number;
  cost_micro_units: number;
  total_token_units: number;
  observation_count: number;
  unknown_observation_count: number;
  provenance_ids: string[];
  per_role: PlatformUsageRole[];
}

type RunUsageMetric =
  | "input_units" | "output_units" | "reasoning_units"
  | "cache_read_units" | "cache_write_units"
  | "cost_micro_units" | "total_token_units";

export interface PlatformRunUsageSource {
  source: "native_summary" | "magpie_measured" | "other";
  usage: Omit<PlatformUsageSummary, "provenance_ids" | "per_role"> & {
    per_role: Array<Omit<PlatformUsageRole, "provenance_ids">>;
  };
}

type PlatformRunUnreconciledUsage = Omit<PlatformUsageSummary, RunUsageMetric> &
  Record<RunUsageMetric, null> & {
    status: "USAGE_UNKNOWN";
    cost_coverage: "unknown";
    unreconciled_sources: PlatformRunUsageSource[];
  };

export type PlatformRunUsage =
  | (PlatformUsageSummary & { unreconciled_sources?: never })
  | PlatformRunUnreconciledUsage;

export interface PlatformBudgetSummary {
  enforcement_class: UsageEnforcementClass;
  provider_quota_state: "NOT_CONFIGURED" | "OBSERVED" | "UNKNOWN";
  max_token_units: number | null;
  max_cost_micro_units: number | null;
  per_task_token_reservation: number | null;
  per_task_cost_reservation: number | null;
  reserved_token_units: number;
  reserved_cost_micro_units: number;
  observed_token_units: number;
  observed_cost_micro_units: number;
  remaining_token_units: number | null;
  remaining_cost_micro_units: number | null;
  unknown_observation_count: number;
  active_reservation_count: number;
  stop_reason: string;
}

export type DesktopAssistant = "codex" | "claude_code";
export type DesktopAssistantStatus = Partial<Record<DesktopAssistant, string>>;

export interface PlatformStatus {
  daily?: { running: string | null; latest: string | null };
  desktop_assistants?: DesktopAssistantStatus;
  magpie?: { status: string; reason: string; last_probe_at: string | null; model_count: number };
  service: string;
  instance?: { id: string; kind: string };
  autonomy: {
    autonomy_enabled: boolean;
    /** The newest active window; with several runs, see active_windows. */
    active_window: PlatformWindow | null;
    active_windows?: Array<PlatformWindow & { last_progress_at?: string | null; unfinished_tasks?: number }>;
    latest_window?: PlatformWindow | null;
    last_progress_at?: string | null;
    unfinished_tasks?: number;
    mode: string;
  };
  coordinator: {
    enabled: boolean;
    lifecycle?: string;
    recovering?: boolean;
    accepting_work?: boolean;
    stranded_goals?: { goal_id: string; title?: string; window_id?: string; window_status?: string }[];
    executions?: number;
    last_error: string;
    active_window_id: string;
    active_window_ids?: string[];
    /** Free space of the task workspaces' volume; `hold` means no new task is started. */
    disk?: DiskState | null;
  };
  task_count: number;
  goal_count: number;
  capability_count: number;
  live_model_calls: boolean;
}

export interface DiskState {
  free_gb: number | null;
  total_gb: number | null;
  low: boolean;
  floor_gb: number;
  resume_gb: number;
  hold: boolean;
  reason: string;
  held_since: string | null;
  waiting_task_count: number;
  waiting_task_ids: string[];
}

export type AccountHealth = "HEALTHY" | "DEGRADED" | "EXHAUSTED" | "ABNORMAL" | "STALE" | "UNKNOWN";

export interface PoolAccount {
  account_ref: string;
  provider: string | null;
  health: AccountHealth;
  headroom_pct: number | null;
  next_reset_at: number | null;
  anomaly_flags: string[];
  dispatchable: boolean;
  /** False when no route claims the provider, so its windows never reach admission. */
  admission_evidence: boolean;
  cooldown: { until: number; kind: string; tier: string; streak: number } | null;
  /** Weekly pacing for Claude and Codex: spend may not run ahead of the week. */
  weekly_pace?: { used: number; deviation: number; line: number; held_until: number | null; resets_at: number;
                  draining?: boolean } | null;
  /** Held Codex rate-limit resets, as Magpie reports them. */
  reset_cards?: { count: number; next_expires_at: string | null } | null;
  score: {
    attempts: number;
    successes: number;
    reliability: number;
    mean_cost_units: number | null;
    mean_wall_seconds: number | null;
  } | null;
}

export interface PoolAlert {
  code: string;
  severity: "critical" | "warning" | "info";
  subject: string;
  detail: string;
  since: number;
}

export interface PoolBudget {
  max_cost_micro_units: number | null;
  remaining_cost_micro_units: number | null;
  max_token_units: number | null;
  remaining_token_units: number | null;
}

export interface PoolPolicy {
  enabled?: boolean;
  revision?: number;
  effective?: { reliability_weight: number; cost_weight: number; latency_weight: number };
}

export interface CodexOfferLead {
  source_url: string;
  published_at: string;
  kind: "usage_multiplier" | "price_or_credit_change";
  models_mentioned: string[];
  announced_usage_multiple: number | null;
  verification: "unverified";
}

export interface AccountPool {
  codex_offer_leads?: CodexOfferLead[];
  codex_offer_status?: "FRESH" | "STALE" | "UNKNOWN";
  codex_offer_checked_at?: string | null;
  source: string;
  observed_at?: number;
  monitoring: boolean;
  summary: {
    total_accounts: number;
    dispatchable_accounts: number;
    cooling_accounts: number;
    best_headroom_pct: number | null;
    earliest_capacity_at: number | null;
  } | null;
  accounts: PoolAccount[];
  budget: PoolBudget | null;
  policy: PoolPolicy;
  alerts: { active: PoolAlert[]; recent: PoolAlert[] };
  /** Resets seen in the accounts' own readings, newest first. */
  quota_resets?: QuotaReset[];
  /** A current Codex reset announcement, as routing reads it. */
  codex_reset?: { state: string; expected_reset_at: string | null; source_url: string | null; assumed?: boolean } | null;
}

export interface StartGoalInput {
  objective: string;
  repository: string;
  executorKind: "opencode" | "codex" | "claude_code" | "deterministic_fixture";
  bindingRef: string;
  autonomyHours: number;
  /** Multi-agent team: each task routes to its role's agent from the team roster. */
  teamMode?: boolean;
}

export interface PlatformInboxItem {
  id: string;
  title: string;
  objective: string;
  repository: string;
  status: "CAPTURED" | "PROMOTED" | "DISMISSED";
  promoted_goal_id: string;
  created_at: string;
  updated_at: string;
}

export interface PlatformRoadmapPhase {
  id: string;
  title: string;
  position: number;
  description: string;
  derived_status: "PLANNED" | "RUNNING" | "BLOCKED" | "COMPLETED";
  goals: Array<{
    id: string;
    title: string;
    status: string;
    repository: string;
    updated_at: string;
  }>;
  created_at: string;
  updated_at: string;
}

export type PlatformRunStage =
  | "PLAN"
  | "EXECUTE"
  | "VERIFY"
  | "PUBLISH"
  | "UNKNOWN";

export type PlatformRunLiveness =
  | "ACTIVE"
  | "WAITING"
  | "VALIDATING"
  | "BLOCKED"
  | "OWNER_ACTION_REQUIRED"
  | "STALE"
  | "TERMINAL"
  | "UNKNOWN";

export type PlatformRunActivityCategory =
  | "PLAN"
  | "READ"
  | "SEARCH"
  | "EDIT"
  | "COMMAND"
  | "TEST"
  | "VERIFY"
  | "AGENT_STARTED"
  | "AGENT_WAITING"
  | "AGENT_COMPLETED"
  | "DIAGNOSTIC"
  | "CHECKPOINT"
  | "RECOVERY"
  | "BLOCKED"
  | "OWNER_ACTION_REQUIRED"
  | "PUBLICATION"
  | "UNKNOWN";

export interface PlatformRunAgent {
  agent_id: string;
  role: string;
  display_name?: string;
  status?: string;
  attempt?: number;
  last_activity_at?: string;
}

export interface PlatformRunLivenessSummary {
  state: PlatformRunLiveness;
  last_activity_at: string;
  last_activity_source?: string;
  seconds_since_activity?: number | null;
  stale_after_seconds?: number;
  stale_reason?: string;
}

export interface PlatformRunActivityEvent {
  id: string;
  task_id: string;
  timestamp: string;
  category: PlatformRunActivityCategory;
  title: string;
  description: string;
  /** The host event type, e.g. EXECUTOR_PROGRESS. */
  type?: string;
  /** "text" when a live progress event is the agent speaking. */
  progress_kind?: string;
  /** A validated historical OpenCode Server observation, not tool or attempt success. */
  tool_phase?: "REQUESTED" | "START_REPORTED" | "TERMINAL_REPORTED";
  status?: string;
  stage?: PlatformRunStage;
  agent_id?: string;
  role?: string;
  agent?: PlatformRunAgent | null;
  path?: string;
  command_summary?: string;
  file?: PlatformRunChangedFile | null;
  command?: PlatformRunActivityResult | null;
  test?: PlatformRunActivityResult | null;
  evidence_ref?: string;
}

export interface PlatformRunActivityResult {
  summary: string;
  status: string;
  exit_code?: number | null;
}

export interface PlatformRunCurrentActivity {
  category: PlatformRunActivityCategory;
  title: string;
  description: string;
  agent_id?: string;
  role?: string;
  agent?: PlatformRunAgent | null;
  timestamp?: string;
}

export interface PlatformRunChangeSummary {
  file_count: number;
  additions: number;
  deletions: number;
}

export interface PlatformRunValidation {
  command_id: string;
  status: string;
  exit_code?: number | null;
  summary?: string;
  functional?: FunctionalValidation;
}

export interface PlatformAgentRun {
  task_id: string;
  dispatch_wait?: "quota_capacity" | "dispatch_goal_ended" | "dispatch_goal_blocked" | "dispatch_window_inactive";
  title: string;
  repository: string;
  status: string;
  state: string;
  executor_kind: string;
  orchestration_mode: string;
  created_at: string;
  updated_at: string;
  failure_classification: string;
  goal_id: string;
  goal_title: string;
  window_id: string;
  stage?: PlatformRunStage;
  liveness?: PlatformRunLiveness | PlatformRunLivenessSummary;
  last_activity_at?: string;
  liveness_detail?: PlatformRunLivenessSummary;
  current_activity?: PlatformRunCurrentActivity | null;
  current_agent?: PlatformRunAgent | null;
  agents?: PlatformRunAgent[];
  change_summary?: PlatformRunChangeSummary | null;
  validation?: PlatformRunValidation | null;
  events?: PlatformRunActivityEvent[];
  activity?: PlatformRunActivityEvent[];
  activity_total?: number;
  event_count?: number;
  events_truncated?: boolean;
  changed_files?: PlatformRunChangedFile[];
  usage: PlatformRunUsage;
  budget: PlatformBudgetSummary | null;
  publication: {
    status: string;
    branch: string;
    pr_number: number;
    pr_url: string;
    commit_sha: string;
  } | null;
  controls?: PlatformRunControls;
}

export type PlatformRunCancelAvailability = "AVAILABLE" | "UNAVAILABLE" | "ALREADY_APPLIED";
export type PlatformRunCancelReasonCode =
  | "QUEUED_UNCLAIMED"
  | "EXECUTION_HISTORY_PRESENT"
  | "STATUS_NOT_CANCELLABLE"
  | "ALREADY_CANCELLED";

export interface PlatformRunCancelControl {
  action: "CANCEL";
  scope: "QUEUE_ONLY";
  availability: PlatformRunCancelAvailability;
  reason_code: PlatformRunCancelReasonCode;
}

export interface PlatformRunControls {
  cancel: PlatformRunCancelControl;
}

export interface PlatformRunCancelResult {
  status: "APPLIED" | "ALREADY_APPLIED";
}

export interface PlatformRunChangedFile {
  path: string;
  status: string;
  additions: number;
  deletions: number;
}

export interface PlatformAgentRunDetail extends PlatformAgentRun {
  events: PlatformRunActivityEvent[];
  changed_files: PlatformRunChangedFile[];
}

const API_BASE = import.meta.env.VITE_TASK_API_BASE ?? "http://127.0.0.1:8766";

function isMock() {
  if (import.meta.env.MODE === "mock") return true;
  return import.meta.env.MODE === "test" && !import.meta.env.VITE_TASK_CLIENT_USE_HTTP;
}

// Only the mock client simulates starting a fixture Goal. HTTP windows admit model executors.
export function isPlanOnlyFixture(kind: PlatformGoal["executor_kind"]): boolean {
  return kind === "deterministic_fixture" && !isMock();
}

const now = new Date();
const mockGoal: PlatformGoal = {
  id: "goal-demo-platform",
  title: "完善无人值守多 Agent 平台",
  objective: "把目标拆解为可恢复任务，按策略协调多个 Agent，并交付可审查的结果。",
  repository: "dddd2024/Nerelan",
  status: "RUNNING",
  revision: 2,
  spec_markdown: "# Specification\n\nBuild a durable multi-agent platform.",
  plan_markdown: "# Plan\n\nAnalyze, implement, verify.",
  tasks: [
    { id: "T001", title: "分析目标与代码库", dependencies: [] },
    { id: "T002", title: "实现协调与恢复链路", dependencies: ["T001"] },
    { id: "T003", title: "验证并准备证据", dependencies: ["T002"] },
  ],
  acceptance_criteria: ["任务可恢复", "策略在服务端执行", "结果可审查"],
  artifact_digest: "b4a91c0e",
  executor_kind: "opencode",
  orchestration_mode: "sequential_team",
  binding_ref: "coding-default",
  window_id: "window-demo",
  created_at: new Date(now.getTime() - 25 * 60_000).toISOString(),
  updated_at: new Date(now.getTime() - 2 * 60_000).toISOString(),
  task_links: [
    { task_id: "task-demo-1", plan_task_id: "T001", status: "READY_FOR_REVIEW", title: "分析目标与代码库", executor_kind: "claude_code", binding_ref: "claude-opus" },
    { task_id: "task-demo-2", plan_task_id: "T002", status: "RUNNING", title: "实现协调与恢复链路", executor_kind: "opencode", binding_ref: "coding-glm" },
    { task_id: "task-demo-3", plan_task_id: "T003", status: "QUEUED", title: "验证并准备证据", executor_kind: "opencode", binding_ref: "coding-default" },
  ],
};

let mockGoals = [mockGoal];

export function __setMockGoalStatus(goalId: string, override: Partial<PlatformGoal>) {
  if (goalId === mockGoal.id) {
    Object.assign(mockGoal, { task_links: [...(mockGoal.task_links ?? [])], ...override });
  }
  const target = mockGoals.find((goal) => goal.id === goalId);
  if (target) Object.assign(target, { task_links: [...(target.task_links ?? [])], ...override });
  else if (goalId === mockGoal.id) mockGoals = [mockGoal, ...mockGoals.filter((g) => g.id !== goalId)];
}

const mockWindow: PlatformWindow = {
  id: "window-demo",
  policy_id: "owner-ui-demo",
  status: "ACTIVE",
  expires_at: new Date(now.getTime() + 95 * 60_000).toISOString(),
  repositories: ["dddd2024/Nerelan"],
  capabilities: ["execute_task", "validate_task", "open_draft_pr"],
  max_tasks: 12,
  tasks_started: 2,
  tasks_completed: 1,
  max_token_units: 240000,
  max_cost_micro_units: 4000000,
  per_task_token_reservation: 80000,
  per_task_cost_reservation: 1200000,
  provider_quota_state: "OBSERVED",
  enforcement_class: "HARD_ADMISSION_ENFORCED",
  observed_token_units: 68420,
  observed_cost_micro_units: 812340,
  unknown_observation_count: 0,
};

let mockInboxItems: PlatformInboxItem[] = [
  {
    id: "inbox-demo-1",
    title: "支持定时触发的无人值守窗口",
    objective: "在自治窗口内按计划自动派发任务并保存检查点。",
    repository: "dddd2024/Nerelan",
    status: "CAPTURED",
    promoted_goal_id: "",
    created_at: new Date(now.getTime() - 40 * 60_000).toISOString(),
    updated_at: new Date(now.getTime() - 40 * 60_000).toISOString(),
  },
];

const mockRoadmapPhases: PlatformRoadmapPhase[] = [
  {
    id: "phase-demo-1",
    title: "P0 读模型",
    position: 1,
    description: "Inbox、Roadmap、Agent Runs 派生视图",
    derived_status: "RUNNING",
    goals: [
      { id: "goal-demo-platform", title: "完善无人值守多 Agent 平台", status: "RUNNING", repository: "dddd2024/Nerelan", updated_at: new Date(now.getTime() - 2 * 60_000).toISOString() },
      { id: "goal-demo-budget", title: "预算与成本硬上限", status: "PLANNED", repository: "dddd2024/Nerelan", updated_at: new Date(now.getTime() - 20 * 60_000).toISOString() },
    ],
    created_at: new Date(now.getTime() - 3 * 3600_000).toISOString(),
    updated_at: new Date(now.getTime() - 2 * 60_000).toISOString(),
  },
  {
    id: "phase-demo-2",
    title: "P1 无人值守",
    position: 2,
    description: "定时触发与停止条件",
    derived_status: "PLANNED",
    goals: [],
    created_at: new Date(now.getTime() - 3 * 3600_000).toISOString(),
    updated_at: new Date(now.getTime() - 3 * 3600_000).toISOString(),
  },
];

const mockHardBudget: PlatformBudgetSummary = {
  enforcement_class: "HARD_ADMISSION_ENFORCED",
  provider_quota_state: "OBSERVED",
  max_token_units: 240000,
  max_cost_micro_units: 4000000,
  per_task_token_reservation: 80000,
  per_task_cost_reservation: 1200000,
  reserved_token_units: 80000,
  reserved_cost_micro_units: 1200000,
  observed_token_units: 68420,
  observed_cost_micro_units: 812340,
  remaining_token_units: 91580,
  remaining_cost_micro_units: 1987660,
  unknown_observation_count: 0,
  active_reservation_count: 1,
  stop_reason: "usage_reservation_overrun",
};

const mockUnknownBudget: PlatformBudgetSummary = {
  ...mockHardBudget,
  enforcement_class: "USAGE_UNKNOWN",
  reserved_token_units: 0,
  reserved_cost_micro_units: 0,
  remaining_token_units: 171580,
  remaining_cost_micro_units: 3187660,
  unknown_observation_count: 1,
  active_reservation_count: 0,
  stop_reason: "usage_unknown",
};

const mockRuns: PlatformAgentRun[] = [
  {
    task_id: "task-demo-1",
    title: "[完善无人值守多 Agent 平台] T001 分析目标与代码库",
    repository: "dddd2024/Nerelan",
    status: "READY_FOR_REVIEW",
    state: "READY_FOR_HUMAN",
    executor_kind: "opencode",
    orchestration_mode: "sequential_team",
    created_at: new Date(now.getTime() - 30 * 60_000).toISOString(),
    updated_at: new Date(now.getTime() - 5 * 60_000).toISOString(),
    failure_classification: "",
    goal_id: "goal-demo-platform",
    goal_title: "完善无人值守多 Agent 平台",
    window_id: "window-demo",
    stage: "VERIFY",
    liveness: { state: "OWNER_ACTION_REQUIRED", last_activity_at: new Date(now.getTime() - 5 * 60_000).toISOString() },
    last_activity_at: new Date(now.getTime() - 5 * 60_000).toISOString(),
    current_agent: { agent_id: "reviewer", role: "reviewer", display_name: "Reviewer" },
    agents: [
      { agent_id: "planner", role: "planner", display_name: "Planner" },
      { agent_id: "coder", role: "coder", display_name: "Coder" },
      { agent_id: "reviewer", role: "reviewer", display_name: "Reviewer" },
    ],
    current_activity: {
      category: "OWNER_ACTION_REQUIRED",
      title: "等待 Owner 审查",
      description: "验证完成，等待人工审查结果。",
      agent: { agent_id: "reviewer", role: "reviewer", display_name: "Reviewer" },
      timestamp: new Date(now.getTime() - 5 * 60_000).toISOString(),
    },
    change_summary: { file_count: 2, additions: 42, deletions: 11 },
    validation: {
      command_id: "pytest tests/platform_v1 -q",
      status: "SUCCESS",
      exit_code: 0,
      summary: "1785 passed",
    },
    events: [
      {
        id: "activity-demo-1",
        task_id: "task-demo-1",
        timestamp: new Date(now.getTime() - 16 * 60_000).toISOString(),
        category: "AGENT_STARTED",
        title: "Coder 开始执行",
        description: "已从已批准计划开始执行。",
        agent: { agent_id: "coder", role: "coder", display_name: "Coder" },
        stage: "EXECUTE",
      },
      {
        id: "activity-demo-2",
        task_id: "task-demo-1",
        timestamp: new Date(now.getTime() - 10 * 60_000).toISOString(),
        category: "EDIT",
        title: "修改任务实现",
        description: "更新了执行与恢复链路。",
        agent: { agent_id: "coder", role: "coder", display_name: "Coder" },
        stage: "EXECUTE",
        path: "reverse_agent/platform_v1/task_execution.py",
      },
      {
        id: "activity-demo-3",
        task_id: "task-demo-1",
        timestamp: new Date(now.getTime() - 5 * 60_000).toISOString(),
        category: "VERIFY",
        title: "验证通过",
        description: "确定性验证已通过，结果已留给 Owner 审查。",
        agent: { agent_id: "reviewer", role: "reviewer", display_name: "Reviewer" },
        stage: "VERIFY",
        test: { summary: "pytest tests/platform_v1 -q", status: "PASS", exit_code: 0 },
      },
    ],
    changed_files: [
      { path: "reverse_agent/platform_v1/task_execution.py", status: "modified", additions: 24, deletions: 6 },
      { path: "tests/platform_v1/test_task_execution.py", status: "modified", additions: 18, deletions: 5 },
    ],
    usage: {
      status: "OBSERVED",
      cost_coverage: "observed",
      input_units: 42000,
      output_units: 5420,
      reasoning_units: 3000,
      cache_read_units: 18000,
      cache_write_units: 0,
      cost_micro_units: 812340,
      total_token_units: 68420,
      observation_count: 3,
      unknown_observation_count: 0,
      provenance_ids: ["usage-planner", "usage-coder", "usage-reviewer"],
      per_role: [
        {
          role: "planner", input_units: 12000, output_units: 1020,
          reasoning_units: 800, cache_read_units: 4000, cache_write_units: 0,
          cost_micro_units: 182340, observation_count: 1,
          unknown_observation_count: 0, provenance_ids: ["usage-planner"],
        },
        {
          role: "coder", input_units: 30000, output_units: 4400,
          reasoning_units: 2200, cache_read_units: 14000, cache_write_units: 0,
          cost_micro_units: 630000, observation_count: 2,
          unknown_observation_count: 0,
          provenance_ids: ["usage-coder", "usage-reviewer"],
        },
      ],
    },
    budget: mockHardBudget,
    publication: {
      status: "COMPLETE",
      branch: "codex/goal-demo-platform",
      pr_number: 97,
      pr_url: "https://github.com/dddd2024/Nerelan/pull/97",
      commit_sha: "2e6dd422188c3c77928c4496049f763f81048ba7",
    },
    controls: {
      cancel: {
        action: "CANCEL",
        scope: "QUEUE_ONLY",
        availability: "UNAVAILABLE",
        reason_code: "STATUS_NOT_CANCELLABLE",
      },
    },
  },
  {
    task_id: "task-demo-2",
    title: "[完善无人值守多 Agent 平台] T002 实现协调与恢复链路",
    repository: "dddd2024/Nerelan",
    status: "RUNNING",
    state: "RUNNING",
    executor_kind: "opencode",
    orchestration_mode: "sequential_team",
    created_at: new Date(now.getTime() - 25 * 60_000).toISOString(),
    updated_at: new Date(now.getTime() - 60_000).toISOString(),
    failure_classification: "",
    goal_id: "goal-demo-platform",
    goal_title: "完善无人值守多 Agent 平台",
    window_id: "window-demo",
    stage: "EXECUTE",
    activity_total: 8,
    liveness: { state: "ACTIVE", last_activity_at: new Date(now.getTime() - 60_000).toISOString() },
    last_activity_at: new Date(now.getTime() - 60_000).toISOString(),
    current_agent: { agent_id: "coder", role: "coder", display_name: "Coder" },
    agents: [
      { agent_id: "coder", role: "coder", display_name: "Coder" },
      { agent_id: "test", role: "test", display_name: "Test Agent" },
    ],
    current_activity: {
      category: "COMMAND",
      title: "运行集成测试",
      description: "正在执行确定性测试。",
      agent: { agent_id: "test", role: "test", display_name: "Test Agent" },
      timestamp: new Date(now.getTime() - 60_000).toISOString(),
    },
    change_summary: { file_count: 1, additions: 8, deletions: 2 },
    validation: {
      command_id: "git_diff_check",
      status: "RUNNING",
      summary: "正在运行",
    },
    events: [
      {
        id: "activity-demo-4",
        task_id: "task-demo-2",
        timestamp: new Date(now.getTime() - 4 * 60_000).toISOString(),
        category: "AGENT_STARTED",
        title: "Coder 正在执行",
        description: "执行器已启动。",
        agent: { agent_id: "coder", role: "coder", display_name: "Coder" },
        stage: "EXECUTE",
      },
      {
        id: "activity-demo-5",
        task_id: "task-demo-2",
        timestamp: new Date(now.getTime() - 2 * 60_000).toISOString(),
        category: "COMMAND",
        title: "Test Agent 运行测试",
        description: "正在执行测试命令。",
        agent: { agent_id: "test", role: "test", display_name: "Test Agent" },
        stage: "VERIFY",
        command: {
          summary: "git_diff_check",
          status: "RUNNING",
        },
      },
      {
        id: "activity-demo-6",
        task_id: "task-demo-2",
        timestamp: new Date(now.getTime() - 60_000).toISOString(),
        category: "UNKNOWN",
        title: "新的持久化活动",
        description: "使用通用活动展示。",
        agent: { agent_id: "coder", role: "coder", display_name: "Coder" },
        stage: "EXECUTE",
      },
    ],
    changed_files: [
      { path: "reverse_agent/platform_v1/task_service.py", status: "modified", additions: 8, deletions: 2 },
    ],
    usage: {
      status: "USAGE_UNKNOWN",
      cost_coverage: "unknown",
      input_units: 0,
      output_units: 0,
      reasoning_units: 0,
      cache_read_units: 0,
      cache_write_units: 0,
      cost_micro_units: 0,
      total_token_units: 0,
      observation_count: 1,
      unknown_observation_count: 1,
      provenance_ids: ["usage-unknown"],
      per_role: [{
        role: "coder", input_units: 0, output_units: 0, reasoning_units: 0,
        cache_read_units: 0, cache_write_units: 0, cost_micro_units: 0,
        observation_count: 1, unknown_observation_count: 1,
        provenance_ids: ["usage-unknown"],
      }],
    },
    budget: mockUnknownBudget,
    publication: null,
    controls: {
      cancel: {
        action: "CANCEL",
        scope: "QUEUE_ONLY",
        availability: "UNAVAILABLE",
        reason_code: "STATUS_NOT_CANCELLABLE",
      },
    },
  },
];

mockRuns.push({
  ...mockRuns[0],
  task_id: "task-demo-queued",
  title: "[完善无人值守多 Agent 平台] T003 等待派发",
  status: "QUEUED",
  state: "QUEUED",
  created_at: new Date(now.getTime() - 2 * 60_000).toISOString(),
  updated_at: new Date(now.getTime() - 60_000).toISOString(),
  stage: "PLAN",
  liveness: "WAITING",
  last_activity_at: undefined,
  current_activity: null,
  current_agent: null,
  agents: [],
  events: [],
  activity: [],
  activity_total: 0,
  changed_files: [],
  change_summary: null,
  validation: null,
  publication: null,
  controls: {
    cancel: {
      action: "CANCEL",
      scope: "QUEUE_ONLY",
      availability: "AVAILABLE",
      reason_code: "QUEUED_UNCLAIMED",
    },
  },
});

export function __setMockRuns(runs: PlatformAgentRun[]) {
  mockRuns.splice(0, mockRuns.length, ...runs);
}

function emptyMockUsage(): PlatformUsageSummary {
  return {
    status: "OBSERVED",
    input_units: 0,
    output_units: 0,
    reasoning_units: 0,
    cache_read_units: 0,
    cache_write_units: 0,
    cost_micro_units: 0,
    total_token_units: 0,
    observation_count: 0,
    unknown_observation_count: 0,
    provenance_ids: [],
    per_role: [],
  };
}

function materializeMockGoalRuns(goal: PlatformGoal) {
  const primaryTemplate = mockRuns.find((run) => run.task_id === "task-demo-1") ?? mockRuns[0];
  if (!primaryTemplate) return;
  const queuedTemplate = mockRuns.find((run) => run.task_id === "task-demo-queued") ?? primaryTemplate;

  const generated = (goal.task_links ?? []).map((link) => {
    const queued = link.status === "QUEUED";
    const template = queued ? queuedTemplate : primaryTemplate;
    const events = queued
      ? []
      : (template.events ?? template.activity ?? []).map((event, index) => ({
          ...event,
          id: `${link.task_id}-activity-${index + 1}`,
          task_id: link.task_id,
        }));

    return {
      ...template,
      task_id: link.task_id,
      title: `[${goal.title}] ${link.plan_task_id} ${link.title}`,
      repository: goal.repository,
      status: link.status,
      state: queued ? "QUEUED" : template.state,
      executor_kind: goal.executor_kind,
      orchestration_mode: goal.orchestration_mode,
      created_at: goal.created_at,
      updated_at: goal.updated_at,
      failure_classification: "",
      goal_id: goal.id,
      goal_title: goal.title,
      window_id: goal.window_id || mockWindow.id,
      stage: queued ? "PLAN" : template.stage,
      liveness: queued ? "WAITING" : template.liveness,
      last_activity_at: queued ? undefined : goal.updated_at,
      liveness_detail: queued
        ? undefined
        : template.liveness_detail
          ? { ...template.liveness_detail, last_activity_at: goal.updated_at }
          : undefined,
      current_activity: queued
        ? null
        : template.current_activity
          ? { ...template.current_activity, timestamp: goal.updated_at }
          : null,
      current_agent: queued
        ? null
        : template.current_agent
          ? { ...template.current_agent }
          : null,
      agents: queued ? [] : (template.agents ?? []).map((agent) => ({ ...agent })),
      change_summary: queued
        ? null
        : template.change_summary
          ? { ...template.change_summary }
          : null,
      validation: queued
        ? null
        : template.validation
          ? { ...template.validation }
          : null,
      events,
      activity: events.map((event) => ({ ...event })),
      activity_total: events.length,
      event_count: events.length,
      events_truncated: false,
      changed_files: queued
        ? []
        : (template.changed_files ?? []).map((file) => ({ ...file })),
      usage: emptyMockUsage(),
      budget: null,
      publication: null,
      controls: {
        cancel: queued
          ? {
              action: "CANCEL",
              scope: "QUEUE_ONLY",
              availability: "AVAILABLE",
              reason_code: "QUEUED_UNCLAIMED",
            }
          : {
              action: "CANCEL",
              scope: "QUEUE_ONLY",
              availability: "UNAVAILABLE",
              reason_code: "STATUS_NOT_CANCELLABLE",
            },
      },
    } satisfies PlatformAgentRun;
  });

  mockRuns.unshift(...generated);
}

export interface RequestDiagnostics {
  method: string;
  route: string;
  elapsedMs: number;
  requestId?: string;
  serverElapsedMs?: number;
}

export class PlatformClientError extends Error {
  readonly status: number;
  readonly code: string;
  readonly errorClass: string;
  readonly retryable: boolean;
  readonly diagnostics?: Readonly<RequestDiagnostics>;

  constructor(status: number, code: string, errorClass = "", retryable?: boolean, diagnostics?: RequestDiagnostics) {
    super(httpErrorMessage(status, code, errorClass));
    this.name = "PlatformClientError";
    this.status = status;
    this.code = code;
    this.errorClass = errorClass;
    this.retryable = status === 401 || status === 403 || errorClass === "cancelled" ? false : (retryable ?? status >= 500);
    this.diagnostics = diagnostics;
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const started = performance.now();
  let response: Response | undefined;
  const diagnostics = (): RequestDiagnostics => {
    const requestId = response?.headers.get("X-Nerelan-Request-Id") ?? "";
    const elapsed = response?.headers.get("X-Nerelan-Elapsed-Ms");
    const serverElapsed = elapsed && /^\d{1,8}$/.test(elapsed) ? Number(elapsed) : undefined;
    return {
      method: (init?.method ?? "GET").toUpperCase(), route: path.split("?")[0].slice(0, 240),
      elapsedMs: Math.max(0, Math.round(performance.now() - started)),
      requestId: /^[a-f0-9]{16,64}$/.test(requestId) ? requestId : undefined,
      serverElapsedMs: serverElapsed,
    };
  };
  try {
    response = await fetch(`${API_BASE}${path}`, {
      ...init,
      headers: { Accept: "application/json", "Content-Type": "application/json", ...init?.headers },
    });
    const text = await response.text();
    let payload: T & { code?: string; error?: string; error_class?: string; retryable?: boolean };
    try {
      payload = text ? JSON.parse(text) : {};
    } catch {
      throw new PlatformClientError(response.status, "invalid_response", "invalid_response", response.ok || response.status >= 500, diagnostics());
    }
    if (!response.ok) {
      const code = [payload?.code, payload?.error].find(
        (value): value is string => typeof value === "string" && /^[A-Za-z0-9_.:-]{1,160}$/.test(value),
      ) ?? "platform_request_failed";
      const errorClass = typeof payload?.error_class === "string" && /^[a-z_]{1,64}$/.test(payload.error_class) ? payload.error_class : "";
      const retryable = typeof payload?.retryable === "boolean" ? payload.retryable : response.status >= 500;
      throw new PlatformClientError(response.status, code, errorClass, retryable, diagnostics());
    }
    return payload;
  } catch (error) {
    if (error instanceof PlatformClientError) throw error;
    const cause = init?.signal?.aborted ? init.signal.reason : error;
    const name = cause instanceof Error || cause instanceof DOMException ? cause.name : "";
    if (init?.signal?.aborted && name !== "TimeoutError") throw new PlatformClientError(response?.status ?? 0, "aborted", "cancelled", false, diagnostics());
    if (name === "AbortError") throw new PlatformClientError(response?.status ?? 0, "aborted", "cancelled", false, diagnostics());
    if (name === "TimeoutError") throw new PlatformClientError(response?.status ?? 0, "timeout", "timeout", true, diagnostics());
    throw new PlatformClientError(response?.status ?? 0, "network_error", "network_error", true, diagnostics());
  }
}

function mockAccountPool(): AccountPool {
  const now = Date.now() / 1000;
  const account = (provider: string, health: AccountHealth, headroom: number | null,
                   extra: Partial<PoolAccount> = {}): PoolAccount => ({
    account_ref: `${provider}:demo`, provider, health, headroom_pct: headroom, next_reset_at: now + 7200,
    anomaly_flags: [], dispatchable: health === "HEALTHY" || health === "DEGRADED",
    admission_evidence: true, cooldown: null, score: null, ...extra,
  });
  const score = (attempts: number, successes: number, seconds: number) => ({
    attempts, successes, reliability: successes / attempts, mean_cost_units: null, mean_wall_seconds: seconds,
  });
  return {
    source: "magpie", observed_at: now, monitoring: true,
    summary: { total_accounts: 5, dispatchable_accounts: 2, cooling_accounts: 1, best_headroom_pct: 72, earliest_capacity_at: now + 1800 },
    accounts: [
      account("claude", "HEALTHY", 72, { score: score(24, 22, 41.2) }),
      account("workbuddy", "DEGRADED", 12, { admission_evidence: false }),
      account("codex", "HEALTHY", 26, {
        dispatchable: false, score: score(18, 15, 63.5),
        weekly_pace: { used: 0.74, deviation: 0.26, line: 0.58, held_until: now + 115200, resets_at: now + 300000 },
        reset_cards: { count: 2, next_expires_at: new Date((now + 2_000_000) * 1000).toISOString() },
      }),
      account("copilot", "HEALTHY", 55, {
        dispatchable: false, score: score(6, 2, 12.1),
        cooldown: { until: now + 300, kind: "account_abnormal", tier: "quarantine", streak: 2 },
      }),
      account("openrouter", "STALE", null, { admission_evidence: false, next_reset_at: null }),
    ],
    budget: { max_cost_micro_units: 5_000_000, remaining_cost_micro_units: 3_250_000, max_token_units: null, remaining_token_units: null },
    policy: { enabled: true, revision: 3, effective: { reliability_weight: 0.55, cost_weight: 0.3, latency_weight: 0.15 } },
    alerts: {
      active: [
        { code: "account_quarantined", severity: "warning", subject: "copilot:demo", detail: "copilot 已隔离：account_abnormal", since: now - 120 },
        { code: "account_exhausted", severity: "info", subject: "codex:demo", detail: "codex 额度已用尽", since: now - 900 },
      ],
      recent: [],
    },
  };
}

export async function fetchAccountPool(): Promise<AccountPool> {
  if (isMock()) return mockAccountPool();
  return request<AccountPool>("/api/platform/accounts");
}

export async function stopLocalTask(taskId: string) {
  if (isMock()) throw new Error("演示模式没有正在运行的本机助手。");
  const result = await request<{ task_id: string; status: string }>(
    `/api/tasks/${encodeURIComponent(taskId)}/stop-local`, { method: "POST", body: "{}" },
  );
  if (result.task_id !== taskId || result.status !== "stopping") throw new PlatformClientError(0, "invalid_response");
}

export async function prepareDesktopAssistant(executor: DesktopAssistant) {
  const result = await request<{ executor_kind: string; binding_ref: string; model_id: string }>(
    `/api/desktop-assistants/${executor}`, { method: "POST", body: "{}" },
  );
  if (result?.executor_kind !== executor || typeof result.binding_ref !== "string" || !result.binding_ref.trim()
      || typeof result.model_id !== "string" || !result.model_id.trim()) {
    throw new PlatformClientError(0, "invalid_response");
  }
  return { executor, bindingRef: result.binding_ref, model: result.model_id };
}

export async function fetchPlatformStatus(): Promise<PlatformStatus> {
  if (isMock()) return {
    service: "reverse-agent-platform-v2",
    autonomy: { autonomy_enabled: true, active_window: mockWindow, mode: "owner_activated_bounded_window" },
    coordinator: { enabled: true, executions: 7, last_error: "", active_window_id: mockWindow.id },
    task_count: 18, goal_count: mockGoals.length, capability_count: 6, live_model_calls: false,
  };
  return request<PlatformStatus>("/api/platform/status");
}

export interface HistoryPageOptions { cursor?: string; limit?: number }
export interface PlatformHistoryPage<T> {
  items: T[];
  total: number | null;
  next_cursor: string | null;
}

function historyPath(path: string, options: HistoryPageOptions) {
  const query = new URLSearchParams();
  if (options.cursor !== undefined) query.set("cursor", options.cursor);
  if (options.limit !== undefined) query.set("limit", String(options.limit));
  return query.size ? `${path}?${query}` : path;
}

function historyPage<T>(items: T[], total?: number, nextCursor?: string | null): PlatformHistoryPage<T> {
  return { items, total: typeof total === "number" && Number.isInteger(total) && total >= 0 ? total : null, next_cursor: nextCursor ?? null };
}

function mockHistoryPage<T extends { created_at: string }>(
  kind: string, records: T[], id: (record: T) => string, options: HistoryPageOptions,
): PlatformHistoryPage<T> {
  const limit = options.limit ?? 100;
  if (!Number.isInteger(limit) || limit < 1 || limit > 100) throw new PlatformClientError(400, "invalid_history_pagination");
  let after: [string, string] | undefined;
  if (options.cursor !== undefined) {
    try {
      const value: unknown = JSON.parse(decodeURIComponent(options.cursor));
      if (!Array.isArray(value) || value.length !== 3 || value[0] !== kind || typeof value[1] !== "string" || typeof value[2] !== "string") throw new Error();
      after = [value[1], value[2]];
    } catch { throw new PlatformClientError(400, "invalid_history_pagination"); }
  }
  const ordered = [...records].sort((a, b) => {
    if (a.created_at !== b.created_at) return a.created_at > b.created_at ? -1 : 1;
    return id(a) === id(b) ? 0 : id(a) > id(b) ? -1 : 1;
  }).filter((record) => !after || record.created_at < after[0] || (record.created_at === after[0] && id(record) < after[1]));
  const items = ordered.slice(0, limit).map((record) => ({ ...record }));
  const last = items.at(-1);
  const next = ordered.length > limit && last ? encodeURIComponent(JSON.stringify([kind, last.created_at, id(last)])) : null;
  return historyPage(items, records.length, next);
}

export async function fetchGoalsPage(options: HistoryPageOptions = {}): Promise<PlatformHistoryPage<PlatformGoal>> {
  if (isMock()) return mockHistoryPage("goals", mockGoals, (goal) => goal.id, options);
  const result = await request<{ goals: PlatformGoal[]; total?: number; next_cursor?: string | null }>(historyPath("/api/goals", options));
  return historyPage(result.goals, result.total, result.next_cursor);
}

export async function fetchGoals(): Promise<PlatformGoal[]> {
  if (isMock()) return mockGoals;
  const result = await request<{ goals: PlatformGoal[] }>("/api/goals");
  return result.goals;
}

export interface AgentPolicyJob {
  id: string;
  text: string;
  status: "RUNNING" | "PROPOSED" | "FAILED" | "APPLIED";
  error: string;
  proposal: { roles?: Record<string, string>; excluded?: string[]; explanation?: string };
  interpreter?: { executor_kind?: string; binding_id?: string };
}

export async function interpretAgentPolicy(text: string): Promise<AgentPolicyJob> {
  return request<AgentPolicyJob>("/api/agent-policy/interpret", { method: "POST", body: JSON.stringify({ text }) });
}

export async function fetchAgentPolicyJob(jobId: string): Promise<AgentPolicyJob> {
  return request<AgentPolicyJob>(`/api/agent-policy/jobs/${encodeURIComponent(jobId)}`);
}

export async function applyAgentPolicy(jobId: string): Promise<{ job: AgentPolicyJob }> {
  return request<{ job: AgentPolicyJob }>(`/api/agent-policy/jobs/${encodeURIComponent(jobId)}/apply`, { method: "POST", body: "{}" });
}

export interface AgentPlanStatus {
  goal_id: string;
  status: "NONE" | "RUNNING" | "PLANNED" | "FAILED" | "UNAVAILABLE";
  error: string;
  planner?: { executor_kind?: string; binding_ref?: string };
}

export async function startAgentPlan(goalId: string, expectedRevision: number): Promise<AgentPlanStatus> {
  return request<AgentPlanStatus>(`/api/goals/${encodeURIComponent(goalId)}/agent-plan`, {
    method: "POST", body: JSON.stringify({ expected_revision: expectedRevision }),
  });
}

export async function fetchAgentPlanStatus(goalId: string): Promise<AgentPlanStatus> {
  return request<AgentPlanStatus>(`/api/goals/${encodeURIComponent(goalId)}/agent-plan`);
}

/** Owner retry of a stopped step inside the goal's active window; an empty bindingRef lets the router choose. */
export async function retryGoalStep(goalId: string, planTaskId: string, revision: number,
  bindingRef = ""): Promise<PlatformGoal> {
  return request<PlatformGoal>(
    `/api/goals/${encodeURIComponent(goalId)}/tasks/${encodeURIComponent(planTaskId)}/retry`, {
      method: "POST", body: JSON.stringify({ expected_revision: revision, binding_ref: bindingRef }),
    });
}

export async function fetchGoalTimeline(goalId: string, signal?: AbortSignal): Promise<PlatformGoalTimeline> {
  if (isMock()) return mockGoalTimeline(goalId);
  return request<PlatformGoalTimeline>(`/api/goals/${encodeURIComponent(goalId)}/timeline`, { signal });
}

/** Mock mode: the same shape the host builds, from the mock goal and its mock runs. */
function mockGoalTimeline(goalId: string): PlatformGoalTimeline {
  const goal = mockGoals.find((item) => item.id === goalId) ?? mockGoal;
  const steps = (goal.task_links ?? []).map((link) => {
    const earlier = (link.attempts ?? []).map((attempt, index) => ({
      index: index + 1, task_id: attempt.task_id, status: attempt.status, executor_kind: attempt.executor_kind,
      binding_ref: attempt.binding_ref, started_at: attempt.updated_at, updated_at: attempt.updated_at,
      retry_reason: attempt.retry_reason, failure: attempt.failure ?? null, events: [], events_total: 0,
      events_truncated: false, changed_files: [], validation: null, live: null,
    }));
    const run = mockRuns.find((item) => item.task_id === link.task_id);
    const events = run ? [...(run.activity ?? run.events ?? [])] : [];
    const current = {
      index: earlier.length + 1, task_id: link.task_id, status: link.status,
      executor_kind: link.executor_kind ?? run?.executor_kind, binding_ref: link.binding_ref,
      started_at: run?.created_at, updated_at: run?.updated_at, retry_reason: "", failure: link.failure ?? null,
      events, events_total: run?.activity_total ?? events.length, events_truncated: (run?.activity_total ?? events.length) > events.length,
      changed_files: run?.changed_files ?? [], validation: null,
      live: run ? { state: typeof run.liveness === "object" ? String(run.liveness?.state ?? "") : String(run.liveness ?? ""),
        last_activity_at: run.last_activity_at, stage: String(run.stage ?? "") } : null,
    };
    return {
      plan_task_id: link.plan_task_id, title: link.title, status: link.status,
      functional_validation: link.functional_validation, publication: link.publication,
      publication_blocked: link.publication_blocked, attempts: [...earlier, current],
    };
  });
  return {
    goal: { id: goal.id, title: goal.title, objective: goal.objective, status: goal.status, repository: goal.repository },
    plan: goal.tasks.map((task) => ({ plan_task_id: task.id, title: task.title, role: "", instruction: "" })),
    steps,
  };
}

export async function fetchGoal(goalId: string, signal?: AbortSignal): Promise<PlatformGoal> {
  if (isMock()) return mockGoals.find((goal) => goal.id === goalId) ?? mockGoal;
  return request<PlatformGoal>(`/api/goals/${encodeURIComponent(goalId)}`, { signal });
}

/** Execution snapshot for the polled Home thread; never includes a quota forecast. */
export async function fetchGoalSnapshot(goalId: string, signal?: AbortSignal): Promise<PlatformGoal & { quota_fit: null }> {
  if (isMock()) {
    const goal = mockGoals.find((item) => item.id === goalId);
    if (!goal) throw new PlatformClientError(404, "goal not found", "not_found");
    return { ...goal, quota_fit: null };
  }
  return request<PlatformGoal & { quota_fit: null }>(`/api/goals/${encodeURIComponent(goalId)}/snapshot`, { signal });
}

export function submitGoalRevision(goal: Pick<PlatformGoal, "id" | "revision">, action: "amend" | "plan", input: object) {
  return request<PlatformGoal>(`/api/goals/${encodeURIComponent(goal.id)}/${action}`, {
    method: "POST", body: JSON.stringify({ ...input, expected_revision: goal.revision }),
  });
}

export async function createGoalDraftRecord(input: StartGoalInput, idempotencyKey: string): Promise<PlatformGoal> {
  if (isMock()) {
    const id = `goal-draft-${idempotencyKey}`;
    const existing = mockGoals.find((goal) => goal.id === id);
    if (existing) return existing;
    const timestamp = new Date().toISOString();
    const goal: PlatformGoal = {
      ...mockGoal, id, title: input.objective.slice(0, 48), objective: input.objective,
      repository: input.repository, status: "DRAFT", revision: 1,
      executor_kind: input.executorKind,
      orchestration_mode: input.teamMode ? "agent_team" : "single",
      binding_ref: input.executorKind !== "deterministic_fixture" ? input.bindingRef : "",
      spec_markdown: "", plan_markdown: "", tasks: [], acceptance_criteria: [],
      artifact_digest: "", task_links: [], window_id: "", created_at: timestamp, updated_at: timestamp,
    };
    mockGoals = [goal, ...mockGoals];
    return goal;
  }
  return request<PlatformGoal>("/api/goals", { method: "POST", body: JSON.stringify({
    objective: input.objective, repository: input.repository, idempotency_key: idempotencyKey,
    executor_kind: input.executorKind,
    orchestration_mode: input.teamMode ? "agent_team" : "single",
    binding_ref: input.executorKind !== "deterministic_fixture" ? input.bindingRef : "",
  }) });
}

export function __launchMockGoal(goalId: string) {
  const goal = mockGoals.find((entry) => entry.id === goalId);
  if (!goal) throw new PlatformClientError(404, "goal_not_found");
  if (!goal.task_links?.length) {
    goal.task_links = goal.tasks.map((task, index) => ({
      task_id: `${goal.id}-r${goal.revision}-${task.id}`, plan_task_id: task.id,
      title: task.title, status: index === 0 ? "RUNNING" : "QUEUED",
    }));
  }
  goal.status = "RUNNING";
  goal.window_id = mockWindow.id;
  materializeMockGoalRuns(goal);
}

export async function startGoal(input: StartGoalInput): Promise<PlatformGoal> {
  if (isMock()) {
    const timestamp = new Date().toISOString();
    const goal: PlatformGoal = {
      ...mockGoal,
      id: `goal-${Date.now()}`,
      title: input.objective.slice(0, 48),
      objective: input.objective,
      repository: input.repository,
      status: "RUNNING",
      revision: 1,
      executor_kind: input.executorKind,
      orchestration_mode: input.teamMode ? "agent_team" : "single",
      binding_ref: input.bindingRef,
      created_at: timestamp,
      updated_at: timestamp,
      task_links: mockGoal.task_links?.map((item, index) => ({
        ...item,
        task_id: `mock-task-${Date.now()}-${index}`,
        status: index === 0 ? "READY_FOR_REVIEW" : "QUEUED",
      })),
    };
    mockGoals = [goal, ...mockGoals];
    materializeMockGoalRuns(goal);
    return goal;
  }

  const template = await fetchApprovedPolicyIfConfigured();
  const checkerPlan = approvedCheckerPlan(template);
  const idempotencyKey = checkerPlan ? template!.goal_idempotency_key : `ui-goal-${crypto.randomUUID()}`;
  const created = await request<PlatformGoal>("/api/goals", {
    method: "POST",
    body: JSON.stringify({
      objective: input.objective,
      repository: input.repository,
      idempotency_key: idempotencyKey,
      executor_kind: checkerPlan || input.teamMode ? "opencode" : input.executorKind,
      orchestration_mode: checkerPlan ? "single" : input.teamMode ? "agent_team" : "single",
      binding_ref: checkerPlan || input.teamMode ? "" : input.executorKind !== "deterministic_fixture" ? input.bindingRef : "",
    }),
  });
  await request<PlatformGoal>(`/api/goals/${created.id}/plan`, {
    method: "POST", body: JSON.stringify({ ...checkerPlan, expected_revision: created.revision }),
  });
  await request<PlatformGoal>(`/api/goals/${created.id}/approve`, {
    method: "POST", body: JSON.stringify({ expected_revision: created.revision }),
  });
  const window = await ensureApprovedWindow(input.repository, { autonomyHours: input.autonomyHours, operationId: idempotencyKey });
  await request<PlatformGoal>(`/api/goals/${created.id}/launch`, {
    method: "POST", body: JSON.stringify({ expected_revision: created.revision, window_id: window.id }),
  });
  return fetchGoal(created.id);
}

export async function fetchInbox(): Promise<PlatformInboxItem[]> {
  if (isMock()) return mockInboxItems;
  const result = await request<{ items: PlatformInboxItem[] }>("/api/inbox");
  return result.items;
}

export async function captureInboxItem(input: { title?: string; objective: string; repository?: string }): Promise<PlatformInboxItem> {
  if (isMock()) {
    const timestamp = new Date().toISOString();
    const item: PlatformInboxItem = {
      id: `inbox-${crypto.randomUUID()}`,
      title: (input.title || input.objective).slice(0, 77),
      objective: input.objective,
      repository: input.repository || "dddd2024/Nerelan",
      status: "CAPTURED",
      promoted_goal_id: "",
      created_at: timestamp,
      updated_at: timestamp,
    };
    mockInboxItems = [item, ...mockInboxItems];
    return item;
  }
  return request<PlatformInboxItem>("/api/inbox", {
    method: "POST",
    body: JSON.stringify(input),
  });
}

export async function promoteInboxItem(itemId: string): Promise<{ item: PlatformInboxItem; goal: PlatformGoal }> {
  if (isMock()) {
    const item = mockInboxItems.find((entry) => entry.id === itemId);
    if (!item) throw new Error("未找到该收件条目，它可能已被移除。");
    if (item.status === "PROMOTED" && item.promoted_goal_id) {
      const goal = mockGoals.find((entry) => entry.id === item.promoted_goal_id) ?? mockGoal;
      return { item, goal };
    }
    if (item.status !== "CAPTURED") throw new Error("该条目当前不可晋升为目标。");
    const timestamp = new Date().toISOString();
    const goal: PlatformGoal = {
      ...mockGoal,
      id: `goal-inbox-${item.id}`,
      title: item.title,
      objective: item.objective,
      repository: item.repository,
      status: "DRAFT",
      revision: 1,
      executor_kind: "deterministic_fixture",
      orchestration_mode: "single",
      binding_ref: "",
      tasks: [],
      acceptance_criteria: [],
      spec_markdown: "",
      plan_markdown: "",
      artifact_digest: "",
      window_id: "",
      task_links: [],
      created_at: timestamp,
      updated_at: timestamp,
    };
    mockGoals = [goal, ...mockGoals];
    item.status = "PROMOTED";
    item.promoted_goal_id = goal.id;
    item.updated_at = timestamp;
    return { item, goal };
  }
  return request<{ item: PlatformInboxItem; goal: PlatformGoal }>(
    `/api/inbox/${encodeURIComponent(itemId)}/promote`,
    { method: "POST", body: JSON.stringify({}) },
  );
}

export async function dismissInboxItem(itemId: string): Promise<PlatformInboxItem> {
  if (isMock()) {
    const item = mockInboxItems.find((entry) => entry.id === itemId);
    if (!item) throw new Error("未找到该收件条目，它可能已被移除。");
    if (item.status !== "CAPTURED") throw new Error("该条目当前不可忽略。");
    item.status = "DISMISSED";
    item.updated_at = new Date().toISOString();
    return item;
  }
  return request<PlatformInboxItem>(`/api/inbox/${encodeURIComponent(itemId)}/dismiss`, {
    method: "POST",
    body: JSON.stringify({}),
  });
}

export async function fetchRoadmap(): Promise<PlatformRoadmapPhase[]> {
  if (isMock()) return mockRoadmapPhases;
  const result = await request<{ phases: PlatformRoadmapPhase[] }>("/api/roadmap");
  return result.phases;
}

export async function fetchRunsPage(options: HistoryPageOptions = {}): Promise<PlatformHistoryPage<PlatformAgentRun>> {
  if (isMock()) return mockHistoryPage("runs", mockRuns, (run) => run.task_id, options);
  const result = await request<{ runs: PlatformAgentRun[]; total?: number; next_cursor?: string | null }>(historyPath("/api/runs", options));
  return historyPage(result.runs, result.total, result.next_cursor);
}

export async function fetchRuns(): Promise<PlatformAgentRun[]> {
  if (isMock()) return mockRuns.map((run) => ({ ...run }));
  const result = await request<{ runs: PlatformAgentRun[] }>("/api/runs");
  return result.runs;
}

export async function fetchRun(taskId: string): Promise<PlatformAgentRunDetail> {
  if (isMock()) {
    const run = mockRuns.find((entry) => entry.task_id === taskId) ?? mockRuns[0];
    return {
      ...run,
      events: run.events ?? [],
      changed_files: run.changed_files ?? [],
    };
  }
  return request<PlatformAgentRunDetail>(`/api/runs/${encodeURIComponent(taskId)}`);
}

export interface QuickStartDraftInput {
  text: string;
  repository: string;
  preset?: string;
}

export interface QuickStartDraftGoal {
  id: string;
  title: string;
  status: string;
  tasks: Array<Record<string, unknown>>;
  publishes_draft_pr: boolean;
}

export interface QuickStartWindowRequest {
  continuous?: boolean;
  goal_ids: string[];
  hours: number;
  max_tasks: number;
  max_concurrent: number;
  max_retries: number;
  capabilities: string[];
  max_token_units: number;
  max_cost_micro_units: number;
}

export interface QuickStartDraftResult {
  goals: QuickStartDraftGoal[];
  preset: string;
  presets: Record<string, Record<string, number>>;
  request: QuickStartWindowRequest;
}

export async function draftQuickStart({ text, repository, preset = "" }: QuickStartDraftInput): Promise<QuickStartDraftResult> {
  return request<QuickStartDraftResult>("/api/quick-start/draft", {
    method: "POST",
    body: JSON.stringify({ text, repository, preset }),
  });
}

export interface OwnerWindowPreflightCheck {
  check: string;
  ok: boolean;
  reason: string;
  detail: string;
}

export interface OwnerWindowPreflightScope {
  repository: string;
  base_sha: string;
  /** The host checked a local research source; the Goal cannot publish to GitHub. */
  research_local_only?: boolean;
  /** The goals at the revisions the card digest covers. */
  goals: Array<{ id: string; revision?: number; objective: string; mode: string; tasks: Array<{ id: string | null; title: string | null }> }>;
  /** Every binding Start authorizes for the window (routing may move between them). */
  pool: Array<{ binding: string; executor: string; model: string; cost: string; weekly_paced?: boolean }>;
  /** Bindings not offered, with the reason. */
  pool_skipped: string[];
  envelope: Record<string, unknown>;
  paid_api: unknown;
}

export interface OwnerWindowPreflightResult {
  ok: boolean;
  checks: OwnerWindowPreflightCheck[];
  /** Not refusals: what the window would do that the Owner may not expect. */
  warnings?: Array<{ warning: string; goal_id?: string; detail?: string }>;
  preview: string[];
  scope: OwnerWindowPreflightScope | null;
  card_digest?: string;
  confirmation?: string;
}

export interface OwnerWindowPreflightRequest {
  once?: boolean;
  continuous?: boolean;
  /** Open a run beside the active continuous runs instead of joining one. */
  separate_run?: boolean;
  goal_ids: string[];
  hours: number;
  max_tasks: number;
  max_concurrent: number;
  max_retries: number;
  capabilities: string[];
  max_token_units?: number;
  max_cost_micro_units?: number;
}

export interface OwnerWindowPreset {
  label?: string;
  hours: number;
  max_concurrent: number;
  max_retries: number;
  max_token_units: number;
}

/** POST /api/owner-window/request: the presets and the request one gives (read-only). */
export interface OwnerWindowCard {
  preset: string;
  presets: Record<string, OwnerWindowPreset>;
  request: OwnerWindowPreflightRequest & { max_token_units: number; max_cost_micro_units: number };
  confirmation: "ui" | "terminal";
}

const MOCK_PRESETS: Record<string, OwnerWindowPreset> = {
  continuous: { label: "持续运行", hours: 0, max_concurrent: 3, max_retries: 2, max_token_units: 0 },
  trial: { label: "试跑", hours: 2, max_concurrent: 1, max_retries: 1, max_token_units: 300_000 },
  day: { label: "一天", hours: 24, max_concurrent: 1, max_retries: 2, max_token_units: 2_000_000 },
  week: { label: "一周", hours: 168, max_concurrent: 2, max_retries: 2, max_token_units: 10_000_000 },
};

export async function fetchOwnerWindowCard(goalIds: string[], preset = ""): Promise<OwnerWindowCard> {
  if (isMock()) {
    const single = goalIds.length === 1 ? mockGoals.find((goal) => goal.id === goalIds[0]) : undefined;
    const once = single?.tasks.length === 1 && (single.tasks[0].capability ?? "execute_task") === "execute_task";
    const presets: Record<string, OwnerWindowPreset> = once ? {
      once: { label: "只做这一次", hours: 2, max_concurrent: 1, max_retries: 0, max_token_units: 0 },
      ...MOCK_PRESETS,
    } : MOCK_PRESETS;
    const chosen = preset || (once ? "once" : "continuous");
    const values = presets[chosen];
    if (!values) throw new PlatformClientError(409, "owner_window_preset_invalid");
    const tasks = goalIds.reduce((sum, id) => sum + (mockGoals.find((goal) => goal.id === id)?.tasks.length ?? 0), 0);
    return { preset: chosen, presets, confirmation: "ui", request: {
      ...(chosen === "once" ? { once: true } : {}),
      goal_ids: goalIds, hours: values.hours, max_tasks: chosen === "continuous" ? 0 : Math.max(tasks, 1) * (1 + values.max_retries),
      ...(chosen === "continuous" ? { continuous: true } : {}),
      max_concurrent: values.max_concurrent, max_retries: values.max_retries,
      capabilities: chosen === "once" ? ["execute_task", "validate_task"] : [
        "execute_task", "resume_task", "reconcile_task", "validate_task", "open_draft_pr",
        ...(chosen === "continuous" ? ["land_reviewed_pr"] : []),
      ],
      max_token_units: values.max_token_units, max_cost_micro_units: 0,
    } };
  }
  return request<OwnerWindowCard>("/api/owner-window/request", {
    method: "POST",
    body: JSON.stringify({ goal_ids: goalIds, preset }),
  });
}

/**
 * Start on the confirmation card (Owner decision 2026-11-09): the host rereads the
 * scope, compares it with ``cardDigest`` from the preflight the Owner saw, and
 * activates in one transaction, or refuses with ``owner_window_scope_changed``.
 */
export async function activateOwnerWindow(activation: OwnerWindowPreflightRequest, cardDigest: string): Promise<PlatformWindow> {
  if (isMock()) {
    for (const goalId of activation.goal_ids) {
      const goal = mockGoals.find((entry) => entry.id === goalId);
      if (!goal || goal.status !== "PLANNED") throw new PlatformClientError(409, `owner_window_goal_not_admissible:${goalId}`);
    }
    activation.goal_ids.forEach((goalId) => __launchMockGoal(goalId));
    mockWindow.continuous = activation.continuous ?? false;
    mockWindow.expires_at = activation.continuous ? "" : new Date(Date.now() + activation.hours * 3_600_000).toISOString();
    mockWindow.max_tasks = activation.max_tasks;
    mockWindow.max_token_units = activation.max_token_units ?? 0;
    return { ...mockWindow };
  }
  return request<PlatformWindow>("/api/owner-window/activate", {
    method: "POST",
    body: JSON.stringify({ ...activation, card_digest: cardDigest }),
  });
}

export async function preflightOwnerWindow(preflightRequest: OwnerWindowPreflightRequest): Promise<OwnerWindowPreflightResult> {
  if (isMock()) {
    const goals = preflightRequest.goal_ids.map((id) => mockGoals.find((goal) => goal.id === id));
    const admissible = goals.every((goal) => goal?.status === "PLANNED");
    return {
      ok: admissible,
      checks: [{ check: "goals", ok: admissible, reason: admissible ? "" : "owner_window_goal_not_admissible", detail: "" }],
      preview: goals.flatMap((goal) => goal?.tasks.map((task) => `- ${goal.id} ${task.id}: free (token-sensenova/glm-5.2, mock_route)`) ?? []),
      scope: admissible ? {
        repository: goals[0]?.repository ?? "", base_sha: "",
        goals: goals.flatMap((goal) => goal ? [{ id: goal.id, revision: goal.revision, objective: goal.objective,
          mode: goal.orchestration_mode ?? "", tasks: goal.tasks.map((task) => ({ id: task.id, title: task.title }))}] : []),
        pool: [{ binding: "token-sensenova-glm-5.2", executor: "opencode", model: "token-sensenova/glm-5.2", cost: "free" }],
        pool_skipped: [], envelope: {}, paid_api: "excluded",
      } : null,
      card_digest: "0".repeat(64),
      confirmation: "ui",
    };
  }
  return request<OwnerWindowPreflightResult>("/api/owner-window/preflight", {
    method: "POST",
    body: JSON.stringify(preflightRequest),
  });
}

export async function cancelRun(taskId: string): Promise<PlatformRunCancelResult> {
  if (isMock()) {
    const run = mockRuns.find((entry) => entry.task_id === taskId);
    if (!run) throw new PlatformClientError(404, "run_not_found");
    const cancel = run.controls?.cancel;
    if (cancel?.availability === "ALREADY_APPLIED") return { status: "ALREADY_APPLIED" };
    if (cancel?.availability !== "AVAILABLE") {
      throw new PlatformClientError(409, "queue_cancel_unavailable");
    }
    run.status = "CANCELLED";
    run.state = "CANCELLED";
    run.updated_at = new Date().toISOString();
    run.liveness = "TERMINAL";
    run.controls = {
      cancel: {
        action: "CANCEL",
        scope: "QUEUE_ONLY",
        availability: "ALREADY_APPLIED",
        reason_code: "ALREADY_CANCELLED",
      },
    };
    const event: PlatformRunActivityEvent = {
      id: `${taskId}-queue-cancelled`,
      task_id: taskId,
      timestamp: run.updated_at,
      category: "CHECKPOINT",
      title: "排队任务已取消",
      description: "尚未获取执行权的排队任务已取消。",
      status: "COMPLETED",
      stage: "PLAN",
    };
    run.events = [event];
    run.activity = [event];
    run.activity_total = 1;
    return { status: "APPLIED" };
  }
  return request<PlatformRunCancelResult>(`/api/runs/${encodeURIComponent(taskId)}/cancel`, {
    method: "POST",
    body: "{}",
  });
}
