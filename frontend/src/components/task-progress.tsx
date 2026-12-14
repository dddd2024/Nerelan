import { useState, type ReactNode } from "react";
import { ChevronDown, ChevronRight, ArrowRight, FileCode2, CircleAlert, Terminal, MoonStar, Clock3 } from "lucide-react";
import { ActivityStream } from "@/components/activity-stream";
import { DiffViewer } from "@/components/diff-viewer";
import { FunctionalValidationView } from "@/components/functional-validation";
import { functionalStatusLabel, normalizeFunctionalValidation } from "@/lib/functional-validation";
import { runtimeMessage } from "@/lib/runtime-labels";
import { taskCopy, uiLocale, type UiLocale } from "@/lib/ui-locale";
import { formatAbsolute, runStateStyle } from "@/lib/format";
import { taskActionCopy, taskBlockerCopy } from "@/lib/task-status-copy";
import type { ActivityEvent, Task } from "@/types";
import "./task-progress.css";

const COPY = {
  "zh-CN": {
    progress: "任务进展", record: "执行记录", empty: "暂无执行记录。", close: "收起执行记录",
    count: (n: number) => `${n} 条执行记录`, files: "文件改动",
    fileCount: (n: number) => `${n} 个文件`, all: "查看全部", noDiff: "没有可显示的差异。",
    evidence: "查看证据", latest: "最近记录：", unknownEvent: "有一条新的执行记录。",
    pr: "已记录", draftPr: "已记录草稿", merged: "已记录合并", closed: "已记录关闭",
    passed: "已有检查通过记录；未提供功能验证证据。", failed: "检查未通过。",
    running: "检查正在运行。", pending: "暂无检查结果。",
    verified: "功能测试结果已绑定到受测提交。",
    verificationMismatch: "已有功能测试结果，但未证实适用于这个 PR 的已记录版本。",
    stateUnknown: "状态未知", genericBlocker: "系统记录了阻塞原因。",
  },
  en: {
    progress: "Task progress", record: "Run history", empty: "No run history yet.", close: "Hide run history",
    count: (n: number) => `${n} run ${n === 1 ? "event" : "events"}`, files: "Changed files",
    fileCount: (n: number) => `${n} ${n === 1 ? "file" : "files"}`, all: "View all", noDiff: "No diff available.",
    evidence: "View evidence", latest: "Latest record: ", unknownEvent: "A new activity event was recorded.",
    pr: "Recorded", draftPr: "Recorded draft", merged: "Recorded merged", closed: "Recorded closed",
    passed: "Passing checks were recorded; no functional verification evidence is available.",
    failed: "Checks did not pass.", running: "Checks are running.", pending: "No check results yet.",
    verified: "Functional test results are bound to the tested commit.",
    verificationMismatch: "Functional results exist but are not confirmed for this PR's recorded revision.",
    stateUnknown: "Unknown status", genericBlocker: "A blocker was recorded.",
  },
} satisfies Record<UiLocale, object>;
type Copy = (typeof COPY)[UiLocale];

const EXECUTOR_NAMES: Readonly<Record<string, string>> = {
  codex: "Codex", claude_code: "Claude Code", opencode: "OpenCode",
};
const EN_STATE: Record<Task["state"], string> = {
  READY_FOR_HUMAN: "Waiting for review", RUNNING: "Running", BLOCKED_EXTERNAL: "Blocked",
  REWORK_REQUIRED: "Needs rework", FAILED_TERMINAL: "Failed", WAITING_FOR_OWNER: "Waiting for the owner",
};
// Do not elevate a completion/review event (which has no binding here) to a
// current result. This small set of history labels describes only the event.
const HISTORY: Partial<Record<ActivityEvent["type"], [string, string]>> = {
  DISCOVERED: ["任务已记录", "Task recorded"],
  WORKSPACE_READY: ["工作区已就绪", "Workspace prepared"],
  EXECUTOR_RUNNING: ["已开始执行", "Execution started"],
  EXECUTOR_FINISHED: ["执行已结束", "Execution ended"],
  COMMITTED: ["有提交记录", "A commit was recorded"],
  PUSHED: ["有分支推送记录", "A branch push was recorded"],
  DRAFT_PR_OPEN: ["有 PR 创建记录", "PR creation was recorded"],
  WORKFLOWS_OBSERVED: ["有流水线检查记录", "Workflow checks were recorded"],
  LOCAL_VALIDATED: ["有本地检查记录", "Local checks were recorded"],
  READY_FOR_HUMAN: ["有一条审查相关记录", "A review-related event was recorded"],
};

