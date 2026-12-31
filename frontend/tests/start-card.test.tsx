import { beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, useLocation } from "react-router";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithProviders } from "./test-utils";
import * as client from "@/lib/platform-client";
import { PlatformClientError, type OwnerWindowCard, type PlatformGoal } from "@/lib/platform-client";
import { StartCard } from "@/components/start-card";

const GOAL = { id: "goal-x", revision: 2, status: "PLANNED", tasks: [{ id: "T001", title: "t", dependencies: [] }] } as unknown as PlatformGoal;

const CARD: OwnerWindowCard = {
  preset: "day", confirmation: "ui",
  presets: { trial: { label: "试跑", hours: 2, max_concurrent: 1, max_retries: 1, max_token_units: 300_000 },
             day: { label: "一天", hours: 24, max_concurrent: 1, max_retries: 2, max_token_units: 2_000_000 } },
  request: { goal_ids: ["goal-x"], hours: 24, max_tasks: 3, max_concurrent: 1, max_retries: 2,
             capabilities: ["execute_task"], max_token_units: 2_000_000, max_cost_micro_units: 0 },
};

const SCOPE = {
  repository: "dddd2024/Nerelan", base_sha: "b".repeat(40),
  goals: [{ id: "goal-x", revision: 2, objective: "o", mode: "agent_team", tasks: [{ id: "T001", title: "t" }] }],
  pool: [{ binding: "token-sensenova-glm", executor: "opencode", model: "glm-5.2", cost: "free", weekly_paced: false },
         { binding: "codex-gpt", executor: "codex", model: "gpt-6.1", cost: "subscription", weekly_paced: true }],
  pool_skipped: ["copilot-x (ValueError)"], envelope: {}, paid_api: "excluded",
};

const PASS = { ok: true, checks: [{ check: "goals", ok: true, reason: "", detail: "" }],
  preview: ["- goal-x T001: free (token-sensenova/glm-5.2, fixture_route)"], scope: SCOPE, card_digest: "a".repeat(64), confirmation: "ui" };

beforeEach(() => {
  vi.restoreAllMocks();
});

