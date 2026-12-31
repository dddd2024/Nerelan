import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { GoalComposer } from "@/components/goal-composer";
import { renderWithProviders } from "./test-utils";

const status = { codex: "managed_login_ready" };
const folder = { repository: "local/report-1", repo_dir: "D:/class/report", mode: "local", default_branch: "main" };
const other = { ...folder, repository: "local/report-2", repo_dir: "D:/second/report" };
const app = { ...folder, repository: "local/nerelan-app-test", validation_profile: "offline_html" };
const reply = (project: typeof folder | typeof app = app) => Response.json({ project, validation_label: "离线网页" });
const posts: { path: string; body: unknown }[] = [];
function host(
  create: () => Response | Promise<Response> = reply,
  choose: () => Response | Promise<Response> = () => Response.json({ error: "project_picker_timeout" }, { status: 409 }),
) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input)).pathname;
    if (init?.method === "POST") {
      posts.push({ path, body: JSON.parse(String(init.body)) });
      if (path === "/api/projects/create-app") return create();
      if (path === "/api/projects/choose-local") return choose();
      throw new Error("unexpected write");
    }
    if (path === "/api/projects") return Response.json({ projects: [folder, other, app], can_choose_local: true });
    return Response.json([]);
  }));
}
beforeEach(() => {
  posts.length = 0;
  sessionStorage.clear();
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
});
afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  sessionStorage.clear();
});
const draft = (submit = vi.fn(), assistants = status) =>
  <GoalComposer busy={false} assistantStatus={assistants} onSubmit={submit}
    renderSubmissionError={error => <div role="alert">{error.message}</div>} />;
const objective = () => screen.getByLabelText("描述最终目标");
const start = () => screen.getByRole("button", { name: /^开始，/ });
const target = () => screen.findByRole("combobox", { name: "切换已有项目" });

it("keeps the request and exact folder when changing modes, including equal folder names", async () => {
  host();
  const user = userEvent.setup();
  const submit = vi.fn();
  renderWithProviders(draft(submit));
  const list = await screen.findByRole("combobox", { name: "切换已有项目" });
  expect(screen.getByRole("option", { name: /second/ })).toHaveValue(other.repository);
  expect(screen.queryByRole("option", { name: /nerelan-app/ })).toBeNull();
  await user.selectOptions(list, other.repository);
  await user.type(objective(), "保留我的输入");
  await user.selectOptions(await target(), "");
  expect(screen.queryByRole("button", { name: "选择本地项目" })).toBeNull();
  await user.selectOptions(await target(), other.repository);
  expect(objective()).toHaveValue("保留我的输入");
  expect(list).toHaveDisplayValue(other.repo_dir);
  expect(posts).toEqual([]);
  await user.click(start());
  expect(submit).toHaveBeenCalledWith(expect.objectContaining({ repository: other.repository }));
});

it("does not create anything until Start, then uses one host-owned offline project even on double click", async () => {
  let finish!: (r: Response) => void;
  const pending = new Promise<Response>(resolve => { finish = resolve; });
  host(() => pending);
  const user = userEvent.setup();
  const submit = vi.fn();
  const first = renderWithProviders(draft(submit));
  await user.selectOptions(await target(), "");
  await user.type(objective(), "检查同名文件");
  first.unmount();
  renderWithProviders(draft(submit));
  expect(await target()).toHaveValue("");
  expect(posts).toEqual([]);
  await user.dblClick(start());
  expect(start()).toBeDisabled();
  expect(submit).not.toHaveBeenCalled();
  expect(posts).toEqual([{ path: "/api/projects/create-app", body: { operation_id: expect.any(String) } }]);
  await act(async () => finish(reply()));
  await waitFor(() => expect(submit).toHaveBeenCalledOnce());
  expect(submit).toHaveBeenCalledWith(expect.objectContaining({
    repository: app.repository, executorKind: "codex", objective: "检查同名文件",
    operationId: (posts[0].body as { operation_id: string }).operation_id,
  }));
});

