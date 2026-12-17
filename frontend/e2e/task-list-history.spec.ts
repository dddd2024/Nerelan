import type { Page } from "@playwright/test";
import { expect, open, test } from "./fixtures";

const projectPath = "/tasks?repository=fixture%2Fprimary";
const taskRows = Array.from({ length: 81 }, (_, index) => ({
  id: `history-task-${index}`,
  title: `History task ${index}`,
  repository: index < 80 ? "fixture/primary" : "fixture/outside",
  state: index < 30 ? "WAITING_FOR_OWNER" : "FAILED_TERMINAL",
  updatedAt: "2026-08-23T12:00:00.000Z",
}));

test("restores the queue layout and the visible row for each task-list history entry", async ({ appPage, isMobile }) => {
  test.skip(isMobile, "Desktop reading-position regression");

  // Replace list data only. The actual TasksPage, task links, router and
  // workspace overflow container are all still running in Chromium.
  await appPage.route(/\/src\/fixtures\/tasks\.ts(?:\?|$)/, (route) => route.fulfill({
    contentType: "text/javascript",
    body: `export const FIXTURE_TASKS = ${JSON.stringify(taskRows)};
      export const findFixtureTask = (id) => FIXTURE_TASKS.find((task) => task.id === id);`,
  }));

  await open(appPage, projectPath);
  const outlet = appPage.getByTestId("workspace-outlet");
  const inbox = appPage.getByTestId("task-inbox");
  const queue = inbox.getByTestId("section-queued");
  const summary = queue.locator("summary");
  const cards = inbox.getByTestId(/^task-card-/);
  const filter = appPage.getByTestId("tasks-repository-filter");
  const scrollTop = () => outlet.evaluate((node) => node.scrollTop);
  const queueOpen = () => queue.evaluate((node) => (node as HTMLDetailsElement).open);
  const expectClosedAtTop = async () => {
    await expect.poll(queueOpen).toBe(false);
    await expect.poll(scrollTop).toBe(0);
  };
  const expectRestored = async (id: number, top: number, expanded: boolean) => {
    await expect(appPage).toHaveURL((url) => url.pathname + url.search === projectPath);
    await expect(cards).toHaveCount(80);
    await expect.poll(queueOpen).toBe(expanded);
    await expect.poll(async () => Math.abs((await scrollTop()) - top)).toBeLessThanOrEqual(2);
    await expect(inbox.getByTestId(`task-card-history-task-${id}`)).toBeInViewport({ ratio: 0.9 });
  };
  const focusRow = async (id: number) => {
    const row = inbox.getByTestId(`task-card-history-task-${id}`);
    await row.evaluate((node) => node.scrollIntoView({ block: "center" }));
    await row.focus();
    await expect(row).toBeFocused();
    await expect(row).toBeInViewport({ ratio: 0.9 });
    await expect.poll(scrollTop).toBeGreaterThan(500);
    // Let Chromium deliver the real scroll event before navigation.
    await appPage.evaluate(() => new Promise<void>((resolve) =>
      requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
    ));
    return scrollTop();
  };
  const openFocusedTask = async (id: number) => {
    await appPage.keyboard.press("Enter");
    await expect(appPage).toHaveURL(new RegExp(`/tasks/history-task-${id}$`));
    await expect(appPage.getByTestId("task-detail-header")).toBeVisible();
  };

  await expect(cards).toHaveCount(80);
  await expectClosedAtTop();
  await summary.focus();
  await appPage.keyboard.press("Enter");
  await expect.poll(queueOpen).toBe(true);

  const queuedTop = await focusRow(27);
  await openFocusedTask(27);
  await appPage.goBack();
  await expectRestored(27, queuedTop, true);
  await appPage.goForward();
  await expect(appPage).toHaveURL(/\/tasks\/history-task-27$/);
  await appPage.goBack();
  await expectRestored(27, queuedTop, true);

  const recentTop = await focusRow(42);
  await openFocusedTask(42);
  await appPage.goBack();
  await expectRestored(42, recentTop, true);
  await appPage.goForward();
  await expect(appPage).toHaveURL(/\/tasks\/history-task-42$/);

  // Same URL, different history entry and different disclosure layout.
  const projectLink = appPage.getByTestId("task-project-link");
  await projectLink.focus();
  await appPage.keyboard.press("Enter");
  await expect(cards).toHaveCount(80);
  await expectClosedAtTop();
  const freshTop = await focusRow(58);
  await appPage.goBack();
  await expect(appPage).toHaveURL(/\/tasks\/history-task-42$/);
  await appPage.goBack();
  await expectRestored(42, recentTop, true);
  await appPage.goForward();
  await expect(appPage).toHaveURL(/\/tasks\/history-task-42$/);
  await appPage.goForward();
  await expectRestored(58, freshTop, false);

  // Open then clear the filter while staying on the mounted list route.
  await summary.focus();
  await appPage.keyboard.press("Enter");
  await expect.poll(queueOpen).toBe(true);
  await filter.getByRole("link", { name: "查看全部" }).click();
  await expect(appPage).toHaveURL(/\/tasks$/);
  await expect(cards).toHaveCount(81);
  await expect(filter).toHaveCount(0);
  await expectClosedAtTop();
});

