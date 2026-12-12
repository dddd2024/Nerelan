import { describe, expect, it } from "vitest";
import {
  FRESHNESS_WINDOW_MS,
  STATE_LABELS,
  backendOrigin,
  connectionQuotaDiagnostic,
  connectionUsageDiagnostic,
  deriveUsageDiagnostics,
  magpieDiagnostic,
  overallQuotaDiagnostic,
  overallUsageDiagnostic,
  type DiagnosticState,
} from "@/lib/usage-diagnostics";
import { normalizeResourceOverview, type ResourceOverview } from "@/lib/resources";

const NOW = Date.parse("2026-12-11T12:00:00Z");

/**
 * The resource view the host returns.
 *
 * The shape matters: the host reports `credential`, `token_usage`,
 * `observed_usage` and `quota` per resource, and the frontend has to keep
 * them apart instead of collapsing everything into a zero.
 */
function resource(overrides: Record<string, unknown> = {}) {
  return {
    connection_id: "litellm-proxy-localhost-4000",
    name: "LiteLLM Proxy",
    enabled: true,
    credential: { kind: "api_key", configured: true },
    executors: [{ executor_id: "opencode", ready: true }],
    bindings: [],
    token_usage: { tasks_with_tokens: 0, input: 0, output: 0 },
    quota: { state: "UNKNOWN", reason: "no_official_quota_source" },
    observed_usage: { status: "available", window_tasks: 0 },
    ...overrides,
  };
}

function overview(payload: Record<string, unknown>): ResourceOverview {
  return normalizeResourceOverview(payload);
}

describe("a connection's usage state", () => {
  it("is a measured zero when the host metered no task for it", () => {
    const view = overview({ resources: [resource()] });
    const diagnostic = connectionUsageDiagnostic(view.resources[0]);

    expect(diagnostic.state).toBe("ZERO");
    expect(diagnostic.detail).toContain("不等于");
  });

  it("is observed once the host reports metered tokens", () => {
    const view = overview({
      resources: [
        resource({
          token_usage: { tasks_with_tokens: 3, input: 100, output: 50 },
        }),
      ],
    });
    const diagnostic = connectionUsageDiagnostic(view.resources[0]);

    expect(diagnostic.state).toBe("OBSERVED");
    expect(diagnostic.tokens).toBe(150);
  });

  it("is disabled for a connection the Owner switched off", () => {
    const view = overview({ resources: [resource({ enabled: false })] });

    expect(connectionUsageDiagnostic(view.resources[0]).state).toBe("DISABLED");
  });

  it("is no account when the connection has no credential behind it", () => {
    const view = overview({
      resources: [resource({ credential: { kind: "none", configured: false } })],
    });

    expect(connectionUsageDiagnostic(view.resources[0]).state).toBe("NO_ACCOUNT");
  });
});

describe("a connection's quota state", () => {
  it("is unknown when the official source gave no number", () => {
    const view = overview({ resources: [resource()] });
    const diagnostic = connectionQuotaDiagnostic(view.resources[0], NOW);

    expect(diagnostic.state).toBe("UNKNOWN");
    expect(diagnostic.action).toBeTruthy();
  });

  it("is observed when the official source gave a reading", () => {
    const view = overview({
      resources: [
        resource({
          quota: {
            state: "OBSERVED",
            observed_at: new Date(NOW - 60_000).toISOString(),
            windows: [{ window: "session", used_percent: 12 }],
          },
        }),
      ],
    });
    const diagnostic = connectionQuotaDiagnostic(view.resources[0], NOW);

    expect(diagnostic.state).toBe("OBSERVED");
    expect(diagnostic.detail).toContain("12");
  });

  it("is stale when the reading is older than the freshness window", () => {
    const view = overview({
      resources: [
        resource({
          quota: {
            state: "OBSERVED",
            observed_at: new Date(NOW - FRESHNESS_WINDOW_MS - 60_000).toISOString(),
            windows: [{ window: "session", used_percent: 12 }],
          },
        }),
      ],
    });
    const diagnostic = connectionQuotaDiagnostic(view.resources[0], NOW);

    expect(diagnostic.state).toBe("STALE");
    expect(diagnostic.observedAt).toBeTruthy();
  });

  it("is no account for a pay-as-you-go connection without a subscription window", () => {
    const view = overview({
      resources: [
        resource({
          quota: { state: "UNKNOWN", reason: "api_key_has_no_subscription_window" },
        }),
      ],
    });

    expect(connectionQuotaDiagnostic(view.resources[0], NOW).state).toBe("NO_ACCOUNT");
  });
});

