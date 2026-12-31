import { describe, expect, it } from "vitest";
import type { ThreadMessageLike } from "@assistant-ui/react";
import type { PlatformGoal, PlatformGoalTimeline, PlatformRunActivityEvent, PlatformTimelineAttempt } from "@/lib/platform-client";
import { goalThread, type AttemptFiles, type AttemptHeader, type AttemptStop, type ToolArgs } from "@/lib/goal-thread";

type Part = Exclude<ThreadMessageLike["content"], string>[number];

function parts(message: ThreadMessageLike): Part[] {
  return typeof message.content === "string" ? [] : [...message.content];
}

function dataPart<T>(message: ThreadMessageLike, name: string): T | undefined {
  const part = parts(message).find((item) => item.type === `data-${name}`) as { data: T } | undefined;
  return part?.data;
}

function event(id: string, category: PlatformRunActivityEvent["category"], extra: Partial<PlatformRunActivityEvent> = {}): PlatformRunActivityEvent {
  return { id, task_id: "t", timestamp: "", category, title: "OpenCode", description: "", type: "EXECUTOR_PROGRESS", ...extra };
}

function attempt(index: number, taskId: string, status: string, extra: Partial<PlatformTimelineAttempt> = {}): PlatformTimelineAttempt {
  return { index, task_id: taskId, status, executor_kind: "opencode", binding_ref: "magpie-codex-gpt-6.1-sol", failure: null,
    events: [], events_total: 0, events_truncated: false, changed_files: [], validation: null, live: null, ...extra };
}

function goal(links: Array<{ task_id: string; plan_task_id: string; status: string; title: string; failure?: PlatformTimelineAttempt["failure"] }>): PlatformGoal {
  return { id: "g", title: "Goal", objective: "Fix the upload flow", status: "RUNNING", repository: "r", tasks: [],
    created_at: "2026-11-01T08:00:00Z", task_links: links } as unknown as PlatformGoal;
}

function timeline(steps: PlatformGoalTimeline["steps"]): PlatformGoalTimeline {
  return { goal: { id: "g", title: "Goal", objective: "Fix the upload flow", status: "RUNNING", repository: "r" }, plan: [], steps };
}

