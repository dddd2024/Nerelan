import { screen, fireEvent, waitFor, renderHook, act } from "@testing-library/react";
import { beforeEach, afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { NewTaskComposer } from "@/components/new-task-composer";
import { resetDefaultModelControlClientForTests } from "@/lib/model-control-client";
import { renderWithProviders } from "./test-utils";
import { useCreateTask, useTasks } from "@/hooks/use-tasks";
import { useTask } from "@/hooks/use-task";
import { TasksPage } from "@/routes/tasks";

const FAKE_REPOS = [
  {
    full_name: "dddd2024/reverse-agent",
    html_url: "https://github.com/dddd2024/reverse-agent",
    is_private: false,
    visibility: "public",
    default_branch: "main",
  },
];

function makeQueryClient(repos = FAKE_REPOS) {
  const qc = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0, staleTime: Infinity },
    },
  });
  qc.setQueryData(["repositories"], repos);
  return qc;
}

function ComposerMount({
  submit,
  queryClient,
}: {
  submit: (input: unknown) => void;
  queryClient?: QueryClient;
}) {
  const qc = queryClient ?? makeQueryClient();
  return (
    <QueryClientProvider client={qc}>
      <NewTaskComposer open={true} onClose={() => undefined} onSubmit={submit} />
    </QueryClientProvider>
  );
}

