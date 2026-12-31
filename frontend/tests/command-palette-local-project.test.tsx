import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithProviders } from "./test-utils";
import { useLocation } from "react-router";
import { ConversationPanel } from "@/components/conversation-panel";
import * as projectClient from "@/lib/project-client";

beforeEach(() => { window.sessionStorage.clear(); });
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllEnvs(); vi.unstubAllGlobals(); window.sessionStorage.clear(); });

describe("#2168 isolated original test", () => {
  it("#2168 includes matching local projects in global search", async () => {
    vi.spyOn(projectClient, "fetchProjectCatalog").mockResolvedValue({
      canChooseLocal: true,
      projects: [
        {
          repository: "local/software-dev",
          repoDir: "F:\\Projects\\软件开发",
          mode: "local",
        } as unknown as projectClient.RegisteredProject,
        {
          repository: "local/projects-root",
          repoDir: "F:\\Projects",
          mode: "local",
        } as unknown as projectClient.RegisteredProject,
      ],
    });
    const user = userEvent.setup();
    renderWithProviders(<ConversationPanel open onClose={vi.fn()} />);

    const input = await screen.findByTestId("task-search-input");
    await user.type(input, "软件开发");
    const group = await screen.findByTestId("conversation-panel-projects");
    expect(within(group).getByText("软件开发")).toBeInTheDocument();
    expect(screen.queryByTestId("conversation-panel-empty")).not.toBeInTheDocument();
  });

});


function CurrentLocation() {
  const { pathname, search } = useLocation();
  return <output data-testid="current-route">{pathname}{search}</output>;
}

const projects = [
  {repository: "local/a&1", repoDir: "F:\\Alpha\\Same", mode: "local", defaultBranch: "main"},
  {repository: "local/b", repoDir: "F:\\Beta\\Same", mode: "local", defaultBranch: "main"},
  {repository: "remote/same", repoDir: "F:\\Other\\Same", mode: "remote", defaultBranch: "main"},
];
it("keeps duplicate local names distinct, matches paths and navigates exact identities", async () => {
  vi.spyOn(projectClient, "fetchProjectCatalog").mockResolvedValue({canChooseLocal: true, projects});
  const user = userEvent.setup();
  const close = vi.fn();
  renderWithProviders(<><ConversationPanel open onClose={close}/><CurrentLocation/></>);
  const input = screen.getByTestId("task-search-input");
  await user.type(input, "Same");
  const group = await screen.findByTestId("conversation-panel-projects");
  expect(within(group).getAllByText("Same")).toHaveLength(2);
  expect(within(group).getByText(projects[0].repoDir)).toBeVisible();
  expect(within(group).getByText(projects[1].repoDir)).toBeVisible();
  expect(screen.queryByTestId("conversation-project-remote/same")).not.toBeInTheDocument();
  expect(within(screen.getByRole("dialog",{name:"命令面板"})).getByRole("status")).toHaveTextContent("显示 2 项结果");
  await user.clear(input);
  await user.type(input, "Alpha");
  await user.keyboard("{Enter}");
  expect(screen.getByTestId("current-route")).toHaveTextContent("/tasks?repository=local%2Fa%261");
  await user.clear(input);
  await user.type(input, "Beta");
  await user.click(screen.getByTestId("conversation-project-local/b"));
  expect(screen.getByTestId("current-route")).toHaveTextContent("/tasks?repository=local%2Fb");
  expect(close).toHaveBeenCalledTimes(2);
});

it("does not claim zero matches when the catalog is pending then fails", async () => {
  let reject!: (reason: Error) => void;
  vi.spyOn(projectClient, "fetchProjectCatalog").mockReturnValue(new Promise((_,r) => {reject = r;}));
  const user = userEvent.setup();
  renderWithProviders(<ConversationPanel open onClose={vi.fn()}/>);
  await user.type(screen.getByTestId("task-search-input"), "ZXYZ");
  expect(screen.getByText("正在加载项目…")).toBeVisible();
  expect(screen.queryByTestId("conversation-panel-empty")).not.toBeInTheDocument();
  await act(async () => {reject(new Error("fixture failure"));});
  expect(await screen.findByText("无法加载项目列表。")).toBeVisible();
  expect(screen.getByRole("status")).toHaveTextContent("结果不完整");
  expect(screen.queryByTestId("conversation-panel-empty")).not.toBeInTheDocument();
});

it("excludes unused offline workspaces before limiting recent projects or searching paths", async () => {
  const hidden = Array.from({ length: 9 }, (_, i) => ({
    ...projects[0], offlineApp: true, appTitle: "", repository: `local/internal${i}`, repoDir: `D:/internal${i}`,
  }));
  vi.spyOn(projectClient, "fetchProjectCatalog").mockResolvedValue({
    canChooseLocal: false,
    projects: [...hidden, { ...projects[1], offlineApp: true, appTitle: "账单比较", hasWorkHistory: true }],
  });
  const user = userEvent.setup();
  renderWithProviders(<ConversationPanel open onClose={vi.fn()} />);
  const group = await screen.findByTestId("conversation-panel-projects");
  expect(within(group).getByText("账单比较")).toBeVisible();
  expect(group).not.toHaveTextContent("internal");
  await user.type(screen.getByTestId("task-search-input"), "internal");
  expect(screen.queryByTestId("conversation-panel-projects")).not.toBeInTheDocument();
});

it.each(['{"projects":', '{"can_choose_local":true}', '{"projects":{}}'])(
  "rejects a malformed HTTP 200 catalog instead of returning an empty list: %s",
  async (body) => {
    vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
    vi.stubGlobal("fetch", vi.fn(async () => new Response(body)));
    await expect(projectClient.fetchProjectCatalog()).rejects.toThrow();
    await expect(projectClient.fetchRegisteredProjects()).rejects.toThrow();
  },
);

it("accepts a genuinely empty catalog from an older host without picker metadata", async () => {
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "true");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ projects: [] })));
  await expect(projectClient.fetchProjectCatalog()).resolves.toEqual({ projects: [], canChooseLocal: false });
});