describe("goalThread", () => {
  it("preserves a real interruption and its recorded evidence instead of guessing execution failure", () => {
    const failure = { classification: "", message: "Durable run interrupted: lease expired", detail: "" };
    const g = goal([{ task_id: "a", plan_task_id: "T001", status: "INTERRUPTED", title: "Implement", failure }]);
    const snapshot = timeline([{ plan_task_id: "T001", title: "Implement", status: "INTERRUPTED",
      attempts: [attempt(1, "a", "INTERRUPTED", { failure })] }]);
    for (const t of [undefined, snapshot]) {
      const stop = dataPart<AttemptStop>(goalThread(g, t).messages[1], "stop");
      expect(stop).toMatchObject({
        label: "执行中断",
        nextStep: "查看执行记录，确认任务停在哪一步。",
        detail: failure.message,
      });
    }
  });

  it("still shows a generic failure for a FAILED attempt without a failure class", () => {
    const failure = { classification: "", message: "", detail: "" };
    const g = goal([{ task_id: "a", plan_task_id: "T001", status: "FAILED", title: "Implement", failure }]);
    expect(dataPart<AttemptStop>(goalThread(g).messages[1], "stop")?.label).toBe("执行失败");
  });

  it("places quota resets in the conversation by time", () => {
    const view = goalThread(goal([{ task_id: "a", plan_task_id: "T001", status: "RUNNING", title: "Implement" }]),
      { ...timeline([{ plan_task_id: "T001", title: "Implement", status: "RUNNING",
        attempts: [attempt(1, "a", "RUNNING", { started_at: "2026-11-24T04:00:00Z" })] }]),
      quota_resets: [{ account_ref: "x", provider: "codex", window: "7 days", kind: "early", used_before: 100, used_after: 0,
        observed_at: "2026-11-24T03:51:08Z", previous_resets_at: "2026-11-29T05:16:20Z", resets_at: null }] });
    expect(view.messages.map((m) => m.role)).toEqual(["user", "system", "assistant"]);
  });

  it("keeps a quota-paused attempt in history without marking it as running", () => {
    const rows = [
      { task_id: "paused", plan_task_id: "T001", status: "QUOTA_WAIT", title: "Read" },
      { task_id: "active", plan_task_id: "T002", status: "RUNNING", title: "Write" },
      { task_id: "queued", plan_task_id: "T003", status: "QUEUED", title: "Verify" },
    ];
    const view = goalThread(goal(rows), timeline(rows.map((row, index) => ({
      plan_task_id: row.plan_task_id, title: row.title, status: row.status,
      attempts: [attempt(1, row.task_id, row.status, {
        started_at: ["2026-11-01T09:00:00Z", "2026-11-01T10:00:00Z", "2026-11-01T08:00:00Z"][index],
      })],
    }))));
    expect(view.messages.slice(1).map((m) => m.id)).toEqual(["paused", "active", "queued"]);
    expect(dataPart<AttemptHeader>(view.messages[1], "attempt")?.state).toBe("waiting");
    expect(view.messages[1].status?.type).toBe("complete");
    expect(dataPart<AttemptHeader>(view.messages[3], "attempt")?.state).toBe("queued");
  });

  it("keeps earlier blocked events in order and leaves the exact newest explanation on the stop card", () => {
    const failure = { classification: "test_failed", message: "校验失败: 样本 153 缺少列", detail: "", event_id: "153" };
    const g = goal([{ task_id: "t", plan_task_id: "T001", status: "FAILED", title: "Check", failure }]);
    const progress = (id: string) => event(id, "PLAN", { progress_kind: "text", description: "样本 " + id });
    const blocked = (id: string, description: string) => event(id, "BLOCKED", { type: "EXECUTOR_FINISHED", description });
    const events = [
      progress("119"), blocked("120", "样本 120 缺少列"), progress("121"),
      blocked("122", "failure_classification=test_failed"), blocked("123", ""),
      blocked("153", "样本 153 缺少列"), progress("154"),
    ];
    const snapshot = timeline([{ plan_task_id: "T001", title: "Check", status: "FAILED",
      attempts: [attempt(1, "t", "FAILED", { failure, events, events_total: 247, events_truncated: true })] }]);
    expect(parts(goalThread(g, snapshot).messages[1])).toMatchObject([
      { type: "data-attempt" }, { type: "text", id: "119", text: "样本 119" },
      { type: "data-note", id: "120", data: { text: "执行受阻：样本 120 缺少列" } },
      { type: "text", id: "121", text: "样本 121" }, { type: "text", id: "154", text: "样本 154" },
      { type: "data-note", data: { taskId: "t", text: "只显示最近 7 条记录，共 247 条" } },
      { type: "data-stop", data: { detail: failure.message } },
    ]);
  });

  it("keeps distinct received reasons when goal detail and timeline are from different polls", () => {
    const a = { classification: "failed", message: "Executor failed: 相同说明", detail: "", event_id: "a" };
    const b = { ...a, event_id: "b" };
    const blocked = (id: string) => event(id, "BLOCKED", { type: "EXECUTOR_FINISHED", description: "相同说明" });
    const view = (failure: typeof a, timelineFailure: typeof a, ids: string[]) => {
      const g = goal([{ task_id: "t", plan_task_id: "T001", status: "FAILED", title: "Check", failure }]);
      const snapshot = timeline([{ plan_task_id: "T001", title: "Check", status: "FAILED",
        attempts: [attempt(1, "t", "FAILED", { failure: timelineFailure, events: ids.map(blocked) })] }]);
      const turn = goalThread(g, snapshot).messages[1];
      expect(dataPart<AttemptStop>(turn, "stop")?.detail).toBe(failure.message);
      return parts(turn).filter((part) => part.type === "data-note").map((part) => "id" in part ? part.id : undefined);
    };
    // Text matches, but the event identities do not.
    expect(view(b, a, ["a"])).toEqual(["a"]);
    expect(view(a, a, ["a"])).toEqual([]);
    expect(view(b, b, ["a", "b"])).toEqual(["a"]);
    // The detail poll is older: neither received event can be suppressed.
    expect(view(a, b, ["a", "b"])).toEqual(["a", "b"]);
  });

  it("retains the latest blocked note when its exact explanation is not displayed", () => {
    const blocked = event("a", "BLOCKED", { type: "EXECUTOR_FINISHED", description: "缺少列，完整原因" });
    const validation = event("b", "BLOCKED", { type: "VALIDATED", description: "failure_classification=failed" });
    const cases = [
      { failure: { classification: "failed", message: "Executor failed: 缺少列，完整原因", detail: "" }, events: [blocked] },
      { failure: { classification: "failed", message: "Executor failed: 缺少列", detail: "", event_id: "a" }, events: [blocked] },
      { failure: { classification: "failed", message: "Validation failed", detail: "", event_id: "b" }, events: [blocked, validation] },
    ];
    for (const { failure, events } of cases) {
      const g = goal([{ task_id: "t", plan_task_id: "T001", status: "FAILED", title: "Check", failure }]);
      const snapshot = timeline([{ plan_task_id: "T001", title: "Check", status: "FAILED",
        attempts: [attempt(1, "t", "FAILED", { events, failure })] }]);
      expect(parts(goalThread(g, snapshot).messages[1])).toMatchObject([
        { type: "data-attempt" }, { type: "data-note", id: "a", data: { text: "执行受阻：缺少列，完整原因" } },
        { type: "data-stop", data: { detail: failure.message } },
      ]);
    }
  });

  it("retains a past stop explanation when the attempted stop card is muted or omitted", () => {
    const failure = { classification: "failed", message: "Executor failed: 缺少列", detail: "", event_id: "a" };
    const g = goal([{ task_id: "new", plan_task_id: "T001", status: "RUNNING", title: "Check" }]);
    const events = [event("a", "BLOCKED", { type: "EXECUTOR_FINISHED", task_id: "old", description: "缺少列" })];
    for (const retry_reason of [undefined, "host_retry:restart"]) {
      const snapshot = timeline([{ plan_task_id: "T001", title: "Check", status: "RUNNING", attempts: [
        attempt(1, "old", "FAILED", { events, failure, retry_reason }), attempt(2, "new", "RUNNING"),
      ] }]);
      const [, old, current] = goalThread(g, snapshot).messages;
      expect(parts(old).slice(0, 2)).toMatchObject([
        { type: "data-attempt" }, { type: "data-note", id: "a", data: { text: "执行受阻：缺少列" } },
      ]);
      if (retry_reason) expect(dataPart(old, "stop")).toBeUndefined();
      else expect(dataPart<AttemptStop>(old, "stop")?.superseded).toBe(true);
      expect(dataPart<AttemptHeader>(current, "attempt")?.state).toBe("running");
    }
  });

  it("opens with the Owner's request, then attempts by start time across steps, unstarted last", () => {
    const g = goal([
      { task_id: "impl-2", plan_task_id: "T001", status: "READY_FOR_REVIEW", title: "Implement" },
      { task_id: "review-1", plan_task_id: "T002", status: "RUNNING", title: "Review" },
      { task_id: "verify-1", plan_task_id: "T003", status: "QUEUED", title: "Verify" },
    ]);
    const t = timeline([
      { plan_task_id: "T001", title: "Implement", status: "READY_FOR_REVIEW", attempts: [
        attempt(1, "impl-1", "FAILED", { started_at: "2026-11-01T09:00:00Z" }),
        attempt(2, "impl-2", "READY_FOR_REVIEW", { started_at: "2026-11-01T11:00:00Z" }),
      ] },
      { plan_task_id: "T002", title: "Review", status: "RUNNING", attempts: [
        attempt(1, "review-1", "RUNNING", { started_at: "2026-11-01T10:00:00Z" }),
      ] },
      // A queued attempt carries its creation time, earlier than every start: it still goes last.
      { plan_task_id: "T003", title: "Verify", status: "QUEUED", attempts: [attempt(1, "verify-1", "QUEUED", { started_at: "2026-11-01T08:30:00Z" })] },
    ]);
    const thread = goalThread(g, t);
    expect(thread.messages.map((message) => [message.role, message.id])).toEqual([
      ["user", "g-objective"],
      ["assistant", "impl-1"],
      ["assistant", "review-1"],
      ["assistant", "impl-2"],
      ["assistant", "verify-1"],
    ]);
    expect(thread.messages[0].content).toBe("Fix the upload flow");
    expect(thread.running).toBe(true);
    expect(thread.messages.find((message) => message.id === "review-1")?.status).toEqual({ type: "running" });
    expect(thread.messages.find((message) => message.id === "impl-2")?.status).toEqual({ type: "complete", reason: "stop" });
    expect(thread.steps.map((step) => step.plan_task_id)).toEqual(["T001", "T002", "T003"]);
    const queued = dataPart<AttemptHeader>(thread.messages[4], "attempt");
    expect(queued?.state).toBe("queued");
  });

  it("heads each turn with its step, attempt number, agent, start time and state", () => {
    const g = goal([{ task_id: "a2", plan_task_id: "T001", status: "RUNNING", title: "实现上传逻辑修复" }]);
    const t = timeline([{ plan_task_id: "T001", title: "实现上传逻辑修复", status: "RUNNING", attempts: [
      attempt(1, "a1", "FAILED", { started_at: "2026-11-01T09:00:00Z" }),
      attempt(2, "a2", "RUNNING", { started_at: "2026-11-01T10:00:00Z", live: { state: "WAITING" } }),
    ] }]);
    const header = dataPart<AttemptHeader>(goalThread(g, t).messages[2], "attempt");
    expect(header).toEqual({ step: "实现上传逻辑修复", attempt: 2, attempts: 2, agent: "OpenCode · codex-gpt-6.1-sol",
      startedAt: "2026-11-01T10:00:00Z", state: "running", live: "WAITING" });
  });

  it("counts adjacent empty Codex notices while preserving errors, commands and the original task", () => {
    const note = (id: string, description = "Codex activity") => event(id, "DIAGNOSTIC", { title: "Codex", description });
    const events = [note("1"), note("2"), note("3", "失败"), note("4"), note("5", "git ...[TRUNCATED]"),
      note("6", "git ...[TRUNCATED]"), note("7"), { ...note("8"), status: "FAILED" }];
    const g = goal([{ task_id: "t", plan_task_id: "S", status: "RUNNING", title: "检查" }]);
    const t = timeline([{ plan_task_id: "S", title: "检查", status: "RUNNING",
      attempts: [attempt(1, "t", "RUNNING", { events, events_total: events.length })] }]);
    const notes = parts(goalThread(g, t).messages[1]).filter(part => part.type === "data-note");
    expect(notes.map(part => "id" in part && part.id)).toEqual(["1", "3", "4", "5", "6", "7", "8"]);
    expect(notes[0]).toMatchObject({ data: { text: "收到 2 条 Codex 活动记录", taskId: "t" } });
    expect(notes[1]).toMatchObject({ data: { text: "失败" } });
    expect(events).toHaveLength(8);
  });

  it("shortens Windows launch paths only in activity notes, keeping commands and speech distinct", () => {
    const cmd = '"C:\\\\Program Files\\\\WindowsApps\\\\Codex\\\\pwsh.exe" -Command "git status ...[TRUNCATED]';
    const events = [
      event("n", "DIAGNOSTIC", { title: "Codex", description: "Codex activity" }),
      event("c", "DIAGNOSTIC", { description: cmd }),
      event("s", "DIAGNOSTIC", { description: cmd, progress_kind: "text" }),
      event("e", "DIAGNOSTIC", { description: "无法运行 " + cmd }),
    ];
    const g = goal([{ task_id: "t", plan_task_id: "S", status: "RUNNING", title: "检查" }]);
    const t = timeline([{ plan_task_id: "S", title: "检查", status: "RUNNING",
      attempts: [attempt(1, "t", "RUNNING", { events, events_total: events.length })] }]);
    const content = parts(goalThread(g, t).messages[1]);
    expect(content).toEqual(expect.arrayContaining([
      expect.objectContaining({ id: "n", data: { text: "收到 Codex 活动记录", traceOnly: true } }),
      expect.objectContaining({ id: "c", data: { text: 'PowerShell · "git status ...[TRUNCATED]', fold: "PowerShell 命令", taskId: "t" } }),
      expect.objectContaining({ id: "s", text: cmd.replace("...[TRUNCATED]", "…") }),
      expect.objectContaining({ id: "e", data: { text: expect.stringContaining("WindowsApps") } }),
    ]));
    expect(events[1].description).toBe(cmd);
  });

  it("turns tool events into tool-call parts and speech into text, in order", () => {
    const g = goal([{ task_id: "a1", plan_task_id: "T001", status: "RUNNING", title: "Implement" }]);
    const t = timeline([{ plan_task_id: "T001", title: "Implement", status: "RUNNING", attempts: [attempt(1, "a1", "RUNNING", { events: [
      event("s1", "PLAN", { progress_kind: "text", description: "I��ll read the code." }),
      event("e1", "READ", { path: "src/a.py" }),
      event("e2", "COMMAND", { command: { summary: "pytest -q", status: "DONE" } }),
      event("m1", "PLAN", { type: "ACTIVITY", title: "Model selected", description: "codex/gpt-6.1-sol [magpie-codex-gpt-6.1-sol]: escalation" }),
      event("s2", "PLAN", { progress_kind: "text", description: "…" }),
    ] })] }]);
    const content = parts(goalThread(g, t).messages[1]);
    expect(content.map((part) => part.type)).toEqual(["data-attempt", "text", "tool-call", "tool-call", "data-note"]);
    expect(content[1]).toEqual({ type: "text", id: "s1", text: "I'll read the code." });
    const read = content[2] as unknown as { toolCallId: string; toolName: string; args: ToolArgs };
    expect(read).toMatchObject({ toolCallId: "e1", toolName: "read", args: { category: "READ", detail: "src/a.py" } });
    const command = content[3] as unknown as { toolName: string; args: ToolArgs };
    expect(command).toMatchObject({ toolName: "command", args: { category: "COMMAND", detail: "pytest -q" } });
    expect((content[4] as { data: { text: string } }).data.text).toContain("codex/gpt-6.1-sol");
  });

  it("keeps speech keyed by event when a rolling window shifts identical lines", () => {
    const g = goal([{ task_id: "a", plan_task_id: "T001", status: "RUNNING", title: "Read" }]);
    function windowParts(ids: string[]) {
      const events = ids.map((id) => event(id, "PLAN", { progress_kind: "text", description: "正在检查" }));
      const t = timeline([{ plan_task_id: "T001", title: "Read", status: "RUNNING",
        attempts: [attempt(1, "a", "RUNNING", { events, events_truncated: true, events_total: 247 })] }]);
      return parts(goalThread(g, t).messages[1]).filter((part) => part.type === "text").map((part) => part.id);
    }
    expect(windowParts(["a", "b", "c"])).toEqual(["a", "b", "c"]);
    expect(windowParts(["b", "c", "d"])).toEqual(["b", "c", "d"]);
  });

  it("shows a stream observation as a note without turning it into a tool result", () => {
    const g = goal([{ task_id: "a1", plan_task_id: "T001", status: "RUNNING", title: "Implement" }]);
    const t = timeline([{ plan_task_id: "T001", title: "Implement", status: "RUNNING", attempts: [
      attempt(1, "a1", "RUNNING", {
        events: [event("obs", "DIAGNOSTIC", { progress_kind: "stream", description: "Observed stream activity" })],
        tool_actions: 2,
      }),
    ] }]);
    const content = parts(goalThread(g, t).messages[1]);
    expect(content.map((part) => part.type)).toEqual(["data-attempt", "data-note", "data-note"]);
    expect(content[1]).toMatchObject({ data: { text: "流活动（工具阶段未确认） · Observed stream activity" } });
    expect((content[2] as { data: { text: string } }).data.text).toContain("调用了 2 次工具");
  });

  it("keeps an older run's narration as text when no live speech was recorded", () => {
    const g = goal([{ task_id: "a1", plan_task_id: "T001", status: "READY_FOR_REVIEW", title: "Implement" }]);
    const t = timeline([{ plan_task_id: "T001", title: "Implement", status: "READY_FOR_REVIEW", attempts: [attempt(1, "a1", "READY_FOR_REVIEW", {
      events: [event("e1", "READ", { path: "a.py" })],
      narration: [{ timestamp: "", text: "First." }, { timestamp: "", text: "Second." }],
    })] }]);
    const content = parts(goalThread(g, t).messages[1]);
    expect(content.map((part) => part.type)).toEqual(["data-attempt", "text", "text", "tool-call"]);
    expect(content.slice(1, 3)).toEqual([{ type: "text", text: "First." }, { type: "text", text: "Second." }]);
  });

  it("adds the changed files and makes the agent's summary its last words", () => {
    const g = goal([{ task_id: "a1", plan_task_id: "T001", status: "READY_FOR_REVIEW", title: "Implement" }]);
    const t = timeline([{ plan_task_id: "T001", title: "Implement", status: "READY_FOR_REVIEW", attempts: [attempt(1, "a1", "READY_FOR_REVIEW", {
      changed_files: [{ path: "a.py", status: "modified", additions: 10, deletions: 2 }, { path: "b.py", status: "added" } as never],
      summary: "Done.\n\n- Added X...[TRUNCATED]",
    })] }]);
    const message = goalThread(g, t).messages[1];
    const content = parts(message);
    expect(content.map((part) => part.type)).toEqual(["data-attempt", "data-files", "text"]);
    expect(dataPart<AttemptFiles>(message, "files")).toEqual({ files: [
      { path: "a.py", additions: 10, deletions: 2 }, { path: "b.py", additions: 0, deletions: 0 },
    ] });
    expect(content[2]).toEqual({ type: "text", text: "Done.\n\n- Added X…" });
    expect(dataPart<AttemptHeader>(message, "attempt")?.state).toBe("done");
  });

  it("marks a stop superseded once a later attempt retried it, and current on the latest", () => {
    const g = goal([{ task_id: "a2", plan_task_id: "T001", status: "FAILED", title: "Implement",
      failure: { classification: "executor_nonzero", detail: "x", message: "" } }]);
    const t = timeline([{ plan_task_id: "T001", title: "Implement", status: "FAILED", attempts: [
      attempt(1, "a1", "FAILED", { failure: { classification: "timeout", detail: "opencode_timeout:3600", message: "" } }),
      attempt(2, "a2", "FAILED"),
    ] }]);
    const [, first, second] = goalThread(g, t).messages;
    const earlier = dataPart<AttemptStop>(first, "stop");
    const latest = dataPart<AttemptStop>(second, "stop");
    expect(earlier).toMatchObject({ superseded: true, label: "执行超过时间上限" });
    // The current attempt's failure comes from the goal detail.
    expect(latest).toMatchObject({ superseded: false, label: "执行器异常退出" });
    expect(parts(second).at(-1)?.type).toBe("data-stop");
    expect(dataPart<AttemptHeader>(second, "attempt")?.state).toBe("stopped");
  });

  it("gives a host-retried attempt no stop part and the interrupted-and-retried state", () => {
    const g = goal([{ task_id: "a2", plan_task_id: "T001", status: "RUNNING", title: "Implement" }]);
    const t = timeline([{ plan_task_id: "T001", title: "Implement", status: "RUNNING", attempts: [
      attempt(1, "a1", "FAILED", { retry_reason: "host_retry:restart", started_at: "2026-11-01T09:00:00Z",
        failure: { classification: "executor_terminated", detail: "host_restart", message: "" } }),
      attempt(2, "a2", "RUNNING", { started_at: "2026-11-01T09:05:00Z" }),
    ] }]);
    const [, retried, current] = goalThread(g, t).messages;
    expect(dataPart<AttemptHeader>(retried, "attempt")?.state).toBe("retried");
    expect(dataPart(retried, "stop")).toBeUndefined();
    expect(retried.status).toEqual({ type: "complete", reason: "stop" });
    expect(dataPart<AttemptHeader>(current, "attempt")?.state).toBe("running");
  });

  it("retains distinct reported tool phases as diagnostic notes, without inventing a tool result", () => {
    const g = goal([{ task_id: "a1", plan_task_id: "T001", status: "RUNNING", title: "Implement" }]);
    const description = "Observed session-bound OpenCode stream progress";
    const phases = ["REQUESTED", "START_REPORTED", "TERMINAL_REPORTED", "FUTURE_PHASE", undefined] as const;
    const events = phases.map((phase, index) => ({
      ...event(`obs-${index}`, "DIAGNOSTIC", { progress_kind: "stream", description }),
      ...(phase === undefined ? {} : { tool_phase: phase }),
    }) as PlatformRunActivityEvent);
    const t = timeline([{ plan_task_id: "T001", title: "Implement", status: "RUNNING", attempts: [
      attempt(1, "a1", "RUNNING", { events }),
    ] }]);
    const view = goalThread(g, t);
    const content = parts(view.messages[1]);
    expect(content.slice(1)).toEqual([
      { type: "data-note", id: "obs-0", data: { text: `工具请求已上报 · ${description}` } },
      { type: "data-note", id: "obs-1", data: { text: `工具启动已上报 · ${description}` } },
      { type: "data-note", id: "obs-2", data: { text: `工具结束已上报（成败未确认） · ${description}` } },
      { type: "data-note", id: "obs-3", data: { text: `流活动（工具阶段未确认） · ${description}` } },
      { type: "data-note", id: "obs-4", data: { text: `流活动（工具阶段未确认） · ${description}` } },
    ]);
    expect(view.running).toBe(true);
    expect(dataPart<AttemptHeader>(view.messages[1], "attempt")?.state).toBe("running");
  });

  it("shows only the request when nothing has been dispatched", () => {
    const thread = goalThread(goal([]));
    expect(thread.messages).toHaveLength(1);
    expect(thread.messages[0].role).toBe("user");
    expect(thread.running).toBe(false);
    expect(thread.steps).toEqual([]);
  });
});

