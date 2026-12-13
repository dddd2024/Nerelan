import { fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithProviders } from "./test-utils";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { GoalComposer } from "@/components/goal-composer";
import type { StartGoalInput } from "@/lib/goal-start-operation";
import * as platformClient from "@/lib/platform-client";

vi.mock("@/hooks/use-model-access", () => {
  const data = [{ bindingId: "available-opencode", name: "Available model", executorId: "opencode", enabled: true }];
  return { useBindings: () => ({ data, isLoading: false }) };
});

function deferred() {
  let resolve!: () => void;
  const promise = new Promise<void>((resolvePromise) => {
    resolve = resolvePromise;
  });
  return { promise, resolve };
}

describe("GoalComposer compact progressive disclosure", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
  });

  afterEach(() => {
    window.sessionStorage.clear();
    vi.restoreAllMocks();
    vi.unstubAllEnvs();
  });

  it("explains the HTTP fixture limit even with advanced options closed, without changing the draft", async () => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
    const onSubmit = vi.fn(async (_input: StartGoalInput) => {});
    const user = userEvent.setup();
    renderWithProviders(<GoalComposer compact busy={false} onSubmit={onSubmit} />);
    await user.type(screen.getByLabelText("描述最终目标"), "检查示例文件和计划内容");
    const advanced = screen.getByRole("button", { name: "高级" });
    await user.click(advanced);
    await user.selectOptions(screen.getByLabelText("执行模式"), "deterministic_fixture");
    expect(screen.queryByText(/审阅并批准后再启动/)).not.toBeInTheDocument();
    await user.click(advanced);
    expect(screen.getByText(/无模型演练.*不能启动/)).toBeVisible();
    await user.click(screen.getByLabelText("创建并审阅目标"));
    expect(onSubmit.mock.calls[0][0]).toMatchObject({ executorKind: "deterministic_fixture", bindingRef: "" });
  });

  it("submits the draft without consulting the retired delegated policy", async () => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
    const policy = vi.spyOn(platformClient, "fetchApprovedPolicyIfConfigured").mockResolvedValue(null);
    const onSubmit = vi.fn(async () => {});
    const user = userEvent.setup();
    renderWithProviders(<GoalComposer busy={false} onSubmit={onSubmit} />);
    await user.type(screen.getByLabelText("描述最终目标"), "核对失败重试后的任务状态");
    await user.click(screen.getByLabelText("创建并审阅目标"));
    expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({ objective: "核对失败重试后的任务状态", teamMode: true }));
    expect(policy).not.toHaveBeenCalled();
  });

  it("sends on Enter, keeps Shift+Enter a newline and leaves IME composition alone", async () => {
    const onSubmit = vi.fn(async () => {});
    const user = userEvent.setup();
    renderWithProviders(<GoalComposer busy={false} compact onSubmit={onSubmit} />);

    const objective = screen.getByLabelText("描述最终目标");
    expect(objective).toHaveAttribute("rows", "1");
    await user.type(objective, "修复账户切换后的重试预算{Shift>}{Enter}{/Shift}第二行");
    expect(onSubmit).not.toHaveBeenCalled();
    expect(objective).toHaveValue("修复账户切换后的重试预算\n第二行");

    fireEvent.keyDown(objective, { key: "Enter", isComposing: true });
    expect(onSubmit).not.toHaveBeenCalled();

    await user.type(objective, "{Enter}");
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
  });

  it("keeps the repository visible and advanced controls hidden until opened, even after typing", async () => {
    const user = userEvent.setup();
    renderWithProviders(<GoalComposer busy={false} onSubmit={async () => {}} />);

    const objective = screen.getByLabelText("描述最终目标");
    expect(objective).toHaveAttribute("rows", "2");
    const summary = screen.getByTestId("goal-composer-execution-summary");
    expect(summary).toBeVisible();
    expect(summary).toHaveTextContent("自动选择执行方式和模型");
    expect(summary.textContent).toMatch(/\S+\/\S+ · /);
    expect(screen.getByLabelText("仓库")).not.toBeVisible();
    expect(screen.getByLabelText("执行模式")).not.toBeVisible();
    expect(screen.queryByRole("combobox", { name: "执行模式" })).not.toBeInTheDocument();
    await user.type(objective, "完成自动路由目标测试");
    expect(screen.getByLabelText("执行模式")).not.toBeVisible();

    const options = screen.getByRole("button", { name: "高级" });
    expect(options).toHaveAttribute("aria-expanded", "false");
    await user.click(options);

    expect(options).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("goal-composer-options")).toBeInTheDocument();
    expect(screen.getByLabelText("仓库")).toBeVisible();
    expect(screen.getByLabelText("执行模式")).toBeVisible();
    expect(screen.getByLabelText("执行模式")).toHaveValue("agent_team");
    await user.selectOptions(screen.getByLabelText("执行模式"), "opencode");
    expect(screen.getByLabelText("模型绑定")).toBeVisible();
    await user.click(options);
    expect(screen.getByLabelText("执行模式")).not.toBeVisible();
    expect(screen.getByLabelText("模型绑定")).not.toBeVisible();
    expect(screen.getByText("先保存草稿，审阅并批准后再启动。")).toBeInTheDocument();
  });

  it("submits a new draft as an unpinned automatically routed team", async () => {
    const onSubmit = vi.fn(async () => {});
    const user = userEvent.setup();
    renderWithProviders(<GoalComposer busy={false} onSubmit={onSubmit} />);

    await user.type(screen.getByLabelText("描述最终目标"), "使用系统自动选择执行方式和模型");
    await user.click(screen.getByLabelText("创建并审阅目标"));

    expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({
      executorKind: "opencode", teamMode: true, bindingRef: "",
    }));
    await waitFor(() => expect(screen.getByLabelText("描述最终目标")).toHaveValue(""));
    expect(screen.getByLabelText("执行模式")).toHaveValue("agent_team");
    expect(screen.getByRole("button", { name: "高级" })).toHaveAttribute("aria-expanded", "false");
  });

  it("shows and submits an advanced mode and binding even after collapsing", async () => {
    const onSubmit = vi.fn(async (_input: StartGoalInput) => {});
    const user = userEvent.setup();
    renderWithProviders(<GoalComposer busy={false} onSubmit={onSubmit} />);

    await user.type(screen.getByLabelText("描述最终目标"), "使用指定绑定完成这个目标");
    await user.click(screen.getByRole("button", { name: "高级" }));
    await user.selectOptions(screen.getByLabelText("执行模式"), "codex");
    await user.clear(screen.getByLabelText("模型绑定"));
    await user.type(screen.getByLabelText("模型绑定"), "my-codex-binding");
    await user.click(screen.getByRole("button", { name: "高级" }));

    const summary = screen.getByTestId("goal-composer-execution-summary");
    expect(summary).toBeVisible();
    expect(summary).toHaveTextContent("Codex 单任务（ChatGPT 账号） · 模型绑定：my-codex-binding");
    expect(screen.getByLabelText("模型绑定")).not.toBeVisible();
    await user.click(screen.getByLabelText("创建并审阅目标"));
    expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({
      executorKind: "codex", bindingRef: "my-codex-binding",
    }));
    expect(onSubmit.mock.calls[0][0]).not.toHaveProperty("teamMode");
  });

  it("keeps the submitted draft visible until success, then clears only that operation", async () => {
    const submission = deferred();
    const onSubmit = vi.fn((_input: StartGoalInput) => submission.promise);
    const user = userEvent.setup();
    renderWithProviders(<GoalComposer busy={false} onSubmit={onSubmit} />);

    const objective = screen.getByLabelText("描述最终目标");
    const submit = screen.getByLabelText("创建并审阅目标");

    await user.type(objective, "完成 provider-free 多 Agent 验证");
    await user.click(screen.getByRole("button", { name: "高级" }));
    await user.selectOptions(
      screen.getByLabelText("执行模式"),
      "deterministic_fixture",
    );

    await user.click(submit);

    expect(onSubmit).toHaveBeenCalledTimes(1);
    const sent = onSubmit.mock.calls[0][0];
    expect(sent).toMatchObject({
      objective: "完成 provider-free 多 Agent 验证",
      repository: "dddd2024/Nerelan",
      executorKind: "deterministic_fixture",
      autonomyHours: 2,
    });
    expect(sent.bindingRef).toBe("");
    expect(sent.operationId).toMatch(/^[A-Za-z0-9._:-]{8,160}$/);
    expect(objective).toHaveValue("完成 provider-free 多 Agent 验证");

    await user.type(objective, " 新草稿");
    submission.resolve();
    await waitFor(() =>
      expect(objective).toHaveValue("完成 provider-free 多 Agent 验证 新草稿"),
    );

    const second = deferred();
    onSubmit.mockImplementationOnce((_input: StartGoalInput) => second.promise);
    await user.click(submit);
    const secondSent = onSubmit.mock.calls[1][0];
    expect(secondSent.operationId).not.toBe(sent.operationId);
    second.resolve();
    await waitFor(() => expect(objective).toHaveValue(""));
    expect(screen.getByLabelText("执行模式")).not.toBeVisible();
  });

  it("retains failed draft and operation identity across remount, then rotates identity after editing", async () => {
    const onSubmit = vi.fn((_input: StartGoalInput) =>
      Promise.reject(new Error("connection_lost")),
    );
    const user = userEvent.setup();
    const view = renderWithProviders(<GoalComposer busy={false} onSubmit={onSubmit} />);

    await user.type(
      screen.getByLabelText("描述最终目标"),
      "恢复同一个 Goal 启动操作",
    );
    await user.click(screen.getByRole("button", { name: "高级" }));
    await user.selectOptions(
      screen.getByLabelText("执行模式"),
      "deterministic_fixture",
    );

    await user.click(screen.getByLabelText("创建并审阅目标"));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    const firstOperation = onSubmit.mock.calls[0][0].operationId;
    expect(screen.getByLabelText("描述最终目标")).toHaveValue(
      "恢复同一个 Goal 启动操作",
    );

    view.unmount();
    const retrySubmit = vi.fn((_input: StartGoalInput) =>
      Promise.reject(new Error("still_offline")),
    );
    renderWithProviders(<GoalComposer busy={false} onSubmit={retrySubmit} />);

    expect(screen.getByLabelText("描述最终目标")).toHaveValue(
      "恢复同一个 Goal 启动操作",
    );
    expect(screen.getByLabelText("执行模式")).toHaveValue(
      "deterministic_fixture",
    );
    expect(screen.getByLabelText("执行模式")).not.toBeVisible();
    expect(screen.getByTestId("goal-composer-execution-summary")).toHaveTextContent("无模型演练");
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();

    await user.click(screen.getByLabelText("创建并审阅目标"));
    await waitFor(() => expect(retrySubmit).toHaveBeenCalledTimes(1));
    expect(retrySubmit.mock.calls[0][0].operationId).toBe(firstOperation);

    await user.type(screen.getByLabelText("描述最终目标"), " 修改");
    await user.click(screen.getByLabelText("创建并审阅目标"));
    await waitFor(() => expect(retrySubmit).toHaveBeenCalledTimes(2));
    expect(retrySubmit.mock.calls[1][0].operationId).not.toBe(firstOperation);
  });
});
