import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Route, Routes, useLocation } from "react-router";
import { afterEach, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ApprovalsPage } from "@/routes/approvals";
import { getDefaultModelControlClient } from "@/lib/model-control-client";
import { HomePage } from "@/routes/home";
import { CLIENT_CREDENTIAL_MISSING } from "@/lib/http-errors";
import { renderWithProviders } from "./test-utils";

const receiptMessage = "未收到创建确认，目标可能已经保存。输入已保留；如果未更改原提交内容，可再次点击提交按钮重试。";

function ReviewLocation() {
  return <output>{useLocation().search}</output>;
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  window.localStorage.clear();
  window.sessionStorage.clear();
});

it("retries the same automatic draft from Home and navigates to review without starting work", async () => {
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
  const writes: { path: string; body: Record<string, unknown> }[] = [];
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    const path = new URL(url).pathname;
    if (!init?.method || init.method === "GET") {
      return Response.json(path === "/api/goals" ? { goals: [] } : {}, { status: path === "/api/goals" ? 200 : 503 });
    }
    const body = JSON.parse(String(init.body));
    writes.push({ path, body });
    if (writes.length === 1) throw new TypeError("Failed to fetch");
    return Response.json({ ...body, id: "draft-1", revision: 1, status: "DRAFT", task_links: [] }, { status: 201 });
  });
  const user = userEvent.setup();
  renderWithProviders(
    <Routes>
      <Route path="/" element={<HomePage />} />
      <Route path="/approvals" element={<ReviewLocation />} />
    </Routes>,
  );
  const objective = screen.getByLabelText("描述最终目标");
  await user.type(objective, "检查自动路由草稿恢复");
  const submit = screen.getByLabelText("创建并审阅目标");
  await user.click(submit);
  await waitFor(() => expect(writes).toHaveLength(1));
  await screen.findByText(receiptMessage);
  expect(screen.queryByText("Failed to fetch")).not.toBeInTheDocument();
  expect(objective).toHaveValue("检查自动路由草稿恢复");
  await waitFor(() => expect(submit).toBeEnabled());
  expect(writes).toHaveLength(1);
  await user.click(submit);
  await screen.findByText("?goal=draft-1");
  expect(writes).toHaveLength(2);
  expect(writes[0]).toEqual(writes[1]);
  expect(writes[0]).toMatchObject({
    path: "/api/goals",
    body: { orchestration_mode: "agent_team", binding_ref: "", idempotency_key: expect.stringMatching(/^ui-goal-/) },
  });
});


it.each([
  [401, "client_unauthorized", CLIENT_CREDENTIAL_MISSING],
  [409, "goal_idempotency_conflict", "平台请求未完成（goal_idempotency_conflict）"],
  [503, "github_adapter_unavailable", "主机的 GitHub 连接还没准备好，请稍后重试。"],
] as const)("preserves the structured HTTP %i submission reason", async (status, code, message) => {
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
  const writes: string[] = [];
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    const path = new URL(url).pathname;
    if (!init?.method || init.method === "GET") {
      return Response.json(path === "/api/goals" ? { goals: [] } : {}, { status: path === "/api/goals" ? 200 : 503 });
    }
    writes.push(path);
    return Response.json({ error: code }, { status });
  });
  const user = userEvent.setup();
  renderWithProviders(<HomePage />);
  const objective = screen.getByLabelText("描述最终目标");
  await user.type(objective, "保留已输入的需求");
  const submit = screen.getByLabelText("创建并审阅目标");
  await user.click(submit);
  expect(await screen.findByText(message)).toBeInTheDocument();
  expect(screen.queryByText(receiptMessage)).not.toBeInTheDocument();
  expect(objective).toHaveValue("保留已输入的需求");
  await waitFor(() => expect(submit).toBeEnabled());
  expect(writes).toEqual(["/api/goals"]);
});

it("keeps a journal validation failure distinct from a lost receipt and does not send a draft", async () => {
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
  const writes: string[] = [];
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    const path = new URL(url).pathname;
    if (init?.method === "POST") writes.push(path);
    return Response.json(path === "/api/goals" ? { goals: [] } : {}, { status: path === "/api/goals" ? 200 : 503 });
  });
  const user = userEvent.setup();
  renderWithProviders(<HomePage />);
  await user.type(screen.getByLabelText("描述最终目标"), "检查草稿恢复信息");
  const stored = JSON.parse(window.sessionStorage.getItem("nerelan.goal-composer.draft.v1")!);
  window.localStorage.setItem(`nerelan.goal-start.operation.v1:${stored.operationId}`, "invalid journal");
  await user.click(screen.getByLabelText("创建并审阅目标"));
  expect(await screen.findByText("目标启动恢复信息无效；已停止自动恢复以避免创建重复目标。")).toBeInTheDocument();
  expect(screen.queryByText(receiptMessage)).not.toBeInTheDocument();
  expect(writes).toEqual([]);
});

