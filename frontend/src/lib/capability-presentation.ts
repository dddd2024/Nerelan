/**
 * Capability evidence presentation (#1269, deliverable E).
 *
 * The Owner reported that the UI still implied "internal model ratings" based
 * on model names. Two rules follow from the host's own contract and are
 * enforced here:
 *
 * 1. A tier or ability claim may only come from a *measurement*. Until the
 *    calibrated per-kind table (#1248) exists, the UI shows the host's raw
 *    outcome counts and labels them `prior/unproven`. It never derives a tier
 *    from a model-name substring.
 * 2. A model is identified by its exact id (optionally without its provider
 *    namespace). `exactModelEntry` refuses every fuzzy match, so a table for
 *    `gpt-6.1-sol` can never be read as evidence for `gpt-6.1-sol-preview`.
 */
import type { BindingObservation } from "@/lib/resources";

export type CapabilityEvidenceKind = "measured" | "prior" | "unproven";

/**
 * The host needs three completed attempts in a bucket before it treats that
 * bucket as demonstrated (`model_router.MIN_SAMPLES`). Below that the sample
 * is real but not yet evidence.
 */
export const MIN_MEASURED_SAMPLES = 3;

export interface CapabilityEvidence {
  kind: CapabilityEvidenceKind;
  /** The short label shown next to a model. */
  label: string;
  /** One sentence saying what the label means. */
  detail: string;
  /** How many observations the label rests on. */
  samples: number;
  /** How many of those observations completed. */
  completions: number;
}

export const EVIDENCE_LABELS: Record<CapabilityEvidenceKind, string> = {
  measured: "已观测",
  prior: "先验（未验证）",
  unproven: "未验证",
};

/**
 * Classify one binding's evidence from the host's outcome observation.
 *
 * A null observation means the host has no record for this binding at all:
 * that is `unproven`, not "zero" and not "weak".
 */
export function classifyEvidence(
  observation: BindingObservation | null | undefined,
): CapabilityEvidence {
  const attempts = observation?.attempts ?? 0;
  const completions = observation?.ok ?? 0;
  if (!observation || attempts === 0) {
    return {
      kind: "unproven",
      label: EVIDENCE_LABELS.unproven,
      detail: "主机还没有观测到这个绑定的任何执行结果，这里不做任何能力判断。",
      samples: 0,
      completions: 0,
    };
  }
  if (attempts < MIN_MEASURED_SAMPLES) {
    return {
      kind: "prior",
      label: EVIDENCE_LABELS.prior,
      detail: `已有 ${attempts} 次观测，少于 ${MIN_MEASURED_SAMPLES} 次的判定门槛，先按先验对待。`,
      samples: attempts,
      completions,
    };
  }
  return {
    kind: "measured",
    label: EVIDENCE_LABELS.measured,
    detail: `${attempts} 次执行中有 ${completions} 次完成。这是原始结果计数，不是按类型的分级。`,
    samples: attempts,
    completions,
  };
}

/**
 * Look up a table entry by exact model id.
 *
 * Only the full id and the id without its provider namespace match. A table
 * that names one model never answers for another, and two entries that both
 * match are ambiguous and decide nothing.
 */
export function exactModelEntry<T>(
  table: Record<string, T> | null | undefined,
  modelId: string,
): T | null {
  if (!table || !modelId) return null;
  const direct = table[modelId];
  if (direct !== undefined) return direct;
  const bare = modelId.includes("/") ? modelId.slice(modelId.lastIndexOf("/") + 1) : modelId;
  const bareEntry = table[bare];
  return bareEntry === undefined ? null : bareEntry;
}

/**
 * Whether a table entry may be used as evidence for a model.
 *
 * Only an exact id qualifies. This is the frontend's guard against the
 * substring-based ratings the Owner reported.
 */
export function hasExactEvidence(
  table: Record<string, unknown> | null | undefined,
  modelId: string,
): boolean {
  return exactModelEntry(table, modelId) !== null;
}