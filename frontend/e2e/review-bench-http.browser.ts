import { expect, test, type Page } from "@playwright/test";

const APP = "http://127.0.0.1:46290";
const API = "http://127.0.0.1:8766";
const repo = "example/review-bench";
const title = "修正范围校验：保留上端点";
const changedPaths = ["src/range-check.ts", "tests/range-check.test.ts"];
const destination = "https://github.com/example/review-bench/pull/732";
const failed = { status: "FAILED", failure_classification: "github_draft_pr_failed" };
const complete = { status: "COMPLETE", pr_number: 732, pr_url: destination, commit_sha: "b".repeat(40) };
const proof = {
  status: "VERIFIED", verified: true, base_commit: "a".repeat(40), head: complete.commit_sha,
  tree: "c".repeat(40), contract_digest: "d".repeat(64), result_digest: "e".repeat(64),
  checks: [{ profile_id: "npm_test", working_directory: ".", exit_code: 0, timed_out: false,
    test_report: { format: "tap", tests: 2, passed: 2, failed: 0, skipped: 0, accepted: true } }],
};

function gate() {
  let release = () => {};
  const wait = new Promise<void>(resolve => { release = resolve; });
  return { wait, release };
}

function textDiff(path: string, tag: string, lines: number) {
  const body = Array.from({ length: lines }, (_, i) => i + 1)
    .flatMap(i => i % 13 === 0 ? [`-export const ${tag}${i} = false;`, `+export const ${tag}${i} = true;`]
      : [` export const ${tag}${i} = ${i};`]);
  return { path, status: "modified", additions: Math.floor(lines / 13), deletions: Math.floor(lines / 13),
    diff: [`--- a/${path}`, `+++ b/${path}`, `@@ -1,${lines} +1,${lines} @@`, ...body].join("\n") };
}

const worker = "packages/worker/src/sync/normalize.ts";
const apiWorker = "packages/api/src/sync/normalize.ts";
const binary = "assets/sync-marker.png";
const absent = "docs/operator-checklist.md";
const files = [
  textDiff("src/sync/read-batch.ts", "batchOption", 182),
  textDiff("packages/cli/src/format-options.ts", "formatOption", 143),
  { path: binary, status: "modified", additions: 0, deletions: 0, diff: `Binary files a/${binary} and b/${binary} differ` },
  { path: absent, status: "modified", additions: 1, deletions: 0 },
  ...Array.from({ length: 27 }, (_, i) => textDiff(`packages/core/src/sync/step-${i}.ts`, "step", 14)),
  textDiff(worker, "workerNormalize", 248),
  textDiff(apiWorker, "apiNormalize", 110),
  textDiff("packages/worker/test/retry.test.ts", "retryOption", 173),
  textDiff("tests/interop/sync.test.ts", "interop", 18),
  { path: "docs/recovery-journal.md", status: "modified", additions: 2, deletions: 1, diff: null },
];

async function fixture(page: Page) {
  const posted = gate(), readback = gate();
  const posts: unknown[] = [];
  let canPublish = true;
  let completeOnServer = false;
  let waitingForReadback = false;
  await page.route("**/*", async route => {
    const req = route.request(), url = new URL(req.url());
    if (url.origin === APP || url.protocol === "data:" || url.protocol === "blob:") return route.continue();
    if (url.origin !== API) return route.abort("blockedbyclient");
    if (url.pathname === "/api/tasks/synth-publish/publish" && req.method() === "POST") {
      posts.push(req.postDataJSON());
      await posted.wait;
      completeOnServer = true;
      return route.fulfill({ json: complete });
    }
    if (req.method() !== "GET") return route.abort("blockedbyclient");
    if (url.pathname === "/api/platform/status") return route.fulfill({ json: {
      service: "reverse-agent-platform-v2",
      autonomy: { autonomy_enabled: true, active_window: {
        id: "window-synthetic-publication", policy_id: "synthetic-publication", status: "ACTIVE",
        expires_at: "2030-01-01T00:00:00Z", repositories: [canPublish ? repo : "example/other"], capabilities: ["open_draft_pr"],
      }}, coordinator: { enabled: false },
    } });
    if (url.pathname === "/api/goals") return route.fulfill({ json: { goals: [] } });
    if (url.pathname === "/api/projects") return route.fulfill({ json: { projects: [] } });
    const match = /^\/api\/tasks\/(synth-(?:publish(?:-denied|-lookalike|-stale|-no-head)?|large|empty|metadata-pr|metadata-local))$/.exec(url.pathname);
    if (!match) return route.abort("blockedbyclient");
    const id = match[1], empty = id === "synth-empty";
    if (id === "synth-publish" && completeOnServer) {
      waitingForReadback = true;
      await readback.wait;
    }
    const publication = id === "synth-publish" ? completeOnServer ? complete : failed
      : id === "synth-publish-denied" ? failed
      : id === "synth-publish-stale" ? { ...complete, commit_sha: "c".repeat(40) }
      : id === "synth-publish-no-head" ? { ...complete, commit_sha: "" }
      : id === "synth-metadata-pr" ? complete : null;
    // The host GET projects file metadata and always serializes diff as "".
    const changes = id === "synth-large" ? files : empty ? [] :
      changedPaths.map(path => id.startsWith("synth-metadata-")
        ? { path, status: "modified", additions: 1, deletions: 1, diff: "" }
        : textDiff(path, "included", 13));
    return route.fulfill({ json: {
      id, title, repository: repo, executor_kind: "opencode", status: "READY_FOR_REVIEW", publication,
      validation_command_id: "approved_functional_checks", functionalValidation: empty ? undefined : proof,
      failure_detail: id === "synth-publish-lookalike" ? "Draft PR publication failed: different_record" : "",
      frontend_task: { id, title, state: "READY_FOR_HUMAN", executor: "opencode", permissionProfile: "CONTROLLER_REVIEW",
        activity: [], changes, testStatus: "PASS", riskTier: "R1", authorityStatus: "APPROVED",
        evidence: empty ? [] : [{ id: "test", category: "功能检查", label: "npm test", value: "2 / 2", status: "pass" }],
      },
    } });
  });
  return { posts, posted, readback, waitingForReadback: () => waitingForReadback,
    denyProject: () => { canPublish = false; }, allowProject: () => { canPublish = true; } };
}

