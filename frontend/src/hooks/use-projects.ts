import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  deliverLocalTask,
  fetchRegisteredProjects,
  LocalDeliveryRefusal,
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

export function useDeliverLocal() {
  const queryClient = useQueryClient();
  return useMutation<LocalDeliveryReceipt, Error, { taskId: string; repository: string }>({
    mutationFn: async ({ taskId, repository }) => {
      const receipt = await deliverLocalTask(taskId);
      if (receipt.taskId !== taskId || receipt.repository !== repository) {
        throw new LocalDeliveryRefusal(502, "invalid_delivery_identity", "主机返回的交付收据与任务不一致。");
      }
      return receipt;
    },
    onSettled: async (_receipt, _error, { taskId }) => {
      await queryClient.invalidateQueries({ queryKey: ["tasks", taskId] });
    },
  });
}
