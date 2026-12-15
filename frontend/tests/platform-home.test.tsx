import {
  focusManager,
  onlineManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { MemoryRouter, type MemoryRouterProps } from "react-router";
import { type ReactNode, useState } from "react";
import { act, render as rtlRender, type RenderOptions } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, type Mock, vi } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import * as platformClient from "@/lib/platform-client";
import { __setMockGoalStatus } from "@/lib/platform-client";
import { HomePage } from "@/routes/home";
import type { PlatformGoal, PlatformGoalTimeline } from "@/lib/platform-client";

const DEMO_ID = "goal-demo-platform";
const ts = "2026-01-01T00:00:00Z";

const COMPLETED_LINKS = [
  { task_id: "t1", plan_task_id: "T001", status: "READY_FOR_REVIEW", title: "分析目标与代码库" },
  { task_id: "t2", plan_task_id: "T002", status: "READY_FOR_REVIEW", title: "实现协调与恢复链路" },
  { task_id: "t3", plan_task_id: "T003", status: "READY_FOR_REVIEW", title: "验证并准备证据" },
] as const;

const BLOCKED_LINKS = [
  { task_id: "t1", plan_task_id: "T001", status: "FAILED", title: "分析目标与代码库" },
  { task_id: "t2", plan_task_id: "T002", status: "QUEUED", title: "实现协调与恢复链路" },
  { task_id: "t3", plan_task_id: "T003", status: "QUEUED", title: "验证并准备证据" },
] as const;

const CANCELLED_LINKS = [
  { task_id: "t1", plan_task_id: "T001", status: "CANCELLED", title: "分析目标与代码库" },
  { task_id: "t2", plan_task_id: "T002", status: "RUNNING", title: "实现协调与恢复链路" },
  { task_id: "t3", plan_task_id: "T003", status: "QUEUED", title: "验证并准备证据" },
] as const;

const RUNNING_LINKS = [
  { task_id: "t1", plan_task_id: "T001", status: "READY_FOR_REVIEW", title: "分析目标与代码库" },
  { task_id: "t2", plan_task_id: "T002", status: "RUNNING", title: "实现协调与恢复链路" },
  { task_id: "t3", plan_task_id: "T003", status: "QUEUED", title: "验证并准备证据" },
] as const;

const RUNNING_GOAL: PlatformGoal = {
  id: DEMO_ID,
  title: "完善无人值守多 Agent 平台",
  objective: "目标 A",
  status: "RUNNING",
  repository: "dddd2024/reverse-agent",
  revision: 1,
  spec_markdown: "",
  plan_markdown: "",
  tasks: [],
  acceptance_criteria: [],
  artifact_digest: "",
  executor_kind: "opencode",
  orchestration_mode: "single",
  binding_ref: "",
  window_id: "",
  task_links: [...RUNNING_LINKS],
  created_at: ts,
  updated_at: ts,
};

const SIBLING_GOALS = [
  { id: "goal-two", title: "目标二", objective: "目标 B", status: "COMPLETED" as const, task_links: [] },
  { id: "goal-three", title: "目标三", objective: "目标 C", status: "APPROVED" as const, task_links: [] },
  { id: "goal-four", title: "目标四", objective: "目标 D", status: "DRAFT" as const, task_links: [] },
];

function makeGoal(status: PlatformGoal["status"], links: PlatformGoal["task_links"]) {
  return {
    ...RUNNING_GOAL,
    status,
    task_links: links,
  };
}

function makeClient(options: { staleTime?: number } = {}) {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        gcTime: Infinity,
        staleTime: options.staleTime ?? 0,
      },
    },
  });
}

function Wrapper({
  children,
  initialEntries,
  factory,
}: { children: ReactNode; initialEntries?: string[]; factory: () => QueryClient }) {
  const client = useState(factory)[0];
  const initial: MemoryRouterProps = { initialEntries: initialEntries ?? [`/?goal=${DEMO_ID}`] };
  return (
    <QueryClientProvider client={client}>
      <MemoryRouter {...initial}>{children}</MemoryRouter>
    </QueryClientProvider>
  );
}

