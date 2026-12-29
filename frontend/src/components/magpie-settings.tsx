import { useEffect, useState } from "react";
import { getDefaultModelControlClient, type ModelControlClient, type MagpieSettings, type MagpieRuntime } from "@/lib/model-control-client";

const MAGPIE_STATUS_LABELS: Record<string, string> = {
  MAGPIE_DISABLED: "未启用",
  ALREADY_RUNNING: "运行中",
  STARTED: "已启动",
  START_FAILED: "启动失败",
  UNREACHABLE: "无法连接",
};

function formatMagpieStatus(status: string): string {
  return MAGPIE_STATUS_LABELS[status] ?? (status || "未知");
}

function formatProbeTime(value: string | null): string {
  if (!value) return "从未";
  const parsed = Date.parse(value);
  if (!Number.isFinite(parsed)) return value;
  return new Date(parsed).toLocaleString("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

export function MagpieSettingsEditor({ client = getDefaultModelControlClient() }: {
  client?: Pick<ModelControlClient, "getMagpie" | "saveMagpie">;
}) {
  const [settings, setSettings] = useState<MagpieSettings | null>(null);
  const [runtime, setRuntime] = useState<MagpieRuntime | null>(null);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState<MagpieSettings | null>(null);
  const matchesSaved = saved && settings && saved.enabled === settings.enabled
    && saved.executable === settings.executable && saved.base_url === settings.base_url;
  useEffect(() => {
    let active = true;
    async function refresh() {
      try {
        const state = await client.getMagpie();
        if (!active) return;
        setSettings(current => current ?? state.settings);
        setRuntime(state.runtime);
      } catch (cause) {
        if (active) setError(cause instanceof Error ? cause.message : String(cause));
      }
    }
    void refresh();
    const timer = setInterval(() => void refresh(), 60_000);
    return () => { active = false; clearInterval(timer); };
  }, [client]);
  async function save() {
    setError(""); setSaved(null); setSaving(true);
    try {
      if (!settings) return;
      await client.saveMagpie(settings);
      // The fields remain editable during the request. Acknowledge only the submitted draft.
      setSaved(settings);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally { setSaving(false); }
  }
  return <section aria-label="Magpie" className="space-y-3 rounded-lg border border-ra-border p-4 text-sm text-ra-text">
    <h2 className="font-medium">Magpie</h2>
    {runtime && <div role="status" className="space-y-1 text-xs text-ra-text-secondary">
      <p>状态：{formatMagpieStatus(runtime.status)}{runtime.reason ? `（${runtime.reason}）` : ""}</p>
      <p>上次检测：{formatProbeTime(runtime.last_probe_at)}</p>
      <p>提供模型数：{runtime.model_count}</p>
    </div>}
    {settings && <>
      <label className="flex items-center gap-2 text-xs text-ra-text">
        <input type="checkbox" checked={settings.enabled}
          onChange={e => setSettings({ ...settings, enabled: e.target.checked })} />
        随 Nerelan 启动 Magpie
      </label>
      <label className="block text-xs text-ra-text-secondary">
        Magpie 可执行文件路径
        <input className="mt-1 block w-full rounded border border-ra-border bg-ra-input p-2 text-sm text-ra-text" value={settings.executable}
          placeholder={"F:\\magpie\\magpie.exe"} onChange={e => setSettings({ ...settings, executable: e.target.value })} />
      </label>
      <label className="block text-xs text-ra-text-secondary">
        Magpie 服务地址
        <input className="mt-1 block w-full rounded border border-ra-border bg-ra-input p-2 text-sm text-ra-text" value={settings.base_url}
          onChange={e => setSettings({ ...settings, base_url: e.target.value })} />
      </label>
      <button type="button" disabled={saving} onClick={() => void save()}
        className="inline-flex min-h-8 items-center rounded-md border border-ra-border bg-ra-base px-3 text-xs font-medium text-ra-text hover:bg-ra-light/60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent disabled:opacity-60">
        {saving ? "保存中…" : "保存 Magpie 设置"}
      </button>
      <p className="text-xs text-ra-text-tertiary">更改将在下次主机检查时生效（60 秒内）。Nerelan 不会主动停止 Magpie。</p>
      {saved && <p role="status" className={matchesSaved ? "text-xs text-ra-status-running" : "text-xs text-ra-text-secondary"}>
        {matchesSaved ? "Magpie 设置已保存。" : "上次提交已保存，当前修改尚未保存。"}
      </p>}
    </>}
    {error && <p role="alert" className="text-xs text-ra-status-error">{error}</p>}
  </section>;
}
