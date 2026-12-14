import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { TaskProgress } from "@/components/task-progress";
import { FIXTURE_TASKS, type ActivityEvent, type Task } from "@/fixtures/tasks";
import { useTask } from "@/hooks/use-task";
import { UI_LOCALE_STORAGE_KEY } from "@/lib/ui-locale";
import type { FunctionalValidation } from "@/types";
import { renderWithProviders } from "./test-utils";

const base = FIXTURE_TASKS[0];
function display(update: Partial<Task>) {
  return render(<TaskProgress task={{...base, ...update}} title={base.title} supporting={null} openPane={()=>{}}/>);
}

const verified: FunctionalValidation = {
  status: "VERIFIED", verified: true, base_commit: "a".repeat(40), head: "b".repeat(40),
  tree: "c".repeat(40), contract_digest: "d".repeat(64), result_digest: "e".repeat(64),
  checks: [{ profile_id: "npm_test", working_directory: "app", exit_code: 0, timed_out: false,
    test_report: { format: "tap", tests: 2, passed: 2, failed: 0, skipped: 0, accepted: true } }],
};

const receipt = {
  status: "COMPLETE", pr_number: 732, pr_url: "https://github.com/example/example/pull/732",
  commit_sha: verified.head, branch: "topic", base_branch: "main",
};
function clientTask(state: Task["state"], reply: Record<string, unknown>, after?: Partial<Task>) {
  vi.stubEnv("VITE_TASK_CLIENT_USE_HTTP", "1");
  vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit) => {
    expect(url).toMatch(/\/api\/tasks\/task-batch-import$/);
    expect(init.method).toBe("GET");
    return new Response(JSON.stringify({
      id: "task-batch-import", title: "Batch importer", executor_kind: "opencode",
      status: state === "READY_FOR_HUMAN" ? "READY_FOR_REVIEW" : "INTERRUPTED",
      validation_command_id: "approved_functional_checks",
      frontend_task: {
        id: "task-batch-import", title: "Batch importer", state, executor: "opencode", testStatus: "PASS",
        activity: [{ id: "evt-1", type: "EXECUTOR_FINISHED", timestamp: "2026-12-01T10:20:00Z",
          title: "Build exited", description: "The last process returned an exit status." }],
        nextAction: state === "READY_FOR_HUMAN" ? "Owner review of functionally validated result" : "",
      },
      ...reply,
    }), { headers: { "Content-Type": "application/json" } });
  }));
  function Harness() {
    const { data } = useTask("task-batch-import");
    return data ? <TaskProgress task={{...data, ...after}} title={data.title} supporting={null} openPane={()=>{}}/> : null;
  }
  return renderWithProviders(<Harness />);
}

beforeEach(()=>localStorage.clear());
afterEach(()=>{ vi.unstubAllGlobals(); vi.unstubAllEnvs(); localStorage.removeItem(UI_LOCALE_STORAGE_KEY); });

