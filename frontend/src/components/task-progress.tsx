import { useState, type ReactNode } from "react";
import { ArrowRight, ChevronDown, ChevronRight, FileCode2 } from "lucide-react";
import { ActivityStream } from "@/components/activity-stream";
import { DiffViewer } from "@/components/diff-viewer";
import { FunctionalValidationView } from "@/components/functional-validation";
import { functionalStatusLabel, normalizeFunctionalValidation } from "@/lib/functional-validation";
import { runStateStyle } from "@/lib/format";
import { runtimeMessage } from "@/lib/runtime-labels";
import { taskActionCopy, taskBlockerCopy } from "@/lib/task-status-copy";
import { uiLocale, type UiLocale } from "@/lib/ui-locale";
import type { Task } from "@/types";
import "./task-progress.css";

const COPY = {
  "zh-CN": {
    progress: "任务进展", count: (n: number) => `${n} 条执行记录`, hide: "收起执行记录",
    changes: "改动", fileCount: (n: number) => `${n} 个文件`, viewChanges: "查看改动", noDiff: "没有可显示的差异。",
    evidence: "查看证据", tests: "测试详情", staleTests: "查看旧版本测试",
    verified: "功能测试通过", failed: "测试未通过", missing: "功能尚未验证",
    stale: "测试未与当前记录的 PR 版本核对", unknown: "状态未知",
    blocker: "有阻塞", latest: "最近记录",
  },
  en: {
    progress: "Task progress", count: (n: number) => `${n} run ${n === 1 ? "event" : "events"}`, hide: "Hide run history",
    changes: "Changes", fileCount: (n: number) => `${n} ${n === 1 ? "file" : "files"}`,
    viewChanges: "View changes", noDiff: "No diff available.",
    evidence: "View evidence", tests: "Test details", staleTests: "Tests from the earlier revision",
    verified: "Functional tests passed", failed: "Tests failed", missing: "Functional tests not verified",
    stale: "Tests are not verified against the recorded PR revision", unknown: "Unknown status",
    blocker: "Blocked", latest: "Latest record",
  },
} satisfies Record<UiLocale, object>;
type Copy = (typeof COPY)[UiLocale];

const EN_STATE: Record<Task["state"], string> = {
  READY_FOR_HUMAN: "Waiting for review", RUNNING: "Running", BLOCKED_EXTERNAL: "Blocked",
  REWORK_REQUIRED: "Needs rework", FAILED_TERMINAL: "Failed", WAITING_FOR_OWNER: "Waiting for the owner",
};

function outcome(task: Task, locale: UiLocale, issue: boolean) {
  const copy = COPY[locale];
  const raw = task.blocker?.trim();
  const classification = task.failureClassification?.trim();
  const reason = classification ? runtimeMessage(classification) : undefined;
  const original = raw || classification;
  const localized = original ? taskBlockerCopy(original, locale) : "";
  const blocker = locale === "zh-CN" && reason?.nextStep ? reason.label
    : raw && localized && (locale === "zh-CN" || !/[\u3400-\u9fff]/.test(localized)) ? localized
    : original ? copy.blocker : "";
  const next = task.nextAction?.trim()
    ? taskActionCopy(task.nextAction, locale)
    : issue && locale === "zh-CN" ? reason?.nextStep : undefined;
  const latest = task.activity[task.activity.length - 1];
  const running = task.state === "RUNNING";
  const activity = running && latest?.type === "EXECUTOR_PROGRESS" ? latest.description.trim()
    : running && latest?.type === "EXECUTOR_RUNNING" && /[\u3400-\u9fff]/.test(latest.description) ? latest.description.trim()
    : "";
  // An explicit process finish is a historical lifecycle event, not successful
  // work, review, or permission to merge. Unknown types stay in history only.
  return { blocker, original, step: issue || task.state === "WAITING_FOR_OWNER" ? next : undefined, activity };
}

