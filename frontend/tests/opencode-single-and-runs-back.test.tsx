import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import { renderWithProviders } from "./test-utils";
import { RunsPage } from "@/routes/runs";
import { runtimeMessage } from "@/lib/runtime-labels";
import { createGoalDraft } from "@/lib/goal-start-operation";

beforeEach(() => {
  window.sessionStorage.clear();
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
});

afterEach(() => {
  window.sessionStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("opencode single mode, timeout labels, and /runs back button", () => {
  it("sends orchestration_mode='single' for single-model OpenCode goals instead of sequential_team", async () => {
    let sentBody: Record<string, unknown> | undefined;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/api/goals") && init?.method === "POST") {
          sentBody = JSON.parse(String(init.body));
          return new Response(JSON.stringify({
            id: "goal-oc-single",
            title: "只读检查",
            objective: "只读查看现在系统的记忆系统",
            repository: "dddd2024/Nerelan",
            status: "DRAFT",
            revision: 1,
            executor_kind: "opencode",
            orchestration_mode: "single",
            binding_ref: "deepseek-v4.1-flash-free",
            tasks: [],
            acceptance_criteria: [],
            artifact_digest: "",
            window_id: "",
            created_at: "2026-12-21T00:00:00Z",
            updated_at: "2026-12-21T00:00:00Z",
          }), { status: 200 });
        }
        return new Response(JSON.stringify([]), { status: 200 });
      }),
    );

    await createGoalDraft({
      objective: "只读查看现在系统的记忆系统",
      repository: "dddd2024/Nerelan",
      executorKind: "opencode",
      bindingRef: "deepseek-v4.1-flash-free",
      teamMode: false,
      autonomyHours: 2,
      operationId: "op-single-oc-01",
    });

    expect(sentBody?.orchestration_mode).toBe("single");
    expect(sentBody?.executor_kind).toBe("opencode");
    expect(sentBody?.binding_ref).toBe("deepseek-v4.1-flash-free");
  });

  it("localizes planner_failed:opencode_timeout:600 and stalled/rate-limit codes clearly", () => {
    expect(runtimeMessage("planner_failed:opencode_timeout:600").label).toContain("OpenCode 无响应或限流等待过久");
    expect(runtimeMessage("opencode_timeout:600").label).toContain("执行超过时间上限");
    expect(runtimeMessage("opencode_stalled:120").label).toContain("长时间没有任何输出");
    expect(runtimeMessage("lease_gone_during_rate_limit_wait").label).toContain("限流");
  });

  it("renders a prominent back button on /runs linking back to the goal when ?goal= is present", async () => {
    renderWithProviders(<RunsPage />, { initialEntries: ["/runs?goal=goal-abc"] });
    const back = await screen.findByTestId("runs-back-button");
    expect(back).toHaveAttribute("href", "/?goal=goal-abc");
    expect(back).toHaveTextContent("← 返回目标");
  });

  it("renders a back button on /runs linking home when no ?goal= is present", async () => {
    renderWithProviders(<RunsPage />, { initialEntries: ["/runs"] });
    await waitFor(() => {
      expect(screen.getByTestId("runs-back-button")).toHaveAttribute("href", "/");
    });
    expect(screen.getByTestId("runs-back-button")).toHaveTextContent("← 返回");
  });
});
