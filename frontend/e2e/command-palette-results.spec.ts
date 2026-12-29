import { test, expect, open, settle } from "./fixtures";

for (const width of [900, 1440]) {
  test(`global search accurately describes the visible matches at ${width}px`, async ({ appPage }, testInfo) => {
    test.skip(testInfo.project.name !== "desktop-chromium");
    await appPage.setViewportSize({ width, height: 768 });
    await open(appPage, "/");
    await settle(appPage);

    await appPage.keyboard.press("Control+k");
    const dialog = appPage.getByRole("dialog", { name: "命令面板" });
    const input = dialog.getByTestId("task-search-input");
    const footer = dialog.getByRole("status");
    await expect(input).toBeFocused();
    const empty = dialog.getByTestId("conversation-panel-empty");

    await input.fill("交付可审查的结果");
    await expect(dialog.getByTestId("conversation-goal-goal-demo-platform")).toBeVisible();
    await expect(dialog.getByRole("option")).toHaveCount(1);
    await expect(footer).toHaveText("显示 1 项结果");
    await expect(empty).toHaveCount(0);

    await input.fill("水星夜班示例暗号");
    await expect(empty).toHaveText("没有匹配的命令、项目、目标或任务。");
    await expect(footer).toHaveText("显示 0 项结果");
    await expect(dialog.getByRole("option")).toHaveCount(0);

    await input.fill("运行记录");
    const command = dialog.getByRole("option", { name: "运行记录", exact: true });
    await expect(command).toBeVisible();
    await expect(footer).toHaveText("显示 1 项结果");
    await expect(empty).toHaveCount(0);
    const fits = await dialog.evaluate((el) => {
      const rect = el.getBoundingClientRect();
      const footer = el.querySelector("[role=status]")?.parentElement;
      return Boolean(footer) && rect.left >= 0 && rect.right <= window.innerWidth &&
        rect.bottom <= window.innerHeight && footer!.scrollWidth <= footer!.clientWidth;
    });
    expect(fits).toBe(true);

    await appPage.keyboard.press("ArrowDown");
    await expect(command).toHaveAttribute("aria-selected", "true");
    await appPage.keyboard.press("Enter");
    await expect(appPage).toHaveURL(/\/runs$/);
    await expect(dialog).toHaveCount(0);
  });
}
