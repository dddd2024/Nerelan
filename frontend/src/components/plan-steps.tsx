import type { PlatformGoal } from "@/lib/platform-client";
import { quotaFitText, type QuotaFit } from "@/lib/goal-labels";
import { stepTitle } from "@/lib/goal-view";

type PlanTask = PlatformGoal["tasks"][number];

function checksText(task: PlanTask, deliveryCheck?: string): string {
  const checks = task.validation_checks ?? [];
  if (checks.length === 0 && deliveryCheck) return `这一步只检查改动格式。保存到本地时再运行：${deliveryCheck}。仍需亲自试用功能。`;
  if (checks.length === 0) return "没有选择功能检查。这一步只检查改动的格式，完成后还需要试用功能。";
  return `功能检查：${checks.map((check) => {
    const targets = check.targets?.length ? `，针对 ${check.targets.join("、")}` : "";
    return `${check.profile_id}（在 ${check.working_directory || "仓库根目录"}${targets}）`;
  }).join("；")}`;
}

/**
 * The plan as numbered steps in the Owner's language, built from the goal's
 * structured tasks. The stored Markdown stays the approved artifact; it is
 * shown folded underneath for anyone who wants the exact text.
 */
export function PlanSteps({ goal, deliveryCheck, offlineApp }: { goal: PlatformGoal & { quota_fit?: QuotaFit | null }; deliveryCheck?: string; offlineApp?: boolean }) {
  const order = new Map(goal.tasks.map((task, index) => [task.id, index + 1]));
  const quota = quotaFitText(goal.quota_fit);
  const simple = goal.uses_default_plan_text === true && goal.tasks.length === 1;
  return (
    <div data-testid="approval-plan" className="ra-measure mt-2 min-w-0 space-y-3 break-words">
      {goal.tasks.length === 0 ? (
        <p className="text-sm text-ra-text-secondary">当前目标还没有可显示的计划步骤。</p>
      ) : (
        <ol className="space-y-3">
          {goal.tasks.map((task, index) => {
            const after = task.dependencies.map((id) => (order.has(id) ? `第 ${order.get(id)} 步` : id));
            return (
              <li key={task.id} data-testid={`plan-step-${task.id}`} className="rounded-xl border border-ra-border bg-ra-light/30 p-4">
                <p className="text-sm font-medium text-ra-text">
                  <span className="mr-2 text-ra-text-tertiary">第 {index + 1} 步</span>{simple ? (offlineApp && !goal.local_source ? "创建离线小工具" : "完成修改并检查结果") : stepTitle(task.title, task.agent_role)}
                </p>
                {simple ? (
                  <p className="mt-2 text-sm leading-6 text-ra-text-secondary">
                    {offlineApp ? (goal.local_source
                      ? "保留上次的功能，按这次要求修改。保存后可以直接试用新版本。"
                      : "把需求做成一个可以独立打开的网页。无需联网，保存后可以直接试用。")
                      : "先了解现有项目，在独立副本里只做这次需要的改动，再检查实际改动并留下结果供你查看。"}
                  </p>
                ) : task.instruction ? (
                  <p className="mt-2 whitespace-pre-line text-sm leading-6 text-ra-text-secondary">{task.instruction}</p>
                ) : null}
                <ul className="mt-2 space-y-1 text-xs leading-5 text-ra-text-tertiary">
                  <li>{after.length ? `在${after.join("、")}之后进行` : "可以最先开始"}</li>
                  <li>{offlineApp && !task.validation_checks?.length
                    ? "保存前会在后台打开网页并试用。结果会列出通过、有问题和没测的项目。"
                    : checksText(task, deliveryCheck)}</li>
                </ul>
              </li>
            );
          })}
        </ol>
      )}
      {quota ? <p data-testid="approval-quota-fit" className="text-xs text-ra-text-secondary">{quota} 这只是预测，不会预留额度。</p> : null}
      {goal.plan_markdown ? (
        <details className="text-xs text-ra-text-tertiary">
          <summary className="cursor-pointer select-none hover:text-ra-text-secondary">查看原始计划文本</summary>
          <pre data-testid="approval-plan-markdown" className="mt-2 whitespace-pre-wrap rounded-lg border border-ra-border p-3 font-mono text-xs leading-5">
            {goal.plan_markdown}
          </pre>
        </details>
      ) : null}
    </div>
  );
}
