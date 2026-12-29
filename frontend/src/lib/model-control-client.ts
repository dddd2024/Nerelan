import {
  ModelConnectionResultSchema,
  ModelProfileInputSchema,
  ModelProfileSchema,
  type ModelConnectionResult,
  type ModelProfile,
  type ModelProfileInput,
} from "@/schemas/model-profile";
import {
  ConnectionInputSchema,
  ConnectionSchema,
  ConnectionProbeResultSchema,
  ConnectionModelsResultSchema,
  AccountAuthStatusSchema,
  ExecutorSchema,
  BindingInputSchema,
  BindingSchema,
  type Connection,
  type ConnectionInput,
  type Executor,
  type Binding,
  type BindingInput,
  type ConnectionProbeResult,
  type ConnectionModelsResult,
  type AccountAuthStatus,
} from "@/schemas/model-access";
import { normalizeResourceOverview, type ResourceOverview, type ResourceViewMode } from "@/lib/resources";

/**
 * Loopback default for the Model Control service.
 *
 * This deliberately mirrors the sibling clients (`task-client`,
 * `platform-client`, `repository-client`), which all fall back to an absolute
 * `http://127.0.0.1:<port>` URL. A relative `/api` cannot work here: the Vite
 * dev server has no `/api` proxy, so a bare `/api/bindings` request lands on
 * the frontend origin, misses Vite's HTML fallback (it is not an `text/html`
 * navigation) and returns 404 - the Settings page then renders empty
 * connection/binding/executor lists with no visible explanation. The same is
 * true of any static build, where no server-side `/api` exists either.
 */
export const DEFAULT_MODEL_CONTROL_API_BASE = "http://127.0.0.1:8765/api";

/** Multi-agent team roles; each is filled by one saved Binding. */
export const AGENT_ROLES = ["planner", "complex", "coder", "simple", "reviewer"] as const;
export type AgentRole = (typeof AGENT_ROLES)[number];

export interface AgentRosterEntry {
  bindingId: string;
  available: boolean;
  executorId: string;
  modelId: string;
}

export interface AgentPolicy {
  text: string;
  explanation: string;
  excluded: string[];
}

export type AgentRoster = Record<AgentRole, AgentRosterEntry> & { policy?: AgentPolicy };

function normalizeAgentRoster(payload: unknown): AgentRoster {
  const roles = ((payload as { roles?: Record<string, Record<string, unknown>> } | null)?.roles ?? {});
  const roster = {} as AgentRoster;
  const policy = (payload as { policy?: Record<string, unknown> } | null)?.policy;
  if (policy && typeof policy.text === "string" && policy.text) {
    roster.policy = {
      text: policy.text,
      explanation: typeof policy.explanation === "string" ? policy.explanation : "",
      excluded: Array.isArray(policy.excluded) ? policy.excluded.filter((item): item is string => typeof item === "string") : [],
    };
  }
  for (const role of AGENT_ROLES) {
    const entry = roles[role] ?? {};
    roster[role] = {
      bindingId: typeof entry.binding_id === "string" ? entry.binding_id : "",
      available: entry.available === true,
      executorId: typeof entry.executor_id === "string" ? entry.executor_id : "",
      modelId: typeof entry.model_id === "string" ? entry.model_id : "",
    };
  }
  return roster;
}

export interface BindModelsResult {
  created: string[];
  reused: string[];
}

export interface MagpieSettings { enabled: boolean; executable: string; base_url: string }
export interface MagpieRuntime { status: string; reason: string; last_probe_at: string | null; model_count: number }
export interface MagpieState { settings: MagpieSettings; runtime: MagpieRuntime }

export interface ModelControlClient {
  getMagpie(): Promise<MagpieState>;
  saveMagpie(settings: MagpieSettings): Promise<MagpieSettings>;
  listProfiles(): Promise<ModelProfile[]>;
  upsertProfile(input: ModelProfileInput): Promise<ModelProfile>;
  deleteProfile(profileId: string): Promise<void>;
  setDefaultProfile(profileId: string): Promise<ModelProfile[]>;
  testProfile(profileId: string, apiKey?: string): Promise<ModelConnectionResult>;

