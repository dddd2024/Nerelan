import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithProviders } from "./test-utils";
import { GoalComposer } from "@/components/goal-composer";
import { TaskDetail } from "@/components/task-detail";
import { useTask } from "@/hooks/use-task";
import {
  deliverLocalTask,
  fetchRegisteredProjects,
  LocalDeliveryRefusal,
} from "@/lib/project-client";

vi.mock("@/hooks/use-model-access", () => {
  const data = [{ bindingId: "available-opencode", name: "Available model", executorId: "opencode", enabled: true }];
  return { useBindings: () => ({ data, isLoading: false }) };
});

const TASK_ID = "task-local-1858";
const LOCAL_REPO = "local-owner/app";
const PROJECTS = {
  registry_path: "C:/host/project_workspaces.json",
  projects: [
    { repository: LOCAL_REPO, repo_dir: "D:/work/app", mode: "local", default_branch: "main", validation_commands: [["npm", "test"]] },
    { repository: "dddd2024/Nerelan", repo_dir: "D:/work/nerelan", mode: "github", default_branch: "main", validation_commands: [] },
  ],
};

const DELIVERED = {
  status: "DELIVERED",
  reason: "local_delivery_succeeded",
  goal_id: "goal-1858",
  task_id: TASK_ID,
  repository: LOCAL_REPO,
  branch: "nerelan/goal-1858-task-local-1858",
  commit_sha: "0123456789abcdef0123456789abcdef01234567",
  patch_path: "C:/host/deliveries/goal-1858/task-local-1858.patch",
  manifest_path: "C:/host/deliveries/goal-1858/task-local-1858.json",
  changed_files: ["src/app.ts"],
  validations: [{ command: ["npm", "test"], returncode: 0, duration_ms: 1200, stdout_excerpt: "ok", stderr_excerpt: "" }],
};

const VALIDATION_FAILED = {
  ...DELIVERED,
  status: "FAILED",
  reason: "validation_command_failed",
  branch: "",
  commit_sha: "",
  patch_path: "",
  manifest_path: "",
  validations: [{ command: ["npm", "test"], returncode: 1, duration_ms: 900, stdout_excerpt: "", stderr_excerpt: "1 failing test" }],
};

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

function taskResponse(overrides: Record<string, unknown> = {}) {
  return {
    id: TASK_ID,
    title: "Deliver the local change",
    repository: LOCAL_REPO,
    status: "READY_FOR_REVIEW",
    executor_kind: "opencode",
    execution_id: "exec-local-1858",
    changed_files: [{ path: "src/app.ts", status: "modified", additions: 1, deletions: 0, diff: "" }],
    evidence: [],
    events: [],
    publication: null,
    frontend_task: { id: TASK_ID, title: "Deliver the local change", state: "READY_FOR_HUMAN", executor: "opencode", testStatus: "PASS" },
    ...overrides,
  };
}

interface HostOptions {
  task?: Record<string, unknown> | (() => Record<string, unknown>);
  delivery?: Response | (() => Response | Promise<Response>);
  otherTask?: Record<string, unknown>;
}

function stubHost({ task = taskResponse(), delivery, otherTask }: HostOptions = {}) {
  const deliverBodies: unknown[] = [];
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    if (url.endsWith("/api/projects") && method === "GET") return jsonResponse(PROJECTS);
    if (url.endsWith(`/api/tasks/${TASK_ID}/deliver-local`) && method === "POST") {
      deliverBodies.push(JSON.parse(String(init?.body ?? "null")));
      if (!delivery) throw new Error("unexpected delivery");
      return typeof delivery === "function" ? delivery() : delivery;
    }
    if (url.endsWith(`/api/tasks/${TASK_ID}`) && method === "GET") return jsonResponse(typeof task === "function" ? task() : task);
    if (otherTask && url.endsWith(`/api/tasks/${otherTask.id}`) && method === "GET") return jsonResponse(otherTask);
    if (url.endsWith("/api/platform/status")) return jsonResponse({}, 503);
    throw new Error(`unexpected fetch: ${method} ${url}`);
  });
  vi.stubGlobal("fetch", fetchMock);
  return { fetchMock, deliverBodies };
}

