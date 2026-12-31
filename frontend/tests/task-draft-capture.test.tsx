import { afterEach, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Route, Routes } from "react-router";
import { TaskDetailPage } from "@/routes/task-detail";
import { fetchTask } from "@/lib/task-client";
import { renderWithProviders } from "./test-utils";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

const file = { path: "first.txt", status: "added", additions: 1, deletions: 0 };
const second = { ...file, path: "second.txt" };
function detail(status: string, rows = [file]) {
  return {
    id: "t", status, changed_files: rows, updated_at: "2026-01-01T00:00:00Z",
    change_capture: { state: rows.length ? "captured_partial" : "captured_empty", source: "local_draft", count: rows.length },
    frontend_task: {
      id: "t", title: "Review files", changes: rows, nextAction: "",
      state: status === "RUNNING" ? "RUNNING" : status === "READY_FOR_REVIEW" ? "READY_FOR_HUMAN" : "FAILED_TERMINAL",
    },
  };
}

function serve(data: object, previewPath = second.path) {
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
  const calls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input), "http://offline.invalid").pathname;
    calls.push((init?.method ?? "GET") + " " + path);
    if (path === "/api/tasks/t") return Response.json(data);
    if (path.startsWith("/api/tasks/t/changes/")) return Response.json({
      task_id: "t", path: path.endsWith("/1") ? previewPath : file.path,
      source: "draft", diff: "@@ -0,0 +1 @@\n+snapshot", reason: "",
    });
    return Response.json({});
  }));
  return calls;
}

async function open(data: object, previewPath = second.path) {
  const calls = serve(data, previewPath);
  renderWithProviders(<Routes><Route path="/tasks/:taskId" element={<TaskDetailPage />} /></Routes>,
    { initialEntries: ["/tasks/t"] });
  // The combined desktop work thread opens on Results, not Changes.
  await userEvent.click(await screen.findByTestId("right-tab-changes"));
  return calls;
}

it("distinguishes a bound empty snapshot from unobserved files", async () => {
  await open(detail("FAILED", []));
  expect(await screen.findByTestId("changes-empty")).toHaveTextContent("中断时快照未记录文件差异");
  expect(document.body).not.toHaveTextContent("暂无文件变更");
});

it.each(["missing", "bad count", "bad source", "bad state", "missing alias", "null alias", "missing nested id"])("does not confirm empty for %s", async kind => {
  const data = detail("FAILED", []);
  if (kind === "missing") Reflect.deleteProperty(data, "change_capture");
  if (kind === "bad count") data.change_capture.count = 1;
  if (kind === "bad source") data.change_capture.source = "workspace";
  if (kind === "bad state") data.change_capture.state = "captured_partial";
  if (kind === "missing alias") Reflect.deleteProperty(data, "changed_files");
  if (kind === "missing nested id") Reflect.deleteProperty(data.frontend_task, "id");
  if (kind === "null alias") Object.assign(data.frontend_task, { changes: null });
  await open(data);
  expect(await screen.findByTestId("changes-empty")).toHaveTextContent("无法确认");
});

it.each(["other", "missing", "nested mismatch"])("rejects %s identity before showing a foreign task", async kind => {
  const data = detail("FAILED", []);
  if (kind === "other") data.id = data.frontend_task.id = "other";
  if (kind === "missing") Reflect.deleteProperty(data, "id");
  if (kind === "nested mismatch") data.frontend_task.id = "other";
  serve(data);
  await expect(fetchTask("t")).rejects.toThrow(/标识/);
});

it.each([
  [second, file], [{ ...file, status: "deleted" }, second], [{ ...file, additions: 2 }, second],
  [{ ...file, deletions: 2 }, second], [], [file, file],
])("preserves historical rows on alias conflict %#", async (...rows) => {
  const data = detail("FAILED", [file, second]);
  data.frontend_task.changes = rows;
  await open({ ...data, has_local_draft: true, goal_id: "g" });
  expect(await screen.findByTestId("changes-panel")).toHaveTextContent("历史记录");
  expect(screen.getByText("second.txt")).toBeVisible();
  expect(document.body).toHaveTextContent("当前文件清单尚待核实");
  // The recovery link belongs to the Results/Activity pane.
  await userEvent.click(screen.getByTestId("desktop-pane-activity"));
  expect(screen.getAllByRole("link", { name: "查看可用助手" })[0]).toHaveAttribute("href", "/?goal=g");
});

