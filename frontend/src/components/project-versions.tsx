import { useQuery } from "@tanstack/react-query";
import { CheckCircle2, FolderOpen, History, PencilLine, RefreshCw } from "lucide-react";
import { Link } from "react-router";
import { TrialReport, VersionActions } from "@/components/local-delivery-panel";
import { projectName } from "@/components/project-links";
import { PageHeader } from "@/components/page-header";
import { fetchProjectVersions, projectVersionsKey, trialRows, type ProjectItem, type RegisteredProject, type SavedVersion } from "@/lib/project-client";
import { displayTitle } from "@/lib/display-title";

const kinds = {
  draft: ["未完成的草稿", "接着做"],
  unsaved: ["已做完，还没保存", "查看并保存"],
  active: ["正在处理", "查看进度"],
  retry: ["还没写入改动", "选择助手继续"],
  plan: ["还没开始", "确认需求"],
} as const;

function detail(item: ProjectItem) {
  return item.goal_id ? `/?goal=${encodeURIComponent(item.goal_id)}` : `/tasks/${encodeURIComponent(item.task_id!)}`;
}

function title(item: ProjectItem) {
  const text = displayTitle(item.title, 56);
  const first = text.split(/[。！？]/, 1)[0].trim();
  return (first.length >= 6 ? first : text) || "本地修改";
}

function versionRef(item: SavedVersion, repository: string) {
  return { taskId: item.task_id, repository, commitSha: item.commit_sha, baseSha: item.base_sha };
}

// The version may move between current and older; its receipt and link role
// are stable. Do not use a row index, title, URL alone, or CSS selector input.
function savedVersionFocus(item: SavedVersion, repo: string, role: "changes" | "request" | "record") {
  return JSON.stringify([repo, item.task_id, item.commit_sha, item.base_sha, role, role === "request" ? item.goal_id : null]);
}

function VersionLinks({ item, repo }: { item: SavedVersion; repo: string }) {
  return <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-ra-text-secondary">
    <details key={item.commit_sha} className="min-w-0">
      <summary className="cursor-pointer py-1 hover:text-ra-text">
        <time dateTime={item.updated_at}>{new Date(item.updated_at).toLocaleString("zh-CN", { hour12: false })}</time>
      </summary>
      <span>{item.file_count} 个文件 · </span><code className="break-all">{item.commit_sha}</code>
    </details>
    <Link state={{ changesFor: item.task_id }} data-task-list-saved-version-focus={savedVersionFocus(item, repo, "changes")}
      className="underline-offset-4 hover:underline" to={`/tasks/${encodeURIComponent(item.task_id)}`}>查看改动</Link>
    {item.goal_id && <Link data-task-list-saved-version-focus={savedVersionFocus(item, repo, "request")}
      className="underline-offset-4 hover:underline" to={detail(item)}>原需求</Link>}
  </div>;
}

