import { Check, ChevronRight, CircleAlert, LoaderCircle } from "lucide-react";
import { Link } from "react-router";
import { publicationText, statusFor } from "@/components/goal-progress";
import { cn } from "@/lib/cn";
import { functionalStatusLabel, normalizeFunctionalValidation } from "@/lib/functional-validation";
import { stepTitle } from "@/lib/goal-view";
import type { PlatformTimelineStep } from "@/lib/platform-client";
import { runtimeMessage } from "@/lib/runtime-labels";

interface GoalStepProps {
  steps: PlatformTimelineStep[];
  roles: Map<string, string>;
}

export function GoalStepStrip({ steps, roles }: GoalStepProps) {
  if (steps.length === 0) return null;
  return (
    <ol aria-label="步骤" data-testid="goal-step-strip" className="mb-6 flex flex-wrap gap-x-4 gap-y-1 text-xs text-ra-text-secondary lg:hidden">
      {steps.map((step) => {
        const state = stepState(step);
        const tone = state === "running" ? "text-ra-accent" : state === "blocked" || state === "interrupted" ? "text-ra-status-error"
          : state === "queued" || state === "waiting" ? "text-ra-text-tertiary" : "text-ra-status-running";
        const label = state === "running" ? "进行中" : state === "blocked" || state === "interrupted" ? "停下" : state === "waiting" ? runtimeMessage("QUOTA_WAIT").label : state === "queued" ? "未开始" : "完成";
        return (
          <li key={step.plan_task_id} className="inline-flex items-center gap-1">
            <span className="font-medium text-ra-text">{stepTitle(step.title, roles.get(step.plan_task_id) ?? step.plan_task_id)}</span>
            <span className={tone}>{label}</span>
          </li>
        );
      })}
    </ol>
  );
}

function stepState(step: PlatformTimelineStep) {
  const current = step.attempts[step.attempts.length - 1];
  const status = current?.status ?? step.status;
  return status === "QUOTA_WAIT" ? "waiting" : statusFor(status);
}

