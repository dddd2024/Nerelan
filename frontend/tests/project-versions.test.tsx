import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Link, MemoryRouter, Route, Routes } from "react-router";
import userEvent from "@testing-library/user-event";
import { ProjectLinks, splitProjects } from "@/components/project-links";
import { ProjectVersions } from "@/components/project-versions";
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
    await user.click(await screen.findByRole("button", { name: "Codex 已登录" }));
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
