import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithProviders } from "./test-utils";
import { ResourceDiagnostics } from "@/components/resource-diagnostics";
import { ModelCatalog } from "@/components/model-catalog";
import { Sidebar } from "@/components/sidebar";
import { TasksPage } from "@/routes/tasks";
import { ApprovalsPage } from "@/routes/approvals";
import { RunsPage } from "@/routes/runs";
import { normalizeResourceOverview } from "@/lib/resources";
import { CLIENT_CREDENTIAL_MISSING } from "@/lib/http-errors";
import { getRouteTitle, RouteDocumentTitle } from "@/lib/route-title";
import { PlatformClientError } from "@/lib/platform-client";
import {
  getDefaultModelControlClient,
  resetDefaultModelControlClientForTests,
} from "@/lib/model-control-client";

beforeEach(() => {
  resetDefaultModelControlClientForTests();
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("ui six polish fixes", () => {
  it("formats observedAt as local time and omits unknown service/instance fields in ResourceDiagnostics", () => {
    const iso = "2026-12-20T12:34:56.000Z";
    const expected = new Date(Date.parse(iso)).toLocaleString("zh-CN", {
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    });
    const overview = normalizeResourceOverview({
      resources: [
        {
          connection_id: "conn-1",
          name: "Conn 1",
          enabled: true,
          credential: { kind: "account_login", configured: true },
          bindings: [],
          token_usage: { tasks_with_tokens: 1, input: 10, output: 5 },
          quota: { state: "OBSERVED", observed_at: iso, windows: [{ label: "5h", used_percent: 12 }] },
        },
      ],
    });
    renderWithProviders(<ResourceDiagnostics overview={overview} />);

    const origin = screen.getByTestId("diagnostics-origin");
    expect(origin).not.toHaveTextContent("unknown");
    const quotaRow = screen.getByTestId("diagnostic-quota-total");
    expect(quotaRow).toHaveTextContent(`读数时间 ${expected}`);
    expect(quotaRow).not.toHaveTextContent(iso);
  });

  it("closes the sidebar More menu when Escape is pressed", async () => {
    const user = userEvent.setup();
    renderWithProviders(
      <Sidebar
        onNewTask={vi.fn()}
        onOpenConversationPanel={vi.fn()}
        onConversationPanelClose={vi.fn()}
        conversationPanelOpen={false}
      />,
    );
    const menu = screen.getByTestId("sidebar-menu") as HTMLDetailsElement;
    expect(menu.open).toBe(false);

    await user.click(menu.querySelector("summary")!);
    expect(menu.open).toBe(true);

    await user.keyboard("{Escape}");
    expect(menu.open).toBe(false);
  });

  it("shows unified 401 credential error and retry button on /tasks", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/api/tasks")) {
          return new Response(JSON.stringify({ error: "unauthorized" }), { status: 401 });
        }
        if (url.includes("/api/platform/status")) {
          return new Response(JSON.stringify({ coordinator: { enabled: true } }), { status: 200 });
        }
        return new Response(JSON.stringify({}), { status: 200 });
      }),
    );
    renderWithProviders(<TasksPage />);
    expect(await screen.findByTestId("error-state", {}, { timeout: 3000 })).toHaveTextContent(CLIENT_CREDENTIAL_MISSING);
    expect(screen.getByRole("button", { name: "重试" })).toBeEnabled();
  });

  it("shows unified 401 credential error and retry button on /approvals", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/api/goals")) {
          return new Response(JSON.stringify({ error: "unauthorized" }), { status: 401 });
        }
        return new Response(JSON.stringify({}), { status: 200 });
      }),
    );
    renderWithProviders(<ApprovalsPage />);
    expect(await screen.findByTestId("error-state", {}, { timeout: 3000 })).toHaveTextContent(CLIENT_CREDENTIAL_MISSING);
    expect(screen.getByRole("button", { name: "重试" })).toBeEnabled();
  });

  it("shows unified 401 credential error, retry button, and hides pagination on /runs when load fails", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/api/runs")) {
          return new Response(JSON.stringify({ error: "unauthorized" }), { status: 401 });
        }
        return new Response(JSON.stringify({}), { status: 200 });
      }),
    );
    renderWithProviders(<RunsPage />);
    const errorEl = await screen.findByTestId("error-state");
    expect(errorEl).toHaveTextContent(CLIENT_CREDENTIAL_MISSING);
    expect(screen.getByRole("button", { name: "重试" })).toBeEnabled();
    expect(screen.queryByRole("navigation", { name: "历史分页" })).not.toBeInTheDocument();
    // Ensure PlatformClientError shape stays consistent
    const err = new PlatformClientError(401, "unauthorized");
    expect(err.message).toBe(CLIENT_CREDENTIAL_MISSING);
  });

  it("deduplicates duplicate (executorId, modelId) bindings in ModelCatalog display without hiding count", async () => {
    const overview = normalizeResourceOverview({
      resources: [
        {
          connection_id: "conn-dup",
          name: "Dup Connection",
          enabled: true,
          bindings: [
            { binding_id: "b-dup-1", executor_id: "opencode", model_id: "mistral-medium-latest", usable: false },
            { binding_id: "b-dup-2", executor_id: "opencode", model_id: "mistral-medium-latest", usable: false },
          ],
        },
      ],
    });
    vi.spyOn(getDefaultModelControlClient(), "getResources").mockResolvedValue(overview);
    renderWithProviders(<ModelCatalog />);

    expect(await screen.findByTestId("catalog-binding-b-dup-1")).toBeInTheDocument();
    expect(screen.queryByTestId("catalog-binding-b-dup-2")).not.toBeInTheDocument();
    expect(screen.getByTestId("catalog-duplicate-count-b-dup-1")).toHaveTextContent("已合并 2 条重复绑定");
  });

  it("updates document.title for sub-routes", () => {
    expect(getRouteTitle("/")).toBe("Nerelan — 我的项目");
    expect(getRouteTitle("/goals")).toBe("目标 — Nerelan");
    expect(getRouteTitle("/tasks")).toBe("任务 — Nerelan");
    expect(getRouteTitle("/tasks/abc-123")).toBe("任务详情 — Nerelan");
    expect(getRouteTitle("/approvals")).toBe("审批与继续 — Nerelan");
    expect(getRouteTitle("/runs")).toBe("运行记录 — Nerelan");
    expect(getRouteTitle("/settings/resources")).toBe("AI 资源与账号 — Nerelan");
    expect(getRouteTitle("/settings/models")).toBe("模型与路由 — Nerelan");
    expect(getRouteTitle("/settings/usage")).toBe("用量与额度 — Nerelan");
    expect(getRouteTitle("/settings/advanced")).toBe("高级配置 — Nerelan");

    renderWithProviders(<RouteDocumentTitle />, { initialEntries: ["/settings/usage"] });
    expect(document.title).toBe("用量与额度 — Nerelan");
  });
});
