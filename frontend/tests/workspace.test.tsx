import { describe, it, expect, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import * as taskClient from "@/lib/task-client";
import * as platformClient from "@/lib/platform-client";
import userEvent from "@testing-library/user-event";
import { renderWithProviders } from "./test-utils";
import { AppShell } from "@/components/app-shell";
import { Sidebar } from "@/components/sidebar";
import { ConversationPanel } from "@/components/conversation-panel";
import { NewTaskComposer } from "@/components/new-task-composer";
import { TaskInbox } from "@/components/task-inbox";
import { TaskDetail } from "@/components/task-detail";
import { Task } from "@/types";

const FIXTURE_TASK: Task = {
  id: "t1",
  title: "PR #114 provider-free closure",
  issueNumber: 114,
  state: "READY_FOR_HUMAN",
  riskTier: "R1",
  updatedAt: "2026-08-05T00:00:00Z",
  permissionProfile: "CONTROLLER_REVIEW",
  branch: "agent/platform-v1-codex-e2e-v1",
  activity: [
    {
      id: "e1",
      timestamp: "2026-08-05T10:00:00Z",
      type: "EXECUTOR_RUNNING",
      title: "Task execution started",
      description: "Starting task execution",
      expanded: false,
    },
  ],
  changes: [
    {
      path: "src/main.py",
      status: "modified",
      additions: 10,
      deletions: 3,
      diff: "@@ -1,3 +1,4 @@\n line\n-removed\n+added\n+added2\n",
    },
  ],
  evidence: [
    {
      id: "ev1",
      category: "tests",
      label: "pytest",
      value: "212 passed",
      status: "pass",
    },
  ],
  authorityStatus: "APPROVED",
  testStatus: "PASS",
  workflowStatus: "SUCCESS",
};

describe("OpenHands-style workspace shell", () => {
  it("app shell has sidebar + workspace + composer dock pattern", () => {
    renderWithProviders(
      <AppShell>
        <div data-testid="workspace-content">content</div>
      </AppShell>,
    );
    expect(screen.getByTestId("app-shell")).toBeInTheDocument();
    expect(screen.getByTestId("sidebar")).toBeInTheDocument();
    expect(screen.getByTestId("workspace-outlet")).toBeInTheDocument();
    expect(screen.getByTestId("workspace-content")).toBeInTheDocument();
  });

  it("sidebar is an icon rail with Nerelan identity and new task entry", () => {
    renderWithProviders(
      <Sidebar
        onNewTask={() => {}}
        onOpenConversationPanel={() => {}}
        onConversationPanelClose={() => {}}
        conversationPanelOpen={false}
      />,
    );
    expect(screen.getByTestId("sidebar")).toHaveAttribute(
      "data-agent-canvas-source",
      "v1.6.1",
    );
    expect(screen.getByTestId("sidebar")).toHaveAttribute(
      "data-presentation-boundary",
      "slot-adapter",
    );
    expect(screen.getByTestId("sidebar-logo")).toBeInTheDocument();
    expect(screen.getByLabelText("Nerelan")).toBeInTheDocument();
    expect(screen.getByTestId("new-goal-button")).toBeInTheDocument();
    expect(screen.getByLabelText("新建目标")).toBeInTheDocument();
    expect(screen.getByTestId("toggle-conversation-panel")).toBeInTheDocument();
    expect(screen.getByLabelText("打开搜索")).toBeInTheDocument();
  });

  it("sidebar has nav links for home and tasks", () => {
    renderWithProviders(
      <Sidebar
        onNewTask={() => {}}
        onOpenConversationPanel={() => {}}
        onConversationPanelClose={() => {}}
        conversationPanelOpen={false}
      />,
    );
    const homeLink = screen.getByTestId("sidebar-nav-首页");
    expect(homeLink).toHaveAttribute("href", "/");
    const tasksLink = screen.getByTestId("sidebar-nav-任务");
    expect(tasksLink).toHaveAttribute("href", "/tasks");
  });
});

describe("New Task composer with permission selector", () => {
  it("renders task input with permission selector adjacent", () => {
    renderWithProviders(<NewTaskComposer open={true} onClose={() => {}} />);
    expect(screen.getByTestId("new-task-composer")).toBeInTheDocument();
    expect(screen.getByLabelText("权限配置")).toBeInTheDocument();
  });

  it("permission selector shows 4 profiles", async () => {
    const user = userEvent.setup();
    renderWithProviders(<NewTaskComposer open={true} onClose={() => {}} />);
    const trigger = screen.getByLabelText("权限配置");
    expect(trigger).toHaveAttribute("aria-haspopup", "listbox");
    await user.click(trigger);
    expect(screen.getByTestId("permission-option-ASK_FOR_APPROVAL")).toBeInTheDocument();
    expect(screen.getByTestId("permission-option-CONTROLLER_REVIEW")).toBeInTheDocument();
    expect(screen.getByTestId("permission-option-OWNER_CONTROL")).toBeInTheDocument();
    expect(screen.getByTestId("permission-option-CUSTOM")).toBeInTheDocument();
  });

  it("permission selector triggers are keyboard accessible", async () => {
    const user = userEvent.setup();
    renderWithProviders(<NewTaskComposer open={true} onClose={() => {}} />);
    const trigger = screen.getByLabelText("权限配置");
    trigger.focus();
    expect(trigger).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(trigger).toHaveAttribute("aria-expanded", "true");
  });
});

describe("Task inbox (OpenHands HomeScreen adaptation)", () => {
  it("renders loading state", () => {
    renderWithProviders(
      <TaskInbox tasks={undefined} isLoading={true} isError={false} />,
    );
    expect(screen.getByTestId("loading-state")).toBeInTheDocument();
  });

  it("renders empty state with no tasks", () => {
    renderWithProviders(
      <TaskInbox tasks={[]} isLoading={false} isError={false} />,
    );
    expect(screen.getByTestId("empty-state")).toBeInTheDocument();
  });

  it("renders error state", () => {
    renderWithProviders(
      <TaskInbox
        tasks={undefined}
        isLoading={false}
        isError={true}
        error={new Error("fail")}
      />,
    );
    expect(screen.getByRole("alert")).toBeInTheDocument();
  });
});

describe("Task detail (centered work-thread adaptation)", () => {
  it("renders header with title, status dot, and badges", () => {
    renderWithProviders(<TaskDetail task={FIXTURE_TASK} isLoading={false} isError={false} />);
    expect(screen.getByTestId("task-detail")).toBeInTheDocument();
    expect(screen.getByTestId("desktop-work-thread")).toBeInTheDocument();
    expect(screen.getByTestId("task-settlement-card-what")).toHaveTextContent("等待审查");
    expect(screen.getByText("等待人工审查").parentElement).toHaveClass("text-ra-status-warning");
  });

  it("renders output-first work thread and mounts changes only when selected", async () => {
    const user = userEvent.setup();
    renderWithProviders(<TaskDetail task={FIXTURE_TASK} isLoading={false} isError={false} />);
    expect(screen.getByTestId("desktop-work-thread")).toBeInTheDocument();
    expect(screen.getByTestId("task-thread-summary")).toBeInTheDocument();
    expect(screen.getByTestId("activity-stream")).toBeInTheDocument();
    expect(screen.queryByTestId("changes-panel")).not.toBeInTheDocument();
    await user.click(screen.getByTestId("right-tab-changes"));
    expect(screen.getByTestId("changes-panel")).toBeInTheDocument();
    expect(screen.queryByTestId("activity-stream")).not.toBeInTheDocument();
    expect(screen.getByTestId("right-panel-content")).toHaveAttribute("data-active-pane", "changes");
    await user.click(screen.getByTestId("desktop-pane-activity"));
    expect(screen.getByTestId("task-thread-summary")).toBeInTheDocument();
  });

  it("keeps a single pending stop confirmation across desktop tab changes", async () => {
    const user = userEvent.setup();
    let finish!: (value: Awaited<ReturnType<typeof platformClient.stopLocalTask>>) => void;
    const stop = vi.spyOn(platformClient, "stopLocalTask").mockImplementation(() => new Promise(resolve => { finish = resolve; }));
    try {
      renderWithProviders(<TaskDetail task={{...FIXTURE_TASK, state: "RUNNING", desktopStop: "available"}} isLoading={false} isError={false} />);
      await user.click(screen.getByRole("button",{name:"停止并保留改动"}));
      await user.click(screen.getByRole("button",{name:"确认停止"}));
      await waitFor(() => expect(stop).toHaveBeenCalledTimes(1));
      await user.click(screen.getByTestId("right-tab-evidence"));
      await user.click(screen.getByTestId("desktop-pane-activity"));
      expect(screen.getByText(/正在停止助手/)).toBeVisible();
      expect(screen.queryByRole("button",{name:"停止并保留改动"})).toBeNull();
      expect(stop).toHaveBeenCalledTimes(1);
      finish(undefined);
      await waitFor(() => expect(screen.getByText(/正在停止助手/)).toBeVisible());
    } finally { stop.mockRestore(); }
  });

  it("renders evidence tab with collapsible items", async () => {
    const user = userEvent.setup();
    renderWithProviders(<TaskDetail task={FIXTURE_TASK} isLoading={false} isError={false} />);
    const evidenceTab = screen.getByTestId("right-tab-evidence");
    await user.click(evidenceTab);
    expect(screen.getByTestId("evidence-panel")).toBeInTheDocument();
  });

  it("supports keyboard entry into the active panel", async () => {
    const user = userEvent.setup();
    renderWithProviders(<TaskDetail task={FIXTURE_TASK} isLoading={false} isError={false} />);
    const active = screen.getByTestId("desktop-pane-activity");
    active.focus();
    await user.keyboard("{ArrowRight}");
    expect(screen.getByTestId("right-tab-changes")).toHaveFocus();
    expect(screen.getByTestId("right-tab-changes")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("changes-panel")).toBeInTheDocument();
  });
});

describe("Conversation panel (OpenHands task list overlay)", () => {
  it("renders as overlay panel", () => {
    renderWithProviders(<ConversationPanel open={true} onClose={() => {}} />);
    expect(screen.getByTestId("conversation-panel")).toBeInTheDocument();
  });
});

describe("Desktop task review", () => {
  const pr: NonNullable<Task["draftPr"]> = {
    number: 732, url: "https://github.com/owner/demo/pull/732", baseSha: "", headSha: "d".repeat(40),
    title: "Review", draft: true, state: "open",
  };
  function review(overrides: Partial<Task>) {
    renderWithProviders(<TaskDetail task={{ ...FIXTURE_TASK, repository: "owner/demo", ...overrides }}
      isLoading={false} isError={false} />);
    return userEvent.setup();
  }

  it("opens only the first ordinary failure and keeps valid raw rejection inspectable", async () => {
    const user = review({ evidence: [
      { id: "diag", category: "ModelReviewInvalidOutput", label: "bad", status: "fail", value: "" },
      { id: "wait", category: "queue", label: "waiting", status: "pending", value: "" },
      { id: "review", category: "ModelReview", label: "审查意见", status: "fail", value: "REJECT", rawJson: "valid rejection" },
      { id: "later", category: "tests", label: "pytest", status: "fail", value: "failed" },
    ] });
    await user.click(screen.getByTestId("right-tab-evidence"));
    const buttons = screen.getByTestId("evidence-panel").querySelectorAll("button");
    expect(buttons[0]).toHaveAttribute("aria-expanded", "false");
    expect(buttons[1]).toHaveAttribute("aria-expanded", "false");
    const group = screen.getByRole("button", { name: /^ModelReview\s/ });
    expect(group).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("button", { name: /tests/ })).toHaveAttribute("aria-expanded", "false");
    group.focus();
    await user.keyboard("{Enter}");
    expect(group).toHaveAttribute("aria-expanded", "false");
    await user.keyboard("{Enter}{Tab}{Enter}");
    expect(screen.getByTestId("evidence-raw-review")).toHaveTextContent("valid rejection");
  });

  it.each(["https://github.com/other/demo/pull/732", "https://github.com/owner/demo/pull/123",
    "https://example.org/owner/demo/pull/732", "https://name@github.com/owner/demo/pull/732"])(
    "does not derive a Files changed link from %s", async url => {
      const user = review({ draftPr: { ...pr, url }, changes: [{ ...FIXTURE_TASK.changes[0], diff: "" }] });
      await user.click(screen.getByTestId("right-tab-changes"));
      expect(screen.queryByRole("link", { name: "在 GitHub 查看差异" })).toBeNull();
    });

  it("previews the original server index after filtering the list", async () => {
    const path = "src/file10.py";
    const preview = vi.spyOn(taskClient, "fetchFilePreview").mockResolvedValue({
      task_id: "t1", path, diff: FIXTURE_TASK.changes[0].diff, source: "workspace", reason: "",
    });
    try {
      const user = review({ changes: Array.from({ length: 12 }, (_, i) => ({
        ...FIXTURE_TASK.changes[0], path: "src/file" + i + ".py", diff: "",
      })) });
      await user.click(screen.getByTestId("right-tab-changes"));
      await user.type(screen.getByRole("searchbox"), "FILE10");
      expect(preview).not.toHaveBeenCalled();
      await user.click(screen.getByTestId("changes-file-" + path));
      expect(await screen.findByTestId("diff-viewer")).toBeVisible();
      expect(preview).toHaveBeenCalledWith("t1", 10, path, expect.any(AbortSignal));
    } finally {
      preview.mockRestore();
    }
  });

  it("keeps the filter and expanded inline diff across keyboard tab changes", async () => {
    const user = review({ draftPr: pr, changes: Array.from({ length: 12 }, (_, i) => ({
      ...FIXTURE_TASK.changes[0], path: "src/file" + i + ".py",
    })) });
    const tab = screen.getByTestId("right-tab-changes");
    await user.click(tab);
    expect(screen.queryByRole("link", { name: "在 GitHub 查看差异" })).toBeNull();
    await user.type(screen.getByRole("searchbox"), "FILE10");
    expect(screen.getAllByTestId(/^changes-file-/)).toHaveLength(1);
    await user.click(screen.getByTestId("changes-file-src/file10.py"));
    tab.focus();
    await user.keyboard("{ArrowRight}");
    expect(screen.queryByTestId("diff-viewer")).toBeNull();
    await user.keyboard("{ArrowLeft}");
    expect(screen.getByRole("searchbox")).toHaveValue("FILE10");
    expect(screen.getByTestId("diff-viewer")).toBeVisible();
  });

  it("does not promote a raw PASS without proof to a passing PR result", () => {
    review({ draftPr: pr });
    expect(screen.getByTestId("task-settlement-card-verification")).toHaveTextContent("功能尚未验证");
    expect(screen.queryByText("检查通过")).not.toBeInTheDocument();
  });

  it.each(["", "e".repeat(40), "d".repeat(40)])("binds passing proof to the recorded PR head %s", headSha => {
    review({ draftPr: { ...pr, headSha }, executor: "opencode", validationCommandId: "approved_functional_checks",
      validationExitCode: 0, functionalValidation: {
        status: "VERIFIED", verified: true, contract_digest: "a".repeat(64), result_digest: "b".repeat(64),
        base_commit: "c".repeat(40), head: pr.headSha, tree: "e".repeat(40), run_id: "run-bound", lease_epoch: 2,
        checks: [{ profile_id: "python_pytest", working_directory: ".", exit_code: 0, timed_out: false,
          duration_ms: 42, output_digest: "f".repeat(64), output_bytes: 128, output_truncated: false,
          test_report: { format: "junit", tests: 3, passed: 2, failed: 0, skipped: 1, accepted: true } }],
      } });
    if (headSha === pr.headSha) {
      expect(screen.getByText("功能已验证")).toBeVisible();
    } else {
      expect(screen.getByTestId("task-settlement-card-verification")).toHaveTextContent("测试未与此 PR 版本核对");
      expect(screen.queryByText("功能已验证")).not.toBeVisible();
      expect(screen.getByText("旧版本测试")).toBeVisible();
    }
  });
});
