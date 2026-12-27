import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import type { ReactElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as client from "@/lib/platform-client";
import type { PlatformGoal, PlatformInboxItem, PlatformRoadmapPhase, PlatformStatus } from "@/lib/platform-client";
import { HomePage } from "@/routes/home";
import { InboxPage } from "@/routes/inbox";
import { RoadmapPage } from "@/routes/roadmap";

const timestamp = "2026-09-11T00:00:00Z";
const goal: PlatformGoal = {
  id: "saved-goal", title: "Saved goal", objective: "Keep this Goal identity",
  repository: "dddd2024/Nerelan", status: "RUNNING", revision: 1,
  spec_markdown: "", plan_markdown: "", tasks: [], acceptance_criteria: [],
  artifact_digest: "", executor_kind: "deterministic_fixture", orchestration_mode: "single",
  binding_ref: "", window_id: "", created_at: timestamp, updated_at: timestamp,
};
const inbox: PlatformInboxItem[] = [{
  id: "saved-idea", title: "Saved idea", objective: "Keep cached idea", repository: goal.repository,
  status: "CAPTURED", promoted_goal_id: "", created_at: timestamp, updated_at: timestamp,
}];
const roadmap: PlatformRoadmapPhase[] = [{
  id: "saved-phase", title: "Saved phase", position: 0, description: "", derived_status: "PLANNED", goals: [],
  created_at: timestamp, updated_at: timestamp,
}];
const clients: QueryClient[] = [];
let platform: PlatformStatus;

function mount(page: ReactElement, seeds: Array<[unknown[], unknown]> = [], path = "/") {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  clients.push(queryClient);
  for (const [key, data] of seeds) queryClient.setQueryData(key, data, { updatedAt: 1 });
  render(<QueryClientProvider client={queryClient}><MemoryRouter initialEntries={[path]}>{page}</MemoryRouter></QueryClientProvider>);
  return queryClient;
}

beforeEach(async () => {
  platform = await client.fetchPlatformStatus();
  vi.spyOn(client, "fetchPlatformStatus").mockResolvedValue(platform);
  vi.spyOn(client, "fetchGoals").mockResolvedValue([goal]);
  vi.spyOn(client, "fetchGoalSnapshot").mockResolvedValue({ ...goal, quota_fit: null });
  vi.spyOn(client, "fetchRuns").mockResolvedValue([]);
  vi.spyOn(client, "fetchGoalTimeline").mockResolvedValue({ goal: { id: goal.id, title: goal.title, objective: goal.objective, status: goal.status, repository: goal.repository }, plan: [], steps: [] });
});
afterEach(() => {
  cleanup();
  clients.splice(0).forEach((queryClient) => queryClient.clear());
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

const cases = [
  { name: "Inbox", page: <InboxPage />, key: ["inbox"], data: inbox, saved: "Saved idea", label: "想法", empty: "没有待处理的想法。", spy: () => vi.spyOn(client, "fetchInbox") },
  { name: "Roadmap", page: <RoadmapPage />, key: ["roadmap"], data: roadmap, saved: "Saved phase", label: "路线图", empty: "还没有路线图阶段。", spy: () => vi.spyOn(client, "fetchRoadmap") },
  { name: "Home goals", page: <HomePage />, key: ["goals"], data: [goal], saved: "Saved goal", label: "目标列表", empty: "还没有目标。", spy: () => vi.spyOn(client, "fetchGoals") },
];

describe.each(cases)("$name query feedback", (scenario) => {
  it("does not show empty data while the first read is pending", () => {
    scenario.spy().mockReset().mockImplementation(() => new Promise<never>(() => {}));
    mount(scenario.page);
    expect(screen.getByText(`正在加载${scenario.label}…`)).toBeInTheDocument();
    expect(screen.queryByText(scenario.empty)).not.toBeInTheDocument();
    expect(screen.queryByText("第一个目标会在这里显示 Agent 的执行进度。")).not.toBeInTheDocument();
  });

  it("distinguishes a failed initial read and recovers through explicit retry", async () => {
    const spy = scenario.spy().mockReset().mockRejectedValueOnce(new Error("Read unavailable")).mockResolvedValueOnce([]);
    const user = userEvent.setup();
    mount(scenario.page);
    expect(await screen.findByText(`${scenario.label}加载失败`)).toBeInTheDocument();
    expect(screen.queryByText(scenario.empty)).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "重试" }));
    expect(await screen.findByText(scenario.empty)).toBeInTheDocument();
    expect(spy).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(`${scenario.label}加载失败`)).not.toBeInTheDocument();
  });

  it("shows a truthful successful empty state", async () => {
    scenario.spy().mockReset().mockResolvedValue([]);
    mount(scenario.page);
    expect(await screen.findByText(scenario.empty)).toBeInTheDocument();
    expect(screen.queryByText(`${scenario.label}加载失败`)).not.toBeInTheDocument();
  });

  it("preserves cached data during a background failure, then clears stale feedback after retry", async () => {
    const spy = scenario.spy().mockReset().mockRejectedValueOnce(new Error("Background unavailable")).mockResolvedValueOnce([]);
    const user = userEvent.setup();
    mount(scenario.page, [[scenario.key, scenario.data]]);
    expect(await screen.findByText(`${scenario.label}更新失败，显示上次内容`)).toBeInTheDocument();
    expect(screen.getAllByText(scenario.saved).length).toBeGreaterThan(0);
    await user.click(screen.getByRole("button", { name: "重试" }));
    await waitFor(() => expect(screen.queryByText(`${scenario.label}更新失败，显示上次内容`)).not.toBeInTheDocument());
    expect(spy).toHaveBeenCalledTimes(2);
  });
});

