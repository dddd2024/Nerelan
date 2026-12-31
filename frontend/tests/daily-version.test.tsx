import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it } from "vitest";
import { DailyVersion } from "@/components/daily-version";

const current = "a".repeat(40);
const next = "b".repeat(40);

it("keeps non-daily clients unchanged", () => {
  render(<DailyVersion client={null} unavailable={false} collapsed={false} />);
  expect(screen.queryByTestId("daily-version")).toBeNull();
});

it("shows the running revision separately from the latest accepted one after rollback", async () => {
  const user = userEvent.setup();
  const props = { client: current, collapsed: false, unavailable: false };
  const view = render(<DailyVersion {...props} host={{ running: current, latest: next }} />);
  const label = screen.getByLabelText("日常版 · 版本不同");
  expect(screen.getByTestId("daily-version")).toHaveAttribute("data-daily-ready", current);
  expect(label).toHaveTextContent("当前运行aaaaaaaa");
  expect(label).toHaveTextContent("最新已验收bbbbbbbb");
  await user.click(label);
  expect(screen.getByText(/Windows 开始菜单/)).toBeVisible();
  expect(screen.getByText(next)).toBeVisible();
  view.rerender(<DailyVersion {...props} host={{ running: current, latest: current }} />);
  await user.click(label);
  const normal = screen.getByLabelText("日常版 · 已是最新");
  expect(normal).toBeVisible();
  expect(normal).not.toHaveTextContent("aaaaaaaa");
  expect(normal.closest("details")).not.toHaveAttribute("open");
  view.rerender(<DailyVersion {...props} host={{ running: current, latest: current }} unavailable />);
  expect(screen.getByTestId("daily-version")).not.toHaveAttribute("data-daily-ready");
  expect(screen.getByLabelText("日常版 · 连接中断")).not.toHaveTextContent("已是最新");
});

it("does not declare a mismatched, absent or malformed host current", () => {
  const ui = (running: string | null) => <DailyVersion client={current} host={{running, latest: current}}
    unavailable={false} collapsed={false} />;
  const view = render(ui(null));
  for (const running of [null, next, "invalid"]) {
    view.rerender(ui(running));
    expect(screen.getByTestId("daily-version")).not.toHaveAttribute("data-daily-ready", current);
    expect(screen.getByLabelText("日常版 · 版本未核对")).toHaveTextContent("当前运行待核对");
    expect(screen.queryByText("已是最新")).toBeNull();
  }
});
