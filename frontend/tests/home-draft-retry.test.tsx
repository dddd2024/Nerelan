import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Route, Routes, useLocation } from "react-router";
import { afterEach, expect, it, vi } from "vitest";
import { HomePage } from "@/routes/home";
import { renderWithProviders } from "./test-utils";

function ReviewLocation() {
  return <output>{useLocation().search}</output>;
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  window.localStorage.clear();
  window.sessionStorage.clear();
});

it("retries the same automatic draft from Home and navigates to review without starting work", async () => {
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
  const writes: { path: string; body: Record<string, unknown> }[] = [];
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    const path = new URL(url).pathname;
    if (!init?.method || init.method === "GET") {
      return Response.json(path === "/api/goals" ? { goals: [] } : {}, { status: path === "/api/goals" ? 200 : 503 });
    }
    const body = JSON.parse(String(init.body));
    writes.push({ path, body });
    if (writes.length === 1) throw new Error("lost draft response");
    return Response.json({ ...body, id: "draft-1", revision: 1, status: "DRAFT", task_links: [] }, { status: 201 });
  });
  const user = userEvent.setup();
  renderWithProviders(
    <Routes>
      <Route path="/" element={<HomePage />} />
      <Route path="/approvals" element={<ReviewLocation />} />
    </Routes>,
  );
  await user.type(screen.getByLabelText("描述最终目标"), "检查自动路由草稿恢复");
  const submit = screen.getByLabelText("创建并审阅目标");
  await user.click(submit);
  await waitFor(() => expect(writes).toHaveLength(1));
  await waitFor(() => expect(submit).toBeEnabled());
  await user.click(submit);
  await screen.findByText("?goal=draft-1");
  expect(writes).toHaveLength(2);
  expect(writes[0]).toEqual(writes[1]);
  expect(writes[0]).toMatchObject({
    path: "/api/goals",
    body: { orchestration_mode: "agent_team", binding_ref: "", idempotency_key: expect.stringMatching(/^ui-goal-/) },
  });
});
