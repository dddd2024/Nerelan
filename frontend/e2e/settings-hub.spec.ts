import { test, expect, open, settle } from "./fixtures";
import type { Locator } from "@playwright/test";

test("settings hub opens independent sections without mixing their controls", async ({ appPage }) => {
  await open(appPage, "/settings");
  await settle(appPage);
  await expect(appPage.getByTestId("settings-hub")).toBeVisible();
  await expect(appPage.getByTestId("settings-model-access-layout")).toHaveCount(0);
  await expect(appPage.getByTestId("theme-selector")).toHaveCount(0);

  for (const [name, route] of [
    ["AI 资源与账号", "/settings/resources"],
    ["模型与路由", "/settings/models"],
    ["用量与额度", "/settings/usage"],
    ["Agent 与执行", "/settings/agents"],
    ["外观", "/settings/appearance"],
    ["高级配置", "/settings/advanced"],
  ] as const) {
    await appPage.getByRole("link", { name: new RegExp(name) }).click();
    await expect(appPage).toHaveURL(new RegExp(route.replaceAll("/", "\\/") + "$"));
    await expect(appPage.getByTestId("settings-subpage").or(appPage.getByTestId("settings-page"))).toBeVisible();
    await appPage.getByRole("link", { name: /返回设置/ }).click();
    await expect(appPage.getByTestId("settings-hub")).toBeVisible();
  }

  await appPage.getByRole("link", { name: /AI 资源与账号/ }).click();
  await expect(appPage.getByTestId("settings-model-access-layout")).toBeVisible();
  await expect(appPage.getByTestId("theme-selector")).toHaveCount(0);
  await appPage.getByRole("link", { name: /返回设置/ }).click();
  await appPage.getByRole("link", { name: /外观/ }).click();
  await expect(appPage.getByTestId("theme-selector")).toBeVisible();
  await expect(appPage.getByTestId("settings-model-access-layout")).toHaveCount(0);

  await appPage.getByRole("link", { name: /返回设置/ }).click();
  await appPage.getByRole("link", { name: /AI 资源与账号/ }).click();
  // The mock server has no Model Control backend. Check which sections own the editor controls.
  const connectionsHeading = appPage.getByTestId("settings-model-access-index").getByRole("heading", { name: "连接", exact: true });
  const bindingsHeading = appPage.getByTestId("settings-model-access-index").getByRole("heading", { name: "绑定", exact: true });
  await expect(connectionsHeading).toBeVisible();
  await expect(bindingsHeading).toHaveCount(0);
  await appPage.getByTestId("settings-section-note").getByRole("link", { name: "模型与路由" }).click();
  await expect(appPage).toHaveURL(/\/settings\/models$/);
  const catalog = appPage.getByTestId("model-catalog");
  await expect(catalog.getByRole("heading", { name: "模型绑定目录" })).toBeVisible();
  await expect(connectionsHeading).toHaveCount(0);
  await expect(bindingsHeading).toHaveCount(0);
  await expect(appPage.getByTestId("connection-binding-editor")).toHaveCount(0);
  const newBinding = appPage.getByRole("button", { name: "新建绑定", exact: true });
  await expect(newBinding).toHaveCount(0);

  await catalog.getByRole("link", { name: "高级：编辑绑定" }).click();
  await expect(appPage).toHaveURL(/\/settings\/advanced$/);
  await expect(connectionsHeading).toBeVisible();
  await expect(bindingsHeading).toBeVisible();
  await expect(catalog).toHaveCount(0);
  await newBinding.click();
  await expect(appPage.getByTestId("binding-editor")).toBeVisible();

  await appPage.goBack();
  await expect(catalog).toBeVisible();
  await appPage.goBack();
  await expect(appPage).toHaveURL(/\/settings\/resources$/);
  await expect(connectionsHeading).toBeVisible();
  await expect(appPage.getByTestId("settings-migration-status")).toBeVisible();
});

test("keyboard checks account quota separately from model binding readiness", async ({ appPage, isMobile }) => {
  test.skip(isMobile, "Desktop account handoff");
  await open(appPage, "/settings");
  async function tabTo(target: Locator) {
    await expect(target).toBeVisible();
    for (let i = 0; i < 45 && !(await target.evaluate((el) => el === document.activeElement)); i++) {
      await appPage.keyboard.press("Tab");
    }
    await expect(target).toBeFocused();
    expect(await target.evaluate((el) => el.matches(":focus-visible"))).toBe(true);
  }
  const models = appPage.getByRole("link", { name: /模型与路由/ });
  await tabTo(models);
  await appPage.keyboard.press("Enter");
  await expect(appPage).toHaveURL(/\/settings\/models$/);
  const note = appPage.getByTestId("settings-section-note");
  await expect(note).toContainText("绑定就绪不代表当前账户有额度");
  await expect(note).toContainText("具体任务仍需通过派发检查");
  const accounts = note.getByRole("link", { name: "查看账户额度" });
  await tabTo(accounts);
  await appPage.keyboard.press("Enter");
  await expect(appPage).toHaveURL(/\/accounts$/);
  await expect(appPage.getByText("健康筛查通过")).toBeVisible();
  await expect(appPage.getByTestId("pool-account-codex")).toContainText("暂停派发");
  const unknown = appPage.getByTestId("pool-account-openrouter");
  await expect(unknown).toContainText("未知");
  await expect(unknown).not.toContainText("0%");
  await appPage.goBack();
  await expect(note).toBeVisible();
});
