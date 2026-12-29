import { test, expect, open, settle } from "./fixtures";

test("return to latest is reachable while reading older Goal events", async ({ appPage }) => {
  await open(appPage, "/?goal=goal-demo-platform");
  await settle(appPage);
  const thread = appPage.getByTestId("goal-thread");
  const latest = appPage.getByRole("button", { name: "回到最新", includeHidden: true });
  // The execution stage is now a separate scroll area. Select the transcript,
  // not the stage or a nested record's scroll area.
  const viewport = thread.locator(".custom-scrollbar").filter({ has: latest });
  await expect(viewport).toHaveCount(1);

  // The demo timeline is short; extend its transcript's height without
  // inventing execution records or calling a provider.
  await viewport.locator(":scope > div").first().evaluate((content) => {
    const filler = document.createElement("div");
    filler.style.height = "1600px";
    filler.setAttribute("aria-hidden", "true");
    content.prepend(filler);
  });
  const readOlder = async (fraction: number) => {
    await viewport.evaluate((el, at) => {
      el.scrollTop = (el.scrollHeight - el.clientHeight) * at;
    }, fraction);
    await expect(latest).toBeEnabled();
    await expect.poll(() => viewport.evaluate((el) => el.scrollHeight - el.clientHeight - el.scrollTop)).toBeGreaterThan(100);
    // Do not use locator.click() before hit-testing: it can scroll a clipped
    // element into view and mask the regression.
    await expect.poll(() => latest.evaluate((el) => {
      const box = el.getBoundingClientRect();
      return document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2)?.closest("button") === el;
    })).toBe(true);
  };
  const atBottom = async () => {
    await expect.poll(() => viewport.evaluate((el) => el.scrollHeight - el.clientHeight - el.scrollTop)).toBeLessThan(2);
    await expect(latest).toBeDisabled();
    await expect(latest).toBeHidden();
  };

  await readOlder(0.5);
  const hit = await latest.boundingBox();
  expect(hit).not.toBeNull();
  await appPage.mouse.click(hit!.x + hit!.width / 2, hit!.y + hit!.height / 2);
  await atBottom();

  await readOlder(0.25);
  await latest.focus();
  await expect(latest).toBeFocused();
  await appPage.keyboard.press("Enter");
  await atBottom();
});
