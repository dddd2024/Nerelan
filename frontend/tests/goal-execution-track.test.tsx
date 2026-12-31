import { describe, expect, it, vi } from "vitest";
import { screen, within, act, fireEvent } from "@testing-library/react";
import { renderWithProviders } from "./test-utils";
import { GoalExecutionTrack, hasFreshActivity, buildPlanGraph } from "@/components/goal-execution-track";
import type { PlatformTimelineAttempt, PlatformTimelineStep } from "@/lib/platform-client";

const stamp = "2026-08-24T12:00:00.000Z";
const now = Date.parse(stamp);
const makeAttempt = (id: string, overrides: Partial<PlatformTimelineAttempt> = {}): PlatformTimelineAttempt => ({
  index: 1, task_id: id, status: "RUNNING", executor_kind: "codex", binding_ref: "gpt-native",
  events: [{ id: "e1", task_id: id, timestamp: stamp, category: "EDIT", title: "修改文件", description: "src/entry.ts" }],
  events_total: 1, events_truncated: false, changed_files: [],
  live: { state: "ACTIVE", last_activity_at: stamp }, ...overrides,
});
const makeStep = (id: string, attempt?: PlatformTimelineAttempt, raw = "QUEUED"): PlatformTimelineStep => ({
  plan_task_id: id, title: `测试步骤 ${id}`, status: raw, attempts: attempt ? [attempt] : [],
});
const roles = new Map<string,string>();

