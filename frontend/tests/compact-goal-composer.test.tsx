import { fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithProviders } from "./test-utils";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { GoalComposer } from "@/components/goal-composer";
import type { StartGoalInput } from "@/lib/goal-start-operation";
import * as platformClient from "@/lib/platform-client";

vi.mock("@/hooks/use-model-access", () => {
  const data = [
    {
      bindingId: "available-opencode",
      name: "Available model",
      executorId: "opencode",
      connectionId: "magpie",
      modelId: "workbuddy/available-model",
      enabled: true,
      freeStatus: "free" as const,
    },
    {
      bindingId: "paid-opencode",
      name: "Paid model",
      executorId: "opencode",
      connectionId: "magpie",
      modelId: "trae-cn/available-model",
      enabled: true,
      freeStatus: "paid" as const,
    },
    { bindingId: "unknown-opencode", name: "Unknown model", executorId: "opencode",
      connectionId: "magpie", modelId: "unpriced/available-model", enabled: true, freeStatus: "unknown" as const },
    { bindingId: "unconfirmed-opencode", name: "Unconfirmed model", executorId: "opencode",
      connectionId: "magpie", modelId: "pending/available-model", enabled: true, freeStatus: "unconfirmed_free" as const },
  ];
  return {
    useBindings: () => ({ data, isLoading: false }),
    useExecutors: () => ({ data: undefined, isPending: false, isError: false }),
  };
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
    expect(summary).toHaveTextContent("Nerelan");
    expect(screen.getByTestId("goal-composer-selector-help")).toHaveClass("text-[11px]", "leading-4");
    expect(screen.queryByRole("button", { name: "高级" })).not.toBeInTheDocument();
    expect(screen.queryByLabelText("仓库")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("执行模式")).not.toBeInTheDocument();
    await user.type(objective, "完成自动路由目标测试");
    expect(screen.queryByRole("button", { name: "高级" })).not.toBeInTheDocument();
    expect(screen.queryByText("先保存草稿，确认计划后再开始。")).not.toBeInTheDocument();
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
    expect(screen.queryByRole("button", { name: "高级" })).not.toBeInTheDocument();
  });

  it("shows and submits an advanced mode and binding even after collapsing", async () => {
    const onSubmit = vi.fn(async (_input: StartGoalInput) => {});
    const user = userEvent.setup();
    renderWithProviders(<GoalComposer busy={false} onSubmit={onSubmit} />);

    await user.type(screen.getByLabelText("描述最终目标"), "使用指定绑定完成这个目标");
    await user.selectOptions(screen.getByTestId("goal-composer-model-select"), "available-model");
    expect(screen.getByTestId("goal-composer-model-select")).toHaveValue("available-model");
    expect((screen.getByTestId("goal-composer-model-select") as HTMLSelectElement).labels?.[0]).toHaveTextContent("模型");
    const providerSelect = screen.getByTestId("goal-composer-provider-select");
    expect(providerSelect).toHaveValue("available-opencode");
    expect((providerSelect as HTMLSelectElement).labels?.[0]).toHaveTextContent("供应商");
    expect(providerSelect).toHaveTextContent("workbuddy · 免费");
    expect(providerSelect).toHaveTextContent("trae-cn · 付费");
    await user.selectOptions(providerSelect, "paid-opencode");
    expect(screen.getByTestId("goal-composer-selector-help")).toHaveTextContent("当前：available-model · trae-cn · 付费");
    await user.click(screen.getByLabelText("创建并审阅目标"));
    expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({
      executorKind: "opencode", bindingRef: "paid-opencode",
    }));
    expect(onSubmit.mock.calls[0][0]).not.toHaveProperty("teamMode");
  });

  it("retains an OpenCode model selected before desktop readiness and permits an intentional automatic team draft", async () => {
    const onSubmit = vi.fn(async (_input: StartGoalInput) => {});
    const user = userEvent.setup();
    const view = renderWithProviders(<GoalComposer busy={false} onSubmit={onSubmit} />);
    await user.type(screen.getByLabelText("描述最终目标"), "使用指定的 OpenCode 绑定");
    await user.selectOptions(screen.getByTestId("goal-composer-model-select"), "available-model");
    await user.selectOptions(screen.getByTestId("goal-composer-provider-select"), "paid-opencode");
    const key = "nerelan.goal-composer.draft.v1";
    const saved = window.sessionStorage.getItem(key);
    // OpenCode is absent from the usable list; a ready Codex must not replace the pin.
    view.rerender(<GoalComposer busy={false} onSubmit={onSubmit} assistantStatus={{ codex: "managed_login_ready" }} />);
    expect(screen.getByTestId("goal-composer-provider-select")).toHaveValue("paid-opencode");
    expect(screen.getByRole("button", { name: "Codex" })).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByRole("button", { name: "开始，直接创建并启动单任务" })).toBeDisabled();
    expect(window.sessionStorage.getItem(key)).toBe(saved);
    expect(onSubmit).not.toHaveBeenCalled();

    await user.selectOptions(screen.getByTestId("goal-composer-model-select"), "");
    expect(screen.getByTestId("goal-composer-selector-help")).toHaveTextContent("自动选择执行方式与模型");
    expect(JSON.parse(window.sessionStorage.getItem(key)!).operationId).not.toBe(JSON.parse(saved!).operationId);
    await user.click(screen.getByRole("button", { name: "下一步，保存需求并查看计划" }));
    expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({
      executorKind: "opencode", teamMode: true, bindingRef: "",
    }));
  });

  it.each([
    ["available-opencode", "workbuddy · 免费"],
    ["unknown-opencode", "unpriced · 未知"],
    ["unconfirmed-opencode", "pending · 待确认免费"],
  ])("describes the selected supplier rather than a group-level free option: %s", async (binding, status) => {
    const user = userEvent.setup();
    renderWithProviders(<GoalComposer busy={false} onSubmit={vi.fn()} />);
    await user.selectOptions(screen.getByTestId("goal-composer-model-select"), "available-model");
    await user.selectOptions(screen.getByTestId("goal-composer-provider-select"), binding);
    const help = screen.getByTestId("goal-composer-selector-help");
    expect(help).toHaveTextContent("当前：available-model · " + status);
    expect(help).toHaveTextContent("供应商决定调用通道");
    expect(help).toHaveTextContent("“待确认免费”尚未核实，“未知”表示费用未确认，均不等于免费");
    expect(screen.getByLabelText("模型")).toHaveAttribute("aria-describedby", "goal-composer-selector-help");
    expect(screen.getByLabelText("供应商")).toHaveAttribute("aria-describedby", "goal-composer-selector-help");
  });

  it("explains Codex default without changing the empty binding submitted", async () => {
    window.sessionStorage.setItem("nerelan.goal-composer.draft.v1", JSON.stringify({
      objective: "核对原生默认模型", repository: "dddd2024/Nerelan", executorKind: "codex",
      teamMode: false, bindingRef: "", autonomyHours: 2, operationId: "codex-default-01", confirmed: false,
    }));
    const onSubmit = vi.fn(async (_input: StartGoalInput) => {});
    const user = userEvent.setup();
    renderWithProviders(<GoalComposer busy={false} onSubmit={onSubmit} />);
    const control = screen.getByTestId("goal-composer-model-select") as HTMLSelectElement;
    expect(control.labels?.[0]).toHaveTextContent("模型");
    expect(control).toHaveValue("");
    expect(screen.getByTestId("goal-composer-selector-help")).toHaveTextContent("Codex CLI 的默认模型");
    expect(screen.queryByTestId("goal-composer-provider-select")).not.toBeInTheDocument();
    await user.click(screen.getByLabelText("创建并审阅目标"));
    expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({ executorKind: "codex", bindingRef: "" }));
    expect(onSubmit.mock.calls[0][0]).not.toHaveProperty("teamMode");
  });

  it("explains that standalone Claude Code requires a binding and remains blocked without one", async () => {
    window.sessionStorage.setItem("nerelan.goal-composer.draft.v1", JSON.stringify({
      objective: "核对 Claude Code 绑定", repository: "dddd2024/Nerelan", executorKind: "claude_code",
      teamMode: false, bindingRef: "", autonomyHours: 2, operationId: "claude-missing-01", confirmed: false,
    }));
    const onSubmit = vi.fn(async (_input: StartGoalInput) => {});
    const user = userEvent.setup();
    renderWithProviders(<GoalComposer busy={false} onSubmit={onSubmit} />);
    expect(screen.getByTestId("goal-composer-model-select")).toHaveValue("");
    const help = screen.getByTestId("goal-composer-selector-help");
    expect(help).toHaveTextContent("Claude Code 需要可用的模型绑定");
    expect(help).not.toHaveTextContent("CLI 的默认模型");
    expect(screen.getByLabelText("创建并审阅目标")).toBeDisabled();
    await user.click(screen.getByLabelText("创建并审阅目标"));
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it.each(["codex", "claude_code"] as const)("explains team default for restored %s team mode without changing the draft submission", async (executorKind) => {
    window.sessionStorage.setItem("nerelan.goal-composer.draft.v1", JSON.stringify({
      objective: "核对团队自动路由", repository: "dddd2024/Nerelan", executorKind,
      teamMode: true, bindingRef: "restored-binding", autonomyHours: 2, operationId: "team-restored-01", confirmed: false,
    }));
    const onSubmit = vi.fn(async (_input: StartGoalInput) => {});
    const user = userEvent.setup();
    renderWithProviders(<GoalComposer busy={false} onSubmit={onSubmit} />);
    expect(screen.getByTestId("goal-composer-model-select")).toHaveValue("");
    expect(screen.getByTestId("goal-composer-selector-help")).toHaveTextContent("自动选择执行方式与模型");
    expect(screen.getByTestId("goal-composer-selector-help")).not.toHaveTextContent("当前指定模型");
    await user.click(screen.getByLabelText("创建并审阅目标"));
    expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({ executorKind, teamMode: true, bindingRef: "restored-binding" }));
  });

  it("describes a restored unavailable native binding as unknown, not the CLI default or a selected model", async () => {
    window.sessionStorage.setItem("nerelan.goal-composer.draft.v1", JSON.stringify({
      objective: "核对恢复后的模型", repository: "dddd2024/Nerelan", executorKind: "codex",
      teamMode: false, bindingRef: "missing-codex", autonomyHours: 2, operationId: "native-stale-01", confirmed: false,
    }));
    const onSubmit = vi.fn(async (_input: StartGoalInput) => {});
    const user = userEvent.setup();
    renderWithProviders(<GoalComposer busy={false} onSubmit={onSubmit} />);
    expect(screen.getByTestId("goal-composer-model-select")).toHaveValue("");
    expect(screen.getByTestId("goal-composer-selector-help")).toHaveTextContent("当前绑定不在可用列表：missing-codex");
    expect(screen.getByTestId("goal-composer-selector-help")).toHaveTextContent("模型状态未知");
    await user.click(screen.getByLabelText("创建并审阅目标"));
    expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({ executorKind: "codex", bindingRef: "missing-codex" }));
  });

  it.each([true, false])("explains a restored HTTP fixture without changing submission (compact=%s)", async (compact) => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
    window.sessionStorage.setItem("nerelan.goal-composer.draft.v1", JSON.stringify({
      objective: "验证确定性计划", repository: "dddd2024/Nerelan", executorKind: "deterministic_fixture",
      teamMode: false, bindingRef: "", autonomyHours: 2, operationId: "fixture-http-01", confirmed: false,
    }));
    const user = userEvent.setup();
    const onSubmit = vi.fn(async (_input: StartGoalInput) => {});
    renderWithProviders(<GoalComposer compact={compact} assistantStatus={{ codex: "managed_login_unavailable" }}
      busy={false} onSubmit={onSubmit} />);
    expect(screen.getByText(/无模型演练.*不能启动/)).toBeVisible();
    expect(screen.queryByRole("button", { name: /直接创建并启动/ })).toBeNull();
    await user.click(screen.getByLabelText("创建并审阅目标"));
    expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({
      executorKind: "deterministic_fixture", bindingRef: "", operationId: "fixture-http-01",
    }));
  });

  it("does not advertise automatic or real model selection for a restored deterministic fixture", async () => {
    window.sessionStorage.setItem("nerelan.goal-composer.draft.v1", JSON.stringify({
      objective: "验证确定性计划", repository: "dddd2024/Nerelan", executorKind: "deterministic_fixture",
      teamMode: false, bindingRef: "", autonomyHours: 2, operationId: "fixture-preexisting", confirmed: false,
    }));
    renderWithProviders(<GoalComposer busy={false} onSubmit={vi.fn()} />);
    expect(screen.getByTestId("goal-composer-model-select")).toBeDisabled();
    const help = screen.getByTestId("goal-composer-selector-help");
    expect(help).toHaveTextContent("确定性");
    expect(help).not.toHaveTextContent("自动选择执行方式与模型");
  });

  it("explains restored deterministic-fixture team mode without suggesting the disabled selector can be used", async () => {
    window.sessionStorage.setItem("nerelan.goal-composer.draft.v1", JSON.stringify({
      objective: "核对恢复的团队模式", repository: "dddd2024/Nerelan", executorKind: "deterministic_fixture",
      teamMode: true, bindingRef: "", autonomyHours: 2, operationId: "fixture-team-01", confirmed: false,
    }));
    const onSubmit = vi.fn(async (_input: StartGoalInput) => {});
    const user = userEvent.setup();
    renderWithProviders(<GoalComposer busy={false} onSubmit={onSubmit} />);
    expect(screen.getByTestId("goal-composer-model-select")).toBeDisabled();
    const help = screen.getByTestId("goal-composer-selector-help");
    expect(help).toHaveTextContent("自动选择执行方式与模型");
    expect(help).toHaveTextContent("模型选择器不可操作");
    expect(help).not.toHaveTextContent("不选择真实模型");
    expect(help).not.toHaveTextContent("选定模型后");
    await user.click(screen.getByLabelText("创建并审阅目标"));
    expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({ executorKind: "deterministic_fixture", teamMode: true, bindingRef: "" }));
  });

  it("keeps the submitted draft visible until success, then clears only that operation", async () => {
    const submission = deferred();
    const onSubmit = vi.fn((_input: StartGoalInput) => submission.promise);
    const user = userEvent.setup();
    renderWithProviders(<GoalComposer busy={false} onSubmit={onSubmit} />);

    const objective = screen.getByLabelText("描述最终目标");
    const submit = screen.getByLabelText("创建并审阅目标");

    await user.type(objective, "完成 provider-free 多 Agent 验证");

    await user.click(submit);

    expect(onSubmit).toHaveBeenCalledTimes(1);
    const sent = onSubmit.mock.calls[0][0];
    expect(sent).toMatchObject({
      objective: "完成 provider-free 多 Agent 验证",
      repository: "dddd2024/Nerelan",
      executorKind: "opencode",
      teamMode: true,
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