  listConnections(): Promise<Connection[]>;
  upsertConnection(input: ConnectionInput, createOnly?: boolean): Promise<Connection>;
  setMagpieAccountLink(connectionId: string, accountRef: string | null): Promise<void>;
  deleteConnection(connectionId: string): Promise<void>;
  testConnection(connectionId: string): Promise<ConnectionProbeResult>;
  listConnectionModels(connectionId: string): Promise<ConnectionModelsResult>;
  bindConnectionModels(connectionId: string, modelIds: string[], executorId: string): Promise<BindModelsResult>;
  getAccountAuthStatus(connectionId: string): Promise<AccountAuthStatus>;
  startAccountAuth(connectionId: string): Promise<AccountAuthStatus>;
  completeAccountAuth(connectionId: string, code?: string): Promise<AccountAuthStatus>;
  cancelAccountAuth(connectionId: string): Promise<AccountAuthStatus>;
  logoutAccountAuth(connectionId: string): Promise<AccountAuthStatus>;
  listExecutors(): Promise<Executor[]>;
  listBindings(): Promise<Binding[]>;
  upsertBinding(input: BindingInput): Promise<Binding>;
  deleteBinding(bindingId: string): Promise<void>;
  getAgentRoster(): Promise<AgentRoster>;
  putAgentRoster(roles: Partial<Record<AgentRole, string>>): Promise<AgentRoster>;
  getResources(mode?: ResourceViewMode): Promise<ResourceOverview>;
}

const DEFAULT_MOCK_PROFILES: ModelProfile[] = [
  {
    id: "coding-default",
    name: "默认代码模型",
    provider: "litellm-proxy",
    baseUrl: "http://localhost:4000/v1",
    modelId: "coding-default",
    executor: "openhands",
    enabled: true,
    isDefault: true,
    secretStatus: "environment",
  },
];

const DEFAULT_MOCK_CONNECTIONS: Connection[] = [
  {
    connectionId: "coding-connection",
    name: "默认代码连接",
    provider: "litellm-proxy",
    baseUrl: "http://localhost:4000/v1",
    authMethod: "api_key",
    enabled: true,
    credentialConfigured: true,
    secretStatus: "environment",
    externalSessionStatus: "not_applicable",
  },
];

const DEFAULT_MOCK_EXECUTORS: Executor[] = [
  {
    executorId: "opencode",
    name: "OpenCode",
    operational: true,
    capabilities: ["model_selection", "workspace_execution"],
  },
];

const DEFAULT_MOCK_BINDINGS: Binding[] = [
  {
    bindingId: "coding-binding",
    name: "默认代码绑定",
    executorId: "opencode",
    connectionId: "coding-connection",
    modelId: "coding-default",
    enabled: true,
  },
];

function normalizeProfile(value: unknown): ModelProfile {
  const raw = value as Record<string, unknown>;
  return ModelProfileSchema.parse({
    id: raw.id,
    name: raw.name,
    provider: raw.provider,
    baseUrl: raw.baseUrl ?? raw.base_url,
    modelId: raw.modelId ?? raw.model_id,
    executor: raw.executor,
    enabled: raw.enabled,
    isDefault: raw.isDefault ?? raw.is_default,
    secretStatus: raw.secretStatus ?? raw.secret_status,
  });
}

function normalizeConnection(value: unknown): Connection {
  const raw = value as Record<string, unknown>;
  const authMethod = raw.authMethod ?? raw.auth_method;
  const credentialConfigured =
    raw.credentialConfigured ?? raw.credential_configured;
  return ConnectionSchema.parse({
    connectionId: raw.connectionId ?? raw.connection_id,
    name: raw.name,
    provider: raw.provider,
    baseUrl: raw.baseUrl ?? raw.base_url,
    anthropicBaseUrl: raw.anthropicBaseUrl ?? raw.anthropic_base_url ?? null,
    authMethod,
    enabled: raw.enabled,
    credentialConfigured:
      credentialConfigured ?? (authMethod === "api_key" ? undefined : false),
    secretStatus: raw.secretStatus ?? raw.secret_status,
    externalSessionStatus: raw.externalSessionStatus ?? raw.external_session_status,
  });
}

function normalizeExecutor(value: unknown): Executor {
  const raw = value as Record<string, unknown>;
  return ExecutorSchema.parse({
    executorId: raw.executorId ?? raw.executor_id,
    name: raw.name,
    operational: raw.operational,
    capabilities: Array.isArray(raw.capabilities) ? raw.capabilities : [],
    readinessStatus: raw.readinessStatus ?? raw.readiness_status,
  });
}

function normalizeBinding(value: unknown): Binding {
  const raw = value as Record<string, unknown>;
  const rawFreeStatus = raw.freeStatus ?? raw.free_status;
  return BindingSchema.parse({
    bindingId: raw.bindingId ?? raw.binding_id,
    name: raw.name,
    executorId: raw.executorId ?? raw.executor_id,
    connectionId: raw.connectionId ?? raw.connection_id,
    modelId: raw.modelId ?? raw.model_id,
    enabled: raw.enabled,
    ...(raw.dispatch_block ? { dispatchBlock: raw.dispatch_block } : {}),
    ...(rawFreeStatus === "free" ||
    rawFreeStatus === "unconfirmed_free" ||
    rawFreeStatus === "paid" ||
    rawFreeStatus === "unknown"
      ? { freeStatus: rawFreeStatus }
      : {}),
  });
}

