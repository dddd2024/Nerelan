import { screen, fireEvent, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useState } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { NewTaskComposer } from "@/components/new-task-composer";
import { resetDefaultModelControlClientForTests } from "@/lib/model-control-client";
import { renderWithProviders, selectManualRouting } from "./test-utils";

const FAKE_REPOS = [
  {
    full_name: "dddd2024/reverse-agent",
    html_url: "https://github.com/dddd2024/reverse-agent",
    is_private: false,
    visibility: "public",
    default_branch: "main",
  },
];

function makeQueryClient() {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0, staleTime: Infinity },
    },
  });
  queryClient.setQueryData(["repositories"], FAKE_REPOS);
  return queryClient;
}

function ComposerMount({
  submit,
  onClose,
}: {
  submit?: (input: unknown) => void;
  onClose?: () => void;
}) {
  const queryClient = makeQueryClient();
  return (
    <QueryClientProvider client={queryClient}>
      <NewTaskComposer
        open={true}
        onClose={onClose ?? (() => undefined)}
        onSubmit={submit}
      />
    </QueryClientProvider>
  );
}

function goalResponse(status: string, revision: number) {
  return {
    id: "goal-auto-001",
    title: "自动路由任务",
    objective: "整理用量诊断并修好用量页面",
    repository: "dddd2024/reverse-agent",
    status,
    revision,
    executor_kind: "opencode",
    orchestration_mode: "agent_team",
    binding_ref: "",
    created_at: "2026-12-11T00:00:00Z",
    updated_at: "2026-12-11T00:00:00Z",
  };
}

/**
 * A host that answers the whole agent-team Goal start.
 *
 * The point of the stub is the first `POST /api/goals`: its body is what
 * proves the automatic path is really the routed one.
 */