it("loads only the selected original index in a blocked snapshot", async () => {
  const data = detail("BLOCKED", [file, second]);
  data.changed_files = [{ ...file, status: "new" }, second];
  const calls = await open(data);
  expect(await screen.findByTestId("changes-panel")).toHaveTextContent("尚未验收");
  expect(calls.some(x => x.includes("changes/"))).toBe(false);
  await userEvent.click(screen.getByTestId("changes-file-second.txt"));
  expect(await screen.findByText(/snapshot/)).toBeVisible();
  expect(calls.filter(x => x.includes("changes/"))).toEqual(["GET /api/tasks/t/changes/1"]);
});

it.each([["INTERRUPTED", "已中断"], ["CANCELLED", "已取消"]])("unmounts an expanded preview when polling returns %s", async (status, label) => {
  const data = detail("RUNNING");
  const calls = await open(data);
  await userEvent.click(await screen.findByTestId("changes-file-first.txt"));
  expect(await screen.findByText(/snapshot/)).toBeVisible();
  Object.assign(data, detail(status), { updated_at: "2026-01-01T00:00:03Z" });
  if (status === "INTERRUPTED") Object.assign(data.frontend_task, { state: "WAITING_FOR_OWNER", nextAction: "Waiting for executor dispatch" });
  expect(await screen.findByLabelText(label, {}, { timeout: 4500 })).toHaveClass("bg-ra-status-stopped");
  expect(screen.getByTestId("changes-file-first.txt")).toBeDisabled();
  expect(document.body).not.toHaveTextContent(/snapshot|排队中|终态失败|停下了：无|换模型新开/);
  expect(calls.filter(x => x.includes("changes/"))).toEqual(["GET /api/tasks/t/changes/0"]);
  expect(calls.every(x => x.startsWith("GET "))).toBe(true);
}, 7000);

it("uses the host queue status in the detail label and tooltip", async () => {
  const data = detail("QUEUED", []);
  Object.assign(data.frontend_task, { state: "WAITING_FOR_OWNER", nextAction: "Waiting for executor dispatch" });
  await open(data);
  const header = screen.getByTestId("task-detail-header");
  expect(header).toHaveTextContent("排队中");
  expect(header).not.toHaveTextContent("等待 Owner");
  expect(screen.getByTestId("task-level-one-meta")).toHaveTextContent("排队中，正在等待安排任务");
  expect(within(header).getByLabelText("排队中").getAttribute("title")).toContain("QUEUED");
});

it("keeps the normal completed list without a native capture receipt", async () => {
  await open(detail("READY_FOR_REVIEW"));
  const panel = await screen.findByTestId("changes-panel");
  expect(panel).not.toHaveTextContent(/尚未验收|历史记录/);
  expect(screen.getByTestId("changes-file-first.txt")).toBeEnabled();
});

const quoted = { ...second, path: String.raw`"\346\270\205\345\215\225.txt"` };
const decoded = { ...second, path: "清单.txt" };

it("keeps a legacy Git-quoted row unverified and previews its decoded path at the original index", async () => {
  const data = detail("FAILED", [file, quoted]);
  data.frontend_task.changes = [file, decoded];
  Object.assign(data, { change_capture: { state: "unknown", source: null, count: null } });
  const calls = await open(data, decoded.path);
  const panel = await screen.findByTestId("changes-panel");
  expect(panel).toHaveTextContent("历史记录");
  expect(panel).not.toHaveTextContent(quoted.path);
  await userEvent.click(screen.getByTestId("changes-file-清单.txt"));
  expect(await screen.findByText(/snapshot/)).toBeVisible();
  expect(calls.filter(x => x.includes("changes/"))).toEqual(["GET /api/tasks/t/changes/1"]);
});