describe("start card", () => {
  it("keeps an existing fixture plan reviewable without offering a real window", () => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
    try {
      const card = vi.spyOn(client, "fetchOwnerWindowCard").mockResolvedValue(CARD);
      renderWithProviders(<StartCard goal={{ ...GOAL, executor_kind: "deterministic_fixture" }} />);
      expect(screen.getByText(/无模型演练.*不能启动/)).toBeVisible();
      expect(screen.queryByTestId("start-button")).not.toBeInTheDocument();
      expect(card).not.toHaveBeenCalled();
    } finally {
      vi.unstubAllEnvs();
    }
  });

  it("identifies a registered local project without promising a GitHub merge", async () => {
    vi.spyOn(client, "fetchOwnerWindowCard").mockResolvedValue(CARD);
    vi.spyOn(client, "preflightOwnerWindow").mockResolvedValue(PASS);
    renderWithProviders(<StartCard goal={{ ...GOAL, repository: "local/app" }} localFolder="D:/专用/我的程序" />);
    expect(await screen.findByText(/只在本机保存/)).toBeInTheDocument();
    expect(screen.getByTestId("start-repository")).toHaveTextContent("D:/专用/我的程序");
    expect(screen.queryByText(/自动合并到 GitHub/)).toBeNull();
  });

  it("starts one desktop step without retries or publication, leaving continuous work opt-in", async () => {
    const one = { label: "只做这一次", hours: 2, max_concurrent: 1, max_retries: 0, max_token_units: 0 };
    const card = { ...CARD, preset: "once", presets: { ...CARD.presets, once: one,
      continuous: { ...one, label: "持续运行", hours: 0 } },
      request: { ...CARD.request, once: true, hours: 2, max_tasks: 1, max_retries: 0, max_token_units: 0,
        capabilities: ["execute_task", "validate_task"] } };
    vi.spyOn(client, "fetchOwnerWindowCard").mockResolvedValue(card);
    vi.spyOn(client, "preflightOwnerWindow").mockResolvedValue(PASS);
    const activate = vi.spyOn(client, "activateOwnerWindow").mockResolvedValue({ id: "win" } as never);
    renderWithProviders(<StartCard goal={GOAL} />);
    expect(await screen.findByTestId("start-preset-once")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("start-preset-continuous")).toHaveAttribute("aria-checked", "false");
    expect(screen.getByTestId("start-bounds")).toHaveTextContent("不自动重试");
    expect(screen.queryByTestId("start-separate-run")).toBeNull();
    expect(screen.getByText(/不会发布到 GitHub/)).toHaveTextContent("结束后自动停止");
    await waitFor(() => expect(screen.getByTestId("start-button")).toBeEnabled());
    await userEvent.click(screen.getByTestId("start-button"));
    expect(activate).toHaveBeenCalledWith(card.request, PASS.card_digest);
  });

  it("starts a continuous run with concurrency and no window caps or presets", async () => {
    const continuous = { ...CARD, preset: "continuous", request: { ...CARD.request,
      continuous: true, hours: 0, max_tasks: 0, max_token_units: 0, max_concurrent: 3 } };
    vi.spyOn(client, "fetchOwnerWindowCard").mockResolvedValue(continuous);
    const preflight = vi.spyOn(client, "preflightOwnerWindow").mockResolvedValue(PASS);
    const activate = vi.spyOn(client, "activateOwnerWindow").mockResolvedValue({ id: "window-1" } as client.PlatformWindow);
    renderWithProviders(<StartCard goal={GOAL} />);
    expect(await screen.findByTestId("start-bounds")).toHaveTextContent("持续运行，直到你停止 · 同时 3 个任务");
    expect(screen.queryByRole("radiogroup")).not.toBeInTheDocument();
    expect(screen.queryByTestId("start-pool")).not.toBeInTheDocument();
    expect(screen.getByTestId("start-bounds")).not.toHaveTextContent("Token");
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "同时执行的任务数" }), "4");
    await waitFor(() => expect(preflight).toHaveBeenLastCalledWith({ ...continuous.request, max_concurrent: 4 }));
    await waitFor(() => expect(screen.getByTestId("start-button")).toBeEnabled());
    await userEvent.click(screen.getByTestId("start-button"));
    await waitFor(() => expect(activate).toHaveBeenCalledWith({ ...continuous.request, max_concurrent: 4 }, PASS.card_digest));
  });

  it("shows the bounds and each step's model, and starts with the card digest", async () => {
    vi.spyOn(client, "fetchOwnerWindowCard").mockResolvedValue(CARD);
    vi.spyOn(client, "preflightOwnerWindow").mockResolvedValue(PASS);
    const activate = vi.spyOn(client, "activateOwnerWindow").mockResolvedValue({ id: "window-1" } as client.PlatformWindow);
    renderWithProviders(<StartCard goal={GOAL} />);
    expect(await screen.findByTestId("start-bounds")).toHaveTextContent("时长 24 小时 · 最多 3 个任务 · 每步最多重试 2 次 · 同时执行 1 个任务 · 文字处理额度上限 2M（Token）");
    await waitFor(() => expect(screen.getByTestId("start-button")).toBeEnabled());
    expect(screen.getByTestId("start-preview")).toHaveTextContent("T001 → token-sensenova/glm-5.2（免费）");
    await userEvent.click(screen.getByTestId("start-button"));
    await waitFor(() => expect(activate).toHaveBeenCalledWith(CARD.request, "a".repeat(64)));
  });

  it.each(["stale_claims_pending", "stale_claims_retired"])("does not claim preflight has cleared old occupancy (%s)", async (warning) => {
    vi.spyOn(client, "fetchOwnerWindowCard").mockResolvedValue(CARD);
    vi.spyOn(client, "preflightOwnerWindow").mockResolvedValue({ ...PASS,
      warnings: [{ warning, detail: "historical claim warning" }] });
    const activate = vi.spyOn(client, "activateOwnerWindow");
    renderWithProviders(<StartCard goal={GOAL} />);
    const details = await screen.findByTestId("start-warning-stale-claims");
    expect(details.querySelector("summary")).toHaveTextContent("历史过期占用仍有记录");
    expect(details).not.toHaveTextContent("已清理");
    expect(details).toHaveTextContent("预检尚未核销");
    expect(details).toHaveTextContent("额度未核实，不代表退款");
    expect(details).not.toHaveAttribute("open");
    expect(screen.getByTestId("start-button")).toBeEnabled();
    expect(activate).not.toHaveBeenCalled();
  });

  it("names a failed check in plain words and keeps Start disabled", async () => {
    vi.spyOn(client, "fetchOwnerWindowCard").mockResolvedValue(CARD);
    vi.spyOn(client, "preflightOwnerWindow").mockResolvedValue({ ...PASS, ok: false, checks: [
      { check: "leftover_claims", ok: false, reason: "owner_window_old_active_claims_hold", detail: "1 active" }] });
    renderWithProviders(<StartCard goal={GOAL} />);
    expect(await screen.findByTestId("start-check-leftover_claims")).toHaveTextContent("上次任务还没有完全结束");
    expect(screen.getByTestId("start-button")).toBeDisabled();
  });

  it.each(["owner_window_pool_empty", "owner_window_task_unroutable", "owner_window_task_unbound",
    "owner_window_pinned_binding_outside_pool"])("explains how to choose a signed-in model (%s)", async (reason) => {
    vi.spyOn(client, "fetchOwnerWindowCard").mockResolvedValue(CARD);
    vi.spyOn(client, "preflightOwnerWindow").mockResolvedValue({ ...PASS, ok: false, checks: [
      { check: "model_pool", ok: false, reason, detail: "model unavailable" }] });
    const activate = vi.spyOn(client, "activateOwnerWindow");
    renderWithProviders(<StartCard goal={GOAL} />);
    const failure = await screen.findByTestId("start-check-model_pool");
    if (reason === "owner_window_pinned_binding_outside_pool") {
      expect(failure).toHaveTextContent("编辑目标配置");
    } else {
      expect(failure).toHaveTextContent("请回到首页，选择已登录");
      expect(failure).toHaveTextContent("Codex 或 Claude Code");
    }
    expect(failure).not.toHaveAttribute("title");
    const details = failure.querySelector("details")!;
    expect(details).not.toHaveAttribute("open");
    expect(details).toHaveTextContent(reason);
    expect(details).toHaveTextContent("model unavailable");
    expect(failure.textContent?.replace(details.textContent!, "")).not.toContain(reason);
    await userEvent.click(screen.getByTestId("start-button"));
    expect(activate).not.toHaveBeenCalled();
  });

  it("keeps preflight request errors in collapsed technical details", async () => {
    vi.spyOn(client, "fetchOwnerWindowCard").mockResolvedValue(CARD);
    vi.spyOn(client, "preflightOwnerWindow").mockRejectedValue(new PlatformClientError(409, "owner_window_pool_empty"));
    renderWithProviders(<StartCard goal={GOAL} />);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("请检查本机服务是否运行");
    const details = alert.querySelector("details")!;
    expect(details).not.toHaveAttribute("open");
    expect(details).toHaveTextContent("owner_window_pool_empty");
    expect(screen.getByTestId("start-button")).toBeDisabled();
  });

  it("treats the single-repository window preflight as a blocked state with the goal's repository", async () => {
    vi.spyOn(client, "fetchOwnerWindowCard").mockResolvedValue(CARD);
    vi.spyOn(client, "preflightOwnerWindow").mockResolvedValue({ ...PASS, ok: false, scope: null, checks: [
      { check: "goals", ok: false, reason: "owner_window_requires_one_repository", detail: "" }] });
    const activate = vi.spyOn(client, "activateOwnerWindow").mockResolvedValue({ id: "window-1" } as client.PlatformWindow);
    renderWithProviders(<StartCard goal={{ ...GOAL, repository: "local-owner/app" } as PlatformGoal} />);
    expect(screen.getByTestId("start-repository")).toHaveTextContent("项目：local-owner/app");
    expect(await screen.findByTestId("start-blocked-one-repository")).toHaveTextContent("local-owner/app");
    expect(screen.getByTestId("start-check-goals")).toHaveTextContent("一次只能启动同一个项目的目标");
    expect(screen.getByTestId("start-button")).toBeDisabled();
    expect(activate).not.toHaveBeenCalled();
  });

  it("offers a separate run for a different repository without starting it", async () => {
    vi.spyOn(client, "fetchOwnerWindowCard").mockResolvedValue({
      ...CARD, preset: "continuous", request: { ...CARD.request, continuous: true },
    });
    const preflight = vi.spyOn(client, "preflightOwnerWindow").mockImplementation(async (request) => (
      request.separate_run ? PASS : { ...PASS, ok: false, scope: null, checks: [
        { check: "goals", ok: false, reason: "owner_window_requires_one_repository", detail: "" },
      ] }
    ));
    const activate = vi.spyOn(client, "activateOwnerWindow");
    renderWithProviders(<StartCard goal={LOCAL} />);
    const hint = await screen.findByTestId("start-blocked-one-repository");
    expect(hint).toHaveTextContent("另开一个独立的运行");
    expect(hint).not.toHaveTextContent("先停止");
    const separate = screen.getByTestId("start-separate-run");
    expect(separate).not.toBeChecked();
    expect(screen.getByTestId("start-button")).toBeDisabled();
    await userEvent.click(separate);
    await waitFor(() => expect(screen.getByTestId("start-button")).toBeEnabled());
    expect(preflight).toHaveBeenLastCalledWith(expect.objectContaining({ separate_run: true }));
    expect(activate).not.toHaveBeenCalled();
  });

  it("asks again when the scope changed after the Owner looked", async () => {
    vi.spyOn(client, "fetchOwnerWindowCard").mockResolvedValue(CARD);
    const preflight = vi.spyOn(client, "preflightOwnerWindow").mockResolvedValue(PASS);
    vi.spyOn(client, "activateOwnerWindow").mockRejectedValue(new PlatformClientError(409, "owner_window_scope_changed"));
    renderWithProviders(<StartCard goal={GOAL} />);
    await waitFor(() => expect(screen.getByTestId("start-button")).toBeEnabled());
    await userEvent.click(screen.getByTestId("start-button"));
    expect(await screen.findByRole("status")).toHaveTextContent("范围变了");
    await waitFor(() => expect(preflight.mock.calls.length).toBeGreaterThan(1));
  });

  it("shows the terminal command in the Owner's strict mode", async () => {
    vi.spyOn(client, "fetchOwnerWindowCard").mockResolvedValue({ ...CARD, confirmation: "terminal" });
    vi.spyOn(client, "preflightOwnerWindow").mockResolvedValue({ ...PASS, confirmation: "terminal" });
    renderWithProviders(<StartCard goal={GOAL} />);
    expect(await screen.findByTestId("start-terminal")).toHaveTextContent(
      "python -m reverse_agent.platform_v1.owner_window --goal goal-x --hours 24 --max-tasks 3");
    expect(screen.queryByTestId("start-button")).not.toBeInTheDocument();
  });

  it("maps land_reviewed_pr to --land-reviewed-pr in strict terminal continuous commands", async () => {
    const continuous: OwnerWindowCard = {
      ...CARD,
      preset: "continuous",
      confirmation: "terminal",
      request: {
        ...CARD.request,
        continuous: true,
        hours: 0,
        max_tasks: 0,
        max_token_units: 0,
        max_concurrent: 3,
        capabilities: ["execute_task", "validate_task", "open_draft_pr", "land_reviewed_pr"],
      },
    };
    vi.spyOn(client, "fetchOwnerWindowCard").mockResolvedValue(continuous);
    vi.spyOn(client, "preflightOwnerWindow").mockResolvedValue({ ...PASS, confirmation: "terminal" });
    renderWithProviders(<StartCard goal={GOAL} />);
    const cmd = await screen.findByTestId("start-terminal");
    expect(cmd).toHaveTextContent("--continuous --max-concurrent 3 --max-retries 2 --capability execute_task --capability validate_task --capability open_draft_pr --land-reviewed-pr");
    expect(cmd).not.toHaveTextContent("--capability land_reviewed_pr");
    expect(await screen.findByText(/独立审查和所有必要检查后，会自动合并/)).toBeInTheDocument();
  });

  it("shows every model Start authorizes and the ones left out", async () => {
    vi.spyOn(client, "fetchOwnerWindowCard").mockResolvedValue(CARD);
    vi.spyOn(client, "preflightOwnerWindow").mockResolvedValue(PASS);
    renderWithProviders(<StartCard goal={GOAL} />);
    const pool = await screen.findByTestId("start-pool");
    expect(pool).toHaveTextContent("本次可以用这些模型（2 个）");
    expect(pool).toHaveTextContent("glm-5.2 · opencode（免费）");
    expect(pool).toHaveTextContent("gpt-6.1 · codex（订阅额度，按周配额节奏）");
    expect(screen.getByTestId("start-pool-skipped")).toHaveTextContent("不会使用：copilot-x (ValueError)");
  });

  it("keeps Start disabled while the checked plan is newer than the plan on screen", async () => {
    vi.spyOn(client, "fetchOwnerWindowCard").mockResolvedValue(CARD);
    vi.spyOn(client, "preflightOwnerWindow").mockResolvedValue({
      ...PASS, scope: { ...SCOPE, goals: [{ ...SCOPE.goals[0], revision: 3 }] } });
    const activate = vi.spyOn(client, "activateOwnerWindow").mockResolvedValue({ id: "window-1" } as client.PlatformWindow);
    renderWithProviders(<StartCard goal={GOAL} />);
    expect(await screen.findByTestId("start-stale")).toHaveTextContent("计划刚被修改过");
    expect(screen.getByTestId("start-button")).toBeDisabled();
    expect(activate).not.toHaveBeenCalled();
  });

  it("offers an explicit local-only trial without carrying over continuous settings or promising a PR", async () => {
    const continuous = { ...CARD, preset: "continuous", request: { ...CARD.request, continuous: true, max_concurrent: 3 } };
    const trial = { ...CARD, preset: "trial", request: { ...CARD.request, hours: 2 } };
    const warnings = [{ warning: "research_goal_local_only", detail: "可选择「试跑」，重新预检后再确认。" }];
    vi.spyOn(client, "fetchOwnerWindowCard").mockImplementation(async (_, preset) => preset === "trial" ? trial : continuous);
    const preflight = vi.spyOn(client, "preflightOwnerWindow").mockImplementation(async (request) =>
      request.continuous ? { ...PASS, ok: false, scope: null, warnings, checks: [
        { check: "goals", ok: false, reason: "research_goal_local_only", detail: "" }]
      } : { ...PASS, scope: { ...SCOPE, research_local_only: true } });
    const activate = vi.spyOn(client, "activateOwnerWindow").mockResolvedValue({ id: "window-1" } as client.PlatformWindow);
    renderWithProviders(<StartCard goal={GOAL} />);
    expect(await screen.findByTestId("start-check-goals")).toHaveTextContent("本地科研目标");
    expect(screen.getByTestId("start-button")).toBeDisabled();
    await userEvent.selectOptions(screen.getByRole("combobox"), "4");
    await userEvent.click(await screen.findByTestId("start-preset-trial"));
    await waitFor(() => expect(preflight).toHaveBeenLastCalledWith(trial.request));
    await waitFor(() => expect(screen.getByTestId("start-button")).toBeEnabled());
    expect(screen.getByText(/不会开 PR/)).toBeInTheDocument();
    expect(screen.queryByText(/只在 GitHub 创建草稿/)).not.toBeInTheDocument();
    expect(activate).not.toHaveBeenCalled();
    await userEvent.click(screen.getByTestId("start-button"));
    await waitFor(() => expect(activate).toHaveBeenCalledWith(trial.request, PASS.card_digest));
  });

  it.each([true, false])("does not suggest trial without an unblocked offer (%s)", async (blocked) => {
    const continuous = { ...CARD, preset: "continuous", request: { ...CARD.request, continuous: true } };
    vi.spyOn(client, "fetchOwnerWindowCard").mockResolvedValue(continuous);
    vi.spyOn(client, "preflightOwnerWindow").mockResolvedValue({ ...PASS, ok: false, scope: null,
      warnings: blocked ? [{ warning: "research_goal_local_only", detail: "可选择「试跑」" }] : [],
      checks: [
        ...(blocked ? [{ check: "active_window", ok: false, reason: "active_window_already_exists:w", detail: "" }] : []),
        { check: "goals", ok: false, reason: "research_goal_local_only", detail: "" },
      ],
    });
    renderWithProviders(<StartCard goal={GOAL} />);
    await screen.findByTestId("start-check-goals");
    expect(screen.queryByText(/试跑/)).not.toBeInTheDocument();
    expect(screen.getByTestId("start-button")).toBeDisabled();
  });

  it.each([true, false])("keeps publication language specific to the checked scope (%s)", async (local) => {
    const continuous = { ...CARD, preset: "continuous", request: { ...CARD.request,
      continuous: true, capabilities: ["execute_task", "open_draft_pr", "land_reviewed_pr"] } };
    vi.spyOn(client, "fetchOwnerWindowCard").mockResolvedValue(continuous);
    vi.spyOn(client, "preflightOwnerWindow").mockResolvedValue({ ...PASS,
      scope: { ...SCOPE, research_local_only: local, envelope: local ? { append_to_window: "w" } : {} } });
    renderWithProviders(<StartCard goal={GOAL} />);
    expect(await screen.findByText(local ? /不会开 PR/ : /独立审查和所有必要检查后，会自动合并/)).toBeInTheDocument();
    if (local) expect(screen.queryByText(/自动合并|只在 GitHub 创建草稿/)).not.toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId("start-button")).toBeEnabled());
  });

  it("refetches with the chosen preset", async () => {
    const fetchCard = vi.spyOn(client, "fetchOwnerWindowCard").mockResolvedValue(CARD);
    vi.spyOn(client, "preflightOwnerWindow").mockResolvedValue(PASS);
    renderWithProviders(<StartCard goal={GOAL} />);
    await userEvent.click(await screen.findByTestId("start-preset-trial"));
    await waitFor(() => expect(fetchCard).toHaveBeenLastCalledWith(["goal-x"], "trial"));
  });
});

