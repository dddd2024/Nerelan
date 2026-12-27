import { expect, open, test } from "./fixtures";

test("keeps task identity, status and branch readable and opens the same task by keyboard", async ({ appPage, isMobile }) => {
  await open(appPage, "/tasks");
  const row = appPage.getByTestId("task-card-task-pr114-provider-free");
  await expect(row).toBeVisible();
  await appPage.evaluate(() => document.fonts.ready);

  const review = row.getByText("等待人工审查", { exact: true });
  await expect(review).toHaveAttribute("title", /READY_FOR_HUMAN/);
  const marker = review.locator('[aria-hidden="true"]');
  await expect(marker).toHaveClass(/border-ra-status-warning/);
  await expect(marker).not.toHaveClass(/bg-ra-status-success/);

  const viewport = appPage.viewportSize()!;
  for (const width of isMobile ? [viewport.width, 320] : [viewport.width, 768]) {
    await appPage.setViewportSize({ ...viewport, width });
    for (const text of [
      "PR #114 — 无 Provider 闭环路径",
      "等待人工审查",
      "Owner 在精确 Head 审计通过后合并",
      "fix/pr114-provider-free-closure",
    ]) {
      const field = row.getByText(text, { exact: true });
      await expect(field).toBeVisible();
      // A zero-width or ellipsized branch can still pass a DOM text assertion.
      const fits = await field.evaluate((el) =>
        el.clientWidth > 0 && el.scrollWidth <= el.clientWidth + 1 && el.scrollHeight <= el.clientHeight + 1,
      );
      expect(fits, `${width}px: ${text}`).toBe(true);
    }
  }

  await row.focus();
  await appPage.keyboard.press("Tab");
  await expect(appPage.getByTestId("task-card-task-green-authority-preflight")).toBeFocused();
  await appPage.keyboard.press("Shift+Tab");
  await expect(row).toBeFocused();
  await appPage.keyboard.press("Enter");
  await expect(appPage).toHaveURL(/\/tasks\/task-pr114-provider-free$/);
  await expect(appPage.getByTestId("task-detail")).toBeVisible();
});
