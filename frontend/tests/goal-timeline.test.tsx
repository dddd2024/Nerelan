import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router";
import userEvent from "@testing-library/user-event";
import { type ReactNode } from "react";
import { render, render as rtlRender, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as platform from "@/lib/platform-client";
import {
  __setMockGoalStatus,
  __setMockRuns,
  type PlatformAgentRun,
  type PlatformGoal,
  type PlatformGoalTimeline,
  type PlatformRunActivityEvent,
} from "@/lib/platform-client";
import { HomePage } from "@/routes/home";
import { GoalThread } from "@/components/goal-thread";
import { checkSummary, cleanSpeech, mergeTimelineSteps, timelineStatusLine } from "@/components/goal-timeline";
import { collapseRepeats, eventDetail, failureText, meaningfulEvents, modelName, readableAgent } from "@/lib/run-explain";

const GOAL_ID = "goal-demo-platform";

function makeWrapper() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 0 } } });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/?goal=${GOAL_ID}`]}>{children}</MemoryRouter>
    </QueryClientProvider>
  );
  return Wrapper;
}

const secondsAgo = (seconds: number) => new Date(Date.now() - seconds * 1_000).toISOString();

function activity(id: string, category: PlatformRunActivityEvent["category"], title: string,
                  extra: Partial<PlatformRunActivityEvent> = {}): PlatformRunActivityEvent {
  return { id, task_id: "t-active", timestamp: "2026-09-01T09:41:00Z", category, title, description: "", ...extra };
}

function makeRun(overrides: Partial<PlatformAgentRun> & { task_id: string }): PlatformAgentRun {
  return {
    title: `[演示] ${overrides.task_id}`, repository: "dddd2024/reverse-agent", status: "RUNNING", state: "RUNNING",
    executor_kind: "opencode", orchestration_mode: "sequential_team", created_at: secondsAgo(1800), updated_at: secondsAgo(60),
    failure_classification: "", goal_id: GOAL_ID, goal_title: "完善无人值守多 Agent 平台", window_id: "window-demo",
    liveness: "ACTIVE", last_activity_at: secondsAgo(4), current_activity: null, current_agent: null, agents: [],
    change_summary: null, validation: null, events: [], activity: [], changed_files: [],
    usage: { status: "USAGE_UNKNOWN", input_units: 0, output_units: 0, reasoning_units: 0, cache_read_units: 0,
      cache_write_units: 0, cost_micro_units: 0, total_token_units: 0, observation_count: 0,
      unknown_observation_count: 0, provenance_ids: [], per_role: [] },
    budget: null, publication: null,
    ...overrides,
  } as PlatformAgentRun;
}

/** One attempt's assistant message (assistant-ui keys it by the attempt's task id). */
function turn(taskId: string): HTMLElement {
  const message = document.querySelector<HTMLElement>(`[data-testid="thread-assistant-message"][data-message-id="${taskId}"]`);
  if (!message) throw new Error(`no assistant message for ${taskId}`);
  return message;
}

describe("Home goal thread", () => {
  beforeEach(() => __setMockRuns([]));
  afterEach(() => __setMockRuns([]));

  async function mount(run: PlatformAgentRun, linkStatus = "RUNNING", extra: Record<string, unknown> = {}) {
    __setMockRuns([run]);
    __setMockGoalStatus(GOAL_ID, {
      status: linkStatus === "RUNNING" ? "RUNNING" : linkStatus === "READY_FOR_REVIEW" ? "COMPLETED" : "BLOCKED",
      task_links: [{ task_id: run.task_id, plan_task_id: "T001", status: linkStatus, title: "实现上传逻辑修复",
        executor_kind: "opencode", binding_ref: "magpie-codex-gpt-6.1-sol", ...extra }],
    });
    rtlRender(<HomePage />, { wrapper: makeWrapper() });
    await waitFor(() => expect(within(turn(run.task_id)).getAllByTestId("thread-attempt-header")).toHaveLength(1));
  }

  it("shows each action in order with its detail, and says what the attempt is doing now", async () => {
    await mount(makeRun({ task_id: "t-active", activity: [
      activity("a1", "READ", "Repository read", { path: "upload_service.py", agent: { agent_id: "coder", role: "coder", display_name: "Coder" } }),
      activity("a2", "EDIT", "Repository change", { path: "validation.py" }),
      activity("a3", "COMMAND", "Approved command", { command: { summary: "pytest tests/test_upload.py -q", status: "RUNNING" },
        agent: { agent_id: "test", role: "test", display_name: "Test Agent" } }),
    ] }));
    // The timeline (with the attempt's actions) arrives after the goal detail.
    await waitFor(() => expect(screen.getByTestId("thread-tool-a3")).toBeInTheDocument());
    const message = turn("t-active");
    expect(within(message).getByTestId("thread-tool-group").querySelector("summary")).toHaveTextContent("读取 1 个文件、修改 1 处、运行 1 条命令");
    expect(screen.getByTestId("thread-tool-a1")).toHaveTextContent("upload_service.py");
    expect(screen.getByTestId("thread-tool-a2")).toHaveTextContent("validation.py");
    expect(screen.getByTestId("thread-tool-a3")).toHaveTextContent("pytest tests/test_upload.py -q");
    // Actions keep their order.
    const ids = [...message.querySelectorAll("[data-testid^='thread-tool-a']")].map((row) => row.getAttribute("data-testid"));
    expect(ids).toEqual(["thread-tool-a1", "thread-tool-a2", "thread-tool-a3"]);
    // The server's generic English category titles never show beside the detail.
    expect(screen.getByTestId("thread-tool-a2").textContent).not.toContain("Repository change");
    const header = within(message).getByTestId("thread-attempt-header");
    expect(header).toHaveTextContent("OpenCode · codex-gpt-6.1-sol");
    expect(header).toHaveTextContent("上次记录有活动");
    expect(screen.getByTestId("goal-state-label")).toHaveTextContent("进行中");
    // Semantic activity, never an exact wall-clock stamp.
    expect(message.textContent).not.toContain("09:41");
  });

  it("shows OpenCode tool reports as separate historical notes and the last report in the execution track", async () => {
    const description = "Observed session-bound OpenCode stream progress";
    const reports = ["REQUESTED", "START_REPORTED", "TERMINAL_REPORTED"] as const;
    await mount(makeRun({ task_id: "t-active", activity: reports.map((phase, index) => ({
      ...activity(`obs-${index}`, "DIAGNOSTIC", "Diagnostic", {
        type: "EXECUTOR_PROGRESS", progress_kind: "stream", description, timestamp: secondsAgo(7 - index),
      }), tool_phase: phase,
    })) }));
    const message = turn("t-active");
    const expected = ["工具请求已上报", "工具启动已上报", "工具结束已上报（成败未确认）"];
    for (const label of expected) {
      expect(within(message).getByText(`${label} · ${description}`)).toBeInTheDocument();
    }
    expect(within(message).queryByTestId("thread-tool-group")).not.toBeInTheDocument();
    expect(screen.getByTestId("execution-observation-T001")).toHaveTextContent(`${expected[2]} · ${description}`);
    expect(screen.getByTestId("goal-state-label")).toHaveTextContent("进行中");
  });

  it.each([["WAITING", "等待中"], ["STALE", "疑似停滞"], ["VALIDATING", "验证中"]])(
    "labels %s liveness instead of presenting it as active work", async (state, label) => {
      await mount(makeRun({ task_id: "t-active", liveness: state as PlatformAgentRun["liveness"], activity: [activity("a1", "READ", "Repository read", { path: "a.py" })] }));
      await waitFor(() => expect(within(turn("t-active")).getByTestId("thread-attempt-header")).toHaveTextContent(label));
      expect(within(turn("t-active")).getByTestId("thread-attempt-header")).not.toHaveTextContent("有新活动");
    });

  it("puts the stop reason where the attempt stopped and leads with it", async () => {
    await mount(makeRun({ task_id: "t-active", status: "FAILED", state: "FAILED", liveness: "TERMINAL",
      activity: [activity("a1", "BLOCKED", "Run blocked", { description: "OpenCode CLI wrote nothing for too long (often a provider 429 it waits out)" })] }),
    "FAILED", { failure: { classification: "executor_stalled", detail: "opencode_stalled:900", message: "OpenCode stalled: OpenCode CLI wrote nothing for too long" } });
    const message = turn("t-active");
    const stop = screen.getByTestId("goal-settlement-card");
    expect(stop).toHaveAttribute("role", "alert");
    expect(stop).toHaveTextContent("停下了：Agent 长时间没有任何输出，已被停止");
    expect(stop).toHaveTextContent("最常见的原因是模型被限流（429）");
    expect(within(message).queryByTestId("thread-stop")).not.toBeInTheDocument();
    expect(within(message).getByTestId("thread-attempt-header")).toHaveTextContent("停下");
    expect(within(message).getByTestId("thread-attempt-header")).not.toHaveTextContent("有新活动");
    expect(screen.getByTestId("goal-state-label")).toHaveTextContent("已停下");
  });

  it.each([
    ["INTERRUPTED", { classification: "", message: "Durable run interrupted: lease expired", detail: "" }, "执行中断"],
    ["INTERRUPTED", null, "执行中断"],
    ["FAILED", { classification: "", message: "Fixture execution failed", detail: "" }, "执行失败"],
    ["INTERRUPTED", { classification: "executor_stalled", detail: "opencode_stalled:900", message: "Fixture stalled" }, "Agent 长时间没有任何输出，已被停止"],
  ] as const)("keeps Home settlement consistent with %s and the specific reason", async (status, failure, label) => {
    await mount(makeRun({ task_id: "t-active", status, state: status, liveness: "TERMINAL" }), status, { failure });
    await waitFor(() => expect(screen.getByTestId("goal-settlement-card-what")).toHaveTextContent(`停下了：${label}`));
    if (status === "INTERRUPTED" && (!failure || !failure.classification)) {
      expect(screen.getByTestId("goal-settlement-card")).toHaveTextContent("查看执行记录，确认任务停在哪一步。");
    }
    if (failure?.message) {
      expect(within(turn("t-active")).getByTestId("thread-stop-details")).toHaveTextContent(failure.message);
    }
  });

  const interrupted = { task_id: "t-active", plan_task_id: "T001", status: "INTERRUPTED", title: "First",
    failure: { classification: "", message: "lease expired", detail: "" } };

  it("keeps a running Goal's interrupted link consistent in the thread and track without settlement", async () => {
    __setMockGoalStatus(GOAL_ID, { status: "RUNNING", task_links: [interrupted] });
    rtlRender(<HomePage />, { wrapper: makeWrapper() });
    expect(await screen.findByTestId("thread-stop")).toHaveTextContent("执行中断");
    const track = await screen.findByTestId("execution-step-T001");
    expect(track).toHaveTextContent("查看执行记录，确认任务停在哪一步。");
    expect(track).not.toHaveTextContent("执行失败");
    expect(screen.queryByTestId("goal-settlement-card")).not.toBeInTheDocument();
  });

  it("settles the first interrupted step even with a later queued step", async () => {
    __setMockGoalStatus(GOAL_ID, { status: "BLOCKED", task_links: [
      interrupted, { task_id: "q2", plan_task_id: "T002", status: "QUEUED", title: "Later" },
    ] });
    rtlRender(<HomePage />, { wrapper: makeWrapper() });
    await screen.findByTestId("execution-step-T002");
    expect(await screen.findByTestId("goal-settlement-card-what")).toHaveTextContent("停下了：执行中断");
  });

  it("uses current interruption over a stale RUNNING timeline for the same task", async () => {
    __setMockGoalStatus(GOAL_ID, { status: "BLOCKED", task_links: [interrupted] });
    const stale = await platform.fetchGoalTimeline(GOAL_ID);
    stale.steps[0].status = "RUNNING";
    stale.steps[0].attempts[0] = attempt(1, interrupted.task_id, "RUNNING", "", null);
    const read = vi.spyOn(platform, "fetchGoalTimeline").mockResolvedValue(stale);
    try {
      rtlRender(<HomePage />, { wrapper: makeWrapper() });
      await screen.findByTestId("thread-stop-details");
      expect(read).toHaveBeenCalled();
      expect(screen.getByTestId("goal-settlement-card-what")).toHaveTextContent("停下了：执行中断");
    } finally {
      read.mockRestore();
    }
  });

  it("presents finished work without claiming it is still running", async () => {
    await mount(makeRun({ task_id: "t-active", status: "READY_FOR_REVIEW", state: "READY_FOR_REVIEW", liveness: "TERMINAL",
      activity: [activity("a1", "EDIT", "Repository change", { path: "a.py" })] }), "READY_FOR_REVIEW");
    expect(within(turn("t-active")).getByTestId("thread-attempt-header")).toHaveTextContent("完成");
    expect(within(turn("t-active")).getByTestId("thread-attempt-header")).not.toHaveTextContent("进行中");
    expect(screen.getByTestId("goal-state-label")).toHaveTextContent("待审查");
    expect(screen.queryByText("有新活动")).not.toBeInTheDocument();
    expect(screen.queryByText("Agent 正在执行")).not.toBeInTheDocument();
  });

  it("shows the agent's words as prose and folds its tool calls like an agent chat", async () => {
    const say = (id: string, text: string) => activity(id, "PLAN", "OpenCode", { type: "EXECUTOR_PROGRESS", progress_kind: "text", description: text });
    const tool = (id: string, category: PlatformRunActivityEvent["category"], path: string) =>
      activity(id, category, "OpenCode", { type: "EXECUTOR_PROGRESS", description: `x ${path}`, path });
    await mount(makeRun({ task_id: "t-active", activity: [
      say("s1", "I'll read the **routing** code first."),
      tool("t1", "READ", "a.py"), tool("t2", "READ", "b.py"), tool("t3", "COMMAND", "pytest"),
      say("s2", "Now I'll add the detector."),
      tool("t4", "EDIT", "c.py"),
    ] }));
    // A running turn's prose streams in, as in an agent chat.
    await waitFor(() => expect(turn("t-active")).toHaveTextContent("Now I'll add the detector."));
    const message = turn("t-active");
    // The agent's words are markdown.
    expect(within(message).getByText("routing").tagName).toBe("STRONG");
    const groups = within(message).getAllByTestId("thread-tool-group");
    expect(groups).toHaveLength(2);
    expect(groups[0].querySelector("summary")).toHaveTextContent("读取 2 个文件、运行 1 条命令");
    expect(groups[1].querySelector("summary")).toHaveTextContent("修改 1 处");
    expect(within(groups[0]).getByTestId("thread-tool-t2")).toHaveTextContent("b.py");
    // Prose and tool calls stay in the order the agent produced them.
    const first = within(message).getByText(/read the/);
    expect(first.compareDocumentPosition(groups[0]) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("lists the plan's steps before any has started", async () => {
    __setMockGoalStatus(GOAL_ID, { status: "RUNNING", task_links: [
      { task_id: "q1", plan_task_id: "T001", status: "QUEUED", title: "实现上传逻辑修复" },
      { task_id: "q2", plan_task_id: "T002", status: "QUEUED", title: "审查改动" },
    ] });
    rtlRender(<HomePage />, { wrapper: makeWrapper() });
    await waitFor(() => expect(screen.getByTestId("goal-panel-step-T002")).toBeInTheDocument());
    expect(screen.getByTestId("goal-panel-step-T001")).toHaveTextContent("实现上传逻辑修复");
    const headers = screen.getAllByTestId("thread-attempt-header");
    expect(headers).toHaveLength(2);
    for (const header of headers) expect(header).toHaveTextContent("等待开始");
  });

  // A goal with a plan but no task links yet (e.g. PLANNED) still shows its steps.
  it("lists the plan before any task has been dispatched", async () => {
    __setMockGoalStatus(GOAL_ID, { status: "PLANNED", task_links: [] });
    rtlRender(<HomePage />, { wrapper: makeWrapper() });
    await waitFor(() => expect(screen.getByTestId("goal-panel")).toBeInTheDocument());
    await waitFor(() => expect(screen.getByTestId("goal-panel").querySelectorAll("[data-testid^='goal-panel-step-']").length).toBeGreaterThan(0), { timeout: 1500 });
  });
});

const GOAL = { id: "g", title: "t", objective: "o", status: "BLOCKED", repository: "r", tasks: [],
  task_links: [{ task_id: "task-3", plan_task_id: "T001", status: "FAILED", title: "#1458 [Routing] implement",
    executor_kind: "opencode", binding_ref: "magpie-codex-gpt-6.1-sol",
    failure: { classification: "executor_nonzero", detail: "opencode_nonzero:exit=1073807364", message: "OpenCode nonzero exit: exit=1073807364" } }],
} as unknown as PlatformGoal;

function attempt(index: number, taskId: string, status: string, binding: string, failure: PlatformGoalTimeline["steps"][number]["attempts"][number]["failure"]) {
  return { index, task_id: taskId, status, executor_kind: "opencode", binding_ref: binding, failure,
    events: [], events_total: 0, events_truncated: false, changed_files: [], validation: null, live: null };
}

const timeline: PlatformGoalTimeline = {
  goal: { id: "g", title: "t", objective: "o", status: "BLOCKED", repository: "r" }, plan: [],
  steps: [{ plan_task_id: "T001", title: "#1458 [Routing] implement", status: "FAILED", attempts: [
    attempt(1, "task-1", "FAILED", "magpie-opencode-zen-free-deepseek-v4.1-flash-free", { classification: "timeout", detail: "opencode_timeout:3600", message: "OpenCode timeout" }),
    { ...attempt(2, "task-2", "FAILED", "magpie-codex-gpt-6.1-sol", { classification: "deterministic_validation_failure", detail: "functional_check_failed", message: "Functional check failed" }),
      changed_files: [{ path: "a.py", status: "modified", additions: 10, deletions: 2 }, { path: "b.py", status: "added", additions: 5, deletions: 0 }] },
    attempt(3, "task-3", "FAILED", "magpie-codex-gpt-6.1-sol", null),
  ] }],
};

function renderThread(goal: PlatformGoal, data?: PlatformGoalTimeline) {
  return render(<MemoryRouter><GoalThread goal={goal} timeline={data} /></MemoryRouter>);
}

describe("GoalThread attempts", () => {
  const request = "整理示例清单并检查重复项";
  const single: PlatformGoal = {
    ...GOAL, title: request, objective: request, status: "RUNNING", orchestration_mode: "single",
    tasks: [{ id: "T001", title: request, dependencies: [] }],
    task_links: [{ task_id: "task-3", plan_task_id: "T001", status: "QUEUED", title: request, executor_kind: "codex" }],
  };

  it("keeps a queued step out of the conversation until the assistant has something to say", async () => {
    const user = userEvent.setup();
    renderThread(single);
    const stage = screen.getByTestId("goal-execution-stage");
    expect(stage).toHaveTextContent("尚未取得执行明细");
    expect(stage).toHaveTextContent("Codex");
    expect(stage).not.toHaveTextContent(request);
    expect(stage).not.toHaveTextContent(/未开始|暂无本次活动明细/);
    expect(screen.getByTestId("thread-user-message")).toHaveTextContent(request);
    expect(screen.queryByTestId("thread-attempt-header")).not.toBeInTheDocument();
    expect(screen.queryByTestId("thread-assistant-message")).not.toBeInTheDocument();
    expect(within(stage).getByRole("link", { name: "查看第 1 步运行记录" })).toHaveAttribute("href", "/runs?task=task-3");
    await user.click(screen.getByRole("button", { name: "收起执行轨迹" }));
    expect(screen.getByRole("button", { name: "展开执行轨迹" })).toHaveFocus();
    expect(screen.queryByTestId("thread-assistant-message")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "展开执行轨迹" }));
    expect(screen.getByRole("button", { name: "收起执行轨迹" })).toHaveFocus();
    await user.click(screen.getByText("步骤与改动详情"));
    expect(screen.getByTestId("goal-panel-step-T001")).toHaveTextContent(request);
  });

  it("keeps activity, stale warnings and assistant text separate as a single task starts", async () => {
    const goal: PlatformGoal = { ...single, task_links: [{ ...single.task_links![0], status: "RUNNING" }] };
    const run = {
      ...attempt(1, "task-3", "RUNNING", "", null),
      live: { state: "ACTIVE", last_activity_at: secondsAgo(2) },
      events: [activity("a", "READ", "Repository read", { path: "checklist.ts", task_id: "task-3", timestamp: secondsAgo(2) })],
      summary: "清单里有两项重名。", events_total: 1,
    };
    const data: PlatformGoalTimeline = { ...timeline, goal: { ...goal }, steps: [{ ...timeline.steps[0], attempts: [run] }] };
    const { rerender } = render(<MemoryRouter><GoalThread goal={goal} timeline={data} observationFresh /></MemoryRouter>);
    const stage = screen.getByTestId("goal-execution-stage");
    expect(stage).toHaveTextContent("有新活动");
    expect(stage).toHaveTextContent("checklist.ts");
    expect(stage).not.toHaveTextContent(request);
    await waitFor(() => expect(turn("task-3")).toHaveTextContent("清单里有两项重名。"));
    expect(screen.getByTestId("thread-tool-a")).toHaveTextContent("checklist.ts");
    rerender(<MemoryRouter><GoalThread goal={goal} timeline={data} observationFresh={false} /></MemoryRouter>);
    expect(stage).toHaveTextContent("暂未确认最新状态");
    expect(stage).not.toHaveTextContent("有新活动");
    expect(turn("task-3")).toHaveTextContent("清单里有两项重名。");
  });

  it("shows a progress sentence once and keeps a blocked live state visible", async () => {
    const goal: PlatformGoal = { ...single, task_links: [{ ...single.task_links![0], status: "RUNNING" }] };
    const description = "正在逐项核对清单。";
    const run = {
      ...attempt(1, "task-3", "RUNNING", "", null),
      live: { state: "BLOCKED", last_activity_at: secondsAgo(2) },
      events: [activity("a", "PLAN", "Task planned", { task_id: "task-3", timestamp: secondsAgo(2),
        type: "EXECUTOR_PROGRESS", progress_kind: "text", description })],
      events_total: 1,
    };
    const data = { ...timeline, goal: { ...goal }, steps: [{ ...timeline.steps[0], attempts: [run] }] };
    render(<MemoryRouter><GoalThread goal={goal} timeline={data} observationFresh /></MemoryRouter>);
    const stage = screen.getByTestId("goal-execution-stage");
    expect(stage).toHaveTextContent("已阻塞");
    expect(stage).not.toHaveTextContent(description);
    await waitFor(() => expect(turn("task-3")).toHaveTextContent(description));
  });

  it("keeps the full context for a new attempt before its earlier timeline arrives", () => {
    renderThread({ ...single, task_links: [{ ...single.task_links![0],
      attempts: [{ task_id: "task-1", status: "INTERRUPTED" }],
    }] });
    expect(screen.getByTestId("execution-step-T001")).toHaveTextContent(request);
    expect(screen.getByTestId("thread-attempt-header")).toHaveTextContent("等待开始");
  });

  it("preserves the surviving speech node in a moving event window", () => {
    const goal: PlatformGoal = { ...GOAL, status: "RUNNING", task_links: GOAL.task_links?.map(link => ({
      ...link, status: "RUNNING", failure: null,
    })) };
    const eventWindow = (ids: string[]): PlatformGoalTimeline => ({
      ...timeline, goal: { ...timeline.goal, status: "RUNNING" },
      steps: [{ ...timeline.steps[0], status: "RUNNING", attempts: [{
        ...attempt(1, "task-3", "RUNNING", "magpie-codex-gpt-6.1-sol", null),
        events: ids.map(id => activity(id, "PLAN", "OpenCode", {
          task_id: "task-3", type: "EXECUTOR_PROGRESS", progress_kind: "text", description: `speech ${id}`,
        })),
        events_total: ids.length + (ids[0] === "B" ? 1 : 0),
        events_truncated: ids[0] === "B",
      }] }],
    });
    const { rerender } = renderThread(goal, eventWindow(["A", "B", "C"]));
    const transcript = within(screen.getByTestId("thread-assistant-message"));
    const before = transcript.getByText("speech B");
    rerender(<MemoryRouter><GoalThread goal={goal} timeline={eventWindow(["B", "C", "D"])} /></MemoryRouter>);
    expect(transcript.queryByText("speech A")).not.toBeInTheDocument();
    expect(transcript.getByText("speech B")).toBe(before);
    expect(transcript.getByText("speech D")).toBeInTheDocument();
  });

  it("shows why a completed goal still cannot land its PR", () => {
    renderThread({ ...GOAL, status: "COMPLETED" }, {
      ...timeline,
      landing: { phase: "BLOCKED", pr_number: 1691, parking_reason: "landing_denied_by_window" },
    });
    const landing = screen.getByRole("region", { name: "合并状态" });
    expect(landing).toHaveTextContent("PR #1691 · 合并流程已暂停");
    expect(landing).toHaveTextContent("当前窗口未授权合并");
  });

  it("reports main verification when landing reaches COMPLETE", () => {
    renderThread(GOAL, { ...timeline, landing: { phase: "COMPLETE", pr_number: 42, parking_reason: "" } });
    expect(screen.getByRole("region", { name: "合并状态" })).toHaveTextContent("PR #42 · 已合并，并在主分支核实");
  });

  it("shows the recorded Draft while polling for its landing record", () => {
    const publication = {
      status: "COMPLETE", branch: "codex/result", pr_number: 42,
      pr_url: "https://github.com/dddd2024/Nerelan/pull/42", commit_sha: "a".repeat(40),
    };
    const goal: PlatformGoal = { ...GOAL, status: "COMPLETED",
      task_links: GOAL.task_links?.map((link) => ({ ...link, publication })) };
    renderThread(goal, {
      ...timeline,
      awaiting_landing: true,
      landing: null,
      steps: [{ ...timeline.steps[0], publication }],
    });
    expect(screen.getByTestId("goal-panel-step-T001")).toHaveTextContent("已记录 Draft PR #42");
    expect(screen.queryByText("等待发布 Draft PR")).not.toBeInTheDocument();
  });

  it("reads as one story: every attempt in order with its own reason", () => {
    renderThread(GOAL, timeline);
    const turns = screen.getAllByTestId("thread-assistant-message").map((message) => message.getAttribute("data-message-id"));
    expect(turns).toEqual(["task-1", "task-2", "task-3"]);
    const first = within(turn("task-1")).getByTestId("thread-attempt-header");
    expect(first).toHaveTextContent("第 1 次");
    expect(first).toHaveTextContent("OpenCode · deepseek-v4.1-flash-free");
    expect(within(turn("task-1")).getByTestId("thread-stop")).toHaveTextContent("执行超过时间上限");
    expect(within(turn("task-2")).getByTestId("thread-stop")).toHaveTextContent("功能检查没有通过");
    const files = within(turn("task-2")).getByTestId("thread-files");
    expect(files).toHaveTextContent("改了 2 个文件");
    expect(files).toHaveTextContent("+15");
    expect(files).toHaveTextContent("−2");
    // The current attempt takes its reason from the goal detail, the authority for status.
    expect(within(turn("task-3")).getByTestId("thread-stop")).toHaveTextContent("停下了：执行器异常退出");
    // The side panel lists the step once, with its attempt count and what changed.
    expect(screen.getByTestId("goal-panel-step-T001")).toHaveTextContent("3 次");
    expect(screen.getByTestId("goal-panel-files")).toHaveTextContent("a.py");
    expect(screen.getByRole("link", { name: "查看运行记录" })).toHaveAttribute("href", "/runs?goal=g");
  });

  it("renders an earlier blocked explanation while the current reason remains in technical details", () => {
    const old = { classification: "failed", message: "Executor failed: 先前缺少文件", detail: "", event_id: "a" };
    const current = { ...old, message: "Executor failed: 现在需要权限", event_id: "b" };
    const g: PlatformGoal = { ...GOAL, task_links: GOAL.task_links?.map(link => ({ ...link, failure: current })) };
    const stale = { ...timeline, steps: [{ ...timeline.steps[0], attempts: [{
      ...attempt(1, "task-3", "FAILED", "magpie-codex-gpt-6.1-sol", old),
      events: [activity("a", "BLOCKED", "Run blocked", {
        type: "EXECUTOR_FINISHED", task_id: "task-3", description: "先前缺少文件",
      })],
    }] }] };
    renderThread(g, stale);
    const message = within(turn("task-3"));
    expect(message.getByText("执行受阻：先前缺少文件")).toBeVisible();
    const stop = message.getByTestId("thread-stop");
    expect(stop.querySelector("details")).not.toHaveAttribute("open");
    expect(stop).toHaveTextContent(current.message);
    expect(message.getAllByText(current.message)).toHaveLength(1);
  });

  it("links to run detail without promising omitted events", () => {
    const step = timeline.steps[0];
    renderThread(GOAL, { ...timeline, steps: [{ ...step, attempts: [
      ...step.attempts.slice(0, 2),
      { ...step.attempts[2], events_total: 247, events_truncated: true },
    ] }] });
    expect(within(turn("task-3")).getByRole("link", { name: "查看本次运行详情" }))
      .toHaveAttribute("href", "/runs?task=task-3");
  });

  it("marks a host-retried attempt as interrupted-and-retried instead of a red stop card", () => {
    const retried = { ...timeline, steps: [{ ...timeline.steps[0], attempts: [
      { ...attempt(1, "task-1", "FAILED", "magpie-codex-gpt-6.1-sol", { classification: "executor_terminated", detail: "host_restart", message: "Executor terminated" }), retry_reason: "host_retry:restart" },
      attempt(2, "task-2", "FAILED", "magpie-codex-gpt-6.1-sol", { classification: "timeout", detail: "opencode_timeout:3600", message: "OpenCode timeout" }),
    ] }] } as PlatformGoalTimeline;
    renderThread(GOAL, retried);
    expect(within(turn("task-1")).getByTestId("thread-attempt-header")).toHaveTextContent("被中断，已自动重试");
    expect(within(turn("task-1")).queryByTestId("thread-stop")).not.toBeInTheDocument();
    expect(within(turn("task-2")).getByTestId("thread-attempt-header")).not.toHaveTextContent("被中断，已自动重试");
  });

  it("shows a new current attempt from the goal detail before the timeline has it", () => {
    const stale = { ...timeline, steps: [{ ...timeline.steps[0], attempts: timeline.steps[0].attempts.slice(0, 2) }] };
    const [step] = mergeTimelineSteps(GOAL, stale);
    expect(step.attempts.map((a) => a.task_id)).toEqual(["task-1", "task-2", "task-3"]);
    expect(timelineStatusLine({ ...stale, steps: [step] }).tone).toBe("stopped");
    renderThread(GOAL, stale);
    expect(within(turn("task-3")).getByTestId("thread-stop")).toHaveAttribute("role", "alert");
  });

  it("keeps the timeline's order when the goal detail still points at an earlier attempt", () => {
    // The goal poll is older than the timeline poll: its current task is attempt 2.
    const olderGoal = { ...GOAL, task_links: [{ ...GOAL.task_links![0], task_id: "task-2" }] } as PlatformGoal;
    const running = { ...timeline, steps: [{ ...timeline.steps[0], attempts: [
      ...timeline.steps[0].attempts.slice(0, 2), attempt(3, "task-3", "RUNNING", "magpie-workbuddy-glm-5.3", null)] }] };
    const [step] = mergeTimelineSteps(olderGoal, running);
    expect(step.attempts.map((a) => [a.index, a.task_id, a.status])).toEqual(
      [[1, "task-1", "FAILED"], [2, "task-2", "FAILED"], [3, "task-3", "RUNNING"]]);
    renderThread(olderGoal, running);
    const turns = screen.getAllByTestId("thread-assistant-message").map((message) => message.getAttribute("data-message-id"));
    expect(turns).toEqual(["task-1", "task-2", "task-3"]);
    expect(within(turn("task-3")).queryByTestId("thread-stop")).not.toBeInTheDocument();
  });

  it("does not raise an alarm for a task the Owner cancelled", () => {
    const cancelled = { ...GOAL, task_links: [{ ...GOAL.task_links![0], status: "CANCELLED", failure: null }] } as PlatformGoal;
    renderThread(cancelled);
    expect(screen.queryByTestId("thread-stop")).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});

describe("older runs and stop details", () => {
  it("shows what an older run kept: the agent's sentences and its summary", () => {
    const legacy = { ...attempt(2, "task-3", "FAILED", "magpie-codex-gpt-6.1-sol", null),
      narration: [{ timestamp: "", text: "I��ll read the local scope first." }], tool_actions: 23,
      summary: "Implemented #1458 in the supplied worktree.\n\n- Added CLI discovery...[TRUNCATED]" };
    renderThread(GOAL, { goal: timeline.goal, plan: [], steps: [{ ...timeline.steps[0], attempts: [legacy] }] });
    const message = turn("task-3");
    expect(within(message).getByText("I'll read the local scope first.")).toBeInTheDocument();
    expect(message).toHaveTextContent("Implemented #1458");
    // The summary's markdown list renders as a list.
    expect(within(message).getByRole("listitem")).toHaveTextContent("Added CLI discovery…");
    expect(message.textContent).not.toContain("[TRUNCATED]");
  });

  it("states a failed check in plain words and keeps the raw text folded", () => {
    const text = "Functional check failed: Reason: functional_check_failed python_pytest tests/a.py: exit 1, 180 passed, 1 failed FAILED tests.test_model_access.TestOriginGateHttpBoundary::test_foreign_origin_error_body_no_secret: ConnectionAbortedError";
    expect(checkSummary(text)).toBe("功能检查：180 个通过，1 个失败（test_foreign_origin_error_body_no_secret）");
    expect(checkSummary("nothing to parse")).toBe("");
    renderThread(GOAL, timeline);
    // An attempt a later one already retried is history: a muted line, not an alert card.
    const earlier = within(turn("task-2")).getByTestId("thread-stop");
    expect(earlier).not.toHaveAttribute("role");
    expect(earlier).toHaveTextContent("之后已重试");
    // The latest attempt keeps the alert card with its raw detail folded.
    const latest = within(turn("task-3")).getByTestId("thread-stop");
    expect(latest).toHaveAttribute("role", "alert");
    expect(latest.querySelector("details")).not.toHaveAttribute("open");
    expect(latest.querySelector("details")).toHaveTextContent("技术细节");
    expect(screen.getAllByRole("alert")).toHaveLength(1);
  });

  it("cleans stored speech", () => {
    expect(cleanSpeech("I��ll go...[TRUNCATED]")).toBe("I'll go…");
  });
});

describe("run explanation helpers", () => {
  it("prefers a specific code found in the detail and never shows a bare class as the label", () => {
    expect(failureText({ classification: "executor_nonzero", detail: "x", message: "" }).label).toBe("执行器异常退出");
    expect(failureText({ classification: "something_new", detail: "", message: "m" }).label).toBe("已停止");
    expect(failureText({ classification: "executor_stalled", detail: "planner_failed:opencode_stalled:900", message: "" }).label)
      .toBe("Agent 长时间没有任何输出，已被停止");
    expect(modelName("magpie-codex-gpt-6.1-sol")).toBe("codex-gpt-6.1-sol");
  });

  it("keeps only actions worth reading and names models and agents plainly", () => {
    const e = (id: string, category: PlatformRunActivityEvent["category"], title: string, extra: Partial<PlatformRunActivityEvent> = {}) =>
      ({ id, task_id: "t", timestamp: "", category, title, description: "", ...extra }) as PlatformRunActivityEvent;
    const kept = meaningfulEvents([
      e("1", "AGENT_STARTED", "Agent started"),
      e("2", "PLAN", "Model selected", { description: "codex/gpt-6.1-sol [magpie-codex-gpt-6.1-sol]: escalation (difficulty 3). Candidates: a; b; c" }),
      e("3", "BLOCKED", "Run blocked", { description: "failure_classification=executor_stalled" }),
      e("4", "BLOCKED", "Run blocked", { description: "OpenCode CLI wrote nothing for too long" }),
      e("5", "AGENT_COMPLETED", "Agent completed"),
      e("6", "READ", "Repository read", { path: "a.py" }),
    ]);
    expect(kept.map((x) => x.id)).toEqual(["2", "4", "6"]);
    expect(eventDetail(kept[0])).toBe("选择模型：codex/gpt-6.1-sol");
    expect(readableAgent(e("7", "READ", "x", { agent: { agent_id: "a", role: "", display_name: "agent-51fb3021bce33d5a" } }))).toBe("");
    expect(readableAgent(e("8", "READ", "x", { agent: { agent_id: "a", role: "coder", display_name: "Coder" } }))).toBe("Coder");
  });

  it("merges adjacent rows that say the same thing", () => {
    const row = (id: string, title: string, description = "") => ({
      key: id, event: { id, title, category: "AGENT_STARTED", description } as PlatformRunActivityEvent,
    });
    const rows = collapseRepeats([row("1", "Agent started"), row("2", "Agent started"), row("3", "Agent started", "read a.py"), row("4", "Agent started")]);
    expect(rows.map((r) => r.repeats)).toEqual([2, 1, 1]);
  });
});