it("a user edit after a lost receipt starts a new operation rather than reusing the original draft identity", async () => {
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
  const writes: Record<string, unknown>[] = [];
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    const path = new URL(url).pathname;
    if (!init?.method || init.method === "GET") {
      return Response.json(path === "/api/goals" ? { goals: [] } : {}, { status: path === "/api/goals" ? 200 : 503 });
    }
    expect(path).toBe("/api/goals");
    const body = JSON.parse(String(init.body));
    writes.push(body);
    if (writes.length === 1) throw new TypeError("Failed to fetch");
    return Response.json({ ...body, id: "draft-edited", revision: 1, status: "DRAFT", task_links: [] }, { status: 201 });
  });
  const user = userEvent.setup();
  renderWithProviders(
    <Routes>
      <Route path="/" element={<HomePage />} />
      <Route path="/approvals" element={<ReviewLocation />} />
    </Routes>,
  );
  const objective = screen.getByLabelText("描述最终目标");
  await user.type(objective, "原提交内容");
  const submit = screen.getByLabelText("创建并审阅目标");
  await user.click(submit);
  await screen.findByText(receiptMessage);
  await waitFor(() => expect(submit).toBeEnabled());
  await user.type(objective, "（有修改）");
  expect(writes).toHaveLength(1);
  await user.click(submit);
  await screen.findByText("?goal=draft-edited");
  expect(writes).toHaveLength(2);
  expect(writes[0].objective).toBe("原提交内容");
  expect(writes[1].objective).toBe("原提交内容（有修改）");
  expect(writes[0].idempotency_key).toMatch(/^ui-goal-/);
  expect(writes[1].idempotency_key).toMatch(/^ui-goal-/);
  expect(writes[0].idempotency_key).not.toBe(writes[1].idempotency_key);
});

it("saves an offline desktop request and reopens it from home without starting execution", async () => {
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
  const app = { repository: "local/nerelan-app-one", repo_dir: "D:/apps/one", mode: "local",
    default_branch: "main", validation_profile: "offline_html", app_title: "离线清单" };
  const writes: { path: string; body: Record<string, unknown> }[] = [];
  const goals: Record<string, unknown>[] = [];
  const bindings = vi.spyOn(getDefaultModelControlClient(), "listBindings").mockImplementation(async () => goals.length
    ? [{ bindingId: "codex-auto-first", name: "Codex", modelId: "local", executorId: "codex", connectionId: "c", enabled: true }]
    : []);
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    const path = new URL(url).pathname;
    if (init?.method === "POST") {
      const body = JSON.parse(String(init.body));
      writes.push({ path, body });
      if (path === "/api/projects/create-app") return Response.json({ project: app, validation_label: "离线网页" });
      if (path !== "/api/goals") throw new Error("unexpected write");
      const goal = { ...body, title: body.objective, id: "saved-one", revision: 1, status: "DRAFT", task_links: [],
        binding_ref: "codex-auto-first", tasks: [], acceptance_criteria: [] };
      goals.push(goal);
      return Response.json(goal, { status: 201 });
    }
    if (path === "/api/platform/status") return Response.json({
      desktop_assistants: { codex: "managed_login_ready" }, autonomy: {}, coordinator: { enabled: true },
    });
    if (path === "/api/projects") return Response.json({ projects: writes.length ? [app] : [], can_choose_local: true });
    if (path === "/api/goals") return Response.json({ goals });
    if (path === "/api/goals/saved-one") return Response.json(goals[0]);
    return Response.json([]);
  });
  const open = () => renderWithProviders(
    // Keep the catalog cached across navigation as in the installed client.
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: {
      retry: false, refetchOnWindowFocus: false, staleTime: Infinity,
    } } })}>
      <Routes>
        <Route path="/" element={<HomePage />} />
        <Route path="/approvals" element={<><ReviewLocation /><ApprovalsPage /></>} />
      </Routes>
    </QueryClientProvider>,
  );
  const user = userEvent.setup();
  const first = open();
  await user.click(await screen.findByRole("button", { name: "新建离线工具" }));
  const save = await screen.findByRole("button", { name: "存草稿" });
  expect(save).toBeDisabled();
  await user.type(screen.getByLabelText("描述最终目标"), "对比两份本机清单");
  expect(bindings).toHaveBeenCalledOnce();
  await user.click(save);
  await screen.findByText("?goal=saved-one");
  await waitFor(() => expect(screen.getByTestId("approval-plan-button")).toBeEnabled());
  expect(bindings).toHaveBeenCalledTimes(2);
  expect(writes.map(write => write.path)).toEqual(["/api/projects/create-app", "/api/goals"]);
  expect(writes[1].body).toMatchObject({
    objective: "对比两份本机清单", executor_kind: "codex", binding_ref: "", orchestration_mode: "single", repository: app.repository,
  });
  first.unmount();
  window.sessionStorage.clear();
  open();
  const recent = await screen.findByTestId("recent-goal-saved-one");
  expect(screen.queryByRole("button", { name: /打开已保存版/ })).not.toBeInTheDocument();
  await user.click(recent);
  await screen.findByText("?goal=saved-one");
  expect(writes).toHaveLength(2);
});