function Harness() {
  const query = useTask(TASK_ID);
  return <TaskDetail task={query.data} isLoading={query.isLoading} isError={query.isError} error={query.error} />;
}

beforeEach(() => {
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
  window.sessionStorage.clear();
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  window.sessionStorage.clear();
});

describe("project client", () => {
  it("reads registered projects from GET /api/projects without sending host configuration", async () => {
    const { fetchMock } = stubHost();
    const projects = await fetchRegisteredProjects();
    expect(projects).toEqual([
      { repository: LOCAL_REPO, repoDir: "D:/work/app", mode: "local", defaultBranch: "main" },
      { repository: "dddd2024/Nerelan", repoDir: "D:/work/nerelan", mode: "github", defaultBranch: "main" },
    ]);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("http://127.0.0.1:8766/api/projects");
    expect(init?.method ?? "GET").toBe("GET");
  });

  it("asks the host to deliver with an empty body and returns a FAILED receipt instead of throwing", async () => {
    const { deliverBodies } = stubHost({ delivery: () => jsonResponse(VALIDATION_FAILED, 409) });
    const receipt = await deliverLocalTask(TASK_ID);
    expect(deliverBodies).toEqual([{}]);
    expect(receipt).toMatchObject({ status: "FAILED", reason: "validation_command_failed" });
    expect(receipt.validations[0]).toMatchObject({ command: ["npm", "test"], returncode: 1, stderrExcerpt: "1 failing test" });
  });

  it("throws an actionable refusal when the host refuses before delivering", async () => {
    stubHost({ delivery: () => jsonResponse({ error: "local_delivery_in_progress" }, 409) });
    const refusal = await deliverLocalTask(TASK_ID).catch((error: unknown) => error);
    expect(refusal).toBeInstanceOf(LocalDeliveryRefusal);
    expect(refusal).toMatchObject({ status: 409, code: "local_delivery_in_progress" });
    expect((refusal as Error).message).toContain("正在交付中");
  });
});

describe("Quick Start keeps a registered local project's identity", () => {
  it("offers registered local projects and submits the exact owner/repo identity", async () => {
    stubHost();
    const onSubmit = vi.fn(async () => {});
    const user = userEvent.setup();
    renderWithProviders(<GoalComposer busy={false} onSubmit={onSubmit} />);

    await user.click(screen.getByRole("button", { name: "高级" }));
    const datalist = await screen.findByTestId("goal-composer-projects");
    const values = Array.from(datalist.querySelectorAll("option")).map((option) => option.getAttribute("value"));
    // Only local-mode registrations are offered as local projects.
    expect(values).toEqual([LOCAL_REPO]);
    expect(screen.getByLabelText("仓库")).toHaveAttribute("list", "goal-composer-projects");

    await user.clear(screen.getByLabelText("仓库"));
    await user.type(screen.getByLabelText("仓库"), LOCAL_REPO);
    expect(screen.getByTestId("goal-composer-local-project")).toHaveTextContent("本地项目：D:/work/app");
    await user.type(screen.getByLabelText("描述最终目标"), "修复本地项目里的登录重试");
    await user.click(screen.getByLabelText("创建并审阅目标"));

    expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({ repository: LOCAL_REPO }));
  });
});

