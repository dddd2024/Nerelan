import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Square } from "lucide-react";
import { stopLocalTask } from "@/lib/platform-client";

export function StopLocalTask({ taskId, state }: { taskId: string; state: "available" | "stopping" }) {
  const [confirm, setConfirm] = useState(false);
  const client = useQueryClient();
  const stop = useMutation({
    mutationFn: () => stopLocalTask(taskId),
    retry: false,
    onSettled: () => {
      void client.invalidateQueries({ queryKey: ["tasks", taskId] });
      void client.invalidateQueries({ queryKey: ["goals"] });
    },
  });
  if (state === "stopping" || stop.isPending || stop.isSuccess) {
    return <p role="status" className="my-2 text-sm text-ra-text-secondary">正在停止助手，结束后会核对已写入的改动…</p>;
  }
  const button = "inline-flex min-h-9 items-center gap-2 rounded-lg border border-ra-border bg-ra-base px-3 text-sm text-ra-text hover:bg-ra-light";
  return (
    <div className="my-2 flex flex-wrap items-center gap-2">
      {!confirm ? (
        <button type="button" className={button} onClick={() => setConfirm(true)}>
          <Square aria-hidden className="size-3 fill-current" />停止并保留改动
        </button>
      ) : (
        <div role="group" aria-label="确认停止本次任务" className="space-y-2 rounded-xl border border-ra-border bg-ra-base p-3 text-sm">
          <p>只停止这次任务。已写入的改动会尽量保留为草稿，之后可以接着做。原项目不变。</p>
          <div className="flex gap-2">
            <button className={button} type="button" onClick={() => stop.mutate()}>确认停止</button>
            <button className="min-h-9 px-3 text-ra-text-secondary" type="button" onClick={() => setConfirm(false)}>继续运行</button>
          </div>
        </div>
      )}
      {stop.isError && <p role="alert" className="text-sm text-ra-status-error">未能确认停止，请先查看最新进度。</p>}
    </div>
  );
}
