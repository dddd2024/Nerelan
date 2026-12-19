import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { SavingsArchiveCard } from "@/components/savings-archive-card";

describe("SavingsArchiveCard", () => {
  it("lists archived items and triggers one-click restore", () => {
    const onRestore = vi.fn();
    render(
      <SavingsArchiveCard
        archivedItems={[{ path: "drafts/old_note.md", size_bytes: 120 }]}
        cheatsheetCount={2}
        suggestion={null}
        onRestore={onRestore}
      />,
    );
    expect(screen.getByText(/本地归档（30 天）：1 项/)).toBeInTheDocument();
    expect(screen.getByText(/环境小抄（≤25 行，已拦截敏感信息）：2 份/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "查看归档" }));
    expect(screen.getByText("drafts/old_note.md")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "恢复" }));
    expect(onRestore).toHaveBeenCalledWith("drafts/old_note.md");
  });

  it("shows only the two plain-Chinese buttons for repeated low-risk actions", () => {
    const onDecision = vi.fn();
    render(
      <SavingsArchiveCard
        archivedItems={[]}
        cheatsheetCount={0}
        suggestion={{
          action_key: "unit_test_run",
          label: "运行本地单元测试",
          count: 4,
          prompt: "你最近做了 4 次类似操作，以后常用吗？",
        }}
        onDecision={onDecision}
      />,
    );
    expect(screen.getByText("你最近做了 4 次类似操作，以后常用吗？")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "以后常用" }));
    expect(onDecision).toHaveBeenCalledWith("unit_test_run", "keep");
    fireEvent.click(screen.getByRole("button", { name: "这次就算了" }));
    expect(onDecision).toHaveBeenCalledWith("unit_test_run", "skip");
  });
});