it("keeps answer tables in context and falls back to the full text on malformed ranges", () => {
  const g = goal([{ task_id: "t", plan_task_id: "S", status: "READY_FOR_REVIEW", title: "核对" }]);
  const summary = "第一段\n\n| 输入 | 结果 |\n|---|---|\n| 测试 | 未通过 |\n\n最后一段";
  const table = { start: 2, end: 5, rows: [["输入", "结果"], ["测试", "未通过"]] };
  const content = (tables: typeof table[]) => parts(goalThread(g, timeline([{
    plan_task_id: "S", title: "核对", status: "READY_FOR_REVIEW",
    attempts: [attempt(1, "t", "READY_FOR_REVIEW", { summary, summary_tables: tables })],
  }])).messages[1]);
  expect(content([table]).slice(-3)).toEqual([
    { type: "text", text: "第一段" },
    expect.objectContaining({ type: "data-table", data: { rows: table.rows, source: summary.split("\n").slice(2, 5).join("\n") } }),
    { type: "text", text: "最后一段" },
  ]);
  for (const invalid of [[table, table], [{ ...table, end: 7 }], [{ ...table, rows: [["输入"], ["a", "b"]] }]]) {
    expect(content(invalid).slice(1)).toEqual([{ type: "text", text: summary }]);
  }
});

it("folds only the exact clipped prefix of the same answer and keeps errors and streams visible", () => {
  const prefix = "A careful report on the result and what remains unverified";
  const description = prefix + "...[TRUNCATED]";
  const events = [{}, { status: "FAILED" }, { task_id: "other" }, { progress_kind: "stream" }, { description: "other " + description }]
    .map((extra, i) => event(String(i), "DIAGNOSTIC", { description, ...extra }));
  const g = goal([{ task_id: "t", plan_task_id: "S", status: "READY_FOR_REVIEW", title: "Review" }]);
  const summary = prefix + " after the last change.";
  const out = parts(goalThread(g, timeline([{ plan_task_id: "S", title: "Review", status: "READY_FOR_REVIEW",
    attempts: [attempt(1, "t", "READY_FOR_REVIEW", { summary, events })] }])).messages[1]);
  const notes = out.filter(p => p.type === "data-note");
  expect(notes).toHaveLength(5);
  expect(notes[0]).toMatchObject({ data: { text: description, fold: "答复摘录", taskId: "t" } });
  for (const note of notes.slice(1)) expect(note).not.toHaveProperty("data.fold");
  expect(out.at(-1)).toEqual({ type: "text", text: summary });
});
