/**
 * Nerelan frontend domain types
 *
 * Adapted from OpenHands 1.8.0 permission/policy concepts. These types are
 * fixture-driven UI types only. They do NOT call any real API and do NOT
 * authorize any operation. Real authorization is enforced server-side.
 */

// ---------------------------------------------------------------------------
// Risk & Run state
// ---------------------------------------------------------------------------

export type RiskTier = "R0" | "R1" | "R2" | "R3" | "UNKNOWN";

export type RunState =
  | "READY_FOR_HUMAN"
  | "RUNNING"
  | "QUEUED"
  | "NOT_DISPATCHED"
  | "INTERRUPTED"
  | "CANCELLED"
  | "QUOTA_WAIT"
  | "BLOCKED_EXTERNAL"
  | "REWORK_REQUIRED"
  | "FAILED_TERMINAL"
  | "WAITING_FOR_OWNER";

// ---------------------------------------------------------------------------
// Activity stream
// ---------------------------------------------------------------------------

export type ActivityEventType =
  | "DISCOVERED"
  | "VALIDATED"
  | "WORKSPACE_READY"
  | "EXECUTOR_RUNNING"
  | "EXECUTOR_PROGRESS"
  | "EXECUTOR_COMPLETED"
  | "EXECUTOR_FINISHED"
  | "LOCAL_VALIDATED"
  | "LINE_ENDINGS_NORMALIZED"
  | "COMMITTED"
  | "PUSHED"
  | "DRAFT_PR_OPEN"
  | "WORKFLOWS_OBSERVED"
  | "READY_FOR_HUMAN"
  | "MODEL_SELECTED"
  | "MODEL_REFUSED"
  | "MODEL_SELECTION_FAILED"
  | "MODEL_UNAVAILABLE"
  | "QUEUE_CANCELLED"
  | "DESKTOP_STOP_REQUESTED"
  | "UNKNOWN";

export interface ActivityEvent {
  id: string;
  type: ActivityEventType;
  /** Original event code when this client does not recognize it. */
  sourceType?: string;
  timestamp: string;
  title: string;
  description: string;
  rawLog?: string;
  expanded: boolean;
}

// ---------------------------------------------------------------------------
// Changes
// ---------------------------------------------------------------------------

export type FileStatus = "added" | "modified" | "deleted" | "renamed";

export interface ChangedFile {
  path: string;
  status: FileStatus;
  additions: number;
  deletions: number;
  diff: string;
}

// ---------------------------------------------------------------------------
// Evidence
// ---------------------------------------------------------------------------

export type EvidenceStatus = "pass" | "fail" | "pending" | "info";

export interface EvidenceItem {
  id: string;
  category: string;
  label: string;
  value: string;
  status: EvidenceStatus;
  detail?: string;
  rawJson?: string;
}

// ---------------------------------------------------------------------------
// Task
// ---------------------------------------------------------------------------

export type AuthorityStatus =
  | "APPROVED"
  | "CANDIDATE"
  | "EXPIRED"
  | "MISSING"
  | "REVOKED";

export type TestStatus = "PASS" | "FAIL" | "PENDING" | "RUNNING";

export type WorkflowStatus =
  | "SUCCESS"
  | "FAILURE"
  | "PENDING"
  | "RUNNING"
  | "NEUTRALIZED"
  | "UNKNOWN";

export interface DraftPr {
  number: number;
  title: string;
  url: string;
  headSha: string;
  baseSha: string;
  draft: boolean;
  state: "open" | "closed" | "merged";
}

export interface Task {
  id: string;
  title: string;
  issueNumber: number | null;
  state: RunState;
  riskTier: RiskTier;
  updatedAt: string;
  blocker?: string;
  nextAction?: string;
  permissionProfile: PermissionMode;
  modelProfileId?: string;
  bindingRef?: string;
  draftPr?: DraftPr;
  branch: string;
  activity: ActivityEvent[];
  changes: ChangedFile[];
  evidence: EvidenceItem[];
  authorityStatus: AuthorityStatus;
  testStatus: TestStatus;
  workflowStatus: WorkflowStatus;
  executor?: string;
  repository?: string;
  /** A checked local save in the task list. It does not change execution status. */
  savedCommit?: string;
  /** Backend Task status (e.g. READY_FOR_REVIEW), distinct from the display state. */
  backendStatus?: string;
  goalId?: string;
  windowId?: string;
  hasLocalDraft?: boolean;
  draftCapture?: "captured_empty" | "captured_partial" | "unknown";
  desktopStop?: "available" | "stopping";
  executionId?: string;
  failureClassification?: string;
  validationCommandId?: string;
  validationExitCode?: number;
  functionalValidation?: FunctionalValidation;
}

export type FunctionalCheckProfile = "python_pytest" | "npm_test";

export interface FunctionalCheckInput {
  profile_id: FunctionalCheckProfile;
  working_directory: string;
  /** pytest only: test paths relative to working_directory, so the check runs just these. */
  targets?: string[];
}

export interface FunctionalCheckResult extends FunctionalCheckInput {
  exit_code?: number;
  timed_out?: boolean;
  duration_ms?: number;
  output_digest?: string;
  output_bytes?: number;
  output_truncated?: boolean;
  test_report?: {
    format: "junit" | "tap";
    tests: number;
    passed: number;
    failed: number;
    skipped: number;
    accepted: boolean;
  };
}