test("publication retry uses the exact files and waits for persisted confirmation", async ({ page: p }) => {
  const server = await fixture(p);
  const banner = p.getByTestId("task-publication-feedback");
  const button = p.getByTestId("task-publication-action").getByRole("button");
  const draft = p.getByTestId("task-draft-pr").getByRole("link");
  try {
    await p.goto("/tasks/synth-publish");
    await expect(banner.getByRole("alert")).toHaveText("上次发布草稿 PR 失败");
    await p.reload();
    await expect(banner.getByRole("alert")).toHaveText("上次发布草稿 PR 失败");
    await expect(p.getByTestId("task-level-one-meta")).toContainText("等待人工审查");
    await expect(p.getByTestId("work-verification")).toHaveText("功能测试通过");
    await expect(button).toHaveAccessibleName("重试发布草稿 PR");
    await button.press("Enter");
    await expect.poll(() => server.posts.length).toBe(1);
    const box = (await button.boundingBox())!;
    await p.mouse.dblclick(box.x + box.width / 2, box.y + box.height / 2);
    await p.keyboard.press("Enter");
    await expect(button).toBeDisabled();
    expect(server.posts).toEqual([{
      window_id: "window-synthetic-publication", base_branch: "main", allowed_paths: changedPaths, title, body: "",
    }]);
    server.posted.release();
    await expect.poll(server.waitingForReadback).toBe(true);
    await expect(draft).toHaveCount(0);
    await expect(button).toBeDisabled();
    server.readback.release();
    await expect(draft).toHaveAttribute("href", destination);
    await expect(p.getByTestId("task-draft-pr-version")).toHaveText("记录版本 bbbbbbbb");
    await expect(p.getByTestId("work-verification")).toHaveText("功能测试通过");
    await expect(banner).toHaveCount(0);
    await p.reload();
    await expect(draft).toHaveAttribute("href", destination);
    expect(server.posts).toHaveLength(1);

    server.denyProject();
    const status = p.waitForResponse(url => url.url() === API + "/api/platform/status");
    await p.goto("/tasks/synth-publish-denied");
    await status;
    await expect(banner.getByRole("alert")).toHaveText("上次发布草稿 PR 失败");
    await expect(button).toHaveCount(0);
    await p.goto("/tasks/synth-publish-lookalike");
    await expect(p.getByRole("heading", { name: title })).toBeVisible();
    await expect(banner).toHaveCount(0);
  } finally {
    server.posted.release();
    server.readback.release();
  }
});

