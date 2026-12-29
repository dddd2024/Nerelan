import { screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ResourceDiagnostics } from "@/components/resource-diagnostics";
import { ModelCatalog } from "@/components/model-catalog";
import { normalizeResourceOverview } from "@/lib/resources";
import { getDefaultModelControlClient } from "@/lib/model-control-client";
import { renderWithProviders } from "./test-utils";

const RESOURCE_PAYLOAD = {
  resources: [
    {
      connection_id: "litellm-proxy-localhost-4000",
      name: "LiteLLM Proxy",
      enabled: true,
      credential: { kind: "api_key", configured: true },
      executors: [{ executor_id: "opencode", ready: true }],
      bindings: [
        {
          binding_id: "coding-binding",
          model_id: "coding-default",
          executor_id: "opencode",
          usable: true,
          tokens: { tasks: 4, input: 1200, output: 300 },
          observed: {
            attempts: 4,
            ok: 4,
            failed: 0,
            timeouts: 0,
            rate_limited: 0,
            success_rate: 1,
            provenance: "run-outcome",
          },
        },
      ],
      token_usage: { tasks_with_tokens: 4, input: 1200, output: 300 },
      quota: { state: "UNKNOWN", reason: "no_official_quota_source" },
      observed_usage: { status: "available", window_tasks: 4 },
    },
  ],
  external_sources: {
    magpie: { status: "disabled", reason: "magpie_not_enabled" },
  },
};

describe("the usage diagnostics view", () => {
  afterEach(() => { vi.unstubAllEnvs(); });

  it("names the configured Model Control origin separately from the Task service", () => {
    vi.stubEnv("VITE_MODEL_CONTROL_API_BASE", "http://127.0.0.1:8865/api");
    const overview = normalizeResourceOverview(RESOURCE_PAYLOAD);
    renderWithProviders(<ResourceDiagnostics overview={overview} />);

    expect(screen.getByTestId("resource-diagnostics")).toBeInTheDocument();
    expect(screen.getByTestId("diagnostics-origin")).toHaveTextContent(
      "Model Control · http://127.0.0.1:8865",
    );
  });

  it("gives every source its own state instead of one global number", () => {
    const overview = normalizeResourceOverview(RESOURCE_PAYLOAD);
    renderWithProviders(<ResourceDiagnostics overview={overview} />);

    expect(screen.getByTestId("diagnostic-usage-total")).toHaveAttribute(
      "data-state",
      "OBSERVED",
    );
    expect(screen.getByTestId("diagnostic-quota-total")).toHaveAttribute(
      "data-state",
      "UNKNOWN",
    );
    expect(screen.getByTestId("diagnostic-external-magpie")).toHaveAttribute(
      "data-state",
      "DISABLED",
    );
  });

  it("says the Magpie source is switched off, not that it has no usage", () => {
    const overview = normalizeResourceOverview(RESOURCE_PAYLOAD);
    renderWithProviders(<ResourceDiagnostics overview={overview} />);

    const magpie = screen.getByTestId("diagnostic-external-magpie");
    expect(magpie).toHaveTextContent("未启用");
    expect(magpie).toHaveTextContent("不会出现在这里");
  });

  it("lists the per-connection usage state", () => {
    const overview = normalizeResourceOverview(RESOURCE_PAYLOAD);
    renderWithProviders(<ResourceDiagnostics overview={overview} />);

    expect(screen.getByTestId("diagnostics-connections")).toBeInTheDocument();
    expect(
      screen.getByTestId("diagnostic-usage-litellm-proxy-localhost-4000"),
    ).toHaveAttribute("data-state", "OBSERVED");
  });
});

describe("the model catalog", () => {
  afterEach(() => vi.restoreAllMocks());

  it("keeps binding readiness separate from usage and outcome evidence", async () => {
    renderWithProviders(<ModelCatalog />);

    expect(screen.getByTestId("model-catalog")).toBeInTheDocument();
    const row = await screen.findByTestId("catalog-binding-coding-binding");
    expect(row).toHaveAttribute("data-evidence", "unproven");
    expect(row).toHaveTextContent("绑定就绪");
    expect(row).toHaveTextContent("Token 未知");
    expect(row).not.toHaveTextContent("可派发");
    expect(screen.getByTestId("catalog-evidence-coding-binding")).toHaveTextContent(
      "未验证",
    );
  });

  it("labels unready bindings without implying task admission or changing metering", async () => {
    const resource = RESOURCE_PAYLOAD.resources[0];
    const blocked = { ...resource.bindings[0], binding_id: "blocked", usable: false };
    vi.spyOn(getDefaultModelControlClient(), "getResources").mockResolvedValue(normalizeResourceOverview({
      resources: [{ ...resource, bindings: [blocked] }],
    }));
    renderWithProviders(<ModelCatalog />);
    expect(screen.getByRole("heading", { name: "模型绑定目录" })).toBeVisible();
    const row = await screen.findByTestId("catalog-binding-blocked");
    expect(row).toHaveTextContent("绑定未就绪");
    expect(row).not.toHaveTextContent("暂不可派发");
    expect(row).toHaveTextContent("成本 未知");
  });

  it("does not claim an ability tier before the calibrated table exists", async () => {
    renderWithProviders(<ModelCatalog />);

    await screen.findByTestId("catalog-binding-coding-binding");
    expect(screen.getByTestId("model-catalog")).toHaveTextContent("所以这里不显示任何能力评分");
    expect(screen.getByTestId("model-catalog")).not.toHaveTextContent("Tier");
  });
});
