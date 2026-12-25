import { useMutation, useQueryClient, type QueryClient } from "@tanstack/react-query";
import {
  planExistingGoal,
  saveGoalConfiguration,
  saveGoalPlan,
  type GoalConfigurationInput,
  type GoalPlanInput,
} from "@/lib/goal-continuation-operation";
import type { PlatformGoal } from "@/lib/platform-client";
import { seedGoalReadCaches } from "@/hooks/use-platform";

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
    mutationFn: (goal: PlatformGoal) => planExistingGoal(goal),
    onSuccess: (goal) => writeGoalToCache(queryClient, goal),
    onError: (_error, goal) => invalidateGoal(queryClient, goal.id),
  });
}

export function useSaveGoalConfiguration() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ goal, input }: { goal: PlatformGoal; input: GoalConfigurationInput }) => saveGoalConfiguration(goal, input),
    onSuccess: (goal) => writeGoalToCache(queryClient, goal),
    onError: (_error, variables) => invalidateGoal(queryClient, variables.goal.id),
  });
}

export function useSaveGoalPlan() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ goal, input }: { goal: PlatformGoal; input: GoalPlanInput }) => saveGoalPlan(goal, input),
    onSuccess: (goal) => writeGoalToCache(queryClient, goal),
    onError: (_error, variables) => invalidateGoal(queryClient, variables.goal.id),
  });
}
