import { createServer } from "node:http";
import { test, expect } from "@playwright/test";
import { openPreview } from "../trusted-client.mjs";

test("opens the saved document in a separate offline window without the app connection", async ({ browser, page }) => {
  // navigator.onLine differs between Linux Chromium and desktop Edge. Check
  // real effects against a reachable local server, including top-level loads.
  let hits = 0;
  const server = createServer((req, res) => {
    if (req.url === "/check") hits++;
    res.writeHead(200, { "Access-Control-Allow-Origin": "*", "Content-Type": "text/plain" });
    res.end("control");
  });
  await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  if (!address || typeof address === "string") throw new Error("test server unavailable");
  const url = `http://127.0.0.1:${address.port}/check`;
  try {
    await page.goto(url);
    expect(hits).toBe(1);
    const preview = await openPreview(browser, '<!doctype html><html><body><button onclick="this.innerText=42">试用</button></body></html>', page.viewportSize());
    try {
      expect(preview.context()).not.toBe(page.context());
      expect(await preview.evaluate(() => [window.opener, window.origin])).toEqual([null, "null"]);
      await preview.getByRole("button", { name: "试用" }).click();
      await expect(preview.getByRole("button", { name: "42" })).toBeVisible();
      expect(await preview.evaluate(async target => {
        try { await fetch(target); return true; }
        catch { return false; }
      }, url)).toBe(false);
      await expect(preview.goto(url, { timeout: 5000 })).rejects.toThrow();
      expect(hits).toBe(1);
    } finally {
      await preview.context().close();
    }
  } finally {
    server.close();
  }
});
