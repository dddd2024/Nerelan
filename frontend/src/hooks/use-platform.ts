import { useCallback, useLayoutEffect, useSyncExternalStore } from "react";
import { skipToken, useMutation, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import {
  fetchGoal,
  fetchGoalSnapshot,
  PlatformClientError,
  fetchGoalTimeline,
  retryGoalStep,
  fetchGoals,
  fetchPlatformStatus,
  fetchAccountPool,
  draftQuickStart,
  preflightOwnerWindow,
  type QuickStartDraftInput,
  type OwnerWindowPreflightRequest,
  type PlatformGoal,
  type PlatformGoalTimeline,
} from "@/lib/platform-client";
import {
  startGoal,
  createGoalDraft,
  type StartGoalInput,
} from "@/lib/goal-start-operation";
import { projectVersionsKey } from "@/lib/project-client";
import { BINDINGS_QUERY_KEY } from "@/hooks/use-model-access";
import type { Binding } from "@/schemas/model-access";

export function usePlatformStatus() {
  return useQuery({
    queryKey: ["platform", "status"],
    queryFn: fetchPlatformStatus,
    staleTime: 3_000,
    refetchInterval: 5_000,
    refetchOnWindowFocus: true,
    refetchOnReconnect: true,
  });
}

export function useAccountPool() {
  return useQuery({
    queryKey: ["platform", "accounts"],
    queryFn: fetchAccountPool,
    staleTime: 5_000,
    refetchInterval: 15_000,
    refetchOnWindowFocus: true,
    refetchOnReconnect: true,
  });
}

export function useGoals() {
  return useQuery({
    queryKey: ["goals"],
    queryFn: fetchGoals,
    staleTime: 2_000,
    refetchInterval: 5_000,
    refetchOnWindowFocus: true,
    refetchOnReconnect: true,
  });
}

const GOAL_FINISHED = new Set(["COMPLETED", "SUCCEEDED", "CANCELLED", "FAILED", "ARCHIVED"]);

/**
 * How often the goal detail refreshes. A stopped (BLOCKED) goal can be resumed
 * from elsewhere (a supervisor retry, another window or tab), so it keeps a
 * slower poll; without it the cached goal kept naming an old attempt while the
 * timeline moved on (2026-11-14, #1521). Only a finished goal stops polling.
 */
export function goalReadRetryDelay(attempt: number): number {
  return Math.min(30_000, Math.round(5_000 * 2 ** Math.min(attempt, 3) * (1 + Math.random() * 0.2)));
}

// TanStack Query reschedules polling when this number changes. Keep it stable
// across renders; only the one-shot request retry delay should use jitter.
function goalErrorRefetchInterval(failures: number): number {
  return Math.min(30_000, 5_000 * 2 ** Math.min(Math.max(0, failures - 1), 3));
}

export function goalRefetchInterval(status: string | undefined, failures = 0): number | false {
  if (failures > 0) return goalErrorRefetchInterval(failures);
  if (status === "RUNNING") return 2_500;
  return status && GOAL_FINISHED.has(status) ? false : 10_000;
}

// Detail denials must survive route changes and late mutation writes. The cache
// owns one listener for its lifetime. Neither data nor permissions are persisted.
const deniedDetails = new WeakMap<QueryClient, Set<string>>();

function observeDetailReads(client: QueryClient) {
  if (deniedDetails.has(client)) return;
  const denied = new Set<string>();
  deniedDetails.set(client, denied);
  client.getQueryCache().subscribe((event) => {
    if (event.type !== "updated") return;
    const key = event.query.queryKey;
    if (key.length !== 2 || key[0] !== "goals" || typeof key[1] !== "string") return;
    const { action } = event;
    if (action.type === "error") {
      const error = action.error;
      if (error instanceof PlatformClientError && (error.status === 401 || error.status === 403)) {
        denied.add(key[1]);
      }
    } else if (action.type === "success" && !action.manual) {
      const data = action.data as PlatformGoal | undefined;
      if (data?.id === key[1]) denied.delete(key[1]);
    }
  });
}

export function useGoalDetailDenied(goalId: string | undefined) {
  const client = useQueryClient();
  return useSyncExternalStore(
    useCallback((notify) => client.getQueryCache().subscribe((event) => {
      if (event.type === "updated" && event.query.queryKey[1] === goalId) notify();
    }), [client, goalId]),
    () => !!goalId && !!deniedDetails.get(client)?.has(goalId),
    () => false,
  );
}

export function useGoal(goalId: string | undefined, view: "detail" | "snapshot" = "detail") {
  const client = useQueryClient();
  // Install before query observers subscribe, even when another route reads first.
  useLayoutEffect(() => { observeDetailReads(client); }, [client]);
  return useQuery({
    // The approval view must never reuse a forecast-free Home snapshot.
    queryKey: view === "snapshot" ? ["goals", goalId, "snapshot"] : ["goals", goalId],
    queryFn: async ({ signal }) => {
      const goal = await (view === "snapshot" ? fetchGoalSnapshot : fetchGoal)(goalId ?? "", signal);
      if (goal.id !== goalId) throw new Error("未找到请求的目标。");
      return goal;
    },
    enabled: Boolean(goalId),
    staleTime: 1_500,
    retry: (failures, error) => failures < 2 && error instanceof PlatformClientError && error.retryable,
    retryDelay: goalReadRetryDelay,
    refetchInterval: (query) => {
      if (query.state.error instanceof PlatformClientError && !query.state.error.retryable) return false;
      return goalRefetchInterval((query.state.data as { status?: string } | undefined)?.status,
        query.state.error ? Math.max(1, query.state.fetchFailureCount) : 0);
    },
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: true,
    refetchOnReconnect: true,
  });
}

/** Complete mutation replies can seed both views without waiting for another read. */
export function seedGoalReadCaches(queryClient: QueryClient, goal: PlatformGoal) {
  queryClient.setQueryData(["goals", goal.id], goal);
  queryClient.setQueryData(["goals", goal.id, "snapshot"], { ...goal, quota_fit: null });
}

const LIVE_ATTEMPT = new Set(["RUNNING", "RUNNING_FIXTURE", "VALIDATING", "PREPARING_WORKSPACE", "QUEUED"]);

/** Poll execution and landing independently, since landing can outlast the attempts. */
export function useGoalTimeline(goalId: string | undefined) {
  return useQuery({
    queryKey: ["goals", goalId, "timeline"],
    queryFn: ({ signal }) => fetchGoalTimeline(goalId ?? "", signal),
    enabled: Boolean(goalId),
    staleTime: 1_500,
    retry: (failures, error) => failures < 2 && error instanceof PlatformClientError && error.retryable,
    retryDelay: goalReadRetryDelay,
    refetchInterval: (query) => {
      if (query.state.error instanceof PlatformClientError && !query.state.error.retryable) return false;
      if (query.state.error) return goalErrorRefetchInterval(query.state.fetchFailureCount);
      const data = query.state.data as PlatformGoalTimeline | undefined;
      const live = data?.steps.some((step) => step.attempts.some((attempt) => LIVE_ATTEMPT.has(attempt.status)));
      if (live || data?.goal.status === "RUNNING") return 3_000;
      const phase = data?.landing?.phase;
      return data?.awaiting_landing || phase === "PENDING" || phase === "WAITING" || phase === "RECONCILING"
        ? 10_000 : false;
    },
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: true,
    refetchOnReconnect: true,
  });
}

const rejectedGoalRetryRevisionsKey = ["goal-step-retry-rejected-revisions"] as const;
type RejectedGoalRetryRevisions = ReadonlyMap<string, number>;

export function isGoalRetryRevisionConflict(error: unknown) {
  return error instanceof PlatformClientError
    && error.status === 409
    && error.code === "goal_revision_conflict";
}

export function useRejectedGoalRetryRevision(goalId: string) {
  // Session-only facts from explicit rejections, not a replacement for the server timeline.
  return useQuery<RejectedGoalRetryRevisions, Error, number | undefined>({
    queryKey: rejectedGoalRetryRevisionsKey,
    queryFn: skipToken,
    gcTime: Infinity,
    select: (revisions) => revisions.get(goalId),
  }).data;
}

export function useRetryGoalStep(goalId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ planTaskId, revision, bindingRef }: { planTaskId: string; revision: number; bindingRef?: string }) =>
      retryGoalStep(goalId, planTaskId, revision, bindingRef),
    onError: (error, { revision }) => {
      if (!isGoalRetryRevisionConflict(error) || !Number.isSafeInteger(revision)) return;
      // The mutation continues to own its Goal after its view is unmounted.
      queryClient.setQueryData<RejectedGoalRetryRevisions>(rejectedGoalRetryRevisionsKey, (previous) => {
        if (previous?.has(goalId) && previous.get(goalId)! >= revision) return previous;
        return new Map(previous).set(goalId, revision);
      });
    },
    onSuccess: (goal) => {
      seedGoalReadCaches(queryClient, goal);
      void queryClient.invalidateQueries({ queryKey: ["goals", goal.id] });
      void queryClient.invalidateQueries({ queryKey: ["tasks"] });
    },
  });
}

