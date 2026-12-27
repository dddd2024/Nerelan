import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useRetryGoalStep } from "@/hooks/use-platform";
import { Link, MemoryRouter, Route, Routes } from "react-router";
import * as platformClient from "@/lib/platform-client";
import userEvent from "@testing-library/user-event";
import { renderWithProviders } from "./test-utils";
import {
  planExistingGoal,
  saveGoalConfiguration,
} from "@/lib/goal-continuation-operation";
import {
  __setMockGoalStatus,
  captureInboxItem,
  promoteInboxItem,
  type PlatformGoal,
} from "@/lib/platform-client";
import { ApprovalsPage } from "@/routes/approvals";

const DEMO_GOAL_ID = "goal-demo-platform";

function goalFixture(status: PlatformGoal["status"] = "DRAFT"): PlatformGoal {
  return {
    id: "goal-conflict-test",
    title: "Conflict test",
    objective: "Verify fail-closed continuation behavior.",
    repository: "dddd2024/Nerelan",
    status,
    revision: 7,
    spec_markdown: "# Spec",
    plan_markdown: "# Plan\n\nExact current plan.",
    tasks: [],
    acceptance_criteria: ["Use exact revision"],
    artifact_digest: "fixture",
    executor_kind: "deterministic_fixture",
    orchestration_mode: "single",
    binding_ref: "",
    window_id: "",
    created_at: "2026-09-11T00:00:00Z",
    updated_at: "2026-09-11T00:00:00Z",
  };
}

