import { describe, expect, it } from "vitest";
import {
  AUTO_ROUTING_EXECUTOR,
  AUTO_ROUTING_ORCHESTRATION_MODE,
  MIN_AUTO_ROUTE_OBJECTIVE_LENGTH,
  autoRoutedGoalInput,
  autoRouteIsReady,
  autoRouteObjective,
  isAutoRouted,
  manualRouteNeedsBinding,
  manualRouteRepository,
  type AutoRoutedSubmission,
  type ManualRoutedSubmission,
} from "@/lib/task-routing";

const POLICY = {
  version: 1,
  rules: [],
} as unknown as AutoRoutedSubmission["policy"];

function autoSubmission(overrides: Partial<AutoRoutedSubmission> = {}): AutoRoutedSubmission {
  return {
    routingMode: "auto",
    title: "整理用量诊断",
    objective: "整理用量诊断并修好用量页面",
    repository: "dddd2024/reverse-agent",
    permissionProfile: "ASK_FOR_APPROVAL",
    policy: POLICY,
    idempotencyKey: "op-12345678",
    ...overrides,
  };
}

function manualSubmission(overrides: Partial<ManualRoutedSubmission> = {}): ManualRoutedSubmission {
  return {
    routingMode: "manual",
    title: "固定执行器的任务",
    executorKind: "opencode",
    bindingRef: "coding-binding",
    repository: "https://github.com/dddd2024/reverse-agent",
    permissionProfile: "ASK_FOR_APPROVAL",
    policy: POLICY,
    idempotencyKey: "op-87654321",
    ...overrides,
  };
}

describe("automatic routing names the path the host really routes", () => {
  it("starts the agent-team Goal with an empty binding so every step is routed", () => {
    const input = autoRoutedGoalInput(autoSubmission());

    expect(input.bindingRef).toBe("");
    expect(input.teamMode).toBe(true);
    expect(input.executorKind).toBe(AUTO_ROUTING_EXECUTOR);
    expect(AUTO_ROUTING_ORCHESTRATION_MODE).toBe("agent_team");
  });

  it("uses the submit idempotency key as the goal operation id", () => {
    const input = autoRoutedGoalInput(autoSubmission({ idempotencyKey: "operation-abc-123" }));

    expect(input.operationId).toBe("operation-abc-123");
  });

  it("keeps the objective and repository the Owner wrote", () => {
    const input = autoRoutedGoalInput(
      autoSubmission({ objective: "只做诊断页面", repository: "dddd2024/Nerelan" }),
    );

    expect(input.objective).toBe("只做诊断页面");
    expect(input.repository).toBe("dddd2024/Nerelan");
  });

  it("never claims an automatic submission is a manual pin", () => {
    expect(isAutoRouted(autoSubmission())).toBe(true);
    expect(isAutoRouted(manualSubmission())).toBe(false);
  });
});

describe("the objective the planner reads", () => {
  it("prefers the written goal over the title", () => {
    expect(autoRouteObjective("标题", "真正的目标")).toBe("真正的目标");
  });

  it("falls back to the title when no goal was written", () => {
    expect(autoRouteObjective("标题", "   ")).toBe("标题");
  });

  it("needs a long enough objective and a repository with an owner", () => {
    expect(autoRouteIsReady("短", "", "")).toBe(false);
    expect(autoRouteIsReady("短", "", "dddd2024/Nerelan")).toBe(false);
    expect(autoRouteIsReady("整理用量诊断页面", "", "dddd2024/Nerelan")).toBe(true);
    expect(MIN_AUTO_ROUTE_OBJECTIVE_LENGTH).toBe(8);
  });

  it("rejects a repository that is not owner/name", () => {
    expect(autoRouteIsReady("整理用量诊断页面", "", "nerelan")).toBe(false);
  });
});

describe("a deliberate manual pin", () => {
  it("needs a binding for every model-backed executor", () => {
    expect(manualRouteNeedsBinding("opencode")).toBe(true);
    expect(manualRouteNeedsBinding("codex")).toBe(true);
    expect(manualRouteNeedsBinding("claude_code")).toBe(true);
    expect(manualRouteNeedsBinding("deterministic_fixture")).toBe(false);
  });

  it("sends owner/name to the native CLI executors and a URL to OpenCode", () => {
    const url = "https://github.com/dddd2024/reverse-agent";

    expect(manualRouteRepository("codex", url, "dddd2024/reverse-agent")).toBe(
      "dddd2024/reverse-agent",
    );
    expect(manualRouteRepository("claude_code", url, "dddd2024/reverse-agent")).toBe(
      "dddd2024/reverse-agent",
    );
    expect(manualRouteRepository("opencode", url, "dddd2024/reverse-agent")).toBe(url);
    expect(manualRouteRepository("deterministic_fixture", url, "dddd2024/reverse-agent")).toBeUndefined();
  });
});