test("large review keeps the selected file and exact reading position across evidence and permissions", async ({ page: p }) => {
  test.setTimeout(60_000);
  await fixture(p);
  await p.goto("/tasks/synth-large");
  const changes = p.getByRole("tab", { name: "改动", exact: true });
  const checks = p.getByRole("tab", { name: "检查与证据", exact: true });
  const auth = p.getByRole("tab", { name: "授权", exact: true });
  const pane = p.getByRole("tabpanel");
  const search = pane.getByRole("searchbox", { name: "筛选变更文件" });
  const rows = pane.getByTestId(/^changes-file-/);
  await expect(rows).toHaveCount(36);
  await search.fill("normalize.ts");
  await expect(rows).toHaveCount(2);
  await search.fill(worker);
  await expect(rows).toHaveCount(1);
  await expect(pane.getByTestId("changes-file-" + worker)).toBeVisible();
  await search.fill("");
  const item = pane.getByTestId("changes-file-" + worker);
  await item.click();
  const line = pane.getByTestId("diff-viewer").getByText("export const workerNormalize186 = 186;", { exact: true });
  await line.scrollIntoViewIfNeeded();
  const top = () => p.getByTestId("task-detail").evaluate(el => el.scrollTop);
  const y = () => line.evaluate(el => Math.round(el.getBoundingClientRect().top));
  const before = { top: await top(), y: await y() };
  expect(before.top).toBeGreaterThan(1000);
  const sticky = (await checks.boundingBox())!;
  expect(sticky.y).toBeGreaterThanOrEqual(0);
  expect(sticky.y + sticky.height).toBeLessThan(p.viewportSize()!.height);
  await p.mouse.click(sticky.x + sticky.width / 2, sticky.y + sticky.height / 2);
  const evidence = pane.getByRole("button", { name: /功能检查/ });
  await evidence.press("Enter");
  await expect(pane.getByText("2 / 2")).toBeVisible();
  await checks.focus();
  await p.keyboard.press("End");
  await expect(auth).toBeFocused();
  await p.keyboard.press("Tab");
  const edit = pane.getByRole("button", { name: "编辑权限" });
  await expect(edit).toBeFocused();
  await p.keyboard.press("Enter");
  const dialog = p.getByRole("dialog");
  await expect(dialog).toBeVisible();
  await dialog.getByRole("button", { name: "关闭", exact: true }).press("Enter");
  await expect(edit).toBeFocused();
  await auth.focus();
  await p.keyboard.press("Home");
  await expect(changes).toBeFocused();
  await expect.poll(top).toBe(before.top);
  expect(await y()).toBe(before.y);
  await expect(item).toHaveAttribute("aria-expanded", "true");
  await expect(p.getByTestId("task-detail")).toHaveJSProperty("scrollWidth",
    await p.getByTestId("task-detail").evaluate(el => el.clientWidth));
  await pane.getByTestId("changes-file-" + binary).click();
  await expect(pane.getByText(/Binary files.*differ/)).toBeVisible();
  const missing = pane.getByTestId("changes-file-" + absent);
  await expect(missing).toHaveText(/差异未提供/);
  await expect(missing).not.toHaveAttribute("aria-expanded");
  await expect(missing).toHaveJSProperty("tagName", "DIV");

  await p.goto("/tasks/synth-empty");
  await expect(p.getByTestId("work-verification")).toHaveJSProperty("tagName", "SMALL");
  await p.getByRole("tab", { name: "检查与证据", exact: true }).press("Enter");
  await expect(pane).toHaveText("暂无证据记录。");
  await expect(p.getByTestId("task-publication-action")).toHaveCount(0);
});


test("recorded PR SHA controls proof wording and metadata-only files never pretend to expand", async ({ page: p }) => {
  await fixture(p);
  const version = p.getByTestId("task-draft-pr-version");
  const check = p.getByTestId("work-verification");
  for (const [id, label] of [["synth-publish-stale", "记录版本 cccccccc"], ["synth-publish-no-head", ""]] as const) {
    await p.goto("/tasks/" + id);
    await expect(p.getByRole("heading", { name: title })).toBeVisible();
    if (label) await expect(version).toHaveText(label);
    else await expect(version).toHaveCount(0);
    await expect(check).toHaveText("测试未与此 PR 版本核对");
    await expect(p.getByText("功能测试通过", { exact: true })).toHaveCount(0);
  }
  for (const withPR of [true, false]) {
    await p.goto(withPR ? "/tasks/synth-metadata-pr" : "/tasks/synth-metadata-local");
    const panel = p.getByRole("tabpanel");
    const note = panel.getByTestId("changes-metadata-only");
    await expect(note).toContainText("当前只收到变更文件清单。");
    const filesLink = note.getByRole("link", { name: "在 GitHub 查看差异" });
    await expect(panel.getByTestId(/^changes-file-/)).toHaveCount(changedPaths.length);
    await expect(panel.getByRole("button", { name: /range-check/ })).toHaveCount(0);
    await expect(panel.getByTestId("diff-viewer")).toHaveCount(0);
    const link = p.getByTestId("task-draft-pr").getByRole("link");
    if (withPR) {
      await expect(link).toHaveAccessibleName("PR #732");
      await expect(filesLink).toHaveAttribute("href", destination + "/files");
      await expect(link).toHaveAttribute("href", destination);
      await expect(version).toHaveText("记录版本 bbbbbbbb");
      await expect(check).toHaveText("功能测试通过");
    } else {
      await expect(link).toHaveCount(0);
      await expect(filesLink).toHaveCount(0);
    }
  }
});
