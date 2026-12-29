import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ConversationPanel } from "@/components/conversation-panel";

const record = (id: string, title: string) => ({ id, title, status: "QUEUED", repository: "sample/cache" });
const key = { queryKey: ["tasks"], exact: true } as const;
let mode: "ok" | "network" | 401 | 403 | 503;
let tasks: ReturnType<typeof record>[];
let reads: number;
let client: QueryClient;

function LocationProbe() {
  return <output aria-label="测试地址">{useLocation().pathname}</output>;
}

function open() {
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ConversationPanel open onClose={() => {}} />
        <LocationProbe />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function refresh() {
  await act(async () => { await client.refetchQueries(key); });
}

beforeEach(() => {
  mode = "ok";
  reads = 0;
  tasks = [record("cached-first", "缓存前置记录"), record("cached-second", "缓存第二条记录")];
  client = new QueryClient({ defaultOptions: { queries: { retryDelay: 0, gcTime: 0, refetchOnWindowFocus: false } } });
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
  vi.stubGlobal("fetch", vi.fn(async (input: string | URL | Request) => {
    const path = new URL(input instanceof Request ? input.url : String(input), "http://127.0.0.1:8766").pathname;
    if (path === "/api/projects") return Response.json({ projects: [] });
    if (path === "/api/goals") return Response.json({ goals: [] });
    if (path !== "/api/tasks") throw new Error("Unexpected test request: " + path);
    reads++;
    if (mode === "network") throw new TypeError("Failed to fetch");
    return mode === "ok" ? Response.json({ tasks, total: tasks.length }) : Response.json({}, { status: mode });
  }));
});

afterEach(() => {
  cleanup();
  client.clear();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

it.each([503, "network"] as const)("keeps ordered, keyboard-selectable cache during refresh failure %s", async (failure) => {
  open();
  const user = userEvent.setup();
  const input = screen.getByTestId("task-search-input");
  await screen.findByTestId("conversation-task-cached-first");
  await user.type(input, "缓存");
  const options = () => screen.getAllByRole("option").map((item) => item.getAttribute("data-testid"));
  expect(options()).toEqual(["conversation-task-cached-first", "conversation-task-cached-second"]);
  await user.keyboard("{ArrowDown}");
  const selected = screen.getByRole("option", { selected: true });
  expect(selected).toHaveAttribute("data-testid", "conversation-task-cached-second");

  mode = failure;
  await refresh();
  await screen.findByText("任务列表未能刷新，显示上次加载的结果。");
  expect(client.getQueryData(key.queryKey)).toHaveLength(2);
  expect(options()).toEqual(["conversation-task-cached-first", "conversation-task-cached-second"]);
  expect(screen.getByText("显示 2 项结果")).toBeVisible();
  expect(input).toHaveFocus();
  expect(screen.getByRole("option", { selected: true })).toBe(selected);
  await user.keyboard("{Enter}");
  expect(screen.getByText("/tasks/cached-second")).toBeVisible();

  await user.clear(input);
  await user.type(input, "刷新后");
  expect(screen.getByText("结果不完整")).toBeVisible();
  expect(screen.queryByTestId("conversation-panel-empty")).not.toBeInTheDocument();

  tasks = [record("fresh", "刷新后的新记录")];
  mode = "ok";
  await refresh();
  expect(await screen.findByTestId("conversation-task-fresh")).toBeVisible();
  expect(screen.queryByTestId("conversation-panel-task-refresh-error")).not.toBeInTheDocument();
  expect(screen.getByText("显示 1 项结果")).toBeVisible();
});

it("does not present a first failed read as empty or cached", async () => {
  mode = 503;
  open();
  await userEvent.type(screen.getByTestId("task-search-input"), "缓存");
  expect(await screen.findByTestId("conversation-panel-error")).toHaveTextContent("无法加载任务列表。");
  expect(screen.getByText("结果不完整")).toBeVisible();
  expect(screen.queryByTestId("conversation-panel-task-refresh-error")).not.toBeInTheDocument();
  expect(screen.queryByTestId("conversation-panel-empty")).not.toBeInTheDocument();
  expect(screen.queryByTestId("conversation-panel-list")).not.toBeInTheDocument();
});

it.each([401, 403] as const)("does not re-expose pre-denial cache after %s until a successful read", async (denial) => {
  open();
  await screen.findByTestId("conversation-task-cached-first");
  await userEvent.type(screen.getByTestId("task-search-input"), "缓存");
  mode = denial;
  const before = reads;
  await refresh();
  expect(await screen.findByTestId("conversation-panel-error")).toHaveTextContent("访问凭证");
  expect(reads - before).toBe(1);
  expect(screen.queryByTestId("conversation-task-cached-first")).not.toBeInTheDocument();

  mode = 503;
  await refresh();
  expect(await screen.findByText("结果不完整")).toBeVisible();
  expect(client.getQueryData(key.queryKey)).toHaveLength(2);
  expect(screen.queryByTestId("conversation-task-cached-first")).not.toBeInTheDocument();
  expect(screen.queryByTestId("conversation-panel-task-refresh-error")).not.toBeInTheDocument();

  mode = "ok";
  await refresh();
  expect(await screen.findByTestId("conversation-task-cached-first")).toBeVisible();
  mode = 503;
  await refresh();
  expect(await screen.findByTestId("conversation-panel-task-refresh-error")).toBeVisible();
  expect(screen.getByTestId("conversation-task-cached-first")).toBeVisible();
});

it.each([401, 403])("retains %s across a palette remount, manual writes and unrelated success", async denial => {
  const goal = { id: "g", title: "缓存目标", status: "DRAFT", repository: "sample/cache", tasks: [], task_links: [] };
  let status = 200;
  let malformed = false;
  const fetchList = vi.fn(async (input: string | URL | Request) => {
    const path = new URL(String(input), "http://localhost").pathname;
    if (path === "/api/projects") return Response.json({ projects: [] });
    if (status !== 200) return Response.json({}, { status });
    if (malformed) return Response.json({ unexpected: [] });
    return Response.json(path === "/api/goals" ? { goals: [goal] } : { tasks });
  });
  vi.stubGlobal("fetch", fetchList);
  client = new QueryClient({ defaultOptions: { queries: { retry: false, retryDelay: 0 } } });
  const goals = { queryKey: ["goals"], exact: true };
  const task = () => screen.queryByTestId("conversation-task-cached-first");
  const saved = () => screen.queryByTestId("conversation-goal-g");
  const refreshBoth = () => act(async () => {
    await Promise.all([client.refetchQueries(key), client.refetchQueries(goals)]);
  });
  open();
  await screen.findByTestId("conversation-task-cached-first");
  await screen.findByTestId("conversation-goal-g");
  const cached = client.getQueryData(key.queryKey);
  status = 503;
  await refreshBoth();
  expect(task()).toBeVisible();
  expect(saved()).toBeVisible();
  status = denial;
  await refreshBoth();
  await screen.findByTestId("conversation-panel-error");
  expect(saved()).toBeNull();
  expect(task()).toBeNull();
  cleanup();
  const before = fetchList.mock.calls.length;
  const write = () => {
    client.setQueryData(key.queryKey, cached);
    client.setQueryData(goals.queryKey, [goal]);
  };
  write();
  await client.fetchQuery({ queryKey: ["goals", "g"], queryFn: async () => goal });
  open();
  expect(fetchList).toHaveBeenCalledTimes(before);
  expect(task()).toBeNull();
  expect(saved()).toBeNull();
  status = 503;
  await refreshBoth();
  expect(task()).toBeNull();
  expect(saved()).toBeNull();
  status = 200;
  malformed = true;
  await refreshBoth();
  await act(async () => { write(); });
  expect(task()).toBeNull();
  expect(saved()).toBeNull();
  malformed = false;
  await refresh();
  expect(await screen.findByTestId("conversation-task-cached-first")).toBeVisible();
  expect(saved()).toBeNull();
  await act(async () => { await client.refetchQueries(goals); });
  expect(await screen.findByTestId("conversation-goal-g")).toBeVisible();
});
