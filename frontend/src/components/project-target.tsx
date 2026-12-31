import { AppWindow, ChevronDown, FolderOpen } from "lucide-react";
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
  const location = selected?.repoDir || repository;

  return (
    <div role="group" aria-label="工作方式" className="flex min-w-0 items-center gap-1 px-3 pb-2 text-[13px] text-ra-text">
      <label title={offline ? "新建离线工具" : location}
        className="relative flex min-h-9 min-w-0 items-center gap-2 rounded-lg px-2 hover:bg-ra-light focus-within:ring-2 focus-within:ring-ra-accent">
        {offline ? <AppWindow aria-hidden className="size-4 shrink-0 text-ra-accent" />
          : <FolderOpen aria-hidden className="size-4 shrink-0 text-ra-accent" />}
        <span dir="rtl" className="min-w-0 truncate text-left font-medium">
          <bdi dir="ltr">{offline ? "新建离线工具" : location}</bdi>
        </span>
        <ChevronDown aria-hidden className="size-4 shrink-0" />
        <select aria-label="切换已有项目" disabled={disabled} value={offline ? "" : repository}
          onChange={event => {
            const target = event.target.value;
            if (!target) onMode(true);
            else if (target === repository) onMode(false);
            else onSelect(target);
          }}
          className="absolute inset-0 w-full cursor-pointer bg-ra-input text-ra-text opacity-0">
          {(canCreate || offline) && <option value="">新建离线工具</option>}
          <optgroup label="修改已有项目">
            <option value={DEFAULT_PROJECT}>{DEFAULT_PROJECT}</option>
            {(selected?.offlineApp || (!selected && repository !== DEFAULT_PROJECT))
              ? <option value={repository} disabled>{repository}</option> : null}
            {folders.map(project => <option key={project.repository} value={project.repository}>{project.repoDir}</option>)}
          </optgroup>
        </select>
      </label>
      {!offline && <button type="button" aria-label="选择本地项目" disabled={disabled} onClick={onPick}
        className="min-h-9 shrink-0 rounded-lg px-2 text-ra-text-secondary hover:bg-ra-light focus-visible:outline-2 disabled:opacity-60">
        {picking ? "正在选择…" : "选择文件夹"}
      </button>}
    </div>
  );
}
