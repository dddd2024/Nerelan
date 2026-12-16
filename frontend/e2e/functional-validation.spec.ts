import { test, expect, open, settle } from "./fixtures";

test("keeps mock Goal completion unverified and opens its exact Run evidence", async ({ appPage }) => {
  await open(appPage, "/?goal=goal-demo-platform");
  await settle(appPage);
  const turn = appPage.locator('[data-testid="thread-assistant-message"][data-message-id="task-demo-1"]');
  await expect(turn.getByTestId("thread-attempt-header")).toContainText("完成");
  if (await appPage.evaluate(() => window.innerWidth >= 1024)) {
    const details = appPage.getByTestId("goal-delivery-details");
    const toggle = details.locator("summary");
    const step = details.getByTestId("goal-panel-step-T001");
    await expect(appPage.getByTestId("goal-state-label")).toHaveText("进行中");
    await expect(details).not.toHaveAttribute("open", "");
    await expect(step).toBeHidden();
    await toggle.focus();
    await toggle.press("Enter");
    await expect(toggle).toBeFocused();
    await expect(step).toBeVisible();
    await expect(step).toContainText("尚未完成测试");
    await expect(step).not.toContainText("Draft PR");
    await expect(details.getByTestId("goal-panel-files")
      .getByTitle("reverse_agent/platform_v1/task_execution.py（查看改动）", { exact: true })).toHaveAttribute("href", "/tasks/task-demo-1");
    await toggle.press("Enter");
    await expect(step).toBeHidden();
    await expect(toggle).toBeFocused();
    await toggle.press("Enter");
    await step.getByRole("link", { name: "查看这一步的运行" }).click();
    await expect(appPage).toHaveURL(/\/runs\?task=task-demo-1$/);
  } else {
    await open(appPage, "/runs?task=task-demo-1");
  }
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
  await appPage.getByLabel("描述最终目标").fill("Review functional checks before execution");
  await appPage.locator("[aria-controls=\"goal-composer-advanced\"]").click();
  await appPage.getByLabel("执行模式").selectOption("deterministic_fixture");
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