/** Safe host projection; the browser never creates or verifies execution receipts. */
export interface FunctionalValidation {
  status: "VERIFIED" | "UNVERIFIED" | "FAILED" | "FIXTURE_VERIFIED";
  verified: boolean;
  contract_digest?: string;
  result_digest?: string;
  run_id?: string;
  lease_epoch?: number;
  base_commit?: string;
  head?: string;
  tree?: string;
  reason?: string;
  checks?: FunctionalCheckResult[];
  artifact_input?: {
    plan_task_id: string; task_id: string; execution_id: string;
    commit: string; tree: string; result_digest: string; binding_digest: string;
  };
}

// ---------------------------------------------------------------------------
// Permission policy contract
// ---------------------------------------------------------------------------

export type PermissionMode =
  | "ASK_FOR_APPROVAL"
  | "CONTROLLER_REVIEW"
  | "OWNER_CONTROL"
  | "CUSTOM";

export interface FilesystemScope {
  allowedPaths: string[];
  writablePaths: string[];
  tempDir?: string;
}

export interface NetworkScope {
  allowedDomains: string[];
  allowWrite: boolean;
}

export interface ShellScope {
  allowedCommands: string[];
  deniedCommands: string[];
}

export type SecretsAccess = "none" | "masked" | "raw_values";

export interface SecretsScope {
  access: SecretsAccess;
  allowedKeys: string[];
}

export interface WorkerApprovalScope {
  required: boolean;
  approvers: string[];
}

export interface ResourceAccess {
  filesystem: FilesystemScope;
  network: NetworkScope;
  shell: ShellScope;
  secrets: SecretsScope;
  workerApproval: WorkerApprovalScope;
}

export type GithubCapability =
  | "read_repository"
  | "create_issue"
  | "update_issue"
  | "create_branch"
  | "push_task_branch"
  | "open_draft_pr"
  | "mark_ready"
  | "request_review"
  | "merge_pr"
  | "delete_merged_branch"
  | "push_main";

export type PublicationCapability =
  | "create_tag"
  | "create_github_release"
  | "publish_package"
  | "publish_container"
  | "deploy_preview"
  | "deploy_staging"
  | "deploy_production"
  | "rollback_deployment";

export type MergeMethod = "merge" | "squash" | "rebase";

export interface MergePolicy {
  allowedRepositories: string[];
  allowedBaseBranches: string[];
  requiredChecks: string[];
  allowedMergeMethods: MergeMethod[];
  requireExactHead: boolean;
}

export interface PublicationPolicy {
  allowedArtifactOrPackage: string[];
  allowedRegistry: string[];
  allowedRepository: string[];
  allowedEnvironment: string[];
  rollbackStrategy?: string;
}

export type StopConditionScope = "task" | "window";

export type StopCondition =
  | "max_prs_opened"
  | "max_merges_to_main"
  | "max_releases_created"
  | "max_deploys_to_environment"
  | "budget_exhausted"
  | "window_expired"
  | "manual_stop"
  | "blocking_review_thread"
  | "ci_failure_on_head"
  | "main_drift_detected"
  | "authority_revoked";

export interface StopConditionRule {
  type: StopCondition;
  scope: StopConditionScope;
  limit?: number;
}

export interface AutonomousWindow {
  enabled: boolean;
  startsAt: string;
  expiresAt: string;
  maxPrsOpened: number;
  maxMergesToMain: number;
  maxReleasesCreated: number;
  maxDeploysToEnvironment: number;
  stopConditions: StopConditionRule[];
}

export interface Budgets {
  maxPrsOpened: number;
  maxMergesToMain: number;
  maxReleasesCreated: number;
  maxDeploysToEnvironment: number;
}

export interface PolicyContract {
  mode: PermissionMode;
  repository: string;
  resourceAccess: ResourceAccess;
  githubCapabilities: GithubCapability[];
  publicationCapabilities: PublicationCapability[];
  publicationPolicy: PublicationPolicy;
  mergePolicy: MergePolicy;
  autonomousWindow: AutonomousWindow;
  budgets: Budgets;
}

// ---------------------------------------------------------------------------
// Platform P0 read models (Issue #265 / #260)
// ---------------------------------------------------------------------------

export type InboxItemStatus = "CAPTURED" | "PROMOTED" | "DISMISSED";

export interface InboxItem {
  id: string;
  title: string;
  objective: string;
  repository: string;
  status: InboxItemStatus;
  promoted_goal_id: string;
  created_at: string;
  updated_at: string;
}

export type RoadmapPhaseStatus = "PLANNED" | "RUNNING" | "BLOCKED" | "COMPLETED";

export interface RoadmapPhaseGoal {
  id: string;
  title: string;
  status: string;
  repository: string;
  updated_at: string;
}

export interface RoadmapPhase {
  id: string;
  title: string;
  position: number;
  description: string;
  derived_status: RoadmapPhaseStatus;
  goals: RoadmapPhaseGoal[];
  created_at: string;
  updated_at: string;
}

export interface AgentRunPublication {
  status: string;
  branch: string;
  pr_number: number;
  pr_url: string;
  commit_sha: string;
}

export interface AgentRunEvent {
  id: string;
  task_id: string;
  type: string;
  timestamp: string;
  title: string;
  description: string;
}

export interface AgentRun {
  task_id: string;
  title: string;
  repository: string;
  status: string;
  state: RunState;
  executor_kind: string;
  orchestration_mode: string;
  created_at: string;
  updated_at: string;
  failure_classification: string;
  goal_id: string;
  goal_title: string;
  publication: AgentRunPublication | null;
}
