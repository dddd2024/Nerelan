/**
 * Connection identity auto-fill (#1269, deliverable C).
 *
 * The Owner expected connections to be discovered and set up, not typed by
 * hand. The connection id and the display name are derived from the provider
 * and the base URL, so the ordinary path never asks for an identifier.
 *
 * The derivation only ever produces a *candidate*. The Owner can still type
 * their own identifier, and an existing connection is never renamed.
 */

const PROVIDER_NAMES: Record<string, string> = {
  "litellm-proxy": "LiteLLM Proxy",
  "openai-compatible": "OpenAI 兼容接口",
  "anthropic-compatible": "Anthropic 兼容接口",
  codex: "ChatGPT 账号",
  "claude-code": "Claude 账号",
};

export interface ConnectionIdentity {
  connectionId: string;
  name: string;
}

function hostSlug(baseUrl: string): string {
  try {
    const parsed = new URL(baseUrl);
    const host = parsed.host.replace(/[^a-zA-Z0-9.-]/g, "-");
    const path = parsed.pathname.replace(/[^a-zA-Z0-9]+/g, "-").replace(/^-|-$/g, "");
    return path ? `${host}-${path}` : host;
  } catch {
    return "";
  }
}

/**
 * The identifier and name a connection would get from its provider and URL.
 *
 * Returns null when the base URL cannot be read, so the caller can ask for
 * the identifier instead of inventing one.
 */
export function deriveConnectionIdentity(
  provider: string,
  baseUrl: string,
): ConnectionIdentity | null {
  const slug = hostSlug(baseUrl);
  if (!slug) return null;
  const providerSlug = provider
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, "-")
    .replace(/^-+|-+$/g, "");
  if (!providerSlug) return null;
  const connectionId = `${providerSlug}-${slug}`
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, "-")
    .slice(0, 80);
  if (!/^[a-z0-9][a-z0-9._-]*$/.test(connectionId)) return null;
  const providerName = PROVIDER_NAMES[provider] ?? provider;
  return {
    connectionId,
    name: `${providerName} · ${slug}`,
  };
}