function WorkFiles({ task, showAll, copy }: { task: Task; showAll: () => void; copy: Copy }) {
  if (!task.changes.length) return null;
  const files = task.changes;
  return (
    <section className="work-files" aria-label={copy.changes}>
      <div className="work-files-heading">
        <h2>{copy.changes} <span>{copy.fileCount(files.length)}</span></h2>
        <button type="button" onClick={showAll}>
          {copy.viewChanges} <ArrowRight size={14} aria-hidden="true" />
        </button>
      </div>
      {files.slice(0,3).map((file,index) => (
        <details key={file.path + index}>
          <summary title={file.path}>
            <FileCode2 className="work-file-icon" size={16} aria-hidden="true"/>
            <span className="work-file-name">
              <span className="sr-only">{file.path.split("/").slice(0,-1).join("/")}/</span>{file.path.split("/").pop()}
            </span>
            <span className="text-ra-status-success">+{file.additions}</span>
            <span className="text-ra-status-error">−{file.deletions}</span>
            <ChevronDown size={15} aria-hidden="true"/>
          </summary>
          <div className="work-diff">
            <p>{file.path}</p>
            {file.diff ? <DiffViewer diff={file.diff} /> : <p>{copy.noDiff}</p>}
          </div>
        </details>
      ))}
    </section>
  );
}

export function TaskProgress({ task, supporting, openPane, title }: {
  task: Task;
  supporting: ReactNode;
  openPane: (pane: "changes" | "evidence") => void;
  title?: string;
}) {
  const [full, setFull] = useState(false);
  const locale = uiLocale();
  const copy = COPY[locale];
  const state = task.state;
  const issue = state === "FAILED_TERMINAL" || state === "REWORK_REQUIRED" || state === "BLOCKED_EXTERNAL";
  const waiting = state === "READY_FOR_HUMAN" || state === "WAITING_FOR_OWNER";
  const label = Object.hasOwn(EN_STATE, state) ? locale === "en" ? EN_STATE[state] : runStateStyle(state).label : copy.unknown;
  const { blocker, original, step, activity } = outcome(task, locale, issue);
  const functional = normalizeFunctionalValidation(task.functionalValidation, task.executor);
  const mismatched = functional.verified && task.draftPr && functional.head !== task.draftPr.headSha.toLowerCase();
  const validation = task.testStatus === "FAIL" || functional.status === "FAILED" ? copy.failed
    : mismatched ? copy.stale
    : functional.verified && state === "READY_FOR_HUMAN" ? copy.verified
    : functional.status === "FIXTURE_VERIFIED" ? functionalStatusLabel(functional.status, locale)
    : state === "READY_FOR_HUMAN" ? copy.missing : "";
  const proofDetails = task.functionalValidation && (
    <details className="work-tests">
      <summary><ChevronRight size={14} aria-hidden="true"/>{mismatched ? copy.staleTests : copy.tests}</summary>
      <FunctionalValidationView evidence={task.functionalValidation} executor={task.executor} locale={locale} />
    </details>
  );
  return (
    <article className="work-thread" aria-label={copy.progress} data-testid="task-thread-summary">
      {title && <h1>{title}</h1>}
      <div className="work-decision" data-tone={issue ? "error" : waiting ? "pending" : "neutral"} data-testid="task-level-one-meta">
        <h2><span aria-hidden="true"/>{label}</h2>
        {task.evidence.length > 0 && <button type="button" onClick={() => openPane("evidence")}>{copy.evidence}</button>}
      </div>
      <div className="work-report">
        {blocker ? <p title={original}>{blocker}</p> : activity && <p data-testid="last-execution-note"><span className="work-source">{copy.latest}{locale === "en" ? ": " : "："}</span>{activity}</p>}
        {step && step !== blocker && <p title={task.nextAction}>{step}</p>}
        {validation && <p data-testid="work-verification">{validation}</p>}
      </div>
      <WorkFiles task={task} copy={copy} showAll={() => openPane("changes")}/>
      <div className="work-log" data-testid={full ? undefined : "activity-stream"}>
        {task.activity.length > 0 && (
          <button type="button" aria-expanded={full} aria-controls="work-records" onClick={() => setFull(!full)}>
            <ChevronRight size={16} aria-hidden="true" />{full ? copy.hide : copy.count(task.activity.length)}
          </button>
        )}
        <div id="work-records">
          {full && <ActivityStream events={task.activity} showAllOnOpen />}
        </div>
      </div>
      <div className="work-meta">
        {proofDetails}
        {supporting}
      </div>
    </article>
  );
}

