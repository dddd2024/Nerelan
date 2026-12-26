import { useMutation, useMutationState, useQueryClient, type QueryClient } from "@tanstack/react-query";
import {
  planExistingGoal,
  saveGoalConfiguration,
  saveGoalPlan,
  type GoalConfigurationInput,
  type GoalPlanInput,
} from "@/lib/goal-continuation-operation";
import type { PlatformGoal } from "@/lib/platform-client";
import { seedGoalReadCaches } from "@/hooks/use-platform";

const GOAL_CONTINUATION_KEY = ["goal-continuation"] as const;

function mutationGoalId(variables: unknown): string | undefined {
  // All mutations in this namespace submit the original Goal as a variable.
  return (variables as { goal?: PlatformGoal } | undefined)?.goal?.id;
}

export function useGoalContinuationState(goalId: string | undefined) {
  const client = useQueryClient();
  // Keep the cache subscription constant across navigation; filter in render so
  // a history change need not wait for a mutation event to update the view.
  const states = useMutationState({ filters: { mutationKey: GOAL_CONTINUATION_KEY } });
  const owned = goalId ? states.filter((state) => mutationGoalId(state.variables) === goalId) : [];
  const latest = owned.at(-1);
  return {
    pending: owned.some((state) => state.status === "pending"),
    error: latest?.status === "error" ? latest.error : null,
    // Observers can detach during a request. Check the cache before allowing a
    // new operation, including before React has repainted the button.
    beginGoalOperation: (id: string) => {
      const cache = client.getMutationCache();
      const prior = cache.findAll({
        mutationKey: GOAL_CONTINUATION_KEY,
        predicate: (mutation) => mutationGoalId(mutation.state.variables) === id,
      });
      if (prior.some((mutation) => mutation.state.status === "pending")) return false;
      // Settled entries can be collected in a different order from submission.
      // Retire superseded results for this Goal before starting another operation
      // so an older failure cannot reappear after a later success is collected.
      for (const mutation of prior) {
        if (mutation.state.status === "success" || mutation.state.status === "error") cache.remove(mutation);
      }
      return true;
    },
  };
}

function writeGoalToCache(
  queryClient: QueryClient,
  goal: PlatformGoal,
) {
  seedGoalReadCaches(queryClient, goal);
  queryClient.setQueryData(["goals"], (previous: unknown) => {
    const list = Array.isArray(previous) ? (previous as PlatformGoal[]) : [];
    const found = list.some((entry) => entry.id === goal.id);
    if (!found) return [goal, ...list];
    return list.map((entry) => (entry.id === goal.id ? goal : entry));
  });
  void queryClient.invalidateQueries({ queryKey: ["platform", "status"] });
  void queryClient.invalidateQueries({ queryKey: ["goals", "history"] });
}

function invalidateGoal(
  queryClient: QueryClient,
  goalId: string,
) {
  void queryClient.invalidateQueries({ queryKey: ["goals"] });
  void queryClient.invalidateQueries({ queryKey: ["goals", goalId] });
  void queryClient.invalidateQueries({ queryKey: ["platform", "status"] });
}

export function usePlanExistingGoal() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: GOAL_CONTINUATION_KEY,
    mutationFn: ({ goal }: { goal: PlatformGoal }) => planExistingGoal(goal),
    onSuccess: (goal) => writeGoalToCache(queryClient, goal),
    onError: (_error, variables) => invalidateGoal(queryClient, variables.goal.id),
  });
}

export function useSaveGoalConfiguration() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: GOAL_CONTINUATION_KEY,
    mutationFn: ({ goal, input }: { goal: PlatformGoal; input: GoalConfigurationInput }) => saveGoalConfiguration(goal, input),
    onSuccess: (goal) => writeGoalToCache(queryClient, goal),
    onError: (_error, variables) => invalidateGoal(queryClient, variables.goal.id),
  });
}

export function useSaveGoalPlan() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: GOAL_CONTINUATION_KEY,
    mutationFn: ({ goal, input }: { goal: PlatformGoal; input: GoalPlanInput }) => saveGoalPlan(goal, input),
    onSuccess: (goal) => writeGoalToCache(queryClient, goal),
    onError: (_error, variables) => invalidateGoal(queryClient, variables.goal.id),
  });
}
