import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithProviders } from "./test-utils";
import { GoalThread } from "@/components/goal-thread";
import { StopLocalTask } from "@/components/stop-local-task";
import { GoalComposer } from "@/components/goal-composer";
import { AssistantRecovery, ContinueVersion } from "@/components/desktop-assistants";
import { prepareDesktopAssistant, type PlatformGoal } from "@/lib/platform-client";
import { SettingsPage } from "@/routes/settings";

const status = { codex: "managed_login_ready", claude_code: "managed_login_unavailable" };
const json = (payload: unknown, code = 200) => new Response(JSON.stringify(payload), { status: code });
const mock = (reply: (path: string) => Response) => {
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input));
    if (init?.method === "POST") return reply(url.pathname);
    if (url.pathname === "/api/projects") return json({ projects: [], can_choose_local: true });
    if (url.pathname === "/api/platform/status") return json({ desktop_assistants: status });
    return json([]);
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
};
beforeEach(() => {
  window.sessionStorage.clear();
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
});
afterEach(() => {
  window.sessionStorage.clear();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

it.each(["codex", "claude_code"] as const)("selects %s only on request and keeps the objective", async (executor) => {
  const fetch = mock(() => json({ executor_kind: executor, binding_ref: "native-ref", model_id: "offered" }));
  const submit = vi.fn(async () => {});
  const user = userEvent.setup();
  renderWithProviders(<GoalComposer busy={false} onSubmit={submit}
    assistantStatus={{ ...status, [executor]: "managed_login_ready" }} />);
  const name = executor === "codex" ? "Codex" : "Claude Code";
  await user.type(screen.getByLabelText("描述最终目标"), "在首页添加标题搜索");
  expect(fetch.mock.calls.every(([, init]) => init?.method !== "POST")).toBe(true);
  await user.click(screen.getByRole("button", { name }));
  expect(await screen.findByRole("button", { name: name + " 已选用" })).toHaveAttribute("aria-pressed", "true");
  expect(screen.queryByLabelText("模型绑定")).not.toBeVisible();
  expect(screen.getByTestId("goal-composer-execution-summary")).not.toHaveTextContent("native-ref");
  const calls = fetch.mock.calls.filter(([, init]) => init?.method === "POST");
  expect(calls).toHaveLength(1);
  expect(String(calls[0][0])).toMatch("/api/desktop-assistants/" + executor);
  expect(calls[0][1]?.body).toBe("{}");
  expect(submit).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: /下一步/ }));
  expect(submit).toHaveBeenCalledWith(expect.objectContaining({
    bindingRef: "native-ref", executorKind: executor, objective: "在首页添加标题搜索",
  }));
  expect(submit.mock.calls[0]).not.toContainEqual(expect.objectContaining({ teamMode: true }));
});

it("hides unavailable executors on Home and keeps a quiet configure link", async () => {
  mock(() => json({ executor_kind: "codex", binding_ref: "working", model_id: "offered" }));
  const user = userEvent.setup();
  renderWithProviders(<GoalComposer busy={false} onSubmit={vi.fn()} assistantStatus={status} />);
  expect(screen.queryByRole("button", { name: /Claude Code/ })).toBeNull();
  expect(screen.getByTestId("configure-executors-link")).toHaveAttribute("href", "/settings/resources");
  await user.click(screen.getByRole("button", { name: "Codex" }));
  await screen.findByRole("button", { name: "Codex 已选用" });
});

it("shows a minimal first-run guide when zero executors are usable", () => {
  mock(() => json({}));
  renderWithProviders(<GoalComposer busy={false} onSubmit={vi.fn()}
    assistantStatus={{ codex: "cli_unavailable", claude_code: "managed_login_unavailable" }} />);
  const guide = screen.getByTestId("executor-empty-guide");
  expect(guide).toHaveTextContent("暂无可用执行器");
  expect(screen.getByRole("link", { name: "去配置执行器" })).toHaveAttribute("href", "/settings/resources");
  expect(screen.queryByRole("button", { name: /Codex/ })).toBeNull();
  expect(screen.queryByRole("button", { name: /Claude Code/ })).toBeNull();
});

