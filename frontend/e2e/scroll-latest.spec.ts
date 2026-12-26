import { test, expect, open, settle } from "./fixtures";

test("return to latest stays in reach while reading a Goal's older events", async ({ appPage }, info) => {
  await open(appPage, "/?goal=goal-demo-platform");
  await settle(appPage);
  const thread = appPage.getByTestId("goal-thread");
  const viewport = thread.locator(".custom-scrollbar").first();
  const latest = thread.getByRole("button", { name: "回到最新", includeHidden: true });
  // The seeded Goal is short; give it a fixed history-length stand-in so both
  // viewports exercise deep scrolling without depending on the demo copy.
  await viewport.locator("div").first().evaluate((content) => {
    const filler = document.createElement("div");
    filler.style.height = "1200px";
    filler.setAttribute("aria-hidden", "true");
    content.prepend(filler);
  });
  await viewport.evaluate((el) => { el.scrollTop = 0; });
  await expect(latest).toBeEnabled();
  await viewport.evaluate((el) => { el.scrollTop = el.scrollHeight / 2; });
  await expect(latest).toBeEnabled();
  await appPage.screenshot({ path: info.outputPath("history.png") });
  // Test a real hit target, not only DOM visibility: an off-screen button may
  // still have a bounding box and Playwright otherwise scrolls it into view.
  const inView = await latest.evaluate((el) => {
    const box = el.getBoundingClientRect();
    return document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2)?.closest("button") === el;
  });
  expect(inView).toBe(true);
  await latest.focus();
  await appPage.keyboard.press("Enter");
  await expect(latest).toBeDisabled();
  await expect.poll(() => viewport.evaluate((el) => el.scrollHeight - el.clientHeight - el.scrollTop)).toBeLessThan(2);
});
