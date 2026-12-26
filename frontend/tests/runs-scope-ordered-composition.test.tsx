import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider, onlineManager } from "@tanstack/react-query";
import { MemoryRouter } from "react-router";
import { renderWithProviders } from "./test-utils";
import { RunsPage } from "@/routes/runs";
import type { PlatformAgentRun } from "@/lib/platform-client";

function jsonResponse(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), { status, headers: { "Content-Type": "application/json" } });
}

const matching: PlatformAgentRun = {
  task_id: "later-match", title: "后续页运行", repository: "sample/fixture",
  status: "QUEUED", state: "QUEUED", executor_kind: "deterministic_fixture",
  orchestration_mode: "single", created_at: "2026-12-01T00:00:00Z",
  updated_at: "2026-12-01T00:00:00Z", failure_classification: "",
  goal_id: "goal-has-next", goal_title: "[UX] 实际目标标题", window_id: "fixture-window",
  stage: "PLAN", liveness: "WAITING", budget: null, publication: null,
  usage: { status: "USAGE_UNKNOWN", input_units: 0, output_units: 0, reasoning_units: 0,
    cache_read_units: 0, cache_write_units: 0, cost_micro_units: 0, total_token_units: 0,
    observation_count: 0, unknown_observation_count: 0, provenance_ids: [], per_role: [] },
};

beforeEach(() => { window.sessionStorage.clear(); });
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  window.sessionStorage.clear();
});