async function mockLocalProject(appPage: Page, beforeVersions?: (read: number) => Promise<void>) {
  const repository = "fixture/primary";
  const saved = (id: number, number: number) => ({
    number, title: `Saved version ${number}`, task_id: `history-task-${id}`,
    updated_at: "2026-08-23T12:00:00.000Z", commit_sha: "a".repeat(40),
    base_sha: "b".repeat(40), file_count: 1, checked: true, can_try: false,
  });
  const overview = {
    repository, current: saved(79, 25), original: null,
    older: Array.from({ length: 24 }, (_, index) => saved(60 - index, 24 - index)),
    unfinished: [], unavailable: 0,
  };
  let reads = 0;
  await appPage.route("**/__history-project-versions", async (route) => {
    const read = ++reads;
    await beforeVersions?.(read);
    await route.fulfill({ json: overview });
  });
  // The catalog and version replies are synthetic, but use the actual route
  // components, browser history, query client, and scroll container.
  await appPage.route(/\/src\/lib\/project-client\.ts(?:\?t=\d+)?$/, (route) => route.fulfill({
    contentType: "text/javascript",
    body: `export * from "/src/lib/project-client.ts?history-original";
      export async function fetchProjectCatalog() {
        return { canChooseLocal: true, projects: ${JSON.stringify([
          { repository, repoDir: "/fixture/History Demo", mode: "local", defaultBranch: "main" },
        ])} };
      }
      export async function fetchProjectVersions() {
        return (await fetch("/__history-project-versions")).json();
      }`,
  }));
  await appPage.route(/\/src\/fixtures\/tasks\.ts(?:\?|$)/, (route) => route.fulfill({
    contentType: "text/javascript",
    body: `export const FIXTURE_TASKS = ${JSON.stringify(taskRows)};
      export const findFixtureTask = (id) => FIXTURE_TASKS.find((task) => task.id === id);`,
  }));
  return () => reads;
}

test("restores saved-version and nested task-history positions in separate local-project entries", async ({ appPage, isMobile }) => {
  test.skip(isMobile, "Desktop saved-version and task-history regression");

  await mockLocalProject(appPage);

  await open(appPage, "/tasks");
  await appPage.getByRole("region", { name: "本机项目" }).getByRole("link", { name: "History Demo" }).click();
  const outlet = appPage.getByTestId("workspace-outlet");
  const versions = appPage.getByTestId("project-versions");
  const history = appPage.getByTestId("project-task-history");
  const queue = history.getByTestId("section-queued");
  const queuedRow = history.getByTestId("task-card-history-task-27");
  const savedLink = versions.locator('a[href="/tasks/history-task-42"]');
  const scrollTop = () => outlet.evaluate((node) => node.scrollTop);
  const restored = async (row: typeof queuedRow, top: number, expanded: boolean) => {
    await expect(appPage).toHaveURL((url) => url.pathname + url.search === projectPath);
    await expect.poll(() => history.evaluate((node) => (node as HTMLDetailsElement).open)).toBe(expanded);
    await expect.poll(() => queue.evaluate((node) => (node as HTMLDetailsElement).open)).toBe(expanded);
    await expect.poll(async () => Math.abs((await scrollTop()) - top)).toBeLessThanOrEqual(2);
    await expect(row).toBeInViewport({ ratio: 0.9 });
  };
  const navigateVia = async (row: typeof queuedRow, id: number) => {
    await row.evaluate((node) => node.scrollIntoView({ block: "center" }));
    await row.focus();
    await expect(row).toBeInViewport({ ratio: 0.9 });
    await expect.poll(scrollTop).toBeGreaterThan(500);
    const top = await scrollTop();
    await appPage.keyboard.press("Enter");
    await expect(appPage).toHaveURL(new RegExp(`/tasks/history-task-${id}$`));
    await expect(appPage.getByTestId("task-detail-header")).toBeVisible();
    return top;
  };

  await expect(versions.getByText("当前可用版本")).toBeVisible();
  await expect(queuedRow).toBeHidden();
  await history.locator(":scope > summary").click();
  await queue.locator(":scope > summary").click();
  const queuedTop = await navigateVia(queuedRow, 27);
  await appPage.goBack();
  await restored(queuedRow, queuedTop, true);
  await appPage.goForward();
  await expect(appPage).toHaveURL(/\/tasks\/history-task-27$/);

  // Entry B has the same URL as entry A, but the history is collapsed.
  await appPage.getByTestId("task-project-link").click();
  await expect(versions.getByText("当前可用版本")).toBeVisible();
  await expect(queuedRow).toBeHidden();
  await expect.poll(scrollTop).toBe(0);
  const savedTop = await navigateVia(savedLink, 42);
  await appPage.goBack();
  await restored(savedLink, savedTop, false);
  await appPage.goBack();
  await expect(appPage).toHaveURL(/\/tasks\/history-task-27$/);
  await appPage.goBack();
  await restored(queuedRow, queuedTop, true);
  await appPage.goForward();
  await expect(appPage).toHaveURL(/\/tasks\/history-task-27$/);
  await appPage.goForward();
  await restored(savedLink, savedTop, false);
});

