import { Link, useSearchParams } from "react-router";
import { useEffect, useMemo } from "react";
import { FolderOpen, ListChecks } from "lucide-react";
import { useRegisteredProjects } from "@/hooks/use-projects";
import { EmptyState } from "@/components/empty-state";
import { projectName } from "@/components/project-links";
import { ProjectVersions } from "@/components/project-versions";
import { useTasks } from "@/hooks/use-tasks";
import { usePlatformStatus } from "@/hooks/use-platform";
import { taskDiskHoldLine } from "@/lib/disk-status";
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
      queueHold={taskDiskHoldLine(platform.isSuccess && !platform.isPaused ? platform.data.coordinator?.disk : null,
        filtered?.filter(t => (!t.backendStatus || t.backendStatus === "QUEUED") && !t.savedCommit && t.state === "WAITING_FOR_OWNER" && !t.blocker).map(t => t.id) ?? [])}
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

  if (folder) return (
    <PageSurface data-testid="tasks-page" measureClassName="max-w-[820px]">
      <div data-testid="tasks-repository-filter">
        <PageHeader title={projectName(folder)} icon={FolderOpen} className="break-all"
          description={<><span className="font-medium">普通文件夹 · 任务记录</span><br />{folder.repoDir}</>}
          actions={<Link to="/tasks" className="rounded-lg px-3 py-2 text-sm text-ra-text-secondary hover:bg-ra-tertiary">查看全部任务</Link>} />
      </div>
      {canChooseLocal && filtered?.length === 0 && !isLoading && !isError ? (
        <EmptyState title="这个文件夹还没有任务"
          description="请在首页的「切换已有项目」中选择上面的路径。普通文件夹没有 Git 版本记录。"
          action={<Link to="/" className="inline-flex rounded-lg bg-ra-accent px-4 py-2 text-sm text-ra-base hover:bg-ra-accent-hover">回到首页</Link>} />
      ) : inbox}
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
          <span className="min-w-0 truncate">项目 · {repository}</span>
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
