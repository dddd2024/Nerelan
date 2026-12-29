import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, expect, it, vi } from "vitest";
import { AppShell } from "@/components/app-shell";
import { CLIENT_CREDENTIAL_MISSING } from "@/lib/http-errors";
import type { PlatformGoal } from "@/lib/platform-client";
import { shortcutLabel } from "@/lib/shortcuts";
import { HomePage } from "@/routes/home";
import { TasksPage } from "@/routes/tasks";

const repo = "local-owner/editor";
const taskId = "saved-editor-task";
const goalId = "independent-goal";
const query = "桌面验收";
const savedTitle = "桌面验收 保存项目改动";
const freshTitle = "桌面验收 任务列表已更新";
const updatedAt = "2026-12-17T12:00:00Z";
const goal: PlatformGoal = {
  id: goalId, repository: "other-owner/docs", title: "桌面验收 整理独立文档",
  objective: "整理另一个项目的文档", status: "DRAFT", revision: 1,
  spec_markdown: "", plan_markdown: "", tasks: [], acceptance_criteria: [],
  artifact_digest: "", executor_kind: "codex", orchestration_mode: "single",
  binding_ref: "", window_id: "", created_at: updatedAt, updated_at: updatedAt,
  task_links: [],
};

function CurrentRoute() {
  const { pathname, search } = useLocation();
  return <output data-testid="connected-route">{pathname}{search}</output>;
}

afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

it("keeps the saved project task and unrelated Goal distinct during desktop search refresh", async () => {
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
  let status: 200 | 403 | 503 = 200;
  let title = savedTitle;
  const taskStatuses: number[] = [];
  const unexpected: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = input instanceof Request ? input : undefined;
    const url = new URL(request?.url ?? String(input), "http://127.0.0.1:8766");
    const method = init?.method ?? request?.method ?? "GET";
    if (method === "GET") {
      switch (url.pathname) {
        case "/api/tasks":
          taskStatuses.push(status);
          return status === 200 ? Response.json({
            tasks: [{ id: taskId, title, repository: repo, status: "COMPLETED", updated_at: updatedAt }],
            total: 1,
          }) : Response.json({}, { status });
        case "/api/projects":
          return Response.json({ projects: [{ repository: repo, repo_dir: "/fixture/editor", mode: "local" }] });
        case "/api/projects/versions":
          expect(url.searchParams.get("repository")).toBe(repo);
          return Response.json({
            repository: repo, current: {
              task_id: taskId, title: savedTitle, file_count: 1, updated_at: updatedAt,
              commit_sha: "a".repeat(40), base_sha: "b".repeat(40), number: 1, checked: true,
            },
            original: null, older: [], unfinished: [], unavailable: 0,
          });
        case "/api/goals":
          return Response.json({ goals: [goal] });
        case "/api/goals/" + goalId + "/snapshot":
          return Response.json(goal);
        case "/api/goals/" + goalId + "/timeline":
          return Response.json({ goal, plan: [], steps: [] });
        case "/api/platform/status":
          return Response.json({ coordinator: { enabled: true }, autonomy: { autonomy_enabled: false } });
        case "/api/platform/accounts":
          return Response.json({ alerts: { active: [] } });
      }
    }
    unexpected.push(method + " " + url.pathname);
    throw new Error("Unexpected test request");
  }));

  const initialRoute = "/tasks?repository=" + encodeURIComponent(repo);
  const user = userEvent.setup();
  const client = new QueryClient({
    defaultOptions: { queries: {
      retry: false, retryDelay: 0, refetchOnWindowFocus: false, staleTime: Infinity, gcTime: 0,
    } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[initialRoute]}>
        <AppShell>
          <Routes>
            <Route path="/tasks" element={<TasksPage />} />
            <Route path="/" element={<HomePage />} />
          </Routes>
        </AppShell>
        <CurrentRoute />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  const versions = await screen.findByTestId("project-versions");
  expect(within(versions).getByRole("link", { name: "查看改动" })).toHaveAttribute("href", "/tasks/" + taskId);
  const trigger = screen.getByRole("button", { name: "打开搜索" });
  const openPalette = () => user.keyboard(shortcutLabel("K").startsWith("⌘") ? "{Meta>}k{/Meta}" : "{Control>}k{/Control}");
  trigger.focus();
  await openPalette();
  const dialog = within(screen.getByRole("dialog", { name: "命令面板" }));
  const input = dialog.getByRole("combobox");
  expect(input).toHaveFocus();
  await user.type(input, query);
  const task = () => dialog.queryByTestId("conversation-task-" + taskId);
  const goalOption = () => dialog.getByTestId("conversation-goal-" + goalId);
  const summary = dialog.getByRole("status");
  expect(await dialog.findByText(savedTitle)).toBeVisible();
  expect(goalOption()).toBeVisible();

  // This is the existing project page's foreground refresh, not a cache injection.
  const focusWindow = () => fireEvent(window, new Event("focus"));
  status = 503;
  focusWindow();
  expect(await dialog.findByText("任务列表未能刷新，显示上次加载的结果。")).toBeVisible();
  expect(task()).toHaveTextContent(savedTitle);
  expect(summary).toHaveTextContent("显示 2 项结果");
  expect(input).toHaveFocus();

  status = 403;
  const beforeDenial = taskStatuses.length;
  focusWindow();
  expect(await dialog.findByText(CLIENT_CREDENTIAL_MISSING)).toBeVisible();
  expect(taskStatuses.slice(beforeDenial)).toEqual([403]);
  expect(task()).not.toBeInTheDocument();
  expect(goalOption()).toBeVisible();
  expect(within(versions).getByRole("link", { name: "查看改动" })).toHaveAttribute("href", "/tasks/" + taskId);
  expect(summary).toHaveTextContent("显示 1 项结果");

  status = 503;
  focusWindow();
  expect(await dialog.findByText("无法加载任务列表。")).toBeVisible();
  expect(task()).not.toBeInTheDocument();
  expect(dialog.queryByTestId("conversation-panel-task-refresh-error")).not.toBeInTheDocument();
  expect(dialog.queryByTestId("conversation-panel-empty")).not.toBeInTheDocument();
  expect(goalOption()).toBeVisible();
  expect(input).toHaveValue(query);
  expect(input).toHaveFocus();
  expect(screen.getByTestId("connected-route")).toHaveTextContent(initialRoute);

  status = 200;
  title = freshTitle;
  focusWindow();
  expect(await dialog.findByText(freshTitle)).toBeVisible();
  expect(dialog.queryByText(savedTitle)).not.toBeInTheDocument();
  expect(summary).toHaveTextContent("显示 2 项结果");
  expect(input).toHaveFocus();
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog", { name: "命令面板" })).not.toBeInTheDocument();
  expect(trigger).toHaveFocus();

  // The unrelated Goal is still openable from the keyboard with task access denied.
  await openPalette();
  const reopened = within(screen.getByRole("dialog", { name: "命令面板" }));
  await user.type(reopened.getByRole("combobox"), query);
  status = 403;
  focusWindow();
  expect(await reopened.findByText(CLIENT_CREDENTIAL_MISSING)).toBeVisible();
  await user.keyboard("{ArrowDown}{Enter}");
  expect(screen.getByTestId("connected-route")).toHaveTextContent("/?goal=" + goalId);
  expect(await screen.findByRole("heading", { name: goal.title })).toBeVisible();
  expect(screen.queryByRole("dialog", { name: "命令面板" })).not.toBeInTheDocument();
  expect(unexpected).toEqual([]);
});
