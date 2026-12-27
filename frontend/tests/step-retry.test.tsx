import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { StepRetry, poolLabel } from "@/components/step-retry";
import { useGoalTimeline } from "@/hooks/use-platform";
import type { PlatformRetryOptions } from "@/lib/platform-client";
import { CLIENT_CREDENTIAL_MISSING } from "@/lib/http-errors";

const OPTIONS: PlatformRetryOptions = {
  available: true, reason: "", revision: 4, routing_retries_left: 1,
  pool: [{ binding_ref: "b-kimi", model_id: "kimi-k3", executor_id: "opencode" },
    { binding_ref: "b-codex", model_id: "", executor_id: "" }],
  automatic_retries_left: { T001: 1 },
};

function mount(options?: PlatformRetryOptions) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <StepRetry goalId="goal-1" planTaskId="T001" options={options} />
    </QueryClientProvider>,
  );
}

function stubFetch(status: number, body: unknown) {
  const fetchMock = vi.fn(async () => new Response(JSON.stringify(body), { status }));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

describe("StepRetry", () => {
  it("asks for a window when none is active", () => {
    mount({ ...OPTIONS, available: false, reason: "owner_retry_no_active_window", pool: [] });
    expect(screen.getByTestId("goal-retry-unavailable-T001").textContent).toBe("这个目标当前未获准运行。请重新确认运行范围后再重试。");
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("retries with the router's choice and says what it costs", async () => {
    const fetchMock = stubFetch(200, { id: "goal-1" });
    mount(OPTIONS);
    expect(screen.getByText(/还会自动重试 1 次/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /重试（自动选模型）/ }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toContain("/api/goals/goal-1/tasks/T001/retry");
    expect(JSON.parse(String(init.body))).toEqual({ expected_revision: 4, binding_ref: "" });
  });

  it("retries with a model from the window's pool", async () => {
    const fetchMock = stubFetch(200, { id: "goal-1" });
    mount(OPTIONS);
    const pick = screen.getByRole("button", { name: "用这个模型重试" }) as HTMLButtonElement;
    expect(pick.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("换一个模型"), { target: { value: "b-kimi" } });
    fireEvent.click(pick);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(JSON.parse(String(init.body))).toEqual({ expected_revision: 4, binding_ref: "b-kimi" });
  });

  it("offers only the automatic choice without a confirmed pool", () => {
    mount({ ...OPTIONS, pool: [] });
    expect(screen.queryByLabelText("换一个模型")).toBeNull();
  });

  it("names the host's reason when it refuses", async () => {
    stubFetch(409, { error: "owner_retry_model_outside_window" });
    mount(OPTIONS);
    fireEvent.click(screen.getByRole("button", { name: /重试（自动选模型）/ }));
    expect((await screen.findByRole("alert")).textContent).toBe("这次运行没有获准使用这个模型。");
  });

  it("says a missing credential plainly instead of a generic failure", async () => {
    stubFetch(401, { error: "client_session_required" });
    mount(OPTIONS);
    fireEvent.click(screen.getByRole("button", { name: /重试（自动选模型）/ }));
    expect((await screen.findByRole("alert")).textContent).toBe(CLIENT_CREDENTIAL_MISSING);
  });

  it("labels pool entries by model and agent", () => {
    expect(poolLabel(OPTIONS.pool[0])).toBe("kimi-k3 · opencode");
    expect(poolLabel(OPTIONS.pool[1])).toBe("b-codex");
  });
});


function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((finish) => { resolve = finish; });
  return { promise, resolve };
}

function timeline(revision: number, id = "goal-1") {
  return new Response(JSON.stringify({
    goal: { id, status: "BLOCKED" },
    steps: [],
    retry: { ...OPTIONS, revision },
  }));
}

function conflict() {
  return new Response(JSON.stringify({ error: "goal_revision_conflict" }), { status: 409 });
}

function readbackFixture(name: string) {
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
  const client = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
  function Goal({ id }: { id: string }) {
    const query = useGoalTimeline(id);
    return <StepRetry goalId={id} planTaskId="T001" options={query.data?.retry} />;
  }
  const view = render(<QueryClientProvider client={client}><Goal id={name} /></QueryClientProvider>);
  return { moveTo: (id: string) => view.rerender(<QueryClientProvider client={client}><Goal id={id} /></QueryClientProvider>) };
}

const automatic = /重试（自动选模型）/;
const refresh = "刷新目标状态";

describe("StepRetry goal-revision conflict", () => {
  it("refreshes the same timeline once and awaits a separate explicit click at the fresh revision", async () => {
    const fresh = deferred<Response>();
    const sent: number[] = [];
    let reads = 0;
    vi.stubGlobal("fetch", vi.fn((_url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        sent.push(JSON.parse(String(init.body)).expected_revision);
        return Promise.resolve(sent.length === 1 ? conflict() : new Response(JSON.stringify({ id: "goal-1" })));
      }
      expect(_url).toContain("/api/goals/goal-1/timeline");
      return ++reads === 1 ? Promise.resolve(timeline(4)) : fresh.promise;
    }));
    readbackFixture("goal-1");
    const button = await screen.findByRole("button", { name: automatic }) as HTMLButtonElement;
    fireEvent.click(button);
    await waitFor(() => expect(reads).toBe(2));
    expect(button.disabled).toBe(true);
    fireEvent.click(button);
    expect(sent).toEqual([4]);
    fresh.resolve(timeline(5));
    await waitFor(() => expect(button.disabled).toBe(false));
    expect(sent).toEqual([4]);
    fireEvent.click(button);
    await waitFor(() => expect(sent).toEqual([4, 5]));
  });

  it("keeps an equal revision blocked, coalesces manual reads and recovers from a failed read", async () => {
    const reread = deferred<Response>();
    const sent: number[] = [];
    let reads = 0;
    vi.stubGlobal("fetch", vi.fn((_url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        sent.push(JSON.parse(String(init.body)).expected_revision);
        return Promise.resolve(conflict());
      }
      reads += 1;
      if (reads <= 2) return Promise.resolve(timeline(4));
      if (reads === 3) return reread.promise;
      return Promise.resolve(timeline(5));
    }));
    readbackFixture("goal-1");
    const button = await screen.findByRole("button", { name: automatic }) as HTMLButtonElement;
    fireEvent.click(button);
    const read = await screen.findByRole("button", { name: refresh }) as HTMLButtonElement;
    await waitFor(() => expect(read.disabled).toBe(false));
    expect(reads).toBe(2);
    expect(button.disabled).toBe(true);
    fireEvent.click(read);
    fireEvent.click(read);
    await waitFor(() => expect(reads).toBe(3));
    reread.resolve(new Response(JSON.stringify({ error: "temporarily_unavailable", retryable: false }), { status: 503 }));
    await screen.findByText("还没能读取最新目标状态，未再次提交重试。");
    expect(button.disabled).toBe(true);
    fireEvent.click(read);
    await waitFor(() => expect(button.disabled).toBe(false));
    expect(reads).toBe(4);
    expect(sent).toEqual([4]);
  });

  it("retains an already rejected revision after a warm A–B–A navigation", async () => {
    const submitted: number[] = [];
    const reads: string[] = [];
    let latestA = 4;
    vi.stubGlobal("fetch", vi.fn((url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        const revision = JSON.parse(String(init.body)).expected_revision;
        submitted.push(revision);
        return Promise.resolve(revision === 4 ? conflict() : new Response(JSON.stringify({ id: "goal-1" })));
      }
      const id = url.includes("/goal-1/") ? "goal-1" : "goal-2";
      reads.push(id);
      return Promise.resolve(timeline(id === "goal-1" ? latestA : 4, id));
    }));
    const { moveTo } = readbackFixture("goal-1");
    fireEvent.click(await screen.findByRole("button", { name: automatic }));
    await waitFor(() => expect(reads).toEqual(["goal-1", "goal-1"]));
    await screen.findByText("目标刚被修改过，还没有读到新版本，未再次提交重试。");
    moveTo("goal-2");
    expect((await screen.findByRole("button", { name: automatic }) as HTMLButtonElement).disabled).toBe(false);
    moveTo("goal-1");
    const restored = await screen.findByRole("button", { name: automatic }) as HTMLButtonElement;
    expect(reads).toEqual(["goal-1", "goal-1", "goal-2"]);
    expect(restored.disabled).toBe(true);
    fireEvent.click(restored);
    expect(submitted).toEqual([4]);
    latestA = 5;
    fireEvent.click(screen.getByRole("button", { name: refresh }));
    await waitFor(() => expect(restored.disabled).toBe(false));
    expect(submitted).toEqual([4]);
    fireEvent.click(restored);
    await waitFor(() => expect(submitted).toEqual([4, 5]));
  });

  it("owns a late definitive conflict by its original Goal even when the response arrives off-route", async () => {
    const answer = deferred<Response>();
    const posted: string[] = [];
    const reads: string[] = [];
    vi.stubGlobal("fetch", vi.fn((url: string, init?: RequestInit) => {
      if (init?.method === "POST") { posted.push(url); return answer.promise; }
      const id = url.includes("/goal-1/") ? "goal-1" : "goal-2";
      reads.push(id);
      return Promise.resolve(timeline(4, id));
    }));
    const { moveTo } = readbackFixture("goal-1");
    fireEvent.click(await screen.findByRole("button", { name: automatic }));
    await waitFor(() => expect(posted).toHaveLength(1));
    moveTo("goal-2");
    const other = await screen.findByRole("button", { name: automatic }) as HTMLButtonElement;
    await act(async () => { answer.resolve(conflict()); });
    expect(other.disabled).toBe(false);
    expect(reads).toEqual(["goal-1", "goal-2"]);
    moveTo("goal-1");
    expect((await screen.findByRole("button", { name: automatic }) as HTMLButtonElement).disabled).toBe(true);
    expect(reads).toEqual(["goal-1", "goal-2"]);
    expect(posted).toHaveLength(1);
  });

  it("does not let a later lower rejection unlock sibling steps for a known rejected revision", async () => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    const client = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const responses = [deferred<Response>(), deferred<Response>()];
    const sent: number[] = [];
    let revision = 4;
    vi.stubGlobal("fetch", vi.fn((_url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        const response = responses[sent.length];
        sent.push(JSON.parse(String(init.body)).expected_revision);
        return response?.promise ?? Promise.resolve(new Response(JSON.stringify({ id: "goal-1" })));
      }
      return Promise.resolve(timeline(revision));
    }));
    function Goal() {
      const query = useGoalTimeline("goal-1");
      return <>
        <span data-testid="timeline-revision">{query.data?.retry?.revision}</span>
        {["T001", "T002"].map((step) =>
          <StepRetry key={step} goalId="goal-1" planTaskId={step} options={query.data?.retry} />)}
      </>;
    }
    render(<QueryClientProvider client={client}><Goal /></QueryClientProvider>);
    const step = (id: string) => within(screen.getByTestId(`goal-retry-${id}`));
    await screen.findByTestId("goal-retry-T001");
    const first = step("T001").getByRole("button", { name: automatic }) as HTMLButtonElement;
    const second = step("T002").getByRole("button", { name: automatic }) as HTMLButtonElement;
    fireEvent.click(first);
    await waitFor(() => expect(sent).toEqual([4]));
    revision = 5;
    await act(async () => { await client.refetchQueries({ queryKey: ["goals", "goal-1", "timeline"], exact: true }); });
    await waitFor(() => expect(screen.getByTestId("timeline-revision").textContent).toBe("5"));
    fireEvent.click(second);
    await waitFor(() => expect(sent).toEqual([4, 5]));
    await act(async () => { responses[1].resolve(conflict()); });
    await step("T002").findByText("目标刚被修改过，还没有读到新版本，未再次提交重试。");
    await act(async () => { responses[0].resolve(conflict()); });
    await step("T001").findByText("目标刚被修改过，还没有读到新版本，未再次提交重试。");
    expect(first.disabled).toBe(true);
    expect(second.disabled).toBe(true);
    revision = 6;
    fireEvent.click(step("T002").getByRole("button", { name: refresh }));
    await waitFor(() => expect(second.disabled).toBe(false));
    expect(first.disabled).toBe(false);
    expect(sent).toEqual([4, 5]);
    fireEvent.click(second);
    await waitFor(() => expect(sent).toEqual([4, 5, 6]));
  });

  it.each([
    { failedRead: false, outcome: "returns the old revision" },
    { failedRead: true, outcome: "returns HTTP 503" },
  ])("keeps the first step's unknown outcome when the sibling's refresh $outcome", async ({ failedRead }) => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    const client = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const posts: string[] = [];
    let revision = 4;
    let reads = 0;
    vi.stubGlobal("fetch", vi.fn((url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        const step = url.includes("/T001/") ? "T001" : "T002";
        posts.push(step);
        return step === "T001" ? Promise.reject(new TypeError("fixture connection lost")) : Promise.resolve(conflict());
      }
      ++reads;
      return Promise.resolve(failedRead && reads === 2
        ? new Response(JSON.stringify({ error: "temporarily_unavailable", retryable: false }), { status: 503 })
        : timeline(revision));
    }));
    function Goal() {
      const query = useGoalTimeline("goal-1");
      return <>{["T001", "T002"].map((step) =>
        <StepRetry key={step} goalId="goal-1" planTaskId={step} options={query.data?.retry} />)}</>;
    }
    render(<QueryClientProvider client={client}><Goal /></QueryClientProvider>);
    await screen.findByTestId("goal-retry-T001");
    const first = within(screen.getByTestId("goal-retry-T001"));
    const second = within(screen.getByTestId("goal-retry-T002"));
    const firstButton = first.getByRole("button", { name: automatic }) as HTMLButtonElement;
    const secondButton = second.getByRole("button", { name: automatic }) as HTMLButtonElement;
    const message = "请求未完成，暂时无法确认原因。";
    fireEvent.click(firstButton);
    expect((await first.findByRole("alert")).textContent).toBe(message);
    expect(reads).toBe(1);
    fireEvent.click(secondButton);
    await second.findByText(failedRead ? "还没能读取最新目标状态，未再次提交重试。"
      : "目标刚被修改过，还没有读到新版本，未再次提交重试。");
    expect(reads).toBe(2);
    expect(firstButton.disabled).toBe(true);
    expect(secondButton.disabled).toBe(true);
    expect(first.getByRole("alert").textContent).toBe(message);
    expect(second.queryByRole("alert")).toBeNull();
    fireEvent.click(firstButton);
    fireEvent.click(secondButton);
    expect(posts).toEqual(["T001", "T002"]);
    revision = 5;
    fireEvent.click(second.getByRole("button", { name: refresh }));
    await waitFor(() => expect(secondButton.disabled).toBe(false));
    expect(firstButton.disabled).toBe(false);
    expect(first.getByRole("alert").textContent).toBe(message);
    expect(reads).toBe(3);
    expect(posts).toEqual(["T001", "T002"]);
  });

  it("does not apply a delayed conflict for an old Goal after route identity changes", async () => {
    const answer = deferred<Response>();
    const reads: string[] = [];
    vi.stubGlobal("fetch", vi.fn((_url: string, init?: RequestInit) => {
      if (init?.method === "POST") return answer.promise;
      const id = _url.includes("/goal-1/") ? "goal-1" : "goal-2";
      reads.push(id);
      return Promise.resolve(timeline(4, id));
    }));
    const { moveTo } = readbackFixture("goal-1");
    fireEvent.click(await screen.findByRole("button", { name: automatic }));
    moveTo("goal-2");
    await screen.findByRole("button", { name: automatic });
    await act(async () => { answer.resolve(conflict()); });
    await waitFor(() => expect(reads).toEqual(["goal-1", "goal-2"]));
    expect(screen.queryByRole("button", { name: refresh })).toBeNull();
  });

  it.each([
    ["malformed HTTP 409", () => Promise.resolve(new Response("not valid JSON", { status: 409 }))],
    ["network failure", () => Promise.reject(new TypeError("fixture connection lost"))],
    ["non-conflict status uses an imprecise code", () => Promise.resolve(new Response(JSON.stringify({ error: "goal_revision_conflict" }), { status: 503 }))],
  ] as const)("does not classify %s as a proven revision conflict", async (_label, response) => {
    let reads = 0;
    vi.stubGlobal("fetch", vi.fn((_url: string, init?: RequestInit) => {
      if (init?.method === "POST") return response();
      ++reads;
      return Promise.resolve(timeline(4));
    }));
    readbackFixture("goal-1");
    fireEvent.click(await screen.findByRole("button", { name: automatic }));
    await screen.findByRole("alert");
    expect(reads).toBe(1);
    expect(screen.queryByRole("button", { name: refresh })).toBeNull();
    expect((screen.getByRole("button", { name: automatic }) as HTMLButtonElement).disabled).toBe(false);
  });
});
