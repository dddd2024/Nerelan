import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Link, MemoryRouter, Route, Routes } from "react-router";
import userEvent from "@testing-library/user-event";
import { ProjectLinks, splitProjects } from "@/components/project-links";
import { ProjectVersions } from "@/components/project-versions";
import { StartCard } from "@/components/start-card";
import * as platform from "@/lib/platform-client";
import type { PlatformGoal } from "@/lib/platform-client";
import { renderWithProviders } from "./test-utils";

const project = { repository: "local/tool-123", repoDir: "D:\\plans\\Tool", mode: "local", defaultBranch: "main" };
const newest = { number: 2, title: "新增查找快捷键", task_id: "new-task", goal_id: "goal-new", updated_at: "2026-12-16T02:00:00Z",
  commit_sha: "a".repeat(40), base_sha: "b".repeat(40), file_count: 2, checked: true, can_try: true };
const older = { ...newest, number: 1, task_id: "old-task", goal_id: "goal-old", title: "复核列表筛选",
  commit_sha: newest.base_sha, base_sha: "c".repeat(40) };
const unfinished = [{ kind: "draft", title: "继续完善检查", file_count: 1, can_continue: true,
  task_id: "task-draft", goal_id: "goal-draft" }];
const catalog = { repository: project.repository, current: newest, original: older, older: [older], unfinished, unavailable: 0 };
const response = (body: unknown) => new Response(JSON.stringify(body), { status: 200 });

beforeEach(() => { vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1"); });
afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

it("groups by exact registration, keeping distinct directories with the same name", () => {
  const sameName = { ...project, repository: "local/tool-456", repoDir: "D:\\other\\Tool" };
  const goals = [project, project, sameName, { repository: "external/Tool" }].map((entry, index) =>
    ({ id: "g-" + index, repository: entry.repository, updated_at: "2026-12-11" } as PlatformGoal));
  const { projects, remaining } = splitProjects(goals, [project, sameName]);
  expect(remaining.map(goal => goal.id)).toEqual(["g-3"]);
  renderWithProviders(<ProjectLinks projects={projects} compact />);
  expect(screen.getAllByRole("link")).toHaveLength(2);
  expect(screen.getByText(project.repoDir).closest("a")).toHaveAttribute("href", "/tasks?repository=local%2Ftool-123");
  expect(screen.getByText(sameName.repoDir).closest("a")).toHaveAttribute("href", "/tasks?repository=local%2Ftool-456");
});

it("launches the current version and exports the particular older save, without starting a task", async () => {
  const posts: Array<[string, unknown]> = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input));
    if (url.pathname === "/api/projects/versions" && url.searchParams.get("repository") === project.repository) return response(catalog);
    const body = JSON.parse(String(init?.body));
    posts.push([url.pathname, body]);
    const saved = url.pathname.includes("new-task") ? newest : older;
    return response({ task_id: saved.task_id, version: body.version, commit_sha: saved.commit_sha,
      folder: "C:/Copy", launcher: "Demo.pyw", opened: true });
  }));
  const user = userEvent.setup();
  renderWithProviders(<ProjectVersions project={project} desktop />);
  const current = within(await screen.findByRole("region", { name: "当前版本" }));
  expect(current.getByText(newest.title)).toBeVisible();
  expect(current.getByText("原需求")).toHaveAttribute("href", "/?goal=goal-new");
  expect(screen.getByRole("link", { name: "接着做" })).toHaveAttribute("href", "/?goal=goal-draft");
  expect(posts).toEqual([]);
  await user.click(current.getByRole("button", { name: "打开试用" }));
  expect(await current.findByText(/已启动「Demo.pyw」/)).toBeVisible();
  const history = within(screen.getByRole("region", { name: "旧版本" }));
  await user.click(history.getByRole("button", { name: "取回这版" }));
  expect(await history.findByText(/这个版本文件夹已打开/)).toBeVisible();
  expect(posts).toEqual([["/api/tasks/new-task/export-local", { version: "try" }],
    ["/api/tasks/old-task/export-local", { version: "saved" }]]);
});

it("cannot present another project's data or an unverified result as current", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => response({ ...catalog, repository: "other/tool" })));
  renderWithProviders(<ProjectVersions project={project} desktop />);
  expect(await screen.findByRole("alert")).toHaveTextContent("暂时无法核对");
  expect(screen.queryByText(newest.title)).toBeNull();
});

