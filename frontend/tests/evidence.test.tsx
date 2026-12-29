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
  id: "PRIVATE_EVIDENCE_ID",
  category: "ModelReviewInvalidOutput",
  label: "PRIVATE_EXECUTION_ID",
  value: "ab".repeat(32),
  status: "info",
  rawJson: "PRIVATE_RAW_JSON",
};
const REVIEW_DOCUMENT = {
  version: 1,
  evidence_kind: INVALID_REVIEW.category,
  execution_id: INVALID_REVIEW.label,
  reason: "model_review_invalid_output:schema_mismatch",
  run_id: "PRIVATE_RUN_ID",
  raw_response: '<img src="PRIVATE_RESPONSE" onerror="PRIVATE_HANDLER">',
};
const REASON_COPY = "审查回复缺少必要信息，或格式不符合要求。";
const UNKNOWN_COPY = "未保留可识别的审查回复诊断。";

function assertNoDiagnosticDisclosure(container: HTMLElement) {
  for (const hidden of [INVALID_REVIEW.id, INVALID_REVIEW.category, INVALID_REVIEW.label,
    INVALID_REVIEW.value, INVALID_REVIEW.rawJson!, REVIEW_DOCUMENT.reason,
    REVIEW_DOCUMENT.run_id, "PRIVATE_RESPONSE", "PRIVATE_HANDLER"]) {
    // Inspect the serialized DOM, not just visible text: attributes, escaped
    // markup, internal identifiers and copied digest controls must stay hidden.
    expect(container.innerHTML).not.toContain(hidden);
  }
  expect(container.querySelector("img")).toBeNull();
}

