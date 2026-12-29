import { act, cleanup, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { InboxPage } from "@/routes/inbox";
import { renderWithProviders } from "./test-utils";

let complete: (success: boolean) => void;
let posts: unknown[];
let items: unknown[];

beforeEach(() => {
  items = [];
  posts = [];
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
  vi.stubGlobal("fetch", vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
    const url = new URL(input instanceof Request ? input.url : String(input), "http://127.0.0.1:8766");
    if (url.pathname !== "/api/inbox") throw new Error("Unexpected request: " + url.pathname);
    if (init?.method !== "POST") return Response.json({ items });
    const body = JSON.parse(String(init.body)) as { objective: string };
    posts.push(body);
    return new Promise<Response>((resolve) => {
      complete = (success) => {
        const item = { id: "captured-a", title: body.objective, objective: body.objective, status: "CAPTURED" };
        if (success) items = [item];
        resolve(success ? Response.json(item) : Response.json({}, { status: 503 }));
      };
    });
  }));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

it.each([
  { changes: ["正在写下一条"], remaining: "正在写下一条", success: true },
  { changes: ["重写中", "第一条"], remaining: "第一条", success: true },
  { changes: [], remaining: "", success: true },
  { changes: ["仍在写的新草稿"], remaining: "仍在写的新草稿", success: false },
])("keeps revision-local draft text on completion ($changes, success=$success)", async ({ changes, remaining, success }) => {
  const user = userEvent.setup();
  renderWithProviders(<InboxPage />);
  const input = screen.getByRole("textbox", { name: "描述想法" });
  await user.type(input, "第一条");
  await user.click(screen.getByRole("button", { name: "捕获想法" }));
  await waitFor(() => expect(posts).toEqual([{ objective: "第一条" }]));

  for (const replacement of changes) {
    await user.clear(input);
    await user.type(input, replacement);
  }
  await act(async () => { complete(success); });
  if (success) expect(await screen.findByTestId("inbox-item-captured-a")).toBeVisible();
  else expect(await screen.findByTestId("inbox-error")).toBeVisible();

  expect(input).toHaveValue(remaining);
  if (changes.length) expect(input).toHaveFocus();
  expect(posts).toEqual([{ objective: "第一条" }]);
});
