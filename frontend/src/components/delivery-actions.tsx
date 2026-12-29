import { useEffect, useRef, useState, type ReactNode } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  deliveryStatus, projectVersionsKey, recoverDelivery, savedAttempt, type RecoveryConfirmation,
} from "@/lib/project-client";

type Proposal = RecoveryConfirmation & { id: string; until: number };
const action = "rounded-md border border-ra-border px-3 py-1.5 text-sm text-ra-text";
const expired = "本次确认已过期。请刷新状态并重新核对。";

function refusal(error: unknown) {
  switch (error instanceof Error ? error.message : "") {
    case "local_delivery_in_progress": return "另一个保存操作仍在进行，请等待结束后刷新状态。";
    case "local_delivery_lock_unavailable":
    case "delivery_writer_unverified": return "无法确认原保存操作的写入权限，请人工核对。";
    case "delivery_recovery_unverified":
    case "delivery_identity_changed": return "原保存记录或当前文件状态无法核对，确认也可能已过期。请人工检查。";
    case "validation_command_failed": return "重新检查未通过，请查看任务记录。";
    default: return "未能确认恢复结果。请刷新并核对任务记录，避免重复操作。";
  }
}

export function DeliveryActions({ taskId, repository, saving, unknown, children }: {
  taskId: string; repository: string; saving: boolean; unknown: boolean; children: ReactNode;
}) {
  const client = useQueryClient();
  const status = useQuery({
    queryKey: ["delivery-status", taskId], queryFn: ({ signal }) => deliveryStatus(taskId, signal),
    retry: false, networkMode: "always", refetchOnWindowFocus: false, refetchOnReconnect: false, refetchOnMount: "always",
  });
  const [proposal, setProposal] = useState<Proposal>();
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const locked = useRef(false);
  const attempt = savedAttempt(taskId);

  function refresh() {
    return Promise.all([
      client.invalidateQueries({ queryKey: ["delivery-status", taskId] }),
      client.invalidateQueries({ queryKey: ["tasks", taskId] }),
      client.invalidateQueries({ queryKey: projectVersionsKey(repository), exact: true }),
    ]);
  }

  useEffect(() => {
    if (!proposal) return;
    const timer = window.setTimeout(() => {
      setProposal(undefined);
      setMessage(expired);
      void refresh();
    }, Math.max(0, proposal.until - Date.now()));
    return () => window.clearTimeout(timer);
  }, [proposal]);

  async function run(choice?: Proposal) {
    if (locked.current || !attempt || status.data !== "CANDIDATE_HEAD" || !status.isSuccess || status.isFetching) return;
    const until = Date.now() + 120_000;
    setProposal(undefined);
    if (choice && (choice.id !== attempt || Date.now() >= choice.until)) {
      setMessage(expired);
      await refresh();
      return;
    }
    locked.current = true;
    setBusy(true);
    try {
      const next = await recoverDelivery(taskId, attempt, choice);
      if (next) {
        if (Date.now() < until) setProposal({ ...next, id: attempt, until });
        else { setMessage(expired); await refresh(); }
      } else {
        setMessage("主机已返回完成结果，正在核对正式保存回执。");
        await refresh();
      }
    } catch (error) {
      setMessage(refusal(error) + (choice ? " 检查输出、交付分支或部分文件可能已生成。" : ""));
      await refresh();
    } finally {
      locked.current = false;
      setBusy(false);
    }
  }

  if (saving) return <>{children}</>;
  if (busy || status.isFetching) return <p role="status">{busy ? "正在处理恢复请求…" : "正在核对保存状态…"}</p>;
  const state = status.isSuccess ? status.data : null;
  if (state === "NO_INTENT" && !unknown && !message) return <>{children}</>;
  if (state === "CANDIDATE_HEAD" && attempt && !message) {
    if (!proposal) return <button type="button" className={action} onClick={() => void run()}>核对能否恢复</button>;
    return <div className="space-y-2 text-sm">
      <p>将重新运行项目检查，补齐已有版本的保存记录。如交付分支缺失，可能按原授权创建。不会重置暂存区或覆盖已有导出文件。</p>
      <p>请在两分钟内确认。即使恢复失败，也可能留下检查输出、分支或部分文件。</p>
      <button type="button" className={action} onClick={() => void run(proposal)}>确认重新检查并完成保存</button>
      <button type="button" className={action} onClick={() => setProposal(undefined)}>取消</button>
    </div>;
  }
  const reason = !state ? "暂时无法读取保存状态，请先人工核对。"
    : state === "LEGACY" ? "这是早期交付记录，请人工核对，不能据此恢复。"
    : state === "RECORDED" ? "主机已有保存记录，请核对任务详情中的正式回执。"
    : state === "CANDIDATE_HEAD" && !attempt ? "此窗口没有原保存编号，请人工核对已有版本。"
    : "无法确认是否可以继续保存，请人工核对工作区和交付记录。";
  return <div className="space-y-2 text-sm">
    <p role="status">{message || reason}</p>
    <button className={action} type="button" onClick={() => {
      setMessage("");
      setProposal(undefined);
      void refresh();
    }}>刷新保存状态</button>
  </div>;
}
