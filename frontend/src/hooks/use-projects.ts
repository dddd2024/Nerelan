import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  deliverLocalTask,
  fetchRegisteredProjects,
  type LocalDeliveryReceipt,
  type RegisteredProject,
} from "@/lib/project-client";

export function useRegisteredProjects() {
  return useQuery<RegisteredProject[], Error>({
    queryKey: ["projects"],
    queryFn: fetchRegisteredProjects,
    staleTime: 30_000,
    retry: false,
  });
}

export function useDeliverLocal(taskId: string) {
  const queryClient = useQueryClient();
  return useMutation<LocalDeliveryReceipt, Error>({
    mutationFn: () => deliverLocalTask(taskId),
    onSettled: async () => {
      await queryClient.invalidateQueries({ queryKey: ["tasks", taskId] });
    },
  });
}
