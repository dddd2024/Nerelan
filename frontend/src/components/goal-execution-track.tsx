import { useEffect, useId, useRef, useState, type RefObject } from "react";
import { ArrowUpRight, Check, CircleAlert, Clock3, FileCode2, Radio, Square, Activity, GitBranch, List, ChevronUp } from "lucide-react";
import { Link } from "react-router";
import type { PlatformTimelineStep, PlatformTimelineAttempt, PlatformRunActivityEvent } from "@/lib/platform-client";
import { EXECUTOR_LABELS } from "@/components/goal-progress";
import { goalObservation } from "@/components/goal-timeline";
import { failureText, meaningfulEvents, modelName, readableAgent } from "@/lib/run-explain";
import { stepTitle } from "@/lib/goal-view";
import { formatRelativeTime } from "@/lib/format";
import { activityCategoryLabel, activityTitleRestatesCategory, livenessLabel } from "@/lib/run-vocabulary";
import { runtimeMessage } from "@/lib/runtime-labels";
import "./goal-execution-track.css";

interface Props {
  steps: PlatformTimelineStep[];
  compact?: boolean;
  plan?: Array<{ id: string; dependencies: string[] }>;
  roles: Map<string, string>;
  observationFresh: boolean;
  observedAt?: number;
  /** Stable goal identity: a change of goal or view is a new baseline. */
  motionScope?: string;
  recoveringTaskId?: string;
  hasTimeline: boolean;
  /** Injected time only for deterministic rendering tests. */
  now?: number;
  onCollapse?: () => void;
  collapseRef?: RefObject<HTMLButtonElement | null>;
}

function rawLabel(raw: string) {
  switch (raw) {
    case "READY_FOR_REVIEW": return { label: "执行完成 · 待审查", tone: "done" };
    case "READY_FOR_REVIEW_FIXTURE": return { label: "演示完成 · 待审查", tone: "demo" };
    case "RUNNING": return { label: "正在执行", tone: "running" };
    case "RUNNING_FIXTURE": return { label: "演示运行中", tone: "demo" };
    case "PREPARING_WORKSPACE": return { label: "准备工作区", tone: "waiting" };
    case "VALIDATING": return { label: "验证中", tone: "waiting" };
    case "QUOTA_WAIT": return { label: runtimeMessage("QUOTA_WAIT").label, tone: "waiting" };
    case "FAILED": return { label: "执行失败", tone: "stopped" };
    case "BLOCKED": return { label: "执行阻塞", tone: "stopped" };
    case "INTERRUPTED": return { label: "执行中断", tone: "stopped" };
    case "CANCELLED": return { label: "已取消", tone: "stopped" };
    case "QUEUED": return { label: "未开始", tone: "waiting" };
    default: return { label: "状态未知", tone: "unknown" };
  }
}

export type PlanGraph = {
  nodes: Array<{ id: string; col: number; row: number; parents: string[] }>;
  edges: Array<{ from: string; to: string }>;
  cols: number;
  rows: number;
  branching: boolean;
};
const NODE_W = 178, NODE_H = 106, COL_GAP = 48, ROW_GAP = 16, MAP_RULER = 20;
/** Layout only declared dependencies, never inferred from execution ordering.
 * Refuse partial, cyclic, duplicated, or overly dense plans. */
export function buildPlanGraph(plan: Props["plan"], stepIds: string[]): PlanGraph | null {
  if (!plan?.length || plan.length > 12 || new Set(stepIds).size !== stepIds.length || plan.length !== stepIds.length) return null;
  const ids = new Set(plan.map(task => task.id));
  if (ids.size !== plan.length || stepIds.some(id => !ids.has(id))) return null;
  const incoming = new Map<string, string[]>();
  const edges: PlanGraph["edges"] = [];
  for (const task of plan) {
    if (!Array.isArray(task.dependencies) || new Set(task.dependencies).size !== task.dependencies.length ||
      task.dependencies.some(dep => dep === task.id || !ids.has(dep))) return null;
    incoming.set(task.id, [...task.dependencies]);
    for (const from of task.dependencies) edges.push({from, to:task.id});
  }
  if (!edges.length || edges.length > 24) return null;
  const rank = new Map<string, number>();
  for (let i=0; i<plan.length; i++) {
    let changed = false;
    for (const task of plan) {
      if (rank.has(task.id) || !task.dependencies.every(dep => rank.has(dep))) continue;
      rank.set(task.id, task.dependencies.length ? 1+Math.max(...task.dependencies.map(dep => rank.get(dep)!)) : 0);
      changed = true;
    }
    if (!changed) break;
  }
  if (rank.size !== plan.length) return null;
  // Until the layout has explicit obstacle-avoidance routing, a long edge
  // across a middle lane can be hidden by a node. Prefer a truthful list.
  if (edges.some(edge => rank.get(edge.to)! - rank.get(edge.from)! > 1)) return null;
  const cols = Math.max(...rank.values())+1;
  const count = new Map<number, number>();
  const nodes = plan.map(task => {
    const col = rank.get(task.id)!;
    const row = count.get(col) ?? 0;
    count.set(col,row+1);
    return {id: task.id,col,row,parents:incoming.get(task.id)!};
  });
  const rows = Math.max(...count.values());
  if (cols > 5 || rows > 3) return null;
  const outgoing = new Map<string, number>();
  for (const e of edges) outgoing.set(e.from,(outgoing.get(e.from)??0)+1);
  const branching = nodes.some(node=>node.parents.length>1 || (outgoing.get(node.id)??0)>1);
  return {nodes,edges,cols,rows,branching};
}