function normalizeAccountAuth(value: unknown): AccountAuthStatus {
  const raw = value as Record<string, unknown>;
  return AccountAuthStatusSchema.parse({
    status: raw.status,
    provider: raw.provider,
    externalSessionStatus:
      raw.externalSessionStatus ?? raw.external_session_status,
    authorizationUrl: raw.authorizationUrl ?? raw.authorization_url,
    callbackMethod: raw.callbackMethod ?? raw.callback_method,
    instructions: raw.instructions,
    expiresInSeconds: raw.expiresInSeconds ?? raw.expires_in_seconds,
  });
}

function serializeConnectionInput(input: ConnectionInput) {
  const parsed = ConnectionInputSchema.parse(input);
  const body: Record<string, unknown> = {
    connection_id: parsed.connectionId,
    name: parsed.name,
    provider: parsed.provider,
    base_url: parsed.baseUrl,
    auth_method: parsed.authMethod,
    enabled: parsed.enabled,
  };
  if (parsed.anthropicBaseUrl) {
    body.anthropic_base_url = parsed.anthropicBaseUrl;
  }
  if (parsed.apiKey !== undefined && parsed.apiKey !== "") {
    body.api_key = parsed.apiKey;
  }
  if (parsed.apiKeyEnv !== undefined && parsed.apiKeyEnv !== "") {
    body.api_key_env = parsed.apiKeyEnv;
  }
  if (parsed.clearSecret !== undefined) {
    body.clear_secret = parsed.clearSecret;
  }
  return body;
}

function serializeBindingInput(input: BindingInput) {
  const parsed = BindingInputSchema.parse(input);
  return {
    binding_id: parsed.bindingId,
    name: parsed.name,
    executor_id: parsed.executorId,
    connection_id: parsed.connectionId,
    model_id: parsed.modelId,
    enabled: parsed.enabled,
  };
}

function serializeProfileInput(input: ModelProfileInput) {
  const parsed = ModelProfileInputSchema.parse(input);
  return {
    id: parsed.id,
    name: parsed.name,
    provider: parsed.provider,
    base_url: parsed.baseUrl,
    model_id: parsed.modelId,
    executor: parsed.executor,
    enabled: parsed.enabled,
    is_default: parsed.isDefault,
    ...(parsed.apiKey ? { api_key: parsed.apiKey } : {}),
    ...(parsed.apiKeyEnv ? { api_key_env: parsed.apiKeyEnv } : {}),
  };
}

function messageFromError(error: unknown): string {
  if (error instanceof Error) return error.message;
  return "模型控制服务请求失败";
}

async function requestJson(
  url: string,
  init?: RequestInit,
): Promise<unknown> {
  let response: Response;
  try {
    response = await fetch(url, {
      ...init,
      headers: {
        Accept: "application/json",
        ...(init?.body ? { "Content-Type": "application/json" } : {}),
        ...init?.headers,
      },
    });
  } catch (error) {
    throw new Error(`无法连接模型控制服务：${messageFromError(error)}`);
  }

  const text = await response.text();
  const payload = text ? safeJson(text) : null;
  if (!response.ok) {
    const detail =
      payload && typeof payload === "object" && "error" in payload
        ? String((payload as { error: unknown }).error)
        : `${response.status} ${response.statusText}`;
    throw new Error(detail);
  }
  return payload;
}

function safeJson(text: string): unknown {
  try {
    return JSON.parse(text) as unknown;
  } catch {
    throw new Error("模型控制服务返回了无效 JSON");
  }
}