function activitySummary(task: Task, locale: UiLocale): string {
  const latest = task.activity[task.activity.length - 1];
  if (!latest) return "";
  const copy = COPY[locale];
  const live = task.state === "RUNNING" && (latest.type === "EXECUTOR_PROGRESS" || latest.type === "EXECUTOR_RUNNING");
  // Public progress text comes from the existing event projection. Copy it,
  // never parse it into a result or promote text from an earlier run.
  const description = latest.description.trim();
  if (live && description && (latest.type === "EXECUTOR_PROGRESS" || /[\u3400-\u9fff]/.test(description))) {
    return description;
  }
  const label = Object.hasOwn(HISTORY, latest.type) ? HISTORY[latest.type] : undefined;
  return label ? copy.latest + label[locale === "en" ? 1 : 0] : copy.unknownEvent;
}

function verificationSummary(task: Task, locale: UiLocale, issue: boolean, proof: ReturnType<typeof normalizeFunctionalValidation>, revisionMismatch: boolean) {
  const copy = COPY[locale];
  if (task.testStatus === "FAIL") return copy.failed;
  if (task.functionalValidation || task.validationCommandId === "approved_functional_checks") {
    if (revisionMismatch) return copy.verificationMismatch;
    if (proof.status === "VERIFIED") return copy.verified;
    return functionalStatusLabel(proof.status, locale);
  }
  if (task.testStatus === "PASS") return issue ? "" : copy.passed;
  if (task.testStatus === "RUNNING") return copy.running;
  return copy.pending;
}

function nextAndBlocker(task: Task, locale: UiLocale, issue: boolean) {
  const copy = COPY[locale];
  const raw = task.blocker?.trim();
  const classification = task.failureClassification?.trim();
  const reason = classification ? runtimeMessage(classification) : undefined;
  // When there is a supported code, use the existing Chinese label. Most raw
  // blocker strings already are localized by the host; keep them verbatim.
  const original = raw || classification;
  const localizedBlocker = original ? taskBlockerCopy(original, locale) : "";
  const blocker = locale === "zh-CN" && reason?.nextStep ? reason.label
    : raw && localizedBlocker && (locale === "zh-CN" || !/[\u3400-\u9fff]/.test(localizedBlocker)) ? localizedBlocker
    : original ? copy.genericBlocker : "";
  const next = !task.nextAction?.trim() && issue && locale === "zh-CN" && reason?.nextStep
    ? reason.nextStep : taskActionCopy(task.nextAction, locale);
  return { blocker, original, next };
}

function eventRange(first: ActivityEvent, last: ActivityEvent, locale: UiLocale) {
  if (!first || !last || !first.timestamp || !last.timestamp) return "";
  const start = new Date(first.timestamp), end = new Date(last.timestamp);
  if (isNaN(start.getTime()) || isNaN(end.getTime()) || start > end) return "";
  const fmt = (date: Date, day = true) => date.toLocaleString(locale, {
    ...(day ? { month: "short", day: "numeric" } : {}), hour: "2-digit", minute: "2-digit", hour12: false,
  });
  return start.getTime() === end.getTime() ? fmt(start) : fmt(start) + " – " + fmt(end, start.toDateString() !== end.toDateString());
}

