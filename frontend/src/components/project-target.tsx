import { AppWindow, Check, ChevronDown, FolderOpen, FolderSymlink, Laptop } from "lucide-react";
import { cn } from "@/lib/cn";
import type { RegisteredProject } from "@/lib/project-client";

export const DEFAULT_PROJECT = "dddd2024/Nerelan";

interface ProjectTargetProps {
  repository: string;
  projects: RegisteredProject[];
  offline: boolean;
  canCreate: boolean;
  disabled: boolean;
  picking: boolean;
  onMode: (offline: boolean) => void;
  onPick: () => void;
  onSelect: (repository: string) => void;
}

/** A draft target is a choice, not permission to create a folder or run a task. */
export function ProjectTarget({
  repository, projects, offline, canCreate, disabled, picking, onMode, onPick, onSelect,
}: ProjectTargetProps) {
  const selected = projects.find(project => project.repository === repository);
  const folders = projects.filter(project => !project.offlineApp);
  return (
    <div className="space-y-3">
      {(canCreate || offline) && (
        <div role="group" aria-label="工作方式" className="grid grid-cols-2 gap-3">
          {([false, true] as const).map(create => {
            const active = offline === create;
            const Icon = create ? AppWindow : FolderOpen;
            const title = create ? "新建离线工具" : "修改已有项目";
            return (
              <button key={title} type="button" aria-label={title} aria-pressed={active}
                disabled={disabled} onClick={() => { if (!active) onMode(create); }}
                className={cn("flex min-w-0 items-center gap-3 rounded-xl border px-4 py-4 text-left transition-colors focus-visible:outline-2 focus-visible:outline-ra-accent disabled:opacity-60",
                  active ? "border-ra-accent bg-ra-accent/[0.055]" : "border-ra-border bg-ra-input hover:border-ra-border-strong hover:bg-ra-light")}>
                <span aria-hidden className={cn("grid size-10 shrink-0 place-items-center rounded-lg",
                  active ? "bg-ra-accent text-ra-base" : "bg-ra-tertiary text-ra-text-secondary")}>
                  <Icon className="size-[22px]" strokeWidth={1.7} />
                </span>
                <span className="min-w-0 flex-1">
                  <span className="block text-base font-semibold text-ra-text">{title}</span>
                  <span className="mt-0.5 block text-[13px] leading-5 text-ra-text-secondary">
                    {create ? "做一个可以在本机试用的网页" : "为电脑上的项目修改或添加功能"}
                  </span>
                </span>
                {active && <Check aria-hidden className="size-4 shrink-0 text-ra-accent" />}
              </button>
            );
          })}
        </div>
      )}
      {offline ? (
        <p className="flex min-h-10 items-center gap-2 px-1 text-[13px] leading-5 text-ra-text-secondary">
          <Laptop aria-hidden className="size-4 shrink-0 text-ra-accent" />
          开始时会创建独立项目。写下具体的输入和预期结果，保存前会在断网窗口试用。
        </p>
      ) : (
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <button type="button" aria-label="选择本地项目" disabled={disabled} onClick={onPick}
            title={selected?.repoDir || repository}
            className="flex min-h-10 min-w-0 flex-1 basis-64 items-center gap-2 rounded-lg px-1 text-sm text-ra-text hover:bg-ra-tertiary focus-visible:outline-2 focus-visible:outline-ra-accent">
            <FolderSymlink aria-hidden className="size-4 shrink-0 text-ra-accent" />
            <span className="text-ra-text-secondary">项目</span>
            <span className="min-w-0 truncate text-left font-medium" dir="rtl">
              <bdi dir="ltr">{selected?.repoDir || repository}</bdi>
            </span>
            <span className="shrink-0 px-1 text-[13px] text-ra-accent">{picking ? "正在选择…" : "选择文件夹"}</span>
          </button>
          {folders.length > 0 && (
            <label className="relative flex min-h-9 items-center gap-1 rounded-md px-2 text-[13px] text-ra-text-secondary hover:bg-ra-tertiary focus-within:ring-2 focus-within:ring-ra-accent">
              切换已有项目<ChevronDown aria-hidden className="size-3.5" />
              <select aria-label="切换已有项目" disabled={disabled} value={repository}
                onChange={event => onSelect(event.target.value)}
                className="absolute inset-0 w-full cursor-pointer bg-ra-input text-ra-text opacity-0">
                <option value={DEFAULT_PROJECT}>{DEFAULT_PROJECT}</option>
                {selected?.offlineApp || (!selected && repository !== DEFAULT_PROJECT)
                  ? <option value={repository} disabled>{repository}</option> : null}
                {folders.map(project => <option key={project.repository} value={project.repository}>{project.repoDir}</option>)}
              </select>
            </label>
          )}
        </div>
      )}
    </div>
  );
}