it("shows a short switch error instead of failing silently when a visible executor fails", async () => {
  const fetch = mock(() => json({ error: "assistant_estimate_unknown" }, 409));
  const user = userEvent.setup();
  const submit = vi.fn();
  renderWithProviders(<GoalComposer busy={false} onSubmit={submit}
    assistantStatus={{ claude_code: "managed_login_ready" }} />);
  await user.click(screen.getByRole("button", { name: "Claude Code" }));
  expect(await screen.findByTestId("executor-switch-error")).toHaveTextContent("暂时无法确认用量");
  expect(screen.queryByText("已选用")).toBeNull();
  expect(submit).not.toHaveBeenCalled();
  expect(fetch.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
});

it("clears assistant error state when switching inline model selector back to default or a real binding", async () => {
  const bothReady = { codex: "managed_login_ready", claude_code: "managed_login_ready" };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input));
    if (init?.method === "POST") return json({ error: "assistant_managed_login_unavailable" }, 409);
    if (url.pathname === "/api/projects") return json({ projects: [], can_choose_local: true });
    if (url.pathname === "/api/platform/status") return json({ desktop_assistants: bothReady });
    return json([]);
  }));
  const user = userEvent.setup();
  renderWithProviders(<GoalComposer busy={false} onSubmit={vi.fn()} assistantStatus={bothReady} />);
  await user.type(screen.getByLabelText("描述最终目标"), "测试内联模型选择器重置错误");
  await user.click(screen.getByRole("button", { name: "Claude Code" }));
  expect(await screen.findByTestId("goal-composer-blocked")).toHaveTextContent("当前通道不可用");
  const modelSelect = screen.getByTestId("goal-composer-model-select");
  await user.selectOptions(modelSelect, "coding-binding");
  expect(screen.queryByTestId("goal-composer-blocked")).toBeNull();
  await user.selectOptions(modelSelect, "");
  expect(screen.queryByTestId("goal-composer-blocked")).toBeNull();
  await waitFor(() => expect(screen.getByRole("button", { name: /下一步/ })).toBeEnabled());
});

it("never accepts the wrong assistant from the host", async () => {
  mock(() => json({ executor_kind: "claude_code", binding_ref: "unrelated", model_id: "sonnet" }));
  await expect(prepareDesktopAssistant("codex")).rejects.toMatchObject({ code: "invalid_response" });
});

it("starts the account page with sign-in guidance and keeps manual settings available", async () => {
  let inFlight = 0;
  let maxInFlight = 0;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input));
    if (init?.method === "POST") {
      inFlight += 1;
      maxInFlight = Math.max(maxInFlight, inFlight);
      try {
        await Promise.resolve();
        return url.pathname.endsWith("/codex")
          ? json({ executor_kind: "codex", binding_ref: "working", model_id: "offered" })
          : json({ error: "assistant_managed_login_unavailable" }, 409);
      } finally {
        inFlight -= 1;
      }
    }
    if (url.pathname === "/api/projects") return json({ projects: [], can_choose_local: true });
    if (url.pathname === "/api/platform/status") return json({ desktop_assistants: status });
    return json([]);
  });
  vi.stubGlobal("fetch", fetch);
  const user = userEvent.setup();
  renderWithProviders(<SettingsPage section="resources" />);
  await screen.findByRole("heading", { name: "本机 AI 助手" });
  const recheckBtn = screen.getByTestId("recheck-executors");
  expect(recheckBtn).toBeVisible();
  expect(screen.getByRole("heading", { name: "OpenCode" })).toBeVisible();
  expect(screen.getByText(/先打开 Claude Code/)).toBeVisible();
  await user.click(recheckBtn);
  await waitFor(() => expect(recheckBtn).toBeEnabled());
  const posts = fetch.mock.calls.filter(([, init]) => init?.method === "POST")
    .map(([url]) => new URL(String(url)).pathname);
  expect(posts).toEqual(["/api/desktop-assistants/codex", "/api/desktop-assistants/claude_code"]);
  expect(maxInFlight).toBe(1);
  const manual = screen.getByText("其他服务和手动设置").closest("details")!;
  expect(manual.open).toBe(false);
  await user.click(screen.getByText("其他服务和手动设置"));
  await waitFor(() => expect(manual.open).toBe(true));
  expect(screen.getByRole("button", { name: "新建连接" })).toBeVisible();
});