function WorkFiles({ task, showAll, copy }: { task: Task; showAll: () => void; copy: Copy }) {
  if (!task.changes.length) return null;
  const files = task.changes;
  const add = files.reduce((n,file) => n + file.additions, 0);
  const del = files.reduce((n,file) => n + file.deletions, 0);
  return (
    <section className="work-files" aria-label={copy.files}>
      <button type="button" className="work-files-heading" onClick={showAll}>
        {copy.fileCount(files.length)} <span className="text-ra-status-success">+{add}</span>
        <span className="text-ra-status-error">−{del}</span>
        <span>{copy.all} <ArrowRight size={14} aria-hidden="true" /></span>
      </button>
      {files.slice(0,3).map((file,index) => (
        <details key={file.path + index}>
          <summary title={file.path}>
            <FileCode2 className="work-file-icon" size={17} aria-hidden="true"/>
            <span className="work-file-name">
              <span className="sr-only">{file.path.split("/").slice(0,-1).join("/")}/</span>{file.path.split("/").pop()}
            </span>
            <span className="text-ra-status-success">+{file.additions}</span>
            <span className="text-ra-status-error">−{file.deletions}</span>
            <span className="diff-bar" aria-hidden="true">
              <span style={{flexGrow:file.additions}}/><span style={{flexGrow:file.deletions}}/>
            </span>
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
  const events = task.activity;
  const locale = uiLocale();
  const copy = COPY[locale];
  const issue = task.state === "FAILED_TERMINAL" || task.state === "REWORK_REQUIRED" || task.state === "BLOCKED_EXTERNAL";
  const actor = task.executor && Object.hasOwn(EXECUTOR_NAMES, task.executor)
    ? EXECUTOR_NAMES[task.executor] : copy.record;
  const label = Object.hasOwn(EN_STATE, task.state)
    ? locale === "en" ? EN_STATE[task.state] : runStateStyle(task.state).label
    : copy.stateUnknown;
  const { blocker, original, next } = nextAndBlocker(task, locale, issue);
  const result = activitySummary(task, locale);
  const pr = task.draftPr;
  const functional = normalizeFunctionalValidation(task.functionalValidation, task.executor);
  // The publication commit is a historical receipt, not today's GitHub head.
  const revisionMismatch = Boolean(functional.verified && pr && functional.head !== pr.headSha.toLowerCase());
  const note = verificationSummary(task, locale, issue, functional, revisionMismatch);
  const nextStep = task.state === "READY_FOR_HUMAN" &&
    (revisionMismatch || (task.functionalValidation && !functional.verified))
    ? taskCopy(locale).reviewNotice : next;
  const prText = pr?.state === "merged" ? copy.merged : pr?.state === "closed" ? copy.closed
    : pr?.draft ? copy.draftPr : copy.pr;
  const proof = task.functionalValidation
    ? <FunctionalValidationView evidence={task.functionalValidation} executor={task.executor} locale={locale} />
    : null;
  const Icon = issue ? CircleAlert : task.state === "RUNNING" ? MoonStar : Clock3;
  return (
    <article className="work-thread" aria-label={copy.progress} data-testid="task-thread-summary">
      {title && <h1>{title}</h1>}
      <div className="work-line">
        <span className="work-agent"><Terminal size={17} aria-hidden="true" />{actor}</span>
        {events.length > 0 && <time title={formatAbsolute(events[0].timestamp)}>{eventRange(events[0],events[events.length-1],locale)}</time>}
      </div>
      <div className="work-log" data-testid={full ? undefined : "activity-stream"}>
        {events.length ? (
          <button type="button" aria-expanded={full} aria-controls="work-records" onClick={() => setFull(!full)}>
            <ChevronRight size={16} aria-hidden="true" />{full ? copy.close : copy.count(events.length)}
          </button>
        ) : <p>{copy.empty}</p>}
        <div id="work-records">
          {full && <ActivityStream events={events} showAllOnOpen />}
        </div>
      </div>
      {blocker ? <p className="work-report" title={original}>{blocker}</p> :
        pr && Number.isInteger(pr.number) && pr.number > 0
          ? <p className="work-report">{prText} <code>PR #{pr.number}</code>{locale === "en" ? "." : "。"}</p>
          : result && <p className="work-report">{result}</p>}
      <WorkFiles task={task} copy={copy} showAll={() => openPane("changes")}/>
      {note && <p className="work-report" data-testid="work-verification">{note}</p>}
      <div className="work-decision" data-issue={issue} data-testid="task-level-one-meta">
        <div>
          <h2><Icon size={17} aria-hidden="true"/>{label}</h2>
          <p title={task.nextAction}>{nextStep}</p>
        </div>
        {task.evidence.length > 0 && (
          <button type="button" onClick={() => openPane("evidence")}>{copy.evidence} <ArrowRight size={16} aria-hidden="true" /></button>
        )}
      </div>
      <div className="work-meta">
        {supporting}
      </div>
      {revisionMismatch && proof ? (
        <details>
          <summary>{locale === "en" ? "Inspect the recorded functional evidence" : "查看已有功能测试凭据"}</summary>
          {proof}
        </details>
      ) : proof}
    </article>
  );
}