it("never falls back to the previous folder or a team on a failed or invalid creation", async () => {
  host(vi.fn().mockRejectedValueOnce(new TypeError("lost")).mockImplementationOnce(() => reply(folder)).mockImplementation(reply));
  const user = userEvent.setup();
  const submit = vi.fn();
  renderWithProviders(draft(submit));
  await user.selectOptions(await target(), "");
  await user.type(objective(), "新建页");
  await user.click(start());
  await screen.findByRole("alert");
  await user.click(start());
  await screen.findByRole("alert");
  expect(submit).not.toHaveBeenCalled();
  expect(objective()).toHaveValue("新建页");
  await user.click(start());
  await waitFor(() => expect(submit).toHaveBeenCalledOnce());
  expect(posts).toHaveLength(3);
  expect(posts[1]).toEqual(posts[0]);
  expect(posts[2]).toEqual(posts[0]);
});

it("a pending project receipt cannot start work after leaving the composer", async () => {
  let finish!: (r: Response) => void;
  const pending = new Promise<Response>(resolve => { finish = resolve; });
  host(() => pending);
  const user = userEvent.setup();
  const submit = vi.fn();
  const first = renderWithProviders(draft(submit));
  await user.selectOptions(await target(), "");
  await user.type(objective(), "保留我");
  await user.click(start());
  await waitFor(() => expect(posts).toHaveLength(1));
  first.unmount();
  renderWithProviders(draft(submit));
  await act(async () => finish(reply()));
  await waitFor(() => expect(start()).toBeEnabled());
  expect(objective()).toHaveValue("保留我");
  expect(submit).not.toHaveBeenCalled();
});

it("blocks Enter on a failed folder switch until the previous target is acknowledged", async () => {
  host();
  const user = userEvent.setup();
  const submit = vi.fn();
  renderWithProviders(draft(submit));
  await user.selectOptions(await screen.findByRole("combobox", { name: "切换已有项目" }), folder.repository);
  await user.type(objective(), "这份需求写给新文件夹");
  await user.click(screen.getByRole("button", { name: "选择本地项目" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("超时");
  expect(start()).toBeDisabled();
  await user.type(objective(), "{Enter}");
  expect(submit).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "仍用原项目" }));
  await user.click(start());
  expect(submit).toHaveBeenCalledWith(expect.objectContaining({ repository: folder.repository }));
});

it("does not dispatch a restored offline draft while the desktop assistant is unavailable", async () => {
  host();
  const user = userEvent.setup();
  const submit = vi.fn();
  const first = renderWithProviders(draft(submit));
  await user.selectOptions(await target(), "");
  await user.type(objective(), "保留这份草稿");
  first.unmount();
  renderWithProviders(draft(submit, { codex: "managed_login_unavailable" }));
  expect(await target()).toHaveValue("");
  expect(start()).toBeDisabled();
  await user.type(objective(), "{Enter}");
  expect(posts).toEqual([]);
  expect(submit).not.toHaveBeenCalled();
});

it.each(["remount", "switch modes", "cancel retry", "leave pending"])(
  "guards the previous folder until acknowledged after %s", async transition => {
    let finish!: (reply: Response) => void;
    const pending = new Promise<Response>(resolve => { finish = resolve; });
    const cancelled = () => Response.json({ project: null });
    const choose = vi.fn().mockImplementationOnce(() => transition === "leave pending"
      ? pending : Response.json({ error: "project_picker_timeout" }, { status: 409 })).mockImplementation(cancelled);
    host(reply, choose);
    const user = userEvent.setup();
    const submit = vi.fn();
    const first = renderWithProviders(draft(submit));
    await user.selectOptions(await screen.findByLabelText("切换已有项目"), folder.repository);
    await user.type(objective(), "这份需求写给新文件夹");
    await user.click(screen.getByRole("button", { name: "选择本地项目" }));
    if (transition !== "leave pending") await screen.findByRole("alert");
    if (transition === "switch modes") {
      await user.selectOptions(await target(), "");
      await user.selectOptions(await target(), folder.repository);
    } else if (transition === "cancel retry") {
      await user.click(screen.getByRole("button", { name: "选择本地项目" }));
      await waitFor(() => expect(choose).toHaveBeenCalledTimes(2));
    } else {
      first.unmount();
      renderWithProviders(draft(submit));
      await screen.findByLabelText("切换已有项目");
      if (transition === "leave pending") {
        await user.type(objective(), "{Enter}");
        expect(submit).not.toHaveBeenCalled();
        expect(start()).toBeDisabled();
        await act(async () => finish(reply(other)));
      }
    }
    await user.type(objective(), "{Enter}");
    expect(submit).not.toHaveBeenCalled();
    expect(start()).toBeDisabled();
    expect(objective()).toHaveValue("这份需求写给新文件夹");
    await user.click(screen.getByRole("button", { name: "仍用原项目" }));
    await user.click(start());
    expect(submit).toHaveBeenCalledWith(expect.objectContaining({ repository: folder.repository }));
  },
);