it("does not trust an unrelated display alias or expose another path's preview", async () => {
  const data = detail("BLOCKED", [file, quoted]);
  data.frontend_task.changes = [file, { ...second, path: "另一份.txt" }];
  Object.assign(data.frontend_task.changes[1], { diff: "@@ -0,0 +1 @@\n+snapshot" });
  const calls = await open(data, decoded.path);
  expect(await screen.findByTestId("changes-panel")).toHaveTextContent("历史记录");
  expect(screen.queryByText("另一份.txt")).toBeNull();
  await userEvent.click(screen.getByTestId("changes-file-" + quoted.path));
  expect(await within(screen.getByTestId("changes-panel")).findByRole("alert")).toHaveTextContent("未能读取");
  expect(document.body).not.toHaveTextContent("snapshot");
  expect(calls.filter(x => x.includes("changes/"))).toEqual(["GET /api/tasks/t/changes/1"]);
});

it("uses the stored index for the second file even when the nested list is reversed", async () => {
  const data = detail("FAILED", [file, second]);
  data.frontend_task.changes = [second, file];
  const calls = await open(data);
  const panel = await screen.findByTestId("changes-panel");
  expect(panel).toHaveTextContent("历史记录");
  await userEvent.click(screen.getByTestId("changes-file-second.txt"));
  expect(calls.filter(x => x.includes("changes/"))).toEqual(["GET /api/tasks/t/changes/1"]);
  expect(await within(panel).findByText(/snapshot/)).toBeVisible();
});

it("does not substitute a decoded alias from another index", async () => {
  const data = detail("FAILED", [file, quoted]);
  data.frontend_task.changes = [decoded, file];
  await open(data);
  const panel = await screen.findByTestId("changes-panel");
  expect(panel).toHaveTextContent("历史记录");
  expect(within(panel).queryByText(decoded.path)).toBeNull();
  expect(within(panel).getByText(quoted.path)).toBeVisible();
});

it.each(["CANCELLED", "INTERRUPTED", "FAILED"])("keeps evidence without suggesting plan approval on %s", async status => {
  const data = detail(status);
  Object.assign(data.frontend_task, {
    functionalValidation: { status: "UNVERIFIED", verified: false },
    ...(status === "INTERRUPTED" ? { state: "WAITING_FOR_OWNER", nextAction: "Waiting for executor dispatch" } : {}),
  });
  serve({ ...data, goal_id: "g" });
  renderWithProviders(<Routes><Route path="/tasks/:taskId" element={<TaskDetailPage />} /></Routes>,
    { initialEntries: ["/tasks/t"] });
  expect(await screen.findByTestId("functional-validation-details")).toBeInTheDocument();
  expect(screen.queryByTestId("functional-next-action")).not.toBeInTheDocument();
  expect(screen.getByRole("link", { name: "返回原需求" })).toHaveAttribute("href", "/?goal=g");
});

it("keeps cancelled queue history reachable without asking for an unstarted test", async () => {
  const data = detail("CANCELLED", []);
  const { change_capture, ...cancelled } = data;
  Object.assign(cancelled.frontend_task, { state: "CANCELLED", testStatus: "PENDING",
    functionalValidation: { status: "UNVERIFIED" }, permissionProfile: "ASK_FOR_APPROVAL" });
  await open(cancelled);
  await userEvent.click(screen.getByTestId("desktop-pane-activity"));
  expect(screen.getByRole("link", { name: "运行记录" })).toHaveAttribute("href", "/runs?task=t");
  expect(screen.getByTestId("task-detail-header")).toHaveTextContent("已取消");
  expect(screen.queryByTestId("task-settlement-card")).toBeNull();
  const diagnostics = screen.getByTestId("task-diagnostics");
  expect(diagnostics).not.toHaveAttribute("open");
  expect(diagnostics).toHaveTextContent("操作前询问");
  expect(diagnostics).toHaveTextContent("尚未完成测试");
  expect(screen.getByRole("button", { name: "编辑权限" })).toBeEnabled();
});

it("preserves the result and blocker when cancellation left evidence", async () => {
  const data = detail("CANCELLED");
  Object.assign(data.frontend_task, { state: "CANCELLED", blocker: "Workspace unavailable", testStatus: "FAIL" });
  await open(data);
  expect(screen.getByTestId("changes-file-first.txt")).toBeDisabled();
  await userEvent.click(screen.getByTestId("desktop-pane-activity"));
  expect(screen.getByTestId("task-settlement-card")).toBeVisible();
  expect(screen.getByTestId("task-level-one-meta")).toHaveTextContent("Workspace unavailable");
});
