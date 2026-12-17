import { describe, it, expect } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithProviders } from "./test-utils";
import { EvidencePanel } from "@/components/evidence-panel";
import type { EvidenceItem } from "@/types";

const evidence: EvidenceItem[] = [
  {
    id: "e1",
    category: "授权",
    label: "批准快照",
    value: "APPROVED",
    status: "pass",
    rawJson: JSON.stringify({ body_digest_sha256: "abc123" }, null, 2),
  },
  {
    id: "e2",
    category: "测试",
    label: "pytest",
    value: "12 项通过",
    status: "pass",
  },
  {
    id: "e3",
    category: "审计",
    label: "精确 Head 审计",
    value: "REJECTED",
    status: "fail",
    detail: "缺少来源信息",
  },
];

const INVALID_REVIEW: EvidenceItem = {
  id: "invalid-review",
  category: "ModelReviewInvalidOutput",
  label: "fixture-execution-private",
  value: "ab".repeat(32),
  status: "info",
  rawJson: "synthetic opaque raw JSON",
};
const REVIEW_DOCUMENT = {
  version: 1,
  evidence_kind: INVALID_REVIEW.category,
  execution_id: INVALID_REVIEW.label,
  reason: "model_review_invalid_output:schema_mismatch",
  run_id: "fixture-run-private",
  raw_response: "synthetic provider reply body",
};

describe("evidence panel", () => {
  it("shows only a readable reason when the review group is opened with Enter", async () => {
    const user = userEvent.setup();
    const { container } = renderWithProviders(
      <EvidencePanel evidence={[{ ...INVALID_REVIEW, detail: JSON.stringify(REVIEW_DOCUMENT) }]} />,
    );
    const trigger = screen.getByRole("button", { name: /审查回复诊断/ });
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("审查回复缺少必要信息，或格式不符合要求。")).not.toBeInTheDocument();
    await user.tab();
    expect(trigger).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(trigger).toHaveFocus();
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("审查回复缺少必要信息，或格式不符合要求。")).toBeInTheDocument();
    for (const hidden of [REVIEW_DOCUMENT.raw_response, REVIEW_DOCUMENT.reason, REVIEW_DOCUMENT.run_id,
      INVALID_REVIEW.category, INVALID_REVIEW.label, INVALID_REVIEW.value, INVALID_REVIEW.rawJson!]) {
      expect(container).not.toHaveTextContent(hidden);
    }
    expect(screen.getAllByRole("button")).toEqual([trigger]);
  });

  it.each([
    "unstructured synthetic legacy reply",
    JSON.stringify({ reason: REVIEW_DOCUMENT.reason }),
    JSON.stringify({ ...REVIEW_DOCUMENT, execution_id: "other-execution" }),
    JSON.stringify({ ...REVIEW_DOCUMENT, reason: "constructor" }),
    JSON.stringify({ ...REVIEW_DOCUMENT, reason: "model_review_invalid_output:unexpected" }),
  ])("uses only generic copy for an unrecognized or unreliable record", async (detail) => {
    const user = userEvent.setup();
    renderWithProviders(<EvidencePanel evidence={[{ ...INVALID_REVIEW, detail }]} />);
    const trigger = screen.getByRole("button", { name: /审查回复诊断/ });
    await user.click(trigger);
    expect(screen.getByRole("region")).toHaveTextContent(/^未保留可识别的审查回复诊断。$/);
    expect(screen.getAllByRole("button")).toEqual([trigger]);
  });

  it("keeps a valid review rejection and its finding distinct", async () => {
    const user = userEvent.setup();
    renderWithProviders(<EvidencePanel evidence={[{
      id: "valid-review", category: "ModelReview", label: "审查意见",
      value: "REJECT", status: "fail", detail: "测试覆盖不足。",
    }]} />);
    await user.click(screen.getByRole("button", { name: /ModelReview/ }));
    expect(screen.getByText("1 失败")).toBeInTheDocument();
    expect(screen.getByText("REJECT")).toBeInTheDocument();
    expect(screen.getByText(/测试覆盖不足/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /审查回复诊断/ })).not.toBeInTheDocument();
  });

  it("shows summary counts", () => {
    renderWithProviders(<EvidencePanel evidence={evidence} />);
    expect(screen.getByText("2 通过")).toBeInTheDocument();
    expect(screen.getByText("1 失败")).toBeInTheDocument();
  });

  it("collapses raw JSON by default and expands on click", async () => {
    const user = userEvent.setup();
    renderWithProviders(<EvidencePanel evidence={evidence} />);
    // The 授权 category section is collapsed by default; expand it.
    const sectionButtons = screen.getAllByRole("button", {
      name: /授权/,
    });
    // open the category
    await user.click(sectionButtons[0]);
    const toggle = await screen.findByTestId("evidence-raw-toggle-e1");
    expect(screen.queryByTestId("evidence-raw-e1")).not.toBeInTheDocument();
    await user.click(toggle);
    expect(screen.getByTestId("evidence-raw-e1")).toBeInTheDocument();
    expect(screen.getByTestId("evidence-raw-e1").textContent).toContain(
      "body_digest_sha256",
    );
  });

  it("shows empty state with no evidence", () => {
    renderWithProviders(<EvidencePanel evidence={[]} />);
    expect(screen.getByTestId("evidence-empty")).toBeInTheDocument();
  });
});