it("allows a normal cancellation and clears a failed choice after a confirmed replacement", async () => {
  const choose = vi.fn().mockImplementationOnce(() => Response.json({ project: null }))
    .mockImplementationOnce(() => Response.json({ error: "project_picker_timeout" }, { status: 409 }))
    .mockImplementationOnce(() => reply(other));
  host(reply, choose);
  const user = userEvent.setup();
  const submit = vi.fn();
  const first = renderWithProviders(draft(submit));
  await user.type(objective(), "确认目标后保留文字");
  const openFolder = await screen.findByRole("button", { name: "选择本地项目" });
  await user.click(openFolder);
  await waitFor(() => expect(start()).toBeEnabled());
  await user.click(openFolder);
  await screen.findByRole("alert");
  await user.click(openFolder);
  await waitFor(() => expect(screen.getByLabelText("切换已有项目")).toHaveDisplayValue(other.repo_dir));
  first.unmount();
  renderWithProviders(draft(submit));
  await screen.findByLabelText("切换已有项目");
  await user.click(start());
  expect(submit).toHaveBeenCalledWith(expect.objectContaining({ repository: other.repository }));
});

it("keeps Ctrl+S distinct from Enter, including a pending save and a lost receipt", async () => {
  host();
  const user = userEvent.setup();
  const launch = vi.fn();
  let fail!: (e: Error) => void;
  const pending = new Promise<never>((_, reject) => { fail = reject; });
  const save = vi.fn().mockImplementationOnce(() => pending).mockResolvedValue({ id: "g1", review: true });
  renderWithProviders(<GoalComposer busy={false} assistantStatus={status} onSubmit={launch} onSaveDraft={save}
    renderSubmissionError={error => <div role="alert">{error.message}</div>} />);
  await user.selectOptions(await screen.findByRole("combobox", { name: "切换已有项目" }), folder.repository);
  await user.type(objective(), "对照清单");
  await user.keyboard("{Control>}s{/Control}{Enter}{Control>}s{/Control}");
  expect(save).toHaveBeenCalledOnce();
  expect(launch).not.toHaveBeenCalled();
  await act(async () => fail(new Error("没有回执")));
  expect(await screen.findByRole("alert")).toHaveTextContent("没有回执");
  expect(objective()).toHaveValue("对照清单");
  await user.click(screen.getByRole("button", { name: "存草稿" }));
  expect(save).toHaveBeenCalledTimes(2);
  expect(save.mock.calls[1][0]).toEqual(save.mock.calls[0][0]);
  expect(save.mock.calls[1][0]).toMatchObject({ repository: folder.repository, objective: "对照清单" });
  expect(launch).not.toHaveBeenCalled();
  await user.type(objective(), "新请求{Enter}");
  expect(launch).toHaveBeenCalledOnce();
  expect(launch.mock.calls[0][0].operationId).not.toBe(save.mock.calls[0][0].operationId);
});

it("shows a disk hold only while starting, never while editing or saving a draft", async () => {
  host();
  const user = userEvent.setup();
  const startGoal = vi.fn();
  const hold = "磁盘空间不足，暂停启动新任务";
  let finish!: () => void;
  const pending = new Promise<void>(resolve => { finish = resolve; });
  const save = vi.fn(async () => { await pending; return { id: "draft", review: true }; });
  const composer = (busy: boolean) => <GoalComposer busy={busy} assistantStatus={status}
    onSubmit={startGoal} onSaveDraft={save} launchHold={hold} />;
  const view = renderWithProviders(composer(false));
  await user.type(objective(), "保存需求");
  expect(screen.queryByText(hold)).toBeNull();
  await user.click(await screen.findByRole("button", { name: "存草稿" }));
  expect(save).toHaveBeenCalledOnce();
  view.rerender(composer(true));
  expect(screen.queryByText(hold)).toBeNull();
  expect(startGoal).not.toHaveBeenCalled();
  await act(async () => finish());
  view.rerender(composer(false));
  await user.type(objective(), "启动需求");
  await user.click(start());
  expect(startGoal).toHaveBeenCalledOnce();
  view.rerender(composer(true));
  expect(screen.getByText(hold)).toBeVisible();
});