function GoalDeliveryContent({ steps, roles }: GoalStepProps) {
  // Each step’s newest attempt that changed files; link to that exact task record.
  const files = new Map<string, { additions: number; deletions: number; taskId: string }>();
  for (const step of steps) {
    const latest = [...step.attempts].reverse().find((attempt) => (attempt.changed_files ?? []).length > 0);
    for (const file of latest?.changed_files ?? []) {
      files.set(file.path, { additions: file.additions ?? 0, deletions: file.deletions ?? 0, taskId: latest!.task_id });
    }
  }
  return (
    <section aria-label="目标概况" data-testid="goal-panel" className="max-h-[40vh] overflow-y-auto border-t border-ra-border/60 px-1 py-4 text-sm custom-scrollbar">
      <h2 className="mb-2 text-xs font-medium text-ra-text-tertiary">步骤</h2>
      <ol className="space-y-3">
        {steps.map((step) => {
          const state = stepState(step);
          const current = step.attempts[step.attempts.length - 1];
          const proof = normalizeFunctionalValidation(step.functional_validation, current?.executor_kind);
          const Icon = state === "running" ? LoaderCircle : state === "review-ready" || state === "fixture-review-ready" ? Check : state === "blocked" || state === "interrupted" ? CircleAlert : null;
          return (
            <li key={step.plan_task_id} data-testid={`goal-panel-step-${step.plan_task_id}`}>
              <div className="flex items-center gap-2">
                <span className={cn("inline-flex h-4 w-4 items-center justify-center",
                  state === "running" ? "text-ra-accent" : state === "blocked" || state === "interrupted" ? "text-ra-status-error" : state === "queued" || state === "waiting" ? "text-ra-text-tertiary" : "text-ra-status-running")}>
                  {Icon ? <Icon className={cn("h-3.5 w-3.5", state === "running" && "animate-spin")} aria-hidden="true" /> : <span className="h-2 w-2 rounded-full border border-current" />}
                </span>
                <span className="min-w-0 flex-1 break-words font-medium text-ra-text">{stepTitle(step.title, roles.get(step.plan_task_id) ?? step.plan_task_id)}</span>
                {step.attempts.length > 1 && <span className="text-xs text-ra-text-tertiary">{step.attempts.length} 次</span>}
              </div>
              {(() => {
                // Only what carries information: a check result, a publication or a reason it won't publish.
                const facts = [
                  state === "waiting" ? runtimeMessage("QUOTA_WAIT").label : "",
                  // A finished step without proof must say so; an unfinished one has nothing to report yet.
                  proof.status === "VERIFIED" || proof.status === "FAILED" || proof.status === "FIXTURE_VERIFIED"
                    || state === "review-ready" || state === "fixture-review-ready" ? functionalStatusLabel(proof.status) : "",
                  step.publication || step.publication_blocked ? publicationText(step.publication, step.publication_blocked) : "",
                ].filter(Boolean);
                return facts.length ? <p className="ml-6 mt-0.5 text-xs text-ra-text-tertiary">{facts.join(" · ")}</p> : null;
              })()}
              {step.publication?.pr_url && (
                <a href={step.publication.pr_url} target="_blank" rel="noreferrer" className="ml-6 text-xs text-ra-accent hover:underline">
                  打开 PR #{step.publication.pr_number}
                </a>
              )}
              {current && (
                <Link to={`/runs?task=${encodeURIComponent(current.task_id)}`} className="ml-6 block text-xs text-ra-text-tertiary hover:text-ra-text hover:underline">
                  查看这一步的运行
                </Link>
              )}
            </li>
          );
        })}
      </ol>
      {files.size > 0 && (
        <>
          <h2 className="mb-2 mt-6 text-xs font-medium text-ra-text-tertiary">改动（{files.size} 个文件）</h2>
          <ul className="space-y-1" data-testid="goal-panel-files">
            {[...files.entries()].map(([path, file]) => (
              <li key={path}>
                <Link to={`/tasks/${encodeURIComponent(file.taskId)}`} title={`${path}（查看改动）`}
                  className="flex items-center gap-2 rounded font-mono text-xs hover:bg-ra-light/60 focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent">
                  <span className="min-w-0 flex-1 truncate text-ra-text-secondary">{path.split("/").pop()}</span>
                  <span className="text-ra-status-running">+{file.additions}</span>
                  <span className="text-ra-status-error">−{file.deletions}</span>
                </Link>
              </li>
            ))}
          </ul>
        </>
      )}
    </section>
  );
}

/** The thread stays full width; opening the details never adds a third pane. */
export function GoalDeliverySummary({ goalId, steps, roles }: GoalStepProps & { goalId: string }) {
  return (
    <div className="hidden shrink-0 border-b border-ra-border/60 lg:block lg:bg-ra-light" data-testid="goal-delivery-summary">
      <div className="relative mx-auto min-h-10 w-full max-w-[832px] px-7">
        {steps.length > 0 && <details key={goalId} data-testid="goal-delivery-details" className="group">
          <summary className="inline-flex h-10 w-fit cursor-pointer list-none items-center gap-1.5 rounded text-sm font-medium text-ra-text hover:text-ra-accent focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent [&::-webkit-details-marker]:hidden">
            <ChevronRight className="h-3.5 w-3.5 text-ra-text-tertiary group-open:rotate-90" aria-hidden="true" />
            步骤与交付
          </summary>
          <GoalDeliveryContent steps={steps} roles={roles} />
        </details>}
        <Link to={`/runs?goal=${encodeURIComponent(goalId)}`}
          className="absolute right-7 top-0 inline-flex h-10 items-center rounded text-xs text-ra-text-secondary underline-offset-2 hover:text-ra-text hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent">
          查看运行记录
        </Link>
      </div>
    </div>
  );
}