it("never guesses the original and keeps work stopped before the first edit reachable", async () => {
  const waiting = { ...unfinished[0], kind: "retry", file_count: undefined };
  vi.stubGlobal("fetch", vi.fn(async () => response({
    ...catalog, original: null, unavailable: 1, unfinished: [waiting],
  })));
  renderWithProviders(<ProjectVersions project={project} desktop />);
  expect(await screen.findByRole("link", { name: "选择助手继续" })).toHaveAttribute("href", "/?goal=goal-draft");
  expect(screen.queryByRole("button", { name: "取回原版" })).toBeNull();
  expect(screen.getByRole("button", { name: "取回这版" })).toBeVisible();
  expect(screen.queryByText(/个文件的改动/)).toBeNull();
  expect(screen.getByText("第 2 版")).toBeVisible();
});

it("does not call a newer unchecked save an older working release", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => response({
    ...catalog, current: older, older: [{ ...newest, checked: false }], unfinished: [],
  })));
  renderWithProviders(<ProjectVersions project={project} desktop />);
  expect(within(await screen.findByRole("region", { name: "未核验的保存记录" })).getByText(newest.title)).toBeVisible();
  expect(within(screen.getByRole("region", { name: "旧版本" })).queryByText(newest.title)).toBeNull();
  expect(within(screen.getByRole("region", { name: "当前版本" })).getByText(older.title)).toBeVisible();
});

it("refreshes the project after creating a continuation draft in the same window", async () => {
  const client = new QueryClient({ defaultOptions: {
    queries: { staleTime: Infinity, gcTime: Infinity, refetchOnWindowFocus: false, retry: false },
  } });
  const other = ["project-versions", "local/another-project"];
  client.setQueryData(other, { marker: "unrelated" });
  let created = false;
  const posts: string[] = [];
  const goalId = "newly-created-draft";
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input));
    if (init?.method === "POST") {
      posts.push(url.pathname);
      if (url.pathname === "/api/desktop-assistants/codex") {
        return response({ executor_kind: "codex", binding_ref: "native-ref", model_id: "ordinary" });
      }
      if (url.pathname !== "/api/goals") throw new Error("Unexpected write " + url.pathname);
      expect(JSON.parse(String(init.body))).toMatchObject({
        repository: project.repository, continue_from: newest.task_id,
      });
      created = true;
      return response({ id: goalId, status: "DRAFT", repository: project.repository });
    }
    if (url.pathname === "/api/platform/status") {
      return response({ desktop_assistants: { codex: "managed_login_ready" } });
    }
    if (url.pathname !== "/api/projects/versions") throw new Error("Unexpected read " + url.pathname);
    expect(url.searchParams.get("repository")).toBe(project.repository);
    return response({ ...catalog, unfinished: created ? [{
      kind: "plan", title: "调整查找结果的排序", goal_id: goalId,
    }] : [] });
  }));
  const user = userEvent.setup();
  try {
    render(<QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/project"]}>
        <Routes>
          <Route path="/project" element={<ProjectVersions project={project} desktop />} />
          <Route path="/approvals" element={<Link to="/project">返回项目</Link>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>);
    const current = within(await screen.findByRole("region", { name: "当前版本" }));
    expect(screen.queryByRole("link", { name: "确认需求" })).toBeNull();
    await user.click(current.getByRole("button", { name: "在这个版本上继续改" }));
    await user.type(screen.getByLabelText("接下来想怎么改？"), "调整查找结果的排序");
    await user.click(await screen.findByRole("button", { name: "Codex" }));
    await screen.findByRole("button", { name: "Codex 已选用" });
    await user.click(screen.getByRole("button", { name: "下一步，确认修改" }));
    await user.click(await screen.findByRole("link", { name: "返回项目" }));
    expect(await screen.findByRole("link", { name: "确认需求" })).toHaveAttribute("href", "/approvals?goal=" + goalId);
    expect(within(screen.getByRole("region", { name: "当前版本" })).getByText(newest.title)).toBeVisible();
    expect(client.getQueryState(other)?.isInvalidated).toBe(false);
    expect(posts).toEqual(["/api/desktop-assistants/codex", "/api/goals"]);
  } finally {
    client.clear();
  }
});

