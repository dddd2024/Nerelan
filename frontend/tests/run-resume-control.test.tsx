import { afterEach, describe, expect, it, vi } from "vitest";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClientProvider } from "@tanstack/react-query";
import { makeQueryClient, renderWithProviders } from "./test-utils";
import { RunsPage } from "@/routes/runs";

function resumeRunFixture(taskId: string) {
  return {
    task_id: taskId,
    title: `可恢复运行 ${taskId}`,
    repository: "dddd2024/reverse-agent",
    status: "INTERRUPTED",
    state: "WAITING_FOR_OWNER",
    executor_kind: "opencode",
    orchestration_mode: "single",
    created_at: "2026-09-02T03:00:00.000Z",
    updated_at: "2026-09-02T03:01:00.000Z",
    failure_classification: "",
    goal_id: "goal-resume",
    goal_title: "Resume goal",
    window_id: "window-resume",
    stage: "RECOVERY",
    liveness: "STALE",
    current_activity: null,
    current_agent: null,
    agents: [],
    events: [],
    activity: [],
    activity_total: 0,
    changed_files: [],
    change_summary: null,
    validation: null,
    usage: {
      status: "OBSERVED",
      input_units: 0,
      output_units: 0,
      reasoning_units: 0,
      cache_read_units: 0,
      cache_write_units: 0,
      cost_micro_units: 0,
      total_token_units: 0,
      observation_count: 0,
      unknown_observation_count: 0,
      provenance_ids: [],
      per_role: [],
    },
    budget: null,
    publication: null,
    controls: {
      cancel: {
        action: "CANCEL",
        scope: "QUEUE_ONLY",
        availability: "UNAVAILABLE",
        reason_code: "STATUS_NOT_CANCELLABLE",
      },
      resume: {
        action: "RESUME",
        scope: "DURABLE_RECOVERY",
        availability: "AVAILABLE",
        reason_code: "INTERRUPTED_DURABLE_READY",
      },
    },
  };
}