describe("the Magpie state", () => {
  it("is disabled when Magpie is switched off, and never says it is unreachable", () => {
    const diagnostic = magpieDiagnostic(
      { status: "disabled", reason: "magpie_not_enabled", version: null, models: [], accounts: [] },
      NOW,
    );

    expect(diagnostic.state).toBe("DISABLED");
    expect(diagnostic.detail).not.toContain("不可达");
  });

  it("is unreachable when the host could not read the external source", () => {
    const diagnostic = magpieDiagnostic(
      { status: "unavailable", reason: "", version: null, models: [], accounts: [] },
      NOW,
    );

    expect(diagnostic.state).toBe("UNREACHABLE");
    expect(diagnostic.action).toBeTruthy();
  });

  it("is unknown when the host reported a state the UI does not know", () => {
    const diagnostic = magpieDiagnostic(
      { status: "something_new", reason: "", version: null, models: [], accounts: [] },
      NOW,
    );

    expect(diagnostic.state).toBe("UNKNOWN");
  });

  it("is observed when Magpie reported accounts", () => {
    const diagnostic = magpieDiagnostic(
      {
        status: "available",
        reason: "",
        version: "1.2.3",
        models: [],
        accounts: [
          {
            accountRef: "acc-1",
            provider: "openai",
            kind: "subscription",
            plan: "plus",
            windows: [],
            cachedWindows: [],
            state: "OBSERVED",
            reason: null,
            observedAt: new Date(NOW - 60_000).toISOString(),
            provenance: "EXTERNAL_MAGPIE",
            sourceVersion: "1.2.3",
          },
        ],
      },
      NOW,
    );

    expect(diagnostic.state).toBe("OBSERVED");
  });
});

describe("the overall reading", () => {
  it("says there is nothing to show when the host reported no connection", () => {
    const view = overview({ resources: [] });

    expect(overallUsageDiagnostic(view).state).toBe("UNKNOWN");
    expect(overallQuotaDiagnostic(view, NOW).state).toBe("UNKNOWN");
  });

  it.each([undefined, {}, { status: "unavailable", tasks_with_tokens: 0 }, { tasks_with_tokens: -1 }])(
    "keeps missing or invalid metering unknown (%j)", (token_usage) => {
      const view = overview({ resources: [resource({ token_usage })] });
      expect(overallUsageDiagnostic(view)).toMatchObject({ state: "UNKNOWN", tokens: null });
      expect(connectionUsageDiagnostic(view.resources[0])).toMatchObject({ state: "UNKNOWN", tokens: null });
    },
  );

  it("reports a measured zero only for an explicit empty counter", () => {
    const view = overview({
      resources: [resource({ token_usage: { tasks_with_tokens: 0, input: 0, output: 0 } })],
    });
    const usage = overallUsageDiagnostic(view);

    expect(usage.state).toBe("ZERO");
    expect(usage.detail).toContain("这不等于厂商账单为 0");
  });
});

describe("the backend origin", () => {
  it("names the service, the instance and the API base the reading came from", () => {
    const view = overview({ resources: [resource()] });
    const origin = backendOrigin(view, "http://127.0.0.1:8765/api", {
      id: "workspace-1",
      kind: "workspace",
    }, "reverse-agent-platform-v2");

    expect(origin.service).toBe("reverse-agent-platform-v2");
    expect(origin.instanceId).toBe("workspace-1");
    expect(origin.instanceKind).toBe("workspace");
    expect(origin.apiBase).toBe("http://127.0.0.1:8765/api");
  });

  it("falls back to an unknown instance instead of inventing one", () => {
    const view = overview({ resources: [resource()] });
    const origin = backendOrigin(view, "http://127.0.0.1:8765/api");

    expect(origin.instanceId).toBe("unknown");
  });
});

describe("the derived diagnostic set", () => {
  it("gives every source its own state and never a silent zero", () => {
    const view = overview({
      resources: [resource()],
      external_sources: {
        magpie: { status: "disabled", reason: "magpie_not_enabled" },
      },
    });
    const diagnostics = deriveUsageDiagnostics(view, "http://127.0.0.1:8765/api", { now: NOW });

    expect(diagnostics.usage.state).toBe("ZERO");
    expect(diagnostics.connections[0].state).toBe("ZERO");
    expect(diagnostics.magpie.state).toBe("DISABLED");
    expect(diagnostics.quota.state).toBe("UNKNOWN");
  });

  it("labels every state it can show", () => {
    const labels = Object.keys(STATE_LABELS) as DiagnosticState[];

    for (const state of labels) {
      expect(STATE_LABELS[state]).toBeTruthy();
    }
  });
});