function jsonResponse(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("Approvals continuation page", () => {
  beforeEach(() => {
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
    __setMockGoalStatus(DEMO_GOAL_ID, {
      status: "DRAFT",
      revision: 2,
      plan_markdown: "",
      acceptance_criteria: ["任务可恢复", "结果可审查"],
      executor_kind: "deterministic_fixture",
      orchestration_mode: "single",
      binding_ref: "",
      tasks: [],
      task_links: [],
      window_id: "",
    });
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
  });

  it("deep-links the same Goal through Plan and the start card", async () => {
    const user = userEvent.setup();
    renderWithProviders(<ApprovalsPage />, {
      initialEntries: [`/approvals?goal=${DEMO_GOAL_ID}`],
    });

    await waitFor(() =>
      expect(
        screen.getAllByText("完善无人值守多 Agent 平台").length,
      ).toBeGreaterThan(0),
    );
    expect(screen.getAllByText("草稿").length).toBeGreaterThan(0);
    expect(screen.getByTestId("approval-plan-button")).toBeInTheDocument();

    await user.click(screen.getByTestId("approval-plan-button"));
    await waitFor(() => expect(screen.getByTestId("start-card")).toBeInTheDocument());
    expect(screen.getByTestId("approval-plan")).toHaveTextContent(
      "实现并验证目标",
    );
    expect(screen.queryByTestId("approval-approve-button")).not.toBeInTheDocument();

    await waitFor(() => expect(screen.getByTestId("start-bounds")).toHaveTextContent("只做这一次"));
    expect(screen.getByTestId("start-preset-continuous")).toHaveAttribute("aria-checked", "false");
    expect(screen.queryByTestId("start-preset-week")).not.toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId("start-button")).toBeEnabled());
    expect(screen.getByTestId("start-preflight")).toHaveTextContent("检查通过，可以开始。");
    await user.click(screen.getByTestId("start-button"));
    await waitFor(() => expect(screen.getByText("运行中")).toBeInTheDocument());

    expect(screen.queryByTestId("approval-plan-button")).not.toBeInTheDocument();
    expect(screen.queryByTestId("start-card")).not.toBeInTheDocument();
    expect(screen.queryByTestId("approval-launch-button")).not.toBeInTheDocument();
  });

  it("keeps the replan path for an old approved Goal without querying the retired policy", async () => {
    __setMockGoalStatus(DEMO_GOAL_ID, { status: "APPROVED" });
    const policy = vi.spyOn(platformClient, "fetchApprovedPolicyIfConfigured");
    renderWithProviders(<ApprovalsPage />, { initialEntries: [`/approvals?goal=${DEMO_GOAL_ID}`] });

    expect(await screen.findByTestId("approval-legacy-approved")).toHaveTextContent("重新生成计划");
    expect(screen.getByRole("button", { name: "编辑目标配置" })).toBeInTheDocument();
    expect(screen.queryByTestId("approval-launch-button")).not.toBeInTheDocument();
    expect(policy).not.toHaveBeenCalled();
  });

  it("collapses to a single actionable empty state when the queue is empty and nothing is selected", async () => {
    __setMockGoalStatus(DEMO_GOAL_ID, { status: "RUNNING" });
    renderWithProviders(<ApprovalsPage />);

    expect(await screen.findByTestId("approval-empty")).toBeInTheDocument();
    expect(screen.getByText("当前没有待处理的目标")).toBeInTheDocument();
    /*
     * A queue rail reading "0 项" next to a pane instructing the operator to
     * "select a Goal" is a contradictory state (`#448` §9) — the collapsed
     * state must not keep either half of that pair on screen.
     */
    expect(screen.queryByTestId("approval-pending-list")).not.toBeInTheDocument();
    expect(screen.queryByText(/从左侧选择一个目标/)).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "查看所有目标" })).toHaveAttribute("href", "/goals");
    expect(screen.getByRole("link", { name: "打开想法收件箱" })).toHaveAttribute("href", "/inbox");
  });

  it("keeps a deep-linked Goal visible after it leaves the pending queue", async () => {
    __setMockGoalStatus(DEMO_GOAL_ID, { status: "RUNNING" });
    renderWithProviders(<ApprovalsPage />, {
      initialEntries: [`/approvals?goal=${DEMO_GOAL_ID}`],
    });

    /*
     * Live server truth outranks the empty-queue presentation: the Goal moved
     * on from the queue, so the operator must still be able to see where it
     * went instead of losing it behind an empty state.
     */
    expect(await screen.findByTestId("approval-goal-detail")).toBeInTheDocument();
    expect(screen.getAllByText("运行中").length).toBeGreaterThan(0);
    expect(screen.queryByRole("link", { name: "查看执行记录" })).not.toBeInTheDocument();
    expect(screen.queryByTestId("approval-empty")).not.toBeInTheDocument();
    expect(screen.getByText(/该目标当前不在待处理队列中/)).toBeInTheDocument();
    expect(screen.getByText(/当前状态只读/)).toBeInTheDocument();
  });

  it("shows the exact current plan and multiple pending Goals before approval", async () => {
    __setMockGoalStatus(DEMO_GOAL_ID, {
      status: "PLANNED",
      plan_markdown: "# Plan\n\nExact plan visible before approval.",
      acceptance_criteria: ["Exact criterion"],
    });
    const captured = await captureInboxItem({
      objective: "Second pending approval",
      repository: "dddd2024/Nerelan",
    });
    await promoteInboxItem(captured.id);

    renderWithProviders(<ApprovalsPage />, {
      initialEntries: ["/approvals"],
    });

    const pendingList = await screen.findByTestId("approval-pending-list");
    expect(pendingList.querySelectorAll("button").length).toBeGreaterThanOrEqual(2);
    await userEvent.click(screen.getByTestId(`approval-goal-${DEMO_GOAL_ID}`));
    await waitFor(() =>
      expect(screen.getByText("Exact criterion")).toBeInTheDocument(),
    );
    expect(screen.getByTestId("approval-plan")).toHaveTextContent(
      "Exact plan visible before approval.",
    );
  });

  function historyGoal(status: PlatformGoal["status"] = "BLOCKED") {
    return {
      ...goalFixture(status),
      id: "goal/a&b",
      task_links: [{ task_id: "task-1", plan_task_id: "step-1", status: "FAILED", title: "Check" }],
    };
  }

  function mountHistory() {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/approvals?goal=goal%2Fa%26b"]}><ApprovalsPage /></MemoryRouter>
      </QueryClientProvider>,
    );
    return client;
  }

  it("links an exact read-only Goal with an execution to its history", async () => {
    vi.spyOn(platformClient, "fetchGoal").mockResolvedValue(historyGoal());
    mountHistory();
    expect(await screen.findByRole("link", { name: "查看执行记录" })).toHaveAttribute("href", "/?goal=goal%2Fa%26b");
  });

  it("does not add the history entry to a pending draft even with a task link", async () => {
    vi.spyOn(platformClient, "fetchGoal").mockResolvedValue(historyGoal("DRAFT"));
    mountHistory();
    expect(await screen.findByTestId("approval-goal-detail")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "查看执行记录" })).not.toBeInTheDocument();
  });

  it("keeps an ordinary cached read-only detail during a temporary failure without linking unverified history", async () => {
    const goal = historyGoal();
    const read = vi.spyOn(platformClient, "fetchGoal").mockResolvedValue(goal);
    const client = mountHistory();
    expect(await screen.findByRole("link", { name: "查看执行记录" })).toBeInTheDocument();
    read.mockRejectedValue(new platformClient.PlatformClientError(503, "temporary", "", false));
    await act(async () => { await client.invalidateQueries({ queryKey: ["goals", goal.id] }); });
    await waitFor(() => expect(client.getQueryState(["goals", goal.id])?.error).toMatchObject({ status: 503 }));
    await waitFor(() => expect(screen.queryByRole("link", { name: "查看执行记录" })).not.toBeInTheDocument());
    expect(screen.getByTestId("approval-goal-detail")).toBeInTheDocument();
  });

  it.each([401, 403])("hides a previously read Goal after denied refresh %s and subsequent temporary failure", async (status) => {
    const goal = historyGoal();
    const read = vi.spyOn(platformClient, "fetchGoal").mockResolvedValue(goal);
    const client = mountHistory();
    const refresh = async () => { await act(async () => { await client.invalidateQueries({ queryKey: ["goals", goal.id] }); }); };
    expect(await screen.findByTestId("approval-goal-detail")).toBeInTheDocument();
    read.mockRejectedValue(new platformClient.PlatformClientError(status, "forbidden"));
    await refresh();
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(client.getQueryState(["goals", goal.id])?.error).toMatchObject({ status });
    expect(screen.queryByTestId("approval-goal-detail")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "查看执行记录" })).not.toBeInTheDocument();

    const readsBeforeCacheWrite = read.mock.calls.length;
    // A legitimate earlier continuation's completion can still write the shared query cache.
    await act(async () => { client.setQueryData(["goals", goal.id], goal); });
    expect(client.getQueryState(["goals", goal.id])?.status).toBe("success");
    expect(read.mock.calls.length).toBe(readsBeforeCacheWrite);
    await waitFor(() => expect(screen.queryByTestId("approval-goal-detail")).not.toBeInTheDocument());
    expect(screen.queryByRole("link", { name: "查看执行记录" })).not.toBeInTheDocument();

    const readsBeforeTemporary = read.mock.calls.length;
    read.mockRejectedValue(new platformClient.PlatformClientError(503, "temporary", "", false));
    await refresh();
    await waitFor(() => expect(client.getQueryState(["goals", goal.id])?.error).toMatchObject({ status: 503 }));
    expect(read.mock.calls.length).toBeGreaterThan(readsBeforeTemporary);
    expect(client.getQueryData(["goals", goal.id])).toMatchObject({ id: goal.id });
    await waitFor(() => expect(screen.queryByTestId("approval-goal-detail")).not.toBeInTheDocument());
    expect(screen.queryByRole("link", { name: "查看执行记录" })).not.toBeInTheDocument();

    read.mockResolvedValue(goal);
    await refresh();
    expect(await screen.findByTestId("approval-goal-detail")).toBeInTheDocument();
    expect(await screen.findByRole("link", { name: "查看执行记录" })).toHaveAttribute("href", "/?goal=goal%2Fa%26b");
  });

  function mountRoutes(client: QueryClient, initial: string) {
    function HomeRetry() {
      const retry = useRetryGoalStep(historyGoal().id);
      return <button onClick={() => retry.mutate({ planTaskId: "step-1", revision: 7 })}>Retry step</button>;
    }
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={[initial]}>
          <Link to="/">Home</Link>
          <Link to="/approvals?goal=goal%2Fa%26b">Approval A</Link>
          <Routes>
            <Route path="/" element={<HomeRetry />} />
            <Route path="/approvals" element={<ApprovalsPage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const user = userEvent.setup();
    return (name: string) => user.click(screen.getByRole("link", { name }));
  }

  function expectHidden() {
    expect(screen.queryByTestId("approval-goal-detail")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "查看执行记录" })).not.toBeInTheDocument();
  }

  it.each([401, 403])("retains %s across unmount and a delayed Home retry completion", async (status) => {
    const goal = historyGoal();
    const queryKey = ["goals", goal.id];
    const client = new QueryClient();
    let finish!: (value: PlatformGoal) => void;
    const retry = vi.spyOn(platformClient, "retryGoalStep").mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
    const read = vi.spyOn(platformClient, "fetchGoal").mockResolvedValue(goal);
    const navigate = mountRoutes(client, "/");
    await userEvent.click(screen.getByText("Retry step"));
    await waitFor(() => expect(retry).toHaveBeenCalledOnce());
    await navigate("Approval A");
    await screen.findByTestId("approval-goal-detail");
    read.mockRejectedValueOnce(new platformClient.PlatformClientError(status, "denied", "", false));
    await act(async () => { await client.invalidateQueries({ queryKey, exact: true }); });
    await screen.findByRole("alert");
    expectHidden();
    await navigate("Home");
    await act(async () => { finish({ ...goal, title: "Late retry" }); });
    await waitFor(() => expect(client.getQueryData(queryKey)).toMatchObject({ title: "Late retry" }));
    expect(client.getQueryState(queryKey)).toMatchObject({ status: "success", isInvalidated: true });

    let fail!: (error: Error) => void;
    read.mockReturnValueOnce(new Promise((_, reject) => { fail = reject; }));
    await navigate("Approval A");
    await waitFor(() => expect(read).toHaveBeenCalledTimes(3));
    expectHidden();
    await act(async () => { fail(new platformClient.PlatformClientError(503, "temporary", "", false)); });
    await screen.findByRole("alert");
    expect(client.getQueryState(queryKey)?.error).toMatchObject({ status: 503 });
    expectHidden();
    await userEvent.click(screen.getByRole("button", { name: "重试" }));
    expect(await screen.findByRole("link", { name: "查看执行记录" })).toHaveAttribute("href", "/?goal=goal%2Fa%26b");
    expect(read).toHaveBeenCalledTimes(4);
  });

  it("remembers a completed denial for another goal until an exact matching detail read", async () => {
    const goal = historyGoal();
    const queryKey = ["goals", goal.id];
    const client = new QueryClient();
    const read = vi.spyOn(platformClient, "fetchGoal").mockImplementation(async id => ({ ...goal, id }));
    const navigate = mountRoutes(client, "/approvals?goal=B");
    const history = () => screen.findByRole("link", { name: "查看执行记录" });
    expect(await history()).toHaveAttribute("href", "/?goal=B");
    await act(async () => {
      const denied = new platformClient.PlatformClientError(403, "denied");
      await expect(client.fetchQuery({ queryKey, queryFn: async () => { throw denied; }, retry: false })).rejects.toBe(denied);
      for (const suffix of ["snapshot", "timeline"]) {
        await client.fetchQuery({ queryKey: [...queryKey, suffix], queryFn: async () => goal });
      }
      await client.fetchQuery({ queryKey, queryFn: async () => ({ ...goal, id: "B" }) });
      client.setQueryData(queryKey, goal);
    });
    expect(await history()).toHaveAttribute("href", "/?goal=B");
    await navigate("Approval A");
    expect(read).toHaveBeenCalledOnce();
    expectHidden();
    await userEvent.click(screen.getByRole("button", { name: "重试" }));
    expect(await history()).toHaveAttribute("href", "/?goal=goal%2Fa%26b");
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("keeps terminal Goals read-only and labels completion as awaiting review", async () => {
    __setMockGoalStatus(DEMO_GOAL_ID, { status: "COMPLETED" });
    renderWithProviders(<ApprovalsPage />, {
      initialEntries: [`/approvals?goal=${DEMO_GOAL_ID}`],
    });

    await waitFor(() => expect(screen.getByText("执行完成，待审查")).toBeInTheDocument());
    expect(screen.queryByText("已完成")).not.toBeInTheDocument();
    expect(screen.getByText(/当前状态只读/)).toBeInTheDocument();
    expect(screen.queryByTestId("approval-plan-button")).not.toBeInTheDocument();
    expect(screen.queryByTestId("approval-approve-button")).not.toBeInTheDocument();
    expect(screen.queryByTestId("approval-launch-button")).not.toBeInTheDocument();
  });

  it("preserves unsaved configuration when the background Goal list refresh fails", async () => {
    const fetchGoals = platformClient.fetchGoals;
    let failRefresh = false;
    vi.spyOn(platformClient, "fetchGoals").mockImplementation(() => failRefresh
      ? Promise.reject(new Error("Goal list temporarily unavailable")) : fetchGoals());
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    render(<QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/approvals?goal=${DEMO_GOAL_ID}`]}><ApprovalsPage /></MemoryRouter>
    </QueryClientProvider>);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "编辑目标配置" }));
    await user.clear(screen.getByLabelText("目标规格"));
    await user.type(screen.getByLabelText("目标规格"), "My unsaved specification");
    failRefresh = true;
    await act(async () => { await client.invalidateQueries({ queryKey: ["goals"], exact: true }); });
    expect(await screen.findByRole("alert")).toHaveTextContent("Goal list temporarily unavailable");
    expect(screen.getByLabelText("目标规格")).toHaveValue("My unsaved specification");
    expect(screen.getByTestId("approval-plan-button")).toBeDisabled();
    expect((await platformClient.fetchGoal(DEMO_GOAL_ID)).objective).not.toBe("My unsaved specification");
  });

  it("maps an explicit Goal revision/state mismatch to the fail-closed continuation error", async () => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
    const fetchMock = vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(jsonResponse({ error: "goal_revision_or_state_mismatch" }, 409));

    await expect(planExistingGoal(goalFixture())).rejects.toMatchObject({
      code: "goal_revision_conflict",
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/api\/goals\/goal-conflict-test\/plan$/);
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toMatchObject({ expected_revision: 7 });
  });

  it("maps an explicit Goal configuration state conflict to the fail-closed continuation error", async () => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      jsonResponse({ error: "goal_configuration_not_editable" }, 409),
    );
    const goal = goalFixture("APPROVED");

    await expect(saveGoalConfiguration(goal, {
      objective: goal.objective,
      repository: goal.repository,
      executor_kind: goal.executor_kind,
      orchestration_mode: goal.orchestration_mode,
      binding_ref: goal.binding_ref,
    })).rejects.toMatchObject({
      code: "goal_revision_conflict",
    });
  });

  it("preserves an actionable operational 409 instead of fabricating a revision conflict", async () => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      jsonResponse({ error: "repository_workspace_unconfigured" }, 409),
    );

    let observed: unknown;
    try {
      await planExistingGoal(goalFixture());
    } catch (error) {
      observed = error;
    }

    expect(observed).toBeInstanceOf(platformClient.PlatformClientError);
    expect(observed).toMatchObject({
      status: 409,
      code: "repository_workspace_unconfigured",
    });
  });
});
