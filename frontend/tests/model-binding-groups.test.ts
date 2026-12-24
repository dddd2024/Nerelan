import { describe, expect, it } from "vitest";
import {
  formatModelGroupLabel,
  formatProviderOptionLabel,
  groupBindingsByModel,
  splitModelAndProvider,
} from "@/lib/model-binding-groups";
import type { Binding } from "@/schemas/model-access";

function binding(partial: Partial<Binding> & Pick<Binding, "bindingId" | "modelId">): Binding {
  return {
    name: partial.bindingId,
    executorId: "opencode",
    connectionId: "magpie",
    enabled: true,
    ...partial,
  };
}

describe("model-binding-groups", () => {
  it("splits Magpie, litellm-proxy, and bare model IDs cleanly", () => {
    expect(splitModelAndProvider(binding({ bindingId: "a", modelId: "workbuddy/glm-5.2" }))).toEqual({
      baseModel: "glm-5.2",
      provider: "workbuddy",
    });
    expect(
      splitModelAndProvider(
        binding({ bindingId: "b", connectionId: "openrouter", modelId: "litellm-proxy/z-ai/glm-5.2" }),
      ),
    ).toEqual({
      baseModel: "glm-5.2",
      provider: "openrouter",
    });
    expect(
      splitModelAndProvider(binding({ bindingId: "c", connectionId: "deepseek-flash", modelId: "glm-5.2" })),
    ).toEqual({
      baseModel: "glm-5.2",
      provider: "deepseek-flash",
    });
    expect(splitModelAndProvider(binding({ bindingId: "d", modelId: "group/nerelan-glm-5-3" }))).toEqual({
      baseModel: "nerelan-glm-5-3",
      provider: "group",
    });
  });

  it("deduplicates base models and orders providers free -> unconfirmed -> unknown -> paid", () => {
    const groups = groupBindingsByModel([
      binding({ bindingId: "paid", modelId: "trae-cn/glm-5.2", freeStatus: "paid" }),
      binding({ bindingId: "unknown", modelId: "deepseek-flash/glm-5.2", freeStatus: "unknown" }),
      binding({ bindingId: "unconfirmed", modelId: "openrouter/glm-5.2", freeStatus: "unconfirmed_free" }),
      binding({ bindingId: "free", modelId: "workbuddy/glm-5.2", freeStatus: "free" }),
      binding({ bindingId: "solo", modelId: "groq/llama-3.3-70b", freeStatus: "unknown" }),
    ]);

    expect(groups).toHaveLength(2);
    expect(groups[0].key).toBe("glm-5.2");
    expect(formatModelGroupLabel(groups[0])).toBe("glm-5.2 · 免费");
    expect(groups[0].providers.map(formatProviderOptionLabel)).toEqual([
      "workbuddy · 免费",
      "openrouter · 待确认免费",
      "deepseek-flash · 未知",
      "trae-cn · 付费",
    ]);
    expect(groups[1].key).toBe("llama-3.3-70b");
    expect(formatModelGroupLabel(groups[1])).toBe("llama-3.3-70b");
    expect(groups[1].providers).toHaveLength(1);
  });
});
