import { describe, it, expect } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithProviders } from "./test-utils";
import { AppShell } from "@/components/app-shell";
import { NewTaskComposer } from "@/components/new-task-composer";
import { TaskDetail } from "@/components/task-detail";
import { Sidebar } from "@/components/sidebar";
import type { Task } from "@/types";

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

const FIXTURE_TASK_CUSTOM: Task = {
  ...FIXTURE_TASK,
  id: "t2",
  permissionProfile: "CUSTOM",
};

function mockMatchMedia(matchesDesktop: boolean) {
  const impl = (query: string) => ({
    matches: matchesDesktop
      ? /min-width: 1024px/.test(query)
      : /max-width: 639px/.test(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  });
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  (window as any).matchMedia = impl;
}

function renderShell(initialEntry = "/") {
  return renderWithProviders(
    <AppShell>
      <div data-testid="workspace-content">content</div>
    </AppShell>,
    { initialEntries: [initialEntry] },
  );
}

describe("sidebar collapse/expand — Nerelan desktop contract", () => {
  it("starts expanded for ordinary desktop use", () => {
    mockMatchMedia(true);
    renderWithProviders(
      <Sidebar
        onNewTask={() => {}}
        onOpenConversationPanel={() => {}}
        onConversationPanelClose={() => {}}
        conversationPanelOpen={false}
      />,
    );

    const sidebar = screen.getByTestId("sidebar");
    expect(sidebar).toHaveAttribute("data-collapsed", "false");
    expect(sidebar).toHaveClass("sidebar-expanded");
    // #475: the expanded brand surface is the approved F1.1 wordmark, not text.
    expect(screen.getByTestId("sidebar-logo")).toHaveAccessibleName("Nerelan");
    expect(screen.getByTestId("nerelan-wordmark")).toBeInTheDocument();
    expect(screen.getByTestId("sidebar-collapse-toggle")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("collapses and can expand again by pointer or keyboard", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    renderWithProviders(
      <Sidebar
        onNewTask={() => {}}
        onOpenConversationPanel={() => {}}
        onConversationPanelClose={() => {}}
        conversationPanelOpen={false}
      />,
    );

    const toggle = screen.getByTestId("sidebar-collapse-toggle");
    await user.click(toggle);

    expect(screen.getByTestId("sidebar")).toHaveAttribute(
      "data-collapsed",
      "true",
    );
    expect(screen.getByTestId("sidebar")).toHaveClass("sidebar-collapsed");
    expect(toggle).toHaveAttribute("aria-pressed", "false");

    toggle.focus();
    await user.keyboard("{Enter}");

    expect(screen.getByTestId("sidebar")).toHaveAttribute(
      "data-collapsed",
      "false",
    );
    expect(screen.getByTestId("sidebar")).toHaveClass("sidebar-expanded");
    expect(toggle).toHaveAttribute("aria-pressed", "true");
  });
});

describe("conversation panel stability", () => {
  it("stays open after its toggle changes AppShell state", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    renderShell("/tasks");

    await user.click(screen.getByTestId("toggle-conversation-panel"));

    expect(await screen.findByTestId("conversation-panel")).toBeInTheDocument();
  });

  it("closes when desktop navigation changes route", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    renderShell("/tasks");

    await user.click(screen.getByTestId("toggle-conversation-panel"));
    expect(await screen.findByTestId("conversation-panel")).toBeInTheDocument();
    await user.click(screen.getByTestId("sidebar-nav-首页"));

    expect(screen.queryByTestId("conversation-panel")).not.toBeInTheDocument();
  });
});

describe("accessible mobile drawer", () => {
  it("remains open after the trigger state update", async () => {
    mockMatchMedia(false);
    const user = userEvent.setup();
    renderShell();

    const trigger = screen.getByTestId("mobile-menu-button");
    await user.click(trigger);

    expect(trigger).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("mobile-drawer")).toHaveAttribute(
      "aria-hidden",
      "false",
    );
    expect(screen.getByTestId("mobile-drawer-close")).toHaveFocus();
    expect(document.body.style.overflow).toBe("hidden");
  });

  it("removes background content from the focus order while open", async () => {
    mockMatchMedia(false);
    const user = userEvent.setup();
    renderShell();

    await user.click(screen.getByTestId("mobile-menu-button"));

    expect(screen.getByTestId("mobile-menu-bar")).toHaveAttribute("inert");
    expect(screen.getByTestId("app-shell-workspace")).toHaveAttribute("inert");
    expect(screen.getByTestId("app-shell-workspace")).toHaveAttribute(
      "aria-hidden",
      "true",
    );
  });

  it("closes on Escape, restores scrolling and returns focus", async () => {
    mockMatchMedia(false);
    const user = userEvent.setup();
    renderShell();

    const trigger = screen.getByTestId("mobile-menu-button");
    await user.click(trigger);
    await user.keyboard("{Escape}");

    expect(trigger).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByTestId("mobile-drawer")).toHaveAttribute(
      "aria-hidden",
      "true",
    );
    expect(document.body.style.overflow).toBe("");
    expect(trigger).toHaveFocus();
  });

  it("closes through the backdrop and SPA navigation", async () => {
    mockMatchMedia(false);
    const user = userEvent.setup();
    renderShell();

    const trigger = screen.getByTestId("mobile-menu-button");
    await user.click(trigger);
    await user.click(screen.getByTestId("mobile-drawer-backdrop"));
    expect(trigger).toHaveAttribute("aria-expanded", "false");

    await user.click(trigger);
    await user.click(screen.getByTestId("mobile-nav-任务"));
    expect(trigger).toHaveAttribute("aria-expanded", "false");
  });
});

