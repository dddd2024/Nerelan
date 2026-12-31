import { useEffect } from "react";
import { useLocation } from "react-router";

const EXACT_TITLES: Record<string, string> = {
  "/": "Nerelan — 我的项目",
  "/goals": "目标 — Nerelan",
  "/tasks": "任务 — Nerelan",
  "/approvals": "审批与继续 — Nerelan",
  "/runs": "运行记录 — Nerelan",
  "/inbox": "想法收件箱 — Nerelan",
  "/roadmap": "路线图 — Nerelan",
  "/accounts": "账号与额度 — Nerelan",
  "/settings": "设置 — Nerelan",
  "/settings/resources": "AI 资源与账号 — Nerelan",
  "/settings/models": "模型与路由 — Nerelan",
  "/settings/usage": "用量与额度 — Nerelan",
  "/settings/agents": "Agent 与执行 — Nerelan",
  "/settings/appearance": "外观 — Nerelan",
  "/settings/advanced": "高级配置 — Nerelan",
};

export function getRouteTitle(pathname: string): string {
  const normalized = pathname !== "/" ? pathname.replace(/\/+$/, "") : "/";
  if (EXACT_TITLES[normalized]) return EXACT_TITLES[normalized];
  if (/^\/tasks\/[^/]+$/.test(normalized)) return "任务详情 — Nerelan";
  return "页面未找到 — Nerelan";
}

export function RouteDocumentTitle() {
  const { pathname } = useLocation();
  useEffect(() => {
    const title = getRouteTitle(pathname);
    const daily = /^[0-9a-f]{40}$/.test(import.meta.env.VITE_NERELAN_DAILY_SHA ?? "");
    document.title = import.meta.env.MODE === "mock" ? `演示模式 · ${title}` : daily ? "日常版 · " + title : title;
  }, [pathname]);
  return null;
}
