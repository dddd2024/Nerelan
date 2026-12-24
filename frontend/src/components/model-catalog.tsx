import { Link } from "react-router";
import { useResources } from "@/hooks/use-model-access";
import { classifyEvidence } from "@/lib/capability-presentation";
import { totalTokens, type ResourceBinding, type ResourceOverview } from "@/lib/resources";
import { cn } from "@/lib/cn";

const compact = new Intl.NumberFormat("zh-CN", { notation: "compact", maximumFractionDigits: 1 });

function meteringText(binding: ResourceBinding, available: boolean): string {
  if (!available) return "计量来源不可用 · Token 未知";
  const { tasks, tasksWithTokens, tokens } = binding;
  if (tasks === null || tasksWithTokens === null) return "已计量任务 未知 · Token 未知";
  const coverage = "已计量任务 " + tasksWithTokens + " / " + tasks;
  if (!tokens) return coverage + " · Token 未知";
  return coverage + " · Token " + compact.format(totalTokens(tokens)) + (tasksWithTokens < tasks ? "（部分）" : "");
}

function costText(cost: ResourceOverview["equivalentCost"]): string {
  if (!cost || cost.usd === null || cost.state === "UNKNOWN") return "未知";
  return `≈ $${cost.usd.toFixed(2)}${cost.state === "PARTIAL" ? "（部分）" : "（估算）"}`;
}

/**
 * Display-layer deduplication only: never mutates or deletes real bindings
 * stored on the host. Collapses duplicate (executorId, modelId) rows within a
 * single connection, preferring a usable binding and then the highest sample
 * count, while reporting how many bindings were folded into the row.
 */
function deduplicateBindings(
  bindings: ResourceBinding[],
): Array<{ binding: ResourceBinding; duplicateCount: number }> {
  const byKey = new Map<string, { binding: ResourceBinding; duplicateCount: number }>();
  for (const binding of bindings) {
    const key = `${binding.executorId}\u0000${binding.modelId}`;
    const existing = byKey.get(key);
    if (!existing) {
      byKey.set(key, { binding, duplicateCount: 1 });
      continue;
    }
    const existingSamples = classifyEvidence(existing.binding.observed).samples;
    const candidateSamples = classifyEvidence(binding.observed).samples;
    const preferCandidate =
      (!existing.binding.usable && binding.usable) ||
      (existing.binding.usable === binding.usable && candidateSamples > existingSamples);
    byKey.set(key, {
      binding: preferCandidate ? binding : existing.binding,
      duplicateCount: existing.duplicateCount + 1,
    });
  }
  return [...byKey.values()];
}

/**
 * The model and routing catalog (#1269, deliverables C and E).
 *
 * It is a read-only view of what the host can actually dispatch to: the
 * executor, the model id, whether the route is usable now, the host's own
 * outcome observation and the usage it recorded.
 *
 * Show sample counts, without treating raw outcomes as calibrated tiers.
 */
export function ModelCatalog() {
  const query = useResources();
  const overview = query.data;

  return (
    <section
      aria-labelledby="model-catalog-heading"
      data-testid="model-catalog"
      className="mt-4 rounded-2xl border border-ra-border/70 bg-ra-workspace p-4 sm:p-5"
    >
      <header className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <h2 id="model-catalog-heading" className="text-sm font-semibold text-ra-text">
            可用模型目录
          </h2>
          <p className="mt-1 max-w-2xl text-xs leading-5 text-ra-text-secondary">
            下面是主机当前可以派发的模型，以及它自己观测到的执行结果。
            这里仅列出原始执行结果，不能据此推断不同任务类型的能力分级，
            所以这里不显示任何能力评分。
          </p>
        </div>
        <Link
          to="/settings/advanced"
          className="shrink-0 text-xs text-ra-text-tertiary underline underline-offset-2 hover:text-ra-text focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
        >
          高级：编辑绑定
        </Link>
      </header>

      {query.isLoading && <p className="mt-3 text-sm text-ra-text-tertiary">正在加载…</p>}
      {query.isError && (
        <p role="alert" className="mt-3 text-sm text-ra-status-error" data-testid="model-catalog-error">
          无法读取模型目录：{query.error instanceof Error ? query.error.message : "操作失败"}
        </p>
      )}

      {overview && overview.resources.length === 0 && (
        <p className="mt-3 text-sm text-ra-text-tertiary" data-testid="model-catalog-empty">
          主机还没有报告任何连接，所以没有可派发的模型。
        </p>
      )}

      {overview &&
        overview.resources.map((resource) => (
          <div key={resource.connectionId} className="mt-4">
            <h3 className="text-xs font-semibold text-ra-text-secondary">
              {resource.name || resource.connectionId}
              <span className="ml-2 font-normal text-ra-text-tertiary">
                {resource.enabled ? "启用" : "停用"} ·{" "}
                {resource.observationStatus === "available"
                  ? "观测可用"
                  : "观测不可用"}
              </span>
            </h3>
            {resource.bindings.length === 0 ? (
              <p className="mt-1 text-xs text-ra-text-tertiary">
                这个连接还没有绑定任何模型。
              </p>
            ) : (
              <ul className="mt-1 flex flex-col gap-1">
                {deduplicateBindings(resource.bindings).map(({ binding, duplicateCount }) => {
                  const evidence = classifyEvidence(binding.observed);
                  return (
                    <li
                      key={binding.bindingId}
                      data-testid={`catalog-binding-${binding.bindingId}`}
                      data-evidence={evidence.kind}
                      className="rounded-lg border border-ra-border/60 px-3 py-2"
                    >
                      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                        <span className="text-sm font-medium text-ra-text">
                          {binding.modelId}
                        </span>
                        <span className="text-xs text-ra-text-tertiary">
                          {binding.executorId}
                        </span>
                        <span
                          className={cn(
                            "text-xs",
                            binding.usable ? "text-ra-accent" : "text-ra-text-tertiary",
                          )}
                        >
                          {binding.usable ? "可派发" : "暂不可派发"}
                        </span>
                        {duplicateCount > 1 && (
                          <span
                            data-testid={`catalog-duplicate-count-${binding.bindingId}`}
                            title="主机上存在多条相同执行器与模型的绑定；此处仅做展示去重，未修改真实绑定。"
                            className="text-xs text-ra-text-tertiary"
                          >
                            （已合并 {duplicateCount} 条重复绑定）
                          </span>
                        )}
                        <span
                          data-testid={`catalog-evidence-${binding.bindingId}`}
                          className="ml-auto text-xs text-ra-text-secondary"
                        >
                          {evidence.label} · 样本 {evidence.samples}
                        </span>
                      </div>
                      <p className="mt-1 text-xs leading-5 text-ra-text-tertiary">
                        {evidence.detail}
                      </p>
                      <p className="mt-0.5 text-xs text-ra-text-tertiary">
                        {meteringText(binding, resource.tasksWithTokens !== null)} · 成本{" "}
                        {costText(binding.equivalentCost)}
                      </p>
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
        ))}
    </section>
  );
}