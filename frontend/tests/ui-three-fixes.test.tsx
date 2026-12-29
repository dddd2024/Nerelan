import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithProviders } from "./test-utils";
import { SettingsPage } from "@/routes/settings";
import { GoalComposer } from "@/components/goal-composer";
import {
  getDefaultModelControlClient,
  resetDefaultModelControlClientForTests,
} from "@/lib/model-control-client";
import type { Connection, Executor } from "@/schemas/model-access";

const sampleConnections: Connection[] = [
  {
    connectionId: "conn-main",
    name: "主连接",
    provider: "openai-compatible",
    baseUrl: "http://127.0.0.1:4000/v1",
    authMethod: "api_key",
    enabled: true,
    credentialConfigured: true,
    secretStatus: "environment",
    externalSessionStatus: "not_applicable",
  },
];

const sampleExecutors: Executor[] = [
  { executorId: "opencode", name: "OpenCode", operational: true, capabilities: ["model_selection"] },
  { executorId: "codex", name: "Codex", operational: true, capabilities: ["model_selection"] },
  { executorId: "claude_code", name: "Claude Code", operational: false, readinessStatus: "managed_login_unavailable", capabilities: [] },
];

beforeEach(() => {
  window.sessionStorage.clear();
  resetDefaultModelControlClientForTests();
});