describe("real execution track", () => {
  it("keeps the single-step check and links distinct from functional acceptance", () => {
    const step = makeStep("A", makeAttempt("a", { status: "READY_FOR_REVIEW", events: [{
      id: "verify", task_id: "a", timestamp: stamp, category: "VERIFY", type: "VALIDATED",
      title: "Validation result", description: "", test: { summary: "git_diff_check", status: "SUCCESS" },
    }] }));
    const view = (steps: PlatformTimelineStep[]) => <GoalExecutionTrack steps={steps}
      roles={roles} hasTimeline observationFresh now={now} />;
    const { rerender } = renderWithProviders(view([step]));
    const track = screen.getByTestId("goal-execution-track");
    expect(track).toHaveAttribute("data-single");
    expect(track).toHaveTextContent("待审查");
    expect(track).toHaveTextContent("Git 差异格式检查（git_diff_check）");
    expect(track).not.toHaveTextContent(/Validation result|功能通过/);
    expect(within(track).getByRole("link", { name: "查看第 1 步运行记录" })).toHaveAttribute("href", "/runs?task=a");
    rerender(view([step, makeStep("B")]));
    expect(track).not.toHaveAttribute("data-single");
  });

  it.each([
    ["INTERRUPTED", { classification: "", message: "lease expired", detail: "" }, "查看执行记录，确认任务停在哪一步。"],
    ["INTERRUPTED", null, "查看执行记录，确认任务停在哪一步。"],
    ["INTERRUPTED", { classification: "executor_stalled", message: "", detail: "opencode_stalled:900" }, "Agent 长时间没有任何输出，已被停止"],
    ["FAILED", { classification: "", message: "", detail: "" }, "执行失败"],
  ] as const)("explains %s in both the ordered track and compact map (%j)", (status, failure, expected) => {
    const plan = [{ id: "A", dependencies: [] }, { id: "B", dependencies: ["A"] },
      { id: "C", dependencies: ["A"] }, { id: "D", dependencies: ["B", "C"] }];
    const steps = [makeStep("A", makeAttempt("a", { status, failure })), makeStep("B"), makeStep("C"), makeStep("D")];
    const ui = (compact: boolean) => <GoalExecutionTrack steps={steps} plan={compact ? plan : undefined}
      roles={roles} hasTimeline observationFresh now={now} />;
    const { rerender } = renderWithProviders(ui(false));
    for (const compact of [false, true]) {
      if (compact) rerender(ui(true));
      const node = screen.getByTestId("execution-step-A");
      expect(node.classList.contains("track-graph-node")).toBe(compact);
      expect(node).toHaveTextContent(expected);
      if (status === "INTERRUPTED") expect(node).not.toHaveTextContent("执行失败");
    }
  });

  it("does not use a heartbeat as progress or replay an old event after two renewals", () => {
    const a = makeAttempt("a");
    const ui = (ms: number) => <GoalExecutionTrack steps={[makeStep("A", {...a,
      live: {state:"ACTIVE", last_activity_at:new Date(now+ms).toISOString()}})]}
      roles={roles} hasTimeline observationFresh now={now+ms}/>;
    const {rerender} = renderWithProviders(ui(0));
    const node = screen.getByTestId("execution-step-A");
    expect(node).toHaveTextContent("有新活动");
    for (const elapsed of [31_000, 61_000]) {
      rerender(ui(elapsed));
      expect(node).toHaveAttribute("data-live","false");
      expect(node).not.toHaveAttribute("data-motion");
      expect(node).toHaveTextContent("src/entry.ts");
    }
  });

  it("requires a dated, unique, same-attempt work event, not lifecycle or stream noise", () => {
    const a = makeAttempt("a");
    const e = a.events[0];
    const valid = (...events: typeof a.events) => hasFreshActivity({...a, events},true,now);
    const stream = {...e, type:"EXECUTOR_PROGRESS",category:"DIAGNOSTIC" as const,progress_kind:"stream"};
    for (const phase of ["REQUESTED","START_REPORTED","TERMINAL_REPORTED"] as const) {
      const tool = {...stream,tool_phase:phase};
      expect(valid(tool)).toBe(true);
    }
    expect(valid({...e,category:"VERIFY",type:"VALIDATED",description:"",role:"reviewer"})).toBe(true);
    expect(valid({...e,category:"PLAN",type:"EXECUTOR_PROGRESS",progress_kind:"text"})).toBe(true);
    expect(valid()).toBe(false);
    expect(valid(e,e)).toBe(false);
    for (const bad of [{...e,id:" "},{...e,task_id:"previous"}, {...e,timestamp:"bad"},
      {...e,timestamp:new Date(now+1).toISOString()}, {...e,timestamp:new Date(now-30001).toISOString()},
      {...e,category:"AGENT_WAITING" as const}, {...e,category:"BLOCKED" as const},
      {...e,type:"MODEL_SELECTED",category:"PLAN" as const}, stream]) {
      expect(valid(bad)).toBe(false);
    }
  });

  it.each([true,false])("never promotes a future event on expiry (snapshot timestamp: %s)", (dated) => {
    vi.useFakeTimers();
    vi.setSystemTime(now);
    try {
      const a = makeAttempt("a");
      const old = {...a.events[0], timestamp:new Date(now-29_900).toISOString()};
      const future = {...old,id:"future",timestamp:new Date(now+50).toISOString(),description:"future.ts"};
      const ui = (events:typeof a.events, at:number) => <GoalExecutionTrack
        steps={[makeStep("A",{...a,events})]} roles={roles} hasTimeline observationFresh
        observedAt={dated ? at : undefined}/>;
      const {rerender} = renderWithProviders(ui([old,future],now));
      const node = screen.getByTestId("execution-step-A");
      expect(node).toHaveTextContent("src/entry.ts");
      expect(node).toHaveAttribute("data-live","true");
      act(()=>vi.advanceTimersByTime(101));
      expect(node).not.toHaveAttribute("data-motion");
      expect(node).toHaveAttribute("data-live","false");
      expect(node).not.toHaveTextContent("future.ts");
      const stamp2 = new Date(now+101).toISOString();
      rerender(ui([{...future,timestamp:stamp2},old],now+101));
      expect(node).not.toHaveAttribute("data-motion");
      expect(node).toHaveAttribute("data-live","false");
      const verify = {...old,id:"verify",timestamp:stamp2,category:"VERIFY" as const,description:"verified.ts"};
      rerender(ui([verify,future,old],now+101));
      expect(node).toHaveAttribute("data-motion","enter");
      expect(node).toHaveAttribute("data-live","true");
      expect(node).toHaveTextContent("verified.ts");
    } finally { vi.useRealTimers(); }
  });

  it("uses the original query timestamp on remount and scopes quarantine to the attempt", () => {
    const a = makeAttempt("a");
    const ui = (task:string,at:number) => <GoalExecutionTrack steps={[makeStep("A",makeAttempt(task))]}
      roles={roles} hasTimeline observationFresh observedAt={at} now={now}/>;
    const first = renderWithProviders(ui(a.task_id,now-50));
    expect(screen.getByTestId("execution-step-A")).toHaveAttribute("data-live","false");
    first.unmount();
    const {rerender} = renderWithProviders(ui(a.task_id,now-50));
    expect(screen.getByTestId("execution-step-A")).toHaveAttribute("data-live","false");
    rerender(ui("retry",now));
    expect(screen.getByTestId("execution-step-A")).toHaveAttribute("data-live","true");
  });

  it("expires the event even with a more recent heartbeat and no further render", () => {
    vi.useFakeTimers();
    vi.setSystemTime(now);
    try {
      const a = makeAttempt("a");
      a.events[0].timestamp = new Date(now-29_500).toISOString();
      renderWithProviders(<GoalExecutionTrack steps={[makeStep("A",a)]} roles={roles} hasTimeline observationFresh observedAt={now}/>);
      expect(screen.getByText("有新活动")).toBeVisible();
      act(()=>vi.advanceTimersByTime(501));
      expect(screen.queryByText("有新活动")).toBeNull();
    } finally { vi.useRealTimers(); }
  });

  it("renders concurrent fresh observations without inventing a single running agent", () => {
    renderWithProviders(<GoalExecutionTrack steps={[makeStep("A", makeAttempt("task-a")), makeStep("B", makeAttempt("task-b")), makeStep("C")]} roles={roles} hasTimeline observationFresh now={now}/>);
    expect(screen.getByTestId("execution-step-A")).toHaveAttribute("data-live", "true");
    expect(screen.getByTestId("execution-step-B")).toHaveAttribute("data-live", "true");
    expect(screen.getByText("2 个有新活动")).toBeInTheDocument();
    expect(screen.getByTestId("execution-step-C")).toHaveAttribute("data-live", "false");
    expect(screen.getByTestId("execution-step-C")).toHaveTextContent("未开始");
    expect(screen.getByRole("link", { name: "查看第 1 步运行记录" })).toHaveAttribute("href", "/runs?task=task-a");
    expect(screen.queryByText("0 个文件")).not.toBeInTheDocument();
  });
  it("responds to actual data transitions rather than a simulated progress timer", () => {
    const a = makeAttempt("task-a");
    const { rerender } = renderWithProviders(<GoalExecutionTrack steps={[makeStep("A", a)]} roles={roles} hasTimeline observationFresh now={now}/>);
    expect(screen.getByTestId("execution-step-A")).toHaveAttribute("data-live", "true");
    rerender(<GoalExecutionTrack steps={[makeStep("A", {...a, status:"READY_FOR_REVIEW", live:{state:"TERMINAL"}})]} roles={roles} hasTimeline observationFresh now={now}/>);
    expect(screen.getByTestId("execution-step-A")).toHaveAttribute("data-live", "false");
    expect(screen.getByTestId("execution-step-A")).toHaveTextContent("执行完成 · 待审查");
    expect(screen.getByText("1/1 步执行结束，待审查")).toBeVisible();
    rerender(<GoalExecutionTrack steps={[makeStep("A", {...a, status:"FAILED", failure:{classification:"failed",detail:"host stopped",message:""}})]} roles={roles} hasTimeline observationFresh now={now}/>);
    expect(screen.getByTestId("execution-step-A")).toHaveTextContent("执行失败");
    expect(screen.getByTestId("execution-step-A")).toHaveAttribute("data-live", "false");
    expect(screen.queryByText("1/1 步执行结束，待审查")).not.toBeInTheDocument();
  });
  it("never animates stale, missing, future, fixture, recovering or non-running receipts", () => {
    const a = makeAttempt("task-a");
    expect(hasFreshActivity(a, true, now)).toBe(true);
    expect(hasFreshActivity(a, false, now)).toBe(false);
    expect(hasFreshActivity(a, true, now + 31_000)).toBe(false);
    expect(hasFreshActivity(a, true, now - 1)).toBe(false);
    expect(hasFreshActivity(a, true, now, "task-a")).toBe(false);
    for (const live of [null, {state:"UNKNOWN"}, {state:"STALE",last_activity_at:stamp}, {state:"ACTIVE",last_activity_at:"invalid"}]) {
      expect(hasFreshActivity({...a,live}, true, now)).toBe(false);
    }
    expect(hasFreshActivity({...a,executor_kind:"deterministic_fixture"}, true, now)).toBe(false);
    for(const status of ["QUOTA_WAIT","VALIDATING","BLOCKED","FAILED","READY_FOR_REVIEW","RUNNING_FIXTURE"]) {
      expect(hasFreshActivity({...a,status}, true, now)).toBe(false);
    }
  });
  it("keeps latest-attempt and known/unknown boundaries explicit", () => {
    const current = makeAttempt("retry", {index:2, status:"BLOCKED", events:[], live:{state:"BLOCKED"}});
    const prior = makeAttempt("old");
    const { rerender } = renderWithProviders(<GoalExecutionTrack steps={[{...makeStep("A",current), attempts:[prior,current]},makeStep("B",undefined,"FUTURE_UNKNOWN")]} roles={roles} hasTimeline observationFresh={false} now={now}/>);
    expect(screen.getByTestId("execution-step-A")).toHaveAttribute("data-live","false");
    expect(screen.getByTestId("execution-step-A")).toHaveTextContent("2 次");
    expect(screen.getByTestId("execution-step-A")).toHaveTextContent("执行阻塞");
    expect(screen.getByTestId("execution-step-B")).toHaveTextContent("状态未知");
    expect(screen.getByText("显示上次记录 · 暂未确认最新状态")).toBeVisible();
    rerender(<GoalExecutionTrack steps={[]} roles={roles} hasTimeline={false} observationFresh={false} now={now}/>);
    expect(screen.getByText("尚未取得执行明细")).toBeVisible();
    expect(screen.getByText("暂未记录计划步骤。")).toBeVisible();
  });
  it("expires a successful observation without a new query response", () => {
    vi.useFakeTimers();
    vi.setSystemTime(now);
    try {
      renderWithProviders(<GoalExecutionTrack steps={[makeStep("A",makeAttempt("task-a"))]} roles={roles} hasTimeline observationFresh observedAt={now}/>);
      expect(screen.getByTestId("execution-step-A")).toHaveAttribute("data-live","true");
      act(() => { vi.advanceTimersByTime(12_001); });
      expect(screen.getByTestId("execution-step-A")).toHaveAttribute("data-live","false");
      expect(screen.getByTestId("execution-step-A")).toHaveTextContent("活动待确认");
    } finally { vi.useRealTimers(); }
  });
  it("renders published event detail and actual changed-files links only", () => {
    const a = makeAttempt("act", {changed_files:[{path:"a.ts", additions:3, deletions:1}] as PlatformTimelineAttempt["changed_files"]});
    renderWithProviders(<GoalExecutionTrack steps={[makeStep("A",a)]} roles={roles} hasTimeline observationFresh now={now}/>);
    const step = screen.getByTestId("execution-step-A");
    expect(within(step).getByText("src/entry.ts")).toBeInTheDocument();
    expect(within(step).getByRole("link",{name:"1 个文件"})).toHaveAttribute("href","/tasks/act");
  });
  it.each([
    ["REQUESTED", "工具请求已上报", true],
    ["START_REPORTED", "工具启动已上报", true],
    ["TERMINAL_REPORTED", "工具结束已上报（成败未确认）", true],
    ["FUTURE_PHASE", "流活动（工具阶段未确认）", false],
    [undefined, "流活动（工具阶段未确认）", false],
  ] as const)("renders the reported phase %s without promoting unknown stream activity", (phase, label, live) => {
    const a = makeAttempt("a", { executor_kind: "opencode" });
    const event = { ...a.events[0], type: "EXECUTOR_PROGRESS", category: "DIAGNOSTIC" as const,
      title: "Diagnostic", progress_kind: "stream", description: "Observed session-bound OpenCode stream progress",
      ...(phase === undefined ? {} : { tool_phase: phase }),
    } as typeof a.events[number];
    renderWithProviders(<GoalExecutionTrack steps={[makeStep("A", {...a, events: [event]})]}
      roles={roles} hasTimeline observationFresh now={now}/>);
    const step = screen.getByTestId("execution-step-A");
    const detail = `${label} · ${event.description}`;
    expect(within(step).getByTitle(detail)).toHaveTextContent(detail);
    expect(step).toHaveAttribute("data-live", String(live));
    expect(step).not.toHaveTextContent("执行完成");
  });

  it("draws only explicit dependencies in a fork/join plan, while keeping every node", () => {
    const plan = [{id:"A",dependencies:[]},{id:"B",dependencies:["A"]},{id:"C",dependencies:["A"]},{id:"D",dependencies:["B","C"]}];
    const graph = buildPlanGraph(plan,["A","B","C","D"]);
    expect(graph?.edges).toEqual([{from:"A",to:"B"},{from:"A",to:"C"},{from:"B",to:"D"},{from:"C",to:"D"}]);
    expect(graph?.cols).toBe(3); expect(graph?.rows).toBe(2); expect(graph?.branching).toBe(true);
    const steps = [makeStep("A",makeAttempt("a",{status:"READY_FOR_REVIEW"})),makeStep("B",makeAttempt("b")),makeStep("C",makeAttempt("c")),makeStep("D")];
    renderWithProviders(<GoalExecutionTrack plan={plan} steps={steps} roles={roles} hasTimeline observationFresh now={now}/>);
    expect(screen.getByRole("region",{name:/计划依赖地图/})).toBeVisible();
    expect(screen.getByTestId("execution-step-B")).toHaveAttribute("data-live","true");
    expect(screen.getByTestId("execution-step-C")).toHaveAttribute("data-live","true");
    expect(screen.getByTestId("execution-step-D")).toHaveTextContent("前置步骤：测试步骤 B、测试步骤 C");
    fireEvent.click(screen.getByRole("button",{name:"轨迹"}));
    expect(screen.queryByRole("region",{name:/计划依赖地图/})).toBeNull();
    expect(screen.getByTestId("execution-step-C")).toHaveAttribute("data-live","true");
  });
  it.each([false, true])("distinguishes reading from editing the same file without guessing a worker (map %s)", (map) => {
    const plan = [{ id: "A", dependencies: [] }, { id: "B", dependencies: ["A"] }, { id: "C", dependencies: ["A"] }];
    const path = "src/reports/refunds.ts";
    const ui = (category: "READ" | "EDIT", role?: string, title = category === "READ" ? "Repository read" : "Repository change") => {
      const attempt = makeAttempt("a", { events: [{
        id: category + role, task_id: "a", timestamp: stamp, category, role, title, description: "", path,
      }] });
      return <GoalExecutionTrack steps={[makeStep("A", attempt), makeStep("B"), makeStep("C")]}
        plan={map ? plan : undefined} roles={new Map([["A", "reviewer"]])} hasTimeline observationFresh now={now} />;
    };
    const { rerender } = renderWithProviders(ui("READ", "Coder"));
    const observation = () => screen.getByTestId("execution-observation-A");
    expect(screen.getByTestId("goal-execution-track")).toHaveAttribute("data-view", map ? "map" : "rail");
    expect(observation()).toHaveTextContent("读取 · Coder");
    expect(observation()).toHaveTextContent(path);
    rerender(ui("EDIT", "Coder"));
    expect(observation()).toHaveTextContent("编辑 · Coder");
    expect(observation()).not.toHaveTextContent(/读取|Repository change/);
    rerender(ui("READ", "agent-123456"));
    expect(observation()).toHaveTextContent("读取");
    expect(observation()).not.toHaveTextContent(/reviewer|agent-123456|Repository read/);
    rerender(ui("EDIT", undefined, "整理退款明细"));
    expect(observation()).toHaveTextContent("整理退款明细");
  });

  it("shows the compact map, full accessible event path, distinct declared join ports and real run link", () => {
    const plan = [{id:"A",dependencies:[]},{id:"B",dependencies:["A"]},{id:"C",dependencies:["A"]},{id:"D",dependencies:["B","C"]}];
    const detail = "reverse_agent/platform_v1/task_service.py";
    const observed = makeAttempt("b", {events:[{id:"e2",task_id:"b",timestamp:stamp,category:"EDIT",title:"修改文件",description:detail,path:detail}]});
    const steps = [makeStep("A",makeAttempt("a",{status:"READY_FOR_REVIEW"})),makeStep("B",observed),makeStep("C",makeAttempt("c")),makeStep("D")];
    const { container } = renderWithProviders(<GoalExecutionTrack plan={plan} steps={steps} roles={roles} hasTimeline observationFresh now={now}/>);
    const map = screen.getByRole("region",{name:/计划依赖地图/});
    expect(map).toHaveAttribute("data-map-layout","compact");
    expect(within(map).getByText("计划层级 01")).toBeVisible();
    const edges = [...container.querySelectorAll("[data-plan-edge]")];
    expect(edges.map(edge=>edge.getAttribute("data-plan-edge"))).toEqual(["A→B","A→C","B→D","C→D"]);
    const ends = edges.slice(2).map(edge=>edge.getAttribute("d")?.split(",").at(-1));
    expect(new Set(ends).size).toBe(2);
    const b = screen.getByTestId("execution-step-B");
    expect(within(b).getByText("…/task_service.py")).toBeVisible();
    expect(within(b).getByTitle(detail)).toBeInTheDocument();
    expect(within(b).getByRole("link",{name:"查看第 2 步运行记录"})).toHaveAttribute("href","/runs?task=b");
    expect(b).toHaveAttribute("data-live","true");
  });

  it("falls back to the full ordered track for a map taller than the compact lane budget", () => {
    const plan = [{id:"A",dependencies:[]},{id:"B",dependencies:["A"]},{id:"C",dependencies:["A"]},{id:"D",dependencies:["A"]}];
    renderWithProviders(<GoalExecutionTrack plan={plan} steps={plan.map(x=>makeStep(x.id))} roles={roles} hasTimeline observationFresh now={now}/>);
    expect(screen.queryByRole("region",{name:/计划依赖地图/})).toBeNull();
    expect(screen.getByText(/计划依赖图暂不适合完整展示/)).toBeVisible();
    for (const x of plan) expect(screen.getByTestId("execution-step-"+x.id)).toBeVisible();
  });

  it("uses measured container width to avoid cropping dense maps and restores the map when it fits", () => {
    let resize: ResizeObserverCallback | undefined;
    const observer={observe:vi.fn(),unobserve:vi.fn(),disconnect:vi.fn()};
    vi.stubGlobal("ResizeObserver", class { constructor(fn: ResizeObserverCallback) { resize=fn; } observe=observer.observe; unobserve=observer.unobserve; disconnect=observer.disconnect; });
    try {
      const plan=[{id:"A",dependencies:[]},{id:"B",dependencies:["A"]},{id:"C",dependencies:["A"]},{id:"D",dependencies:["B","C"]}];
      renderWithProviders(<GoalExecutionTrack plan={plan} steps={plan.map(x=>makeStep(x.id))} roles={roles} hasTimeline observationFresh now={now}/>);
      expect(observer.observe).toHaveBeenCalled();
      act(()=>resize?.([{contentRect:{width:550}} as ResizeObserverEntry],observer as unknown as ResizeObserver));
      expect(screen.queryByRole("region",{name:/计划依赖地图/})).toBeNull();
      for(const x of plan) expect(screen.getByTestId("execution-step-"+x.id)).toBeVisible();
      act(()=>resize?.([{contentRect:{width:800}} as ResizeObserverEntry],observer as unknown as ResizeObserver));
      expect(screen.getByRole("region",{name:/计划依赖地图/})).toBeVisible();
    } finally { vi.unstubAllGlobals(); }
  });

  it("rejects invalid dependency graphs rather than drawing inferred edges", () => {
    expect(buildPlanGraph([{id:"A",dependencies:["B"]},{id:"B",dependencies:["A"]}],["A","B"])).toBeNull();
    expect(buildPlanGraph([{id:"A",dependencies:["missing"]}],["A"])).toBeNull();
    expect(buildPlanGraph([{id:"A",dependencies:[]},{id:"A",dependencies:[]}],["A","A"])).toBeNull();
    expect(buildPlanGraph([{id:"A",dependencies:[]},{id:"B",dependencies:["A"]}],["A"])).toBeNull();
    expect(buildPlanGraph([{id:"A",dependencies:[]}],["A"])).toBeNull();
    expect(buildPlanGraph([{id:"A",dependencies:[]},{id:"B",dependencies:["A"]}],["A","B"])?.branching).toBe(false);
    expect(buildPlanGraph([{id:"A",dependencies:[]},{id:"B",dependencies:["A"]},{id:"C",dependencies:["A","B"]}],["A","B","C"])).toBeNull();
  });

});