export function createHttpModelControlClient(
  apiBase = DEFAULT_MODEL_CONTROL_API_BASE,
): ModelControlClient {
  const baseUrl = apiBase.replace(/\/$/, "");
  const profilesUrl = `${baseUrl}/model-profiles`;
  const connectionsUrl = `${baseUrl}/connections`;
  const executorsUrl = `${baseUrl}/executors`;
  const bindingsUrl = `${baseUrl}/bindings`;
  const rosterUrl = `${baseUrl}/agent-roster`;
  const resourcesUrl = `${baseUrl}/resources`;

  return {
    async getMagpie() {
      return await requestJson(`${baseUrl}/magpie`) as MagpieState;
    },
    async saveMagpie(settings) {
      return await requestJson(`${baseUrl}/magpie`, {
        method: "PUT", body: JSON.stringify(settings),
      }) as MagpieSettings;
    },
    async listProfiles() {
      const payload = await requestJson(profilesUrl);
      const values = Array.isArray(payload)
        ? payload
        : ((payload as { profiles?: unknown[] } | null)?.profiles ?? []);
      return values.map(normalizeProfile);
    },

    async upsertProfile(input) {
      const parsed = ModelProfileInputSchema.parse(input);
      const payload = await requestJson(
        `${profilesUrl}/${encodeURIComponent(parsed.id)}`,
        {
          method: "PUT",
          body: JSON.stringify(serializeProfileInput(parsed)),
        },
      );
      return normalizeProfile(payload);
    },

    async deleteProfile(profileId) {
      await requestJson(`${profilesUrl}/${encodeURIComponent(profileId)}`, {
        method: "DELETE",
      });
    },

    async setDefaultProfile(profileId) {
      const payload = await requestJson(
        `${profilesUrl}/${encodeURIComponent(profileId)}/default`,
        { method: "POST" },
      );
      const values = Array.isArray(payload)
        ? payload
        : ((payload as { profiles?: unknown[] } | null)?.profiles ?? []);
      return values.map(normalizeProfile);
    },

    async testProfile(profileId, apiKey) {
      const payload = await requestJson(
        `${profilesUrl}/${encodeURIComponent(profileId)}/test`,
        {
          method: "POST",
          body: JSON.stringify(apiKey ? { api_key: apiKey } : {}),
        },
      );
      const raw = payload as Record<string, unknown>;
      return ModelConnectionResultSchema.parse({
        ok: raw.ok,
        status: raw.status,
        message: raw.message,
        latencyMs: raw.latencyMs ?? raw.latency_ms ?? null,
      });
    },

    async listConnections() {
      const payload = await requestJson(connectionsUrl);
      const values = Array.isArray(payload)
        ? payload
        : ((payload as { connections?: unknown[] } | null)?.connections ?? []);
      return values.map(normalizeConnection);
    },

    async upsertConnection(input, createOnly = false) {
      const parsed = ConnectionInputSchema.parse(input);
      const payload = await requestJson(
        createOnly ? connectionsUrl : `${connectionsUrl}/${encodeURIComponent(parsed.connectionId)}`,
        {
          method: createOnly ? "POST" : "PUT",
          body: JSON.stringify(serializeConnectionInput(parsed)),
        },
      );
      return normalizeConnection(payload);
    },

    async setMagpieAccountLink(connectionId, accountRef) {
      const action = accountRef === null ? "unlink-magpie-account" : "link-magpie-account";
      await requestJson(`${connectionsUrl}/${encodeURIComponent(connectionId)}/${action}`, {
        method: "POST",
        body: JSON.stringify(accountRef === null ? {} : { account_ref: accountRef }),
      });
    },

    async deleteConnection(connectionId) {
      await requestJson(`${connectionsUrl}/${encodeURIComponent(connectionId)}`, {
        method: "DELETE",
      });
    },

    async testConnection(connectionId) {
      const payload = await requestJson(
        `${connectionsUrl}/${encodeURIComponent(connectionId)}/test`,
        {
          method: "POST",
          body: JSON.stringify({}),
        },
      );
      const raw = payload as Record<string, unknown>;
      return ConnectionProbeResultSchema.parse({
        ok: raw.ok,
        status: raw.status,
        message: raw.message,
        latencyMs: raw.latencyMs ?? raw.latency_ms ?? null,
      });
    },

    async listConnectionModels(connectionId) {
      const payload = await requestJson(
        `${connectionsUrl}/${encodeURIComponent(connectionId)}/models`,
        {
          method: "POST",
          body: JSON.stringify({}),
        },
      );
      const raw = payload as Record<string, unknown>;
      const autoRaw = (raw.autoBound ?? raw.auto_bound) as Record<string, unknown> | undefined;
      return ConnectionModelsResultSchema.parse({
        ok: raw.ok,
        status: raw.status,
        message: raw.message,
        latencyMs: raw.latencyMs ?? raw.latency_ms ?? null,
        models: Array.isArray(raw.models) ? raw.models : [],
        ...(autoRaw && typeof autoRaw === "object"
          ? {
              autoBound: {
                created: Array.isArray(autoRaw.created) ? autoRaw.created : [],
                reused: Array.isArray(autoRaw.reused) ? autoRaw.reused : [],
                skippedBlocked: Array.isArray(autoRaw.skippedBlocked ?? autoRaw.skipped_blocked)
                  ? ((autoRaw.skippedBlocked ?? autoRaw.skipped_blocked) as unknown[])
                  : [],
              },
            }
          : {}),
      });
    },

    async bindConnectionModels(connectionId, modelIds, executorId) {
      const payload = await requestJson(
        `${connectionsUrl}/${encodeURIComponent(connectionId)}/bind-models`,
        { method: "POST", body: JSON.stringify({ model_ids: modelIds, executor_id: executorId }) },
      );
      const raw = (payload ?? {}) as { created?: unknown; reused?: unknown };
      const strings = (value: unknown) => (Array.isArray(value) ? value.filter((v): v is string => typeof v === "string") : []);
      return { created: strings(raw.created), reused: strings(raw.reused) };
    },

    async getAccountAuthStatus(connectionId) {
      const payload = await requestJson(
        `${connectionsUrl}/${encodeURIComponent(connectionId)}/account-auth`,
      );
      return normalizeAccountAuth(payload);
    },

    async startAccountAuth(connectionId) {
      const payload = await requestJson(
        `${connectionsUrl}/${encodeURIComponent(connectionId)}/account-auth/start`,
        { method: "POST", body: JSON.stringify({}) },
      );
      return normalizeAccountAuth(payload);
    },

    async completeAccountAuth(connectionId, code) {
      const payload = await requestJson(
        `${connectionsUrl}/${encodeURIComponent(connectionId)}/account-auth/callback`,
        {
          method: "POST",
          body: JSON.stringify(code ? { code } : {}),
        },
      );
      return normalizeAccountAuth(payload);
    },

    async cancelAccountAuth(connectionId) {
      const payload = await requestJson(
        `${connectionsUrl}/${encodeURIComponent(connectionId)}/account-auth/cancel`,
        { method: "POST", body: JSON.stringify({}) },
      );
      return normalizeAccountAuth(payload);
    },

    async logoutAccountAuth(connectionId) {
      const payload = await requestJson(
        `${connectionsUrl}/${encodeURIComponent(connectionId)}/account-auth/logout`,
        { method: "POST", body: JSON.stringify({}) },
      );
      return normalizeAccountAuth(payload);
    },

    async listExecutors() {
      const payload = await requestJson(executorsUrl);
      const values = Array.isArray(payload)
        ? payload
        : ((payload as { executors?: unknown[] } | null)?.executors ?? []);
      return values.map(normalizeExecutor);
    },

    async listBindings() {
      const payload = await requestJson(bindingsUrl);
      const values = Array.isArray(payload)
        ? payload
        : ((payload as { bindings?: unknown[] } | null)?.bindings ?? []);
      return values.map(normalizeBinding);
    },

    async upsertBinding(input) {
      const parsed = BindingInputSchema.parse(input);
      const payload = await requestJson(
        `${bindingsUrl}/${encodeURIComponent(parsed.bindingId)}`,
        {
          method: "PUT",
          body: JSON.stringify(serializeBindingInput(parsed)),
        },
      );
      return normalizeBinding(payload);
    },

    async deleteBinding(bindingId) {
      await requestJson(`${bindingsUrl}/${encodeURIComponent(bindingId)}`, {
        method: "DELETE",
      });
    },

    async getAgentRoster() {
      return normalizeAgentRoster(await requestJson(rosterUrl));
    },

    async putAgentRoster(roles) {
      return normalizeAgentRoster(await requestJson(rosterUrl, {
        method: "PUT",
        body: JSON.stringify({ roles }),
      }));
    },

    async getResources(mode) {
      const url = mode ? `${resourcesUrl}?mode=${encodeURIComponent(mode)}` : resourcesUrl;
      return normalizeResourceOverview(await requestJson(url));
    },
  };
}

