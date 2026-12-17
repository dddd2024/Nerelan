import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithProviders } from "./test-utils";
import { GoalComposer } from "@/components/goal-composer";
import { prepareDesktopAssistant } from "@/lib/platform-client";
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
  await user.click(screen.getByRole("button", { name: name + " 已登录" }));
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

it("keeps a working selection if Claude Code is logged out", async () => {
  mock((path) => path.endsWith("/codex")
    ? json({ executor_kind: "codex", binding_ref: "working", model_id: "offered" })
    : json({ error: "assistant_managed_login_unavailable" }, 409));
  const user = userEvent.setup();
  renderWithProviders(<GoalComposer busy={false} onSubmit={vi.fn()} assistantStatus={status} />);
  await user.click(screen.getByRole("button", { name: "Codex 已登录" }));
  await screen.findByRole("button", { name: "Codex 已选用" });
  await user.click(screen.getByRole("button", { name: "Claude Code 还没登录" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("登录");
  expect(screen.getByRole("button", { name: "Codex 已选用" })).toHaveAttribute("aria-pressed", "true");
});

it("explains an unestimable Claude account before starting any work", async () => {
  const fetch = mock(() => json({ error: "assistant_estimate_unknown" }, 409));
  const user = userEvent.setup();
  const submit = vi.fn();
  renderWithProviders(<GoalComposer busy={false} onSubmit={submit}
    assistantStatus={{ claude_code: "managed_login_ready" }} />);
  await user.click(screen.getByRole("button", { name: "Claude Code 已登录" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("请选择其他助手");
  expect(screen.getByRole("alert")).toHaveTextContent("具体型号");
  expect(screen.queryByText("已选用")).toBeNull();
  expect(submit).not.toHaveBeenCalled();
  expect(fetch.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
});

it("never accepts the wrong assistant from the host", async () => {
  mock(() => json({ executor_kind: "claude_code", binding_ref: "unrelated", model_id: "sonnet" }));
  await expect(prepareDesktopAssistant("codex")).rejects.toMatchObject({ code: "invalid_response" });
});

it("starts the account page with sign-in guidance and keeps manual settings available", async () => {
  mock(() => json({}));
  const user = userEvent.setup();
  renderWithProviders(<SettingsPage section="resources" />);
  await screen.findByRole("heading", { name: "本机 AI 助手" });
  expect(screen.getByText(/先打开 Claude Code/)).toBeVisible();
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
  await user.click(screen.getByRole("button", { name: "Codex 已登录" }));
  await waitFor(() => expect(next).toBeEnabled());
  await user.click(next);
  expect(submit).toHaveBeenCalledWith(expect.objectContaining({ repository: "local/new", executorKind: "codex" }));
});
