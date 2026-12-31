import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { TasksPage } from "@/routes/tasks";
import * as projectClient from "@/lib/project-client";
import { ProjectLinks, splitProjects } from "@/components/project-links";
import { renderWithProviders } from "./test-utils";

const tool = {
  repository: "local/nerelan-app-123", repoDir: "D:/独立工具", mode: "local",
  defaultBranch: "main", offlineApp: true, appTitle: "做一个同名文件检查工具。",
};
const current = { task_id: "save-B", commit_sha: "b".repeat(40), number: 2, checked: true, can_try: true };
const history = { repository: tool.repository, current, unavailable: 0, older: [{ number: 1 }], unfinished: [] };
const open = () => screen.getByRole("button", { name: /打开已保存版/ });

beforeEach(() => { vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1"); });
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

function host(read: () => Response | Promise<Response>, saved = current) {
  const calls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const target = new URL(String(url));
    calls.push([init?.method ?? "GET", target.pathname].join(" "));
    if (target.pathname === "/api/projects/versions") {
      expect(target.searchParams.get("repository")).toBe(tool.repository);
      expect(init?.cache).toBe("no-store");
      return read();
    }
    expect(init?.body).toBe("{}");
    return Response.json({ opened: true, task_id: saved.task_id, commit_sha: saved.commit_sha });
  }));
  return calls;
}

it("keeps earlier work beyond 100 goals even when only its new draft is visible", () => {
  const saved = { ...tool, hasWorkHistory: true };
  const draft = { repository: tool.repository, status: "DRAFT", task_links: [] };
  const page = [draft, ...Array.from({ length: 99 }, (_, i) => ({ repository: "other/" + i }))] as import("@/lib/platform-client").PlatformGoal[];
  const { projects, remaining } = splitProjects(page, [saved]);
  expect(projects).toEqual([saved]);
  expect(remaining).toContain(draft);
  expect(splitProjects([], [saved]).projects).toEqual([saved]);
});

it("does not promote a titled draft-only seed outside the page", () => {
  const seed = { ...tool, hasWorkHistory: false };
  expect(splitProjects([], [seed]).projects).toEqual([]);
});

it("opens the latest checked offline delivery on demand without dispatching or preloading", async () => {
  const user = userEvent.setup();
  const calls = host(() => Response.json(history));
  renderWithProviders(<ProjectLinks desktop projects={[tool]} />);
  expect(calls).toEqual([]);
  await user.dblClick(open());
  expect(await screen.findByRole("status")).toHaveTextContent("第 2 版");
  expect(screen.getByRole("status")).toHaveTextContent("bbbbbbbb");
  expect(calls).toEqual(["GET /api/projects/versions", "POST /api/tasks/save-B/preview-local"]);
  expect(screen.getByRole("link", { name: /版本和草稿/ })).toHaveAttribute("href", "/tasks?repository=local%2Fnerelan-app-123");
});

it("a second open checks again, even after a previously successful preview", async () => {
  const user = userEvent.setup();
  const calls = host(vi.fn().mockImplementationOnce(() => Response.json(history))
    .mockImplementationOnce(() => Response.json({ ...history, unavailable: 1 })));
  renderWithProviders(<ProjectLinks desktop projects={[tool]} />);
  await user.click(open());
  await screen.findByRole("status");
  await user.click(open());
  await screen.findByRole("alert");
  expect(screen.queryByText(/已打开第 2 版/)).toBeNull();
  expect(calls).toEqual(["GET /api/projects/versions", "POST /api/tasks/save-B/preview-local", "GET /api/projects/versions"]);
});

it.each([
  { current: null }, { current: { ...current, checked: false } }, { current: { ...current, can_try: false } },
  { current: { ...current, commit_sha: "" } }, { current: { ...current, task_id: "" } },
  { unavailable: 1 }, { repository: "local/other" }, { older: [{ number: 3, checked: false }] },
  { older: [{ number: -1 }] },
])("does not fall back to an older or unverifiable version %j", async delta => {
  const user = userEvent.setup();
  const calls = host(() => Response.json({ ...history, ...delta }));
  renderWithProviders(<ProjectLinks desktop projects={[tool]} />);
  await user.click(open());
  expect(await screen.findByRole("alert")).toHaveTextContent("版本和草稿");
  expect(calls).toEqual(["GET /api/projects/versions"]);
});

it("refuses a mismatched open acknowledgement without retrying", async () => {
  const calls = host(() => Response.json(history), { ...current, task_id: "save-A" });
  renderWithProviders(<ProjectLinks desktop projects={[tool]} />);
  await userEvent.click(open());
  expect(await screen.findByRole("alert")).toHaveTextContent("未能确认");
  expect(calls).toHaveLength(2);
});

it("never opens a late response after leaving or duplicates the request", async () => {
  let finish!: (response: Response) => void;
  const pending = new Promise<Response>(resolve => { finish = resolve; });
  const calls = host(() => pending);
  const view = renderWithProviders(<ProjectLinks desktop projects={[tool]} />);
  await userEvent.dblClick(open());
  expect(open()).toBeDisabled();
  view.unmount();
  await act(async () => finish(Response.json(history)));
  await waitFor(() => expect(calls).toEqual(["GET /api/projects/versions"]));
});

it("keeps native folders, compact navigation and clients without desktop permission link-only", () => {
  const view = renderWithProviders(<ProjectLinks projects={[tool]} />);
  expect(screen.queryByRole("button")).toBeNull();
  view.rerender(<ProjectLinks desktop compact projects={[tool]} />);
  expect(screen.queryByRole("button")).toBeNull();
  view.rerender(<ProjectLinks desktop projects={[{ ...tool, offlineApp: false }]} />);
  expect(screen.queryByRole("button")).toBeNull();
});

it("names the exact version and distinguishes unsaved work from the opened file", async () => {
  host(() => Response.json({ ...history, unfinished: [{ kind: "unsaved" }] }));
  renderWithProviders(<ProjectLinks desktop projects={[tool]} />);
  await userEvent.click(open());
  expect(await screen.findByRole("status")).toHaveTextContent("未包含尚未保存的改动");
});

it("names plain folders and their real task destination without offering Git history or offline open", async () => {
  vi.unstubAllEnvs();
  const folder = { ...tool, offlineApp: false, mode: "directory", repoDir: "D:/课程/材料清单" };
  const view = renderWithProviders(<ProjectLinks desktop projects={[folder]} />);
  expect(screen.queryByRole("button")).toBeNull();
  expect(screen.getByRole("link")).toHaveTextContent("任务记录");
  expect(screen.queryByText("版本和草稿")).toBeNull();
  view.unmount();

  vi.spyOn(projectClient, "fetchProjectCatalog").mockResolvedValue({ canChooseLocal: true, projects: [folder] });
  const read = vi.spyOn(projectClient, "fetchProjectVersions");
  renderWithProviders(<TasksPage />, { initialEntries: ["/tasks?repository=" + encodeURIComponent(folder.repository)] });
  expect(await screen.findByText("普通文件夹 · 任务记录")).toBeVisible();
  const filter = screen.getByTestId("tasks-repository-filter");
  expect(filter).toHaveTextContent("材料清单");
  expect(filter).toHaveTextContent(folder.repoDir);
  expect(filter).not.toHaveTextContent(folder.repository);
  expect(await screen.findByRole("link", { name: "回到首页" })).toHaveAttribute("href", "/");
  expect(screen.getByText(/没有 Git 版本记录/)).toBeVisible();
  expect(read).not.toHaveBeenCalled();
});