it("starts from a blank local project without accepting a browser-supplied path", async () => {
  const project = { repository: "local/new", repo_dir: "D:/apps/project", mode: "local",
    default_branch: "main", validation_profile: "offline_html", validation_label: "网页检查" };
  const fetch = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const path = new URL(String(input)).pathname;
    if (path === "/api/projects/create-app") return json({ project, validation_label: "网页检查" });
    if (path === "/api/projects") return json({ projects: fetch.mock.calls.some(([url]) =>
      String(url).endsWith("/create-app")) ? [project] : [], can_choose_local: true });
    if (path.endsWith("/codex")) return json({ executor_kind: "codex", binding_ref: "native", model_id: "offered" });
    return json([]);
  });
  vi.stubGlobal("fetch", fetch);
  const user = userEvent.setup();
  const submit = vi.fn(async () => {});
  renderWithProviders(<GoalComposer assistantStatus={status} busy={false} onSubmit={submit} />);
  await user.type(screen.getByLabelText("描述最终目标"), "做一个离线的文件清单工具");
  await user.click(await screen.findByRole("button", { name: "从零创建" }));
  await screen.findByText(/制作一个不联网的小工具/);
  const body = fetch.mock.calls.find(([url]) => String(url).endsWith("/create-app"))?.[1]?.body;
  expect(Object.keys(JSON.parse(String(body)))).toEqual(["operation_id"]);
  const next = screen.getByLabelText("下一步，保存需求并查看计划");
  expect(next).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "Codex" }));
  await waitFor(() => expect(next).toBeEnabled());
  await user.click(next);
  expect(submit).toHaveBeenCalledWith(expect.objectContaining({ repository: "local/new", executorKind: "codex" }));
});

it("never submits an automatic team after an explicit assistant choice failed", async () => {
  const fetch = mock((path) => path.endsWith("/claude_code")
    ? json({ error: "assistant_managed_login_unavailable" }, 409)
    : json({ executor_kind: "codex", binding_ref: "ok", model_id: "offered" }));
  const user = userEvent.setup();
  const submit = vi.fn();
  renderWithProviders(<GoalComposer busy={false} onSubmit={submit}
    assistantStatus={{ codex: "managed_login_ready", claude_code: "managed_login_ready" }} />);
  await user.type(screen.getByLabelText("描述最终目标"), "检查长文里有没有漏掉的提示");
  await user.click(screen.getByRole("button", { name: "Claude Code" }));
  expect(await screen.findByTestId("goal-composer-blocked")).toHaveTextContent("当前通道不可用");
  expect(screen.getByRole("button", { name: /下一步/ })).toBeDisabled();
  expect(fetch.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
  await user.click(screen.getByRole("button", { name: "Codex" }));
  await screen.findByRole("button", { name: "Codex 已选用" });
  await user.click(screen.getByRole("button", { name: /下一步/ }));
  expect(submit).toHaveBeenCalledWith(expect.objectContaining({
    objective: "检查长文里有没有漏掉的提示", executorKind: "codex", bindingRef: "ok",
  }));
});

const failed = {
  status: "BLOCKED", id: "goal-old", repository: "local/writing", objective: "在我之前保存的工具上增加查找",
  executor_kind: "claude_code", binding_ref: "rejected",
  assistant_recovery: { issue: "model", task_id: "task-original" },
} as PlatformGoal;

it("keeps the request and project and only opens one new draft after switching", async () => {
  const user = userEvent.setup();
  const fetch = mock((path) => path.endsWith("/codex")
    ? json({ executor_kind: "codex", binding_ref: "ok", model_id: "offered" })
    : json({ ...failed, status: "DRAFT", id: "goal-new" }));
  renderWithProviders(<AssistantRecovery goal={failed} status={status} />);
  expect(screen.getByText(/当前账号用不了所选模型/)).toHaveTextContent("不会自动重试");
  expect(screen.queryByRole("button", { name: /Claude Code/ })).toBeNull();
  expect(fetch).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "换用 Codex" }));
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => String(url).endsWith("/api/goals"))).toBe(true));
  const posts = fetch.mock.calls.filter(([, init]) => init?.method === "POST");
  expect(posts.map(([url]) => new URL(String(url)).pathname)).toEqual(["/api/desktop-assistants/codex", "/api/goals"]);
  expect(JSON.parse(String(posts[1][1]?.body))).toMatchObject({
    objective: failed.objective, repository: failed.repository, executor_kind: "codex",
    binding_ref: "ok", orchestration_mode: "single", idempotency_key: "ui-goal-switch-task-original-codex",
  });
});