describe("real-executor task plane with Connection/Binding architecture", () => {
  beforeEach(() => {
    resetDefaultModelControlClientForTests();
  });
  afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

  it.each(["QUOTA_WAIT", "WAITING_FOR_OWNER"])("keeps quota pauses through list and detail hooks (%s)", async (state) => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    const nextAction = "Check available quota before continuing";
    const task = { id: "paused", title: "Work in progress", status: "QUOTA_WAIT",
      frontend_task: { id: "paused", state,
        blocker: state === "QUOTA_WAIT" ? "quota_paused" : '{"checkpoint_id":"sample"}',
        nextAction: state === "QUOTA_WAIT" ? nextAction : "Investigate failure classification" } };
    vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL) =>
      Response.json(String(url).endsWith("/api/tasks") ? { tasks: [task] } : task)));
    const client = makeQueryClient();
    const { result } = renderHook(() => ({ list: useTasks().data, detail: useTask("paused").data }), {
      wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
    });
    await waitFor(() => expect(result.current.detail).toBeDefined());
    await waitFor(() => expect(result.current.list).toHaveLength(1));
    for (const row of [result.current.list?.[0], result.current.detail]) {
      expect(row).toMatchObject({ state: "QUOTA_WAIT", blocker: "quota_paused", nextAction });
    }
  });

  it("keeps interrupted and cancelled rows out of the automatic dispatch queue", async () => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    const tasks = ["QUEUED", "INTERRUPTED", "CANCELLED", "FAILED"].map((status, i) => ({
      id: status, title: "Task " + i, status, updated_at: "2026-08-01T00:00:00Z",
      frontend_task: {
        id: status, state: i < 2 ? "WAITING_FOR_OWNER" : "FAILED_TERMINAL", blocker: "",
        nextAction: status === "FAILED" ? "" : "Waiting for executor dispatch",
      },
    }));
    tasks.push({ ...tasks[0], id: "held", frontend_task: {
      ...tasks[0].frontend_task, id: "held", nextAction: "Check quota before dispatch", blocker: "dispatch_quota_wait",
    } });
    const methods: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
      methods.push(init?.method ?? "GET");
      return Response.json(String(url).endsWith("/api/tasks") ? { tasks } : {});
    }));
    renderWithProviders(<TasksPage />);
    const queue = await screen.findByTestId("section-queued");
    const queued = screen.getByTestId("task-card-QUEUED");
    expect(queue).toContainElement(queued);
    expect(queued).toHaveTextContent("排队中");
    expect(queued).toHaveTextContent("排队中，正在等待安排任务");
    expect(queued).not.toHaveTextContent("等待 Owner");
    const held = screen.getByTestId("task-card-held");
    expect(queue).toContainElement(held);
    expect(held).toHaveTextContent("上次额度检查未通过");
    expect(held).not.toHaveTextContent(/已因额度暂停|等待 Owner/);
    const interrupted = screen.getByTestId("task-card-INTERRUPTED");
    expect(queue).not.toContainElement(interrupted);
    expect(interrupted).toHaveTextContent("已中断");
    expect(interrupted).toHaveTextContent("确认能否恢复");
    expect(interrupted).not.toHaveTextContent(/排队中|等待 Owner/);
    expect(screen.getByTestId("task-card-CANCELLED")).toHaveTextContent("已取消");
    expect(screen.getByTestId("task-card-CANCELLED")).not.toHaveTextContent(/排队中|等待安排任务/);
    expect(queue).not.toContainElement(screen.getByTestId("task-card-CANCELLED"));
    expect(screen.getByTestId("task-card-FAILED")).toHaveTextContent("终态失败");
    expect(methods.every(method => method === "GET")).toBe(true);
  });

  it("keeps stopped or superseded work in history without polling an obsolete queue", async () => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    vi.useFakeTimers();
    const tasks = ["dispatch_goal_blocked", "dispatch_window_inactive", "dispatch_goal_ended"].map((blocker, i) => ({
      id: "old" + i, status: i === 2 ? "INTERRUPTED" : "QUEUED", title: "Previous task",
      frontend_task: { state: "WAITING_FOR_OWNER", blocker, nextAction: "Review linked goal" },
    }));
    const reads: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL) => {
      const path = new URL(String(url)).pathname;
      if (path.startsWith("/api/tasks")) reads.push(path);
      return Response.json(path === "/api/tasks" ? { tasks } : tasks.find(t => path.endsWith(t.id)) ?? {});
    }));
    const client = makeQueryClient();
    const view = renderWithProviders(<TasksPage />);
    const hook = renderHook(() => [useTask("old0"), useTask("old2")], {
      wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
    });
    try {
      await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
      expect(screen.queryByTestId("section-queued")).not.toBeInTheDocument();
      const recent = screen.getByTestId("section-recent");
      expect(recent).toHaveTextContent("目标受阻");
      expect(recent).toHaveTextContent("执行窗口不可用");
      expect(recent).toHaveTextContent("原计划已结束");
      expect(recent).not.toHaveTextContent(/排队中|确认能否恢复|等待 Owner/);
      expect(hook.result.current[0].data?.backendStatus).toBe("QUEUED");
      expect(hook.result.current[1].data?.backendStatus).toBe("INTERRUPTED");
      expect(reads.sort()).toEqual(["/api/tasks", "/api/tasks/old0", "/api/tasks/old2"]);
      await act(async () => { await vi.advanceTimersByTimeAsync(31_000); });
      expect(reads).toHaveLength(3);
    } finally {
      view.unmount();
      hook.unmount();
      client.clear();
      vi.useRealTimers();
    }
  });

  it.each([
    ["QUOTA_WAIT", "READY_FOR_REVIEW", "READY_FOR_HUMAN"],
    ["QUEUED", "CANCELLED", "CANCELLED"],
  ] as const)("rechecks visible %s every 15s and stops on %s", async (status, final, resultState) => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    vi.useFakeTimers();
    const fetch = vi.fn()
      .mockResolvedValueOnce(Response.json({ id: "paused", status, state: "WAITING_FOR_OWNER" }))
      .mockResolvedValueOnce(Response.json({ id: "paused", status: final, state: "READY_FOR_HUMAN" }));
    vi.stubGlobal("fetch", fetch);
    const client = makeQueryClient();
    const { result, unmount } = renderHook(() => useTask("paused"), {
      wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
    });
    try {
      await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
      expect(result.current.data?.state).toBe(status);
      expect(fetch).toHaveBeenCalledTimes(1);
      await act(async () => { await vi.advanceTimersByTimeAsync(13_999); });
      expect(fetch).toHaveBeenCalledTimes(1);
      await act(async () => { await vi.advanceTimersByTimeAsync(100); });
      expect(result.current.data?.state).toBe(resultState);
      await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
      expect(fetch).toHaveBeenCalledTimes(2);
    } finally {
      unmount();
      client.clear();
      vi.useRealTimers();
    }
  });

  it("keeps native Codex and its binding through the actual Task Hook HTTP serializer", async () => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    const bodies: Record<string, unknown>[] = [];
    const requests: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
      const path = new URL(String(url)).pathname;
      requests.push(path);
      if (path === "/api/tasks" && init?.method === "POST") bodies.push(JSON.parse(String(init.body)));
      return new Response(JSON.stringify({ id: "native-http-task", title: "Native HTTP task", executor_kind: "codex",
        repository: FAKE_REPOS[0].full_name, status: "READY_FOR_REVIEW", state: "READY_FOR_HUMAN", events: [], evidence: [], changed_files: [] }),
        { status: 200, headers: { "Content-Type": "application/json" } });
    }));
    const queryClient = makeQueryClient();
    const hook = renderHook(() => useCreateTask(), { wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider> });
    await act(async () => {
      await hook.result.current.mutateAsync({ title: "Native HTTP task", executorKind: "codex", bindingRef: "native-binding",
        repository: FAKE_REPOS[0].full_name, idempotencyKey: "native-http-serializer" });
    });
    expect(bodies).toHaveLength(1);
    expect(bodies[0]).toMatchObject({ executor_kind: "codex", binding_ref: "native-binding", model_profile_ref: "", repository: FAKE_REPOS[0].full_name });
    expect(requests).toContain("/api/tasks/native-http-task/execute");
    expect(requests).toContain("/api/tasks/native-http-task");
  });

  it("Test A: OpenCode submission requires an enabled OpenCode Binding and includes bindingRef and repository", async () => {
    const mockSubmit = vi.fn();
    renderWithProviders(<ComposerMount submit={mockSubmit} />);

    expect(screen.getByTestId("executor-option-opencode")).toBeInTheDocument();
    const notes = screen.getAllByTestId("opencode-model-note");
    expect(notes.length).toBe(1);

    fireEvent.change(screen.getByTestId("task-title-input"), {
      target: { value: "real opencode task" },
    });

    await waitFor(() => {
      expect((screen.getByTestId("task-opencode-binding-select") as HTMLSelectElement).value).toBe("coding-binding");
    }, { timeout: 3000 });
    await waitFor(() => {
      expect((screen.getByTestId("task-opencode-repository-select") as HTMLSelectElement).value).toBe(
        "https://github.com/dddd2024/reverse-agent",
      );
    }, { timeout: 3000 });

    fireEvent.click(screen.getByTestId("submit-new-task"));

    await waitFor(() => expect(mockSubmit).toHaveBeenCalledTimes(1), {
      timeout: 1000,
    });

    const input = mockSubmit.mock.calls[0][0] as {
      executorKind?: string;
      bindingRef?: string;
      title?: string;
      repository?: string;
    };
    expect(input.title).toBe("real opencode task");
    expect(input.executorKind).toBe("opencode");
    expect(input.bindingRef).toBe("coding-binding");
    expect(input.repository).toBe("https://github.com/dddd2024/reverse-agent");
  });

  it("Test A-API: useCreateTask builds opencode payload with binding_ref and repository, not model_profile_ref", async () => {
    const mockFetch: ReturnType<typeof vi.fn> = vi.fn();
    vi.stubGlobal("fetch", mockFetch);
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");

    let capturedPayload: Record<string, unknown> | undefined;
    mockFetch.mockImplementationOnce(async (_url, opts) => {
      capturedPayload = JSON.parse(String((opts as { body?: string }).body ?? "{}"));
      return {
        ok: true,
        status: 201,
        text: async () =>
          JSON.stringify({
            id: "task-opencode-api-001",
            title: "opencode task",
            repository: "https://github.com/dddd2024/reverse-agent",
            status: "QUEUED",
            executor_kind: "opencode",
            execution_id: "exec-opencode-api-001",
            binding_ref: "coding-binding",
            frontend_task: {
              id: "task-opencode-api-001",
              title: "opencode task",
              state: "WAITING_FOR_OWNER",
              executor: "opencode",
            },
          }),
      };
    });
    mockFetch
      .mockImplementationOnce(async () => ({
        ok: true,
        status: 200,
        text: async () =>
          JSON.stringify({
            id: "task-opencode-api-001",
            title: "opencode task",
            repository: "https://github.com/dddd2024/reverse-agent",
            status: "READY_FOR_REVIEW",
            executor_kind: "opencode",
            execution_id: "exec-opencode-api-001",
            binding_ref: "coding-binding",
            frontend_task: {
              state: "READY_FOR_HUMAN",
              executor: "opencode",
              updatedAt: "2026-08-08T00:00:01Z",
            },
          }),
      }))
      .mockImplementationOnce(async () => ({
        ok: true,
        status: 200,
        text: async () =>
          JSON.stringify({
            id: "task-opencode-api-001",
            title: "opencode task",
            repository: "https://github.com/dddd2024/reverse-agent",
            status: "READY_FOR_REVIEW",
            executor_kind: "opencode",
            execution_id: "exec-opencode-api-001",
            binding_ref: "coding-binding",
            frontend_task: {
              state: "READY_FOR_HUMAN",
              executor: "opencode",
              updatedAt: "2026-08-08T00:00:02Z",
              activity: [
                { id: "e-1", type: "DISCOVERED", title: "Task queued", expanded: false },
                { id: "e-2", type: "EXECUTOR_FINISHED", title: "Executor finished", expanded: false },
              ],
            },
          }),
      }));

    const { useCreateTask } = await import("@/hooks/use-tasks");

    const queryClient = makeQueryClient();

    let resultTask: unknown;
    function RenderMutation() {
      const mutation = useCreateTask();
      return (
        <button
          data-testid="trigger"
          onClick={() => {
            void mutation.mutateAsync({
              title: "opencode task",
              executorKind: "opencode",
              bindingRef: "coding-binding",
              repository: "https://github.com/dddd2024/reverse-agent",
              idempotencyKey: "opencode-key-api-001",
            }).then((r) => {
              resultTask = r;
            });
          }}
        >
          trigger
        </button>
      );
    }

    renderWithProviders(
      <QueryClientProvider client={queryClient}>
        <RenderMutation />
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByTestId("trigger"));
    await waitFor(() => expect(resultTask).toBeDefined(), { timeout: 5000 });

    expect(capturedPayload?.executor_kind).toBe("opencode");
    expect(capturedPayload?.binding_ref).toBe("coding-binding");
    expect(capturedPayload?.repository).toBe("https://github.com/dddd2024/reverse-agent");
  });

  it("Test B: OpenCode submit is disabled when no enabled Binding or repository is available", async () => {
    const queryClient = makeQueryClient([]);
    queryClient.setQueryData(["bindings"], []);

    const mockSubmit = vi.fn();
    renderWithProviders(
      <ComposerMount queryClient={queryClient} submit={mockSubmit} />,
    );

    fireEvent.change(screen.getByTestId("task-title-input"), {
      target: { value: "no binding available" },
    });

    const submitButton = screen.getByTestId("submit-new-task") as HTMLButtonElement;
    expect(submitButton).toBeDisabled();

    fireEvent.click(screen.getByTestId("submit-new-task"));
    expect(mockSubmit).not.toHaveBeenCalled();
  });

  it("Test C: explicit fixture selection sends deterministic_fixture without ModelProfile, Binding, or Repository", async () => {
    const mockSubmit = vi.fn();
    renderWithProviders(<ComposerMount submit={mockSubmit} />);

    expect(
      screen.getByTestId("executor-option-deterministic_fixture"),
    ).toBeInTheDocument();

    fireEvent.change(screen.getByTestId("task-title-input"), {
      target: { value: "fixture mode task" },
    });
    fireEvent.click(screen.getByTestId("executor-option-deterministic_fixture"));

    expect(screen.queryByLabelText("模型配置")).not.toBeInTheDocument();

    await waitFor(() => {
      expect(screen.getByTestId("submit-new-task")).not.toBeDisabled();
    }, { timeout: 3000 });

    fireEvent.click(screen.getByTestId("submit-new-task"));

    await waitFor(() => expect(mockSubmit).toHaveBeenCalledTimes(1), {
      timeout: 1000,
    });

    const submitted = mockSubmit.mock.calls[0][0] as {
      executorKind?: string;
      modelProfileId?: string;
      bindingRef?: string;
      repository?: string;
      title?: string;
    };
    expect(submitted.executorKind).toBe("deterministic_fixture");
    expect(submitted.modelProfileId).toBeUndefined();
    expect(submitted.bindingRef).toBeUndefined();
    expect(submitted.repository).toBeUndefined();
    expect(submitted.title).toBe("fixture mode task");
  });
});
