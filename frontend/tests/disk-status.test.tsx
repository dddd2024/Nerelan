import { render, screen } from "@testing-library/react";
import { MemoryRouter, Routes, Route } from "react-router";
import { TasksPage } from "@/routes/tasks";
import { TaskDetailPage } from "@/routes/task-detail";
import { renderWithProviders } from "./test-utils";
import { describe, expect, it, vi } from "vitest";
import { TaskInbox } from "@/components/task-inbox";
import { UnattendedStatus } from "@/components/unattended-status";
import { diskFreeLine, diskHoldLine, taskDiskHoldLine } from "@/lib/disk-status";
import type { DiskState, PlatformStatus } from "@/lib/platform-client";
import { waitingForDispatch } from "@/lib/task-status-copy";
import type { Task } from "@/types";

const now = Date.parse("2026-11-24T12:00:00Z");
const healthy: DiskState = {
  free_gb: 50, total_gb: 100, low: false, floor_gb: 2, resume_gb: 2.5, hold: false, reason: "",
  held_since: null, waiting_task_count: 0, waiting_task_ids: [],
};
const held: DiskState = {
  ...healthy, free_gb: 1.8, low: true, hold: true, reason: "disk_space_critical",
  held_since: "2026-11-24T11:00:00Z", waiting_task_count: 3, waiting_task_ids: ["a", "b", "c"],
};

function status(disk: DiskState | null | undefined, active = true): PlatformStatus {
  const window = {
    id: "window", policy_id: "policy", status: "ACTIVE", continuous: true,
    starts_at: "2026-11-24T09:00:00Z", expires_at: "", updated_at: "2026-11-24T11:59:00Z",
    repositories: [], capabilities: [], max_tasks: 8, tasks_started: 3, tasks_completed: 2,
  } as unknown as NonNullable<PlatformStatus["autonomy"]["active_window"]>;
  return {
    service: "test",
    autonomy: { autonomy_enabled: active, active_window: active ? window : null, mode: "test",
      last_progress_at: "2026-11-24T10:00:00Z", unfinished_tasks: 3 },
    coordinator: { enabled: true, last_error: "", active_window_id: "", disk },
    task_count: 3, goal_count: 1, capability_count: 1, live_model_calls: false,
  };
}

describe("disk status", () => {
  it("explains the hold, what waits and that it ends by itself", () => {
    render(<UnattendedStatus status={status(held)} now={now} quietWhenRunning />);
    expect(screen.queryByRole("status")).toBeNull();
    expect(taskDiskHoldLine(held, [])).toBe("");
    expect(taskDiskHoldLine(held, ["other"])).toBe("");
    expect(taskDiskHoldLine({ ...held, hold: false }, ["b"])).toBe("");
    const banner = taskDiskHoldLine(held, ["b"]);
    expect(banner).toBe(
      "磁盘空间不足，暂停启动新任务，3 个任务等待中 · 磁盘剩 1.8 GB（共 100 GB），低于下限 2 GB。正在运行的任务继续；空间恢复到 2.5 GB 后自动继续，不消耗重试次数。",
    );
    // The hold is the explanation; a second "no progress" warning would mislead.
    expect(screen.queryByText(/没有进展/)).toBeNull();
  });
  it("keeps the stall warning without a hold", () => {
    render(<UnattendedStatus status={status(healthy)} now={now} quietWhenRunning />);
    expect(screen.getByRole("status")).toHaveTextContent("没有进展"); // one banner only
    expect(screen.getByRole("status")).not.toHaveTextContent("磁盘剩");
    expect(screen.queryByTestId("disk-status")).toBeNull();
  });
  it("keeps idle low space off the global surface", () => {
    render(<UnattendedStatus status={status({ ...healthy, free_gb: 4.8, low: true }, false)} now={now} />);
    expect(screen.queryByTestId("disk-status")).toBeNull();
    expect(screen.queryByRole("status")).toBeNull();
  });
  it("renders nothing for an older host or an unreadable disk", () => {
    expect(diskHoldLine(undefined)).toBe("");
    expect(diskFreeLine(null)).toBe("");
    expect(diskFreeLine({ ...healthy, free_gb: null })).toBe("");
    expect(diskHoldLine({ ...held, free_gb: null })).toContain("剩余空间暂时读不到");
    expect(diskHoldLine({ ...held, free_gb: null })).not.toContain("低于下限");
    expect(diskHoldLine({ ...held, free_gb: 2.2 })).toContain("磁盘剩 2.2 GB（共 100 GB）。正在运行");
    const { container } = render(<UnattendedStatus status={status(undefined, false)} now={now} />);
    expect(container).toBeEmptyDOMElement();
  });
  it("gives queued tasks the reason in the task list", () => {
    const task = { id: "a", title: "排队任务", state: "WAITING_FOR_OWNER", nextAction: "Waiting for executor dispatch", activity: [], changes: [], evidence: [] } as unknown as Task;
    const inbox = (queueHold?: string) => (
      <MemoryRouter><TaskInbox tasks={[task]} isLoading={false} isError={false} queueHold={queueHold} /></MemoryRouter>
    );
    const view = render(inbox(taskDiskHoldLine(held, [task.id])));
    expect(screen.getByTestId("section-queued")).toHaveTextContent("磁盘空间不足，暂停启动新任务");
    view.rerender(inbox(""));
    expect(screen.getByTestId("section-queued")).toHaveTextContent("等待系统安排，开始时间未定");
  });
});