it("rechecks the replacement and never sends a draft on a stale login", async () => {
  const user = userEvent.setup();
  const fetch = mock(() => json({ error: "assistant_managed_login_unavailable" }, 409));
  renderWithProviders(<AssistantRecovery goal={failed} status={status} />);
  await user.click(screen.getByRole("button", { name: "换用 Codex" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("还没登录");
  expect(fetch.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
});

it("shows one action in the stopped step without a raw selection id or English template title", async () => {
  const goal = {
    ...failed, tasks: [{ id: "T001", title: "Analyze, implement, and verify the goal", dependencies: [] }],
    task_links: [{ task_id: "task-original", plan_task_id: "T001", executor_kind: "claude_code" as const,
      binding_ref: "technical-binding-id", status: "FAILED", title: "[这份报告] T001 Analyze, implement, and verify the goal",
      failure: { classification: "MODEL_UNAVAILABLE:model_not_supported", detail: "provider detail", message: "" } }],
  };
  renderWithProviders(<GoalThread goal={goal}><AssistantRecovery goal={goal} status={status} /></GoalThread>);
  expect(await screen.findByTestId("thread-stop")).toHaveTextContent("不会自动重试");
  expect(screen.getByTestId("thread-attempt-header")).toHaveTextContent("完成修改并检查结果");
  expect(screen.getByTestId("thread-attempt-header")).not.toHaveTextContent("technical-binding-id");
  expect(screen.queryByText(/Analyze, implement/)).toBeNull();
  expect(screen.getAllByRole("button", { name: "换用 Codex" })).toHaveLength(1);
});

it("does not submit the same rejected model when the other assistant is signed out", async () => {
  const user = userEvent.setup();
  const fetch = mock(() => json({ executor_kind: "codex", binding_ref: "rejected", model_id: "offered" }));
  renderWithProviders(<AssistantRecovery goal={{ ...failed, executor_kind: "codex" }} status={status} />);
  await user.click(screen.getByRole("button", { name: "重新检查 Codex" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("刚才被拒绝的模型");
  expect(fetch.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
});

it("continues the frozen draft through the host without supplying a path or Git ref", async () => {
  const user = userEvent.setup();
  const fetch = mock((path) => path.endsWith("/codex")
    ? json({ executor_kind: "codex", binding_ref: "ok", model_id: "offered" })
    : json({ ...failed, status: "DRAFT", id: "goal-new" }));
  renderWithProviders(<AssistantRecovery goal={{ ...failed, assistant_recovery: {
    issue: "unfinished", task_id: "task-retained", source_task_id: "task-retained", file_count: 2,
  } }} status={status} />);
  expect(screen.getByText(/已保留 2 个文件的改动/)).toBeVisible();
  await user.click(screen.getByRole("button", { name: "换用 Codex" }));
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => String(url).endsWith("/api/goals"))).toBe(true));
  const body = JSON.parse(String(fetch.mock.calls.find(([url]) => String(url).endsWith("/api/goals"))?.[1]?.body));
  expect(body.continue_from).toBe("task-retained");
  expect(body.repository).toBe(failed.repository);
  expect(body).not.toHaveProperty("base_sha");
  expect(body).not.toHaveProperty("workspace");
});

it("offers the other assistant for an automatically assigned desktop draft", async () => {
  const user = userEvent.setup();
  const fetch = mock(() => json({ executor_kind: "codex", binding_ref: "denied", model_id: "offered" }));
  const auto = { ...failed, executor_kind: "opencode" as const, binding_ref: "", orchestration_mode: "agent_team" as const,
    assistant_recovery: { issue: "model" as const, task_id: "task-auto", failed_executor: "codex" as const,
      failed_binding: "denied", source_task_id: "task-auto", file_count: 1 } };
  renderWithProviders(<AssistantRecovery goal={auto} status={status} />);
  expect(screen.getByRole("button", { name: /换用 Claude Code/ })).toBeVisible();
  await user.click(screen.getByRole("button", { name: "重新检查 Codex" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("刚才被拒绝的模型");
  expect(fetch.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
});

it("asks the host for a one-time follow-up from the saved task without activating it", async () => {
  const user = userEvent.setup();
  const fetch = mock((path) => path.endsWith("/codex")
    ? json({ executor_kind: "codex", binding_ref: "ok", model_id: "offered" })
    : json({ ...failed, status: "DRAFT", id: "goal-new" }));
  renderWithProviders(<ContinueVersion taskId="saved-origin" repository="local/report" />);
  await user.type(screen.getByRole("textbox", { name: /接下来想怎么改/ }), "保留原来的查找并显示重点");
  await user.click(await screen.findByRole("button", { name: "Codex" }));
  await screen.findByRole("button", { name: "Codex 已选用" });
  await user.click(screen.getByRole("button", { name: "下一步，确认修改" }));
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => String(url).endsWith("/api/goals"))).toBe(true));
  const calls = fetch.mock.calls.filter(([, init]) => init?.method === "POST");
  expect(calls.map(([url]) => new URL(String(url)).pathname)).toEqual(["/api/desktop-assistants/codex", "/api/goals"]);
  expect(JSON.parse(String(calls[1][1]?.body))).toMatchObject({ continue_from: "saved-origin",
    repository: "local/report", objective: "保留原来的查找并显示重点", executor_kind: "codex", orchestration_mode: "single" });
});

it("stops just this task only after inline confirmation, without repeating the request", async () => {
  const user = userEvent.setup();
  const fetch = mock(() => json({ task_id: "local-active", status: "stopping" }, 202));
  renderWithProviders(<StopLocalTask taskId="local-active" state="available" />);
  await user.click(screen.getByRole("button", { name: "停止并保留改动" }));
  await user.click(screen.getByRole("button", { name: "继续运行" }));
  expect(fetch).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "停止并保留改动" }));
  await user.click(screen.getByRole("button", { name: "确认停止" }));
  expect(await screen.findByRole("status")).toHaveTextContent("正在停止");
  expect(screen.queryByRole("button", { name: "确认停止" })).toBeNull();
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(String(fetch.mock.calls[0][0])).toMatch("/api/tasks/local-active/stop-local");
  expect(fetch.mock.calls[0][1]?.body).toBe("{}");
});

it.each(["stopped", "interrupted"] as const)("keeps the exact draft after %s, with no automatic work", async (issue) => {
  const user = userEvent.setup();
  const fetch = mock((path) => path.endsWith("/codex")
    ? json({ executor_kind: "codex", binding_ref: "ok", model_id: "offered" })
    : json({ ...failed, status: "DRAFT", id: "goal-new" }));
  const tid = "task-" + issue;
  renderWithProviders(<AssistantRecovery goal={{ ...failed, executor_kind: "codex", assistant_recovery: {
    issue, task_id: tid, source_task_id: tid, file_count: 1,
  } }} status={status} />);
  expect(screen.getByText(/已保留 1 个文件的改动/)).toBeVisible();
  expect(fetch).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "继续用 Codex" }));
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => String(url).endsWith("/api/goals"))).toBe(true));
  const calls = fetch.mock.calls.filter(([, init]) => init?.method === "POST");
  expect(calls).toHaveLength(2);
  expect(JSON.parse(String(calls[1][1]?.body))).toMatchObject({ continue_from: tid, objective: failed.objective });
});
