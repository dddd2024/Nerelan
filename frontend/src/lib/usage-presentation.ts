import type { PlatformUsageSummary, PlatformUsageRole } from "@/lib/platform-client";

/**
 * Truthful presentation model for a run's usage summary.
 *
 * The backend contract (run_store.usage_summary) is:
 *  - status is USAGE_UNKNOWN when there are no observations OR any unknown
 *    observation, otherwise OBSERVED;
 *  - numeric totals retain measured OBSERVED and PARTIAL counters; UNKNOWN
 *    observations carry no metrics and never contribute to totals.
 *
 * Token presentation follows observation counts; cost coverage is independent.
 * Legacy positive costs remain a known subtotal, but missing coverage cannot
 * establish a confirmed zero. This does not alter enforcement.
 */
export type UsagePresentationKind =
  | "observed"
  | "observed-zero"
  | "no-observations"
  | "all-unknown"
  | "partial";

export type UsageRoleKind =
  | "observed"
  | "observed-zero"
  | "no-observations"
  | "all-unknown"
  | "partial";

export interface UsageRolePresentation {
  role: string;
  kind: UsageRoleKind;
  total_token_units: number;
  cost_micro_units: number;
  observation_count: number;
  unknown_observation_count: number;
}

export interface UsagePresentation {
  kind: UsagePresentationKind;
  cost_coverage: "observed" | "partial" | "unknown";
  observation_count: number;
  unknown_observation_count: number;
  total_token_units: number;
  cost_micro_units: number;
  /** Token counts and monetary coverage can be incomplete independently. */
  show_tokens: boolean;
  show_totals: boolean;
  per_role: UsageRolePresentation[];
}

function roleTokenTotal(role: PlatformUsageRole): number {
  return (
    role.input_units +
    role.output_units +
    role.reasoning_units +
    role.cache_read_units +
    role.cache_write_units
  );
}

function deriveRoleKind(role: PlatformUsageRole): UsageRoleKind {
  // A role with zero observations has no observed value at all; it must never
  // be labelled "observed-zero" (which means: observed, and the value is 0).
  if (role.observation_count === 0) return "no-observations";
  if (role.unknown_observation_count === role.observation_count && roleTokenTotal(role) === 0) {
    return "all-unknown";
  }
  if (role.unknown_observation_count > 0) return "partial";
  if (roleTokenTotal(role) === 0 && role.cost_micro_units === 0) {
    return "observed-zero";
  }
  return "observed";
}

export function deriveUsagePresentation(
  usage: PlatformUsageSummary,
): UsagePresentation {
  const {
    observation_count,
    unknown_observation_count,
    total_token_units,
    cost_micro_units,
    per_role,
  } = usage;
  // The host counts both PARTIAL and UNKNOWN rows as incomplete. Only
  // PARTIAL can contribute a positive subtotal when no row is complete.
  const noneComplete = unknown_observation_count === observation_count;
  const showTokens = observation_count > 0 && (!noneComplete || total_token_units > 0);
  const cost_coverage = observation_count === 0 || (noneComplete && !(cost_micro_units > 0))
    ? "unknown"
    : usage.cost_coverage ?? (cost_micro_units > 0 ? "partial" : "unknown");

  let kind: UsagePresentationKind;
  if (observation_count === 0) {
    kind = "no-observations";
  } else if (!showTokens && cost_coverage === "unknown") {
    kind = "all-unknown";
  } else if (unknown_observation_count > 0) {
    kind = "partial";
  } else if (total_token_units === 0 && cost_micro_units === 0) {
    kind = "observed-zero";
  } else {
    kind = "observed";
  }

  return {
    kind,
    cost_coverage,
    observation_count,
    unknown_observation_count,
    total_token_units,
    cost_micro_units,
    show_tokens: showTokens,
    show_totals: showTokens || cost_coverage !== "unknown",
    per_role: per_role.map((role) => ({
      role: role.role,
      kind: deriveRoleKind(role),
      total_token_units: roleTokenTotal(role),
      cost_micro_units: role.cost_micro_units,
      observation_count: role.observation_count,
      unknown_observation_count: role.unknown_observation_count,
    })),
  };
}
