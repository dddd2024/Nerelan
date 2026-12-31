import { Link, useSearchParams } from "react-router";
import { useEffect, useMemo } from "react";
import { ListChecks } from "lucide-react";
import { useRegisteredProjects } from "@/hooks/use-projects";
import { projectName } from "@/components/project-links";
import { ProjectVersions } from "@/components/project-versions";
import { useTasks } from "@/hooks/use-tasks";
import { usePlatformStatus } from "@/hooks/use-platform";
import { diskHoldLine } from "@/lib/disk-status";
import { QUOTA_WAIT_REFRESH_MS } from "@/lib/task-client";
import { TaskInbox } from "@/components/task-inbox";
import { PageHeader, PageSurface } from "@/components/page-header";
import { taskCopy } from "@/lib/ui-locale";

export const TASK_LIST_REFRESH_INTERVAL_MS = 2_500;

export function TasksPage() {
  const { data, isLoading, isError, error, refetch } = useTasks();
  const platform = usePlatformStatus();
  const [searchParams] = useSearchParams();
  const repository = searchParams.get("repository")?.trim() ?? "";
  const { data: projects, canChooseLocal } = useRegisteredProjects();
  const registered = projects?.find(project => project.repository === repository);
  const local = registered?.mode === "local" ? registered : undefined;
  const folder = registered?.mode === "directory" ? registered : undefined;
  const filtered = useMemo(
    () =>
      repository && data
        ? data.filter((task) => task.repository === repository)
        : data,
    [data, repository],
  );
  const refreshMs = filtered?.some((task) => task.state === "RUNNING") ? TASK_LIST_REFRESH_INTERVAL_MS
    : filtered?.some((task) => task.state === "QUOTA_WAIT") ? QUOTA_WAIT_REFRESH_MS : 0;

  useEffect(() => {
    if (!refreshMs) return;

    const intervalId = window.setInterval(() => {
      if (refreshMs === QUOTA_WAIT_REFRESH_MS && document.hidden) return;
      void refetch().catch(() => undefined);
    }, refreshMs);

    return () => window.clearInterval(intervalId);
  }, [refreshMs, refetch]);

  useEffect(() => {
    const reconcile = () => {
      void refetch().catch(() => undefined);
    };

    window.addEventListener("focus", reconcile);
    window.addEventListener("online", reconcile);
    document.addEventListener("visibilitychange", reconcile);
    return () => {
      window.removeEventListener("focus", reconcile);
      window.removeEventListener("online", reconcile);
      document.removeEventListener("visibilitychange", reconcile);
    };
  }, [refetch]);

  const inbox = (
    <TaskInbox
      tasks={filtered}
      isLoading={isLoading}
      isError={isError}
      error={error}
      onRetry={() => void refetch()}
      queueHold={diskHoldLine(platform.data?.coordinator?.disk)}
    />
  );
  if (local) return (
    <PageSurface data-testid="tasks-page" measureClassName="max-w-[820px]">
      <ProjectVersions key={local.repository} project={local} desktop={canChooseLocal} />
      <details data-testid="project-task-history" className="mt-8 border-t border-ra-border pt-4">
        <summary className="mb-3 w-fit cursor-pointer text-sm text-ra-text-secondary">查看这个项目的任务记录</summary>
        {inbox}
      </details>
    </PageSurface>
  );

  return (
    <PageSurface data-testid="tasks-page">
      <PageHeader title={taskCopy().tasksTitle} icon={ListChecks} className="mb-5" />
      {repository ? (
        <div
          data-testid="tasks-repository-filter"
          className="mb-3 flex items-center gap-2 text-xs text-ra-text-tertiary"
        >
          {folder ? (
            <span className="min-w-0">
              <span className="block text-sm font-medium text-ra-text">普通文件夹 · {projectName(folder)}</span>
              <span className="block break-all">{folder.repoDir}</span>
            </span>
          ) : <span className="min-w-0 truncate">项目 · {repository}</span>}
          <Link
            to="/tasks"
            className="shrink-0 text-ra-text-secondary hover:text-ra-text focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
          >
            查看全部
          </Link>
        </div>
      ) : null}
      {inbox}
    </PageSurface>
  );
}
