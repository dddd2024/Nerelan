import { describe, expect, it } from "vitest";
import { deriveConnectionIdentity } from "@/lib/connection-identity";

describe("connection identity auto-fill", () => {
  it("derives an identifier and a name from the provider and the address", () => {
    const identity = deriveConnectionIdentity("litellm-proxy", "http://127.0.0.1:4000/v1");

    expect(identity?.connectionId).toBe("litellm-proxy-127.0.0.1-4000-v1");
    expect(identity?.name).toContain("LiteLLM Proxy");
  });

  it("keeps the port and the path so two endpoints do not collide", () => {
    const first = deriveConnectionIdentity("openai-compatible", "https://api.example.com/v1");
    const second = deriveConnectionIdentity("openai-compatible", "https://api.example.com/v2");

    expect(first?.connectionId).not.toBe(second?.connectionId);
  });

  it("accepts a provider it does not know", () => {
    const identity = deriveConnectionIdentity("my-provider", "https://api.example.com/v1");

    expect(identity?.connectionId).toBe("my-provider-api.example.com-v1");
    expect(identity?.name).toContain("my-provider");
  });

  it("returns null when the address cannot be read", () => {
    expect(deriveConnectionIdentity("litellm-proxy", "")).toBeNull();
    expect(deriveConnectionIdentity("litellm-proxy", "not a url")).toBeNull();
  });

  it("returns null when the provider is empty", () => {
    expect(deriveConnectionIdentity("", "https://api.example.com/v1")).toBeNull();
    expect(deriveConnectionIdentity("   ", "https://api.example.com/v1")).toBeNull();
  });

  it("never invents an identifier that the host would reject", () => {
    const identity = deriveConnectionIdentity("litellm-proxy", "http://127.0.0.1:4000/v1");

    expect(identity?.connectionId).toMatch(/^[a-z0-9][a-z0-9._-]*$/);
    expect(identity?.connectionId.length).toBeLessThanOrEqual(80);
  });
});