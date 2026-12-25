import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider, onlineManager } from "@tanstack/react-query";
import { MemoryRouter } from "react-router";
import { renderWithProviders } from "./test-utils";
import { RunsPage } from "@/routes/runs";
import { AccountsPage } from "@/routes/accounts";
import { ConversationPanel } from "@/components/conversation-panel";
import { ChangesPanel } from "@/components/changes-panel";
import { TaskInbox } from "@/components/task-inbox";
import * as platformClient from "@/lib/platform-client";
import * as projectClient from "@/lib/project-client";
import type { Task } from "@/types";

function jsonResponse(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeTask(overrides: Partial<Task> = {}): Task {
  return {
    id: "t-1",
    title: "Test task",
    issueNumber: null,
    state: "READY_FOR_HUMAN",
    riskTier: "R1",
    updatedAt: "2026-12-21T10:00:00Z",
    permissionProfile: "CONTROLLER_REVIEW",
    branch: "agent/test",
    activity: [],
    changes: [],
    evidence: [],
    authorityStatus: "APPROVED",
    testStatus: "PENDING",
    workflowStatus: "UNKNOWN",
    ...overrides,
  };
}

beforeEach(() => {
  window.sessionStorage.clear();
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  window.sessionStorage.clear();
});

describe("UX issues #2167-#2175", () => {
  it("#2167 labels global count and keeps next-page hint accurate when next_cursor exists vs null", async () => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        jsonResponse({
          runs: [],
          total: 81,
          next_cursor: null,
        }),
      ),
    );
    renderWithProviders(<RunsPage />, { initialEntries: ["/runs?goal=goal-empty-last"] });
    const empty = await screen.findByTestId("runs-goal-page-empty");
    expect(empty).toHaveTextContent("当前已是最后一页");
    expect(empty).not.toHaveTextContent("继续翻页");
    expect(screen.getByText(/全局共 81 条/)).toBeInTheDocument();
  });

  it("#2167 suggests paging only when next_cursor is present", async () => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        jsonResponse({
          runs: [],
          total: 81,
          next_cursor: "cursor-page-2",
        }),
      ),
    );
    renderWithProviders(<RunsPage />, { initialEntries: ["/runs?goal=goal-has-next"] });
    const empty = await screen.findByTestId("runs-goal-page-empty");
    expect(empty).toHaveTextContent("可以继续翻页查找");
  });

  it("#2168 includes matching local projects in global search", async () => {
    vi.spyOn(projectClient, "fetchProjectCatalog").mockResolvedValue({
      canChooseLocal: true,
      projects: [
        {
          repository: "local/software-dev",
          repoDir: "F:\\Projects\\软件开发",
          mode: "local",
        } as unknown as projectClient.RegisteredProject,
        {
          repository: "local/projects-root",
          repoDir: "F:\\Projects",
          mode: "local",
        } as unknown as projectClient.RegisteredProject,
      ],
    });
    const user = userEvent.setup();
    renderWithProviders(<ConversationPanel open onClose={vi.fn()} />);

    const input = await screen.findByTestId("task-search-input");
    await user.type(input, "软件开发");
    const group = await screen.findByTestId("conversation-panel-projects");
    expect(within(group).getByText("软件开发")).toBeInTheDocument();
    expect(screen.queryByTestId("conversation-panel-empty")).not.toBeInTheDocument();
  });

  it("#2169 renders readable account alerts with expandable raw diagnostic and recovery hint", async () => {
    vi.spyOn(platformClient, "fetchAccountPool").mockResolvedValue({
      source: "magpie",
      monitoring: true,
      summary: {
        total_accounts: 1,
        dispatchable_accounts: 0,
        cooling_accounts: 1,
        best_headroom_pct: 0,
        earliest_capacity_at: null,
      },
      accounts: [],
      budget: null,
      policy: {},
      alerts: {
        active: [
          {
            code: "failed_fresh_token_share",
            severity: "warning",
            subject: "pool",
            detail: "failed_fresh_token_share=0.62 threshold=0.35",
            since: 1,
          },
          {
            code: "goal_hygiene",
            severity: "info",
            subject: "goals",
            detail: "goal_hygiene={stale: 12, threshold=5}",
            since: 1,
          },
          {
            code: "unpriced_usage_obs_ratio",
            severity: "warning",
            subject: "usage",
            detail: "unpriced_usage_obs_ratio=0.4",
            since: 1,
          },
        ],
        recent: [],
      },
    });

    const user = userEvent.setup();
    renderWithProviders(<AccountsPage />);

    const first = await screen.findByTestId("pool-alert-failed_fresh_token_share");
    expect(first).toHaveTextContent("近期新增调用中失败占比较高");
    expect(first).toHaveTextContent("警告");
    expect(within(first).getByRole("link", { name: "查看运行记录" })).toHaveAttribute("href", "/runs");

    await user.click(within(first).getByText("原始诊断详情"));
    expect(first).toHaveTextContent("failed_fresh_token_share=0.62 threshold=0.35");

    expect(screen.getByTestId("pool-alert-goal_hygiene")).toHaveTextContent("部分目标存在积压或待整理状态");
    expect(screen.getByTestId("pool-alert-unpriced_usage_obs_ratio")).toHaveTextContent("部分用量记录缺少价格信息");
    expect(screen.getByTestId("pool-recovery-hint")).toBeInTheDocument();
  });

  it("#2172 persists queued expansion state in sessionStorage", async () => {
    const user = userEvent.setup();
    const tasks = [makeTask({ id: "q-1", state: "WAITING_FOR_OWNER", blocker: undefined })];
    const { unmount } = renderWithProviders(
      <TaskInbox tasks={tasks} isLoading={false} isError={false} />,
      { initialEntries: ["/tasks"] },
    );

    const queued = screen.getByTestId("section-queued") as HTMLDetailsElement;
    expect(queued.open).toBe(false);
    await user.click(within(queued).getByText("排队等待执行"));
    await waitFor(() => expect(queued.open).toBe(true));

    unmount();
    renderWithProviders(
      <TaskInbox tasks={tasks} isLoading={false} isError={false} />,
      { initialEntries: ["/tasks"] },
    );
    expect((screen.getByTestId("section-queued") as HTMLDetailsElement).open).toBe(true);
  });

  it("#2174 distinguishes offline paused fetch from ordinary loading", async () => {
    const client = new QueryClient({
      defaultOptions: {
        queries: { retry: false, networkMode: "online" },
      },
    });
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    onlineManager.setOnline(false);
    try {
      render(
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={["/runs"]}>
            <RunsPage />
          </MemoryRouter>
        </QueryClientProvider>,
      );
      const offline = await screen.findByTestId("runs-offline");
      expect(offline).toHaveTextContent("当前处于离线状态，读取已暂停");
      expect(offline).toHaveTextContent("不代表没有运行记录");
      expect(screen.queryByTestId("runs-loading")).not.toBeInTheDocument();
    } finally {
      onlineManager.setOnline(true);
    }
  });

  it("#2175 reports unknown change evidence rather than empty on timeout/interruption", () => {
    renderWithProviders(
      <ChangesPanel changes={[]} taskState="INTERRUPTED" failureClassification="codex_timeout" />,
    );
    const empty = screen.getByTestId("changes-empty");
    expect(empty).toHaveTextContent("变更证据未采集或状态未知");
    expect(empty).not.toHaveTextContent("暂无文件变更。");
  });

  it("#2175 keeps clean empty copy for normal completed tasks", () => {
    renderWithProviders(<ChangesPanel changes={[]} taskState="COMPLETED" />);
    expect(screen.getByTestId("changes-empty")).toHaveTextContent("暂无文件变更。");
  });
});
