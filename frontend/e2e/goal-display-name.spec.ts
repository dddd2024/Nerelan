import { test, expect, open, settle } from "./fixtures";

test("a local Goal display name survives reload without changing the request", async ({ appPage, isMobile }) => {
  const original = "完善无人值守多 Agent 平台";
  const short = "平台恢复与审查";
  await open(appPage, "/?goal=goal-demo-platform");
  await settle(appPage);
  const request = appPage.getByTestId("thread-user-message");
  const objective = await request.textContent();
  const edit = appPage.getByRole("button", { name: "编辑目标显示名" });
  await edit.click();
  const dialog = appPage.getByRole("dialog", { name: "编辑目标显示名" });
  const field = dialog.getByLabel("显示名", { exact: true });
  await expect(dialog).toContainText(original);
  await expect(field).toBeFocused();
  await field.fill(short);
  await dialog.getByRole("button", { name: "保存显示名" }).click();
  await expect(dialog).toBeHidden();
  await expect(edit).toBeFocused();
  await expect(appPage.getByRole("heading", { name: short })).toBeVisible();
  await expect(request).toHaveText(objective ?? "");
  await appPage.reload();
  await expect(appPage.getByRole("heading", { name: short })).toBeVisible();
  if (!isMobile) {
    const sidebar = appPage.getByTestId("sidebar-recent-goal-goal-demo-platform");
    await expect(sidebar.getByText(short, { exact: true })).toBeVisible();
  }
  await open(appPage, "/goals");
  const row = appPage.getByTestId("goal-row-goal-demo-platform");
  await expect(row.getByText(short, { exact: true })).toBeVisible();
  await open(appPage, "/");
  const recent = appPage.getByTestId("recent-goals-section");
  await expect(recent.getByText(short, { exact: true })).toBeVisible();
  await appPage.keyboard.press("Control+k");
  const search = appPage.getByTestId("task-search-input");
  const goalResult = appPage.getByTestId("conversation-goal-goal-demo-platform");
  for (const query of [original, short]) {
    await search.fill(query);
    await expect(goalResult).toContainText(short);
  }
  await goalResult.click();
  await expect(appPage.getByRole("heading", { name: short })).toBeVisible();
  await edit.click();
  await expect(field).toHaveValue(short);
  await field.clear();
  await dialog.getByRole("button", { name: "保存显示名" }).click();
  await expect(appPage.getByRole("heading", { name: original })).toBeVisible();
});