describe("Task detail local delivery", () => {
  it("shows the saved delivery after reopening the task without sending another request", async () => {
    const { deliverBodies } = stubHost({
      task: taskResponse({
        evidence: [{
          id: "local-delivery-proof",
          category: "LocalDelivery",
          label: DELIVERED.branch,
          value: DELIVERED.commit_sha,
          status: "info",
          detail: JSON.stringify(DELIVERED),
        }],
      }),
    });
    renderWithProviders(<Harness />);
    expect(await screen.findByTestId("local-delivery-manifest-path")).toHaveTextContent(DELIVERED.manifest_path);
    expect(screen.queryByTestId("task-local-delivery-action")).not.toBeInTheDocument();
    expect(deliverBodies).toEqual([]);
  });

  it.each([
    { label: "补丁", kind: "patch", rejects: false, message: "已复制补丁路径。" },
    { label: "交付清单", kind: "manifest", rejects: true, message: "无法自动复制交付清单路径，请选中路径手动复制。" },
  ])("reports the clipboard outcome for $kind without leaving the local receipt", async ({ label, kind, rejects, message }) => {
    const user = userEvent.setup();
    const write = vi.spyOn(navigator.clipboard, "writeText");
    if (rejects) write.mockRejectedValue(new DOMException("fixture clipboard unavailable", "NotAllowedError"));
    else write.mockResolvedValue(undefined);
    const { deliverBodies } = stubHost({
      task: taskResponse({
        evidence: [{
          id: "local-delivery-proof",
          category: "LocalDelivery",
          label: DELIVERED.branch,
          value: DELIVERED.commit_sha,
          status: "info",
          detail: JSON.stringify(DELIVERED),
        }],
      }),
    });
    renderWithProviders(<Harness />);
    const row = within(await screen.findByTestId(`local-delivery-${kind}-path`));
    const button = row.getByRole("button", { name: `复制${label}路径` });
    await user.click(button);
    expect(write).toHaveBeenCalledTimes(1);
    expect(write).toHaveBeenCalledWith(kind === "patch" ? DELIVERED.patch_path : DELIVERED.manifest_path);
    expect(await row.findByRole("status")).toHaveTextContent(message);
    expect(button).toHaveFocus();
    expect(deliverBodies).toEqual([]);
  });

  it("keeps a pending delivery and its receipt attached to the originating task", async () => {
    const otherId = "task-local-next";
    let finish!: (response: Response) => void;
    const deferred = new Promise<Response>((resolve) => { finish = resolve; });
    const otherTask = taskResponse({
      id: otherId,
      frontend_task: { id: otherId, title: "Next task", state: "READY_FOR_HUMAN", executor: "opencode" },
    });
    const { deliverBodies, fetchMock } = stubHost({ delivery: () => deferred, otherTask });

    function BothTasks({ showOther }: { showOther: boolean }) {
      const first = useTask(TASK_ID);
      const second = useTask(otherId);
      if (!first.data || !second.data) return null;
      return <TaskDetail task={showOther ? second.data : first.data} isLoading={false} isError={false} error={null} />;
    }

    const { rerender } = renderWithProviders(<BothTasks showOther={false} />);
    const user = userEvent.setup();
    await user.click(await screen.findByTestId("task-local-delivery-action"));
    expect(screen.getByTestId("task-local-delivery-action")).toBeDisabled();
    rerender(<BothTasks showOther />);
    expect(screen.getByTestId("task-local-delivery-action")).toBeEnabled();
    finish(jsonResponse(DELIVERED));
    await waitFor(() => expect(fetchMock.mock.calls.filter(([url, init]) =>
      String(url).endsWith(`/api/tasks/${TASK_ID}`) && (init?.method ?? "GET") === "GET",
    ).length).toBeGreaterThan(1));
    expect(deliverBodies).toEqual([{}]);
    expect(screen.queryByTestId("local-delivery-receipt")).not.toBeInTheDocument();
    expect(screen.getByTestId("task-local-delivery-action")).toBeEnabled();
  });

  it("recovers a persisted receipt after an uncertain transport response without repeating delivery", async () => {
    let showEvidence = false;
    const { deliverBodies } = stubHost({
      delivery: () => jsonResponse({ error: "client_transport_timeout" }, 502),
      task: () => taskResponse({
        evidence: showEvidence ? [{
          id: "receipt", category: "LocalDelivery", label: DELIVERED.branch, value: DELIVERED.commit_sha,
          status: "info", detail: JSON.stringify(DELIVERED),
        }] : [],
      }),
    });
    const user = userEvent.setup();
    renderWithProviders(<Harness />);
    await user.click(await screen.findByTestId("task-local-delivery-action"));
    expect(await screen.findByTestId("local-delivery-pending-receipt")).toBeInTheDocument();
    expect(screen.queryByTestId("local-delivery-error")).not.toBeInTheDocument();
    showEvidence = true;
    expect(await screen.findByTestId("local-delivery-manifest-path", {}, { timeout: 6_000 })).toHaveTextContent(DELIVERED.manifest_path);
    expect(deliverBodies).toEqual([{}]);
  }, 10_000);

  it("shows the action only for an eligible registered local task and renders the service receipt", async () => {
    const { deliverBodies } = stubHost({ delivery: () => jsonResponse(DELIVERED) });
    const user = userEvent.setup();
    renderWithProviders(<Harness />);

    const action = await screen.findByTestId("task-local-delivery-action");
    await user.click(action);

    const receipt = await screen.findByTestId("local-delivery-receipt");
    expect(receipt).toHaveAttribute("data-status", "DELIVERED");
    expect(deliverBodies).toEqual([{}]);
    expect(screen.getByTestId("local-delivery-branch")).toHaveTextContent("nerelan/goal-1858-task-local-1858");
    expect(screen.getByTestId("local-delivery-branch")).toHaveTextContent("01234567");
    expect(screen.getByTestId("local-delivery-validation-0")).toHaveTextContent("通过 · npm test");
    expect(screen.getByTestId("local-delivery-patch-path")).toHaveTextContent(DELIVERED.patch_path);
    expect(screen.getByTestId("local-delivery-manifest-path")).toHaveTextContent(DELIVERED.manifest_path);
    expect(screen.getByTestId("local-delivery-open-hint")).toHaveTextContent("在主机的文件管理器或编辑器中打开");
  });

  it("renders a FAILED receipt with the failing validation output", async () => {
    stubHost({ delivery: () => jsonResponse(VALIDATION_FAILED, 409) });
    const user = userEvent.setup();
    renderWithProviders(<Harness />);

    await user.click(await screen.findByTestId("task-local-delivery-action"));
    const receipt = await screen.findByTestId("local-delivery-receipt");
    expect(receipt).toHaveAttribute("data-status", "FAILED");
    expect(receipt).toHaveTextContent("校验命令没有通过");
    expect(screen.getByTestId("local-delivery-validation-0")).toHaveTextContent("失败（退出码 1）");
    expect(screen.getByTestId("local-delivery-validation-0")).toHaveTextContent("1 failing test");
    expect(screen.queryByTestId("local-delivery-branch")).not.toBeInTheDocument();
  });

  it("shows a host refusal as an actionable error", async () => {
    stubHost({ delivery: () => jsonResponse({ error: "task_not_deliverable", status: "RUNNING" }, 409) });
    const user = userEvent.setup();
    renderWithProviders(<Harness />);

    await user.click(await screen.findByTestId("task-local-delivery-action"));
    expect(await screen.findByTestId("local-delivery-error")).toHaveTextContent("只有待审查或已完成的任务可以交付到本地");
  });

  it.each([
    ["a running task", taskResponse({ status: "RUNNING" })],
    ["a fixture review task", taskResponse({ status: "READY_FOR_REVIEW_FIXTURE" })],
    ["an unregistered repository", taskResponse({ repository: "someone/else" })],
    ["a github-mode registration", taskResponse({ repository: "dddd2024/Nerelan" })],
  ])("hides the action for %s", async (_label, task) => {
    const { fetchMock } = stubHost({ task });
    renderWithProviders(<Harness />);
    await screen.findByTestId("task-detail-header");
    await waitFor(() => expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith("/api/projects"))).toBe(true));
    // Let the project list settle into the render before asserting absence.
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.queryByTestId("task-local-delivery")).not.toBeInTheDocument();
  });
});
