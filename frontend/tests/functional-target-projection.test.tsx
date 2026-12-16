import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { FunctionalValidationView } from "@/components/functional-validation";
import { normalizeFunctionalValidation } from "@/lib/functional-validation";
import type { FunctionalCheckResult } from "@/types";

function check(targets?: string[]): FunctionalCheckResult {
  return {
    profile_id: "python_pytest", working_directory: ".", targets,
    exit_code: 0, timed_out: false,
    test_report: { format: "junit", tests: 1, passed: 1, failed: 0, skipped: 0, accepted: true },
  };
}

const receipt = (checks: unknown[], overrides = {}) => ({
  status: "VERIFIED", verified: true, contract_digest: "a".repeat(64), result_digest: "b".repeat(64),
  base_commit: "c".repeat(40), head: "d".repeat(40), tree: "e".repeat(40), checks, ...overrides,
});

describe("functional-check scopes from host evidence", () => {
  it("keeps distinct checks in the same directory and their user-visible targets through normalization", () => {
    const proof = normalizeFunctionalValidation(
      receipt([check(["test_first.py"]), check(["test_second.py"])]), "opencode",
    );
    expect(proof.verified).toBe(true);
    expect(proof.checks?.map(({ targets }) => targets)).toEqual([["test_first.py"], ["test_second.py"]]);
    render(<FunctionalValidationView evidence={proof} executor="opencode" />);
    expect(screen.getByText("功能已验证")).toBeInTheDocument();
    expect(screen.getByText("test_first.py")).toBeInTheDocument();
    expect(screen.getByText("test_second.py")).toBeInTheDocument();
  });

  it("does not confuse a comma in one path with two scoped paths", () => {
    const proof = receipt([check(["a,b.py"]), check(["a", "b.py"])]);
    expect(normalizeFunctionalValidation(proof, "opencode").verified).toBe(true);
  });

  it("still fails closed on actual duplicate identities and ambiguous legacy checks", () => {
    expect(normalizeFunctionalValidation(receipt([check(["same.py"]), check(["same.py"])]), "opencode").verified).toBe(false);
    expect(normalizeFunctionalValidation(receipt([check(), check()]), "opencode").verified).toBe(false);
    expect(normalizeFunctionalValidation(receipt([check()]), "opencode").verified).toBe(true);
  });

  it("does not upgrade partial, absent, stale or fixture evidence", () => {
    const partial = [check(["test_first.py"]), { ...check(["test_second.py"]), exit_code: 1 }];
    const approved = [check(["test_first.py"]), check(["test_second.py"])];
    for (const proof of [
      receipt(partial), undefined, receipt([]),
      receipt(approved, { status: "UNVERIFIED", verified: false }),
      receipt(approved, { status: "FIXTURE_VERIFIED", verified: false }),
    ]) expect(normalizeFunctionalValidation(proof, "opencode").verified).toBe(false);

    render(<FunctionalValidationView evidence={receipt(partial, { status: "FAILED", verified: false })} executor="opencode" />);
    expect(screen.getByText("测试未通过")).toBeInTheDocument();
    expect(screen.getByText("test_second.py")).toBeInTheDocument();
    expect(screen.queryByText("功能已验证")).not.toBeInTheDocument();
  });

  it.each([
    [], ["/work/private.py"], ["C:\\local\\private.py"], ["../private.py"], ["--option"],
    ["@args"], ["test.py::private"], ["test\u0000hidden.py"], ["test\u202ehidden.py"], [1], "plain",
  ].map((targets) => ({ targets })))("rejects invalid scope %j rather than broadening or exposing it", ({ targets }) => {
    const proof = normalizeFunctionalValidation(receipt([{ ...check(), targets }]), "opencode");
    expect(proof.verified).toBe(false);
    expect(proof.checks).toEqual([]);
  });
});