it("requires positive dispatch evidence and respects a newer terminal status", () => {
  const owner = { state: "WAITING_FOR_OWNER" } as Task;
  expect(waitingForDispatch(owner)).toBe(false);
  expect(waitingForDispatch({ ...owner, backendStatus: "QUEUED" })).toBe(true);
  expect(waitingForDispatch({ ...owner, nextAction: "Waiting for executor dispatch" })).toBe(true);
  expect(waitingForDispatch({ ...owner, state: "QUEUED", backendStatus: "CANCELLED" })).toBe(false);
  expect(waitingForDispatch({ ...owner, state: "NOT_DISPATCHED", backendStatus: "QUEUED" })).toBe(false);
});

it("distinguishes a 51st possible wait from a confirmed wait and clears upon recovery", () => {
  const ids = Array.from({ length: 50 }, (_, i) => String(i));
  const full = { ...held, waiting_task_ids: ids, waiting_task_count: 51 };
  expect(taskDiskHoldLine(full, ["49"])).toBe(diskHoldLine(full));
  expect(taskDiskHoldLine(full, ["50"])).toContain("无法确认");
  expect(taskDiskHoldLine({ ...full, waiting_task_count: 50 }, ["50"])).toBe("");
  expect(taskDiskHoldLine({ ...full, hold: false }, ["49"])).toBe("");
  expect(taskDiskHoldLine(full, [])).toBe("");
});

it.each([
  ["/tasks", false], ["/tasks/a", false], ["/tasks", true], ["/tasks/a", true],
] as const)("shows one confirmed wait on %s with previous quota refusal %s", async (route, quota) => {
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
  vi.stubGlobal("fetch", async (url: string) => {
    const path = new URL(url).pathname;
    if (path === "/api/platform/status") return Response.json(status(held, false));
    const task = { id: "a", status: "QUEUED", frontend_task: {
      id: "a", title: "准备清单", state: "WAITING_FOR_OWNER",
      blocker: quota ? "dispatch_quota_wait" : "",
      nextAction: quota ? "Check quota before dispatch" : "Waiting for executor dispatch",
    } };
    if (path === "/api/tasks/a") return Response.json(task);
    if (path === "/api/tasks") return Response.json({ tasks: [task] });
    return Response.json({});
  });
  try {
    if (route === "/tasks") {
      renderWithProviders(<TasksPage />, { initialEntries: [route] });
      const section = await screen.findByTestId("section-queued");
      expect(await screen.findByText(/磁盘空间不足/)).toHaveTextContent(diskHoldLine(held));
      if (quota) expect(section).toHaveTextContent("上次额度检查未通过");
      expect(section).not.toHaveTextContent("等待 Owner");
      expect(section).toHaveTextContent("排队中");
      return;
    }
    renderWithProviders(<Routes><Route path="/tasks/:taskId" element={<TaskDetailPage />} /></Routes>,
      { initialEntries: ["/tasks/a"] });
    expect(await screen.findByTestId("disk-status")).toHaveTextContent(diskHoldLine(held));
    if (quota) expect(screen.getByTestId("task-level-one-meta")).toHaveTextContent("上次额度检查未通过");
    expect(screen.getAllByText(/磁盘空间不足/)).toHaveLength(1);
    expect(screen.getByTestId("task-detail-header")).toHaveTextContent("排队中");
    expect(screen.getByTestId("task-detail-header")).not.toHaveTextContent("等待 Owner");
  } finally {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
  }
});