const MANUAL_SERVICE = "本地服务已连接，自动执行尚未运行";
const ONLINE_SERVICE = "自动执行服务在线";

// Exercise the actual HTTP platform client and DOM; no mutation endpoints are allowed.
function stubStatusResponse(respond: () => Promise<Response>) {
  vi.mocked(client.fetchPlatformStatus).mockRestore();
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
  const calls: { path: string; method: string }[] = [];
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    const path = new URL(url).pathname;
    const method = init?.method ?? "GET";
    calls.push({ path, method });
    expect(method).toBe("GET");
    if (path === "/api/platform/status") return respond();
    return Response.json({ error: "fixture_unavailable" }, { status: 503 });
  });
  return calls;
}

describe("Home independent reads", () => {
  it.each([
    { label: "manual-only", coordinator: { enabled: false, mode: "manual_api_only" }, expected: MANUAL_SERVICE, hidden: false },
    { label: "running", coordinator: { enabled: true, lifecycle: "RUNNING", accepting_work: true }, expected: ONLINE_SERVICE, hidden: true },
    { label: "recovering", coordinator: { enabled: true, lifecycle: "RECOVERING", recovering: true, accepting_work: false }, expected: ONLINE_SERVICE, hidden: true },
    { label: "draining", coordinator: { enabled: true, lifecycle: "DRAINING", accepting_work: false }, expected: ONLINE_SERVICE, hidden: true },
    { label: "older API without acceptance signal", coordinator: { enabled: true }, expected: ONLINE_SERVICE, hidden: true },
  ])("shows service state without claiming admission on HTTP 200 ($label)", async ({ coordinator, expected, hidden }) => {
    const calls = stubStatusResponse(async () => Response.json({
      ...platform,
      autonomy: { ...platform.autonomy, active_window: null, active_windows: [] },
      coordinator: { active_window_id: "", last_error: "", ...coordinator },
    }));
    mount(<HomePage />);
    const status = await screen.findByTestId("coordinator-status");
    expect(status).toHaveTextContent(expected);
    if (hidden) expect(status).toHaveClass("sr-only");
    else expect(status).not.toHaveClass("sr-only");
    expect(screen.queryByText("任务服务还没有启动")).not.toBeInTheDocument();
    expect(screen.queryByText("可以接收任务")).not.toBeInTheDocument();
    expect(calls.filter((call) => call.path === "/api/platform/status")).toEqual([{ path: "/api/platform/status", method: "GET" }]);
    expect(calls.every((call) => call.method === "GET")).toBe(true);
  });

  it.each([false, true])("does not claim cached coordinator status is fresh after HTTP 503 (enabled=%s)", async (enabled) => {
    const calls = stubStatusResponse(async () => Response.json({ error: "service_unavailable" }, { status: 503 }));
    mount(<HomePage />, [[["platform", "status"], { ...platform, coordinator: { ...platform.coordinator, enabled } }]]);
    expect(await screen.findByText("平台状态更新失败，显示上次内容")).toBeInTheDocument();
    expect(screen.getByTestId("coordinator-status")).toHaveTextContent("暂时无法读取运行状态");
    expect(screen.getByTestId("coordinator-status")).not.toHaveClass("sr-only");
    expect(screen.queryByText(MANUAL_SERVICE)).not.toBeInTheDocument();
    expect(screen.queryByText(ONLINE_SERVICE)).not.toBeInTheDocument();
    expect(screen.queryByText("可以接收任务")).not.toBeInTheDocument();
    expect(calls.some((call) => call.path === "/api/platform/status")).toBe(true);
    expect(calls.every((call) => call.method === "GET")).toBe(true);
  });

  it("does not invent a coordinator state before the initial status read finishes", () => {
    const calls = stubStatusResponse(() => new Promise<Response>(() => {}));
    mount(<HomePage />);
    expect(screen.getByText("正在加载平台状态…")).toBeInTheDocument();
    expect(screen.queryByTestId("coordinator-status")).not.toBeInTheDocument();
    expect(calls.some((call) => call.path === "/api/platform/status")).toBe(true);
    expect(calls.every((call) => call.method === "GET")).toBe(true);
  });

  it("shows the original load failure when initial status is unavailable", async () => {
    const calls = stubStatusResponse(async () => Response.json({ error: "service_unavailable" }, { status: 503 }));
    mount(<HomePage />);
    expect(await screen.findByText("平台状态加载失败")).toBeInTheDocument();
    expect(screen.queryByTestId("coordinator-status")).not.toBeInTheDocument();
    expect(screen.queryByText(MANUAL_SERVICE)).not.toBeInTheDocument();
    expect(screen.queryByText(ONLINE_SERVICE)).not.toBeInTheDocument();
    expect(calls.some((call) => call.path === "/api/platform/status")).toBe(true);
    expect(calls.every((call) => call.method === "GET")).toBe(true);
  });

  it("reports an unavailable goal timeline without removing the selected Goal", async () => {
    vi.mocked(client.fetchGoalTimeline).mockRejectedValue(new Error("Timeline unavailable"));
    mount(<HomePage />, [], `/?goal=${goal.id}`);
    expect(await screen.findByText("执行过程加载失败")).toBeInTheDocument();
    expect(screen.getByTestId("active-goal-stream")).toBeInTheDocument();
    expect(screen.getByTestId("active-goal-header")).toHaveTextContent(goal.title);
  });

  it("retains the same cached Goal detail and exposes a retry after background failure", async () => {
    vi.mocked(client.fetchGoalSnapshot).mockRejectedValue(new Error("Goal detail unavailable"));
    mount(<HomePage />, [[["goals", goal.id, "snapshot"], { ...goal, quota_fit: null }]], `/?goal=${goal.id}`);
    expect(await screen.findByText("目标详情更新失败，显示上次内容")).toBeInTheDocument();
    expect(screen.getByTestId("active-goal-stream")).toBeInTheDocument();
    expect(screen.getByTestId("active-goal-header")).toHaveTextContent(goal.title);
    expect(within(screen.getByTestId("current-execution-section")).getByRole("button", { name: "重试" })).toBeInTheDocument();
  });
});