export function createMockModelControlClient(
  initialProfiles: ModelProfile[] = DEFAULT_MOCK_PROFILES,
): ModelControlClient {
  let magpie: MagpieSettings = { enabled: false, executable: "", base_url: "http://127.0.0.1:3425" };
  let profiles = initialProfiles.map((profile) =>
    ModelProfileSchema.parse(structuredClone(profile)),
  );

  let connections = DEFAULT_MOCK_CONNECTIONS.map((c) =>
    ConnectionSchema.parse(structuredClone(c)),
  );

  const executors = DEFAULT_MOCK_EXECUTORS.map((e) =>
    ExecutorSchema.parse(structuredClone(e)),
  );

  let rosterAssignments: Partial<Record<AgentRole, string>> = {};
  const mockRoster = (): AgentRoster => {
    const roster = {} as AgentRoster;
    for (const role of AGENT_ROLES) {
      const binding = bindings.find((b) => b.bindingId === rosterAssignments[role]);
      roster[role] = { bindingId: rosterAssignments[role] ?? "", available: Boolean(binding?.enabled),
        executorId: binding?.executorId ?? "", modelId: binding?.modelId ?? "" };
    }
    return roster;
  };
  let bindings = DEFAULT_MOCK_BINDINGS.map((b) =>
    BindingSchema.parse(structuredClone(b)),
  );

  function normalizeDefaults(next: ModelProfile[]): ModelProfile[] {
    const requestedDefault = next.find((profile) => profile.isDefault);
    const fallback = requestedDefault ?? next.find((profile) => profile.enabled);
    return next.map((profile) => ({
      ...profile,
      isDefault: fallback ? profile.id === fallback.id : false,
    }));
  }

  return {
    async getMagpie() {
      return { settings: structuredClone(magpie), runtime: {
        status: "MAGPIE_DISABLED", reason: "mock_mode", last_probe_at: null, model_count: 0,
      } };
    },
    async saveMagpie(settings) {
      magpie = structuredClone(settings);
      return structuredClone(magpie);
    },
    async listProfiles() {
      return structuredClone(profiles);
    },

    async upsertProfile(input) {
      const parsed = ModelProfileInputSchema.parse(input);
      const existing = profiles.find((profile) => profile.id === parsed.id);
      const saved: ModelProfile = {
        id: parsed.id,
        name: parsed.name,
        provider: parsed.provider,
        baseUrl: parsed.baseUrl,
        modelId: parsed.modelId,
        executor: parsed.executor,
        enabled: parsed.enabled,
        isDefault: parsed.isDefault,
        secretStatus: parsed.apiKey
          ? "session"
          : parsed.apiKeyEnv
            ? "environment"
            : (existing?.secretStatus ?? "missing"),
      };
      profiles = normalizeDefaults([
        ...profiles.filter((profile) => profile.id !== saved.id).map((profile) =>
          saved.isDefault ? { ...profile, isDefault: false } : profile,
        ),
        saved,
      ]);
      return structuredClone(
        profiles.find((profile) => profile.id === saved.id) as ModelProfile,
      );
    },

    async deleteProfile(profileId) {
      const deletedWasDefault = profiles.some(
        (profile) => profile.id === profileId && profile.isDefault,
      );
      profiles = profiles.filter((profile) => profile.id !== profileId);
      if (deletedWasDefault) profiles = normalizeDefaults(profiles);
    },

    async setDefaultProfile(profileId) {
      if (!profiles.some((profile) => profile.id === profileId)) {
        throw new Error(`Model profile not found: ${profileId}`);
      }
      profiles = profiles.map((profile) => ({
        ...profile,
        isDefault: profile.id === profileId,
      }));
      return structuredClone(profiles);
    },

    async testProfile(profileId) {
      const profile = profiles.find((item) => item.id === profileId);
      if (!profile) throw new Error(`Model profile not found: ${profileId}`);
      if (!profile.enabled) {
        return {
          ok: false,
          status: "disabled",
          message: "配置已禁用",
          latencyMs: null,
        };
      }
      return {
        ok: true,
        status: "connected",
        message: "连接成功",
        latencyMs: 12,
      };
    },

    async listConnections() {
      return structuredClone(connections);
    },

    async upsertConnection(input, createOnly = false) {
      const parsed = ConnectionInputSchema.parse(input);
      const existing = connections.find(
        (connection) => connection.connectionId === parsed.connectionId,
      );
      if (createOnly && existing) throw new Error("connection_id_already_exists");
      const apiKeyAuth = parsed.authMethod === "api_key";
      const executorManagedAuth =
        parsed.authMethod === "account_login" ||
        parsed.authMethod === "external_cli_session";
      const credentialConfigured = apiKeyAuth
        ? parsed.clearSecret
          ? false
          : !!parsed.apiKey ||
            !!parsed.apiKeyEnv ||
            (existing?.authMethod === "api_key" &&
              existing.credentialConfigured)
        : false;
      const saved: Connection = {
        connectionId: parsed.connectionId,
        name: parsed.name,
        provider: parsed.provider,
        baseUrl: parsed.baseUrl,
        anthropicBaseUrl: parsed.anthropicBaseUrl ?? null,
        authMethod: parsed.authMethod,
        enabled: parsed.enabled,
        credentialConfigured,
        secretStatus: apiKeyAuth
          ? parsed.clearSecret
            ? "missing"
            : parsed.apiKey
              ? "session"
              : parsed.apiKeyEnv
                ? "environment"
                : existing?.authMethod === "api_key"
                  ? existing.secretStatus
                  : "missing"
          : "not_applicable",
        externalSessionStatus: executorManagedAuth
          ? "executor_managed"
          : "not_applicable",
      };
      connections = [
        ...connections.filter((c) => c.connectionId !== saved.connectionId),
        saved,
      ];
      return structuredClone(
        connections.find((c) => c.connectionId === saved.connectionId) as Connection,
      );
    },

    async deleteConnection(connectionId) {
      if (!connections.some((c) => c.connectionId === connectionId)) {
        throw new Error(`未找到该连接（${connectionId}）。`);
      }
      const usedByBinding = bindings.some(
        (b) => b.connectionId === connectionId,
      );
      if (usedByBinding) {
        throw new Error("该连接仍被一个绑定引用，请先删除绑定。");
      }
      connections = connections.filter((c) => c.connectionId !== connectionId);
    },

    async testConnection(connectionId) {
      const connection = connections.find((c) => c.connectionId === connectionId);
      if (!connection) {
        throw new Error(`未找到该连接（${connectionId}）。`);
      }
      if (!connection.enabled) {
        return {
          ok: false,
          status: "disabled",
          message: "连接已禁用",
          latencyMs: null,
        };
      }
      if (connection.authMethod === "api_key") {
        if (connection.secretStatus === "missing") {
          return {
            ok: false,
            status: "credential_missing",
            message: "API Key 未配置",
            latencyMs: null,
          };
        }
      } else if (connection.authMethod !== "none") {
        return {
          ok: false,
          status: "unsupported_auth_method",
          message: "认证由执行器管理，当前不支持独立连接验证",
          latencyMs: null,
        };
      }
      return {
        ok: true,
        status: "connected",
        message: "连接成功",
        latencyMs: 18,
      };
    },

    async bindConnectionModels(connectionId, modelIds, executorId) {
      const created: string[] = [];
      const reused: string[] = [];
      // Mock: "auto" means the OpenCode executor; the host also adds Claude Code for Anthropic-capable keys.
      const executor = executorId === "auto" ? "opencode" : executorId;
      for (const modelId of Array.from(new Set(modelIds))) {
        const existing = bindings.find((b) => b.connectionId === connectionId && b.modelId === modelId && b.executorId === executor);
        if (existing) { reused.push(existing.bindingId); continue; }
        const bindingId = `${connectionId}-${modelId}`.toLowerCase().replace(/[^a-z0-9._-]+/g, "-").slice(0, 72);
        bindings = [...bindings, { bindingId, name: `${connectionId} · ${modelId}`, connectionId, executorId: executor, modelId, enabled: true } as Binding];
        created.push(bindingId);
      }
      return { created, reused };
    },

    async listConnectionModels(connectionId) {
      const connection = connections.find((c) => c.connectionId === connectionId);
      if (!connection) {
        throw new Error(`未找到该连接（${connectionId}）。`);
      }
      if (!connection.enabled) {
        return {
          ok: false,
          status: "disabled",
          message: "连接已禁用",
          latencyMs: null,
          models: [],
        };
      }
      if (connection.authMethod !== "api_key" && connection.authMethod !== "none") {
        return {
          ok: false,
          status: "unsupported_auth_method",
          message: "认证由执行器管理，当前不支持获取模型列表",
          latencyMs: null,
          models: [],
        };
      }
      return {
        ok: true,
        status: "connected",
        message: "连接成功",
        latencyMs: 18,
        models: [
          `${connection.provider}/mock-model-a`,
          `${connection.provider}/mock-model-b`,
        ],
      };
    },

    async getAccountAuthStatus(connectionId) {
      const connection = connections.find((c) => c.connectionId === connectionId);
      if (!connection) throw new Error(`未找到该连接（${connectionId}）。`);
      return {
        status: "idle",
        provider: "openai",
        externalSessionStatus: connection.externalSessionStatus,
      };
    },

    async startAccountAuth(connectionId) {
      const connection = connections.find((c) => c.connectionId === connectionId);
      if (!connection || connection.authMethod !== "account_login") {
        throw new Error("该连接不使用账号登录方式，无法发起登录。");
      }
      return {
        status: "awaiting_browser",
        provider: "openai",
        authorizationUrl: "https://auth.example.test/authorize",
        callbackMethod: "code",
        instructions: "在浏览器中完成授权。",
        expiresInSeconds: 300,
      };
    },

    async completeAccountAuth(connectionId) {
      connections = connections.map((connection) =>
        connection.connectionId === connectionId
          ? { ...connection, externalSessionStatus: "available" }
          : connection,
      );
      return {
        status: "authenticated",
        provider: "openai",
        externalSessionStatus: "available",
      };
    },

    async cancelAccountAuth(connectionId) {
      const connection = connections.find((c) => c.connectionId === connectionId);
      if (!connection) throw new Error(`未找到该连接（${connectionId}）。`);
      return {
        status: "canceled",
        provider: "openai",
        externalSessionStatus: connection.externalSessionStatus,
      };
    },

    async logoutAccountAuth(connectionId) {
      const connection = connections.find((c) => c.connectionId === connectionId);
      if (!connection) throw new Error(`未找到该连接（${connectionId}）。`);
      return {
        status: "provider_logout_required",
        provider: "openai",
        externalSessionStatus: connection.externalSessionStatus,
        instructions: "Use OpenCode `auth logout` to remove the provider-owned session.",
      };
    },

    async listExecutors() {
      return structuredClone(executors);
    },

    async listBindings() {
      return structuredClone(bindings);
    },

    async getAgentRoster() {
      return mockRoster();
    },

    async putAgentRoster(roles) {
      for (const [role, bindingId] of Object.entries(roles)) {
        if (!(AGENT_ROLES as readonly string[]).includes(role)) throw new Error(`未知角色（${role}）。`);
        if (bindingId && !bindings.some((b) => b.bindingId === bindingId)) throw new Error(`未知的模型绑定（${bindingId}）。`);
      }
      rosterAssignments = { ...roles };
      return mockRoster();
    },

    async setMagpieAccountLink() {
      throw new Error("演示模式没有可关联的 Magpie 账号");
    },

    async getResources(mode) {
      // The mock has no task history or CLI: no tokens, no cost, quota unknown.
      // Mode is a display preference only; the mock carries no external Magpie data,
      // so it simply echoes the requested view without inventing external accounts.
      return normalizeResourceOverview({
        view_mode: mode,
        resources: connections.map((conn) => ({
          connection_id: conn.connectionId,
          name: conn.name,
          enabled: conn.enabled,
          credential: {
            kind: conn.authMethod === "api_key" ? "api_key" : conn.authMethod === "none" ? "none" : "subscription",
            configured: conn.authMethod === "api_key" ? conn.credentialConfigured : true,
          },
          credential_owner: conn.authMethod === "api_key" ? "nerelan" : "external_cli",
          executors: [],
          bindings: bindings
            .filter((b) => b.connectionId === conn.connectionId)
            .map((b) => ({ binding_id: b.bindingId, model_id: b.modelId, executor_id: b.executorId,
                           usable: b.enabled && conn.enabled, tokens: null, equivalent_cost: null })),
          token_usage: {},
          equivalent_cost: null,
          quota: { state: "UNKNOWN", reason: "no_official_quota_source", windows: [] },
        })),
        summary: { usable_bindings: 0, quota_known: 0, tokens: {}, equivalent_cost: null },
      });
    },

    async upsertBinding(input) {
      const parsed = BindingInputSchema.parse(input);
      if (!connections.some((c) => c.connectionId === parsed.connectionId)) {
        throw new Error(`未知的连接（${parsed.connectionId}）。`);
      }
      if (!executors.some((e) => e.executorId === parsed.executorId)) {
        throw new Error(`未知的执行器（${parsed.executorId}）。`);
      }
      const saved: Binding = {
        bindingId: parsed.bindingId,
        name: parsed.name,
        executorId: parsed.executorId,
        connectionId: parsed.connectionId,
        modelId: parsed.modelId,
        enabled: parsed.enabled,
      };
      bindings = [
        ...bindings.filter((b) => b.bindingId !== saved.bindingId),
        saved,
      ];
      return structuredClone(
        bindings.find((b) => b.bindingId === saved.bindingId) as Binding,
      );
    },

    async deleteBinding(bindingId) {
      if (!bindings.some((b) => b.bindingId === bindingId)) {
        throw new Error(`Binding not found: ${bindingId}`);
      }
      bindings = bindings.filter((b) => b.bindingId !== bindingId);
    },
  };
}

let defaultClient: ModelControlClient | undefined;

export function getDefaultModelControlClient(): ModelControlClient {
  if (!defaultClient) {
    const useMock =
      import.meta.env.MODE === "mock" ||
      import.meta.env.MODE === "test" ||
      import.meta.env.VITE_MODEL_CONTROL_MODE === "mock";
    defaultClient = useMock
      ? createMockModelControlClient()
      : createHttpModelControlClient(
          import.meta.env.VITE_MODEL_CONTROL_API_BASE ||
            DEFAULT_MODEL_CONTROL_API_BASE,
        );
  }
  return defaultClient;
}

export function resetDefaultModelControlClientForTests() {
  defaultClient = createMockModelControlClient();
}
