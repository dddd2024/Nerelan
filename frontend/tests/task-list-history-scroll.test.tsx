import { fireEvent, screen } from "@testing-library/react";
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
