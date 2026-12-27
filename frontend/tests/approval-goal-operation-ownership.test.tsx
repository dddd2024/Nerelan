import { afterEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useNavigate } from "react-router";
import * as continuation from "@/lib/goal-continuation-operation";
import * as platform from "@/lib/platform-client";
import type { PlatformGoal } from "@/lib/platform-client";
import { ApprovalsPage } from "@/routes/approvals";

function fixture(id: string, title: string, revision: number): PlatformGoal {
  return {
    id, title, objective: title, repository: "dddd2024/Nerelan", status: "DRAFT", revision,
    spec_markdown: "", plan_markdown: "", tasks: [], acceptance_criteria: [],
    artifact_digest: "fixture", executor_kind: "deterministic_fixture", orchestration_mode: "single",
    binding_ref: "", window_id: "", created_at: "2026-09-11T00:00:00Z", updated_at: "2026-09-11T00:00:00Z",
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

const goalA = fixture("goal-operation-a", "Goal A operation", 7);
const goalB = fixture("goal-operation-b", "Goal B operation", 12);
const planButton = () => screen.getByTestId("approval-plan-button");

function Navigation() {
  const navigate = useNavigate();
  return <><button onClick={() => navigate(-1)}>History back</button>
    <button onClick={() => navigate(1)}>History forward</button></>;
}

function setup(goals: PlatformGoal[], initialEntries: string[], mutationGcTime?: number) {
  vi.spyOn(platform, "fetchGoals").mockResolvedValue(goals);
  vi.spyOn(platform, "fetchGoal").mockImplementation(async (id) => {
    const goal = goals.find((item) => item.id === id);
    if (!goal) throw new Error("Unexpected Goal read");
    return goal;
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { gcTime: mutationGcTime } } });
  render(<QueryClientProvider client={client}>
    <MemoryRouter initialEntries={initialEntries}>
      <Navigation /><ApprovalsPage />
    </MemoryRouter>
  </QueryClientProvider>);
  return client;
}

async function waitForGoal(goal: PlatformGoal) {
  await screen.findByRole("heading", { name: goal.title });
}

function waitForMutation(client: QueryClient, status: "error" | "success") {
  return waitFor(() => expect(client.getMutationCache().getAll().some((entry) => entry.state.status === status)).toBe(true));
}

describe("approval Goal continuation ownership", () => {
  afterEach(() => vi.restoreAllMocks());

  it("keeps two in-flight plans and late errors bound to their original Goal across history navigation", async () => {
    const a = deferred<PlatformGoal>();
    const b = deferred<PlatformGoal>();
    const plan = vi.spyOn(continuation, "planExistingGoal").mockImplementation((goal) => goal.id === goalA.id ? a.promise : b.promise);
    const client = setup([goalA, goalB], [`/approvals?goal=${goalB.id}`, `/approvals?goal=${goalA.id}`]);
    const user = userEvent.setup();
    await waitForGoal(goalA);
    await user.click(planButton());
    await waitFor(() => expect(planButton()).toBeDisabled());
    expect(plan).toHaveBeenCalledWith(expect.objectContaining({ id: goalA.id, revision: 7 }));

    await user.click(screen.getByRole("button", { name: "History back" }));
    await waitForGoal(goalB);
    expect(planButton()).toBeEnabled();
    await user.click(planButton());
    await waitFor(() => expect(plan).toHaveBeenCalledTimes(2));
    expect(plan).toHaveBeenLastCalledWith(expect.objectContaining({ id: goalB.id, revision: 12 }));

    await user.click(screen.getByRole("button", { name: "History forward" }));
    await waitForGoal(goalA);
    expect(planButton()).toBeDisabled();
    await user.click(planButton());
    expect(plan).toHaveBeenCalledTimes(2);

    await user.click(screen.getByRole("button", { name: "History back" }));
    await waitForGoal(goalB);
    await act(async () => a.reject(new Error("Goal A only failure")));
    await waitForMutation(client, "error");
    expect(planButton()).toBeDisabled();
    expect(screen.queryByText("Goal A only failure")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "History forward" }));
    await waitForGoal(goalA);
    expect(await screen.findByTestId("approval-error")).toHaveTextContent("Goal A only failure");
    expect(planButton()).toBeEnabled();
    await act(async () => b.reject(new Error("Goal B only failure")));
    await waitFor(() => expect(client.getMutationCache().getAll().filter((entry) => entry.state.status === "error")).toHaveLength(2));
    expect(screen.getByTestId("approval-error")).toHaveTextContent("Goal A only failure");
    expect(screen.queryByText("Goal B only failure")).not.toBeInTheDocument();
    expect(plan).toHaveBeenCalledTimes(2);
  });

  it("cannot resurrect an older plan error when a newer successful configuration is collected after editing another Goal", async () => {
    const b = deferred<PlatformGoal>();
    const plan = vi.spyOn(continuation, "planExistingGoal").mockRejectedValue(new Error("Superseded Goal A plan failure"));
    const configure = vi.spyOn(continuation, "saveGoalConfiguration").mockImplementation((goal, input) =>
      goal.id === goalA.id ? Promise.resolve({ ...goal, objective: input.objective, revision: 8 }) : b.promise);
    // A zero GC interval makes the real mutation-cache collection happen immediately
    // when B's configuration begins and detaches A's successful configuration observer.
    const client = setup([goalA, goalB], [`/approvals?goal=${goalB.id}`, `/approvals?goal=${goalA.id}`], 0);
    const user = userEvent.setup();
    await waitForGoal(goalA);
    await user.click(planButton());
    expect(await screen.findByTestId("approval-error")).toHaveTextContent("Superseded Goal A plan failure");
    await user.click(screen.getByRole("button", { name: "编辑目标配置" }));
    await user.clear(screen.getByLabelText("目标规格"));
    await user.type(screen.getByLabelText("目标规格"), "Goal A updated objective");
    await user.click(screen.getByRole("button", { name: "保存目标配置" }));
    await waitFor(() => expect(screen.queryByTestId("approval-error")).not.toBeInTheDocument());
    await waitFor(() => expect(client.getQueryData(["goals", goalA.id])).toMatchObject({ revision: 8 }));
    expect(configure).toHaveBeenCalledWith(expect.objectContaining({ id: goalA.id, revision: 7 }), expect.anything());
    expect(client.getMutationCache().getAll().some((entry) => entry.state.status === "success"
      && (entry.state.data as PlatformGoal | undefined)?.id === goalA.id)).toBe(true);

    await user.click(screen.getByRole("button", { name: "History back" }));
    await waitForGoal(goalB);
    await user.click(screen.getByRole("button", { name: "编辑目标配置" }));
    await user.clear(screen.getByLabelText("目标规格"));
    await user.type(screen.getByLabelText("目标规格"), "Goal B updated objective");
    await user.click(screen.getByRole("button", { name: "保存目标配置" }));
    await waitFor(() => expect(configure).toHaveBeenCalledTimes(2));
    expect(configure).toHaveBeenLastCalledWith(expect.objectContaining({ id: goalB.id, revision: 12 }), expect.anything());
    await waitFor(() => expect(client.getMutationCache().getAll().some((entry) => entry.state.status === "success"
      && (entry.state.data as PlatformGoal | undefined)?.id === goalA.id)).toBe(false));

    await user.click(screen.getByRole("button", { name: "History forward" }));
    await waitForGoal(goalA);
    expect(planButton()).toBeEnabled();
    expect(screen.queryByTestId("approval-error")).not.toBeInTheDocument();
    expect(screen.queryByText("Superseded Goal A plan failure")).not.toBeInTheDocument();

    // B's still-pending configuration and eventual failure remain owned by B.
    await user.click(screen.getByRole("button", { name: "History back" }));
    await waitForGoal(goalB);
    expect(screen.getByRole("button", { name: "编辑目标配置" })).toBeDisabled();
    expect(planButton()).toBeDisabled();
    await act(async () => b.reject(new Error("Goal B configuration only failure")));
    expect(await screen.findByTestId("approval-error")).toHaveTextContent("Goal B configuration only failure");
    expect(plan).toHaveBeenCalledTimes(1);
    expect(configure).toHaveBeenCalledTimes(2);
  });

  it("keeps the visible queue selection independent of a pending and later successful plan for the previous first Goal", async () => {
    const a = deferred<PlatformGoal>();
    const plan = vi.spyOn(continuation, "planExistingGoal").mockReturnValue(a.promise);
    const client = setup([goalA, goalB], ["/approvals"]);
    const user = userEvent.setup();
    await waitForGoal(goalA);
    await user.click(planButton());
    await waitFor(() => expect(planButton()).toBeDisabled());
    // Simulate a successful background refresh that changes which pending Goal is first.
    await act(async () => { client.setQueryData(["goals"], [goalB, goalA]); });
    await waitForGoal(goalB);
    expect(planButton()).toBeEnabled();
    const planned = { ...goalA, status: "PLANNED" as const, revision: 8 };
    await act(async () => a.resolve(planned));
    await waitForMutation(client, "success");
    expect(client.getQueryData(["goals", goalA.id])).toEqual(planned);
    expect(client.getQueryData(["goals", goalB.id])).toEqual(goalB);
    expect(planButton()).toBeEnabled();
    expect(screen.queryByTestId("approval-error")).not.toBeInTheDocument();
    expect(plan).toHaveBeenCalledTimes(1);
  });
});