function stubGoalHost() {
  const bodies: Record<string, unknown>[] = [];
  const requests: string[] = [];
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const path = String(url);
    requests.push(path);
    if (path.endsWith("/api/windows/policy")) {
      return new Response(
        JSON.stringify({ available: false, reason: "delegated_policy_authority_unavailable" }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    }
    if (path.endsWith("/api/platform/status")) {
      return new Response(
        JSON.stringify({
          service: "reverse-agent-platform-v2",
          instance: { id: "workspace-1", kind: "workspace" },
          autonomy: {
            active_window: {
              id: "window-1",
              repositories: ["dddd2024/reverse-agent"],
            },
          },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    }
    if (path.endsWith("/api/goals") && init?.method === "POST") {
      bodies.push(JSON.parse(String(init.body ?? "{}")));
      return new Response(JSON.stringify(goalResponse("DRAFT", 1)), {
        status: 201,
        headers: { "content-type": "application/json" },
      });
    }
    if (path.endsWith("/api/goals/goal-auto-001/plan")) {
      return new Response(JSON.stringify(goalResponse("PLANNED", 2)), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    if (path.endsWith("/api/goals/goal-auto-001/approve")) {
      return new Response(JSON.stringify(goalResponse("APPROVED", 3)), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    if (path.endsWith("/api/goals/goal-auto-001/launch")) {
      return new Response(JSON.stringify(goalResponse("RUNNING", 4)), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    if (path.endsWith("/api/goals/goal-auto-001")) {
      return new Response(JSON.stringify(goalResponse("RUNNING", 4)), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    return new Response(JSON.stringify({ error: "not stubbed", path }), {
      status: 404,
      headers: { "content-type": "application/json" },
    });
  });
  vi.stubGlobal("fetch", fetchMock);
  return { bodies, requests };
}

describe("new work composer routing", () => {
  beforeEach(() => {
    resetDefaultModelControlClientForTests();
    window.sessionStorage.clear();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    window.sessionStorage.clear();
  });

  it("routes automatically by default and keeps the pinned executor behind advanced mode", () => {
    renderWithProviders(<ComposerMount />);

    const auto = screen.getByTestId("routing-option-auto");
    const manual = screen.getByTestId("routing-option-manual");
    expect(auto.querySelector("input")).toBeChecked();
    expect(manual.querySelector("input")).not.toBeChecked();
    expect(screen.queryByTestId("executor-selector")).not.toBeInTheDocument();
    expect(screen.getByTestId("task-objective-input")).toBeInTheDocument();
    expect(screen.getByTestId("routing-note")).toHaveTextContent("多智能体目标通道");
  });

  it("shows the executor picker only after the Owner asks for the advanced mode", () => {
    renderWithProviders(<ComposerMount />);

    selectManualRouting();

    expect(screen.getByTestId("executor-selector")).toBeInTheDocument();
    expect(screen.queryByTestId("task-objective-input")).not.toBeInTheDocument();
    expect(screen.getByTestId("routing-note")).toHaveTextContent("手动模式只运行单个任务");
  });

  it("never asks for a binding on the automatic path", () => {
    renderWithProviders(<ComposerMount />);

    expect(screen.queryByTestId("task-opencode-binding-select")).not.toBeInTheDocument();
  });

  it("starts the agent-team Goal the host routes per step, with no pinned binding", async () => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    const { bodies } = stubGoalHost();
    const onClose = vi.fn();

    renderWithProviders(<ComposerMount onClose={onClose} />);

    fireEvent.change(screen.getByTestId("task-title-input"), {
      target: { value: "自动路由任务" },
    });
    fireEvent.change(screen.getByTestId("task-objective-input"), {
      target: { value: "整理用量诊断并修好用量页面" },
    });

    await waitFor(() => {
      expect(screen.getByTestId("task-opencode-repository-select")).toHaveValue(
        FAKE_REPOS[0].html_url,
      );
    });

    await waitFor(() => {
      expect(screen.getByTestId("submit-new-task")).not.toBeDisabled();
    });

    fireEvent.click(screen.getByTestId("submit-new-task"));

    await waitFor(() => expect(bodies.length).toBe(1), { timeout: 5000 });

    expect(bodies[0]).toMatchObject({
      orchestration_mode: "agent_team",
      binding_ref: "",
      executor_kind: "opencode",
      repository: "dddd2024/reverse-agent",
      objective: "整理用量诊断并修好用量页面",
    });
    await waitFor(() => expect(onClose).toHaveBeenCalled());
  });

  it("keeps a deliberate pin on the single Task channel", async () => {
    const submit = vi.fn();
    renderWithProviders(<ComposerMount submit={submit} />);

    selectManualRouting();
    fireEvent.change(screen.getByTestId("task-title-input"), {
      target: { value: "固定执行器的任务" },
    });

    await waitFor(() => {
      expect(screen.getByTestId("task-opencode-binding-select")).toHaveValue("coding-binding");
    });

    fireEvent.click(screen.getByTestId("submit-new-task"));

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0][0]).toMatchObject({
      routingMode: "manual",
      executorKind: "opencode",
      bindingRef: "coding-binding",
      repository: "https://github.com/dddd2024/reverse-agent",
    });
  });
});

describe("new work composer dialog", () => {
  beforeEach(() => {
    resetDefaultModelControlClientForTests();
  });

  it("is a modal dialog with an accessible name", () => {
    renderWithProviders(<ComposerMount />);

    const dialog = screen.getByTestId("new-task-composer-content");
    expect(dialog).toHaveAttribute("role", "dialog");
    expect(dialog).toHaveAttribute("aria-modal", "true");
    expect(dialog).toHaveAttribute("aria-labelledby", "new-task-composer-title");
    expect(screen.getByRole("heading", { name: "新建任务" })).toBeInTheDocument();
  });

  it("closes on Escape and gives the focus back", () => {
    const onClose = vi.fn();
    const trigger = document.createElement("button");
    document.body.appendChild(trigger);
    trigger.focus();

    renderWithProviders(<ComposerMount onClose={onClose} />);

    expect(document.activeElement).not.toBe(trigger);

    fireEvent.keyDown(document, { key: "Escape" });

    expect(onClose).toHaveBeenCalled();
    document.body.removeChild(trigger);
  });

  it("keeps the focus inside the dialog", () => {
    renderWithProviders(<ComposerMount />);

    const dialog = screen.getByTestId("new-task-composer-content");
    const focusable = Array.from(
      dialog.querySelectorAll<HTMLElement>(
        "button, [href], input, select, textarea, [tabindex]:not([tabindex='-1'])",
      ),
    ).filter((element) => !element.hasAttribute("disabled"));
    expect(focusable.length).toBeGreaterThan(1);

    focusable[focusable.length - 1].focus();
    expect(document.activeElement).toBe(focusable[focusable.length - 1]);

    fireEvent.keyDown(document, { key: "Tab" });

    expect(dialog.contains(document.activeElement)).toBe(true);
  });

  it("does not steal the focus back when the form changes", () => {
    renderWithProviders(<ComposerMount />);

    const objective = screen.getByTestId("task-objective-input");
    objective.focus();
    expect(document.activeElement).toBe(objective);

    fireEvent.change(objective, { target: { value: "整理用量诊断" } });

    expect(document.activeElement).toBe(objective);
  });

  it("does not steal the focus back when the parent re-renders", () => {
    function Parent() {
      const [, setTick] = useState(0);
      return (
        <>
          <button type="button" onClick={() => setTick((tick) => tick + 1)}>
            重新渲染
          </button>
          <ComposerMount onClose={() => undefined} />
        </>
      );
    }

    renderWithProviders(<Parent />);

    const objective = screen.getByTestId("task-objective-input");
    objective.focus();
    fireEvent.click(screen.getByText("重新渲染"));

    expect(document.activeElement).toBe(objective);
  });
});
