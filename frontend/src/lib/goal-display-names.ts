import { useMemo, useSyncExternalStore } from "react";

const STORAGE_KEY = "nerelan.goal-display-names.v1";
const CHANGED = "nerelan:goal-display-names";
export const GOAL_DISPLAY_NAME_MAX = 48;

function snapshot(): string {
  try {
    return window.localStorage.getItem(STORAGE_KEY) ?? "{}";
  } catch {
    return "{}";
  }
}

function subscribe(refresh: () => void) {
  function onStorage(event: StorageEvent) {
    if (event.key === STORAGE_KEY || event.key === null) refresh();
  }
  window.addEventListener(CHANGED, refresh);
  window.addEventListener("storage", onStorage);
  return () => {
    window.removeEventListener(CHANGED, refresh);
    window.removeEventListener("storage", onStorage);
  };
}

function decode(raw: string): Map<string, string> {
  try {
    const value: unknown = JSON.parse(raw);
    if (typeof value !== "object" || value === null || Array.isArray(value)) return new Map();
    return new Map(Object.entries(value).filter((entry): entry is [string, string] =>
      typeof entry[1] === "string" && entry[1].trim().length > 0 && entry[1].length <= GOAL_DISPLAY_NAME_MAX));
  } catch {
    return new Map();
  }
}

export function useGoalDisplayNames(): ReadonlyMap<string, string> {
  const raw = useSyncExternalStore(subscribe, snapshot, () => "{}");
  return useMemo(() => decode(raw), [raw]);
}

/** Empty names restore the source title. This is a browser preference, not an API write. */
export function saveGoalDisplayName(goalId: string, value: string): boolean {
  const name = value.replace(/\s+/g, " ").trim();
  if (name.length > GOAL_DISPLAY_NAME_MAX) return false;
  try {
    const names = decode(window.localStorage.getItem(STORAGE_KEY) ?? "{}");
    if (name) names.set(goalId, name);
    else names.delete(goalId);
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(Object.fromEntries(names)));
    window.dispatchEvent(new Event(CHANGED));
    return true;
  } catch {
    return false;
  }
}
