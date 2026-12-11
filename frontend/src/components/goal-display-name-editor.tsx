import { useId, useRef, useState } from "react";
import { Pencil } from "lucide-react";
import { GOAL_DISPLAY_NAME_MAX, saveGoalDisplayName } from "@/lib/goal-display-names";

export function GoalDisplayNameEditor({ goalId, original, name }: {
  goalId: string;
  original: string;
  name?: string;
}) {
  const titleId = useId();
  const inputId = useId();
  const dialog = useRef<HTMLDialogElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const [draft, setDraft] = useState("");
  const [error, setError] = useState(false);

  return <>
    <button ref={button} type="button" aria-label="编辑目标显示名" title="编辑目标显示名"
      className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-ra-text-secondary hover:bg-ra-tertiary hover:text-ra-text focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
      onClick={() => { setDraft(name ?? ""); setError(false); dialog.current?.showModal(); }}>
      <Pencil aria-hidden="true" className="h-4 w-4" />
    </button>
    <dialog ref={dialog} aria-labelledby={titleId} onClose={() => button.current?.focus()}
      className="m-auto w-[min(92vw,24rem)] rounded-xl border border-ra-border bg-ra-base p-5 text-ra-text shadow-xl backdrop:bg-black/35">
      <form onSubmit={(event) => {
        event.preventDefault();
        if (saveGoalDisplayName(goalId, draft)) dialog.current?.close();
        else setError(true);
      }}>
        <h2 id={titleId} className="text-base font-semibold">编辑目标显示名</h2>
        <p className="mt-2 text-xs leading-relaxed text-ra-text-secondary">仅保存在这个浏览器，不改变任务内容。留空恢复默认标题。</p>
        <p className="mt-2 max-h-20 overflow-auto break-words text-xs text-ra-text-secondary">原始标题：{original}</p>
        <label htmlFor={inputId} className="mt-4 block text-sm">显示名</label>
        <input id={inputId} autoFocus value={draft} onChange={(event) => { setDraft(event.target.value); setError(false); }}
          maxLength={GOAL_DISPLAY_NAME_MAX} placeholder="例如：修复任务创建流程"
          className="mt-1 w-full rounded-md border border-ra-border bg-ra-workspace px-3 py-2 text-sm focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent" />
        {error && <p role="alert" className="mt-2 text-sm text-ra-status-error">这个浏览器无法保存显示名。</p>}
        <div className="mt-4 flex justify-end gap-2">
          <button type="button" onClick={() => dialog.current?.close()} className="rounded-md px-3 py-2 text-sm hover:bg-ra-tertiary">取消</button>
          <button type="submit" className="rounded-md bg-ra-accent px-3 py-2 text-sm font-medium text-white">保存显示名</button>
        </div>
      </form>
    </dialog>
  </>;
}