describe("New Task composer — CUSTOM policy persistence", () => {
  it("selects CUSTOM and opens the editor", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    renderWithProviders(<NewTaskComposer open={true} onClose={() => {}} />);

    await user.click(screen.getByTestId("permission-mode-composer"));
    await user.click(screen.getByTestId("permission-option-CUSTOM"));

    expect(await screen.findByTestId("custom-policy-editor")).toBeInTheDocument();
  });

  it("persists edited policy data into the authorization summary", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    renderWithProviders(<NewTaskComposer open={true} onClose={() => {}} />);

    await user.click(screen.getByTestId("permission-mode-composer"));
    await user.click(screen.getByTestId("permission-option-CUSTOM"));
    const editor = await screen.findByTestId("custom-policy-editor");
    const mergeReposInput = screen.getByTestId("merge-allowed-repos");
    await user.clear(mergeReposInput);
    await user.type(mergeReposInput, "myorg/myrepo");
    await user.click(
      within(editor).getByRole("button", { name: "关闭编辑器" }),
    );

    expect(screen.queryByTestId("custom-policy-editor")).not.toBeInTheDocument();
    expect(screen.getByTestId("authorization-summary-text")).toHaveTextContent(
      "myorg/myrepo",
    );
  });
});

describe("Task detail — policy editor reachability", () => {
  it.each([FIXTURE_TASK, FIXTURE_TASK_CUSTOM])(
    "opens the editor for profile $permissionProfile",
    async (task) => {
      mockMatchMedia(true);
      const user = userEvent.setup();
      renderWithProviders(
        <TaskDetail task={task} isLoading={false} isError={false} />,
      );

      await user.click(screen.getByRole("tab", { name: "授权" }));
      await user.click(within(screen.getByRole("tabpanel")).getByRole("button", { name: "编辑权限" }));

      expect(
        await screen.findByTestId("custom-policy-editor"),
      ).toBeInTheDocument();
    },
  );
});

describe("Task detail — accessible one-pane workspace", () => {
  it("has one keyboard tab stop and wraps navigation", async () => {
    const user = userEvent.setup();
    renderWithProviders(<TaskDetail task={FIXTURE_TASK} isLoading={false} isError={false} />);
    const rail = within(screen.getByRole("tablist", { name: "任务工作区" }));
    const changes = rail.getByRole("tab", { name: "改动" });
    const authorization = rail.getByRole("tab", { name: "授权" });
    changes.focus();
    await user.keyboard("{ArrowLeft}");
    await waitFor(() => expect(authorization).toHaveFocus());
    expect(authorization).toHaveAttribute("aria-selected", "true");
    expect(rail.getAllByRole("tab", { selected: true })).toEqual([authorization]);
    expect(rail.getAllByRole("tab").filter((item) => item.tabIndex === 0)).toEqual([authorization]);
    await user.keyboard("{ArrowRight}");
    await waitFor(() => expect(changes).toHaveFocus());
  });

  it("starts a running task in its execution record rather than a hidden diff", () => {
    renderWithProviders(<TaskDetail task={{ ...FIXTURE_TASK, state: "RUNNING" }} isLoading={false} isError={false} />);
    expect(screen.getByRole("tab", { name: "执行记录", selected: true })).toBeVisible();
    expect(within(screen.getByRole("tabpanel")).getByTestId("activity-stream")).toBeVisible();
    expect(screen.getByTestId("changes-panel")).not.toBeVisible();
  });

  it("allows narrow ready tasks to open a file and switch panes without losing the selection", async () => {
    mockMatchMedia(false);
    const user = userEvent.setup();
    renderWithProviders(<TaskDetail task={FIXTURE_TASK} isLoading={false} isError={false} />);
    const file = () => within(screen.getByRole("tabpanel")).getByTestId("changes-file-src/main.py");
    expect(file()).toHaveAttribute("aria-expanded", "true");
    await user.click(file());
    expect(file()).toHaveAttribute("aria-expanded", "false");
    await user.click(screen.getByRole("tab", { name: "执行记录" }));
    expect(within(screen.getByRole("tabpanel")).getByTestId("activity-stream")).toBeVisible();
    await user.click(screen.getByRole("tab", { name: "改动" }));
    expect(file()).toHaveAttribute("aria-expanded", "false");
  });
});