for (const cancel of [false, true]) {
  test(cancel ? "does not jump when the user scrolls during a cold Back" : "restores a saved-version link after a cold Back", async ({ appPage, isMobile }) => {
    test.skip(isMobile, "Desktop saved-version history");
    await appPage.clock.install();
    let release!: () => void;
    const heldResponse = new Promise<void>((resolve) => { release = resolve; });
    const reads = await mockLocalProject(appPage, async (read) => { if (read === 2) await heldResponse; });
    try {
      await open(appPage, "/tasks");
      await appPage.getByRole("region", { name: "本机项目" }).getByRole("link", { name: "History Demo" }).click();
      const outlet = appPage.getByTestId("workspace-outlet");
      const versions = appPage.getByTestId("project-versions");
      const link = versions.locator('a[href="/tasks/history-task-42"]');
      await expect(link).toBeVisible();
      const offset = () => outlet.evaluate((node) => node.scrollTop);
      await link.evaluate((node) => node.scrollIntoView({ block: "center" }));
      await link.focus();
      await expect(link).toBeInViewport({ ratio: 0.9 });
      await expect.poll(offset).toBeGreaterThan(500);
      const previous = await offset();
      await appPage.keyboard.press("Enter");
      await expect(appPage).toHaveURL(/\/tasks\/history-task-42$/);
      await expect(appPage.getByTestId("task-detail-header")).toBeVisible();

      // The page has no ProjectVersions subscriber in task detail. Expire the
      // real QueryClient cache without waiting five minutes on the CI runner.
      await appPage.clock.fastForward(5 * 60_000 + 1_000);
      await appPage.goBack();
      await expect(appPage).toHaveURL((url) => url.pathname + url.search === projectPath);
      await expect.poll(reads).toBe(2);
      await expect(appPage.getByText("正在读取本机保存记录…")).toBeVisible();
      await expect(versions).toHaveCount(0);
      await expect.poll(offset).toBe(0);

      if (cancel) {
        await outlet.hover();
        await outlet.evaluate((node) => {
          node.addEventListener("wheel", () => node.setAttribute("data-saw-wheel", "yes"), { once: true });
        });
        await appPage.mouse.wheel(0, 400);
        await expect(outlet).toHaveAttribute("data-saw-wheel", "yes");
      }
      release();
      await expect(versions.getByText("当前可用版本")).toBeVisible();
      await appPage.evaluate(() => new Promise<void>((resolve) =>
        requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
      ));
      if (cancel) {
        await expect.poll(offset).toBe(0);
        await expect(link).not.toBeInViewport();
      } else {
        await expect.poll(async () => Math.abs((await offset()) - previous)).toBeLessThanOrEqual(2);
        await expect(link).toBeInViewport({ ratio: 0.9 });
      }
    } finally {
      release();
    }
  });
}
