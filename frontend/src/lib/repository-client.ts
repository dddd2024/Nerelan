import { httpErrorMessage } from "@/lib/http-errors";
export interface Repository {
  full_name: string;
  html_url: string;
  is_private: boolean;
  visibility: string;
  default_branch: string;
}

const API_BASE =
  import.meta.env.VITE_TASK_API_BASE ?? "http://127.0.0.1:8766";

async function _json<T>(response: Response): Promise<T> {
  const text = await response.text();
  if (!text) return {} as T;
  try {
    return JSON.parse(text) as T;
  } catch {
    throw new Error("服务返回了无法解析的响应。");
  }
}

export async function fetchRepositories(): Promise<Repository[]> {
  if (import.meta.env.MODE === "mock") {
    // The standalone demo uses the same project in the composer and the goal store.
    const project = "dddd2024/Nerelan";
    return [{
      full_name: project, html_url: `https://github.com/${project}`,
      is_private: false, visibility: "public", default_branch: "main",
    }];
  }
  if (import.meta.env.MODE === "test" && !import.meta.env.VITE_TASK_CLIENT_USE_HTTP) {
    return [];
  }
  const response = await fetch(`${API_BASE}/api/repositories`, {
    headers: { Accept: "application/json" },
  });
  if (response.status === 503) {
    const payload = await _json<Record<string, unknown>>(response).catch(
      () => ({}),
    );
    throw new Error(httpErrorMessage(503, (payload as { error?: string }).error ?? "github_adapter_unavailable"));
  }
  if (response.status === 500) {
    const payload = await _json<Record<string, unknown>>(response).catch(
      () => ({}),
    );
    throw new Error(httpErrorMessage(500, (payload as { error?: string }).error ?? "repository_discovery_failed"));
  }
  if (!response.ok) {
    throw new Error(httpErrorMessage(response.status));
  }
  const payload = (await _json<{
    repositories: Array<Record<string, unknown>>;
    total: number;
  }>(response)) as {
    repositories: Array<Record<string, unknown>>;
    total: number;
  };
  return (payload.repositories ?? []).map((r: Record<string, unknown>) => ({
    full_name: String(r.full_name ?? ""),
    html_url: String(r.html_url ?? ""),
    is_private: Boolean(r.is_private ?? false),
    visibility: String(r.visibility ?? ""),
    default_branch: String(r.default_branch ?? ""),
  }));
}

export async function selectRepository(
  full_name: string,
  html_url: string,
): Promise<{ repository: string }> {
  return {
    repository: html_url || `https://github.com/${full_name}`,
  };
}
