import { act, fireEvent, screen } from "@testing-library/react";
import { Link, useLocation, useNavigate } from "react-router";
import { expect, it, vi } from "vitest";
import { AppShell } from "@/components/app-shell";
import { renderWithProviders } from "./test-utils";

vi.mock("@/components/sidebar", () => ({ Sidebar: () => null }));
vi.mock("@/components/conversation-panel", () => ({ ConversationPanel: () => null }));

const project = "/tasks?repository=fixture%2Fproject";

function NavigationFixture() {
  const navigate = useNavigate();
  const location = useLocation();
  return (
    <>
      <output data-testid="current-entry">{location.pathname}{location.search}</output>
      <Link to="/tasks/task-one">Task one</Link>
      <Link to={project}>Open project tasks</Link>
      <Link to="/tasks">Clear project</Link>
      <Link to="/goals">Goals</Link>
      <button type="button" onClick={() => navigate(-1)}>Back</button>
      <button type="button" onClick={() => navigate(1)}>Forward</button>
    </>
  );
}

function setup() {
  renderWithProviders(<AppShell><NavigationFixture /></AppShell>, { initialEntries: [project] });
  const outlet = screen.getByTestId("workspace-outlet");
  Object.defineProperties(outlet, { clientHeight: { value: 600 }, scrollHeight: { value: 4600 } });
  return {
    outlet,
    scrollTo(top: number) {
      outlet.scrollTop = top;
      fireEvent.scroll(outlet);
    },
    visit(name: string) { fireEvent.click(screen.getByRole("link", { name })); },
    back() { fireEvent.click(screen.getByRole("button", { name: "Back" })); },
    forward() { fireEvent.click(screen.getByRole("button", { name: "Forward" })); },
  };
}

it("restores each task-list history entry independently on Back and Forward", () => {
  const { outlet, scrollTo, visit, back, forward } = setup();
  scrollTo(1974);
  visit("Task one");
  scrollTo(0);
  back();
  expect(screen.getByTestId("current-entry")).toHaveTextContent(project);
  expect(outlet.scrollTop).toBe(1974);
  forward();
  expect(screen.getByTestId("current-entry")).toHaveTextContent("/tasks/task-one");

  visit("Open project tasks");
  expect(outlet.scrollTop).toBe(0);
  scrollTo(820);
  back();
  back();
  expect(outlet.scrollTop).toBe(1974);
  forward();
  forward();
  expect(outlet.scrollTop).toBe(820);

  visit("Clear project");
  expect(screen.getByTestId("current-entry")).toHaveTextContent(/^\/tasks$/);
  expect(outlet.scrollTop).toBe(0);
});

it("does not manage scroll on task detail or unrelated pages", () => {
  const { outlet, scrollTo, visit, back } = setup();
  visit("Task one");
  scrollTo(410);
  visit("Goals");
  expect(outlet.scrollTop).toBe(410);
  scrollTo(275);
  back();
  expect(outlet.scrollTop).toBe(275);
});

// A hidden retry inside collapsed project history is not a keyboard target.
function PendingNavigationFixture({ visiblePending = false }: { visiblePending?: boolean }) {
  const location = useLocation();
  return <>
    <NavigationFixture />
    {location.pathname === "/tasks" ? <>
      <button type="button">Refresh versions</button>
      {visiblePending && <span data-testid="visible-layout-pending" data-task-list-layout-incomplete />}
      <details data-testid="project-task-history">
        <summary>Project history</summary>
        <div data-testid="task-inbox" data-task-list-layout-incomplete>
          <div data-testid="error-state"><button type="button">Retry project history</button></div>
        </div>
      </details>
    </> : null}
  </>;
}

it("clamps a completed shorter layout even if its closed history is incomplete", () => {
  renderWithProviders(<AppShell><PendingNavigationFixture /></AppShell>, { initialEntries: [project] });
  const outlet = screen.getByTestId("workspace-outlet");
  let height = 4600;
  Object.defineProperties(outlet, { clientHeight: { value: 600 }, scrollHeight: { get: () => height } });
  outlet.scrollTop = 1974;
  fireEvent.scroll(outlet);
  fireEvent.click(screen.getByRole("link", { name: "Task one" }));
  outlet.scrollTop = 0;
  height = 1000;
  fireEvent.click(screen.getByRole("button", { name: "Back" }));
  expect(screen.getByTestId("current-entry")).toHaveTextContent(project);
  expect((screen.getByTestId("project-task-history") as HTMLDetailsElement).open).toBe(false);
  expect(outlet.scrollTop).toBe(400);
});

it("cancels a pending restore when Tab is not reaching the hidden retry", async () => {
  renderWithProviders(<AppShell><PendingNavigationFixture visiblePending /></AppShell>, { initialEntries: [project] });
  const outlet = screen.getByTestId("workspace-outlet");
  let height = 4600;
  Object.defineProperties(outlet, { clientHeight: { value: 600 }, scrollHeight: { get: () => height } });
  outlet.scrollTop = 1974;
  fireEvent.scroll(outlet);
  fireEvent.click(screen.getByRole("link", { name: "Task one" }));
  outlet.scrollTop = 0;
  height = 1000;
  fireEvent.click(screen.getByRole("button", { name: "Back" }));
  expect(screen.getByTestId("current-entry")).toHaveTextContent(project);
  const refresh = screen.getByRole("button", { name: "Refresh versions" });
  refresh.focus();
  fireEvent.keyDown(refresh, { key: "Tab" });
  // Complete the delayed visible layout without opening the hidden history.
  height = 4600;
  await act(async () => {
    screen.getByTestId("visible-layout-pending").removeAttribute("data-task-list-layout-incomplete");
    const marker = document.createElement("span");
    outlet.appendChild(marker);
    await Promise.resolve();
    marker.remove();
  });
  expect(outlet.scrollTop).toBe(0);
});


it.each([true, false])("retains a pending restore only when Tab reaches the visible retry: %s", async (reachesRetry) => {
  renderWithProviders(<AppShell><PendingNavigationFixture /></AppShell>, { initialEntries: [project] });
  const outlet = screen.getByTestId("workspace-outlet");
  let height = 4600;
  Object.defineProperties(outlet, { clientHeight: { value: 600 }, scrollHeight: { get: () => height } });
  const history = screen.getByTestId("project-task-history") as HTMLDetailsElement;
  history.open = true;
  fireEvent(history, new Event("toggle"));
  outlet.scrollTop = 1974;
  fireEvent.scroll(outlet);
  fireEvent.click(screen.getByRole("link", { name: "Task one" }));
  outlet.scrollTop = 0;
  height = 1000;
  fireEvent.click(screen.getByRole("button", { name: "Back" }));
  const currentHistory = screen.getByTestId("project-task-history") as HTMLDetailsElement;
  expect(currentHistory.open).toBe(true);
  const start = currentHistory.querySelector("summary")!;
  start.focus();
  fireEvent.keyDown(start, { key: "Tab" });
  const target = reachesRetry
    ? screen.getByRole("button", { name: "Retry project history" })
    : screen.getByRole("button", { name: "Refresh versions" });
  target.focus();
  height = 4600;
  await act(async () => {
    screen.getByTestId("task-inbox").removeAttribute("data-task-list-layout-incomplete");
    const marker = document.createElement("span");
    outlet.appendChild(marker);
    await Promise.resolve();
    marker.remove();
  });
  expect(outlet.scrollTop).toBe(reachesRetry ? 1974 : 0);
});
