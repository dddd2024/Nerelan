import { afterEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithProviders } from "./test-utils";
import { ApprovalsPage } from "@/routes/approvals";
import { StartCard } from "@/components/start-card";
import { GoalReviewEditor } from "@/components/goal-review-editor";
import * as projects from "@/lib/project-client";
import * as client from "@/lib/platform-client";
import { PlatformClientError, type PlatformGoal } from "@/lib/platform-client";

const SAMPLE_GOAL: PlatformGoal = {
  id: "goal-focused",
  title: "检查 Projects 文件夹结构",
  objective: "检查 Projects 文件夹结构",
  repository: "local/Projects-7a7e1d67808e",
  status: "PLANNED",
  revision: 1,
  spec_markdown: "",
  plan_markdown: "# Plan",
  tasks: [{ id: "T001", title: "扫描目录", dependencies: [] }],
  acceptance_criteria: ["输出清单"],
  artifact_digest: "abc",
  executor_kind: "codex",
  orchestration_mode: "single",
  binding_ref: "",
  window_id: "",
  created_at: "2026-12-21T00:00:00Z",
  updated_at: "2026-12-21T00:00:00Z",
};

const OTHER_GOAL: PlatformGoal = {
  ...SAMPLE_GOAL,
  id: "goal-other",
  title: "另一个无关的待处理目标",
  objective: "无关目标描述",
};

afterEach(() => {
  vi.restoreAllMocks();
});

describe("approval slimming and non-git start card", () => {
  it("hides unrelated pending list when deep-linked, removes verbose subtitle, deduplicates title/objective, and cleans project name", async () => {
    vi.spyOn(client, "fetchGoals").mockResolvedValue([SAMPLE_GOAL, OTHER_GOAL]);
    vi.spyOn(client, "fetchGoal").mockResolvedValue(SAMPLE_GOAL);
    vi.spyOn(client, "fetchOwnerWindowCard").mockResolvedValue({
      preset: "once",
      confirmation: "ui",
      presets: { once: { label: "只做这一次", hours: 2, max_concurrent: 1, max_retries: 0, max_token_units: 0 } },
      request: { goal_ids: [SAMPLE_GOAL.id], hours: 2, max_tasks: 1, max_concurrent: 1, max_retries: 0, once: true, capabilities: ["execute_task"], max_token_units: 0, max_cost_micro_units: 0 },
    });
    vi.spyOn(client, "preflightOwnerWindow").mockResolvedValue({
      ok: true,
      checks: [{ check: "goals", ok: true, reason: "", detail: "" }],
      preview: [],
      warnings: [{ warning: "stale_claims_retired", detail: "3 expired claims of closed windows no longer hold admission" }],
      scope: { repository: SAMPLE_GOAL.repository, base_sha: "", pool: [], pool_skipped: [], goals: [{ id: SAMPLE_GOAL.id, revision: 1, objective: SAMPLE_GOAL.objective, mode: "single", tasks: [{ id: "T001", title: "扫描目录" }] }], envelope: {}, paid_api: "excluded" },
      card_digest: "d".repeat(64),
      confirmation: "ui",
    });

    renderWithProviders(<ApprovalsPage />, { initialEntries: ["/approvals?goal=goal-focused"] });

    expect(await screen.findByTestId("approval-goal-detail")).toBeInTheDocument();
    // No unrelated pending sidebar list
    expect(screen.queryByTestId("approval-pending-list")).not.toBeInTheDocument();
    expect(screen.queryByText("另一个无关的待处理目标")).not.toBeInTheDocument();
    // No verbose subtitle
    expect(screen.queryByText(/先看要做什么、怎样检查和允许哪些操作/)).not.toBeInTheDocument();
    // Title and identical objective shown only once
    expect(screen.getAllByText("检查 Projects 文件夹结构")).toHaveLength(1);
    // Clean project name without local/ prefix or hash suffix
    const summary = screen.getByTestId("approval-compact-summary");
    expect(summary).toHaveTextContent("Codex · 默认模型 · Projects");
    expect(summary).not.toHaveTextContent("local/");
    expect(summary).not.toHaveTextContent("7a7e1d67808e");
    // Raw English expired claims detail is tucked inside a closed <details>
    const staleWarning = await screen.findByTestId("start-warning-stale-claims");
    expect(staleWarning).not.toHaveAttribute("open");
    expect(staleWarning.tagName).toBe("DETAILS");
  });

  it("maps functional_git_observation_failed to readable Chinese in StartCard with raw code collapsed", async () => {
    vi.spyOn(client, "fetchOwnerWindowCard").mockRejectedValue(
      new PlatformClientError(409, "functional_git_observation_failed"),
    );
    renderWithProviders(<StartCard goal={SAMPLE_GOAL} />);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("无法读取该项目 Git 状态");
    const details = alert.querySelector("details")!;
    expect(details).toBeTruthy();
    expect(details).not.toHaveAttribute("open");
    expect(details).toHaveTextContent("functional_git_observation_failed");
  });

  it("defaults orchestration_mode to single when switching executor in GoalReviewEditor", async () => {
    const user = userEvent.setup();
    renderWithProviders(
      <GoalReviewEditor
        goal={{ ...SAMPLE_GOAL, executor_kind: "deterministic_fixture", orchestration_mode: "single" }}
        busy={false}
        onEditingChange={vi.fn()}
        onConfigurationReady={vi.fn()}
        onSaveConfiguration={vi.fn()}
        onSavePlan={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("button", { name: "编辑目标配置" }));
    await user.selectOptions(screen.getByLabelText("目标执行器"), "opencode");
    await waitFor(() => {
      expect(screen.getByLabelText("目标协作方式")).toHaveValue("single");
    });
  });
});

it("lets a desktop user read and edit a single draft without offering activation", async () => {
  const goal = { ...SAMPLE_GOAL, status: "DRAFT" as const, tasks: [], binding_ref: "codex-auto-test" };
  vi.spyOn(client, "fetchGoals").mockResolvedValue([goal]);
  vi.spyOn(client, "fetchGoal").mockResolvedValue(goal);
  vi.spyOn(projects, "fetchProjectCatalog").mockResolvedValue({ canChooseLocal: true, projects: [
    { repository: goal.repository, repoDir: "D:/Projects", defaultBranch: "main", mode: "local" },
  ] });
  const activation = vi.spyOn(client, "fetchOwnerWindowCard");
  const user = userEvent.setup();
  renderWithProviders(<ApprovalsPage />, { initialEntries: ["/approvals?goal=goal-focused"] });
  expect(await screen.findByText("草稿已保存")).toBeInTheDocument();
  expect(screen.getByText("尚未执行")).toBeInTheDocument();
  expect(screen.getAllByText(goal.objective)).toHaveLength(1);
  await user.click(screen.getByRole("button", { name: "编辑需求" }));
  expect(screen.getByLabelText("需求内容")).toHaveValue(goal.objective);
  const settings = screen.getByText(/助手与项目设置/);
  expect(settings.closest("details")).not.toHaveAttribute("open");
  expect(screen.queryByTestId("approval-plan-button")).toBeNull();
  await user.click(settings);
  expect(settings.closest("details")).toHaveAttribute("open");
  expect(screen.getByLabelText("目标执行器")).toHaveValue("codex");
  await user.click(screen.getByRole("button", { name: "取消编辑" }));
  expect(screen.getByTestId("approval-plan-button")).toBeInTheDocument();
  expect(activation).not.toHaveBeenCalled();
});