function render(
  ui: ReactNode,
  opts: RenderOptions & { factory: () => QueryClient; initialEntries?: string[] },
) {
  const { factory, initialEntries, ...restOpts } = opts;
  return rtlRender(
    ui as Parameters<typeof rtlRender>[0],
    {
      wrapper: ({ children }: { children: ReactNode }) => (
        <Wrapper factory={factory} initialEntries={initialEntries}>{children}</Wrapper>
      ),
      ...restOpts,
    },
  );
}

function seededHomeClient(): QueryClient {
  const c = makeClient({ staleTime: 60_000 });
  c.setQueryData(["goals"], [
    RUNNING_GOAL,
    ...SIBLING_GOALS.map((sibling) => ({ ...RUNNING_GOAL, ...sibling })),
  ]);
  c.setQueryData(["goals", DEMO_ID], RUNNING_GOAL);
  return c;
}

function seedPollingClientFull(): {
  client: QueryClient;
  goalSpy: Mock;
} {
  const goalSpy = vi.spyOn(platformClient, "fetchGoal" as never) as unknown as Mock;
  const c = makeClient({ staleTime: 0 });
  c.setQueryData(["goals"], [
    RUNNING_GOAL,
    ...SIBLING_GOALS.map((sibling) => ({ ...RUNNING_GOAL, ...sibling })),
  ]);
  c.setQueryData(["goals", DEMO_ID], { ...RUNNING_GOAL });
  return { client: c, goalSpy };
}

async function homeReady() {
  render(<HomePage />, { factory: () => seededHomeClient() });
  await waitFor(() => expect(screen.getByTestId("goal-thread")).toBeInTheDocument(), { timeout: 4000 });
}

/** The goal page's one state label in the header (the thread itself carries per-attempt state). */
function goalStateLabel() {
  return screen.getByTestId("goal-state-label");
}

function getGoalDetailCacheData(client: QueryClient): PlatformGoal | undefined {
  return client.getQueryData(["goals", DEMO_ID]) as PlatformGoal | undefined;
}

/** Every attempt turn on the goal page reads 完成. */
function allAttemptsDone() {
  const headers = screen.queryAllByTestId("thread-attempt-header");
  return headers.length > 0 && headers.every((header) => header.lastElementChild?.textContent === "完成");
}

function hasTextInCurrentSection(text: string) {
  const section = screen.getByTestId("current-execution-section");
  const all = screen.queryAllByText(text);
  return all.some((el) => section.contains(el));
}

