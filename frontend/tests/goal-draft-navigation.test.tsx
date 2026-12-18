
import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Link, Route, Routes, useLocation } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createGoalDraft } from "@/lib/goal-start-operation";
import type { PlatformGoal } from "@/lib/platform-client";
import { HomePage } from "@/routes/home";
import { renderWithProviders } from "./test-utils";

vi.mock("@/lib/goal-start-operation", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/goal-start-operation")>(),
  createGoalDraft: vi.fn(),
}));

const submittedDraft = "整理合成桌面记录并建立草稿";
const newerDraft = "改为整理另一份合成桌面记录";
const draftStorage = "nerelan.goal-composer.draft.v1";
const create = vi.mocked(createGoalDraft);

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

function pendingDraft() {
  let resolve!: (value: PlatformGoal) => void;
  create.mockReturnValueOnce(new Promise<PlatformGoal>((ok) => { resolve = ok; }));
  return (value: PlatformGoal) => act(async () => { resolve(value); });
}

function Workspace() {
  const { pathname, search } = useLocation();
  return <>
    <nav><Link to="/">首页测试入口</Link><Link to="/tasks">任务测试入口</Link></nav>
    <output data-testid="current-route">{pathname}{search}</output>
    <Routes>
      <Route path="/" element={<HomePage />} />
      <Route path="/tasks" element={<h1>另一个工作区</h1>} />
      <Route path="/approvals" element={<h1>草稿审阅</h1>} />
    </Routes>
  </>;
}

async function submitFirstDraft() {
  const user = userEvent.setup();
  renderWithProviders(<Workspace />);
  await user.type(screen.getByLabelText("描述最终目标"), submittedDraft);
  await user.click(screen.getByRole("button", { name: "创建并审阅目标" }));
  await waitFor(() => expect(create).toHaveBeenCalledTimes(1));
  return user;
}

describe("Home draft success and navigation", () => {
  beforeEach(() => sessionStorage.clear());
  afterEach(() => { sessionStorage.clear(); create.mockReset(); });

  it("keeps a newer draft edited after Home remounts when the old save arrives", async () => {
    const resolve = pendingDraft();
    const user = await submitFirstDraft();
    await user.click(screen.getByRole("link", { name: "任务测试入口" }));
    expect(screen.queryByTestId("platform-home")).not.toBeInTheDocument();
    await user.click(screen.getByRole("link", { name: "首页测试入口" }));
    const input = screen.getByLabelText("描述最终目标");
    await user.clear(input);
    await user.type(input, newerDraft);
    const before = sessionStorage.getItem(draftStorage);
    expect(before).toContain(newerDraft);

    await resolve(goal("goal-first", submittedDraft));

    expect(sessionStorage.getItem(draftStorage)).toBe(before);
    expect(screen.getByTestId("current-route")).toHaveTextContent(/^\/$/);
    await user.click(screen.getByRole("link", { name: "任务测试入口" }));
    await user.click(screen.getByRole("link", { name: "首页测试入口" }));
    expect(screen.getByLabelText("描述最终目标")).toHaveValue(newerDraft);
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

  it("opens the exact review when the submitted draft is still the active one", async () => {
    const resolve = pendingDraft();
    await submitFirstDraft();
    await resolve(goal("goal-exact-synthetic", submittedDraft));
    expect(screen.getByRole("heading", { name: "草稿审阅" })).toBeVisible();
    expect(screen.getByTestId("current-route")).toHaveTextContent("/approvals?goal=goal-exact-synthetic");
    expect(sessionStorage.getItem(draftStorage)).toBeNull();
    expect(create).toHaveBeenCalledTimes(1);
  });
});