const workCategories = new Set(["READ", "SEARCH", "EDIT", "COMMAND", "TEST", "VERIFY"]);

function observationName(event: PlatformRunActivityEvent) {
  const actor = readableAgent(event);
  if (event.category === "VERIFY" && activityTitleRestatesCategory(event.category, event.title)) {
    return actor || activityCategoryLabel(event.category);
  }
  if (event.category !== "READ" && event.category !== "EDIT") return actor || event.title || "最近记录";
  // Keep the action first so a long actor cannot hide a change on the same file.
  const verb = activityCategoryLabel(event.category);
  const title = activityTitleRestatesCategory(event.category, event.title) ? "" : event.title;
  return [verb, actor, title !== verb && title !== actor && title].filter(Boolean).join(" · ");
}

function isWork(event: PlatformRunActivityEvent) {
  if (workCategories.has(event.category)) return true;
  if (event.type !== "EXECUTOR_PROGRESS") return false;
  if (event.category === "PLAN") return event.progress_kind === "text" || event.progress_kind === "tool";
  // Only the host's explicit tool phases distinguish server work from stream traffic.
  return event.category === "DIAGNOSTIC" && event.progress_kind === "stream"
    && "tool_phase" in event && (event.tool_phase === "REQUESTED" || event.tool_phase === "START_REPORTED" || event.tool_phase === "TERMINAL_REPORTED");
}

function observations(attempt: PlatformTimelineAttempt | undefined, now: number) {
  const events = attempt?.events ?? [];
  const ids = new Set<string>();
  const repeated = new Set<string>();
  for (const event of events) {
    if (ids.has(event.id)) repeated.add(event.id);
    ids.add(event.id);
  }
  return events.filter(event => typeof event.id === "string" && event.id.trim()
    && !repeated.has(event.id) && event.task_id === attempt?.task_id
    && typeof event.timestamp === "string" && Date.parse(event.timestamp) <= now)
    .sort((a, b) => Date.parse(a.timestamp) - Date.parse(b.timestamp));
}

export function hasFreshActivity(attempt: PlatformTimelineAttempt | undefined, fresh: boolean, now: number, recoveringTaskId?: string) {
  return isLive(attempt, observations(attempt, now).filter(isWork).at(-1), fresh, now, recoveringTaskId);
}

function isLive(attempt: PlatformTimelineAttempt | undefined, work: PlatformRunActivityEvent | undefined,
  fresh: boolean, now: number, recoveringTaskId?: string) {
  if (!fresh || !attempt?.task_id || attempt.task_id === recoveringTaskId || attempt.status !== "RUNNING"
    || attempt.executor_kind === "deterministic_fixture" || attempt.live?.state !== "ACTIVE") return false;
  const lastAlive = Date.parse(attempt.live.last_activity_at ?? "");
  // A lease renewal proves liveness only. It cannot extend the event's lifetime.
  return lastAlive <= now && now - lastAlive <= 30_000
    && !!work && now - Date.parse(work.timestamp) <= 30_000;
}

type MotionRow = { id: string; taskId?: string; raw: string; live: boolean; activity?: string; batch: number; native: boolean; blocked: boolean };
type MotionFrame = { rows: MotionRow[]; edges: PlanGraph["edges"] };
type MotionCue = { nodes: Record<string, "enter" | "complete">; edges: string[] };
type SeenActivity = { taskId?: string; latest: number; batch: number; active: boolean };
const EMPTY_MOTION: MotionCue = { nodes: {}, edges: [] };
const MOTION_MS = 1450;

/** Two fresh observations in the same visible goal are required. As snapshot
 * and timeline arrive separately, retain the last observed active attempt
 * until an actual completion/stop; never replay a recorded event. */