it.each(["before return", "after return"] as const)(
  "ignores project GET started before activation when it lands %s", async timing => {
    const client = new QueryClient({ defaultOptions: {
      queries: { staleTime: Infinity, gcTime: Infinity, refetchOnWindowFocus: false, retry: false },
    } });
    const goal = {
      id: "goal-projected", status: "PLANNED", repository: project.repository, revision: 2,
      objective: "重新整理查找结果", orchestration_mode: "single",
      tasks: [{ id: "T001", title: "整理结果", dependencies: [] }],
    } as unknown as PlatformGoal;
    const plan = { kind: "plan", goal_id: goal.id, task_id: null, title: goal.objective };
    const active = { ...plan, kind: "active", task_id: "synthetic-task" };
    const stale = { ...catalog, unfinished: [plan] };
    let started = false;
    let reads = 0;
    let delayedSignal: AbortSignal | null | undefined;
    let finishOldRead: ((value: Response) => void) | undefined;
    async function releaseOldResponse() {
      const complete = finishOldRead;
      finishOldRead = undefined;
      if (complete) await act(async () => complete(response(stale)));
    }
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input));
      if (url.pathname !== "/api/projects/versions") throw new Error("Unexpected request " + url.pathname);
      expect(url.searchParams.get("repository")).toBe(project.repository);
      if (++reads === 2) {
        delayedSignal = init?.signal;
        // The mock still settles even if transport was aborted.
        return new Promise<Response>(resolve => { finishOldRead = resolve; });
      }
      return response(started ? { ...catalog, unfinished: [active] } : stale);
    }));
    vi.spyOn(platform, "fetchOwnerWindowCard").mockResolvedValue({
      preset: "once", confirmation: "ui",
      presets: { once: { label: "只做这一次", hours: 2, max_concurrent: 1, max_retries: 0, max_token_units: 0 } },
      request: { once: true, goal_ids: [goal.id], hours: 2, max_tasks: 1, max_concurrent: 1, max_retries: 0,
        max_token_units: 0, max_cost_micro_units: 0, capabilities: ["execute_task", "validate_task"] },
    });
    vi.spyOn(platform, "preflightOwnerWindow").mockResolvedValue({
      ok: true, checks: [], preview: [], confirmation: "ui", card_digest: "c".repeat(64),
      scope: {
        repository: project.repository, base_sha: newest.commit_sha,
        goals: [{ id: goal.id, revision: goal.revision, objective: goal.objective, mode: "single",
          tasks: [{ id: "T001", title: "整理结果" }] }],
        pool: [], pool_skipped: [], envelope: {}, paid_api: "excluded",
      },
    });
    const start = vi.spyOn(platform, "activateOwnerWindow").mockImplementation(async () => {
      started = true;
      return { id: "synthetic-window" } as platform.PlatformWindow;
    });
    const user = userEvent.setup();
    const view = render(<QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/project"]}>
        <Routes>
          <Route path="/project" element={<ProjectVersions project={project} desktop />} />
          <Route path="/approvals" element={<StartCard goal={goal} localFolder={project.repoDir} />} />
          <Route path="/" element={<Link to="/project">返回项目</Link>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>);
    try {
      const approval = await screen.findByRole("link", { name: "确认需求" });
      await user.click(screen.getByRole("button", { name: "刷新" }));
      await waitFor(() => expect(finishOldRead).toBeTypeOf("function"));
      await user.click(approval);
      await waitFor(() => expect(screen.getByTestId("start-button")).toBeEnabled());
      await user.click(screen.getByTestId("start-button"));
      const back = await screen.findByRole("link", { name: "返回项目" });
      if (timing === "before return") await releaseOldResponse();
      await user.click(back);
      if (timing === "after return") await releaseOldResponse();
      expect(await screen.findByRole("link", { name: "查看进度" })).toHaveAttribute("href", "/?goal=" + goal.id);
      expect(screen.queryByRole("link", { name: "确认需求" })).toBeNull();
      expect(delayedSignal?.aborted).toBe(true);
      expect(reads).toBe(3);
      expect(start).toHaveBeenCalledTimes(1);
    } finally {
      await releaseOldResponse();
      view.unmount();
      client.clear();
      vi.restoreAllMocks();
    }
  },
);

it("previews the selected older checked web tool and never falls back to the current version", async () => {
  const user = userEvent.setup();
  const calls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input)).pathname;
    if (init?.method !== "POST") return response({ ...catalog, original: null, current: { ...newest, can_try: true } });
    calls.push(path);
    return response({ task_id: newest.task_id, commit_sha: newest.commit_sha, opened: true });
  }));
  renderWithProviders(<ProjectVersions project={{ ...project, offlineApp: true }} desktop />);
  const previous = within(await screen.findByRole("region", { name: "旧版本" }));
  const commit = previous.getByText(older.commit_sha);
  expect(commit).not.toBeVisible();
  await user.click(commit.closest("details")!.querySelector("summary")!);
  expect(commit).toBeVisible();
  await user.dblClick(previous.getByRole("button", { name: "打开这版试用" }));
  expect(await previous.findByRole("alert")).toBeInTheDocument();
  expect(calls).toEqual(["/api/tasks/old-task/preview-local"]);
});