function jsonResponse(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

describe("Agent Runs durable Resume control", () => {
  it("trusts only the server descriptor, requires confirmation, and never posts early", async () => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    const run = resumeRunFixture("task-resume-descriptor");
    const calls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      calls.push(`${init?.method ?? "GET"} ${url}`);
      if (url.endsWith("/api/runs")) return jsonResponse({ runs: [run] });
      if (url.endsWith("/api/runs/task-resume-descriptor")) return jsonResponse(run);
      if (url.endsWith("/api/tasks/task-resume-descriptor/resume")) return jsonResponse({ status: "RUNNING" });
      return jsonResponse({ error: "not found" }, 404);
    }));

    const user = userEvent.setup();
    renderWithProviders(<RunsPage />);
    await user.click(await screen.findByTestId("run-toggle-task-resume-descriptor"));

    const resume = await screen.findByTestId("run-resume-task-resume-descriptor");
    expect(resume).toBeEnabled();
    expect(screen.getByTestId("run-resume-help-task-resume-descriptor")).toHaveTextContent(
      "服务端会重新校验恢复条件",
    );
    expect(calls.some((call) => call.includes("/api/tasks/task-resume-descriptor/resume"))).toBe(false);

    resume.focus();
    await user.keyboard("{Enter}");
    const confirm = await screen.findByRole("button", { name: "确认恢复" });
    expect(document.activeElement).toBe(confirm);
    expect(screen.getByTestId("run-resume-confirm-task-resume-descriptor")).toHaveTextContent(
      "当前提示不代表恢复一定成功",
    );
    expect(calls.some((call) => call.includes("/api/tasks/task-resume-descriptor/resume"))).toBe(false);

    await user.keyboard("{Enter}");
    await waitFor(() => {
      expect(calls.filter((call) => call === "POST http://127.0.0.1:8766/api/tasks/task-resume-descriptor/resume")).toHaveLength(1);
    });
    await waitFor(() => {
      expect(calls.filter((call) => call === "GET http://127.0.0.1:8766/api/runs").length).toBeGreaterThan(1);
      expect(calls.filter((call) => call === "GET http://127.0.0.1:8766/api/runs/task-resume-descriptor").length).toBeGreaterThan(1);
    });
  });

  it("refetches authoritative detail and list before surfacing a bounded 409 alert, then requires a GET and new confirmation", async () => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    const run = resumeRunFixture("task-resume-409");
    const calls: string[] = [];
    let resumeCalls = 0;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      calls.push(`${init?.method ?? "GET"} ${url}`);
      if (url.endsWith("/api/runs")) return jsonResponse({ runs: [run] });
      if (url.endsWith("/api/runs/task-resume-409")) return jsonResponse(run);
      if (url.endsWith("/api/tasks/task-resume-409/resume")) {
        resumeCalls += 1;
        return resumeCalls === 1
          ? jsonResponse({ error: "no_active_durable_run_to_resume" }, 409)
          : jsonResponse({ status: "RUNNING" });
      }
      return jsonResponse({ error: "not found" }, 404);
    }));

    const user = userEvent.setup();
    renderWithProviders(<RunsPage />);
    await user.click(await screen.findByTestId("run-toggle-task-resume-409"));
    await user.click(await screen.findByTestId("run-resume-task-resume-409"));
    await user.click(await screen.findByRole("button", { name: "确认恢复" }));

    const alert = await screen.findByTestId("run-resume-error-task-resume-409");
    expect(alert).toHaveAttribute("role", "alert");
    expect(alert).toHaveTextContent("已重新读取服务器状态");
    const firstPost = calls.findIndex((call) => call.includes("/api/tasks/task-resume-409/resume"));
    expect(firstPost).toBeGreaterThanOrEqual(0);
    expect(calls.slice(firstPost + 1).some((call) => call === "GET http://127.0.0.1:8766/api/runs/task-resume-409")).toBe(true);
    expect(calls.slice(firstPost + 1).some((call) => call === "GET http://127.0.0.1:8766/api/runs")).toBe(true);

    await user.click(within(alert).getByRole("button", { name: "重新检查" }));
    await user.click(await screen.findByTestId("run-resume-task-resume-409"));
    expect(resumeCalls).toBe(1);
    await user.click(await screen.findByRole("button", { name: "确认恢复" }));
    await waitFor(() => expect(resumeCalls).toBe(2));
    await waitFor(() => expect(screen.queryByTestId("run-resume-error-task-resume-409")).not.toBeInTheDocument());
  });

  it("scopes pending state to one card, suppresses duplicate posts, and retains a late error after collapse", async () => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    const run = resumeRunFixture("task-resume-pending");
    let resumeCalls = 0;
    let rejectResume!: (error: Error) => void;
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/api/runs")) return Promise.resolve(jsonResponse({ runs: [run] }));
      if (url.endsWith("/api/runs/task-resume-pending")) return Promise.resolve(jsonResponse(run));
      if (url.endsWith("/api/tasks/task-resume-pending/resume")) {
        resumeCalls += 1;
        return new Promise<Response>((_resolve, reject) => { rejectResume = reject; });
      }
      return Promise.resolve(jsonResponse({ error: "not found" }, 404));
    }));

    const user = userEvent.setup();
    renderWithProviders(<RunsPage />);
    const toggle = await screen.findByTestId("run-toggle-task-resume-pending");
    await user.click(toggle);
    await user.click(await screen.findByTestId("run-resume-task-resume-pending"));
    await user.click(await screen.findByRole("button", { name: "确认恢复" }));

    const resume = await screen.findByTestId("run-resume-task-resume-pending");
    expect(resume).toBeDisabled();
    expect(resume).toHaveTextContent("正在提交恢复请求");
    expect(resumeCalls).toBe(1);
    await user.click(resume);
    expect(resumeCalls).toBe(1);

    await user.click(toggle);
    rejectResume(new Error("late resume failure"));
    await waitFor(() => expect(screen.queryByTestId("run-resume-error-task-resume-pending")).not.toBeInTheDocument());
    await user.click(toggle);
    expect(await screen.findByTestId("run-resume-error-task-resume-pending")).toHaveTextContent("结果未知");
    expect(resumeCalls).toBe(1);
  });

  function scenario(status: number) {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    const run = resumeRunFixture("one");
    const other = resumeRunFixture("two");
    const log = { posts: 0, reads: 0, read: async () => jsonResponse(run) };
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (init?.method === "POST") {
        log.posts++;
        if (!status) throw new TypeError("offline");
        return jsonResponse({}, status);
      }
      if (url.endsWith("/api/runs")) return jsonResponse({ runs: [run, other] });
      if (url.endsWith("/api/runs/two")) return jsonResponse(other);
      if (url.endsWith("/api/runs/one")) {
        log.reads++;
        return log.read();
      }
      return jsonResponse({}, 404);
    }));
    const user = userEvent.setup();
    const client = makeQueryClient();
    const mount = (cache = client) => renderWithProviders(
      <QueryClientProvider client={cache}><RunsPage /></QueryClientProvider>,
    );
    const view = mount();
    const click = async (id: string) => user.click(await screen.findByTestId(id));
    async function submit() {
      await click("run-toggle-one");
      await click("run-resume-one");
      const confirm = await screen.findByRole("button", { name: "确认恢复" });
      act(() => { confirm.click(); confirm.click(); });
    }
    return { log, run, user, client, mount, view, click, submit };
  }

  it.each(["mode", "status", "reason", "state"])("hides contradictory AVAILABLE %s", async kind => {
    const { run, click, log } = scenario(409);
    if (kind === "mode") run.orchestration_mode = "langgraph";
    if (kind === "status") run.status = "RUNNING";
    if (kind === "reason") run.controls.resume.reason_code = "NO_DURABLE_RUN";
    if (kind === "state") run.state = "RUNNING";
    await click("run-toggle-one");
    await screen.findByTestId("run-activity-section-one");
    expect(screen.queryByTestId("run-resume-one")).toBeNull();
    expect(screen.queryByTestId("run-resume-control-one")).toBeNull();
    expect(screen.queryByText(/可从持久化恢复记录继续/)).toBeNull();
    expect(log.posts).toBe(0);
  });

  it.each([0, 503, 403])("retains outcome %s across remounts, isolated by task and client", async status => {
    const { log, submit, view, mount, click } = scenario(status);
    await submit();
    view.unmount();
    const again = mount();
    await click("run-toggle-one");
    expect(await screen.findByRole("alert")).toHaveTextContent(status === 403 ? "拒绝" : "结果未知");
    await click("run-toggle-two");
    expect(await screen.findByTestId("run-resume-two")).toBeEnabled();
    again.unmount();
    mount(makeQueryClient());
    await click("run-toggle-one");
    expect(await screen.findByTestId("run-resume-one")).toBeEnabled();
    expect(log.posts).toBe(1);
  });

  it.each(["503", "wrong", "shape", "status", "state", "mode", "reason", "scope", "action"])(
    "requires another explicit read after %s, even after a successful poll", async kind => {
      const { run, user, log, submit, client } = scenario(503);
      await submit();
      const detail = structuredClone(run);
      if (kind === "wrong") detail.task_id = "two";
      if (kind === "shape") Reflect.deleteProperty(detail, "events");
      if (kind === "status") detail.status = "RUNNING";
      if (kind === "state") detail.state = "RUNNING";
      if (kind === "mode") detail.orchestration_mode = "langgraph";
      if (kind === "reason") detail.controls.resume.reason_code = "NO_DURABLE_RUN";
      if (kind === "scope") detail.controls.resume.scope = "OTHER";
      if (kind === "action") detail.controls.resume.action = "CANCEL";
      log.read = async () => jsonResponse(detail, kind === "503" ? 503 : 200);
      const check = await screen.findByRole("button", { name: "重新检查" });
      act(() => { check.click(); check.click(); });
      await screen.findByText("暂时无法核实最新运行状态。");
      expect(log.reads).toBe(2);
      log.read = async () => jsonResponse(run);
      await act(() => client.refetchQueries({ queryKey: ["run", "one"] }));
      expect(screen.queryByTestId("run-resume-one")).toBeNull();
      await user.click(await screen.findByRole("button", { name: "重新检查" }));
      expect(await screen.findByTestId("run-resume-one")).toBeEnabled();
      expect(log.posts).toBe(1);
    },
  );

  it("discards an older in-flight detail when explicitly checking", async () => {
    const { submit, client, run, user, log } = scenario(409);
    await submit();
    const check = await screen.findByRole("button", { name: "重新检查" });
    let finish!: (value: Response) => void;
    log.read = () => new Promise(resolve => { finish = resolve; });
    const poll = client.refetchQueries({ queryKey: ["run", "one"] });
    await waitFor(() => expect(finish).toBeDefined());
    const blocked = structuredClone(run);
    blocked.controls.resume.availability = "UNAVAILABLE";
    blocked.controls.resume.reason_code = "SINGLE_DISPATCH_RECEIPT_EXISTS";
    log.read = async () => jsonResponse(blocked);
    await user.click(check);
    await screen.findByTestId("run-resume-reason-one");
    await act(async () => { finish(jsonResponse(run)); await poll; });
    expect(client.getQueryData(["run", "one"])).toEqual(blocked);
    expect(screen.queryByTestId("run-resume-one")).toBeNull();
    expect(log.posts).toBe(1);
  });

  it("checks the live cache at confirmation before React rerenders", async () => {
    const { run, client, log, click } = scenario(409);
    await click("run-toggle-one");
    await click("run-resume-one");
    const button = await screen.findByRole("button", { name: "确认恢复" });
    act(() => {
      client.setQueryData(["run", "one"], { ...run, status: "RUNNING" });
      button.click();
    });
    await waitFor(() => expect(button).not.toBeInTheDocument());
    expect(log.posts).toBe(0);
  });
});