// Render the route as well as the card so that late navigation is observable.
function Confirmation({ goal = GOAL }: { goal?: PlatformGoal }) {
  const location = useLocation();
  return <><output data-testid="location">{location.pathname + location.search}</output><StartCard goal={goal} /></>;
}

const LOCAL = { ...GOAL, repository: "local/planning-review" };
const RUNNING = { ...LOCAL, status: "RUNNING" as const, window_id: "window-1" };

function lostReply() {
  vi.spyOn(client, "fetchOwnerWindowCard").mockResolvedValue(CARD);
  vi.spyOn(client, "preflightOwnerWindow").mockResolvedValue({ ...PASS, scope: { ...SCOPE, repository: LOCAL.repository } });
  return vi.spyOn(client, "activateOwnerWindow").mockRejectedValue(new PlatformClientError(502, "trusted_client_transport_failed"));
}

async function startAndLoseReply() {
  await waitFor(() => expect(screen.getByTestId("start-button")).toBeEnabled());
  await userEvent.click(screen.getByTestId("start-button"));
  await screen.findByTestId("start-pending");
  expect(screen.getByTestId("start-button")).toBeDisabled();
  expect(screen.queryByTestId("start-error")).not.toBeInTheDocument();
}

describe("owner window acknowledgement", () => {
  it("does not send two activation requests before React repaints", async () => {
    const activate = lostReply();
    const view = renderWithProviders(<Confirmation goal={LOCAL} />);
    await waitFor(() => expect(screen.getByTestId("start-button")).toBeEnabled());
    const start = screen.getByTestId("start-button");
    act(() => { start.click(); start.click(); });
    await screen.findByTestId("start-pending");
    expect(activate).toHaveBeenCalledTimes(1);
    view.unmount();
  });

  it.each(["network_error", "timeout", "cancelled", "invalid_response"])(
    "requires readback when HTTP 201 headers arrive but the response fails (%s)",
    async (reason) => {
      const activate = lostReply().mockRejectedValue(new PlatformClientError(201, reason, reason));
      renderWithProviders(<Confirmation goal={LOCAL} />, { initialEntries: ["/approvals"] });
      await startAndLoseReply();
      expect(screen.getByTestId("location")).toHaveTextContent("/approvals");
      expect(activate).toHaveBeenCalledTimes(1);
    },
  );

  it("does not navigate on an empty activation response", async () => {
    lostReply().mockResolvedValue({} as never);
    renderWithProviders(<Confirmation goal={LOCAL} />, { initialEntries: ["/approvals"] });
    await startAndLoseReply();
    expect(screen.getByTestId("location")).toHaveTextContent("/approvals");
  });

  it.each([401, 403, 409])("keeps a definite %i refusal distinct from an uncertain reply", async (status) => {
    const activate = lostReply().mockRejectedValue(new PlatformClientError(status, "owner_window_confirmation_refused"));
    const read = vi.spyOn(client, "fetchGoal");
    renderWithProviders(<Confirmation goal={LOCAL} />);
    await waitFor(() => expect(screen.getByTestId("start-button")).toBeEnabled());
    await userEvent.click(screen.getByTestId("start-button"));
    expect(await screen.findByTestId("start-error")).toBeInTheDocument();
    expect(screen.queryByTestId("start-pending")).not.toBeInTheDocument();
    expect(read).not.toHaveBeenCalled();
    expect(activate).toHaveBeenCalledTimes(1);
  });

  it.each(["RUNNING", "COMPLETED"] as const)("checks the same revision after a lost reply and finds %s", async (status) => {
    const activate = lostReply();
    const read = vi.spyOn(client, "fetchGoal").mockResolvedValue({ ...RUNNING, status });
    renderWithProviders(<Confirmation goal={LOCAL} />, { initialEntries: ["/approvals"] });
    await startAndLoseReply();
    await userEvent.click(screen.getByTestId("start-button"));
    await userEvent.click(screen.getByTestId("start-check"));
    await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/?goal=goal-x"));
    expect(activate).toHaveBeenCalledTimes(1);
    expect(read).toHaveBeenCalledTimes(1);
    expect(read.mock.calls[0][0]).toBe(LOCAL.id);
  });

  it.each([
    { ...RUNNING, id: "other" }, { ...RUNNING, repository: "local/other" },
    { ...RUNNING, revision: 3 }, { ...RUNNING, window_id: "" }, { ...RUNNING, window_id: "  " }, LOCAL,
  ])("leaves a mismatched or early read unresolved %#", async (result) => {
    const activate = lostReply();
    vi.spyOn(client, "fetchGoal").mockResolvedValue(result);
    renderWithProviders(<Confirmation goal={LOCAL} />, { initialEntries: ["/approvals"] });
    await startAndLoseReply();
    await userEvent.click(screen.getByTestId("start-check"));
    await screen.findByTestId("start-check-notice");
    expect(screen.getByTestId("start-button")).toBeDisabled();
    expect(screen.getByTestId("location")).toHaveTextContent("/approvals");
    expect(activate).toHaveBeenCalledTimes(1);
  });

  it("can check again after a failed read without posting again", async () => {
    const activate = lostReply();
    vi.spyOn(client, "fetchGoal").mockRejectedValueOnce(new PlatformClientError(503, "busy")).mockResolvedValueOnce(RUNNING);
    renderWithProviders(<Confirmation goal={LOCAL} />);
    await startAndLoseReply();
    await userEvent.click(screen.getByTestId("start-check"));
    await screen.findByTestId("start-check-notice");
    expect(screen.getByTestId("start-button")).toBeDisabled();
    await userEvent.click(screen.getByTestId("start-check"));
    await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/?goal=goal-x"));
    expect(activate).toHaveBeenCalledTimes(1);
  });

  it("preserves the lost acknowledgement when the same card is reopened", async () => {
    const activate = lostReply();
    const view = renderWithProviders(<Confirmation goal={LOCAL} />, { initialEntries: ["/approvals"] });
    await startAndLoseReply();
    view.rerender(<div />);
    view.rerender(<Confirmation goal={LOCAL} />);
    await screen.findByTestId("start-pending");
    await screen.findByTestId("start-preflight");
    await userEvent.click(screen.getByTestId("start-button"));
    expect(activate).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("start-button")).toBeDisabled();
  });

  it("does not navigate on a late answer after switching goals", async () => {
    lostReply();
    let resolve!: (goal: PlatformGoal) => void;
    const answer = new Promise<PlatformGoal>((done) => { resolve = done; });
    vi.spyOn(client, "fetchGoal").mockReturnValue(answer);
    const view = renderWithProviders(<Confirmation goal={LOCAL} />, { initialEntries: ["/approvals"] });
    await startAndLoseReply();
    await userEvent.click(screen.getByTestId("start-check"));
    expect(screen.getByTestId("start-check")).toBeDisabled();
    view.rerender(<Confirmation goal={{ ...LOCAL, id: "another" }} />);
    await act(async () => { resolve(RUNNING); await answer; });
    expect(screen.getByTestId("location")).toHaveTextContent("/approvals");
    expect(screen.queryByTestId("start-pending")).not.toBeInTheDocument();
  });
});

