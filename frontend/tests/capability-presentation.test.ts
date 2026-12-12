import { describe, expect, it } from "vitest";
import {
  EVIDENCE_LABELS,
  MIN_MEASURED_SAMPLES,
  classifyEvidence,
  exactModelEntry,
  hasExactEvidence,
} from "@/lib/capability-presentation";

describe("capability evidence", () => {
  it("says unproven when the host observed nothing at all", () => {
    const evidence = classifyEvidence(null);

    expect(evidence.kind).toBe("unproven");
    expect(evidence.label).toBe(EVIDENCE_LABELS.unproven);
    expect(evidence.samples).toBe(0);
    expect(evidence.detail).toContain("不做任何能力判断");
  });

  it("says unproven when the host has a record with no attempt", () => {
    const evidence = classifyEvidence({
      attempts: 0,
      ok: 0,
      failed: 0,
      timeouts: 0,
      rateLimited: 0,
      successRate: null,
      provenance: null,
    });

    expect(evidence.kind).toBe("unproven");
    expect(evidence.samples).toBe(0);
  });

  it("keeps a small sample as a prior instead of a measurement", () => {
    const evidence = classifyEvidence({
      attempts: 2,
      ok: 2,
      failed: 0,
      timeouts: 0,
      rateLimited: 0,
      successRate: 1,
      provenance: "run-outcome",
    });

    expect(evidence.kind).toBe("prior");
    expect(evidence.label).toBe(EVIDENCE_LABELS.prior);
    expect(evidence.samples).toBe(2);
    expect(evidence.detail).toContain(String(MIN_MEASURED_SAMPLES));
  });

  it("reports the raw outcome count once the sample is big enough", () => {
    const evidence = classifyEvidence({
      attempts: 5,
      ok: 4,
      failed: 1,
      timeouts: 0,
      rateLimited: 0,
      successRate: 0.8,
      provenance: "run-outcome",
    });

    expect(evidence.kind).toBe("measured");
    expect(evidence.samples).toBe(5);
    expect(evidence.completions).toBe(4);
    expect(evidence.detail).toContain("不是按类型的分级");
  });

  it("never derives a tier from the model name", () => {
    const evidence = classifyEvidence({
      attempts: 40,
      ok: 40,
      failed: 0,
      timeouts: 0,
      rateLimited: 0,
      successRate: 1,
      provenance: "run-outcome",
    });

    expect(evidence.kind).toBe("measured");
    expect(evidence.label).not.toMatch(/tier|等级|级别/);
  });
});

describe("exact model identity", () => {
  it("matches the full id and the id without its provider namespace", () => {
    const table = { "gpt-6.1-sol": { tier: 1 } };

    expect(exactModelEntry(table, "gpt-6.1-sol")).toEqual({ tier: 1 });
    expect(exactModelEntry(table, "openai/gpt-6.1-sol")).toEqual({ tier: 1 });
  });

  it("refuses a substring match", () => {
    const table = { "gpt-6.1-sol": { tier: 1 } };

    expect(exactModelEntry(table, "gpt-6.1-sol-preview")).toBeNull();
    expect(exactModelEntry(table, "gpt-6.1")).toBeNull();
    expect(exactModelEntry(table, "my-gpt-6.1-sol")).toBeNull();
  });

  it("refuses when no table or no model is given", () => {
    expect(exactModelEntry(null, "gpt-6.1-sol")).toBeNull();
    expect(exactModelEntry({}, "gpt-6.1-sol")).toBeNull();
    expect(exactModelEntry({ "gpt-6.1-sol": 1 }, "")).toBeNull();
  });

  it("answers whether a table may be used as evidence for a model", () => {
    const table = { "gpt-6.1-sol": { tier: 1 } };

    expect(hasExactEvidence(table, "openai/gpt-6.1-sol")).toBe(true);
    expect(hasExactEvidence(table, "gpt-6.1-sol-preview")).toBe(false);
    expect(hasExactEvidence(null, "gpt-6.1-sol")).toBe(false);
  });
});