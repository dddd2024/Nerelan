import { useMutation, useQueryClient } from "@tanstack/react-query";
import { startGoal } from "@/lib/goal-start-operation";
import type { PlatformGoal } from "@/lib/platform-client";
import { autoRoutedGoalInput, type AutoRoutedSubmission } from "@/lib/task-routing";

/**
 * Starts work the host routes automatically (#1269).
 *
 * The submission carries no binding on purpose. It is started as an agent-team
 * Goal (`orchestration_mode = "agent_team"`), the only path whose steps the
 * host routes by task traits: the planner splits the Goal and the router picks
 * a binding per step, recording it as `MODEL_SELECTED`.
 *
 * The Owner's approval and execution authority are unchanged: this reuses the
 * same start pipeline the home Goal composer uses, including the window the
 * Owner activated.
 */
export function useStartAutoRoutedGoal() {
  const queryClient = useQueryClient();
  return useMutation<PlatformGoal, Error, AutoRoutedSubmission>({
    mutationFn: async (submission) => startGoal(autoRoutedGoalInput(submission)),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["goals"] });
      void queryClient.invalidateQueries({ queryKey: ["goals", "history"] });
    },
  });
}