function useObservedMotion(frame: MotionFrame, scope: string, goalScope: string, enabled: boolean, hasTimeline: boolean) {
  const key = JSON.stringify(frame);
  const previous = useRef<{ frame: MotionFrame; scope: string; enabled: boolean } | undefined>(undefined);
  const seenGoal = useRef(goalScope);
  const seenActivity = useRef(new Map<string, SeenActivity>());
  // Unlike station events, prerequisite handoffs are one time per
  // goal, actual target attempt, and declared edge. Keep the ledger across
  // visibility/freshness/view resets while this track is mounted. A remount's
  // historical baseline below consumes prior attempts without animating them.
  const consumedHandoffs = useRef(new Set<string>());
  const [cue, setCue] = useState<MotionCue>(EMPTY_MOTION);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => { if (timer.current !== undefined) clearTimeout(timer.current); }, []);
  useEffect(() => {
    const current = JSON.parse(key) as MotionFrame;
    const prior = previous.current;
    previous.current = hasTimeline ? { frame: current, scope, enabled } : undefined;
    const seen = seenActivity.current;
    function remember(row: MotionRow) {
      const entry = seen.get(row.id);
      const known = entry?.taskId === row.taskId ? entry : undefined;
      seen.set(row.id, {taskId:row.taskId,
        latest:Math.max(known?.latest ?? -Infinity, Date.parse(row.activity!)),
        batch:Math.max(known?.batch ?? 0, row.batch),
        active:row.live || (!!known?.active && !row.blocked)});
    }
    const handoffs = consumedHandoffs.current;
    const handoffKey = (row:MotionRow, edge:PlanGraph["edges"][number]) => JSON.stringify([goalScope,row.taskId,edge.from,edge.to]);
    if (!enabled || !hasTimeline || !prior?.enabled || prior.scope !== scope) {
      if (timer.current !== undefined) { clearTimeout(timer.current); timer.current = undefined; }
      if (seenGoal.current !== goalScope) {
        seen.clear();
        seenGoal.current = goalScope;
      }
      if (hasTimeline) for (const row of current.rows) {
        // An already-started or ended historical attempt is a baseline even
        // when activity is missing. A timestamp on a pre-created queued task
        // is not proof it started: WAITING may record creation/update time.
        if (!row.native || !row.taskId || !["RUNNING","READY_FOR_REVIEW","FAILED","BLOCKED","INTERRUPTED","CANCELLED"].includes(row.raw)) continue;
        for (const edge of current.edges) if (edge.to === row.id) handoffs.add(handoffKey(row,edge));
      }
      if (hasTimeline) for (const row of current.rows) if (row.taskId && row.raw === "RUNNING" && row.activity) {
        remember(row);
      }
      setCue(EMPTY_MOTION); return;
    }
    const old = new Map(prior.frame.rows.map(row => [row.id,row]));
    const present = new Map(current.rows.map(row => [row.id,row]));
    const nodes: MotionCue["nodes"] = Object.create(null);
    const edges: string[] = [];
    for (const id of seen.keys()) if (!present.has(id)) seen.delete(id);
    for (const row of current.rows) {
      const before = old.get(row.id);
      let known = seen.get(row.id);
      if (known?.taskId !== row.taskId) { seen.delete(row.id); known = undefined; }
      // Recovery suppresses motion, not observation. Retain the attempt's
      // watermark and consume work already visible when suppression ends.
      if (!before || !row.native) {
        if (row.taskId && row.raw === "RUNNING" && row.activity) remember(row);
        continue;
      }
      // Several durable events can share the same second. Consume the entire
      // observed batch so dropping the last row cannot replay its predecessor.
      const timestamp = Date.parse(row.activity ?? "");
      const newActivity = row.live && (!known || (timestamp >= known.latest && row.batch > known.batch));
      if (newActivity) {
        nodes[row.id] = "enter";
        const incoming = current.edges.filter(edge => edge.to === row.id);
        const unconsumed = row.taskId ? incoming.filter(edge=>!handoffs.has(handoffKey(row,edge))) : [];
        // Consume the first observed handoff opportunity even if the parents
        // are not all proven complete yet. A later activity is not a new
        // handoff just because the earlier prerequisite evidence arrived late.
        if (row.taskId) for (const edge of incoming) handoffs.add(handoffKey(row,edge));
        if (unconsumed.length && incoming.every(edge => present.get(edge.from)?.raw === "READY_FOR_REVIEW" &&
          present.get(edge.from)?.native && prior.frame.edges.some(oldEdge => oldEdge.from === edge.from && oldEdge.to === edge.to))) {
          for (const edge of unconsumed) edges.push(`${edge.from}→${edge.to}`);
        }
      } else if (known?.active && before.taskId === row.taskId && before.raw !== "READY_FOR_REVIEW" && row.raw === "READY_FOR_REVIEW") {
        nodes[row.id] = "complete";
      }
      // Seeing the event consumes it even if heartbeat evidence is temporarily absent.
      if (row.raw === "RUNNING" && row.activity) {
        remember(row);
      }
      else if (known && (row.blocked || ["READY_FOR_REVIEW","FAILED","BLOCKED","INTERRUPTED","CANCELLED"].includes(row.raw))) known.active=false;
    }
    if (!Object.keys(nodes).length) {
      // Unrelated metadata cannot restart or truncate an already bounded cue;
      // a different attempt, stale/blocked state or stop removes its cue now.
      setCue(existing => {
        const kept = Object.fromEntries(Object.entries(existing.nodes).filter(([id,kind]) => {
          const row = present.get(id), before = old.get(id);
          return row?.native && row.taskId === before?.taskId && (kind === "enter" ? row.live : row.raw === "READY_FOR_REVIEW");
        }));
        const keptEdges=existing.edges.filter(edge=>current.edges.some(({from,to})=>edge===`${from}→${to}` && kept[to]==="enter" && present.get(from)?.raw==="READY_FOR_REVIEW"));
        if (Object.keys(kept).length===Object.keys(existing.nodes).length && keptEdges.length===existing.edges.length) return existing;
        return {nodes:kept,edges:keptEdges};
      });
      return;
    }
    if (timer.current !== undefined) clearTimeout(timer.current);
    setCue({ nodes, edges });
    timer.current = setTimeout(() => { setCue(EMPTY_MOTION); timer.current = undefined; }, MOTION_MS);
  }, [key, scope, goalScope, enabled, hasTimeline]);
  return enabled && hasTimeline && previous.current?.scope === scope ? cue : EMPTY_MOTION;
}