it.each(["activation", "confirmed readback"] as const)("refreshes only the owning project after %s", async mode => {
  const queryClient = new QueryClient({ defaultOptions: {
    queries: { staleTime: Infinity, gcTime: Infinity, retry: false },
  } });
  const own = ["project-versions", LOCAL.repository];
  const other = ["project-versions", "local/other"];
  queryClient.setQueryData(own, { unfinished: ["planned"] });
  queryClient.setQueryData(other, { unfinished: [] });
  const activate = lostReply();
  if (mode === "activation") activate.mockResolvedValue({ id: "window-1" } as client.PlatformWindow);
  const read = vi.spyOn(client, "fetchGoal").mockResolvedValueOnce(LOCAL).mockResolvedValueOnce(RUNNING);
  const view = render(<QueryClientProvider client={queryClient}>
    <MemoryRouter initialEntries={["/approvals"]}><Confirmation goal={LOCAL} /></MemoryRouter>
  </QueryClientProvider>);
  try {
    await waitFor(() => expect(screen.getByTestId("start-button")).toBeEnabled());
    expect(queryClient.getQueryState(own)?.isInvalidated).toBe(false);
    await userEvent.click(screen.getByTestId("start-button"));
    if (mode === "confirmed readback") {
      await screen.findByTestId("start-pending");
      expect(queryClient.getQueryState(own)?.isInvalidated).toBe(false);
      await userEvent.click(screen.getByTestId("start-check"));
      await screen.findByTestId("start-check-notice");
      expect(queryClient.getQueryState(own)?.isInvalidated).toBe(false);
      await userEvent.click(screen.getByTestId("start-check"));
    }
    await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/?goal=goal-x"));
    expect(queryClient.getQueryState(own)?.isInvalidated).toBe(true);
    expect(queryClient.getQueryState(other)?.isInvalidated).toBe(false);
    expect(activate).toHaveBeenCalledTimes(1);
    expect(read).toHaveBeenCalledTimes(mode === "activation" ? 0 : 2);
  } finally {
    view.unmount();
    queryClient.clear();
  }
});
