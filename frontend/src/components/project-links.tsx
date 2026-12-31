import { ChevronRight, Folder } from "lucide-react";
import { Link, useLocation } from "react-router";
import type { PlatformGoal } from "@/lib/platform-client";
import { localProjects, type RegisteredProject } from "@/lib/project-client";
import { needsReview } from "@/lib/goal-view";
import { taskProjectHref } from "@/lib/task-project";
import { SavedToolRow } from "@/components/saved-tool-row";
import { cn } from "@/lib/cn";

export function projectName(project: RegisteredProject) {
  if (project.offlineApp) return project.appTitle?.split(/[。！？\n]/, 1)[0].trim().slice(0, 30) || "新建离线小工具";
  return project.repoDir.split(/[\\/]/).filter(Boolean).at(-1) ?? project.repository;
}

export function projectDestination(project: RegisteredProject) {
  return project.mode === "directory" ? "任务记录" : "版本和草稿";
}

/** Only group a host-registered local identity. Identical folder names stay distinct. */
export function splitProjects(goals: PlatformGoal[], catalog?: RegisteredProject[]) {
  const projects = localProjects(catalog).filter(project => {
    if (!project.offlineApp) return true;
    const history = goals.filter(goal => goal.repository === project.repository);
    // An offline seed with only unstarted requests belongs under recent
    // goals. Don't offer to run it, or hide an app outside the current page.
    return history.length === 0 ? Boolean(project.appTitle)
      : history.some(goal => !needsReview(goal) || goal.local_source || goal.task_links?.length);
  });
  const ids = new Set(projects.map(project => project.repository));
  const recent = new Map<string, number>();
  for (const goal of goals) {
    const updated = Date.parse(goal.updated_at) || 0;
    recent.set(goal.repository, Math.max(updated, recent.get(goal.repository) ?? 0));
  }
  projects.sort((a, b) => (recent.get(b.repository) ?? 0) - (recent.get(a.repository) ?? 0));
  return { projects, remaining: goals.filter(goal => !ids.has(goal.repository) || needsReview(goal)) };
}

export function ProjectLinks({ projects, compact = false, desktop = false }: {
  projects: RegisteredProject[]; compact?: boolean; desktop?: boolean;
}) {
  const location = useLocation();
  const selected = new URLSearchParams(location.search).get("repository");
  if (!projects.length) return null;
  return (
    <section aria-label="本机项目" className={compact ? "mb-4" : "mt-7"}>
      <h2 className={cn("px-2.5 py-1.5 font-medium text-ra-text-tertiary", compact ? "text-[11px]" : "text-xs")}>本机项目</h2>
      <div className={cn("custom-scrollbar overflow-y-auto", compact ? "max-h-64" : desktop && projects.some(item => item.offlineApp)
        ? "max-h-72 space-y-2 p-0.5" : "max-h-72 divide-y divide-ra-border/60")}>
        {projects.map(project => {
          const name = projectName(project);
          const duplicate = projects.some(other => other !== project && projectName(other) === name);
          if (desktop && !compact && project.offlineApp && project.mode === "local") {
            return <SavedToolRow key={project.repository} repository={project.repository}
              name={name} location={duplicate ? project.repoDir : undefined} />;
          }
          return (
            <Link key={project.repository} to={taskProjectHref(project.repository)!} title={project.repoDir}
              aria-current={selected === project.repository ? "page" : undefined}
              className={cn("flex min-w-0 items-center gap-2.5 rounded-lg px-2.5 text-ra-text hover:bg-ra-tertiary aria-[current=page]:bg-ra-tertiary",
                compact ? "py-2 text-[13px]" : "py-3 text-sm")}>
              <Folder aria-hidden className={cn("shrink-0 text-ra-accent", compact ? "size-4" : "size-5")} />
              <span className="min-w-0 flex-1">
                <span className="block truncate font-medium">{name}</span>
                {(!compact || duplicate) && (
                  <span className="block truncate text-left text-xs text-ra-text-tertiary" dir={duplicate ? "rtl" : undefined}>
                    <bdi dir="ltr">{project.offlineApp && !duplicate ? "离线网页" : project.repoDir}</bdi>
                  </span>
                )}
              </span>
              {!compact && <span className="text-xs text-ra-text-secondary">{projectDestination(project)}</span>}
              <ChevronRight aria-hidden className="size-3.5 shrink-0 text-ra-text-tertiary" />
            </Link>
          );
        })}
      </div>
    </section>
  );
}
