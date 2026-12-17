import { test, expect } from "@playwright/test";
import { openPreview } from "../trusted-client.mjs";

test("opens the saved document in a separate offline window without the app connection", async ({ browser, page }) => {
  const preview = await openPreview(browser, '<!doctype html><html><body><button onclick="this.innerText=42">试用</button></body></html>', page.viewportSize());
  try {
    expect(preview.context()).not.toBe(page.context());
    expect(await preview.evaluate(() => [navigator.onLine, window.opener, window.origin])).toEqual([false, null, "null"]);
    await preview.getByRole("button", { name: "试用" }).click();
    await expect(preview.getByRole("button", { name: "42" })).toBeVisible();
    expect(await preview.evaluate(async () => {
      try { await fetch("https://example.invalid/offline"); return true; }
      catch { return false; }
    })).toBe(false);
  } finally {
    await preview.context().close();
  }
});