describe("evidence panel", () => {
  it("exposes only a readable diagnostic after opening the group with Enter", async () => {
    const user = userEvent.setup();
    const detail = JSON.stringify(REVIEW_DOCUMENT).replace(/</g, "\\u003c");
    const { container } = renderWithProviders(
      <EvidencePanel evidence={[{ ...INVALID_REVIEW, detail, status: "fail" }]} revealFirstFailure />,
    );
    const trigger = screen.getByRole("button", { name: /审查回复诊断|ModelReviewInvalidOutput/ });
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    await user.tab();
    expect(trigger).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(trigger).toHaveFocus();
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    // Current main fails here: the serialized provider reply appears as detail.
    expect(container.innerHTML).not.toContain("PRIVATE_RESPONSE");
    assertNoDiagnosticDisclosure(container);
    expect(trigger).toHaveAccessibleName("审查回复诊断 1 项");
    expect(screen.getByRole("region")).toHaveTextContent(new RegExp(`^${REASON_COPY}$`));
    expect(screen.getAllByRole("button")).toEqual([trigger]);
    expect(screen.getByText("1 失败")).toBeInTheDocument();
  });

  it.each([
    ["response_empty", "审查没有返回内容。"],
    ["response_too_large", "审查回复超过大小限制。"],
    ["finish_reason_length", "审查回复还没写完就达到长度限制。"],
    ["schema_mismatch", REASON_COPY],
    ["not_json", "没有读到可识别的审查结果。"],
    ["fenced_json", "审查结果被额外的代码块包住，无法读取。"],
  ])("maps the pinned reason %s to fixed local text", async (reason, expected) => {
    const user = userEvent.setup();
    const { container } = renderWithProviders(<EvidencePanel evidence={[{
      ...INVALID_REVIEW,
      detail: JSON.stringify({ ...REVIEW_DOCUMENT, reason: `model_review_invalid_output:${reason}` }),
    }]} />);
    const trigger = screen.getByRole("button", { name: /审查回复诊断/ });
    await user.click(trigger);
    expect(screen.getByRole("region").textContent).toBe(expected);
    expect(container.innerHTML).not.toContain(`model_review_invalid_output:${reason}`);
    assertNoDiagnosticDisclosure(container);
    expect(screen.getAllByRole("button")).toEqual([trigger]);
  });

  it.each([
    ["missing", undefined],
    ["legacy", REVIEW_DOCUMENT.raw_response],
    ["malformed", '{"reason":"PRIVATE_RESPONSE"'],
    ["string", JSON.stringify(JSON.stringify(REVIEW_DOCUMENT))],
    ["array", JSON.stringify([REVIEW_DOCUMENT])],
    ["null", "null"],
    ["missing shape", JSON.stringify({ reason: REVIEW_DOCUMENT.reason })],
    ["wrong version", JSON.stringify({ ...REVIEW_DOCUMENT, version: "1" })],
    ["wrong kind", JSON.stringify({ ...REVIEW_DOCUMENT, evidence_kind: "Other" })],
    ["wrong execution", JSON.stringify({ ...REVIEW_DOCUMENT, execution_id: "PRIVATE_RESPONSE" })],
    ["non-string reason", JSON.stringify({ ...REVIEW_DOCUMENT, reason: [REVIEW_DOCUMENT.reason] })],
    ["inherited constructor name", JSON.stringify({ ...REVIEW_DOCUMENT, reason: "constructor" })],
    ["inherited proto name", JSON.stringify({ ...REVIEW_DOCUMENT, reason: "__proto__" })],
    ["inherited toString name", JSON.stringify({ ...REVIEW_DOCUMENT, reason: "toString" })],
    ["unknown reason", JSON.stringify({ ...REVIEW_DOCUMENT, reason: "model_review_invalid_output:unexpected_PRIVATE_RESPONSE" })],
    ["too many ASCII bytes", JSON.stringify(REVIEW_DOCUMENT).padEnd(128 * 1024 + 1, " ")],
    ["too many UTF-8 bytes", JSON.stringify({ ...REVIEW_DOCUMENT, raw_response: "界".repeat(50_000) })],
  ] as const)("uses generic text for %s", async (_kind, detail) => {
    const user = userEvent.setup();
    const { container } = renderWithProviders(<EvidencePanel evidence={[{ ...INVALID_REVIEW, detail }]} />);
    const trigger = screen.getByRole("button", { name: /审查回复诊断/ });
    await user.click(trigger);
    expect(screen.getByRole("region").textContent).toBe(UNKNOWN_COPY);
    assertNoDiagnosticDisclosure(container);
    expect(screen.getAllByRole("button")).toEqual([trigger]);
  });

  it("accepts a bounded record at exactly 128 KiB", async () => {
    const user = userEvent.setup();
    renderWithProviders(<EvidencePanel evidence={[{
      ...INVALID_REVIEW, detail: JSON.stringify(REVIEW_DOCUMENT).padEnd(128 * 1024, " "),
    }]} />);
    await user.click(screen.getByRole("button", { name: /审查回复诊断/ }));
    expect(screen.getByRole("region").textContent).toBe(REASON_COPY);
  });

  it("does not recognize an empty execution binding", async () => {
    const user = userEvent.setup();
    renderWithProviders(<EvidencePanel evidence={[{
      ...INVALID_REVIEW, label: " ", detail: JSON.stringify({ ...REVIEW_DOCUMENT, execution_id: " " }),
    }]} />);
    await user.click(screen.getByRole("button", { name: /审查回复诊断/ }));
    expect(screen.getByRole("region").textContent).toBe(UNKNOWN_COPY);
  });

  it("keeps the first ordinary failure open, a valid rejection inspectable and ordinary digest copy intact", async () => {
    const user = userEvent.setup();
    const digest = "cd".repeat(32);
    renderWithProviders(<EvidencePanel evidence={[
      { ...INVALID_REVIEW, detail: JSON.stringify(REVIEW_DOCUMENT), status: "fail" },
      { id: "valid-review", category: "ModelReview", label: "审查意见", value: "REJECT", status: "fail",
        detail: "测试覆盖不足。", rawJson: "valid rejection" },
      { id: "normal-digest", category: "授权", label: "批准摘要", value: digest, status: "pass",
        rawJson: '{"normal":"evidence"}' },
    ]} revealFirstFailure />);
    const rejection = screen.getByRole("button", { name: /^ModelReview\s/ });
    const diagnostic = screen.getByRole("button", { name: /审查回复诊断/ });
    expect(rejection).toHaveAttribute("aria-expanded", "true");
    expect(diagnostic).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByText("2 失败")).toBeInTheDocument();
    expect(screen.getByText("REJECT")).toBeInTheDocument();
    expect(screen.getByText(/测试覆盖不足/)).toBeInTheDocument();
    await user.click(screen.getByTestId("evidence-raw-toggle-valid-review"));
    expect(screen.getByTestId("evidence-raw-valid-review")).toHaveTextContent("valid rejection");
    await user.click(screen.getByRole("button", { name: /授权/ }));
    expect(screen.getByText(digest)).toHaveAttribute("title", digest);
    await user.click(screen.getByTestId("evidence-copy-normal-digest"));
    expect(await navigator.clipboard.readText()).toBe(digest);
    expect(screen.getByTestId("evidence-copied-normal-digest")).toHaveTextContent("已复制");
    await user.click(screen.getByTestId("evidence-raw-toggle-normal-digest"));
    expect(screen.getByTestId("evidence-raw-normal-digest")).toHaveTextContent('{"normal":"evidence"}');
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