describe("Narrow #2167 ordered recovery composition", () => {
  it.each([
    ["整理离线验收记录", "整理离线验收记录"],
    ["[UX] 实际目标标题", "实际目标标题"],
    ["   ", "goal-pending"],
  ])("#2167 preserves the direct Goal title or exact-ID fallback (%s)", async (title, expected) => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const path = new URL(url).pathname;
      if ((init?.method ?? "GET") !== "GET") throw new Error("Unexpected non-GET");
      if (path === "/api/goals/goal-pending") {
        return jsonResponse({ id: "goal-pending", title, status: "DRAFT" });
      }
      if (path === "/api/runs") {
        return jsonResponse({ runs: [{ task_id: "other", goal_id: "unrelated", goal_title: "其他目标" }],
          total: 1, next_cursor: null });
      }
      throw new Error("Unexpected request: " + path);
    }));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const view = render(<QueryClientProvider client={client}><MemoryRouter initialEntries={["/runs?goal=goal-pending"]}>
      <RunsPage />
    </MemoryRouter></QueryClientProvider>);
    try {
      expect(await screen.findByTestId("runs-goal-page-empty")).toHaveTextContent("最后一页");
      await waitFor(() => expect(client.getQueryState(["goals", "goal-pending"])?.status).toBe("success"));
      await waitFor(() => expect(screen.getByTestId("runs-goal-filter"))
        .toHaveTextContent("目标：" + expected + " · 当前页 0 条关联运行"));
    } finally {
      view.unmount();
      client.clear();
    }
  });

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
  it("#2167 follows the real next cursor to a matching later-page run", async () => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    const reads: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const endpoint = new URL(url);
      const path = endpoint.pathname + endpoint.search;
      const method = init?.method ?? "GET";
      reads.push(method + " " + path);
      if (method !== "GET") throw new Error("Unexpected non-GET");
      if (path === "/api/runs") {
        return jsonResponse({ runs: [{ ...matching, task_id: "unrelated-run", goal_id: "other-goal", goal_title: "其他目标" }],
          total: 2, next_cursor: "cursor-page-2" });
      }
      if (path === "/api/runs?cursor=cursor-page-2") {
        return jsonResponse({ runs: [matching], total: 2, next_cursor: null });
      }
      if (path === "/api/goals/goal-has-next") {
        return jsonResponse({ id: "goal-has-next", title: matching.goal_title, status: "DRAFT" });
      }
      throw new Error("Unexpected request: " + path);
    }));
    const user = userEvent.setup();
    const view = renderWithProviders(<RunsPage />, { initialEntries: ["/runs?goal=goal-has-next"] });
    try {
      const empty = await screen.findByTestId("runs-goal-page-empty");
      expect(empty).toHaveTextContent("可以继续翻页查找");
      expect(empty).not.toHaveTextContent("恢复联网后");
      expect(screen.getByRole("button", { name: "下一页" })).toBeEnabled();
      expect(screen.queryByTestId("run-unrelated-run")).not.toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: "下一页" }));
      expect(await screen.findByTestId("run-later-match")).toBeInTheDocument();
      expect(screen.getByTestId("run-goal-later-match")).toHaveTextContent("目标：实际目标标题");
      expect(screen.queryByTestId("runs-goal-page-empty")).not.toBeInTheDocument();
      expect(screen.getByTestId("runs-goal-filter")).toHaveTextContent("目标：实际目标标题 · 当前页 1 条关联运行");
      expect(screen.getByRole("button", { name: "下一页" })).toBeDisabled();
      expect(reads).toContain("GET /api/runs");
      expect(reads).toContain("GET /api/runs?cursor=cursor-page-2");
      expect(reads.every((read) => ["GET /api/runs", "GET /api/runs?cursor=cursor-page-2",
        "GET /api/goals/goal-has-next"].includes(read))).toBe(true);
    } finally {
      view.unmount();
    }
  });

  it("#2174 conditions the cached next-page hint on reconnect while paging is disabled", async () => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    const fetchMock = vi.fn(async () => { throw new Error("Unexpected fetch while paused"); });
    vi.stubGlobal("fetch", fetchMock);
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, networkMode: "online" } },
    });
    client.setQueryData(["runs", "history", undefined],
      { items: [], total: 81, next_cursor: "cursor-page-2" }, { updatedAt: 1 });
    const wasOnline = onlineManager.isOnline();
    let view: ReturnType<typeof render> | undefined;
    onlineManager.setOnline(false);
    try {
      view = render(<QueryClientProvider client={client}><MemoryRouter initialEntries={["/runs?goal=goal-has-next"]}>
        <RunsPage />
      </MemoryRouter></QueryClientProvider>);
      expect(await screen.findByTestId("runs-offline-stale")).toHaveTextContent("显示已缓存的记录");
      const empty = screen.getByTestId("runs-goal-page-empty");
      expect(empty).toHaveTextContent("恢复联网后可以继续翻页查找");
      expect(empty).not.toHaveTextContent("；可以继续翻页");
      expect(screen.getByRole("button", { name: "下一页" })).toBeDisabled();
      expect(screen.getByText(/全局共 81 条/)).toBeInTheDocument();
      expect(screen.getByTestId("runs-goal-filter")).toHaveTextContent("当前页 0 条关联运行");
      expect(client.getQueryState(["runs", "history", undefined])?.fetchStatus).toBe("paused");
      expect(fetchMock).not.toHaveBeenCalled();
    } finally {
      view?.unmount();
      client.clear();
      onlineManager.setOnline(wasOnline);
    }
  });

  it("#2174 distinguishes offline paused fetch and on reconnect reads only the mocked list", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, networkMode: "online" } },
    });
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    const reads: string[] = [];
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      const endpoint = new URL(url);
      const method = init?.method ?? "GET";
      const path = endpoint.pathname + endpoint.search;
      reads.push(method + " " + path);
      if (method === "GET" && path === "/api/runs") {
        return jsonResponse({ runs: [], total: 0, next_cursor: null });
      }
      throw new Error("Unexpected request: " + method + " " + path);
    });
    vi.stubGlobal("fetch", fetchMock);
    const wasOnline = onlineManager.isOnline();
    let view: ReturnType<typeof render> | undefined;
    onlineManager.setOnline(false);
    try {
      view = render(<QueryClientProvider client={client}><MemoryRouter initialEntries={["/runs"]}>
        <RunsPage />
      </MemoryRouter></QueryClientProvider>);
      const offline = await screen.findByTestId("runs-offline");
      expect(offline).toHaveTextContent("当前处于离线状态，读取已暂停");
      expect(offline).toHaveTextContent("不代表没有运行记录");
      expect(screen.queryByTestId("runs-loading")).not.toBeInTheDocument();
      expect(screen.queryByText("还没有 Agent 运行记录。")).not.toBeInTheDocument();
      expect(client.getQueryState(["runs", "history", undefined])?.fetchStatus).toBe("paused");
      expect(fetchMock).not.toHaveBeenCalled();
      act(() => onlineManager.setOnline(true));
      expect(await screen.findByText("还没有 Agent 运行记录。")).toBeInTheDocument();
      expect(screen.queryByTestId("runs-offline")).not.toBeInTheDocument();
      expect(screen.queryByTestId("runs-offline-stale")).not.toBeInTheDocument();
      expect(reads).toEqual(["GET /api/runs"]);
      expect(fetchMock).toHaveBeenCalledTimes(1);
    } finally {
      view?.unmount();
      client.clear();
      onlineManager.setOnline(wasOnline);
    }
  });

  it("#2174 does not report zero goal runs before the first offline page read, then shows the actual count", async () => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    const reads: string[] = [];
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      const endpoint = new URL(url);
      const read = (init?.method ?? "GET") + " " + endpoint.pathname + endpoint.search;
      reads.push(read);
      if (read !== "GET /api/runs") throw new Error("Unexpected request: " + read);
      return jsonResponse({
        runs: [matching, { ...matching, task_id: "unrelated-run", goal_id: "other-goal", goal_title: "其他目标" }],
        total: 2, next_cursor: null,
      });
    });
    vi.stubGlobal("fetch", fetchMock);
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, networkMode: "online" } },
    });
    const wasOnline = onlineManager.isOnline();
    let view: ReturnType<typeof render> | undefined;
    onlineManager.setOnline(false);
    try {
      view = render(<QueryClientProvider client={client}><MemoryRouter initialEntries={["/runs?goal=goal-has-next"]}>
        <RunsPage />
      </MemoryRouter></QueryClientProvider>);
      expect(await screen.findByTestId("runs-offline")).toHaveTextContent("不代表没有运行记录");
      const filter = screen.getByTestId("runs-goal-filter");
      expect(filter).not.toHaveTextContent("当前页 0 条关联运行");
      expect(filter).toHaveTextContent("目标：goal-has-next · 当前页尚未读取");
      expect(screen.queryByTestId("runs-goal-page-empty")).not.toBeInTheDocument();
      expect(screen.queryByTestId("runs-loading")).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "下一页" })).toBeDisabled();
      expect(screen.getByRole("link", { name: "查看全部运行" })).toHaveAttribute("href", "/runs");
      expect(client.getQueryState(["runs", "history", undefined])?.data).toBeUndefined();
      expect(client.getQueryState(["runs", "history", undefined])?.fetchStatus).toBe("paused");
      expect(fetchMock).not.toHaveBeenCalled();

      act(() => onlineManager.setOnline(true));
      expect(await screen.findByTestId("run-later-match")).toBeInTheDocument();
      expect(filter).toHaveTextContent("目标：实际目标标题 · 当前页 1 条关联运行");
      expect(filter).not.toHaveTextContent("当前页尚未读取");
      expect(screen.queryByTestId("run-unrelated-run")).not.toBeInTheDocument();
      expect(screen.queryByTestId("runs-offline")).not.toBeInTheDocument();
      expect(screen.queryByTestId("runs-goal-page-empty")).not.toBeInTheDocument();
      expect(screen.getByText(/全局共 2 条/)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "下一页" })).toBeDisabled();
      expect(reads).toEqual(["GET /api/runs"]);
    } finally {
      view?.unmount();
      client.clear();
      onlineManager.setOnline(wasOnline);
    }
  });

  it("#2174 leaves the goal count unread during the initial load and a failed page read", async () => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    let resolvePage!: (response: Response) => void;
    const pageResponse = new Promise<Response>((resolve) => { resolvePage = resolve; });
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if ((init?.method ?? "GET") !== "GET" || new URL(url).pathname !== "/api/runs") {
        throw new Error("Unexpected request");
      }
      return pageResponse;
    });
    vi.stubGlobal("fetch", fetchMock);
    const view = renderWithProviders(<RunsPage />, { initialEntries: ["/runs?goal=goal-has-next"] });
    try {
      expect(await screen.findByTestId("runs-loading")).toBeInTheDocument();
      const filter = screen.getByTestId("runs-goal-filter");
      expect(filter).not.toHaveTextContent("当前页 0 条关联运行");
      expect(filter).toHaveTextContent("当前页尚未读取");
      act(() => resolvePage(jsonResponse({ detail: "unavailable" }, 503)));
      expect(await screen.findByRole("alert")).toHaveTextContent("暂时无法加载 Agent 运行。");
      expect(filter).not.toHaveTextContent("当前页 0 条关联运行");
      expect(filter).toHaveTextContent("当前页尚未读取");
      expect(screen.getByRole("button", { name: "重试" })).toBeEnabled();
      expect(screen.queryByTestId("runs-goal-page-empty")).not.toBeInTheDocument();
      expect(fetchMock).toHaveBeenCalledTimes(1);
    } finally {
      view.unmount();
    }
  });

  it.each([403, 200])("does not promote an unverified Goal title (%i)", async (status) => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    const reads: { pathname: string; method: string }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const pathname = new URL(url).pathname;
      reads.push({ pathname, method: init?.method ?? "GET" });
      return pathname === "/api/goals/goal-denied"
        ? jsonResponse({ id: status === 403 ? "goal-denied" : "other-goal", title: "错误标题", status: "DRAFT" }, status)
        : jsonResponse({ runs: [], total: 1, next_cursor: null });
    }));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={client}><MemoryRouter initialEntries={["/runs?goal=goal-denied"]}>
      <RunsPage />
    </MemoryRouter></QueryClientProvider>);
    expect(await screen.findByTestId("runs-goal-page-empty")).toHaveTextContent("最后一页");
    await waitFor(() => expect(client.getQueryState(["goals", "goal-denied"])?.status).toBe("error"));
    expect(reads).toContainEqual({ pathname: "/api/goals/goal-denied", method: "GET" });
    expect(reads.every((read) => read.method === "GET")).toBe(true);
    expect(screen.getByTestId("runs-goal-filter")).toHaveTextContent("goal-denied");
    expect(screen.getByTestId("runs-goal-filter")).not.toHaveTextContent("错误标题");
  });
});
