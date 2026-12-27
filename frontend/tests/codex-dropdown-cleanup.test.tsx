import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import { GoalComposer } from "@/components/goal-composer";
import { getDefaultModelControlClient, resetDefaultModelControlClientForTests } from "@/lib/model-control-client";
import { renderWithProviders } from "./test-utils";

beforeEach(() => {
  window.sessionStorage.clear();
  resetDefaultModelControlClientForTests();
});

afterEach(() => {
  window.sessionStorage.clear();
  vi.restoreAllMocks();
});

describe("Codex dropdown label cleanup", () => {
  it("strips redundant ChatGPT prefixes and trailing unknown status and deduplicates matching models", async () => {
    const client = getDefaultModelControlClient();
    vi.spyOn(client, "listBindings").mockResolvedValue([
      {
        bindingId: "codex-1",
        name: "ChatGPT 账号 (Codex CLI 登录) · gpt-6.1-sol",
        executorId: "codex",
        connectionId: "chatgpt",
        modelId: "gpt-6.1-sol",
        enabled: true,
        freeStatus: "unknown",
      },
      {
        bindingId: "codex-2",
        name: "ChatGPT · gpt-6.1-sol",
        executorId: "codex",
        connectionId: "chatgpt-alt",
        modelId: "gpt-6.1-sol",
        enabled: true,
        freeStatus: "unknown",
      },
      {
        bindingId: "codex-3",
        name: "ChatGPT 账号（Codex CLI 登录）· gpt-6.3-astra",
        executorId: "codex",
        connectionId: "chatgpt",
        modelId: "gpt-6.3-astra",
        enabled: true,
        freeStatus: "unknown",
      },
    ]);
    vi.spyOn(client, "listExecutors").mockResolvedValue([
      { executorId: "codex", name: "Codex", operational: true, capabilities: ["model_selection"] },
    ]);

    renderWithProviders(
      <GoalComposer
        busy={false}
        onSubmit={vi.fn()}
        assistantStatus={{ codex: "managed_login_ready" }}
      />,
    );

    const modelSelect = await screen.findByTestId("goal-composer-model-select");
    await waitFor(() => {
      expect(modelSelect.querySelectorAll("option").length).toBe(3); // 默认 + gpt-6.1-sol + gpt-6.3-astra
    });
    const labels = Array.from(modelSelect.querySelectorAll("option")).map((opt) => opt.textContent);
    expect(labels).toEqual(["默认", "gpt-6.1-sol", "gpt-6.3-astra"]);
  });
});