describe("Platform V2 Home Workspace V2", () => {
  beforeEach(() => {
    __setMockGoalStatus(DEMO_ID, { status: "RUNNING", task_links: [...RUNNING_LINKS] });
    vi.spyOn(globalThis.navigator, "onLine", "get").mockReturnValue(true);
    // The greeting follows the hour; pin it so the heading does not depend on when tests run.
    vi.spyOn(Date.prototype, "getHours").mockReturnValue(14);
  });

  afterEach(() => {
    vi.useRealTimers();
    focusManager.setFocused(undefined);
    onlineManager.setOnline(true);
    vi.restoreAllMocks();
  });

  it("opens on the composer with recent goals and selects no goal by itself", async () => {
    render(<HomePage />, { factory: () => seededHomeClient(), initialEntries: ["/"] });
    expect(await screen.findByRole("heading", { name: "下午好，今天做点什么？" })).toBeInTheDocument();
    // Screen readers keep the original prompt.
    expect(screen.getByText(/今天想完成什么？/)).toHaveClass("sr-only");
    expect(screen.getByLabelText("描述最终目标")).toBeInTheDocument();
    expect(screen.queryByTestId("active-goal-header")).not.toBeInTheDocument();
    expect(screen.queryByTestId("current-execution-section")).not.toBeInTheDocument();
    const composer = screen.getByTestId("goal-composer-section");
    const recent = screen.getByTestId("recent-goals-section");
    expect(composer.compareDocumentPosition(recent) & Node.DOCUMENT_POSITION_FOLLOWING).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
  });

  it("opens a recent goal as a read-only thread without a new-goal composer", async () => {
    const user = userEvent.setup();
    render(<HomePage />, { factory: () => seededHomeClient(), initialEntries: ["/"] });
    await user.click(await screen.findByRole("button", { name: /完善无人值守多 Agent 平台/ }));
    await waitFor(() => expect(screen.getByTestId("goal-thread")).toBeInTheDocument(), { timeout: 4000 });
    // The Owner's request opens the conversation.
    expect(screen.getByTestId("thread-user-message")).toHaveTextContent("目标 A");
    expect(screen.getByTestId("current-execution-section")).toContainElement(screen.getByTestId("goal-thread"));
    expect(screen.queryByTestId("goal-composer-section")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("描述最终目标")).not.toBeInTheDocument();
    expect(screen.queryByTestId("recent-goals-section")).not.toBeInTheDocument();
    expect(screen.getByLabelText("返回新目标")).toHaveAttribute("href", "/");
  });

  it("keeps Goal delivery details collapsed and its exact run history reachable", async () => {
    const user = userEvent.setup();
    await homeReady();
    const main = screen.getByTestId("platform-home");
    expect(main.querySelector("[class*='grid-cols']")).toBeNull();
    expect(main.querySelector("aside")).toBeNull();
    const details = screen.getByTestId("goal-delivery-details");
    const panel = screen.getByTestId("goal-panel");
    const summary = screen.getByText("步骤与交付", { selector: "summary" });
    expect(details).not.toHaveAttribute("open");
    expect(panel).not.toBeVisible();
    expect(screen.getByRole("link", { name: "查看运行记录" })).toHaveAttribute("href", "/runs?goal=goal-demo-platform");
    await user.click(summary);
    expect(details).toHaveAttribute("open");
    expect(panel).toBeVisible();
    expect(screen.getByTestId("goal-panel-step-T001")).toHaveTextContent("分析目标与代码库");
    expect(within(panel).getAllByRole("link", { name: "查看这一步的运行" })[0]).toHaveAttribute("href", "/runs?task=t1");
    await user.click(summary);
    expect(panel).not.toBeVisible();
    expect(screen.getByTestId("goal-state-label")).toHaveTextContent("进行中");
    expect(main.querySelector('[data-testid="activity-stream-slot"]')).toBeNull();
    expect(screen.queryByText("Multi-agent workspace")).not.toBeInTheDocument();
    expect(screen.queryByText(/能力$/)).not.toBeInTheDocument();
  });

  it("does not show an empty delivery disclosure for a goal without steps", async () => {
    const client = seededHomeClient();
    __setMockGoalStatus(DEMO_ID, { status: "RUNNING", task_links: [] });
    const goal = makeGoal("RUNNING", []);
    client.setQueryData(["goals", DEMO_ID], goal);
    client.setQueryData<PlatformGoalTimeline>(["goals", DEMO_ID, "timeline"], { goal, steps: [], plan: [] });
    render(<HomePage />, { factory: () => client });
    expect(await screen.findByTestId("goal-thread")).toBeInTheDocument();
    expect(screen.queryByTestId("goal-delivery-details")).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "查看运行记录" })).toHaveAttribute("href", "/runs?goal=goal-demo-platform");
  });

  it("shows authoritative current-execution state from the selected goal detail", async () => {
    await homeReady();
    const goalTitle = screen.getByRole("heading", { name: "完善无人值守多 Agent 平台" });
    expect(goalTitle).toBeInTheDocument();
    const currentSection = screen.getByTestId("current-execution-section");
    expect(currentSection).toContainElement(screen.getByTestId("goal-panel"));
    expect(screen.getByTestId("goal-panel-step-T001")).toHaveTextContent("分析目标与代码库");
    expect(screen.getByTestId("goal-panel-step-T003")).toHaveTextContent("验证并准备证据");
    // One turn per attempt: done, running, then the one that has not started.
    const states = screen.getAllByTestId("thread-attempt-header").map((header) => header.lastElementChild?.textContent);
    expect(states).toHaveLength(3);
    expect(states[0]).toBe("完成");
    expect(states[2]).toBe("等待开始");
    expect(goalStateLabel()).toHaveTextContent("进行中");
  });

  it("labels a completed current goal as execution complete and awaiting review", async () => {
    const completed = makeGoal("COMPLETED", [...COMPLETED_LINKS]);
    const client = makeClient({ staleTime: 60_000 });
    client.setQueryData(["goals"], [completed]);
    client.setQueryData(["goals", DEMO_ID], completed);

    render(<HomePage />, { factory: () => client });

    await waitFor(() => expect(screen.getByTestId("goal-state-label")).toBeInTheDocument());
    expect(screen.getByTestId("goal-state-label")).toHaveTextContent("待审查");
    expect(screen.getByTestId("goal-state-label")).toHaveClass("text-ra-status-running");
    for (const header of screen.getAllByTestId("thread-attempt-header")) expect(header).toHaveTextContent("完成");
    expect(screen.queryByText("结果已验证")).not.toBeInTheDocument();
  });

  it("labels a blocked current goal with its semantic status", async () => {
    const blocked = makeGoal("BLOCKED", [...BLOCKED_LINKS]);
    const client = makeClient({ staleTime: 60_000 });
    client.setQueryData(["goals"], [blocked]);
    client.setQueryData(["goals", DEMO_ID], blocked);

    render(<HomePage />, { factory: () => client });

    await waitFor(() => expect(screen.getByTestId("goal-state-label")).toBeInTheDocument());
    expect(screen.getByTestId("goal-state-label")).toHaveTextContent("已停下");
    expect(screen.getByTestId("goal-state-label")).toHaveClass("text-ra-status-error");
    // One alert, on the attempt that stopped.
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    expect(screen.getByTestId("thread-stop")).toHaveAttribute("role", "alert");
  });

  it("distinguishes selected-detail loading from the empty state", async () => {
    const detailRequest = new Promise<PlatformGoal>(() => undefined);
    const goalSpy = vi.spyOn(platformClient, "fetchGoal" as never) as unknown as Mock;
    goalSpy.mockReturnValue(detailRequest);
    const client = makeClient({ staleTime: 60_000 });
    client.setQueryData(["goals"], [RUNNING_GOAL]);

    render(<HomePage />, { factory: () => client });

    expect(await screen.findByText("正在加载所选目标的执行进度…")).toHaveAttribute("role", "status");
    expect(screen.queryByText("第一个目标会在这里显示 Agent 的执行进度。")).not.toBeInTheDocument();
  });

  it("shows an accessible selected-detail error and recovers through query retry", async () => {
    const goalSpy = vi.spyOn(platformClient, "fetchGoal" as never) as unknown as Mock;
    goalSpy.mockRejectedValueOnce(new Error("raw provider payload must stay hidden"));
    goalSpy.mockResolvedValueOnce(RUNNING_GOAL);
    const client = makeClient({ staleTime: 60_000 });
    client.setQueryData(["goals"], [RUNNING_GOAL]);

    render(<HomePage />, { factory: () => client });

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("当前所选目标的执行进度暂时无法加载，请重试。");
    expect(alert).not.toHaveTextContent("raw provider payload must stay hidden");
    const retry = screen.getByRole("button", { name: "重试加载当前目标" });
    await userEvent.setup().click(retry);

    await waitFor(() => expect(screen.getByTestId("goal-thread")).toBeInTheDocument());
    expect(goalSpy).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("greets late at night without asking what to do today", async () => {
    vi.spyOn(Date.prototype, "getHours").mockReturnValue(3);
    render(<HomePage />, { factory: () => seededHomeClient(), initialEntries: ["/"] });
    expect(await screen.findByRole("heading", { name: "夜深了，有什么要做的？" })).toBeInTheDocument();
  });

  it("creates an inert Goal for review without activating a window", async () => {
    // The composer lives on the empty home; goal pages no longer dock it.
    render(<HomePage />, { factory: () => seededHomeClient(), initialEntries: ["/"] });
    await screen.findByRole("heading", { name: "下午好，今天做点什么？" });
    const create = vi.spyOn(platformClient, "createGoalDraftRecord");
    const automaticStart = vi.spyOn(platformClient, "startGoal");
    const user = userEvent.setup();
    const submit = screen.getByLabelText("创建并审阅目标");
    expect(submit).toBeDisabled();
    await user.type(screen.getByLabelText("描述最终目标"), "完成一个可以恢复的多 Agent 任务");
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    expect(submit).toBeEnabled();
    await user.click(submit);
    await waitFor(() => expect(create).toHaveBeenCalledTimes(1));
    const created = await create.mock.results[0].value;
    expect(created.status).toBe("DRAFT");
    expect(created.task_links).toEqual([]);
    expect(created.window_id).toBe("");
    expect(automaticStart).not.toHaveBeenCalled();
  });

  it("advances RUNNING to completed/review state via React Query polling without manual cache writes", async () => {
    vi.useFakeTimers();
    const { client, goalSpy } = seedPollingClientFull();

    render(<HomePage />, { factory: () => client });

    expect(goalStateLabel()).toHaveTextContent("进行中");
    goalSpy.mockClear();

    __setMockGoalStatus(DEMO_ID, { status: "COMPLETED", task_links: [...COMPLETED_LINKS] });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_600);
    });

    expect(getGoalDetailCacheData(client)?.status).toBe("COMPLETED");
    expect(goalStateLabel()).toHaveTextContent("待审查");
    expect(allAttemptsDone()).toBe(true);
    expect(hasTextInCurrentSection("结果已验证")).toBe(false);
    expect(goalSpy).toHaveBeenCalledTimes(1);
  });

  it("advances RUNNING to BLOCKED state via React Query polling without manual cache writes", async () => {
    vi.useFakeTimers();
    const { client, goalSpy } = seedPollingClientFull();

    render(<HomePage />, { factory: () => client });

    expect(goalStateLabel()).toHaveTextContent("进行中");
    goalSpy.mockClear();

    __setMockGoalStatus(DEMO_ID, { status: "BLOCKED", task_links: [...BLOCKED_LINKS] });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_600);
    });

    expect(getGoalDetailCacheData(client)?.status).toBe("BLOCKED");
    expect(goalStateLabel()).toHaveTextContent("已停下");
    expect(screen.getByTestId("thread-stop")).toHaveAttribute("role", "alert");
    expect(goalSpy).toHaveBeenCalledTimes(1);
  });

  it("reconciles authoritative state via React Query focus refetch without manual cache writes", async () => {
    const { client, goalSpy } = seedPollingClientFull();

    render(<HomePage />, { factory: () => client });

    await waitFor(() => expect(goalStateLabel()).toHaveTextContent("进行中"), { timeout: 4000 });

    __setMockGoalStatus(DEMO_ID, { status: "COMPLETED", task_links: [...COMPLETED_LINKS] });

    await client.invalidateQueries({ queryKey: ["goals", DEMO_ID], refetchType: "none" });
    goalSpy.mockClear();
    expect(goalSpy).not.toHaveBeenCalled();
    expect(getGoalDetailCacheData(client)?.status).toBe("RUNNING");
    expect(goalStateLabel()).toHaveTextContent("进行中");

    await act(async () => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });

    await waitFor(() => {
      const detailCache = getGoalDetailCacheData(client);
      expect(detailCache?.status).toBe("COMPLETED");
      expect(goalStateLabel()).toHaveTextContent("待审查");
      expect(allAttemptsDone()).toBe(true);
      expect(hasTextInCurrentSection("结果已验证")).toBe(false);
      expect(goalSpy).toHaveBeenCalledTimes(1);
    }, { timeout: 4000 });
  });

  it("reconciles authoritative state via React Query reconnect refetch without manual cache writes", async () => {
    const { client, goalSpy } = seedPollingClientFull();
    const onlineGetter = vi.spyOn(globalThis.navigator, "onLine", "get");

    render(<HomePage />, { factory: () => client });

    await waitFor(() => expect(goalStateLabel()).toHaveTextContent("进行中"), { timeout: 4000 });

    __setMockGoalStatus(DEMO_ID, { status: "BLOCKED", task_links: [...BLOCKED_LINKS] });

    await client.invalidateQueries({ queryKey: ["goals", DEMO_ID], refetchType: "none" });
    goalSpy.mockClear();
    expect(goalSpy).not.toHaveBeenCalled();
    expect(getGoalDetailCacheData(client)?.status).toBe("RUNNING");
    expect(goalStateLabel()).toHaveTextContent("进行中");

    await act(async () => {
      onlineGetter.mockReturnValue(false);
      onlineManager.setOnline(false);
      onlineGetter.mockReturnValue(true);
      onlineManager.setOnline(true);
    });

    await waitFor(() => {
      const detailCache = getGoalDetailCacheData(client);
      expect(detailCache?.status).toBe("BLOCKED");
      expect(goalStateLabel()).toHaveTextContent("已停下");
      expect(screen.getByTestId("thread-stop")).toHaveAttribute("role", "alert");
      expect(goalSpy).toHaveBeenCalledTimes(1);
    }, { timeout: 4000 });
  });

  it("uses the selected goal detail query for Current Execution via reconciliation", async () => {
    vi.useFakeTimers();
    const { client, goalSpy } = seedPollingClientFull();

    render(<HomePage />, { factory: () => client });

    expect(goalStateLabel()).toHaveTextContent("进行中");
    goalSpy.mockClear();

    __setMockGoalStatus(DEMO_ID, { status: "COMPLETED", task_links: [...COMPLETED_LINKS] });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_600);
    });

    expect(hasTextInCurrentSection("分析目标与代码库")).toBe(true);
    expect(hasTextInCurrentSection("验证并准备证据")).toBe(true);
    expect(goalStateLabel()).toHaveTextContent("待审查");
    expect(allAttemptsDone()).toBe(true);
    expect(hasTextInCurrentSection("结果已验证")).toBe(false);
    expect(goalSpy).toHaveBeenCalledTimes(1);
  });

  it("stops active-rate polling once the selected goal reaches a terminal state", async () => {
    vi.useFakeTimers();
    const { client, goalSpy } = seedPollingClientFull();

    render(<HomePage />, { factory: () => client });

    expect(goalStateLabel()).toHaveTextContent("进行中");
    goalSpy.mockClear();

    __setMockGoalStatus(DEMO_ID, { status: "COMPLETED", task_links: [...COMPLETED_LINKS] });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_600);
    });

    expect(getGoalDetailCacheData(client)?.status).toBe("COMPLETED");
    expect(goalStateLabel()).toHaveTextContent("待审查");
    expect(allAttemptsDone()).toBe(true);
    expect(hasTextInCurrentSection("结果已验证")).toBe(false);

    const fetchesDuringTerminal = goalSpy.mock.calls.length;

    __setMockGoalStatus(DEMO_ID, { status: "BLOCKED", task_links: [...CANCELLED_LINKS] });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(7_500);
    });

    expect(goalSpy.mock.calls.length).toBe(fetchesDuringTerminal);
    expect(getGoalDetailCacheData(client)?.status).toBe("COMPLETED");
    expect(goalStateLabel()).not.toHaveTextContent("已停下");
    expect(screen.queryByTestId("thread-stop")).not.toBeInTheDocument();
  });

  it("keeps Recent Goals capped at 5 entries even with more goals", async () => {
    const client = makeClient({ staleTime: 60_000 });
    client.setQueryData(["goals"], Array.from({ length: 7 }, (_, index) => ({
      ...RUNNING_GOAL, id: `goal-${index}`, title: `目标 ${index}`,
    })));
    render(<HomePage />, { factory: () => client, initialEntries: ["/"] });
    const recentSection = await screen.findByTestId("recent-goals-section");
    expect(recentSection.querySelectorAll("button[type='button']")).toHaveLength(5);
  });

  it("keeps Recent Goals status badge colors for COMPLETED, RUNNING, and BLOCKED", async () => {
    const c = makeClient({ staleTime: 60_000 });
    c.setQueryData(["goals"], [
      { ...makeGoal("COMPLETED", [...COMPLETED_LINKS]), id: "goal-completed" },
      { ...makeGoal("RUNNING", [...RUNNING_LINKS]), id: "goal-running" },
      { ...makeGoal("BLOCKED", [...BLOCKED_LINKS]), id: "goal-blocked" },
      { ...RUNNING_GOAL, id: "goal-four", title: "目标四", status: "DRAFT", task_links: [] },
    ]);
    c.setQueryData(["goals", "goal-completed"], { ...makeGoal("COMPLETED", [...COMPLETED_LINKS]), id: "goal-completed" });

    render(<HomePage />, { factory: () => c, initialEntries: ["/"] });

    const recentSection = await screen.findByTestId("recent-goals-section");
    // One state line per row: label, then detail, coloured by tone.
    const done = within(recentSection).getByTestId("goal-progress-line-goal-completed");
    const live = within(recentSection).getByTestId("goal-progress-line-goal-running");
    const stopped = within(recentSection).getByTestId("goal-progress-line-goal-blocked");
    expect(done).toHaveTextContent(/^待审查：/);
    expect(done).toHaveClass("text-ra-status-running");
    expect(live).toHaveTextContent(/^进行中：/);
    expect(live).toHaveClass("text-ra-accent");
    expect(stopped).toHaveTextContent(/^已停下：/);
    expect(stopped).toHaveClass("text-ra-status-error");
    expect(within(recentSection).queryByText("COMPLETED")).not.toBeInTheDocument();
    // The repository is no longer repeated on every row.
    expect(recentSection).not.toHaveTextContent("dddd2024/reverse-agent");
  });

  it("updates Recent goals completion wording without claiming fixture or missing-proof verification", async () => {
    const fixture: PlatformGoal = {
      ...RUNNING_GOAL, id: "goal-fixture", title: "内置夹具目标", executor_kind: "deterministic_fixture",
      task_links: [{ task_id: "fixture-task", plan_task_id: "T001", title: "夹具执行", status: "RUNNING_FIXTURE", executor_kind: "deterministic_fixture" }],
    };
    const missing: PlatformGoal = {
      ...RUNNING_GOAL, id: "goal-missing", title: "证据缺失目标", status: "COMPLETED",
      task_links: [{ task_id: "missing-task", plan_task_id: "T001", title: "待确认执行", status: "READY_FOR_REVIEW", executor_kind: "opencode" }],
    };
    const client = makeClient({ staleTime: 60_000 });
    client.setQueryData(["goals"], [fixture, missing]);
    client.setQueryData(["goals", fixture.id], fixture);
    client.setQueryData(["goals", missing.id], missing);
    render(<HomePage />, { factory: () => client, initialEntries: ["/"] });
    const recent = within(screen.getByTestId("recent-goals-section"));
    const fixtureRow = recent.getByRole("button", { name: /内置夹具目标/ });
    expect(within(fixtureRow).getByTestId("goal-progress-line-goal-fixture")).toHaveTextContent(/^进行中/);
    const beforeOrder = recent.getAllByRole("button").map((row) => row.querySelector("span > span")?.textContent);

    const completedFixture: PlatformGoal = {
      ...fixture, status: "COMPLETED",
      task_links: [{ ...fixture.task_links![0], status: "READY_FOR_REVIEW_FIXTURE" }],
    };
    await act(async () => {
      client.setQueryData(["goals"], [completedFixture, missing]);
    });
    await waitFor(() => expect(
      within(recent.getByRole("button", { name: /内置夹具目标/ })).getByTestId("goal-progress-line-goal-fixture"),
    ).toHaveTextContent(/^待审查：/));
    expect(recent.getAllByRole("button").map((row) => row.querySelector("span > span")?.textContent)).toEqual(beforeOrder);
    for (const row of recent.getAllByRole("button")) {
      expect(within(row).getByText(/^待审查：/)).toBeVisible();
      expect(within(row).queryByText(/COMPLETED|功能已验证|结果已验证|交付完成/)).not.toBeInTheDocument();
    }
    await userEvent.click(recent.getByRole("button", { name: /证据缺失目标/ }));
    expect(await screen.findByRole("heading", { name: "证据缺失目标" })).toBeVisible();
    expect(await screen.findByTestId("goal-panel-step-T001")).toHaveTextContent("尚未完成测试");
  });
});
