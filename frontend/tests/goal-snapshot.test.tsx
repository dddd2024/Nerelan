import type { ReactNode } from "react";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useGoal, useRetryGoalStep, useStartGoal } from "@/hooks/use-platform";
import { fetchGoalSnapshot, type PlatformGoal } from "@/lib/platform-client";
import * as platformClient from "@/lib/platform-client";
import * as goalStart from "@/lib/goal-start-operation";
import type { StartGoalInput } from "@/lib/goal-start-operation";

const clients: QueryClient[] = [];

function createClient() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  clients.push(client);
  return client;
}

function wrapper(client: QueryClient) {
  return ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

beforeEach(() => vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1"));
afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

it("fetches Home independently of an outstanding full-detail/approval read and preserves both cache entries", async () => {
  const client = createClient();
  const id = "goal #1";
  const snapshot = { id, status: "RUNNING", quota_fit: null };
  const detail = { ...snapshot, quota_fit: { status: "UNKNOWN", forecast_only: true } };
  let finishDetail!: (response: Response) => void;
  const blockingDetail = new Promise<Response>((resolve) => { finishDetail = resolve; });
  const fetch = vi.fn((input: RequestInfo | URL) =>
    String(input).endsWith("/snapshot") ? Promise.resolve(Response.json(snapshot)) : blockingDetail);
  vi.stubGlobal("fetch", fetch);
  // The default caller remains the forecast-bearing approvals read.
  const approvals = renderHook(() => useGoal(id), { wrapper: wrapper(client) });
  const home = renderHook(() => useGoal(id, "snapshot"), { wrapper: wrapper(client) });

  await waitFor(() => expect(home.result.current.data).toEqual(snapshot));
  expect(approvals.result.current.data).toBeUndefined();
  expect(fetch.mock.calls.map(([url]) => url)).toEqual([
    "http://127.0.0.1:8766/api/goals/goal%20%231",
    "http://127.0.0.1:8766/api/goals/goal%20%231/snapshot",
  ]);
  expect(client.getQueryData(["goals", id, "snapshot"])).toEqual(snapshot);

  await act(async () => finishDetail(Response.json(detail)));
  await waitFor(() => expect(approvals.result.current.data).toEqual(detail));
  expect(client.getQueryData(["goals", id])).toEqual(detail);
  expect(home.result.current.data).toEqual(snapshot);
  expect(client.getQueryData(["goals", id, "snapshot"])).toEqual(snapshot);
});

it("forwards aborts to the encoded snapshot URL without falling back to the slow read", async () => {
  const controller = new AbortController();
  const fetch = vi.fn((_input: RequestInfo | URL, init?: RequestInit) => new Promise<Response>((_resolve, reject) => {
    init?.signal?.addEventListener("abort", () => reject(new DOMException("obsolete", "AbortError")));
  }));
  vi.stubGlobal("fetch", fetch);
  const pending = fetchGoalSnapshot("goal/a", controller.signal);
  controller.abort();
  await expect(pending).rejects.toMatchObject({ errorClass: "cancelled", retryable: false });
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch).toHaveBeenCalledWith("http://127.0.0.1:8766/api/goals/goal%2Fa/snapshot",
    expect.objectContaining({ signal: controller.signal }));
});

it("keeps the new goal's first paint seeded by the complete start reply but leaves its forecast only in full detail", async () => {
  const client = createClient();
  const goal = {
    id: "fresh-goal", repository: "owner/repo", status: "RUNNING",
    quota_fit: { status: "UNKNOWN", forecast_only: true },
    task_links: [{ task_id: "first-task", status: "QUEUED" }],
  } as unknown as PlatformGoal;
  vi.spyOn(goalStart, "startGoal").mockResolvedValue(goal);
  const start = renderHook(() => useStartGoal(), { wrapper: wrapper(client) });
  await act(async () => start.result.current.mutateAsync({} as StartGoalInput));
  expect(client.getQueryData(["goals", goal.id])).toEqual(goal);
  expect(client.getQueryData(["goals", goal.id, "snapshot"])).toEqual({ ...goal, quota_fit: null });
  expect(client.getQueryState(["goals", goal.id, "snapshot"])?.isInvalidated).toBe(true);

  // Navigation immediately after start retains the returned task even if the
  // background refresh has not finished.
  const fetch = vi.fn(() => new Promise<Response>(() => {}));
  vi.stubGlobal("fetch", fetch);
  const home = renderHook(() => useGoal(goal.id, "snapshot"), { wrapper: wrapper(client) });
  expect(home.result.current.data).toEqual({ ...goal, quota_fit: null });
  expect(fetch).toHaveBeenCalledTimes(1);
});

it("seeds the new retry attempt in the snapshot before revalidation without stripping the full detail forecast", async () => {
  const client = createClient();
  const goal = { id: "restarted", repository: "owner/repo", status: "RUNNING", revision: 2,
    task_links: [{ task_id: "replacement", status: "QUEUED" }],
    quota_fit: { status: "UNKNOWN" },
  } as unknown as PlatformGoal;
  vi.spyOn(platformClient, "retryGoalStep").mockResolvedValue(goal);
  const retry = renderHook(() => useRetryGoalStep(goal.id), { wrapper: wrapper(client) });
  await act(async () => retry.result.current.mutateAsync({ planTaskId: "T001", revision: 1 }));
  expect(client.getQueryData(["goals", goal.id])).toEqual(goal);
  expect(client.getQueryData(["goals", goal.id, "snapshot"])).toEqual({ ...goal, quota_fit: null });
  expect(client.getQueryState(["goals", goal.id, "snapshot"])?.isInvalidated).toBe(true);
});
