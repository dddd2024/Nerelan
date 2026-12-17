import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithProviders } from "./test-utils";
import { GoalReviewEditor } from "@/components/goal-review-editor";
import type { PlatformGoal } from "@/lib/platform-client";
import { GoalComposer } from "@/components/goal-composer";
import { TaskDetail } from "@/components/task-detail";
import { useTask } from "@/hooks/use-task";
import {
  chooseLocalProject,
  fetchProjectCatalog,
  deliverLocalTask,
  fetchRegisteredProjects,
  LocalDeliveryRefusal,
} from "@/lib/project-client";

vi.mock("@/hooks/use-model-access", () => {
  const data = [{ bindingId: "available-opencode", name: "Available model", executorId: "opencode", enabled: true }];
  return { useBindings: () => ({ data, isLoading: false }) };
});

vi.mock("@/hooks/use-repositories", () => ({
  useRepositories: () => ({ data: [], isError: true }),
}));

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
  projects?: Record<string, unknown>;
  choose?: () => Response | Promise<Response>;
}

function stubHost({ task = taskResponse(), delivery, otherTask, projects = PROJECTS, choose }: HostOptions = {}) {
  const deliverBodies: unknown[] = [];
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    if (url.endsWith("/api/projects") && method === "GET") return jsonResponse(projects);
    if (url.endsWith("/api/projects/choose-local") && method === "POST") {
      if (!choose) throw new Error("unexpected picker");
      return choose();
    }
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
  it("keeps the host's goal link for assistant failures without asking for unrelated checks", async () => {
    stubHost({ task: taskResponse({
      status: "FAILED", goal_id: "goal-one", changed_files: [],
      frontend_task: { id: TASK_ID, title: "Update the app", state: "FAILED_TERMINAL",
        nextAction: "Check assistant", blocker: "assistant_model_rejected" },
      functionalValidation: { status: "UNVERIFIED", verified: false },
    }) });
    renderWithProviders(<Harness />);
    expect(await screen.findByRole("link", { name: "查看可用助手" })).toHaveAttribute("href", "/?goal=goal-one");
    expect(screen.getByTestId("task-level-one-meta")).toHaveTextContent("当前账号用不了这个模型");
    expect(screen.queryByText("尚未完成测试")).not.toBeInTheDocument();
  });

  it("shows the saved delivery after reopening the task without sending another request", async () => {
    const { deliverBodies } = stubHost({
      task: taskResponse({
        functionalValidation: { status: "UNVERIFIED", verified: false },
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
    expect(screen.getByTestId("local-save-check")).toHaveTextContent("保存前的项目检查已通过");
    expect(screen.getByText("新功能还需要确认")).toBeVisible();
    expect(screen.getByTestId("functional-next-action")).toHaveTextContent("试用新版本");
    expect(screen.queryByText(/尚未完成测试|功能已验证/)).not.toBeInTheDocument();
    expect(screen.getByTestId("local-delivery-manifest-path").closest("details")).not.toHaveAttribute("open");
    await userEvent.click(screen.getByText("查看保存位置、改动文件和检查记录"));
    expect(screen.getByTestId("local-delivery-manifest-path").closest("details")).toHaveAttribute("open");
    expect(screen.getByTestId("local-delivery-receipt")).toHaveTextContent("src/app.ts");
    expect(deliverBodies).toEqual([]);
  });

  it.each([
    { label: "补丁", kind: "patch", path: DELIVERED.patch_path, rejects: false, message: "已复制补丁路径。" },
    { label: "交付清单", kind: "manifest", path: DELIVERED.manifest_path, rejects: true, message: "无法自动复制交付清单路径，请选中路径手动复制。" },
  ])("reports the clipboard outcome for $kind only after settlement", async ({ label, kind, path, rejects, message }) => {
    const user = userEvent.setup();
    let finish!: () => void;
    const pending = new Promise<void>((resolve, reject) => {
      finish = () => rejects ? reject(new DOMException("fixture clipboard unavailable", "NotAllowedError")) : resolve();
    });
    const write = vi.spyOn(navigator.clipboard, "writeText").mockReturnValueOnce(pending);
    const { fetchMock } = stubHost({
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
    await user.click(await screen.findByText("查看保存位置、改动文件和检查记录"));
    const row = within(screen.getByTestId(`local-delivery-${kind}-path`));
    const button = row.getByRole("button", { name: `复制${label}路径` });
    await user.click(button);
    expect(write).toHaveBeenCalledTimes(1);
    expect(write).toHaveBeenCalledWith(path);
    expect(row.getByRole("status")).toBeEmptyDOMElement();
    expect(button).toHaveFocus();
    await user.click(button);
    expect(write).toHaveBeenCalledTimes(1);
    await act(async () => { finish(); });
    expect(row.getByRole("status")).toHaveTextContent(message);
    expect(row.getByText(path)).toHaveClass("select-text");
    expect(button).toHaveFocus();
    expect(fetchMock.mock.calls.filter(([, init]) => !["GET", "HEAD"].includes(init?.method ?? "GET"))).toEqual([]);
  });

  it.each(["task", "receipt"] as const)("does not carry settled or pending clipboard feedback to another %s with identical paths", async (change) => {
    const otherId = "task-local-copy-next";
    const otherCommit = "1".repeat(40);
    const savedTask = (id: string, commit: string) => taskResponse({
      id,
      frontend_task: { id, title: "Copy receipt paths", state: "READY_FOR_HUMAN", executor: "opencode" },
      evidence: [{
        id: "local-delivery-proof",
        category: "LocalDelivery",
        label: DELIVERED.branch,
        value: commit,
        status: "info",
        detail: JSON.stringify({ ...DELIVERED, task_id: id, commit_sha: commit }),
      }],
    });
    let firstTask = savedTask(TASK_ID, DELIVERED.commit_sha);
    const { fetchMock } = stubHost({ task: () => firstTask, otherTask: savedTask(otherId, otherCommit) });
    const user = userEvent.setup();
    let finishA!: () => void;
    let finishB!: () => void;
    const write = vi.spyOn(navigator.clipboard, "writeText")
      .mockResolvedValueOnce(undefined)
      .mockReturnValueOnce(new Promise<void>((resolve) => { finishA = resolve; }))
      .mockReturnValueOnce(new Promise<void>((resolve) => { finishB = resolve; }));

    function BothReceipts({ showOther }: { showOther: boolean }) {
      const first = useTask(TASK_ID);
      const second = useTask(otherId);
      if (!first.data || !second.data) return null;
      return <>
        <button type="button" onClick={() => void first.refetch()}>Refresh test receipt</button>
        <TaskDetail task={showOther ? second.data : first.data} isLoading={false} isError={false} error={null} />
      </>;
    }

    const { rerender } = renderWithProviders(<BothReceipts showOther={false} />);
    const openDetails = async () => {
      const summary = await screen.findByText("查看保存位置、改动文件和检查记录");
      if (!summary.closest("details")?.open) await user.click(summary);
    };
    const patch = () => within(screen.getByTestId("local-delivery-patch-path"));
    const manifest = () => within(screen.getByTestId("local-delivery-manifest-path"));

    await openDetails();
    await user.click(manifest().getByRole("button", { name: "复制交付清单路径" }));
    await waitFor(() => expect(manifest().getByRole("status")).toHaveTextContent("已复制交付清单路径。"));
    await user.click(patch().getByRole("button", { name: "复制补丁路径" }));
    expect(patch().getByRole("status")).toBeEmptyDOMElement();

    if (change === "task") {
      rerender(<BothReceipts showOther />);
    } else {
      firstTask = savedTask(TASK_ID, otherCommit);
      await user.click(screen.getByRole("button", { name: "Refresh test receipt" }));
    }
    await waitFor(() => expect(screen.getByTestId("local-delivery-branch")).toHaveTextContent(otherCommit.slice(0, 8)));
    await openDetails();
    expect(patch().getByText(DELIVERED.patch_path)).toBeVisible();
    expect(manifest().getByText(DELIVERED.manifest_path)).toBeVisible();
    expect(manifest().getByRole("status")).toBeEmptyDOMElement();
    const buttonB = patch().getByRole("button", { name: "复制补丁路径" });
    await user.click(buttonB);
    expect(write.mock.calls).toEqual([[DELIVERED.manifest_path], [DELIVERED.patch_path], [DELIVERED.patch_path]]);
    await act(async () => { finishA(); });
    expect(patch().getByRole("status")).toBeEmptyDOMElement();
    expect(buttonB).toHaveFocus();
    await act(async () => { finishB(); });
    expect(patch().getByRole("status")).toHaveTextContent("已复制补丁路径。");
    expect(buttonB).toHaveFocus();
    expect(fetchMock.mock.calls.filter(([, init]) => !["GET", "HEAD"].includes(init?.method ?? "GET"))).toEqual([]);
  });

  it("takes out either saved version via the desktop without repeating delivery or sending paths", async () => {
    const { deliverBodies, fetchMock } = stubHost({ projects: { ...PROJECTS, can_choose_local: true },
      task: taskResponse({ evidence: [{ id: "receipt", category: "LocalDelivery", label: DELIVERED.branch,
        value: DELIVERED.commit_sha, status: "info", detail: JSON.stringify(DELIVERED) }] }) });
    renderWithProviders(<Harness />);
    const take = await screen.findByRole("button", { name: "取出新版" });
    const original = screen.getByRole("button", { name: "取回改动前的版本" });
    const user = userEvent.setup();
    const chosen = { task_id: TASK_ID, commit_sha: DELIVERED.commit_sha, folder: "D:/result/新版",
      opened: true, launcher: "核对提交包.pyw", version: "saved" };
    fetchMock.mockResolvedValueOnce(jsonResponse(chosen));
    await user.click(take);
    expect(await screen.findByText(/双击「核对提交包.pyw」/)).toBeVisible();
    fetchMock.mockResolvedValueOnce(jsonResponse({ ...chosen, version: "original", opened: false,
      folder: "D:/result/原版", commit_sha: "9".repeat(40), launcher: "" }));
    await user.click(original);
    expect(await screen.findByText(/原版已取出，请打开文件夹/)).toBeVisible();
    const bodies = fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/export-local"))
      .map(([, init]) => JSON.parse(String(init?.body)));
    expect(bodies).toEqual([{ version: "saved" }, { version: "original" }]);
    fetchMock.mockResolvedValueOnce(jsonResponse({ ...chosen, version: "try" }));
    await user.click(screen.getByRole("button", { name: "打开试用" }));
    expect(await screen.findByText(/已启动「核对提交包.pyw」/)).toBeVisible();
    const trial = fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/export-local")).at(-1);
    expect(JSON.parse(String(trial?.[1]?.body))).toEqual({ version: "try" });
    expect(deliverBodies).toEqual([]);
    fetchMock.mockResolvedValueOnce(jsonResponse({ error: "local_version_exists" }, 409));
    await user.click(take);
    expect(await screen.findByText(/同名文件夹/)).toBeVisible();
    fetchMock.mockResolvedValueOnce(jsonResponse({ cancelled: true }));
    await user.click(original);
    expect(await screen.findByText(/不会覆盖原文件/)).toBeVisible();
    expect(screen.queryByText(/同名文件夹/)).toBeNull();
  });

  it("keeps failures and untested items distinct after reopening the offline task", async () => {
    const trials = [
      { state: "passed", name: "打开网页", detail: "已打开" },
      { state: "failed", name: "分行文字", detail: "拆行仍然误报。" },
      { state: "untested", name: "文件导入", detail: "没有可用的文件按钮。" },
    ];
    stubHost({
      projects: { can_choose_local: true, projects: [{ ...PROJECTS.projects[0], validation_profile: "offline_html" }] },
      task: taskResponse({ evidence: [{ category: "ValidationCommand", detail: JSON.stringify({ returncode: 1, trials }) }] }),
    });
    renderWithProviders(<Harness />);
    expect(await screen.findByRole("region", { name: "自动试用结果" })).toBeVisible();
    expect(screen.getByText("通过 1 项")).toBeVisible();
    expect(screen.getByText("有问题 1 项")).toBeVisible();
    expect(screen.getByText("未测 1 项")).toBeVisible();
    expect(screen.getByText(/拆行仍然误报/)).toBeVisible();
    expect(screen.getByText(/没有可用的文件按钮/)).toBeVisible();
    expect(screen.queryByRole("button", { name: "取出新版" })).toBeNull();
    await userEvent.setup().click(screen.getByText("查看通过的项目"));
    expect(screen.getByText("打开网页")).toBeVisible();
  });

  it("trials the saved web tool and reuses the version editor without an empty original", async () => {
    const { fetchMock, deliverBodies } = stubHost({
      projects: { can_choose_local: true, projects: [{ ...PROJECTS.projects[0], validation_profile: "offline_html" }] },
      task: taskResponse({ executor_kind: "codex", binding_ref: "native",
        frontend_task: { id: TASK_ID, title: "Tool", state: "READY_FOR_HUMAN", executor: "codex" },
        evidence: [{ id: "receipt", category: "LocalDelivery", label: DELIVERED.branch, value: DELIVERED.commit_sha,
          status: "info", detail: JSON.stringify({ ...DELIVERED, first_version: true }) }] }),
    });
    const user = userEvent.setup();
    renderWithProviders(<Harness />);
    const preview = await screen.findByRole("button", { name: "打开试用" });
    expect(screen.queryByText("取回改动前的版本")).toBeNull();
    fetchMock.mockResolvedValueOnce(jsonResponse({ task_id: TASK_ID, opened: true, commit_sha: DELIVERED.commit_sha }));
    await user.click(preview);
    expect(await screen.findByText(/独立的离线窗口/)).toBeVisible();
    await user.click(screen.getByRole("button", { name: "在这个版本上继续改" }));
    expect(screen.getByLabelText("接下来想怎么改？")).toBeVisible();
    const posts = fetchMock.mock.calls.filter(([, init]) => init?.method === "POST");
    expect(posts.map(([url]) => new URL(String(url)).pathname)).toEqual(["/api/tasks/" + TASK_ID + "/preview-local"]);
    expect(JSON.parse(String(posts[0][1]?.body))).toEqual({});
    expect(deliverBodies).toEqual([]);
  });

  it("does not infer passing checks from a saved version or hide a failed functional check", async () => {
    const receipt = { ...DELIVERED, validations: [] };
    stubHost({ task: taskResponse({
      functionalValidation: { status: "FAILED", verified: false },
      evidence: [{
        id: "receipt", category: "LocalDelivery", label: receipt.branch, value: receipt.commit_sha,
        status: "info", detail: JSON.stringify(receipt),
      }],
    }) });
    renderWithProviders(<Harness />);
    expect(await screen.findByTestId("local-save-check")).toHaveTextContent("没有项目检查结果");
    expect(screen.queryByText(/项目检查已通过|新功能还需要确认/)).not.toBeInTheDocument();
    expect(screen.getByText("测试未通过")).toBeVisible();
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
    expect(screen.getByTestId("local-delivery-validation-0")).toHaveTextContent("ok");
    expect(screen.getByTestId("local-delivery-patch-path")).toHaveTextContent(DELIVERED.patch_path);
    expect(screen.getByTestId("local-delivery-manifest-path")).toHaveTextContent(DELIVERED.manifest_path);
    expect(screen.getByTestId("local-delivery-open-hint")).toHaveTextContent("在这台电脑的文件管理器或编辑器中打开");
  });

  it("renders a FAILED receipt with the failing validation output", async () => {
    stubHost({
      task: taskResponse({ functionalValidation: { status: "UNVERIFIED", verified: false } }),
      delivery: () => jsonResponse(VALIDATION_FAILED, 409),
    });
    const user = userEvent.setup();
    renderWithProviders(<Harness />);

    await user.click(await screen.findByTestId("task-local-delivery-action"));
    const receipt = await screen.findByTestId("local-delivery-receipt");
    expect(receipt).toHaveAttribute("data-status", "FAILED");
    expect(receipt.querySelector("details")).toHaveAttribute("open");
    expect(screen.queryByTestId("local-save-check")).not.toBeInTheDocument();
    expect(receipt).toHaveTextContent("项目检查没有通过，未保存新版本");
    expect(screen.getByTestId("functional-next-action")).toHaveTextContent("确认保存成功后，再试用新版本");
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

const CHOSEN = {
  project: { repository: "LocalOwner/ExactName", repo_dir: "D:/work/chosen", mode: "local", default_branch: "main" },
  validation_label: "npm test",
};

describe("local project picker", () => {
  it.each([undefined, false, "true", true])("requires boolean capability %s", async (capability) => {
    stubHost({ projects: { ...PROJECTS, can_choose_local: capability } });
    expect((await fetchProjectCatalog()).canChooseLocal).toBe(capability === true);
  });

  it.each([{}, { can_choose_local: false }, { can_choose_local: "true" }])("hides unavailable capability %j", async (capability) => {
    const { fetchMock } = stubHost({ projects: { projects: [], ...capability } });
    renderWithProviders(<GoalComposer busy={false} onSubmit={vi.fn()} />);
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    expect(screen.queryByRole("button", { name: "选择本地项目" })).not.toBeInTheDocument();
  });

  it("keeps mock mode offline and without picker capability", async () => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "");
    const { fetchMock } = stubHost();
    expect(await fetchProjectCatalog()).toEqual({ projects: [], canChooseLocal: false });
    await expect(chooseLocalProject()).rejects.toThrow("系统项目选择窗口不可用");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("hides the picker in compact mode even when available", async () => {
    stubHost({ projects: { ...PROJECTS, can_choose_local: true } });
    renderWithProviders(<GoalComposer compact busy={false} onSubmit={vi.fn()} />);
    await screen.findByTestId("goal-composer-projects");
    expect(screen.queryByRole("button", { name: "选择本地项目" })).not.toBeInTheDocument();
  });

  it("posts only {}, prevents duplicate operations and selects the exact identity without submitting", async () => {
    let finish!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => { finish = resolve; });
    const projects = { ...PROJECTS, can_choose_local: true };
    const { fetchMock } = stubHost({ projects, choose: () => pending });
    const onSubmit = vi.fn(async () => {});
    const onConfigurationReady = vi.fn();
    const goal: PlatformGoal = {
      id: "goal-chosen", title: "Chosen project", objective: "Keep the objective", repository: CHOSEN.project.repository,
      status: "DRAFT", revision: 1, spec_markdown: "", plan_markdown: "", tasks: [], acceptance_criteria: [],
      artifact_digest: "", executor_kind: "opencode", orchestration_mode: "agent_team", binding_ref: "",
      task_links: [], window_id: "", created_at: "now", updated_at: "now",
    };
    const user = userEvent.setup();
    renderWithProviders(<>
      <GoalComposer busy={false} onSubmit={onSubmit} />
      <GoalReviewEditor goal={goal} busy={false} onEditingChange={vi.fn()}
        onConfigurationReady={onConfigurationReady} onSaveConfiguration={vi.fn()} onSavePlan={vi.fn()} />
    </>);
    await user.type(screen.getByLabelText("描述最终目标"), "保留用户输入的项目需求");
    const button = await screen.findByRole("button", { name: "选择本地项目" });
    await user.dblClick(button);
    expect(button).toBeDisabled();
    expect(screen.getByRole("status")).toHaveTextContent("请在系统窗口选择");
    expect(screen.getByLabelText("创建并审阅目标")).toBeDisabled();
    const registered = { ...CHOSEN.project, validation_commands: [], validation_label: CHOSEN.validation_label };
    projects.projects = [...PROJECTS.projects, registered];
    finish(jsonResponse(CHOSEN));
    await waitFor(() => expect(screen.getByLabelText("仓库")).toHaveValue(CHOSEN.project.repository));
    expect(screen.getByLabelText("描述最终目标")).toHaveValue("保留用户输入的项目需求");
    expect(screen.getByTestId("goal-composer-local-project")).toHaveTextContent(CHOSEN.project.repo_dir);
    expect(screen.getByTestId("goal-composer-local-project")).toHaveTextContent(CHOSEN.validation_label);
    expect(screen.getByTestId("goal-composer-projects").querySelectorAll("option")).toHaveLength(2);
    const calls = fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/choose-local"));
    expect(calls).toHaveLength(1);
    expect(calls[0][1]).toEqual({ method: "POST", headers: { Accept: "application/json", "Content-Type": "application/json" }, body: "{}" });
    expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/api/projects")).length).toBeGreaterThan(1);
    expect(onSubmit).not.toHaveBeenCalled();
    await waitFor(() => expect(onConfigurationReady).toHaveBeenLastCalledWith(true, ""));
    await user.click(screen.getByLabelText("创建并审阅目标"));
    expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({ repository: CHOSEN.project.repository, objective: "保留用户输入的项目需求" }));
  });

  it("never writes a late selection from an unmounted composer over a newer draft", async () => {
    let finish!: (response: Response) => void;
    const delayed = new Promise<Response>((resolve) => { finish = resolve; });
    const projects = { ...PROJECTS, can_choose_local: true };
    const { fetchMock } = stubHost({ projects, choose: () => jsonResponse(CHOSEN) });
    const user = userEvent.setup();
    const composer = (id: number) => <GoalComposer key={id} busy={false} onSubmit={vi.fn()} />;
    const view = renderWithProviders(composer(1));
    const choose = await screen.findByRole("button", { name: "选择本地项目" });
    await user.type(screen.getByLabelText("描述最终目标"), "旧草稿");
    fetchMock.mockImplementationOnce(async () => jsonResponse(CHOSEN))
      .mockImplementationOnce(async () => delayed);
    await user.click(choose);
    await waitFor(() => expect(fetchMock.mock.calls.filter(([u]) => String(u).endsWith("/api/projects"))).toHaveLength(2));
    view.rerender(composer(2));
    await user.clear(screen.getByLabelText("描述最终目标"));
    await user.type(screen.getByLabelText("描述最终目标"), "新的任务草稿");
    await user.clear(screen.getByLabelText("仓库"));
    await user.type(screen.getByLabelText("仓库"), LOCAL_REPO);
    await act(async () => {
      finish(jsonResponse({ ...projects, projects: [...PROJECTS.projects, CHOSEN.project] }));
      await delayed;
    });
    await waitFor(() => expect(screen.getByTestId("goal-composer-projects").querySelectorAll("option")).toHaveLength(2));
    view.rerender(composer(3));
    expect(screen.getByLabelText("描述最终目标")).toHaveValue("新的任务草稿");
    expect(screen.getByLabelText("仓库")).toHaveValue(LOCAL_REPO);
  });

  it("leaves the persisted draft unchanged on cancellation", async () => {
    stubHost({ projects: { ...PROJECTS, can_choose_local: true }, choose: () => jsonResponse({ project: null }) });
    const user = userEvent.setup();
    renderWithProviders(<GoalComposer busy={false} onSubmit={vi.fn()} />);
    await user.type(screen.getByLabelText("描述最终目标"), "取消后仍保留这个需求");
    const before = window.sessionStorage.getItem("nerelan.goal-composer.draft.v1");
    await user.click(await screen.findByRole("button", { name: "选择本地项目" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "选择本地项目" })).toBeEnabled());
    expect(window.sessionStorage.getItem("nerelan.goal-composer.draft.v1")).toBe(before);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it.each([
    ["project_picker_unavailable", "系统项目选择窗口不可用"],
    ["project_picker_busy", "已有项目选择窗口打开"],
    ["project_picker_timeout", "项目选择已超时"],
    ["repository_workspace_invalid", "可用的 Git 项目"],
    ["project_workspace_conflict", "已有登记冲突"],
    ["local_project_head_required", "尚无提交"],
    ["project_validation_unavailable", "验证配置"],
    ["unknown_error", "检查主机状态后重试"],
  ])("shows actionable %s without changing the draft", async (error, message) => {
    stubHost({ projects: { ...PROJECTS, can_choose_local: true }, choose: () => jsonResponse({ error }, 409) });
    const user = userEvent.setup();
    renderWithProviders(<GoalComposer busy={false} onSubmit={vi.fn()} />);
    await user.type(screen.getByLabelText("描述最终目标"), "错误后保留用户需求");
    const before = window.sessionStorage.getItem("nerelan.goal-composer.draft.v1");
    await user.click(await screen.findByRole("button", { name: "选择本地项目" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(window.sessionStorage.getItem("nerelan.goal-composer.draft.v1")).toBe(before);
  });

  it.each([
    {}, { project: [] }, { ...CHOSEN, validation_label: undefined },
    { ...CHOSEN, project: { ...CHOSEN.project, mode: "github" } },
    { ...CHOSEN, project: { ...CHOSEN.project, repository: "invalid" } },
    { ...CHOSEN, project: { ...CHOSEN.project, repo_dir: "" } },
    { ...CHOSEN, project: { ...CHOSEN.project, default_branch: "" } },
  ])("rejects malformed success %j", async (payload) => {
    stubHost({ choose: () => jsonResponse(payload) });
    await expect(chooseLocalProject()).rejects.toThrow("主机返回的项目无效");
  });

  it("reports a transport failure with a retry instruction", async () => {
    stubHost({ choose: () => { throw new TypeError("network"); } });
    await expect(chooseLocalProject()).rejects.toThrow("检查桌面服务后重试");
  });
});
