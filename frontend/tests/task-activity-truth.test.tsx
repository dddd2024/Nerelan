import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { cleanup, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useTask } from "@/hooks/use-task";
import { useTasks } from "@/hooks/use-tasks";
import { fetchTask } from "@/lib/task-client";
import { ActivityStream } from "@/components/activity-stream";
import type { ActivityEvent } from "@/types";
import { renderWithProviders } from "./test-utils";

const id = "task-event-truth";
const timestamp = "2026-12-25T10:10:00Z";
const event = (id: string, type: string, title: string) => ({ id, type, title, timestamp, description: "" });
const rows = [
  event("selected", "MODEL_SELECTED", "Model selected"),
  event("skipped", "MODEL_SELECTED", "Model selection skipped"),
  event("refused", "MODEL_REFUSED", "Model declined task"),
  event("selection", "MODEL_SELECTION_FAILED", "Automatic retry not allowed"),
  event("unavailable", "MODEL_UNAVAILABLE", "Model unavailable"),
  event("cancelled", "QUEUE_CANCELLED", "Queued task cancelled"),
  event("stop", "DESKTOP_STOP_REQUESTED", "Stop and retain changes"),
  { ...event("future", "FUTURE_EXECUTOR_EVENT", "Agent 执行结束"),
    description: "Unrecognized runtime event", rawLog: "redacted raw diagnostic" },
  { id: "missing", title: "Executor event", timestamp, description: "" },
  event("empty", "", "Empty event type"),
  { ...event("bad-type", "", "Malformed event type"), type: 42 },
  event("responded", "EXECUTOR_COMPLETED", "Assistant response completed"),
  event("real-terminal", "EXECUTOR_FINISHED", "Executor finished"),
];
const expectedTypes = [
  "MODEL_SELECTED", "MODEL_SELECTED", "MODEL_REFUSED", "MODEL_SELECTION_FAILED",
  "MODEL_UNAVAILABLE", "QUEUE_CANCELLED", "DESKTOP_STOP_REQUESTED",
  "UNKNOWN", "UNKNOWN", "UNKNOWN", "UNKNOWN", "EXECUTOR_COMPLETED", "EXECUTOR_FINISHED",
];
function payload(nested: boolean, events: unknown[]) {
  return {
    id, title: "Event truth", repository: "example/repo", status: "RUNNING", state: "RUNNING",
    updated_at: timestamp, events: nested ? [] : events,
    ...(nested ? { frontend_task: { id, title: "Event truth", state: "RUNNING", activity: events } } : {}),
  };
}
function serve(nested: boolean, events: unknown[] = rows) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input), "http://offline.invalid").pathname;
    if (path === `/api/tasks/${id}`) return Response.json(payload(nested, events));
    if (path === "/api/tasks") return Response.json({ tasks: [payload(nested, events)] });
    throw new Error(`Unexpected request: ${path}`);
  }));
}
function Detail() {
  const { data } = useTask(id);
  return data ? <><span data-testid="task-state">{data.state}</span><ActivityStream events={data.activity} /></> : null;
}
function List() {
  const { data } = useTasks();
  const task = data?.[0];
  return task ? <><span data-testid="task-state">{task.state}</span><ActivityStream events={task.activity} /></> : null;
}
beforeEach(() => {
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
  window.localStorage.removeItem("nerelan.activity-density.v1");
});
afterEach(() => {
  cleanup();
  window.localStorage.removeItem("nerelan.activity-density.v1");
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

it.each([true, false])("keeps known and unknown event identity across the HTTP client (nested=%s)", async nested => {
  serve(nested);
  const task = await fetchTask(id);
  expect(Array.isArray(task.activity)).toBe(true);
  const activity = task.activity as ActivityEvent[];
  expect(activity.map(item => item.type)).toEqual(expectedTypes);
  expect(activity.find(item => item.id === "future")).toMatchObject({
    type: "UNKNOWN", sourceType: "FUTURE_EXECUTOR_EVENT", rawLog: "redacted raw diagnostic",
  });
  expect(activity.find(item => item.id === "missing")?.sourceType).toBeUndefined();
});

it.each(["detail", "legacy-list"] as const)("renders only an explicit executor finish as a finish in %s", async view => {
  serve(view === "detail");
  renderWithProviders(view === "detail" ? <Detail /> : <List />);
  const timeline = within(await screen.findByTestId("timeline"));
  expect(screen.getByTestId("task-state")).toHaveTextContent("RUNNING");
  expect(timeline.getAllByText("模型选择记录")).toHaveLength(2);
  for (const title of ["模型拒绝执行", "模型选择或重试受阻", "模型不可用", "已取消排队", "已请求停止"]) {
    expect(timeline.getByText(title)).toBeVisible();
  }
  expect(timeline.getAllByText("其他执行记录")).toHaveLength(4);
  expect(timeline.getByText("Agent 已完成响应")).toBeVisible();
  expect(timeline.getAllByText("Agent 执行结束")).toHaveLength(1);
  expect(timeline.queryByText("redacted raw diagnostic")).not.toBeInTheDocument();
  const user = userEvent.setup();
  await user.click(timeline.getByTestId("raw-toggle-future"));
  expect(timeline.getByTestId("raw-log-future")).toHaveTextContent("FUTURE_EXECUTOR_EVENT");
  expect(timeline.getByTestId("raw-log-future")).toHaveTextContent("redacted raw diagnostic");
  await user.click(screen.getByTestId("activity-density-detail"));
  expect(timeline.getByTestId("event-source-future")).toHaveTextContent("FUTURE_EXECUTOR_EVENT · future");
  expect(timeline.getByTestId("event-source-missing")).toHaveTextContent("UNKNOWN · missing");
  expect(timeline.getByTestId("event-source-empty")).toHaveTextContent("UNKNOWN · empty");
  expect(timeline.getByTestId("event-source-bad-type")).toHaveTextContent("UNKNOWN · bad-type");
  expect(timeline.getByTestId("event-source-real-terminal")).toHaveTextContent("EXECUTOR_FINISHED · real-terminal");
});

it("ignores non-record entries and preserves unusual event codes as inspectable data", async () => {
  serve(false, [null, { ...event("legacy", "__proto__", "Legacy type"), raw_log: "legacy diagnostic" }]);
  const task = await fetchTask(id);
  expect(Array.isArray(task.activity)).toBe(true);
  const activity = task.activity as ActivityEvent[];
  expect(activity).toHaveLength(1);
  expect(activity[0]).toMatchObject({
    id: "legacy", type: "UNKNOWN", sourceType: "__proto__", rawLog: "legacy diagnostic",
  });
  renderWithProviders(<Detail />);
  const timeline = within(await screen.findByTestId("timeline"));
  expect(timeline.getByText("其他执行记录")).toBeVisible();
  expect(timeline.queryByText("Agent 执行结束")).not.toBeInTheDocument();
  await userEvent.click(timeline.getByTestId("raw-toggle-legacy"));
  expect(timeline.getByTestId("raw-log-legacy")).toHaveTextContent("__proto__");
  expect(timeline.getByTestId("raw-log-legacy")).toHaveTextContent("legacy diagnostic");
});
