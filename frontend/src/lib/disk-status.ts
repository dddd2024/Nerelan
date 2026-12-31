import type { DiskState } from "@/lib/platform-client";

type Disk = DiskState | null | undefined;

const gb = (value: number) => `${Number(value.toFixed(value < 10 ? 2 : 0))} GB`;

/** "磁盘剩 4.8 GB（共 100 GB）"; empty when the host could not read it. */
export function diskFreeLine(disk: Disk): string {
  if (!disk || disk.free_gb === null) return "";
  return `磁盘剩 ${gb(disk.free_gb)}${disk.total_gb ? `（共 ${gb(disk.total_gb)}）` : ""}`;
}

/** Why no new task starts and what ends it; empty when dispatch is not held. */
export function diskHoldLine(disk: Disk): string {
  if (!disk?.hold) return "";
  const waiting = disk.waiting_task_count > 0 ? `，${disk.waiting_task_count} 个任务等待中` : "";
  const free = disk.free_gb === null ? "剩余空间暂时读不到" : diskFreeLine(disk);
  // Between the floor and the resume level the hold is still on, but space is no longer below the floor.
  const below = disk.free_gb !== null && disk.free_gb < disk.floor_gb ? `，低于下限 ${gb(disk.floor_gb)}` : "";
  return `磁盘空间不足，暂停启动新任务${waiting} · ${free}${below}。正在运行的任务继续；空间恢复到 ${gb(disk.resume_gb)} 后自动继续，不消耗重试次数。`;
}

/** A host-wide hold is not evidence that a particular task is waiting. */
export function taskDiskHoldLine(disk: Disk, queued: string[]): string {
  if (!disk?.hold || !queued.length) return "";
  const known = disk.waiting_task_ids ?? [];
  if (queued.some(id => known.includes(id))) return diskHoldLine(disk);
  return disk.waiting_task_count > known.length
    ? "磁盘空间不足，部分任务暂停启动。等待名单不完整，无法确认当前任务是否受影响。释放空间至 " + gb(disk.resume_gb) + " 后自动恢复。"
    : "";
}
