import { test, expect, open, settle } from "./fixtures";

test("keeps mock Goal completion unverified and opens its exact Run evidence", async ({ appPage }) => {
  await open(appPage, "/?goal=goal-demo-platform");
  await settle(appPage);
  const turn = appPage.locator('[data-testid="thread-assistant-message"][data-message-id="task-demo-1"]');
  await expect(turn.getByTestId("thread-attempt-header")).toContainText("完成");
  // Reveal the step's checks and publication through the details summary.
  const details = appPage.getByTestId("goal-panel-disclosure");
  await expect(details).toHaveJSProperty("open", false);
  await details.locator("summary").click();
  await expect(details).toHaveJSProperty("open", true);
  const step = details.getByTestId("goal-panel-step-T001");
  await expect(step).toBeVisible();
  await expect(step).toContainText("尚未完成测试");
  // With no publication yet the panel says nothing about it rather than "none yet".
  await expect(step).not.toContainText("Draft PR");
  await open(appPage, "/runs?task=task-demo-1");
  await settle(appPage);
  const selected = appPage.getByRole("region", { name: "选中运行" });
  await expect(selected.getByTestId("run-overview-task-demo-1")).toBeVisible();
  await expect(selected.getByTestId("run-validation-task-demo-1")).toBeVisible();
  await expect(selected.getByText("功能已验证")).toHaveCount(0);
});

// This exercises the visible mock review flow. Real test execution is covered
// separately by the Task API / SQLite / Git acceptance probe, not this fixture.
test("reviews selected functional checks before explicit approval in the mock UI", async ({ appPage }) => {
  await open(appPage, "/");
  await settle(appPage);
  await appPage.evaluate(() => {
    window.sessionStorage.setItem("nerelan.goal-composer.draft.v1", JSON.stringify({
      objective: "Review functional checks before execution",
      repository: "dddd2024/Nerelan",
      executorKind: "deterministic_fixture",
      teamMode: false,
      bindingRef: "",
      autonomyHours: 2,
      operationId: "e2e-functional-validation-op-1",
      confirmed: false,
    }));
  });
  await appPage.reload();
  await appPage.getByRole("button", { name: "创建并审阅目标" }).click();
  await expect(appPage.getByTestId("approval-goal-detail")).toBeVisible();
  const goalId = new URL(appPage.url()).searchParams.get("goal");
  await appPage.getByTestId("approval-plan-button").click();
  await appPage.getByRole("button", { name: "编辑当前计划" }).click();
  await appPage.getByRole("button", { name: "添加任务 T001 功能检查" }).click();
  const directory = appPage.getByLabel("任务 T001 检查 1 目录");
  await directory.fill("../outside");
  await expect(appPage.getByRole("button", { name: "保存计划修改" })).toBeDisabled();
  await directory.fill(".");
  await appPage.getByRole("button", { name: "保存计划修改" }).click();
  await expect(appPage.getByTestId("approval-plan")).toContainText("功能检查：python_pytest（在 .）");
  await expect(appPage.getByTestId("start-card")).toBeVisible();
  await appPage.getByRole("button", { name: "编辑当前计划" }).click();
  await expect(directory).toHaveValue(".");
  await appPage.getByRole("button", { name: "移除任务 T001 检查 1" }).click();
  await appPage.getByRole("button", { name: "保存计划修改" }).click();
  await expect(appPage.getByTestId("plan-step-T001")).toContainText("没有选择功能检查");
  await expect(appPage.getByTestId("plan-step-T001")).not.toContainText("功能检查：python_pytest");
  await expect(appPage.getByTestId("start-preflight")).toContainText("检查通过");
  await appPage.getByTestId("start-button").click();
  await expect(appPage.getByTestId("goal-thread")).toBeVisible();
  expect(new URL(appPage.url()).searchParams.get("goal")).toBe(goalId);
});
