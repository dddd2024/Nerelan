import { test, expect, open, settle } from "./fixtures";

test("runs a provider-free goal with a deterministic fixture and bounded window", async ({ appPage }) => {
  await open(appPage, "/");
  await settle(appPage);
  await appPage.evaluate(() => {
    window.sessionStorage.setItem("nerelan.goal-composer.draft.v1", JSON.stringify({
      objective: "Playwright provider-free acceptance goal",
      repository: "dddd2024/Nerelan",
      executorKind: "deterministic_fixture",
      teamMode: false,
      bindingRef: "",
      autonomyHours: 2,
      operationId: "e2e-goal-acceptance-op-1",
      confirmed: false,
    }));
  });
  await appPage.reload();
  await appPage.getByRole("button", { name: "创建并审阅目标" }).click();
  await expect(appPage.getByTestId("approval-goal-detail")).toBeVisible();
  const goalId = new URL(appPage.url()).searchParams.get("goal");
  expect(goalId).toBeTruthy();
  await expect(appPage.getByTestId("start-card")).toHaveCount(0);
  await appPage.getByTestId("approval-plan-button").click();
  await expect(appPage.getByTestId("approval-plan")).toContainText("Playwright provider-free acceptance goal");
  // Owner decision 2026-11-09: the planned goal starts from the confirmation card.
  await expect(appPage.getByTestId("approval-approve-button")).toHaveCount(0);
  await expect(appPage.getByTestId("start-preflight")).toContainText("检查通过");
  await appPage.getByTestId("start-button").click();
  await expect(appPage.getByTestId("goal-thread")).toBeVisible();
  expect(new URL(appPage.url()).searchParams.get("goal")).toBe(goalId);
  await expect(appPage.getByRole("heading", { name: "Playwright provider-free acceptance goal" })).toBeVisible();

  // A single step used to pin a full diagram above the transcript, leaving
  // only a few lines for the work itself in a Windows laptop window.
  if (appPage.viewportSize()!.width >= 1024) {
    await appPage.setViewportSize({ width: 1280, height: 680 });
    const stage = appPage.getByTestId("goal-execution-stage");
    await expect(stage.locator(".track-segment")).toHaveCount(1);
    const run = stage.getByRole("link", { name: "查看第 1 步运行记录" });
    await expect(run).toBeInViewport();
    await expect.poll(() => stage.evaluate(el => el.clientHeight)).toBeLessThan(200);
    const transcript = appPage.getByTestId("goal-thread").locator(".custom-scrollbar")
      .filter({ has: appPage.getByRole("button", { name: "回到最新", includeHidden: true }) });
    await expect.poll(() => transcript.evaluate(el => el.clientHeight)).toBeGreaterThan(240);
    await stage.getByRole("button", { name: "收起执行轨迹" }).click();
    await stage.getByRole("button", { name: "展开执行轨迹" }).click();
    await expect(run).toBeInViewport();
  }
});
