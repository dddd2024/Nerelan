import { StrictMode } from "react";

import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Link, Route, Routes, useLocation } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createGoalDraft, GoalDraftReceiptError, GoalStartOperationError, startGoal } from "@/lib/goal-start-operation";
import { fetchPlatformStatus } from "@/lib/platform-client";
import type { PlatformGoal } from "@/lib/platform-client";
import { HomePage } from "@/routes/home";
import { renderWithProviders } from "./test-utils";

vi.mock("@/lib/goal-start-operation", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/goal-start-operation")>(),
  createGoalDraft: vi.fn(),
  startGoal: vi.fn(),
}));
vi.mock("@/lib/platform-client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/platform-client")>();
  return { ...actual, fetchPlatformStatus: vi.fn(actual.fetchPlatformStatus) };
});

const submittedDraft = "整理合成桌面记录并建立草稿";
const newerDraft = "改为整理另一份合成桌面记录";
const draftStorage = "nerelan.goal-composer.draft.v1";
const create = vi.mocked(createGoalDraft);
const start = vi.mocked(startGoal);
const status = vi.mocked(fetchPlatformStatus);

function goal(id: string, objective: string): PlatformGoal {
  return {
    id, objective, title: objective, repository: "dddd2024/Nerelan",
    status: "DRAFT", revision: 1, spec_markdown: "", plan_markdown: "", tasks: [],
    acceptance_criteria: [], artifact_digest: "", executor_kind: "opencode",
    orchestration_mode: "sequential_team", binding_ref: "", window_id: "",
    created_at: "2026-12-15T05:00:00Z", updated_at: "2026-12-15T05:00:00Z",
    task_links: [],
  };
}

function pendingDraft(submit = create) {
  let resolve!: (value: PlatformGoal) => void;
  submit.mockReturnValueOnce(new Promise<PlatformGoal>((ok) => { resolve = ok; }));
  return (value: PlatformGoal) => act(async () => { resolve(value); });
}

function pendingFailure(submit = create) {
  let reject!: (reason: Error) => void;
  submit.mockReturnValueOnce(new Promise<PlatformGoal>((_, fail) => { reject = fail; }));
  return (error: Error) => act(async () => { reject(error); });
}

function Workspace() {
  const { pathname, search } = useLocation();
  return <>
    <nav><Link to="/">首页测试入口</Link><Link to="/tasks">任务测试入口</Link><Link to="/?goal=existing-synthetic">已有目标测试入口</Link></nav>
    <output data-testid="current-route">{pathname}{search}</output>
    <Routes>
      <Route path="/" element={<HomePage />} />
      <Route path="/tasks" element={<h1>另一个工作区</h1>} />
      <Route path="/approvals" element={<h1>草稿审阅</h1>} />
    </Routes>
  </>;
}

async function submitFirstDraft(strict = false) {
  const user = userEvent.setup();
  renderWithProviders(strict ? <StrictMode><Workspace /></StrictMode> : <Workspace />);
  await user.type(screen.getByLabelText("描述最终目标"), submittedDraft);
  await user.click(screen.getByRole("button", { name: "创建并审阅目标" }));
  await waitFor(() => expect(create).toHaveBeenCalledTimes(1));
  return user;
}

async function submitFirstDirectGoal() {
  status.mockResolvedValueOnce({ ...await fetchPlatformStatus(), desktop_assistants: { codex: "managed_login_ready" } });
  const user = userEvent.setup();
  renderWithProviders(<Workspace />);
  await user.type(screen.getByLabelText("描述最终目标"), submittedDraft);
  const submit = await screen.findByRole("button", { name: "开始，直接创建并启动单任务" });
  await waitFor(() => expect(submit).toBeEnabled());
  await user.click(submit);
  await waitFor(() => expect(start).toHaveBeenCalledTimes(1));
  expect(create).not.toHaveBeenCalled();
  return user;
}