afterEach(() => {
  window.sessionStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("ui three fixes", () => {
  it("shows Codex, Claude Code, OpenCode status cards with recheck and refresh-models controls on /settings/models", async () => {
    const client = getDefaultModelControlClient();
    vi.spyOn(client, "listConnections").mockResolvedValue(sampleConnections);
    vi.spyOn(client, "listExecutors").mockResolvedValue(sampleExecutors);
    const listModelsSpy = vi.spyOn(client, "listConnectionModels").mockResolvedValue({
      ok: true,
      status: "ok",
      message: "ok",
      latencyMs: 12,
      models: ["gpt-5-mini", "claude-sonnet-4"],
      autoBound: { created: ["b-new"], reused: [], skippedBlocked: [] },
    });

    const user = userEvent.setup();
    renderWithProviders(<SettingsPage section="models" />);

    expect(await screen.findByTestId("executor-status-panel")).toBeInTheDocument();
    expect(screen.getByTestId("executor-status-card-codex")).toHaveTextContent("Codex");
    expect(screen.getByTestId("executor-status-card-claude_code")).toHaveTextContent("Claude Code");
    expect(screen.getByTestId("executor-status-card-opencode")).toHaveTextContent("OpenCode");
    expect(screen.getByTestId("recheck-executors")).toBeEnabled();
    expect(screen.getByTestId("refresh-models-button")).toBeEnabled();

    await user.click(screen.getByTestId("refresh-models-button"));
    await waitFor(() => expect(listModelsSpy).toHaveBeenCalledWith("conn-main"));
    expect(await screen.findByTestId("refresh-models-status")).toHaveTextContent("发现 2 个模型，自动绑定 1 个新模型");
  });

  it("shows executor status panel and refresh-models button on /settings/resources fallback too", async () => {
    const client = getDefaultModelControlClient();
    vi.spyOn(client, "listConnections").mockResolvedValue(sampleConnections);
    vi.spyOn(client, "listExecutors").mockResolvedValue(sampleExecutors);

    renderWithProviders(<SettingsPage section="resources" />);

    expect(await screen.findByTestId("executor-status-panel")).toBeInTheDocument();
    expect(screen.getByTestId("executor-status-card-codex")).toBeInTheDocument();
    expect(screen.getByTestId("executor-status-card-claude_code")).toBeInTheDocument();
    expect(screen.getByTestId("executor-status-card-opencode")).toBeInTheDocument();
    expect(screen.getByTestId("recheck-executors")).toBeInTheDocument();
    expect(screen.getByTestId("refresh-models-button")).toBeInTheDocument();
  });

  it("shows loading state instead of false empty local connection message and never stacks loading above rendered connections", async () => {
    const client = getDefaultModelControlClient();
    let resolveConnections!: (value: Connection[]) => void;
    let resolveExecutors!: (value: Executor[]) => void;

    vi.spyOn(client, "listConnections").mockImplementation(
      () => new Promise<Connection[]>((resolve) => { resolveConnections = resolve; }),
    );
    vi.spyOn(client, "listExecutors").mockImplementation(
      () => new Promise<Executor[]>((resolve) => { resolveExecutors = resolve; }),
    );

    renderWithProviders(<SettingsPage section="advanced" />);

    // While /api/connections is still pending: no false "当前没有启用的本地连接"
    expect(screen.getByTestId("migration-local")).toHaveTextContent("正在检查");
    expect(screen.getByTestId("migration-local")).not.toHaveTextContent("当前没有启用的本地连接");
    expect(screen.getByTestId("settings-connections-loading")).toBeInTheDocument();

    // Once connections resolve while executors are still pending, do NOT keep loading stacked above the list
    resolveConnections(sampleConnections);
    expect(await screen.findByTestId("connection-item-conn-main")).toBeInTheDocument();
    expect(screen.queryByTestId("settings-connections-loading")).not.toBeInTheDocument();
    expect(screen.queryByText("正在加载…")).not.toBeInTheDocument();
    expect(screen.getByTestId("migration-local")).toHaveTextContent("本地连接已启用");

    resolveExecutors(sampleExecutors);
  });

  it("shows clear error copy and working retry button when /api/connections fails", async () => {
    const client = getDefaultModelControlClient();
    const listConnectionsSpy = vi.spyOn(client, "listConnections")
      .mockRejectedValueOnce(new Error("connection refused"))
      .mockResolvedValueOnce(sampleConnections);
    vi.spyOn(client, "listExecutors").mockResolvedValue(sampleExecutors);

    const user = userEvent.setup();
    renderWithProviders(<SettingsPage section="advanced" />);

    expect(await screen.findByTestId("settings-connections-error")).toHaveTextContent("connection refused");
    expect(screen.getByTestId("migration-local")).toHaveTextContent("数据不可用");
    expect(screen.getByTestId("migration-local-retry")).toBeInTheDocument();
    expect(screen.getByTestId("settings-connections-retry")).toBeInTheDocument();

    await user.click(screen.getByTestId("settings-connections-retry"));
    expect(await screen.findByTestId("connection-item-conn-main")).toBeInTheDocument();
    expect(listConnectionsSpy).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId("migration-local")).toHaveTextContent("本地连接已启用");
  });

  it("renders home model select controls with vertical centering, arrow safe zone, truncation, and intact project name", async () => {
    const client = getDefaultModelControlClient();
    vi.spyOn(client, "listBindings").mockResolvedValue([
      {
        bindingId: "b1",
        name: "very-long-model-name-that-should-truncate-gracefully-without-overlapping-chevron",
        executorId: "opencode",
        connectionId: "conn-main",
        modelId: "very-long-model-name-that-should-truncate-gracefully-without-overlapping-chevron",
        enabled: true,
      },
      {
        bindingId: "b2",
        name: "very-long-model-name-that-should-truncate-gracefully-without-overlapping-chevron (alt)",
        executorId: "opencode",
        connectionId: "conn-alt",
        modelId: "very-long-model-name-that-should-truncate-gracefully-without-overlapping-chevron",
        enabled: true,
      },
    ]);
    vi.spyOn(client, "listExecutors").mockResolvedValue(sampleExecutors);

    const user = userEvent.setup();
    renderWithProviders(<GoalComposer busy={false} onSubmit={vi.fn()} />);

    const modelSelect = await screen.findByTestId("goal-composer-model-select");
    expect(modelSelect).toHaveClass("h-9", "appearance-none", "truncate", "pr-7", "leading-[34px]");

    await waitFor(() => {
      expect(modelSelect.querySelectorAll("option").length).toBeGreaterThan(1);
    });
    const options = Array.from(modelSelect.querySelectorAll("option"));
    await user.selectOptions(modelSelect, options[1].value);

    const providerSelect = await screen.findByTestId("goal-composer-provider-select");
    expect(providerSelect).toHaveClass("h-9", "appearance-none", "truncate", "pr-7", "leading-[34px]");

    const summary = screen.getByTestId("goal-composer-execution-summary");
    expect(summary).toHaveTextContent("Nerelan");
    expect(summary).toHaveClass("whitespace-nowrap");
  });
});