describe("one-shot actual execution choreography", () => {
  const plan=[{id:"A",dependencies:[]},{id:"B",dependencies:["A"]},{id:"C",dependencies:["A"]},{id:"D",dependencies:["B","C"]}];
  const a=makeAttempt("a",{status:"READY_FOR_REVIEW",live:{state:"TERMINAL"}}), b=makeAttempt("b"),c=makeAttempt("c"),d=makeAttempt("d");
  const done=(x:PlatformTimelineAttempt)=>({...x,status:"READY_FOR_REVIEW",live:{state:"TERMINAL"}});
  const frame=(b?:PlatformTimelineAttempt,c?:PlatformTimelineAttempt,d?:PlatformTimelineAttempt)=>[makeStep("A",a),makeStep("B",b),makeStep("C",c),makeStep("D",d)];
  const ui=(steps:PlatformTimelineStep[],fresh=true,observed=now,scope="goal-one")=><GoalExecutionTrack steps={steps} plan={plan} roles={roles} hasTimeline observationFresh={fresh} observedAt={observed} now={now} motionScope={scope}/>;
  const node=(id:string)=>screen.getByTestId(`execution-step-${id}`);
  it("does not replay an already visible event when only liveness recovers", () => {
    const {rerender} = renderWithProviders(ui(frame(b,{...c,live:null})));
    expect(node("C")).not.toHaveAttribute("data-motion");
    rerender(ui(frame(b,c)));
    expect(node("C")).not.toHaveAttribute("data-motion");
  });

  it.each([false,true])("does not replay work when recovery clears (event during recovery: %s)", during => {
    const a = makeAttempt("a");
    const step = (events:typeof a.events, recovering = false) => <GoalExecutionTrack
      steps={[makeStep("A",{...a,events,events_total:events.length})]} roles={roles}
      hasTimeline observationFresh observedAt={now} now={now} motionScope="goal-one"
      recoveringTaskId={recovering ? "a" : undefined}/>;
    const {rerender} = renderWithProviders(step(a.events));
    expect(node("A")).toHaveAttribute("data-live","true");
    const baseline = during ? [...a.events,{...a.events[0],id:"during"}] : a.events;
    rerender(step(baseline,true));
    expect(node("A")).toHaveAttribute("data-live","false");
    expect(node("A")).not.toHaveAttribute("data-motion");
    rerender(step(baseline));
    expect(node("A")).toHaveAttribute("data-live","true");
    expect(node("A")).not.toHaveAttribute("data-motion");
    rerender(step([...baseline,{...a.events[0],id:"after",category:"VERIFY",role:"reviewer"}]));
    expect(node("A")).toHaveAttribute("data-motion","enter");
  });

  it("does not replay a known ID after stale, empty and restored observations", () => {
    const {rerender} = renderWithProviders(ui(frame(b,c)));
    rerender(ui(frame(b,c),false));
    rerender(ui(frame(b,{...c,events:[]})));
    rerender(ui(frame(b,c)));
    expect(node("C")).not.toHaveAttribute("data-motion");
  });

  it.each([true,false])("shows new equal-time work regardless of arrival order (new first: %s)", first => {
    const {rerender} = renderWithProviders(ui(frame(b,c)));
    const next = {...c.events[0],id:"B",description:"new.ts"};
    const events = first ? [next,...c.events] : [...c.events,next];
    rerender(ui(frame(b,{...c,events})));
    expect(node("C")).toHaveAttribute("data-motion","enter");
    expect(node("C")).toHaveTextContent("new.ts");
    rerender(ui(frame(b,{...c,events:[...events].reverse()})));
    expect(node("C")).toHaveTextContent("new.ts");
  });

  it.each(["VERIFY","PLAN","CHECKPOINT"] as const)("shows typed %s without borrowing older edit detail", category => {
    const prior = {...c.events[0],timestamp:new Date(now-1000).toISOString()};
    const stage = {...c.events[0],id:"stage",category,type:category==="VERIFY"?"VALIDATED":"EXECUTOR_PROGRESS",
      progress_kind:"text",stage:"VERIFY" as const,title:"阶段记录",description:""};
    renderWithProviders(ui(frame(b,{...c,events:[prior,stage]})));
    expect(node("C")).toHaveTextContent("阶段记录");
    expect(node("C")).not.toHaveTextContent("entry.ts");
  });

  it("animates a distinct reviewer event even within one second, never a repeated ID or an older event",()=>{
    vi.useFakeTimers();
    try {
      const {rerender}=renderWithProviders(ui(frame(b,c)));
      const review={...c.events[0],id:"review",role:"reviewer",category:"VERIFY" as const};
      rerender(ui(frame(b,{...c,events:[...c.events,review]})));
      expect(node("C")).toHaveAttribute("data-motion","enter");
      act(()=>vi.advanceTimersByTime(1600));
      for (const event of [review,c.events[0],{...review,id:"late",timestamp:new Date(now-1000).toISOString()}]) {
        rerender(ui(frame(b,{...c,events:[]})));
        rerender(ui(frame(b,{...c,events:[event]})));
        expect(node("C")).not.toHaveAttribute("data-motion");
      }
      const retry=makeAttempt("c-retry",{index:2,events:[review]});
      rerender(ui(frame(b,retry)));
      expect(node("C")).toHaveAttribute("data-live","false");
    } finally { vi.useRealTimers(); }
  });

  it("does not animate history or duplicate snapshots; emphasizes new branches, amber completion, real join and block",()=>{
    vi.useFakeTimers();try {
      const {container,rerender,unmount}=renderWithProviders(ui(frame(b)));const edges=()=>[...container.querySelectorAll("[data-motion-edge]")].map(e=>e.getAttribute("data-motion-edge"));
      expect(node("B")).not.toHaveAttribute("data-motion");expect(edges()).toEqual([]);rerender(ui(frame({...b})));expect(node("B")).not.toHaveAttribute("data-motion");
      rerender(ui(frame(b,c)));expect(node("C")).toHaveAttribute("data-motion","enter");expect(node("B")).not.toHaveAttribute("data-motion");expect(edges()).toEqual(["A→C"]);
      const link=within(node("C")).getByRole("link",{name:"查看第 3 步运行记录"});link.focus();rerender(ui(frame(b,{...c})));expect(link).toHaveFocus();expect(node("C")).toHaveAttribute("data-motion","enter");
      act(()=>vi.advanceTimersByTime(1600));expect(node("C")).not.toHaveAttribute("data-motion");expect(edges()).toEqual([]);
      rerender(ui(frame(done(b),c)));expect(node("B")).toHaveAttribute("data-motion","complete");expect(node("B")).toHaveTextContent("执行完成 · 待审查");expect(edges()).toEqual([]);
      rerender(ui(frame(done(b),done(c),d)));expect(node("C")).toHaveAttribute("data-motion","complete");expect(node("D")).toHaveAttribute("data-motion","enter");expect(edges()).toEqual(["B→D","C→D"]);
      rerender(ui(frame(done(b),done(c),{...d,status:"BLOCKED",live:{state:"BLOCKED"}})));expect(node("D")).not.toHaveAttribute("data-motion");expect(node("D")).toHaveTextContent("执行阻塞");expect(edges()).toEqual([]);
      unmount();renderWithProviders(ui(frame(done(b),done(c),d)));expect(node("D")).not.toHaveAttribute("data-motion");
    }finally{vi.useRealTimers();}
  });
  it("never animates a stale/reopened, unmatched dependency, changed goal or reduced-motion observation",()=>{
    const mq={matches:false,media:"(prefers-reduced-motion: reduce)",addEventListener:vi.fn(),removeEventListener:vi.fn()};vi.stubGlobal("matchMedia",()=>mq);
    try{const {container,rerender}=renderWithProviders(ui(frame(b,c)));
      rerender(ui(frame(b,c,d)));expect(node("D")).toHaveAttribute("data-motion","enter");expect(container.querySelectorAll("[data-motion-edge]")).toHaveLength(0);
      rerender(ui(frame(b,c,d),false));expect(node("D")).not.toHaveAttribute("data-motion");rerender(ui(frame(b,c,d)));expect(node("D")).not.toHaveAttribute("data-motion");
      rerender(ui(frame(done(b),done(c),d),true,now,"goal-two"));expect(container.querySelectorAll("[data-motion]")).toHaveLength(0);
      rerender(ui(frame(b,c),true,now,"goal-two"));rerender(ui(frame(b,c,d),true,now-13_000,"goal-two"));expect(node("D")).not.toHaveAttribute("data-motion");
      mq.matches=true;act(()=>mq.addEventListener.mock.calls.at(-1)?.[1]({matches:true}));rerender(ui(frame(done(b),done(c),d),true,now,"goal-two"));expect(container.querySelectorAll("[data-motion], [data-motion-edge]")).toHaveLength(0);
    }finally{vi.unstubAllGlobals();}
  });
  it("uses first timeline as baseline; no hidden/reopened history/fixture animation",()=>{
    const visible=vi.spyOn(document,"visibilityState","get").mockReturnValue("visible");try{
      const {container,rerender}=renderWithProviders(<GoalExecutionTrack steps={[]} roles={roles} hasTimeline={false} observationFresh={false} now={now}/>);
      rerender(ui(frame(b,c)));expect(container.querySelectorAll("[data-motion]")).toHaveLength(0);
      visible.mockReturnValue("hidden");act(()=>document.dispatchEvent(new Event("visibilitychange")));rerender(ui(frame(b,c,d)));expect(container.querySelectorAll("[data-motion], [data-motion-edge]")).toHaveLength(0);
      visible.mockReturnValue("visible");act(()=>document.dispatchEvent(new Event("visibilitychange")));expect(container.querySelectorAll("[data-motion], [data-motion-edge]")).toHaveLength(0);
      rerender(ui(frame(b,c,{...d,executor_kind:"deterministic_fixture"})));expect(container.querySelectorAll("[data-motion]")).toHaveLength(0);
    }finally{visible.mockRestore();}
  });
  it("restores real activity only after timestamp arrives, does not repeat same timestamp after intermediate loss, and completes on actual raw receipt",()=>{
    vi.useFakeTimers();try{const {rerender}=renderWithProviders(ui(frame(b)));
      rerender(ui(frame(b,{...c,live:null,events:[]})));expect(node("C")).toHaveAttribute("data-live","false");expect(node("C")).not.toHaveAttribute("data-motion");
      rerender(ui(frame(b,c)));expect(node("C")).toHaveAttribute("data-motion","enter");act(()=>vi.advanceTimersByTime(1600));
      rerender(ui(frame(b,{...c,live:null})));expect(node("C")).not.toHaveAttribute("data-motion");rerender(ui(frame(b,c)));expect(node("C")).not.toHaveAttribute("data-motion");
      rerender(ui(frame(b,{...c,live:null})));expect(node("C")).toHaveAttribute("data-live","false");rerender(ui(frame(b,done(c))));expect(node("C")).toHaveAttribute("data-motion","complete");expect(node("C")).toHaveTextContent("待审查");
    }finally{vi.useRealTimers();}
  });
  it("stops motion and uses red actual blocked liveness without inventing a raw terminal count",()=>{
    const {rerender}=renderWithProviders(ui(frame(b,c)));rerender(ui(frame(b,c,d)));expect(node("D")).toHaveAttribute("data-motion","enter");
    rerender(ui(frame(b,c,{...d,live:{state:"BLOCKED",last_activity_at:stamp}})));expect(node("D")).not.toHaveAttribute("data-motion");expect(node("D")).toHaveAttribute("data-live","false");expect(node("D")).toHaveAttribute("data-tone","stopped");expect(node("D")).toHaveTextContent("已阻塞");expect(screen.queryByText("1 步停止")).not.toBeInTheDocument();
    rerender(ui(frame(b,c,{...d,status:"BLOCKED",live:{state:"BLOCKED"}})));expect(node("D")).toHaveTextContent("执行阻塞");expect(screen.getByText("1 步停止")).toBeInTheDocument();
  });
  it("relights a same-attempt station on genuinely newer activity, without replaying its prerequisite edge; a new attempt can reveal once",()=>{
    const earlier=new Date(now-1000).toISOString();const first={...c,events:[{...c.events[0],id:"previous",timestamp:earlier}],live:{state:"ACTIVE",last_activity_at:earlier}};
    const {container,rerender}=renderWithProviders(ui(frame(b)));const edges=()=>[...container.querySelectorAll("[data-motion-edge]")].map(e=>e.getAttribute("data-motion-edge"));
    rerender(ui(frame(b,first)));expect(node("C")).toHaveAttribute("data-motion","enter");expect(edges()).toEqual(["A→C"]);
    rerender(ui(frame(b,{...first,live:{state:"STALE",last_activity_at:earlier}})));expect(edges()).toEqual([]);
    rerender(ui(frame(b,c)));expect(node("C")).toHaveAttribute("data-motion","enter");expect(edges()).toEqual([]);
    const retry=makeAttempt("c-retry",{index:2});rerender(ui(frame(b,retry)));expect(node("C")).toHaveAttribute("data-motion","enter");expect(edges()).toEqual(["A→C"]);
  });
  it("does not replay prerequisite edges from an initially historical active attempt, after hiding, or when revisiting a goal",()=>{
    const earlier=new Date(now-1000).toISOString();const first={...c,events:[{...c.events[0],id:"previous",timestamp:earlier}],live:{state:"ACTIVE",last_activity_at:earlier}};
    const {container,rerender}=renderWithProviders(ui(frame(b,first)));const edges=()=>[...container.querySelectorAll("[data-motion-edge]")].map(e=>e.getAttribute("data-motion-edge"));
    expect(edges()).toEqual([]);rerender(ui(frame(b,{...first,live:null})));rerender(ui(frame(b,c)));expect(node("C")).toHaveAttribute("data-motion","enter");expect(edges()).toEqual([]);
    rerender(ui(frame(b,c),false));rerender(ui(frame(b,{...first,live:null})));rerender(ui(frame(b,c)));expect(node("C")).not.toHaveAttribute("data-motion");expect(edges()).toEqual([]);
    rerender(ui(frame(b,first),true,now,"goal-two"));expect(node("C")).not.toHaveAttribute("data-motion");rerender(ui(frame(b,{...first,live:null}),true,now,"goal-two"));rerender(ui(frame(b,c),true,now,"goal-two"));expect(node("C")).toHaveAttribute("data-motion","enter");expect(edges()).toEqual([]);
    const retry=makeAttempt("c-retry",{index:2});rerender(ui(frame(b,retry),true,now,"goal-two"));expect(edges()).toEqual(["A→C"]);
    rerender(ui(frame(b,first),true,now,"goal-one"));expect(edges()).toEqual([]);rerender(ui(frame(b,{...first,live:null}),true,now,"goal-one"));rerender(ui(frame(b,c),true,now,"goal-one"));expect(edges()).toEqual([]);
  });

  it("preserves the first true handoff for a pre-created queued attempt with a valid waiting timestamp",()=>{
    const created=new Date(now-1000).toISOString();const queued=makeAttempt("c",{status:"QUEUED",live:{state:"WAITING",last_activity_at:created},events:[]});
    const {container,rerender}=renderWithProviders(ui(frame(b,queued)));const edges=()=>[...container.querySelectorAll("[data-motion-edge]")].map(e=>e.getAttribute("data-motion-edge"));
    expect(node("C")).toHaveTextContent("未开始");expect(edges()).toEqual([]);
    const startTime = new Date(now-500).toISOString();
    const started=makeAttempt("c",{events:[{...c.events[0],id:"start",timestamp:startTime}],live:{state:"ACTIVE",last_activity_at:startTime}});
    rerender(ui(frame(b,started)));expect(node("C")).toHaveAttribute("data-motion","enter");expect(edges()).toEqual(["A→C"]);
    rerender(ui(frame(b,{...started,live:{state:"STALE",last_activity_at:created}})));expect(edges()).toEqual([]);
    rerender(ui(frame(b,c)));expect(node("C")).toHaveAttribute("data-motion","enter");expect(edges()).toEqual([]);
    rerender(ui(frame(b,makeAttempt("c-retry",{index:2}))));expect(edges()).toEqual(["A→C"]);
  });

});


it("does not mark a finished historical view stale solely because live polling stopped", () => {
  const complete = makeStep("A", makeAttempt("task", { status: "READY_FOR_REVIEW", live: null }));
  const view = (success: boolean, step = complete) => <GoalExecutionTrack steps={[step]} roles={roles}
    hasTimeline observationFresh={success} observedAt={now - 60_000} now={now} />;
  const { rerender } = renderWithProviders(view(true));
  expect(screen.getByText("已结束的步骤记录")).toBeVisible();
  expect(screen.getByTestId("execution-step-A")).toHaveAttribute("data-live", "false");
  rerender(view(false));
  expect(screen.getByText(/暂未确认最新状态/)).toBeVisible();
  rerender(view(true, makeStep("A", makeAttempt("task"))));
  expect(screen.getByText(/暂未确认最新状态/)).toBeVisible();
});