export function useStartGoal() {
  return useGoalSubmission(startGoal);
}

export function useCreateGoalDraft() {
  return useGoalSubmission(createGoalDraft);
}

export function useDraftQuickStart() {
  return useMutation({
    mutationFn: (input: QuickStartDraftInput) => draftQuickStart(input),
  });
}

export function usePreflightOwnerWindow() {
  return useMutation({
    mutationFn: (request: OwnerWindowPreflightRequest) => preflightOwnerWindow(request),
  });
}

function useGoalSubmission(submit: typeof startGoal) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: StartGoalInput) => submit(input),
    onSuccess: (goal, input) => {
      seedGoalReadCaches(queryClient, goal);
      // Saving with the desktop default can create a binding on the host.
      // Discard a pre-save list (even one still loading) before review mounts.
      if (goal.status === "DRAFT" && goal.executor_kind === "codex" && !input.bindingRef && goal.binding_ref
          && !queryClient.getQueryData<Binding[]>(BINDINGS_QUERY_KEY)?.some(binding =>
            binding.executorId === "codex" && binding.enabled && binding.bindingId === goal.binding_ref)) {
        void queryClient.resetQueries({ queryKey: BINDINGS_QUERY_KEY, exact: true });
      }
      void queryClient.setQueryData(["goals"], (previous: unknown) => {
        const list = Array.isArray(previous) ? previous : [];
        const existing = list.findIndex((entry) => entry && entry.id === goal.id);
        if (existing >= 0) {
          return list.map((entry, index) => (index === existing ? goal : entry));
        }
        return [goal, ...list];
      });
      void queryClient.invalidateQueries({ queryKey: ["goals"] });
      void queryClient.invalidateQueries({ queryKey: ["goals", goal.id] });
      void queryClient.invalidateQueries({ queryKey: ["platform", "status"] });
      void queryClient.invalidateQueries({ queryKey: projectVersionsKey(goal.repository), exact: true });
      // Starting a Goal can materialize new Tasks outside the current route.
      void queryClient.invalidateQueries({ queryKey: ["tasks"] });
    },
  });
}
