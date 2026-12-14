import { test, expect, open, settle, disableMotion } from "./fixtures";

test("review workspace reads the files, history and evidence on #114 without writing", async ({ appPage: p }) => {
  test.setTimeout(90_000);
  const writes: string[] = [];
  p.on("request", request => {
    if (!["GET", "HEAD", "OPTIONS"].includes(request.method())) writes.push(request.method());
  });
  await open(p, "/tasks");
  await p.getByTestId("task-card-task-pr114-provider-free").press("Enter");
  await expect(p).toHaveURL(/\/tasks\/task-pr114-provider-free$/);
  await settle(p);
  await disableMotion(p);

  const detail = p.getByTestId("task-detail");
  const panel = p.getByRole("tabpanel");
  const tab = (name: string) => p.getByRole("tab", { name, exact: true });
  await expect(p.getByTestId("task-publication-action")).toHaveCount(0);
  await expect(detail).not.toContainText("上次独立审查已通过");
  await expect(detail).not.toContainText("当前提交已通过");
  await expect(tab("改动")).toHaveAttribute("aria-selected", "true");
  const files = panel.getByTestId(/^changes-file-/);
  for (const i of [0, 1]) {
    const file = files.nth(i);
    if ((await file.getAttribute("aria-expanded")) === "false") await file.press("Enter");
    await expect(file).toHaveAttribute("aria-expanded", "true");
    const diff = p.locator("#" + await file.getAttribute("aria-controls")).getByTestId("diff-viewer");
    await expect(diff).toBeVisible();
    expect(await detail.evaluate(el => el.scrollWidth <= el.clientWidth + 1 &&
      document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  }

  await tab("执行记录").press("Enter");
  const history = panel.getByTestId("activity-stream");
  await expect(history.getByTestId("timeline").locator(":scope > li")).toHaveCount(11);
  await history.getByTestId("activity-density-brief").press("Enter");
  await expect(history.getByTestId("timeline").locator(":scope > li")).toHaveCount(2);
  await tab("改动").press("Enter");
  await expect(panel.getByTestId(/^changes-file-/).nth(1)).toHaveAttribute("aria-expanded", "true");
  await tab("执行记录").press("Enter");
  await expect(history.getByTestId("timeline").locator(":scope > li")).toHaveCount(2);
  await history.getByTestId("activity-density-detail").press("Enter");
  await expect(history.getByTestId("event-source-a8")).toHaveText("PUSHED · a8 · 2026-08-04T14:36:00Z");
  await history.getByRole("button", { name: /完整事件日志/ }).press("Enter");
  await expect(history.getByRole("region", { name: /完整事件日志/ }).locator("li")).toHaveCount(11);

  await tab("检查与证据").press("Enter");
  const evidence = panel.getByTestId("evidence-panel");
  await evidence.getByRole("button", { name: /审计/ }).press("Enter");
  await expect(evidence.getByText("ACCEPTED a1b2c3d", { exact: true })).toBeVisible();
  await expect(evidence).toContainText("4 通过");
  const current = async (name: string) => {
    await expect(tab(name)).toBeFocused();
    await expect(tab(name)).toHaveAttribute("aria-selected", "true");
    await expect(p.getByRole("tablist", { name: "任务工作区" }).locator('button[role="tab"][tabindex="0"]')).toHaveCount(1);
    await expect(panel).toHaveCount(1);
  };
  await tab("检查与证据").focus();
  await p.keyboard.press("ArrowRight");
  await current("执行记录");
  await p.keyboard.press("ArrowRight");
  await current("授权");
  await p.keyboard.press("ArrowRight");
  await current("改动");
  await p.keyboard.press("ArrowLeft");
  await current("授权");
  await p.keyboard.press("Home");
  await current("改动");
  await p.keyboard.press("End");
  await current("授权");

  await expect(panel.getByTestId("permissions-panel")).toBeVisible();
  await p.keyboard.press("Tab");
  const edit = panel.getByRole("button", { name: "编辑权限" });
  await expect(edit).toBeFocused();
  await p.keyboard.press("Enter");
  const editor = p.getByRole("dialog", { name: "自定义策略编辑器" });
  await expect(editor).toBeVisible();
  await editor.getByRole("button", { name: "关闭", exact: true }).press("Enter");
  await expect(editor).not.toBeVisible();
  await expect(edit).toBeFocused();
  expect(writes).toEqual([]);
});
