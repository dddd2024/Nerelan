import { act, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { UnattendedStatus } from "@/components/unattended-status";
import type { PlatformStatus, PlatformWindow } from "@/lib/platform-client";

const now = Date.parse("2026-11-11T12:00:00Z");
const window: PlatformWindow = {
  id: "window", policy_id: "policy", status: "ACTIVE",
  starts_at: "2026-11-11T11:00:00Z", expires_at: "2026-11-11T13:00:00Z",
  updated_at: "2026-11-11T11:59:00Z", repositories: [], capabilities: [],
  max_tasks: 8, tasks_started: 3, tasks_completed: 2,
  max_token_units: 0, max_cost_micro_units: 0, per_task_token_reservation: 0,
  per_task_cost_reservation: 0, provider_quota_state: "NOT_CONFIGURED",
  enforcement_class: "POST_RUN_OBSERVED", observed_token_units: 0,
  observed_cost_micro_units: 0, unknown_observation_count: 0,
};
function status(active: PlatformWindow | null = window, progress: string | null = "2026-11-11T11:58:00Z"): PlatformStatus {
  return {
    service: "test", autonomy: { autonomy_enabled: Boolean(active), active_window: active,
      mode: "test", last_progress_at: progress, unfinished_tasks: 1 },
    coordinator: { enabled: true, last_error: "", active_window_id: active?.id ?? "" },
    task_count: 3, goal_count: 1, capability_count: 1, live_model_calls: false,
  };
}

describe("UnattendedStatus", () => {
  it("shows continuous execution without an expiry countdown", () => {
    render(<UnattendedStatus status={status({ ...window, continuous: true, expires_at: "" })} now={now} />);
    expect(screen.getByRole("status")).toHaveTextContent("持续运行中 · 已结束 2 个任务");
    expect(screen.getByRole("status")).not.toHaveTextContent("剩");
  });
  it("renders nothing when no window is active or recently stopped", () => {
    const { container } = render(<UnattendedStatus status={status(null)} now={now} />);
    expect(screen.queryByRole("status")).toBeNull();
    expect(container).toBeEmptyDOMElement();
  });
  it("shows active progress and remaining time", () => {
    render(<UnattendedStatus status={status()} now={now} />);
    expect(screen.getByRole("status")).toHaveTextContent("正在运行 · 剩 60 分钟 · 已结束 2 个任务 · 上次进展：2 分钟前");
    expect(screen.getByRole("status")).not.toHaveClass("text-ra-status-warning");
  });
  it("warns at the 15 minute boundary", () => {
    render(<UnattendedStatus status={status(window, "2026-11-11T11:45:00Z")} now={now} />);
    expect(screen.getByRole("status")).toHaveTextContent("已有 15 分钟没有进展");
    expect(screen.getByRole("status")).toHaveClass("text-ra-status-warning");
  });
  it("updates the warning even when the polled data stays unchanged", () => {
    vi.useFakeTimers();
    vi.setSystemTime(now);
    const view = render(<UnattendedStatus status={status(window, "2026-11-11T11:46:00Z")} />);
    try {
      expect(screen.getByRole("status")).not.toHaveTextContent("没有进展");
      act(() => vi.advanceTimersByTime(60_000));
      expect(screen.getByRole("status")).toHaveTextContent("已有 15 分钟没有进展");
    } finally {
      view.unmount();
      vi.useRealTimers();
    }
  });
  it("uses the window start when no task has reported progress", () => {
    render(<UnattendedStatus status={status(window, null)} now={now} />);
    expect(screen.getByRole("status")).toHaveTextContent("已有 60 分钟没有进展");
  });
  it("does not warn when no task is waiting, even with task budget left", () => {
    const idle = status(window, "2026-11-11T11:00:00Z");
    idle.autonomy.unfinished_tasks = 0;
    render(<UnattendedStatus status={idle} now={now} />);
    expect(screen.getByRole("status")).not.toHaveTextContent("没有进展");
    expect(screen.getByRole("status")).not.toHaveClass("text-ra-status-warning");
  });
  it.each([
    ["owner_stopped", "负责人已停止自动运行。可以到“任务”查看已有结果。继续前需由负责人重新确认。"],
    ["window_expired", "自动运行已停止。允许运行的时间已到。请先查看进度，需要继续时请负责人重新授权。"],
  ])("explains a stopped window (%s) and the next action", (code, label) => {
    const stopped = status(null);
    stopped.autonomy.latest_window = { ...window, status: code === "owner_stopped" ? "STOPPED" : "EXPIRED", stop_reason: code };
    render(<UnattendedStatus status={stopped} now={now} />);
    const banner = screen.getByRole("status");
    expect(banner).toHaveTextContent(label);
    expect(banner).not.toHaveTextContent(/窗口|重试/);
    expect(banner).toHaveClass("text-ra-status-warning");
  });
  it("keeps unfamiliar codes in expandable details with a readable next step", () => {
    const stopped = status(null);
    stopped.autonomy.latest_window = { ...window, status: "STOPPED", stop_reason: "new_reason" };
    render(<UnattendedStatus status={stopped} now={now} />);
    expect(screen.getByRole("status")).toHaveTextContent("请到“任务”查看进度和已有结果");
    expect(screen.getByText("new_reason").closest("details")).not.toHaveAttribute("open");
  });
  it("does not call a window running when the backend no longer reports it active", () => {
    const stale = status(null);
    stale.autonomy.latest_window = { ...window, status: "ACTIVE", stop_reason: "" };
    render(<UnattendedStatus status={stale} now={now} />);
    expect(screen.getByRole("status")).not.toHaveTextContent("运行中");
    expect(screen.getByRole("status")).toHaveTextContent("自动运行已停止");
  });
  it("does not warn about a settled one-time task or suggest rerunning it", () => {
    const stopped = status(null);
    stopped.autonomy.latest_window = { ...window, status: "STOPPED", stop_reason: "once_ended" };
    render(<UnattendedStatus status={stopped} now={now} />);
    expect(screen.queryByRole("status")).toBeNull();
  });
  it("does not keep an old stop notice forever", () => {
    const stopped = status(null);
    stopped.autonomy.latest_window = { ...window, status: "STOPPED", updated_at: "2026-11-09T12:00:00Z" };
    render(<UnattendedStatus status={stopped} now={now} />);
    expect(screen.queryByRole("status")).toBeNull();
  });
  it("shows a stopped coordinator without the stranded-goal count", () => {
    const stopped = status();
    stopped.coordinator.enabled = false;
    stopped.coordinator.stranded_goals = [{ goal_id: "goal" }];
    render(<UnattendedStatus status={stopped} now={now} />);
    expect(screen.getByRole("status")).toHaveTextContent("暂时无法接收新任务");
    expect(screen.getByRole("status")).not.toHaveTextContent("早先的目标");
  });
  it("does not count failed tasks as completed or nag about old goals while running", () => {
    const running = status();
    running.coordinator.stranded_goals = [{ goal_id: "old" }];
    render(<UnattendedStatus status={running} now={now} />);
    expect(screen.getByRole("status")).not.toHaveTextContent("个任务完成");
    expect(screen.getByRole("status")).not.toHaveTextContent("早先的目标");
  });
  it("shows honest recovery status without a false stop or stall warning while RECOVERING", () => {
    const recovering = status(window, "2026-11-11T11:30:00Z");
    recovering.coordinator = {
      ...recovering.coordinator,
      enabled: true,
      lifecycle: "RECOVERING",
      recovering: true,
      accepting_work: false,
    };
    render(<UnattendedStatus status={recovering} now={now} quietWhenRunning />);
    const banner = screen.getByRole("status");
    expect(banner).toHaveTextContent("正在恢复上次的进度");
    expect(banner).not.toHaveTextContent("自动运行已停止");
    expect(banner).not.toHaveTextContent("暂时无法接收新任务");
    expect(banner).not.toHaveClass("text-ra-status-warning");
  });
  it("explains DRAINING without claiming that existing work has stopped", () => {
    const draining = status();
    draining.coordinator = {
      ...draining.coordinator,
      enabled: true,
      lifecycle: "DRAINING",
      recovering: false,
      accepting_work: false,
    };
    render(<UnattendedStatus status={draining} now={now} />);
    const banner = screen.getByRole("status");
    expect(banner).not.toHaveTextContent("自动运行已停止");
    expect(banner).toHaveTextContent("暂时无法接收新任务");
    expect(banner).toHaveClass("text-ra-status-warning");
  });
});
