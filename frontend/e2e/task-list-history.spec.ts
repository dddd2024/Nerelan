import type { Page } from "@playwright/test";
import { expect, open, test } from "./fixtures";

const projectPath = "/tasks?repository=fixture%2Fprimary";
const taskRows = Array.from({ length: 81 }, (_, index) => ({
  id: `history-task-${index}`,
  title: `History task ${index}`,
  repository: index < 80 ? "fixture/primary" : "fixture/outside",
  status: index < 30 ? "QUEUED" : undefined,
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
    await expect(inbox.getByTestId(`task-card-history-task-${id}`)).toBeFocused();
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

async function mockLocalProject(
  appPage: Page,
  beforeVersions?: (read: number) => Promise<void>,
  replaceSavedVersion?: (read: number) => boolean,
  shortenVersions?: (read: number) => boolean,
) {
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
    // Keep the destination and layout unchanged, but optionally replace the
    // underlying receipt. A same-href link is not the same saved version.
    const response = replaceSavedVersion?.(read)
      ? { ...overview, older: overview.older.map(item => item.task_id === "history-task-42"
        ? { ...item, commit_sha: "c".repeat(40) } : item) }
      : overview;
    // Exclude unavailable saved records, but keep the exact receipt for
    // history-task-42 as the last remaining older version.
    const shorter = response.older.slice(11, 19);
    await route.fulfill({ json: shortenVersions?.(read)
      ? { ...response, older: shorter, unavailable: response.older.length - shorter.length }
      : response });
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
    await expect(row).toBeFocused();
  };
  const navigateVia = async (row: typeof queuedRow, id: number) => {
    await row.evaluate((node) => node.scrollIntoView({ block: "center" }));
    await row.focus();
    await expect(row).toBeFocused();
    await expect(row).toBeInViewport({ ratio: 0.9 });
    await expect.poll(scrollTop).toBeGreaterThan(500);
    await appPage.evaluate(() => new Promise<void>((resolve) =>
      requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
    ));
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

  // The visible nested task card and saved-version link lead to the exact
  // same task URL. Restore the VersionLinks anchor itself, not the card.
  await history.locator(":scope > summary").click();
  await queue.locator(":scope > summary").click();
  const sameHrefCard = history.getByTestId("task-card-history-task-42");
  await expect(sameHrefCard).toBeVisible();
  await expect(sameHrefCard).toHaveAttribute("href", "/tasks/history-task-42");
  const sharedTop = await navigateVia(savedLink, 42);
  await appPage.goBack();
  await restored(savedLink, sharedTop, true);
  await expect(sameHrefCard).not.toBeFocused();
});

for (const mode of ["restore", "wheel", "tab", "palette", "navigation", "timeout", "changed-version", "shorter-list", "offline-reconnect"] as const) {
  test(`saved-version focus after a cold Back: ${mode}`, async ({ appPage, isMobile }) => {
    test.skip(isMobile, "Desktop saved-version history");
    await appPage.clock.install();
    let release!: () => void;
    const heldResponse = new Promise<void>((resolve) => { release = resolve; });
    // Signal-aware reads may restart on initial mount. Gate the Back phase only.
    let returning = false;
    let pausedMarker = false;
    const reads = await mockLocalProject(appPage,
      async () => { if (returning) await heldResponse; },
      () => returning && mode === "changed-version",
      () => returning && mode === "shorter-list",
    );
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
      await expect(link).toBeFocused();
      await expect(link).toBeInViewport({ ratio: 0.9 });
      await expect.poll(offset).toBeGreaterThan(500);
      await appPage.evaluate(() => new Promise<void>((resolve) =>
        requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
      ));
      const previous = await offset();
      await appPage.keyboard.press("Enter");
      await expect(appPage).toHaveURL(/\/tasks\/history-task-42$/);
      await expect(appPage.getByTestId("task-detail-header")).toBeVisible();

      // The page has no ProjectVersions subscriber in task detail. Expire the
      // real QueryClient cache without waiting five minutes on the CI runner.
      await appPage.clock.fastForward(5 * 60_000 + 1_000);
      const beforeBack = reads();
      returning = true;
      if (mode === "offline-reconnect") {
        await appPage.context().setOffline(true);
        await expect.poll(() => appPage.evaluate(() => navigator.onLine)).toBe(false);
      }
      await appPage.goBack();
      await expect(appPage).toHaveURL((url) => url.pathname + url.search === projectPath);
      if (mode === "offline-reconnect") {
        // A cold query is pending but has no request while the browser is offline.
        // Check this before reconnecting; do not release the version response yet.
        await expect(appPage.getByTestId("tasks-page")).toBeVisible();
        await expect(versions).toHaveCount(0);
        await expect.poll(offset).toBe(0);
        await appPage.evaluate(() => new Promise<void>((resolve) =>
          requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
        ));
        expect(reads()).toBe(beforeBack);
        pausedMarker = await appPage.getByText("正在读取本机保存记录…").isVisible();
        await appPage.context().setOffline(false);
        await expect.poll(() => appPage.evaluate(() => navigator.onLine)).toBe(true);
      }
      await expect.poll(reads).toBeGreaterThan(beforeBack);
      await expect(appPage.getByText("正在读取本机保存记录…")).toBeVisible();
      await expect(versions).toHaveCount(0);
      await expect.poll(offset).toBe(0);

      if (mode === "wheel") {
        await outlet.hover();
        await outlet.evaluate((node) => {
          node.addEventListener("wheel", () => node.setAttribute("data-saw-wheel", "yes"), { once: true });
        });
        await appPage.mouse.wheel(0, 400);
        await expect(outlet).toHaveAttribute("data-saw-wheel", "yes");
      } else if (mode === "tab") {
        // Tabbing in the sidebar is genuine user navigation, too. It must
        // not cause a delayed restoration to steal focus into the workspace.
        const sidebarGoal = appPage.getByTestId("sidebar-nav-目标");
        await sidebarGoal.focus();
        await expect(sidebarGoal).toBeFocused();
        await appPage.keyboard.press("Tab");
        await expect(sidebarGoal).not.toBeFocused();
      } else if (mode === "palette") {
        // Open the actual sibling command palette via its platform shortcut,
        // not a simulated focus event. Its search input must retain focus.
        const modifier = await appPage.evaluate(() => /Mac|iPhone|iPad/.test(navigator.platform) ? "Meta" : "Control");
        await appPage.keyboard.press(`${modifier}+k`);
        await expect(appPage.getByTestId("conversation-panel").getByRole("dialog")).toBeVisible();
        await expect(appPage.getByTestId("task-search-input")).toBeFocused();
      } else if (mode === "navigation") {
        // Leaving the list disposes of its observer and timeout.
        await appPage.goForward();
        await expect(appPage).toHaveURL(/\/tasks\/history-task-42$/);
        await expect(appPage.getByTestId("task-detail-header")).toBeVisible();
        release();
        await appPage.clock.fastForward(4_001);
        await expect(appPage.getByTestId("task-detail-header")).toBeVisible();
        await expect(link).toHaveCount(0);
        expect(await appPage.evaluate(() => document.activeElement?.hasAttribute("data-task-list-saved-version-focus"))).toBe(false);
        return;
      } else if (mode === "timeout") {
        await appPage.clock.fastForward(4_001);
      }
      const afterIntent = await offset();
      release();
      await expect(versions.getByText("当前可用版本")).toBeVisible();
      await appPage.evaluate(() => new Promise<void>((resolve) =>
        requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
      ));
      if (mode === "wheel" || mode === "tab" || mode === "palette" || mode === "timeout") {
        await expect.poll(async () => Math.abs((await offset()) - afterIntent)).toBeLessThanOrEqual(2);
        await expect(link).not.toBeInViewport();
        await expect(link).not.toBeFocused();
        if (mode === "palette") await expect(appPage.getByTestId("task-search-input")).toBeFocused();
      } else if (mode === "shorter-list") {
        await expect(versions).toContainText("有 16 条保存记录暂时无法核对");
        const maxOffset = await outlet.evaluate((node) => node.scrollHeight - node.clientHeight);
        expect(maxOffset).toBeGreaterThan(0);
        expect(maxOffset).toBeLessThan(previous);
        await expect.poll(offset).toBe(maxOffset);
        await expect(link).toBeFocused();
        await expect(link).toBeInViewport({ ratio: 0.9 });
      } else {
        await expect.poll(async () => Math.abs((await offset()) - previous)).toBeLessThanOrEqual(2);
        await expect(link).toBeInViewport({ ratio: 0.9 });
        if (mode === "restore" || mode === "offline-reconnect") await expect(link).toBeFocused();
        else await expect(link).not.toBeFocused();
        // On V5 without the pending marker the business assertions above fail:
        // Back has already clamped against an empty, temporarily paused layout.
        if (mode === "offline-reconnect") expect(pausedMarker).toBe(true);
      }
    } finally {
      release();
      if (mode === "offline-reconnect") await appPage.context().setOffline(false);
    }
  });
}

test("restores a nested task after Back and keyboard retry of a delayed 503", async ({ appPage, isMobile }) => {
  test.skip(isMobile, "Desktop task history");
  await appPage.clock.install();
  let phase: "initial" | "back" | "retry" = "initial";
  let release!: () => void;
  const held = new Promise<void>((resolve) => { release = resolve; });
  await mockLocalProject(appPage, async () => { if (phase === "back") await held; });
  const reads: string[] = [];
  await appPage.route("**/__history-tasks", async (route) => {
    expect(route.request().method()).toBe("GET");
    reads.push(phase);
    if (phase === "back") {
      await new Promise((resolve) => setTimeout(resolve, 120));
      return route.fulfill({ status: 503, json: { error: "unavailable" } });
    }
    return route.fulfill({ json: taskRows });
  });
  await appPage.route(/\/src\/lib\/task-client\.ts(?:\?t=\d+)?$/, (route) => route.fulfill({
    contentType: "text/javascript",
    body: `export * from "/src/lib/task-client.ts?history-original";
      export async function fetchTasks() {
        const response = await fetch("/__history-tasks");
        if (!response.ok) throw new Error("HTTP " + response.status);
        return response.json();
      }`,
  }));
  const history = appPage.getByTestId("project-task-history");
  const queue = history.getByTestId("section-queued");
  const row = queue.getByTestId("task-card-history-task-27");
  const offset = () => appPage.getByTestId("workspace-outlet").evaluate((node) => node.scrollTop);
  const key = () => appPage.evaluate(() => window.history.state.key);
  try {
    await open(appPage, "/tasks");
    await appPage.getByRole("region", { name: "本机项目" }).getByRole("link", { name: "History Demo" }).click();
    await expect(appPage.getByTestId("project-versions")).toBeVisible();
    await history.locator(":scope > summary").click();
    await queue.locator(":scope > summary").click();
    await row.evaluate((node) => node.scrollIntoView({ block: "center" }));
    await row.focus();
    const top = await offset();
    const entry = await key();
    expect(top).toBeGreaterThan(500);
    await appPage.keyboard.press("Enter");
    await expect(appPage.getByTestId("task-detail-header")).toBeVisible();
    await appPage.clock.fastForward(301_000);
    phase = "back";
    await appPage.goBack();
    const retry = history.getByRole("button", { name: "重试" });
    await expect(retry).toBeVisible();
    await expect(history).toContainText("503");
    release();
    await expect(appPage.getByTestId("project-versions")).toBeVisible();
    await history.locator(":scope > summary").focus();
    await appPage.keyboard.press("Tab");
    await expect(retry).toBeFocused();
    phase = "retry";
    await appPage.keyboard.press("Enter");
    await expect(history.getByTestId("task-inbox").getByTestId("task-card-history-task-42")).toBeAttached();
    await expect(appPage).toHaveURL((url) => url.pathname + url.search === projectPath);
    expect(await key()).toBe(entry);
    expect(reads.filter((read) => read === "retry")).toHaveLength(1);
    await expect(row).toBeFocused();
    await expect(row).toBeVisible();
    await expect.poll(async () => Math.abs(await offset() - top)).toBeLessThanOrEqual(2);
  } finally {
    release();
  }
});