describe("Home draft settlement and navigation", () => {
  beforeEach(() => sessionStorage.clear());
  afterEach(() => { sessionStorage.clear(); create.mockReset(); start.mockReset(); status.mockClear(); });

  it.each([newerDraft, submittedDraft])("keeps a newer edit after Home remounts: %s", async (editedDraft) => {
    const resolve = pendingDraft();
    const user = await submitFirstDraft();
    await user.click(screen.getByRole("link", { name: "任务测试入口" }));
    expect(screen.queryByTestId("platform-home")).not.toBeInTheDocument();
    await user.click(screen.getByRole("link", { name: "首页测试入口" }));
    const input = screen.getByLabelText("描述最终目标");
    await user.clear(input);
    await user.type(input, editedDraft);
    const before = sessionStorage.getItem(draftStorage);
    expect(before).toContain(editedDraft);

    await resolve(goal("goal-first", submittedDraft));

    expect(sessionStorage.getItem(draftStorage)).toBe(before);
    expect(screen.getByTestId("current-route")).toHaveTextContent(/^\/$/);
    await user.click(screen.getByRole("link", { name: "任务测试入口" }));
    await user.click(screen.getByRole("link", { name: "首页测试入口" }));
    expect(screen.getByLabelText("描述最终目标")).toHaveValue(editedDraft);
    expect(create).toHaveBeenCalledTimes(1);
  });

  it("clears the unchanged restored draft without resubmitting or navigating", async () => {
    const resolve = pendingDraft();
    const user = await submitFirstDraft();
    await user.click(screen.getByRole("link", { name: "任务测试入口" }));
    await user.click(screen.getByRole("link", { name: "首页测试入口" }));
    const input = screen.getByLabelText("描述最终目标");
    expect(input).toHaveValue(submittedDraft);
    const submit = screen.getByRole("button", { name: "创建并审阅目标" });
    expect(submit).toBeDisabled();
    await user.click(submit);
    expect(create).toHaveBeenCalledTimes(1);
    await resolve(goal("goal-first", submittedDraft));
    expect(screen.getByTestId("current-route")).toHaveTextContent(/^\/$/);
    expect(input).toHaveValue("");
    expect(sessionStorage.getItem(draftStorage)).toBeNull();
    expect(submit).toBeDisabled();
    expect(create).toHaveBeenCalledTimes(1);
  });

  it("does not replace a different goal selected on the same Home page", async () => {
    const resolve = pendingDraft();
    const user = await submitFirstDraft();
    await user.click(screen.getByRole("link", { name: "已有目标测试入口" }));
    expect(screen.getByTestId("current-route")).toHaveTextContent("/?goal=existing-synthetic");
    await resolve(goal("goal-first", submittedDraft));
    expect(screen.getByTestId("current-route")).toHaveTextContent("/?goal=existing-synthetic");
    expect(sessionStorage.getItem(draftStorage)).toBeNull();
    expect(create).toHaveBeenCalledTimes(1);
  });

  it("does not take over a different page after the submitted draft is saved", async () => {
    const resolve = pendingDraft();
    const user = await submitFirstDraft();
    await user.click(screen.getByRole("link", { name: "任务测试入口" }));
    await resolve(goal("goal-first", submittedDraft));

    expect(screen.getByRole("heading", { name: "另一个工作区" })).toBeVisible();
    expect(screen.getByTestId("current-route")).toHaveTextContent("/tasks");
    expect(sessionStorage.getItem(draftStorage)).toBeNull();
  });

  it("does not interrupt a newer edit while the same composer remains mounted", async () => {
    const resolve = pendingDraft();
    const user = await submitFirstDraft();
    const input = screen.getByLabelText("描述最终目标");
    await user.clear(input);
    await user.type(input, newerDraft);
    await resolve(goal("goal-first", submittedDraft));

    expect(screen.getByTestId("current-route")).toHaveTextContent(/^\/$/);
    expect(input).toBeVisible();
    expect(input).toHaveValue(newerDraft);
    expect(create).toHaveBeenCalledTimes(1);
  });

  it.each([false, true])("preserves direct-launch success semantics for the current edit (newer=%s)", async (edited) => {
    status.mockResolvedValueOnce({ ...await fetchPlatformStatus(), desktop_assistants: { codex: "managed_login_ready" } });
    const resolve = pendingDraft(start);
    const user = userEvent.setup();
    renderWithProviders(<Workspace />);
    const input = screen.getByLabelText("描述最终目标");
    await user.type(input, submittedDraft);
    const submit = await screen.findByRole("button", { name: "开始，直接创建并启动单任务" });
    await waitFor(() => expect(submit).toBeEnabled());
    await user.click(submit);
    await waitFor(() => expect(start).toHaveBeenCalledTimes(1));
    expect(create).not.toHaveBeenCalled();
    if (edited) {
      await user.clear(input);
      await user.type(input, newerDraft);
    }
    const before = sessionStorage.getItem(draftStorage);
    await resolve({ ...goal("goal-direct", submittedDraft), status: "RUNNING", executor_kind: "codex" });
    if (edited) {
      expect(screen.getByTestId("current-route")).toHaveTextContent(/^\/$/);
      expect(input).toHaveValue(newerDraft);
      expect(sessionStorage.getItem(draftStorage)).toBe(before);
    } else {
      expect(screen.getByTestId("current-route")).toHaveTextContent("/?goal=goal-direct");
      // Native auto-selection may persist an empty fresh draft. It must not
      // retain the submitted objective or operation identity.
      const remaining = sessionStorage.getItem(draftStorage);
      if (remaining) {
        expect(JSON.parse(remaining)).toMatchObject({ objective: "" });
        expect(JSON.parse(remaining).operationId).not.toBe(JSON.parse(before!).operationId);
      }
    }
    expect(start).toHaveBeenCalledTimes(1);
    expect(create).not.toHaveBeenCalled();
  });

  it("opens the exact review when the submitted draft is still the active one", async () => {
    const resolve = pendingDraft();
    await submitFirstDraft();
    await resolve(goal("goal-exact-synthetic", submittedDraft));
    expect(screen.getByRole("heading", { name: "草稿审阅" })).toBeVisible();
    expect(screen.getByTestId("current-route")).toHaveTextContent("/approvals?goal=goal-exact-synthetic");
    expect(sessionStorage.getItem(draftStorage)).toBeNull();
    expect(create).toHaveBeenCalledTimes(1);
  });

  it.each([newerDraft, submittedDraft])("does not show an older direct failure for a newer edit: %s", async (editedDraft) => {
    const reject = pendingFailure(start);
    const error = new GoalStartOperationError("goal_start_blocked", "goal-first/synthetic");
    const user = await submitFirstDirectGoal();
    const submittedOperationId = start.mock.calls[0][0].operationId;
    const input = screen.getByLabelText("描述最终目标");
    await user.clear(input);
    await user.type(input, editedDraft);
    const before = sessionStorage.getItem(draftStorage);
    expect(JSON.parse(before!).operationId).not.toBe(submittedOperationId);

    await reject(error);
    await waitFor(() => expect(screen.getByRole("button", { name: "开始，直接创建并启动单任务" })).toBeEnabled());

    expect(screen.queryByText(error.message)).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "前往目标详情处理" })).not.toBeInTheDocument();
    expect(screen.getByTestId("current-route")).toHaveTextContent(/^\/$/);
    expect(input).toHaveValue(editedDraft);
    expect(sessionStorage.getItem(draftStorage)).toBe(before);
    await user.click(screen.getByRole("link", { name: "任务测试入口" }));
    await user.click(screen.getByRole("link", { name: "首页测试入口" }));
    expect(screen.getByLabelText("描述最终目标")).toHaveValue(editedDraft);
    expect(sessionStorage.getItem(draftStorage)).toBe(before);
    expect(start).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["任务测试入口", false],
    ["已有目标测试入口", false],
    ["任务测试入口", true],
    ["已有目标测试入口", true],
  ] as const)("shows a rejection that arrives on the restored current draft (%s, StrictMode=%s)", async (away, strict) => {
    const reject = pendingFailure();
    const receiptError = new GoalDraftReceiptError(new TypeError("Failed to fetch"));
    const user = await submitFirstDraft(strict);
    const submitted = create.mock.calls[0][0];

    await user.click(screen.getByRole("link", { name: away }));
    expect(screen.queryByLabelText("描述最终目标")).not.toBeInTheDocument();
    await user.click(screen.getByRole("link", { name: "首页测试入口" }));
    const input = screen.getByLabelText("描述最终目标");
    const submit = screen.getByRole("button", { name: "创建并审阅目标" });
    expect(input).toHaveValue(submittedDraft);
    expect(submit).toBeDisabled();
    await user.click(submit);
    expect(create).toHaveBeenCalledTimes(1);
    const before = sessionStorage.getItem(draftStorage);

    await reject(receiptError);

    expect(await screen.findAllByText(receiptError.message)).toHaveLength(1);
    expect(input).toHaveValue(submittedDraft);
    expect(sessionStorage.getItem(draftStorage)).toBe(before);
    expect(create).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(submit).toBeEnabled());
    const resolveRetry = pendingDraft();
    await user.click(submit);
    await waitFor(() => expect(create).toHaveBeenCalledTimes(2));
    expect(create.mock.calls[1][0]).toEqual(submitted);
    expect(screen.queryByText(receiptError.message)).not.toBeInTheDocument();
    await resolveRetry(goal("goal-retried-synthetic", submittedDraft));
    expect(screen.getByTestId("current-route")).toHaveTextContent("/approvals?goal=goal-retried-synthetic");
  });

  it.each(["任务测试入口", "已有目标测试入口"])("does not replay a failure that already settled while the composer was hidden: %s", async (away) => {
    const reject = pendingFailure();
    const receiptError = new GoalDraftReceiptError(new TypeError("Failed to fetch"));
    const user = await submitFirstDraft();
    const before = sessionStorage.getItem(draftStorage);
    await user.click(screen.getByRole("link", { name: away }));
    expect(screen.queryByLabelText("描述最终目标")).not.toBeInTheDocument();
    await reject(receiptError);
    expect(screen.queryByText(receiptError.message)).not.toBeInTheDocument();
    await user.click(screen.getByRole("link", { name: "首页测试入口" }));
    expect(screen.getByLabelText("描述最终目标")).toHaveValue(submittedDraft);
    expect(sessionStorage.getItem(draftStorage)).toBe(before);
    await waitFor(() => expect(screen.getByRole("button", { name: "创建并审阅目标" })).toBeEnabled());
    expect(screen.queryByText(receiptError.message)).not.toBeInTheDocument();
    expect(create).toHaveBeenCalledTimes(1);
  });

  it("keeps the exact recovery link for the current direct failure and hides it after editing", async () => {
    const reject = pendingFailure(start);
    const error = new GoalStartOperationError("goal_start_blocked", "goal-first/synthetic");
    const user = await submitFirstDirectGoal();
    await reject(error);
    expect(await screen.findAllByText(error.message)).toHaveLength(1);
    const recovery = screen.getByRole("link", { name: "前往目标详情处理" });
    expect(recovery).toHaveAttribute("href", "/approvals?goal=goal-first%2Fsynthetic");
    const input = screen.getByLabelText("描述最终目标");
    expect(input).toHaveValue(submittedDraft);

    await user.type(input, "（新要求）");

    expect(screen.queryByText(error.message)).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "前往目标详情处理" })).not.toBeInTheDocument();
    expect(start).toHaveBeenCalledTimes(1);
  });

});
