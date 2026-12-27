import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  deliverLocalTask,
  fetchProjectCatalog,
  projectVersionsKey,
  chooseLocalProject,
  type RegisteredProjectCatalog,
  LocalDeliveryRefusal,
  type LocalDeliveryReceipt,
} from "@/lib/project-client";

export function useRegisteredProjects() {
  const query = useQuery<RegisteredProjectCatalog, Error>({
    queryKey: ["projects"],
    queryFn: fetchProjectCatalog,
    staleTime: 30_000,
    retry: false,
  });
  return { ...query, data: query.data?.projects, canChooseLocal: query.data?.canChooseLocal === true };
}

export function useChooseLocalProject() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: chooseLocalProject,
    onSuccess: async (result) => {
      if (!result) return;
      queryClient.setQueryData<RegisteredProjectCatalog>(["projects"], (catalog) => ({
        canChooseLocal: catalog?.canChooseLocal === true,
        projects: [...(catalog?.projects ?? []).filter((project) => project.repository !== result.repository), result],
      }));
      await queryClient.invalidateQueries({ queryKey: ["projects"] });
    },
  });
}

export function useDeliverLocal() {
  const queryClient = useQueryClient();
  return useMutation<LocalDeliveryReceipt, Error, { taskId: string; repository: string }>({
    retry: false, networkMode: "always",
    mutationFn: async ({ taskId, repository }) => {
      const receipt = await deliverLocalTask(taskId);
      if (receipt.taskId !== taskId || receipt.repository !== repository) {
        throw new LocalDeliveryRefusal(502, "invalid_delivery_identity", "主机返回的交付收据与任务不一致。");
      }
      return receipt;
    },
    onSettled: async (_receipt, _error, { taskId, repository }) => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["delivery-status", taskId] }),
        queryClient.invalidateQueries({ queryKey: ["tasks", taskId] }),
        queryClient.invalidateQueries({ queryKey: projectVersionsKey(repository), exact: true }),
      ]);
    },
  });
}
