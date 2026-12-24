import type { DesktopAssistantStatus } from "@/lib/platform-client";
import type { Executor } from "@/schemas/model-access";

export type UsableExecutorId = "codex" | "claude_code" | "opencode";

export interface UsableExecutor {
  id: UsableExecutorId;
  name: string;
}

const ORDERED_EXECUTORS: ReadonlyArray<UsableExecutor> = [
  { id: "codex", name: "Codex" },
  { id: "claude_code", name: "Claude Code" },
  { id: "opencode", name: "OpenCode" },
];

/**
 * Single canonical list of usable executors shared by Home and Settings.
 * - `codex` / `claude_code`: usable when `desktop_assistants[id] === "managed_login_ready"`,
 *   or when `desktop_assistants` does not report that key and `/api/executors` says operational.
 * - `opencode`: usable when `/api/executors` reports `operational === true`.
 */
export function listUsableExecutors(
  desktopAssistants: DesktopAssistantStatus | undefined,
  executors: Executor[] | undefined,
): UsableExecutor[] {
  const byId = new Map((executors ?? []).map((item) => [item.executorId, item]));
  return ORDERED_EXECUTORS.filter(({ id }) => {
    if (id === "opencode") {
      return byId.get("opencode")?.operational === true;
    }
    const observed = desktopAssistants?.[id];
    if (observed !== undefined) return observed === "managed_login_ready";
    return byId.get(id)?.operational === true;
  });
}