describe("Work thread trusts typed receipts rather than prose",()=>{
  it("reads a completed publication and host-bound functional receipt through the HTTP client", async () => {
    clientTask("READY_FOR_HUMAN", { publication: receipt, functionalValidation: verified });
    await screen.findByText("PR #732");
    expect(screen.getByTestId("work-verification")).toHaveTextContent("功能测试结果已绑定到受测提交。");
    expect(screen.getByText("功能检查已通过，等你审查")).toBeVisible();
    expect(screen.queryByText(/独立审查已通过|当前提交已通过|修改已完成/)).toBeNull();
  });

  it("uses the original HTTP failure classification after case adaptation", async () => {
    clientTask("BLOCKED_EXTERNAL", { failure_classification: "quota_exhausted:daily" });
    const blocker = await screen.findByText("账户额度已耗尽");
    expect(blocker).toHaveAttribute("title", "quota_exhausted:daily");
    expect(screen.getByText("请检查账户额度，恢复后再继续。")).toBeVisible();
    expect(screen.queryByRole("button", { name:"查看证据" })).toBeNull();
    expect(screen.getByTestId("work-verification")).not.toHaveTextContent("通过");
  });

  it("reports missing typed proof and does not treat stale event prose as approval", () => {
    display({
      draftPr: undefined, activity: base.activity.slice(-1), evidence: [], executor: "opencode",
      validationCommandId: "approved_functional_checks",
      functionalValidation: { status: "UNVERIFIED", verified: false, reason: "stale" },
    });
    expect(screen.getByTestId("work-verification")).toHaveTextContent("尚未完成测试");
    expect(screen.queryByText(/上次独立审查已通过|当前提交|修改已完成|PR #114 已/)).toBeNull();
    expect(screen.queryByRole("button",{name:"查看证据"})).toBeNull();
  });

  it("does not present an older functional receipt as evidence about a changed published commit", async () => {
    const user=userEvent.setup();
    clientTask("READY_FOR_HUMAN", { publication: {...receipt, commit_sha:"4".repeat(40)}, functionalValidation: verified });
    expect(await screen.findByTestId("work-verification")).toHaveTextContent("未证实适用于这个 PR");
    expect(screen.queryByText("功能检查已通过，等你审查")).toBeNull();
    const old = screen.getByText("查看已有功能测试凭据");
    expect(old.closest("details")).not.toHaveAttribute("open");
    await user.click(old);
    expect(within(old.closest("details")!).getByText("功能已验证")).toBeVisible();
    expect(screen.queryByText(/独立审查已通过|当前提交已通过/)).toBeNull();
  });

  it("does not create actions on an empty source",()=>{
    display({activity:[],evidence:[],changes:[],nextAction:undefined,draftPr:undefined,testStatus:"PENDING"});
    expect(screen.getByText("暂无执行记录。")).toBeVisible();
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.queryByText(/独立审查已通过|修改已完成/)).toBeNull();
  });

  it("keeps event order after retry; older positives remain in history only",async()=>{
    const user=userEvent.setup();
    const retry={...base.activity[3],id:"r1",timestamp:"2026-08-05T02:00:00Z"};
    const failure={...base.activity[4],id:"r2",timestamp:"2026-08-05T02:01:00Z",description:"执行未完成。",title:"执行中止"};
    const events=[...base.activity,retry,failure];
    display({activity:events,blocker:"需要补充输入。",state:"BLOCKED_EXTERNAL",nextAction:"等待输入",testStatus:"PENDING"});
    expect(screen.queryByText(/独立审查已通过|修改已完成|必需检查|pytest/)).toBeNull();
    await user.click(screen.getByRole("button",{name:"13 条执行记录"}));
    await user.click(screen.getByTestId("activity-density-detail"));
    expect(screen.getAllByTestId(/^event-source-/).map(el=>el.getAttribute("data-testid"))).toEqual(events.map(e=>"event-source-"+e.id));
  });

  it("uses a neutral summary for unknown events and preserves source in details",async()=>{
    const user=userEvent.setup();
    const event={...base.activity[0], type:"FUTURE_EVENT",title:"未知事件",description:"新增记录。",rawLog:"kept-private"} as unknown as ActivityEvent;
    display({activity:[event], draftPr: undefined});
    expect(screen.getByText("有一条新的执行记录。")).toBeVisible();
    await user.click(screen.getByRole("button",{name:"1 条执行记录"}));
    await user.click(screen.getByTestId("activity-density-detail"));
    expect(screen.getByTestId("event-source-a1")).toHaveTextContent("FUTURE_EVENT");
    expect(screen.queryByText("kept-private")).toBeNull();
    await user.click(screen.getByTestId("raw-toggle-a1"));
    expect(screen.getByText("kept-private")).toBeVisible();
  });

  it("uses English chrome and shows public progress without interpreting it",()=>{
    localStorage.setItem(UI_LOCALE_STORAGE_KEY,"en");
    display({ state:"RUNNING", nextAction:"Inspect the batch output", draftPr:undefined, testStatus:"RUNNING",
      activity:[{ ...base.activity[0], type:"EXECUTOR_PROGRESS", description:"Running the importer against a sample batch." }] });
    expect(screen.getByRole("heading",{name:"Running"})).toBeVisible();
    expect(screen.getByText("Running the importer against a sample batch.")).toBeVisible();
    expect(screen.getByRole("button",{name:"1 run event"})).toBeVisible();
    expect(screen.getByRole("button",{name:"View evidence"})).toBeVisible();
    expect(screen.getByTestId("work-verification")).toHaveTextContent("Checks are running.");
  });
});
