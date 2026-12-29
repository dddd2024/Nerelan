import { test, expect, open, settle } from "./fixtures";

test.describe("home workspace", () => {
  test("plans an ordinary demo draft from the visible controls without host APIs", async ({ appPage }) => {
    const apiPaths: string[] = [];
    appPage.on("request", (request) => {
      const { pathname } = new URL(request.url());
      if (pathname.startsWith("/api/")) apiPaths.push(pathname);
    });
    await open(appPage, "/");
    const goal = appPage.getByRole("textbox", { name: "描述最终目标" });
    const title = "给文件列表加搜索";
    await expect(appPage).toHaveTitle(/^演示模式 · /);
    await goal.fill(title);
    const model = appPage.getByRole("combobox", { name: "模型", exact: true });
    await expect(model).toContainText("coding-default");
    await model.selectOption("coding-default");
    const provider = appPage.getByRole("combobox", { name: "供应商" });
    await expect(provider).toHaveValue("coding-binding");
    await appPage.reload();
    await expect(goal).toHaveValue(title);
    await expect(model).toHaveValue("coding-default");
    await expect(provider).toHaveValue("coding-binding");
    await appPage.getByRole("button", { name: "创建并审阅目标" }).click();
    await expect(appPage.getByTestId("approval-goal-detail")).toContainText(title);
    await expect(appPage).toHaveTitle(/^演示模式 · 审批与继续/);
    const plan = appPage.getByTestId("approval-plan-button");
    await expect(plan).toBeEnabled();
    await plan.click();
    await expect(appPage.getByTestId("approval-plan")).toContainText(title);
    await expect(appPage.getByTestId("start-preflight")).toContainText("检查通过");
    expect(apiPaths).toEqual([]);
  });

  test("opens on the composer and lists recent goals", async ({ appPage }) => {
    await open(appPage, "/");
    await settle(appPage);
    await expect(appPage.getByRole("textbox", { name: "描述最终目标" })).toBeVisible();
    await expect(appPage.getByText(/今天.*什么|夜深了|早上好|下午好|晚上好/)).toHaveCount(0);
    await expect(appPage.getByTestId("goal-composer-section")).toBeVisible();
    await expect(appPage.getByTestId("recent-goals-section")).toBeVisible();
    // A normally running window stays quiet on the home page.
    await expect(appPage.getByText(/正在运行 · 剩/)).toHaveCount(0);
    await expect(appPage.getByTestId("active-goal-header")).toHaveCount(0);
  });

  test("shows a selected Goal as a read-only execution thread", async ({ appPage }) => {
    await open(appPage, "/?goal=goal-demo-platform");
    await settle(appPage);
    await expect(appPage.getByTestId("active-goal-header")).toBeVisible();
    await expect(
      appPage.getByRole("heading", { name: "完善无人值守多 Agent 平台" }),
    ).toBeVisible();
    await expect(appPage.getByTestId("current-execution-section")).toBeVisible();
    await expect(appPage.getByTestId("active-goal-stream")).toBeVisible();
    await expect(appPage.getByTestId("goal-thread")).toBeVisible();
    await expect(appPage.getByTestId("thread-user-message")).toBeVisible();
    await expect(appPage.getByTestId("goal-composer-section")).toHaveCount(0);
    await expect(appPage.getByLabel("描述最终目标")).toHaveCount(0);
    await expect(appPage.getByTestId("autonomy-status")).toContainText(/本次运行(还剩约|即将到期).*\/12 个任务/);
    await expect(appPage.getByTestId("coordinator-status")).toContainText("自动执行服务在线");
    // A connected coordinator is not itself proof of task admission.
    await expect(appPage.getByTestId("coordinator-status")).not.toContainText("可以接收任务");
    await expect(appPage.getByText(/能力$/)).toHaveCount(0);
    if (await appPage.evaluate(() => window.innerWidth > 500)) {
      await expect(appPage.getByTestId("new-goal-button")).toBeVisible();
      await expect(appPage.getByTestId("toggle-conversation-panel")).toBeVisible();
      await expect(appPage.getByTestId("sidebar-section-recent")).toBeVisible();
      await expect(appPage.getByTestId("sidebar-section-projects")).toHaveCount(0);
      await expect(appPage.getByTestId("sidebar-nav-目标")).toBeVisible();
      await expect(appPage.getByTestId("sidebar-nav-设置")).toBeHidden();
      await appPage.getByTestId("sidebar-menu").locator("summary").click();
      await expect(appPage.getByTestId("sidebar-nav-设置")).toBeVisible();
      await expect(appPage.getByTestId("sidebar-nav-运行记录")).toBeVisible();
    } else {
      await expect(appPage.getByTestId("mobile-menu-button")).toBeVisible();
    }
  });

  test("新建目标 leaves a goal thread for a focused empty composer", async ({ appPage }) => {
    await open(appPage, "/?goal=goal-demo-platform");
    await settle(appPage);
    if (await appPage.evaluate(() => window.innerWidth > 500)) {
      await appPage.getByTestId("new-goal-button").click();
    } else {
      await appPage.getByTestId("mobile-menu-button").click();
      await appPage.getByTestId("mobile-new-goal-button").click();
    }
    await expect(appPage.getByRole("textbox", { name: "描述最终目标" })).toBeVisible();
    await expect(appPage.getByText(/今天.*什么|夜深了|早上好|下午好|晚上好/)).toHaveCount(0);
    const composer = appPage.getByTestId("goal-composer-section").locator("textarea");
    await expect(composer).toBeFocused();
    await composer.fill("还没提交的新目标");
    await appPage.goBack();
    await expect(appPage.getByTestId("goal-thread")).toBeVisible();
    await expect(appPage.getByTestId("goal-composer-section")).toHaveCount(0);
    await appPage.goForward();
    await expect(composer).toHaveValue("还没提交的新目标");
  });

  test("an unknown address says so", async ({ appPage }) => {
    await open(appPage, "/no-such-page");
    await settle(appPage);
    await expect(appPage.getByTestId("not-found-page")).toBeVisible();
    await expect(appPage.getByRole("heading", { name: "没有这个页面" })).toBeVisible();
  });

  test("opens the command palette with the keyboard", async ({ appPage }) => {
    await open(appPage, "/");
    await settle(appPage);
    await appPage.keyboard.press("Control+k");
    await expect(appPage.getByTestId("conversation-panel")).toBeVisible();
    await appPage.getByTestId("task-search-input").fill("运行");
    await appPage.keyboard.press("Enter");
    await expect(appPage.getByTestId("runs-page")).toBeVisible();
    await expect(appPage.getByTestId("conversation-panel")).toHaveCount(0);
  });

  test("can open the mobile navigation overflow", async ({ appPage }) => {
    await open(appPage, "/");
    // The emulated phone has a desktop-width blank page until the viewport meta tag loads.
    if (await appPage.evaluate(() => window.innerWidth > 500)) test.skip();
    await appPage.getByTestId("mobile-menu-button").click();
    await expect(appPage.getByTestId("mobile-drawer")).toBeVisible();
    await expect(appPage.getByTestId("mobile-nav-审批")).toBeVisible();
    await appPage.getByTestId("mobile-drawer-close").click();
    await expect(appPage.getByTestId("mobile-drawer")).toBeHidden();
  });
});
