import { afterEach, describe, it, expect, vi } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithProviders } from "./test-utils";
import { DiffViewer } from "@/components/diff-viewer";
import { ChangesPanel } from "@/components/changes-panel";
import type { ChangedFile } from "@/types";

const diff = `--- a/a.ts
+++ b/a.ts
@@ -1,3 +1,4 @@
 line
-removed
+added
+added2
`;

describe("diff viewer", () => {
  it("renders added and removed lines with tokens instead of hardcoded colors", () => {
    const { container } = renderWithProviders(<DiffViewer diff={diff} />);
    expect(screen.getByTestId("diff-viewer")).toBeInTheDocument();
    const added = container.querySelectorAll(".bg-ra-status-success\\/15");
    const removed = container.querySelectorAll(".bg-ra-status-error\\/15");
    expect(added.length).toBeGreaterThan(0);
    expect(removed.length).toBeGreaterThan(0);
    // Theme-token only: no OpenHands-era hex may survive in the diff surface.
    expect(container.innerHTML).not.toMatch(/#[0-9A-Fa-f]{6}/);
  });

  it("renders hunk header", () => {
    const { container } = renderWithProviders(<DiffViewer diff={diff} />);
    const hunk = container.querySelectorAll(".bg-ra-text-tertiary\\/15");
    expect(hunk.length).toBeGreaterThan(0);
  });
});

describe("changes panel", () => {
  const changes: ChangedFile[] = [
    {
      path: "src/a.ts",
      status: "modified",
      additions: 2,
      deletions: 1,
      diff,
    },
  ];

  it("shows totals and per-file additions/deletions", () => {
    renderWithProviders(<ChangesPanel changes={changes} />);
    expect(screen.getAllByText("+2").length).toBeGreaterThan(0);
    expect(screen.getAllByText("-1").length).toBeGreaterThan(0);
    expect(screen.getByTestId("changes-file-src/a.ts")).toBeInTheDocument();
  });

  it("expands diff on click", async () => {
    const user = userEvent.setup();
    renderWithProviders(<ChangesPanel changes={changes} />);
    const btn = screen.getByTestId("changes-file-src/a.ts");
    await user.click(btn);
    expect(screen.getByTestId("diff-viewer")).toBeInTheDocument();
  });

  it("shows empty state with no changes", () => {
    renderWithProviders(<ChangesPanel changes={[]} />);
    expect(screen.getByTestId("changes-empty")).toBeInTheDocument();
  });
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

it("numbers both sides of separate edits, including lines that begin with plus or minus", () => {
  renderWithProviders(<DiffViewer diff={"@@ -2,2 +2,2 @@\n old\n---removed\n+++added\n@@ -12,0 +13,1 @@\n+more"} />);
  expect(screen.getByText("---removed").parentElement).toHaveTextContent("3---removed");
  expect(screen.getByText("+++added").parentElement).toHaveTextContent("3+++added");
  expect(screen.getByText("+more").parentElement).toHaveTextContent("13+more");
  expect(screen.getByText("+++added").parentElement).toHaveClass("text-ra-status-success");
});

it("loads only the opened file and drops stale content when the version changes", async () => {
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
  const preview = { path: "清单.txt", task_id: "example", source: "workspace", reason: "", diff, truncated: true };
  const fetch = vi.fn().mockResolvedValueOnce(Response.json(preview))
    .mockResolvedValueOnce(Response.json({ ...preview, source: "saved", diff: "@@ -0,0 +1 @@\n+final", truncated: false }));
  vi.stubGlobal("fetch", fetch);
  const changes: ChangedFile[] = [{ path: "清单.txt", additions: 2, deletions: 1, status: "modified", diff: "" }];
  const view = renderWithProviders(<ChangesPanel taskId="example" changes={changes} version="before" />);
  expect(fetch).not.toHaveBeenCalled();
  await userEvent.click(screen.getByTestId("changes-file-清单.txt"));
  expect(await screen.findByText("+added")).toBeVisible();
  expect(screen.getByText(/仅展示部分/)).toBeVisible();
  expect(fetch.mock.calls[0][0]).toMatch(/\/api\/tasks\/example\/changes\/0$/);
  view.rerender(<ChangesPanel taskId="example" changes={changes} version="after" />);
  expect(await screen.findByText("+final")).toBeVisible();
  expect(screen.queryByText("+added")).toBeNull();
  expect(screen.getByText("保存时的改动")).toBeVisible();
});

it("shows a useful reason for protected content and rejects a path mismatch", async () => {
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
  const preview = { path: "a.txt", task_id: "t", source: "", reason: "protected", diff: "" };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json({ ...preview, path: "not-a", diff: "+wrong" }))
    .mockResolvedValueOnce(Response.json(preview)));
  renderWithProviders(<ChangesPanel taskId="t" changes={[
    { path: "a.txt", additions: 1, deletions: 0, status: "modified", diff: "" },
  ]} />);
  await userEvent.click(screen.getByTestId("changes-file-a.txt"));
  await userEvent.click(await screen.findByRole("button", { name: "重新读取" }));
  expect(await screen.findByText(/可能包含私密内容/)).toBeVisible();
  expect(screen.queryByText("+wrong")).toBeNull();
});