export function ProjectVersions({ project, desktop }: { project: RegisteredProject; desktop: boolean }) {
  const repo = project.repository;
  const { data, isPending, isError, refetch, isFetching } = useQuery({
    queryKey: projectVersionsKey(repo),
    queryFn: ({ signal }) => fetchProjectVersions(repo, signal),
    retry: false,
    refetchInterval: query => query.state.data?.unfinished.some(row => row.kind === "active") ? 4000 : false,
  });
  const current = data?.current;
  const original = data?.original;
  const older = data?.older.filter(item => item.checked) ?? [];
  const unverified = data?.older.filter(item => !item.checked) ?? [];
  return (
    <>
      <PageHeader title={projectName(project)} icon={FolderOpen} actions={
        <button type="button" disabled={isFetching} onClick={() => void refetch()}
          className="flex min-h-9 items-center gap-2 rounded-lg px-3 text-sm text-ra-text-secondary hover:bg-ra-tertiary">
          <RefreshCw aria-hidden className="size-4" />刷新
        </button>
      } />
      <p className="-mt-5 mb-6 break-all text-xs text-ra-text-tertiary">{project.offlineApp ? "离线网页 · 保存在这台电脑上" : project.repoDir}</p>
      {/* A cold query can be pending but paused offline, with no request in flight. */}
      {isPending && <p role="status" data-task-list-layout-incomplete>正在读取本机保存记录…</p>}
      {isError ? <p role="alert" data-task-list-layout-incomplete>暂时无法核对项目版本。请检查项目文件夹后刷新。</p> : data && (
        <div className="space-y-7" data-testid="project-versions">
          {data.unavailable > 0 && <p role="alert" className="text-sm text-ra-status-warning">有 {data.unavailable} 条保存记录暂时无法核对，已从可用版本中排除。</p>}
          <section aria-label="当前版本" className="rounded-2xl border border-ra-border bg-ra-base p-5 sm:p-6">
            {current ? <>
              <h2 className="flex items-center gap-2 text-sm font-medium text-ra-status-success">
                <CheckCircle2 aria-hidden className="size-4" /><span>当前可用版本</span>
                <span className="border-l border-ra-border pl-2 text-xs text-ra-text-secondary">第 {current.number} 版</span>
              </h2>
              <p className="mt-3 break-words text-lg font-medium leading-7 text-ra-text">{title(current)}</p>
              <VersionLinks item={current} repo={repo} />
              {trialRows(current.trials).length > 0 ? <TrialReport rows={trialRows(current.trials)} /> :
              <p className="mb-4 mt-3 text-sm text-ra-text-secondary">{project.offlineApp ? "网页结构和脚本语法已通过检查。打开试用，看看功能是否符合预期。" : current.can_try ? "最近一次通过保存检查的版本。试用会打开单独的副本。" : "最近一次通过保存检查的版本。取出文件后可按项目说明打开。"}</p>}
              {desktop && <VersionActions key={current.task_id} view="current" offline={project.offlineApp} canTry={current.can_try === true}
                receipt={versionRef(current, repo)} />}
            </> : <p className="text-sm text-ra-text-secondary">还没有通过检查并保存的版本。</p>}
          </section>

          {data.unfinished.length > 0 && <section aria-label="未完成">
            <h2 className="flex items-center gap-2 text-sm font-medium text-ra-text">
              <PencilLine aria-hidden className="size-4 text-ra-accent" />未完成
            </h2>
            <div className="divide-y divide-ra-border/70">
              {data.unfinished.map(item => {
                const trials = trialRows(item.trials);
                const [label, action] = trials.length
                  ? [trials.some(t => t.state === "failed") ? "试用发现问题，未保存" : "试用没完成，未保存", "查看结果"]
                  : kinds[item.kind];
                const href = item.kind === "plan" ? `/approvals?goal=${encodeURIComponent(item.goal_id!)}`
                  : item.kind === "unsaved" ? `/tasks/${encodeURIComponent(item.task_id!)}` : detail(item);
                return <div key={item.task_id ?? item.goal_id} className="flex flex-wrap items-center gap-3 py-3">
                  <div className="min-w-0 flex-1 basis-52">
                    <div className="text-xs text-ra-text-secondary">{label}{item.file_count ? ` · 已保留 ${item.file_count} 个文件的改动` : ""}</div>
                    <p className="mt-1 break-words text-sm font-medium text-ra-text">{title(item)}</p>
                  </div>
                  {item.kind === "draft" && <Link className="text-xs text-ra-text-secondary hover:underline" state={{ changesFor: item.task_id }} to={`/tasks/${item.task_id}`}>查看改动</Link>}
                  <Link className="rounded-lg border border-ra-border bg-ra-base px-3 py-2 text-sm hover:bg-ra-light" to={href}>
                    {item.kind === "draft" && !item.can_continue ? "查看原因" : action}
                  </Link>
                </div>;
              })}
            </div>
          </section>}

          {unverified.length > 0 && <section aria-label="未核验的保存记录">
            <h2 className="text-sm font-medium text-ra-text">没有检查结果的保存记录</h2>
            {unverified.map(item => <div key={item.task_id} className="flex flex-wrap gap-3 py-3 text-sm">
              <span className="text-ra-text-tertiary">第 {item.number} 版</span>
              <span className="min-w-0 flex-1 break-words">{title(item)}</span>
              <Link data-task-list-saved-version-focus={savedVersionFocus(item, repo, "record")}
                className="hover:underline" to={`/tasks/${encodeURIComponent(item.task_id)}`}>查看记录</Link>
            </div>)}
          </section>}
          {(original || older.length > 0) && <section aria-label="旧版本">
            <h2 className="flex items-center gap-2 text-sm font-medium text-ra-text">
              <History aria-hidden className="size-4 text-ra-text-secondary" />旧版本
            </h2>
            <p className="mt-1 text-xs text-ra-text-tertiary">取回时会新建文件夹，不覆盖当前版本。</p>
            <div className="divide-y divide-ra-border/70">
              {older.map(item => <div key={item.task_id} className="space-y-3 py-4">
                <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
                  <span className="text-xs text-ra-text-tertiary">第 {item.number} 版</span>
                  <p className="min-w-0 break-words text-sm font-medium">{title(item)}</p>
                </div>
                <VersionLinks item={item} repo={repo} />
                {desktop && <VersionActions key={item.commit_sha} view="older" receipt={versionRef(item, repo)}
                  canTry={item.checked === true && project.offlineApp === true} offline={project.offlineApp} />}
              </div>)}
              {original && <div className="flex flex-wrap items-center justify-between gap-3 py-3">
                <span className="text-sm text-ra-text-secondary">首次保存前的原版</span>
                {desktop && <VersionActions key={original.task_id} view="original" receipt={versionRef(original, repo)} />}
              </div>}
            </div>
          </section>}
          {!desktop && <p className="text-sm text-ra-text-secondary">请通过 Nerelan 桌面窗口打开，才能试用、修改或取回项目文件。</p>}
        </div>
      )}
    </>
  );
}
