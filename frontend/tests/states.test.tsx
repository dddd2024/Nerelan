import { describe, it, expect } from "vitest";
import { screen } from "@testing-library/react";
import { renderWithProviders } from "./test-utils";
import { LoadingState } from "@/components/loading-state";
import { EmptyState } from "@/components/empty-state";
import { ErrorState } from "@/components/error-state";
import { TaskInbox } from "@/components/task-inbox";
import { taskActionCopy } from "@/lib/task-status-copy";
import type { Task } from "@/types";

describe("state components", () => {
  it("shows a loading state", () => {
    renderWithProviders(
      <TaskInbox tasks={undefined} isLoading={true} isError={false} />,
    );
    expect(screen.getByTestId("loading-state")).toBeInTheDocument();
  });

  it("shows an empty state when there are no tasks", () => {
    renderWithProviders(
      <TaskInbox tasks={[]} isLoading={false} isError={false} />,
    );
    expect(screen.getByTestId("empty-state")).toBeInTheDocument();
    expect(screen.getByText("未找到任务")).toBeInTheDocument();
  });

  it("shows an error state", () => {
    renderWithProviders(
      <TaskInbox
        tasks={undefined}
        isLoading={false}
        isError={true}
        error={new Error("boom")}
      />,
    );
    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(screen.getByText("boom")).toBeInTheDocument();
  });

  it("keeps a quota pause in recent tasks and a review in needs attention", () => {
    const tasks: Task[] = [
      {
        id: "t1",
        title: "T1",
        issueNumber: 1,
        state: "READY_FOR_HUMAN",
        riskTier: "R1",
        updatedAt: "2026-08-05T00:00:00Z",
        permissionProfile: "OWNER_CONTROL",
        branch: "b1",
        activity: [],
        changes: [],
        evidence: [],
        authorityStatus: "APPROVED",
        testStatus: "PASS",
        workflowStatus: "SUCCESS",
      },
    ];
    const paused: Task = { ...tasks[0], id: "paused", title: "暂停的任务", state: "QUOTA_WAIT",
      blocker: "quota_paused", nextAction: "Check available quota before continuing" };
    renderWithProviders(<TaskInbox tasks={[...tasks, paused]} isLoading={false} isError={false} />);
    const attention = screen.getByTestId("section-needs-attention");
    expect(attention).toContainElement(screen.getByTestId("task-card-t1"));
    const card = screen.getByTestId("task-card-paused");
    expect(screen.getByTestId("section-recent")).toContainElement(card);
    expect(attention).not.toContainElement(card);
    expect(card).toHaveTextContent("等待额度恢复");
    expect(card).toHaveTextContent("无需重复提交");
    expect(card).not.toHaveTextContent(/等待 Owner|额度检查点/);
    expect(taskActionCopy(paused.nextAction, "zh-CN")).toContain("账户额度");
    expect(taskActionCopy(paused.nextAction, "en")).toBe(paused.nextAction);
  });

  it("LoadingState, EmptyState, ErrorState render standalone", () => {
    renderWithProviders(<LoadingState label="x" />);
    expect(screen.getByTestId("loading-state")).toBeInTheDocument();
    renderWithProviders(<EmptyState title="无内容" />);
    expect(screen.getByTestId("empty-state")).toBeInTheDocument();
    renderWithProviders(<ErrorState error="出错了" />);
    expect(screen.getByTestId("error-state")).toBeInTheDocument();
  });
});