function useReducedMotion() {
  const query = "(prefers-reduced-motion: reduce)";
  const [reduced, setReduced] = useState(() => typeof window !== "undefined" && Boolean(window.matchMedia?.(query).matches));
  useEffect(() => {
    const preference = window.matchMedia?.(query);
    if (!preference) return;
    const change = (e: MediaQueryListEvent) => setReduced(e.matches);
    preference.addEventListener?.("change",change);
    return () => preference.removeEventListener?.("change",change);
  }, []);
  return reduced;
}

/** A read-only execution scorecard: actual ordered steps, no invented
 * dependencies, estimated percent, agents or activity. Motion is restricted to
 * a recent active observation; it never indicates acceptance. */
export function GoalExecutionTrack({ steps, plan, roles, observationFresh, observedAt, motionScope = "", recoveringTaskId, hasTimeline, now, onCollapse, collapseRef, compact = false }: Props) {
  const [visible, setVisible] = useState(() => typeof document === "undefined" || document.visibilityState === "visible");
  const [, setExpiryTick] = useState(0);
  const [view, setView] = useState<"rail" | "map" | null>(null);
  const arrowId = useId().replace(/:/g,"");
  const stageRef = useRef<HTMLElement>(null);
  const [stageWidth, setStageWidth] = useState<number>();
  useEffect(() => {
    const stage = stageRef.current;
    if (!stage || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(entries => {
      const width = entries[0]?.contentRect.width;
      if (width && width > 0) setStageWidth(width);
    });
    observer.observe(stage);
    return () => observer.disconnect();
  }, []);
  useEffect(() => {
    const onVisibility = () => setVisible(document.visibilityState === "visible");
    document.addEventListener("visibilitychange", onVisibility);
    return () => document.removeEventListener("visibilitychange", onVisibility);
  }, []);
  const observedNow = now ?? Date.now();
  const snapshotAge = observedAt === undefined ? 0 : observedNow - observedAt;
  const fresh = observationFresh && visible && snapshotAge >= 0 && snapshotAge < 12_000;
  // Expiry can retire observations, never admit them. React Query preserves
  // the receipt time even when the same snapshot is mounted again.
  const cutoff = Math.min(observedAt ?? observedNow, observedNow);
  // Persist first observation, not wire order. Within one timestamp a newly
  // observed ID sorts after known IDs; ties in a single batch use stable IDs.
  const [history, setHistory] = useState(() => new Map<string, {time:number; batch:number}>());
  const eventKey = (event: PlatformRunActivityEvent) => JSON.stringify([motionScope, event.task_id, event.id]);
  let ledger = history;
  for (const step of steps) {
    const attempt = step.attempts.at(-1);
    for (const event of attempt?.events ?? []) {
      if (!event.id || event.task_id !== attempt?.task_id) continue;
      const key = eventKey(event);
      if (ledger.has(key)) continue;
      if (ledger === history) ledger = new Map(history);
      const time = Date.parse(event.timestamp);
      // An invalid/future receipt remains ineligible even if re-dated.
      ledger.set(key, {time:time <= cutoff ? time : NaN, batch:history.size+1});
    }
  }
  if (ledger !== history) setHistory(ledger);
  const batch = (event: PlatformRunActivityEvent) => ledger.get(eventKey(event))!.batch;
  const rows = steps.map((step, index) => {
    const attempt = step.attempts.at(-1);
    const raw = attempt?.status ?? step.status;
    const status = step.local_save && raw === "READY_FOR_REVIEW"
      ? { label: "已保存到本机", tone: "done" } : rawLabel(raw);
    const events = observations(attempt, cutoff)
      .filter(event => ledger.get(eventKey(event))?.time === Date.parse(event.timestamp))
      .sort((a,b) => Date.parse(a.timestamp)-Date.parse(b.timestamp) || batch(a)-batch(b) || (a.id < b.id ? -1 : 1));
    const work = events.filter(isWork);
    const live = isLive(attempt, work.at(-1), fresh, observedNow, recoveringTaskId);
    const visibleEvents = new Set(meaningfulEvents(events));
    const event = events.filter(e => visibleEvents.has(e) || isWork(e)
      || (e.category === "CHECKPOINT" && e.type !== "QUEUE_CANCELLED" && e.title)).at(-1);
    const executor = compact && attempt?.executor_kind === "deterministic_fixture" ? "演示"
      : attempt?.executor_kind && (EXECUTOR_LABELS[attempt.executor_kind] ?? attempt.executor_kind);
    const agent = [executor, modelName(attempt?.binding_ref)]
      .filter(Boolean).join(" · ");
    return { step, index, attempt, raw, status, live, event, agent, work };
  });
  useEffect(() => {
    if (now !== undefined || !visible || !observationFresh) return;
    // A paused/hung query must not keep a live indicator indefinitely.
    // Schedule the next actual expiry, not a perpetual animation/progress timer.
    const t = Date.now();
    const expiries = [observedAt === undefined ? NaN : observedAt + 12_000,
      ...rows.flatMap(({attempt,work}) => [attempt?.live?.last_activity_at, work.at(-1)?.timestamp]
        .map(stamp => Date.parse(stamp ?? "") + 30_001))]
      .filter(value => Number.isFinite(value) && value > observedNow);
    if (!expiries.length) return;
    const timeout = window.setTimeout(() => setExpiryTick(value => value + 1), Math.max(0,Math.min(...expiries) - t));
    return () => window.clearTimeout(timeout);
  }, [rows, observedAt, visible, observationFresh, now, observedNow]);
  const active = rows.filter(row => row.live);
  const completed = rows.filter(row => row.raw === "READY_FOR_REVIEW");
  const demoCompleted = rows.filter(row => row.raw === "READY_FOR_REVIEW_FIXTURE");
  const stopped = rows.filter(row => row.status.tone === "stopped");
  // Completed timelines stop polling. An expired live clock is not a read error.
  const finishedView = observationFresh && rows.length > 0 && completed.length + demoCompleted.length === rows.length;
  const graph = buildPlanGraph(plan, rows.map(row=>row.step.plan_task_id));
  const graphNodes = new Map(graph?.nodes.map(node => [node.id,node]));
  const graphWidth = graph ? graph.cols*NODE_W+(graph.cols-1)*COL_GAP : 0;
  const graphHeight = graph ? MAP_RULER+graph.rows*NODE_H+(graph.rows-1)*ROW_GAP : 0;
  // A compact view has a real lane budget; don't shrink labels or silently
  // remove nodes just to squeeze a dense dependency map into a narrow surface.
  const mapAvailable = Boolean(graph && graph.rows <= 2 && graph.cols <= 4 &&
    (stageWidth === undefined || graphWidth + 18 <= stageWidth));
  const mapMode = Boolean(mapAvailable && graph && (view === "map" || (view === null && graph.branching)));
  const reducedMotion = useReducedMotion();
  const cue = useObservedMotion({ rows:rows.map(row=>({ id:row.step.plan_task_id, taskId:row.attempt?.task_id,
    raw:row.raw, live:row.live, activity:row.work.at(-1)?.timestamp, batch:row.work.length ? batch(row.work[row.work.length-1]) : 0,
    blocked:row.attempt?.live?.state === "BLOCKED", native:Boolean(row.attempt && row.attempt.executor_kind !== "deterministic_fixture" && row.attempt.task_id !== recoveringTaskId) })),
    edges:graph?.edges ?? [] }, `${motionScope}:${mapMode ? "map" : "rail"}`, motionScope, fresh && !reducedMotion, hasTimeline);
  const motionFor = (id:string, live:boolean, raw:string) => {
    const kind = cue.nodes[id];
    return kind === "enter" && live || kind === "complete" && raw === "READY_FOR_REVIEW" ? kind : undefined;
  };
  // Center each real topological depth in the available rows, so a fork and
  // join have symmetric lanes without any implied extra edges.
  const topOf = (node: PlanGraph["nodes"][number]) => {
    const inColumn = graph?.nodes.filter(other=>other.col===node.col).length ?? 1;
    return MAP_RULER+node.row*(NODE_H+ROW_GAP)+(graph ? (graph.rows-inColumn)*(NODE_H+ROW_GAP)/2 : 0);
  };
  const collapse = onCollapse && <button type="button" className="track-collapse" ref={collapseRef} aria-expanded="true"
    aria-controls="goal-track-content" onClick={onCollapse} title="收起执行轨迹" aria-label="收起执行轨迹"><ChevronUp size={18} aria-hidden="true"/></button>;
  const renderNode = ({ step, index, attempt, status, live, raw, agent, event }: typeof rows[number]) => {
    // Fresh blocked liveness can precede terminal raw status. Use the danger
    // color immediately but leave raw status and aggregate stopped count intact.
    const tone = raw === "RUNNING" && fresh && attempt?.live?.state === "BLOCKED" ? "stopped" : status.tone;
    const Icon = tone === "done" ? Check : tone === "stopped" ? CircleAlert
      : live ? Radio : raw === "RUNNING" ? Activity : status.tone === "waiting" ? Clock3 : Square;
    const detail = status.tone === "stopped" && (attempt?.failure || raw === "INTERRUPTED")
      ? failureText(attempt?.failure, raw) : undefined;
    const label = raw === "RUNNING" ? (live ? "有新活动" : !fresh || attempt?.live?.state === "ACTIVE"
      ? "活动待确认" : attempt?.live?.state ? livenessLabel(attempt.live.state) : "运行状态已记录") : status.label;
    const node = graphNodes.get(step.plan_task_id);
    const eventName = event ? observationName(event) : "";
    const observed = event ? goalObservation(event) : "";
    if (mapMode && node) {
      // Path text is displayed at filename granularity in the compact map.
      // The complete recorded value remains in the tooltip and accessible text.
      const fileName = observed && (event?.path || /^[^\s]+[\\/][^\s]+$/.test(observed))
        ? observed.split(/[\\/]/).at(-1) : undefined;
      const compact = fileName && fileName !== observed ? `…/${fileName}` : observed;
      return <li className="track-segment track-graph-node" style={{
          left:`${node.col*(NODE_W+COL_GAP)/graphWidth*100}%`, top:topOf(node),
          width:`${NODE_W/graphWidth*100}%`, height:NODE_H,
        }} data-tone={tone} data-live={String(live)} data-motion={motionFor(step.plan_task_id,live,raw)} key={step.plan_task_id} data-testid={`execution-step-${step.plan_task_id}`}>
        <div className="track-compact-head">
          <span className="track-dot" aria-hidden="true"><Icon size={14} strokeWidth={1.8}/></span>
          <span className="track-number" aria-hidden="true">{String(index+1).padStart(2,"0")}</span>
          <div className="track-state"><span title={label}>{label}</span>{attempt && step.attempts.length>1 && <span>{step.attempts.length} 次</span>}</div>
        </div>
        <h3 title={stepTitle(step.title,roles.get(step.plan_task_id)??step.plan_task_id)}>{stepTitle(step.title,roles.get(step.plan_task_id)??step.plan_task_id)}</h3>
        <span className="sr-only">前置步骤：{node.parents.length ? node.parents.map(id=>rows.find(r=>r.step.plan_task_id===id)?.step.title??id).join("、") : "无"}</span>
        <p className="track-agent" title={agent || undefined}>{agent || "执行器尚未记录"}</p>
        {detail ? <p className="track-compact-observation text-ra-status-error" title={`${detail.label} ${detail.nextStep}`}>{detail.label}{detail.nextStep ? ` · ${detail.nextStep}` : ""}</p>
          : event ? <div className="track-compact-observation" title={observed} key={event.id} data-testid={`execution-observation-${step.plan_task_id}`}>
            <span className="track-compact-event" title={eventName} aria-hidden="true">{eventName}</span>
            {compact && <span className="track-compact-detail" aria-hidden="true">{compact}</span>}
            <span className="sr-only">{eventName}：{observed}</span>
          </div> : attempt ? <p className="track-compact-observation">暂无本次活动明细</p> : <p className="track-compact-observation">暂无运行记录</p>}
        {attempt && <div className="track-actions">
          <Link to={`/runs?task=${encodeURIComponent(attempt.task_id)}`} aria-label={`查看第 ${index+1} 步运行记录`}>运行记录 <ArrowUpRight size={12} aria-hidden="true"/></Link>
          {attempt.changed_files?.length>0 && <Link to={`/tasks/${encodeURIComponent(attempt.task_id)}`}><FileCode2 size={13} aria-hidden="true"/> {attempt.changed_files.length} 个文件</Link>}
        </div>}
      </li>;
    }
    return (
              <li className="track-segment" data-tone={tone} data-live={String(live)} data-motion={motionFor(step.plan_task_id,live,raw)} key={step.plan_task_id} data-testid={`execution-step-${step.plan_task_id}`}>
                <div className="track-station" aria-hidden="true">
                  <span className="track-dot"><Icon size={15} strokeWidth={1.8}/></span>
                  <span className="track-number">{String(index + 1).padStart(2, "0")}</span>
                </div>
                <div className="track-body">
                  {compact ? (
                    <div className="track-state" aria-live="polite">
                      <Icon size={16} aria-hidden="true" />
                      <span className="truncate text-ra-text" title={agent}>{agent || "执行器尚未记录"}</span>
                      {raw !== "QUEUED" && <span>{label}</span>}
                      {attempt?.started_at && <time dateTime={attempt.started_at}>{formatRelativeTime(attempt.started_at)}创建</time>}
                    </div>
                  ) : <>
                    <div className="track-state"><span title={label}>{label}</span>{attempt && step.attempts.length > 1 && <span>{step.attempts.length} 次</span>}</div>
                    <h3 title={stepTitle(step.title,roles.get(step.plan_task_id)??step.plan_task_id)}>{stepTitle(step.title, roles.get(step.plan_task_id) ?? step.plan_task_id)}</h3>
                    <p className="track-agent" title={agent || undefined}>{agent || "执行器尚未记录"}</p>
                  </>}
                  {compact && (!hasTimeline || !fresh) && <p role="status" className="track-observation">
                    {hasTimeline ? "显示上次记录 · 暂未确认最新状态" : "尚未取得执行明细"}
                  </p>}
                  {detail && <p className="track-observation text-ra-status-error" title={`${detail.label} ${detail.nextStep}`}>{detail.label}{detail.nextStep ? ` · ${detail.nextStep}` : ""}</p>}
                  {!detail && event && !(compact && event.type === "EXECUTOR_PROGRESS" && event.progress_kind === "text") && (
                    <div className="track-observation" key={event.id} data-testid={`execution-observation-${step.plan_task_id}`}>
                      <span className={event.category === "READ" || event.category === "EDIT" ? "truncate" : undefined} title={eventName}>{eventName}</span>
                      <span title={observed}>{observed}</span>
                    </div>
                  )}
                  {!compact && attempt && !detail && !event && <p className="track-observation">暂无本次活动明细</p>}
                  {attempt && <div className="track-actions">
                    <Link to={`/runs?task=${encodeURIComponent(attempt.task_id)}`} aria-label={`查看第 ${index + 1} 步运行记录`}>运行记录 <ArrowUpRight size={12} aria-hidden="true"/></Link>
                    {attempt.changed_files?.length > 0 && <Link to={`/tasks/${encodeURIComponent(attempt.task_id)}`}><FileCode2 size={13} aria-hidden="true"/> {attempt.changed_files.length} 个文件</Link>}
                    {compact && collapse}
                  </div>}
                </div>
              </li>
    );
  };
  return (
    <section ref={stageRef} className="goal-execution-track"
      data-compact={compact ? "" : undefined}
      data-single={rows.length === 1 && !mapMode && (!plan || plan.length <= 1) ? "" : undefined}
      data-view={mapMode ? "map" : "rail"} aria-label="执行轨迹" data-testid="goal-execution-track">
      {!compact && <header className="track-heading">
        <div className="track-heading-label">
          <span className="track-mark" aria-hidden="true"><Activity size={19} strokeWidth={1.7}/></span>
          <div>
            <h2>执行轨迹</h2>
            <p>{!hasTimeline ? "尚未取得执行明细" : finishedView ? "已结束的步骤记录" : fresh ? "按计划步骤展示" : "显示上次记录 · 暂未确认最新状态"}</p>
          </div>
        </div>
        <div className="track-summary" aria-live="polite">
          {active.length > 0 && <span className="track-summary-live"><Radio size={13} aria-hidden="true"/> {active.length} 个有新活动</span>}
          {completed.length > 0 && <span>{completed.length}/{rows.length} 步执行结束{completed.every(row => row.step.local_save) ? "，已保存" : "，待审查"}</span>}
          {demoCompleted.length > 0 && <span>{demoCompleted.length} 步演示结束</span>}
          {stopped.length > 0 && <span className="text-ra-status-error">{stopped.length} 步停止</span>}
          {collapse}
        </div>
      </header>}
      {!mapAvailable && plan?.some(task=>Array.isArray(task.dependencies)&&task.dependencies.length>0) &&
        <p className="track-fallback-note">计划依赖图暂不适合完整展示，使用步骤轨迹。</p>}
      {mapAvailable && <div className="track-view-options">
        <span>{mapMode ? "计划层级 · 连线表示前置关系（非耗时）" : "按步骤顺序显示"}</span>
        <div aria-label="执行轨迹视图" role="group">
          <button type="button" aria-pressed={!mapMode} onClick={()=>setView("rail")}><List size={14} aria-hidden="true"/> 轨迹</button>
          <button type="button" aria-pressed={mapMode} onClick={()=>setView("map")}><GitBranch size={14} aria-hidden="true"/> 依赖图</button>
        </div>
      </div>}
      {rows.length === 0 ? <p className="track-empty">暂未记录计划步骤。</p> : (
        mapMode && graph ? (
          // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- Keep the named overflow region keyboard-focusable for native horizontal scrolling.
          <div className="track-graph-scroll" data-map-layout="compact" role="region" aria-label="计划依赖地图（可横向滚动）" tabIndex={0}>
            <div className="track-graph" style={{width:"100%",minWidth:graphWidth,height:graphHeight}}>
              {Array.from({length:graph.cols},(_,col)=><div key={col} className="track-map-ruler" style={{
                left:`${col*(NODE_W+COL_GAP)/graphWidth*100}%`,width:`${NODE_W/graphWidth*100}%`
              }}>计划层级 {String(col+1).padStart(2,"0")}</div>)}
              <svg className="track-edges" width="100%" height={graphHeight} viewBox={`0 0 ${graphWidth} ${graphHeight}`} preserveAspectRatio="none" aria-hidden="true" focusable="false">
                <defs><marker id={arrowId} markerWidth="9" markerHeight="9" refX="8" refY="4.5" orient="auto" markerUnits="userSpaceOnUse"><path d="M0 0 L8 4.5 L0 9 Z" fill="currentColor"/></marker></defs>
                {graph.edges.map(({from,to})=>{
                  const left=graphNodes.get(from)!,right=graphNodes.get(to)!;
                  // Fan-out and fan-in use distinct ports, ordered by declared
                  // neighbouring lane. Arrow tips therefore don't coincide.
                  const outward=graph.edges.filter(edge=>edge.from===from).sort((a,b)=>topOf(graphNodes.get(a.to)!)-topOf(graphNodes.get(b.to)!));
                  const inward=graph.edges.filter(edge=>edge.to===to).sort((a,b)=>topOf(graphNodes.get(a.from)!)-topOf(graphNodes.get(b.from)!));
                  const offset=(index:number,count:number)=>(index-(count-1)/2)*12;
                  const x1=left.col*(NODE_W+COL_GAP)+NODE_W+2,
                    y1=topOf(left)+NODE_H/2+offset(outward.findIndex(edge=>edge.to===to),outward.length);
                  const x2=right.col*(NODE_W+COL_GAP)-5,
                    y2=topOf(right)+NODE_H/2+offset(inward.findIndex(edge=>edge.from===from),inward.length);
                  const mid=(x1+x2)/2;
                  const edge=`${from}→${to}`;
                  const d=`M${x1} ${y1} C${mid} ${y1},${mid} ${y2},${x2} ${y2}`;
                  const target=rows.find(row=>row.step.plan_task_id===to);
                  const parentsDone=right.parents.every(id=>rows.some(row=>row.step.plan_task_id===id && row.raw === "READY_FOR_REVIEW" && row.attempt && row.attempt.executor_kind !== "deterministic_fixture" && row.attempt.task_id !== recoveringTaskId));
                  return <g key={edge}>
                    <path data-plan-edge={edge} d={d} fill="none" stroke="currentColor" strokeWidth="2.1" vectorEffect="non-scaling-stroke" markerEnd={`url(#${arrowId})`}/>
                    {cue.edges.includes(edge) && target?.live && parentsDone && <path data-motion-edge={edge} className="track-edge-reveal" d={d} pathLength={100} fill="none" stroke="currentColor" strokeWidth="3" strokeLinecap="round" vectorEffect="non-scaling-stroke"/>}
                  </g>;
                })}
              </svg>
              <ol aria-label="真实计划节点">{rows.map(renderNode)}</ol>
            </div>
          </div>
        ) : <ol className="track-rail" aria-label="计划步骤顺序">{rows.map(renderNode)}</ol>
      )}
    </section>
  );
}
