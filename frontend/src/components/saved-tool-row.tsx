import { useEffect, useRef, useState } from "react";
import { AppWindow, ArrowUpRight, ChevronRight, LoaderCircle } from "lucide-react";
import { Link } from "react-router";
import { fetchProjectVersions, previewLocalApp } from "@/lib/project-client";
import { taskProjectHref } from "@/lib/task-project";

type Feedback = { kind: "reading" | "opened" | "error"; text: string };

/** Read the actual save order only on demand. A newer unreadable save must
 * never cause a silent fallback to an earlier version. */
export function SavedToolRow({ repository, name, location }: {
  repository: string;
  name: string;
  location?: string;
}) {
  const [feedback, setFeedback] = useState<Feedback>();
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => pending.current?.abort(), []);

  async function open() {
    if (pending.current) return;
    const read = new AbortController();
    pending.current = read;
    setFeedback({ kind: "reading", text: "正在核对已保存的版本…" });
    let sent = false;
    try {
      const versions = await fetchProjectVersions(repository, read.signal);
      if (read.signal.aborted) return;
      const saved = versions.current;
      if (versions.unavailable !== 0 || !saved || saved.checked !== true || saved.can_try !== true
          || !Number.isSafeInteger(saved.number) || saved.number < 1
          || versions.older.some(row => !Number.isSafeInteger(row?.number) || row.number < 1 || row.number >= saved.number)
          || typeof saved.task_id !== "string" || !/^[a-zA-Z0-9_-]{1,160}$/.test(saved.task_id)
          || typeof saved.commit_sha !== "string" || !/^[a-f0-9]{40}$/.test(saved.commit_sha)) {
        setFeedback({ kind: "error", text: "没有可确认的最新保存版。请查看「版本和草稿」。" });
        return;
      }
      sent = true;
      await previewLocalApp({ repository, taskId: saved.task_id, commitSha: saved.commit_sha });
      if (!read.signal.aborted) setFeedback({
        kind: "opened",
        text: "已打开第 " + saved.number + " 版 · " + saved.commit_sha.slice(0, 8)
          + (versions.unfinished.length ? " · 未包含尚未保存的改动" : ""),
      });
    } catch {
      if (!read.signal.aborted) setFeedback({ kind: "error", text: sent
        ? "未能确认打开结果。请先检查试用窗口，避免重复打开。"
        : "暂时无法核对项目，请查看「版本和草稿」。" });
    } finally {
      pending.current = null;
    }
  }

  const busy = feedback?.kind === "reading";
  const Icon = busy ? LoaderCircle : ArrowUpRight;
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-3 rounded-xl border border-ra-border bg-ra-input px-4 py-3">
      <Link to={taskProjectHref(repository)!} title={location ?? name}
        className="flex min-w-0 flex-1 basis-52 items-center gap-3 rounded-lg text-ra-text hover:text-ra-accent focus-visible:ring-2 focus-visible:ring-ra-accent">
        <span className="grid size-10 shrink-0 place-items-center rounded-lg bg-ra-accent/10 text-ra-accent">
          <AppWindow aria-hidden className="size-5" />
        </span>
        <span className="min-w-0">
          <span className="block truncate text-[15px] font-medium">{name}</span>
          {location && <span dir="rtl" className="block truncate text-left text-xs text-ra-text-tertiary"><bdi dir="ltr">{location}</bdi></span>}
          <span className="mt-0.5 flex items-center gap-1 text-xs text-ra-text-secondary">
            离线网页 · 版本和草稿 <ChevronRight aria-hidden className="size-3.5" />
          </span>
        </span>
      </Link>
      <button type="button" onClick={event => { if (event.detail <= 1) void open(); }} disabled={busy} aria-label={"打开已保存版 · " + (location ?? name)}
        className="inline-flex min-h-10 shrink-0 items-center gap-1.5 rounded-lg bg-ra-accent px-3.5 text-sm font-medium text-ra-base hover:bg-ra-accent-hover focus-visible:outline-2 disabled:opacity-60">
        {busy ? "正在打开" : "打开已保存版"}<Icon aria-hidden className={busy ? "size-4 animate-spin" : "size-4"} />
      </button>
      {feedback && <p role={feedback.kind === "error" ? "alert" : "status"}
        className={"basis-full text-[13px] " + (feedback.kind === "error" ? "text-ra-status-warning" : "text-ra-text-secondary")}>
        {feedback.text}
      </p>}
    </div>
  );
}
