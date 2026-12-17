import { test, expect, open, settle, disableMotion } from "./fixtures";

test("blocked and running tasks show their real reasons and allow read-only workspace navigation", async ({ appPage: p }) => {
  test.setTimeout(90_000);
  const writes: string[] = [];
  p.on("request", request => {
    if (!["GET", "HEAD", "OPTIONS"].includes(request.method())) writes.push(request.method());
  });
  const tab = (name: string) => p.getByRole("tab", { name, exact: true });
  const panel = p.getByRole("tabpanel");
  for (const [id, rows, state, category, proof, detail, initial, defaultOpen] of [
    ["codex-quota-blocked", 4, "外部阻塞", "执行器", "rate_limit_exceeded", "上游配额耗尽", "检查与证据", true],
    ["rework-required", 3, "需要返工", "审计", "REJECTED", "缺少来源", "检查与证据", true],
    ["frontend-v1", 3, "运行中", "本地检查", "vitest", "运行中", "执行记录", false],
  ] as const) {
    await open(p, "/tasks/task-" + id);
    await settle(p);
    await disableMotion(p);
    const header = p.getByTestId("task-detail-header");
    await expect(header.getByTestId("task-level-one-meta")).toContainText(state);
    await expect(header).not.toContainText("上次独立审查已通过");
    await expect(header).not.toContainText("修改已完成");
    await expect(p.getByTestId("task-publication-action")).toHaveCount(0);
    await expect(tab(initial)).toHaveAttribute("aria-selected", "true");

    await tab("执行记录").press("Enter");
    await expect(panel.getByTestId("timeline").locator(":scope > li")).toHaveCount(rows);
    await tab("检查与证据").press("Enter");
    const evidence = panel.getByTestId("evidence-panel");
    const receipt = evidence.getByRole("button", { name: new RegExp(category) });
    const details = evidence.getByRole("region", { name: new RegExp(category) });
    await expect(receipt).toHaveAttribute("aria-expanded", String(defaultOpen));
    await expect(evidence.getByRole("button", { expanded: true })).toHaveCount(defaultOpen ? 1 : 0);
    if (id === "codex-quota-blocked") await expect(evidence).toContainText("1 失败");
    if (defaultOpen) {
      await expect(details).toContainText(proof);
      await expect(details).toContainText(detail);
      await receipt.press("Enter");
      await expect(receipt).toHaveAttribute("aria-expanded", "false");
    }
    await expect(details).toHaveCount(0);
    await receipt.press("Enter");
    await expect(receipt).toHaveAttribute("aria-expanded", "true");
    await expect(details).toContainText(proof);
    await expect(details).toContainText(detail);
    await tab("检查与证据").focus();
    await p.keyboard.press("End");
    await expect(panel.getByTestId("permissions-panel")).toBeVisible();
    await expect(tab("授权")).toBeFocused();
    await p.keyboard.press("Home");
    await expect(tab("改动")).toBeFocused();
  }
  expect(writes).toEqual([]);
});
