import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { TaskInbox } from "@/components/task-inbox";

describe("Tasks inbox error recovery", () => {
  it("provides a keyboard retry on a failed read, without confusing it with an empty inbox", async () => {
    const retry = vi.fn();
    const user = userEvent.setup();
    const result = render(
      <TaskInbox tasks={[]} isLoading={false} isError error={new Error("HTTP 503")} onRetry={retry} />,
    );

    const error = screen.getByRole("alert");
    expect(within(error).getByText("任务加载失败")).toBeVisible();
    expect(within(error).getByText("HTTP 503")).toBeVisible();
    expect(screen.queryByText("未找到任务")).not.toBeInTheDocument();
    await user.tab();
    expect(within(error).getByRole("button", { name: "重试" })).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(retry).toHaveBeenCalledTimes(1);

    result.rerender(<TaskInbox tasks={[]} isLoading={false} isError={false} onRetry={retry} />);
    expect(screen.getByText("未找到任务")).toBeVisible();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "重试" })).not.toBeInTheDocument();
  });
});
