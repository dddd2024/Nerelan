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
});
