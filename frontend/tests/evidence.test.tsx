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

describe("evidence panel", () => {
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


  it("shows malformed review metadata before the explicit redacted-reply disclosure", async () => {
    const user = userEvent.setup();
    const excerpt = "Synthetic review content: missing the expected verdict structure.";
    const replyDigest = "ab".repeat(32);
    const item: EvidenceItem = {
      id: "invalid-review",
      category: "ModelReviewInvalidOutput",
      label: "fixture execution",
      value: "cd".repeat(32),
      status: "info",
      detail: JSON.stringify({
        version: 1,
        evidence_kind: "ModelReviewInvalidOutput",
        run_id: "fixture run",
        execution_id: "fixture execution",
        binding_ref: "fixture binding",
        selected_model: "fixture model",
        reason: "model_review_invalid_output:schema_mismatch",
        raw_response: excerpt,
        raw_response_bytes: 107,
        truncated: true,
        raw_response_digest: replyDigest,
      }),
    };
    const {container} = renderWithProviders(<EvidencePanel evidence={[item, ...evidence]} />);
    await user.click(screen.getByRole("button", {name: /ModelReviewInvalidOutput/}));
    expect(screen.getByText(/原因：model_review_invalid_output:schema_mismatch/)).toBeInTheDocument();
    expect(screen.getByText(/原始回复大小：107 字节/)).toBeInTheDocument();
    expect(screen.getByText(/保留记录已截断/)).toBeInTheDocument();
    expect(screen.getByText(new RegExp(replyDigest))).toBeInTheDocument();
    expect(container).not.toHaveTextContent(excerpt);

    const show = screen.getByRole("button", {name: "显示脱敏的审查回复"});
    expect(show).toHaveAttribute("aria-expanded", "false");
    await user.click(show);
    expect(screen.getByTestId("evidence-raw-invalid-review")).toHaveTextContent(excerpt);
    const hide = screen.getByRole("button", {name: "隐藏脱敏的审查回复"});
    expect(hide).toHaveAttribute("aria-expanded", "true");
    await user.click(hide);
    expect(container).not.toHaveTextContent(excerpt);

    await user.click(screen.getByRole("button", {name: /审计/}));
    expect(screen.getByText(/缺少来源信息/)).toBeInTheDocument();
    expect(screen.getByText("1 失败")).toBeInTheDocument();
  });


  it.each([
    ["body-only", {raw_response: "Partially retained: 2 < 3."}, "Partially retained: 2 < 3."],
    ["digest-only", {raw_response_digest: "ab".repeat(32)}, ""],
    ["older text", "Legacy reviewer note: 2 < 3.", "Legacy reviewer note: 2 < 3."],
  ] as const)("does not make strong provenance claims for %s evidence", async (_name, detail, body) => {
    const user = userEvent.setup();
    const ambiguousDigest = "cd".repeat(32);
    const {container} = renderWithProviders(<EvidencePanel evidence={[{
      id: "partial",
      category: "ModelReviewInvalidOutput",
      label: "unbound legacy row",
      value: ambiguousDigest,
      status: "info",
      detail: typeof detail === "string" ? detail : JSON.stringify(detail),
      rawJson: ambiguousDigest,
    }]} />);
    await user.click(screen.getByRole("button", {name: /ModelReviewInvalidOutput/}));
    expect(screen.getByText(/诊断元数据不完整/)).toBeInTheDocument();
    expect(container).not.toHaveTextContent(/脱敏|原始回复大小|SHA-256/);
    expect(container).not.toHaveTextContent(ambiguousDigest);
    expect(container).not.toHaveTextContent("ab".repeat(32));
    if (body) {
      expect(container).not.toHaveTextContent(body);
      await user.click(screen.getByRole("button", {name: "显示保留的审查记录"}));
      expect(screen.getByTestId("evidence-raw-partial")).toHaveTextContent(body);
      expect(screen.getByTestId("evidence-raw-partial").childElementCount).toBe(0);
    } else {
      expect(screen.queryByRole("button", {name: "显示保留的审查记录"})).not.toBeInTheDocument();
    }
  });

  it("reports a valid zero-byte record without a body disclosure", async () => {
    const user = userEvent.setup();
    renderWithProviders(<EvidencePanel evidence={[{
      id: "empty-reply",
      category: "ModelReviewInvalidOutput",
      label: "fixture execution",
      value: "cd".repeat(32),
      status: "info",
      detail: JSON.stringify({
        version: 1,
        evidence_kind: "ModelReviewInvalidOutput",
        run_id: "fixture run",
        execution_id: "fixture execution",
        binding_ref: "fixture binding",
        selected_model: "fixture model",
        reason: "model_review_invalid_output:response_empty",
        raw_response: "",
        raw_response_bytes: 0,
        truncated: false,
        raw_response_digest: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
      }),
    }]} />);
    await user.click(screen.getByRole("button", {name: /ModelReviewInvalidOutput/}));
    expect(screen.getByText(/原始回复大小：0 字节/)).toBeInTheDocument();
    expect(screen.getByText(/宿主记录的原始回复 SHA-256/)).toBeInTheDocument();
    expect(screen.queryByRole("button", {name: /显示.*审查/})).not.toBeInTheDocument();
  });

  it("shows empty state with no evidence", () => {
    renderWithProviders(<EvidencePanel evidence={[]} />);
    expect(screen.getByTestId("evidence-empty")).toBeInTheDocument();
  });
});
