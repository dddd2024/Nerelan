import { type Page } from "@playwright/test";
import { test, expect, open, settle } from "./fixtures";

const GOAL_TITLE = "在文件列表中按名称搜索，清空后恢复全部文件";
// Cancellation uses the fixture's separate queued Run. The new default Goal
// intentionally has one bounded Task, matching the actual Goal planner.
const QUEUED_TASK_ID = "task-demo-queued";

async function navigateFromShell(page: Page, destination: "首页" | "设置" | "运行记录") {
  const mobile = await page.evaluate(() => window.innerWidth <= 500);
  if (mobile) {
    await page.getByTestId("mobile-menu-button").click();
    const link = page.getByTestId(`mobile-nav-${destination}`);
    await expect(link).toBeVisible();
    await link.click();
  } else if (destination === "设置" || destination === "运行记录") {
    // 设置 and 运行记录 live in the bottom 更多 menu.
    const menu = page.getByTestId("sidebar-menu");
    if (!(await menu.evaluate((el) => (el as HTMLDetailsElement).open))) await menu.locator("summary").click();
    await page.getByTestId(`sidebar-nav-${destination}`).click();
  } else {
    await page.getByTestId("sidebar-logo").click();
  }
  await settle(page);
}

test("completes one provider-free critical user journey end to end", async ({ appPage }) => {
  const apiPaths: string[] = [];
  appPage.on("request", request => {
    const { pathname } = new URL(request.url());
    if (pathname.startsWith("/api/")) apiPaths.push(pathname);
  });
  await open(appPage, "/");
  await settle(appPage);

  await navigateFromShell(appPage, "设置");
  await expect(appPage.getByTestId("settings-hub")).toBeVisible();
  await appPage.getByRole("link", { name: /AI 资源与账号/ }).click();
  await expect(appPage.getByTestId("settings-model-access-layout")).toBeVisible();

  await navigateFromShell(appPage, "首页");
  await expect(appPage.getByTestId("platform-home")).toBeVisible();

  await expect(appPage).toHaveTitle(/^演示模式 · /);
  const request = appPage.getByRole("textbox", { name: "描述最终目标" });
  await request.fill(GOAL_TITLE);
  const model = appPage.getByRole("combobox", { name: "模型", exact: true });
  await model.selectOption("coding-default");
  await appPage.reload();
  await expect(request).toHaveValue(GOAL_TITLE);
  await expect(model).toHaveValue("coding-default");
  await expect(appPage.getByRole("combobox", { name: "供应商" })).toHaveValue("coding-binding");
  await appPage.getByRole("button", { name: "创建并审阅目标" }).click();
  await expect(appPage.getByTestId("approval-goal-detail")).toBeVisible();
  const goalId = new URL(appPage.url()).searchParams.get("goal");
  await expect(appPage.getByTestId("start-card")).toHaveCount(0);
  await appPage.getByTestId("approval-plan-button").click();
  await expect(appPage.getByTestId("approval-plan")).toContainText(GOAL_TITLE);
  // Owner decision 2026-11-09: the planned goal starts from the confirmation card.
  await expect(appPage.getByTestId("approval-approve-button")).toHaveCount(0);
  await expect(appPage.getByTestId("start-preflight")).toContainText("检查通过");
  await appPage.getByTestId("start-button").click();

  await expect(appPage.getByTestId("goal-thread")).toBeVisible();
  await expect(appPage.getByRole("heading", { name: GOAL_TITLE })).toBeVisible();
  expect(new URL(appPage.url()).searchParams.get("goal")).toBe(goalId);
  const currentExecution = appPage.getByTestId("current-execution-section");
  const stage = currentExecution.getByTestId("goal-execution-stage");
  await expect(stage.getByRole("link", { name: "查看第 1 步运行记录" })).toBeInViewport();
  await expect(currentExecution.getByTestId("thread-user-message")).toContainText(GOAL_TITLE);
  if (appPage.viewportSize()!.width >= 1024) {
    await expect.poll(() => stage.evaluate(el => el.clientHeight)).toBeLessThan(120);
  }
  await expect(currentExecution.getByTestId("thread-assistant-message").first()).toBeVisible({ timeout: 12_000 });

  // On wide screens, expand the goal's step details to reach its runs; narrow screens use the shell.
  if (await appPage.evaluate(() => window.innerWidth >= 1024)) {
    const details = currentExecution.getByTestId("goal-panel-disclosure");
    await expect(details).toHaveJSProperty("open", false);
    await details.locator("summary").click();
    await expect(details).toHaveJSProperty("open", true);
    const runsLink = details.getByTestId("goal-panel").getByRole("link", { name: "查看运行记录" });
    await expect(runsLink).toBeVisible();
    await runsLink.click();
    await settle(appPage);
  } else {
    await navigateFromShell(appPage, "运行记录");
  }
  await expect(appPage.getByTestId("runs-page")).toBeVisible();
  const primary = appPage.getByTestId("runs-list").locator(":scope > li").filter({
    has: appPage.getByText(`目标：${GOAL_TITLE}`, { exact: true }),
  });
  await expect(primary).toHaveCount(1);
  await expect(primary).toBeVisible();
  const runTestId = await primary.getAttribute("data-testid");
  expect(runTestId).toMatch(/^run-.+/);
  const PRIMARY_TASK_ID = runTestId!.slice("run-".length);
  await primary.getByTestId(`run-toggle-${PRIMARY_TASK_ID}`).click();
  await expect(primary.getByTestId(`run-agents-${PRIMARY_TASK_ID}`)).toBeVisible();
  await expect(primary.getByTestId(`run-activity-section-${PRIMARY_TASK_ID}`)).toBeVisible();
  await expect(primary.getByTestId(`run-files-${PRIMARY_TASK_ID}`)).toBeVisible();
  await expect(primary.getByTestId(`run-validation-${PRIMARY_TASK_ID}`)).toBeVisible();

  // The timeline link lists this goal's runs; the queued run belongs to another goal.
  // Navigate in-app: a reload would reset the mock store and lose the new Goal.
  await navigateFromShell(appPage, "运行记录");
  const queued = appPage.getByTestId(`run-${QUEUED_TASK_ID}`);
  await expect(queued).toBeVisible();
  await queued.getByTestId(`run-toggle-${QUEUED_TASK_ID}`).click();
  await queued.getByTestId(`run-cancel-${QUEUED_TASK_ID}`).click();
  await expect(queued.getByTestId(`run-cancel-confirm-${QUEUED_TASK_ID}`)).toBeVisible();
  await queued.getByRole("button", { name: "确认取消" }).click();
  await expect(queued.getByTestId(`run-state-${QUEUED_TASK_ID}`)).toContainText("已取消");

  await navigateFromShell(appPage, "首页");
  await expect(appPage.getByTestId("platform-home")).toBeVisible();
  await appPage.getByTestId("recent-goals-section").getByRole("button", { name: new RegExp(GOAL_TITLE) }).click();
  await expect(appPage.getByRole("heading", { name: GOAL_TITLE })).toBeVisible();
  expect(apiPaths).toEqual([]);
});
