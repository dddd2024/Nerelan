import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { describe, expect, it } from "vitest";
import { SettlementCard, formatDurationMs, formatModelLabel } from "@/components/settlement-card";
import { isReadOnlyAnalysisRequest } from "@/lib/read-only-intent";

describe("SettlementCard", () => {
  it("renders all four hard facts and keeps missing metrics as 未记录 instead of 0", () => {
    render(
      <MemoryRouter>
        <SettlementCard
          whatTitle="只读分析完成（未修改工作区文件）"
          whatDetail="已输出分析结果，工作区保持干净。"
          tone="ok"
          verification="git_diff_check · 通过"
          executor="OpenCode"
          model="deepseek-v4.1-flash-free"
          tokens={null}
          acceptHref="/tasks/t-1"
          retryHref="/approvals?goal=g-1"
          backHref="/"
        />
      </MemoryRouter>,
    );

    expect(screen.getByTestId("settlement-card-what")).toHaveTextContent("只读分析完成（未修改工作区文件）");
    expect(screen.getByTestId("settlement-card-verification")).toHaveTextContent("git_diff_check · 通过");
    expect(screen.getByTestId("settlement-card-cost")).toHaveTextContent(
      "OpenCode · deepseek-v4.1-flash-free · 未记录 · 未记录",
    );
    expect(screen.getByTestId("settlement-card-cost").textContent).not.toContain("0 tokens");
    expect(screen.getByTestId("settlement-card-accept")).toHaveAttribute("href", "/tasks/t-1");
    expect(screen.getByTestId("settlement-card-retry")).toHaveAttribute("href", "/approvals?goal=g-1");
    expect(screen.getByTestId("settlement-card-back")).toHaveAttribute("href", "/");
  });

  it("formats observed duration and maps opaque auto-binding hashes to 默认", () => {
    expect(formatDurationMs(42_000)).toBe("42 秒");
    expect(formatDurationMs(125_000)).toBe("2 分 5 秒");
    expect(formatDurationMs(undefined)).toBe("未记录");
    expect(formatModelLabel("codex-auto-116210531848fbbaecfe599b44c3d227d3fed7083e2cecabb3d")).toBe("默认");
    expect(formatModelLabel("gpt-6.2-sol")).toBe("gpt-6.2-sol");
    expect(formatModelLabel(undefined)).toBe("未记录");
  });
});

describe("isReadOnlyAnalysisRequest", () => {
  it("recognizes explicit read-only analysis requests and excludes mutation tasks", () => {
    expect(isReadOnlyAnalysisRequest("只读查看现在系统的记忆系统是怎么设计的")).toBe(true);
    expect(isReadOnlyAnalysisRequest("结合现在的项目给出下一步的重点")).toBe(true);
    expect(isReadOnlyAnalysisRequest("分析一下现在的架构有什么问题")).toBe(true);
    expect(isReadOnlyAnalysisRequest("盘点当前未完成的工作并总结结论")).toBe(true);
    expect(isReadOnlyAnalysisRequest("仅分析登录流程，不要修改任何代码")).toBe(true);
    expect(isReadOnlyAnalysisRequest("Read-only audit of auth flow, do not edit files")).toBe(true);
    expect(isReadOnlyAnalysisRequest("只读检查然后修复登录 bug")).toBe(false);
    expect(isReadOnlyAnalysisRequest("Implement settlement card")).toBe(false);
    expect(isReadOnlyAnalysisRequest("Change fixture.txt so read-only mode passes")).toBe(false);
    expect(isReadOnlyAnalysisRequest("Add a read-only mode toggle to settings")).toBe(false);
    expect(isReadOnlyAnalysisRequest("Without modifying existing API, write a new parser")).toBe(false);
    expect(isReadOnlyAnalysisRequest("Allow read-only analysis tasks to succeed")).toBe(false);
    expect(isReadOnlyAnalysisRequest("在登录页增加只读提示")).toBe(false);
    expect(isReadOnlyAnalysisRequest("不要修改旧逻辑，改为直接返回新结果")).toBe(false);
    expect(isReadOnlyAnalysisRequest("能不能修改一下只读检查？")).toBe(false);
    expect(isReadOnlyAnalysisRequest("排查并修好登录超时")).toBe(false);
    expect(isReadOnlyAnalysisRequest("检查代码并改一下颜色")).toBe(false);
    expect(isReadOnlyAnalysisRequest("分析并清理无用代码")).toBe(false);
    expect(isReadOnlyAnalysisRequest("排查并重写解析器")).toBe(false);
    expect(isReadOnlyAnalysisRequest("分析需求并编写单元测试")).toBe(false);
    expect(isReadOnlyAnalysisRequest("给出方案并落地")).toBe(false);
    expect(isReadOnlyAnalysisRequest("对比两个分支并解决冲突")).toBe(false);
    expect(isReadOnlyAnalysisRequest("查看登录逻辑为什么报错，然后处理一下")).toBe(false);
    expect(isReadOnlyAnalysisRequest("给出方案并实施")).toBe(false);
    expect(isReadOnlyAnalysisRequest("给出建议并部署")).toBe(false);
    expect(isReadOnlyAnalysisRequest("分析一下并执行")).toBe(false);
  });
});
