/**
 * Task routing contract (#1269).
 *
 * The host has exactly one path that routes a model per task: the agent-team
 * Goal (`orchestration_mode = "agent_team"`, no pinned binding). The single
 * Task endpoint (`POST /api/tasks`) dispatches on `executor_kind` and a pinned
 * `binding_ref`; it never consults the router. This module therefore keeps the
 * two paths apart in the type system so the UI cannot present a pinned Task as
 * "automatic" routing, and so an automatic request always names the backend
 * path that really routes.
 *
 * Nothing here reads a binding, chooses a model, or invents usage: it only
 * states which path the caller must use.
 */
import type { PermissionMode, PolicyContract } from "@/types";

/** The only Goal orchestration mode whose steps route by task traits (#1244). */
export const AUTO_ROUTING_ORCHESTRATION_MODE = "agent_team" as const;

/** The executor the agent-team path dispatches through. */
export const AUTO_ROUTING_EXECUTOR = "opencode" as const;

/** Default autonomy window length for an automatic request, in hours. */
export const DEFAULT_AUTONOMY_HOURS = 2;

export type TaskRoutingMode = "auto" | "manual";

export type TaskExecutorKind =
  | "deterministic_fixture"
  | "opencode"
  | "codex"
  | "claude_code";

/**
 * An automatic request. It carries no binding on purpose: the host picks one
 * per step and records it in the run as `MODEL_SELECTED`.
 */
export interface AutoRoutedSubmission {
  routingMode: "auto";
  title: string;
  /** The goal text the planner reads. */
  objective: string;
  /** `owner/name`, the repository the work happens in. */
  repository: string;
  permissionProfile: PermissionMode;
  policy: PolicyContract;
  idempotencyKey: string;
}

/**
 * A deliberate manual pin. The caller names the executor and (for every
 * model-backed executor) the binding; the host does not re-route it.
 */
export interface ManualRoutedSubmission {
  routingMode: "manual";
  title: string;
  executorKind: TaskExecutorKind;
  bindingRef?: string;
  repository?: string;
  permissionProfile: PermissionMode;
  policy: PolicyContract;
  idempotencyKey: string;
}

export type NewTaskSubmission = AutoRoutedSubmission | ManualRoutedSubmission;

/**
 * The Goal input an automatic submission must be started with.
 *
 * `bindingRef` stays empty on purpose: an empty binding is what tells the
 * agent-team Goal to route each step, instead of pinning the whole Goal to
 * one model.
 */
export interface AutoRoutedGoalInput {
  objective: string;
  repository: string;
  executorKind: typeof AUTO_ROUTING_EXECUTOR;
  bindingRef: "";
  autonomyHours: number;
  teamMode: true;
  operationId: string;
}

export function isAutoRouted(
  submission: NewTaskSubmission,
): submission is AutoRoutedSubmission {
  return submission.routingMode === "auto";
}

/**
 * The Goal input for an automatic submission.
 *
 * The operation id is the caller's idempotency key, so a retried submit does
 * not create a second Goal.
 */
export function autoRoutedGoalInput(
  submission: AutoRoutedSubmission,
  autonomyHours: number = DEFAULT_AUTONOMY_HOURS,
): AutoRoutedGoalInput {
  return {
    objective: submission.objective,
    repository: submission.repository,
    executorKind: AUTO_ROUTING_EXECUTOR,
    bindingRef: "",
    autonomyHours,
    teamMode: true,
    operationId: submission.idempotencyKey,
  };
}

/**
 * The objective an automatic request sends to the planner.
 *
 * The goal text wins when the Owner wrote one; otherwise the title is the
 * objective. It is never empty: the planner has nothing to plan without it.
 */
export function autoRouteObjective(
  title: string,
  objective: string,
): string {
  const text = objective.trim();
  return text.length > 0 ? text : title.trim();
}

/** The objective length the host planner requires before it plans a Goal. */
export const MIN_AUTO_ROUTE_OBJECTIVE_LENGTH = 8;

/** Whether an automatic request carries enough intent for the planner. */
export function autoRouteIsReady(
  title: string,
  objective: string,
  repository: string,
): boolean {
  const text = autoRouteObjective(title, objective);
  return (
    text.length >= MIN_AUTO_ROUTE_OBJECTIVE_LENGTH &&
    repository.includes("/")
  );
}

/**
 * A manual pin needs a binding for every model-backed executor. The fixture
 * executor runs without one.
 */
export function manualRouteNeedsBinding(executorKind: TaskExecutorKind): boolean {
  return executorKind !== "deterministic_fixture";
}

/**
 * The repository a manual request targets: the native CLI executors take
 * `owner/name`, OpenCode takes the repository URL.
 */
export function manualRouteRepository(
  executorKind: TaskExecutorKind,
  selectedRepositoryUrl: string,
  selectedRepositoryFullName: string | undefined,
): string | undefined {
  if (executorKind === "codex" || executorKind === "claude_code") {
    return selectedRepositoryFullName;
  }
  if (executorKind === "opencode") {
    return selectedRepositoryUrl;
  }
  return undefined;
}
