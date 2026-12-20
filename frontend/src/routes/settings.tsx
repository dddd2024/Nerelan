import { MagpieSettingsEditor } from "@/components/magpie-settings";
import { useEffect, useMemo, useState } from "react";
import { Plus, RefreshCw, Settings } from "lucide-react";
import { Link } from "react-router";
import { ConnectionBindingEditor, executorManagedAuth, externalSessionStatusLabel } from "@/components/connection-binding-editor";
import {
  useBindings,
  useConnections,
  useDeleteBinding,
  useDeleteConnection,
  useExecutors,
  useTestConnection,
  useBindConnectionModels,
  useListConnectionModels,
  useUpsertBinding,
  useUpsertConnection,
} from "@/hooks/use-model-access";
import type {
  AccountAuthStatus,
  Binding,
  Connection,
  ConnectionInput,
  ConnectionProbeResult,
} from "@/schemas/model-access";
import type { BindingInput } from "@/schemas/model-access";
import { cn } from "@/lib/cn";
import { getDefaultModelControlClient } from "@/lib/model-control-client";
import { ThemeSelector } from "@/components/theme-selector";
import { AgentTeamEditor } from "@/components/agent-team-editor";
import { ResourceOverview } from "@/components/resource-overview";
import { SettingsMigrationStatus } from "@/components/settings-migration-status";
import { BindingList } from "@/components/binding-list";
import { ModelCatalog } from "@/components/model-catalog";
import { usePlatformStatus } from "@/hooks/use-platform";
import { prepareDesktopAssistant } from "@/lib/platform-client";
import { assistantState } from "@/components/desktop-assistants";
import { listUsableExecutors } from "@/lib/usable-executors";

type EditorView = "connection" | "binding";

/* "all" is the legacy single page kept for direct embedding and its tests.
   The routed subpages narrow it: resources own connections and accounts,
   models own bindings, and advanced keeps the combined raw editor reachable
   while the Magpie route migration is incomplete. */
export type SettingsSection = "all" | "resources" | "models" | "advanced";

const SECTION_HEADINGS: Record<SettingsSection, string> = {
  all: "连接与绑定",
  resources: "AI 资源与账号",
  models: "模型与路由",
  advanced: "高级配置",
};

export function SettingsPage({ section = "all" }: { section?: SettingsSection }) {
  if (section === "resources") return <AssistantSettings />;
  return <ManualSettings section={section} />;
}

function executorStatusLabel(raw: string | undefined): string {
  switch (raw) {
    case "managed_login_ready": return "可用";
    case "managed_login_unavailable": return "未登录";
    case "cli_unavailable": return "未安装";
    case "cli_incompatible": return "版本不兼容";
    default: return "暂不可用";
  }
}

function AssistantSettings() {
  const statusQuery = usePlatformStatus();
  const executorsQuery = useExecutors();
  const [rechecking, setRechecking] = useState(false);
  const status = statusQuery.data?.desktop_assistants;
  const usableSet = new Set(listUsableExecutors(status, executorsQuery.data).map((item) => item.id));
  if (statusQuery.isPending) return <p role="status" className="p-5">正在查看本机助手…</p>;
  if (!status || !Object.keys(status).length) return <ManualSettings section="resources" />;
  const recheck = async () => {
    if (rechecking) return;
    setRechecking(true);
    try {
      const targets = (["codex", "claude_code"] as const).filter((key) => Boolean(status[key]));
      for (const key of targets) {
        try {
          await prepareDesktopAssistant(key);
        } catch {
          // Host still records the updated readiness observation before returning 409.
        }
      }
      await Promise.all([statusQuery.refetch(), executorsQuery.refetch()]);
    } finally {
      setRechecking(false);
    }
  };
  return (
    <main data-testid="settings-page" className="h-full overflow-auto bg-ra-workspace px-5 py-6">
      <div className="mx-auto max-w-2xl">
        <Link to="/settings" className={NOTE_LINK}>← 返回设置</Link>
        <div className="mt-5 flex flex-wrap items-center justify-between gap-3">
          <h1 className="text-xl font-semibold text-ra-text">本机 AI 助手</h1>
          <button
            type="button"
            data-testid="recheck-executors"
            disabled={rechecking}
            onClick={() => void recheck()}
            className="inline-flex min-h-9 items-center gap-1.5 rounded-lg border border-ra-border bg-ra-base px-3 text-xs font-medium text-ra-text hover:bg-ra-light/60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent disabled:opacity-60"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${rechecking ? "animate-spin" : ""}`} aria-hidden="true" />
            {rechecking ? "检测中…" : "重新检测"}
          </button>
        </div>
        <p className="mt-2 text-sm leading-6 text-ra-text-secondary">
          这里集中显示各执行器的真实检测状态；首页只展示当前可用的执行器。无需在这里输入密码或密钥。
        </p>
        <ul className="my-5 divide-y divide-ra-border border-y border-ra-border">
          {(["codex", "claude_code"] as const).map((key) => status[key] && (
            <li key={key} className="py-4">
              <div className="flex items-center justify-between gap-2">
                <h2 className="font-medium text-ra-text">{key === "codex" ? "Codex" : "Claude Code"}</h2>
                <span className="text-xs text-ra-text-secondary">
                  {usableSet.has(key) ? "可用" : executorStatusLabel(status[key])}
                </span>
              </div>
              <p className="mt-1 text-sm text-ra-text-secondary">{assistantState(status[key])}</p>
              {status[key] === "managed_login_unavailable" && (
                <p className="mt-1 text-sm text-ra-text-secondary">
                  {key === "codex" ? "先用 ChatGPT 账号登录 Codex。" : "先打开 Claude Code，用 Claude 账号登录。"}
                  登录后点击上方“重新检测”。
                </p>
              )}
              {status[key] === "cli_unavailable" && (
                <p className="mt-1 text-sm text-ra-text-secondary">
                  {key === "codex" ? "请先安装 Codex CLI。" : "请先安装 Claude Code CLI。"}
                  安装完成后点击上方“重新检测”。
                </p>
              )}
            </li>
          ))}
          <li key="opencode" className="py-4">
            <div className="flex items-center justify-between gap-2">
              <h2 className="font-medium text-ra-text">OpenCode</h2>
              <span className="text-xs text-ra-text-secondary">
                {executorsQuery.isPending
                  ? "检测中…"
                  : executorsQuery.isError
                    ? "状态读取失败"
                    : usableSet.has("opencode")
                      ? "可用"
                      : "未安装或不可用"}
              </span>
            </div>
            {!executorsQuery.isPending && !executorsQuery.isError && !usableSet.has("opencode") && (
              <p className="mt-1 text-sm text-ra-text-secondary">
                请确认本机已安装 OpenCode CLI 后重启 Nerelan 重新检测。
              </p>
            )}
          </li>
        </ul>
        <Link to="/" className={NOTE_LINK}>回首页选择助手</Link>
        <details className="mt-8">
          <summary className="cursor-pointer text-sm text-ra-text-secondary">其他服务和手动设置</summary>
          <ManualSettings section="resources" embedded />
        </details>
      </div>
    </main>
  );
}

function ManualSettings({ section, embedded = false }: { section: SettingsSection; embedded?: boolean }) {
  const lockedView: EditorView | null =
    section === "resources" ? "connection" : section === "models" ? "binding" : null;
  /* The model section is a read-only catalog: the host still stores
     Bindings, but hand-editing them is an advanced compatibility task
     (#1269), not the normal way to add a model. */
  const showLegacyEditor = section !== "models";
  const connectionsQuery = useConnections();
  const connectionsMutation = useUpsertConnection();
  const deleteConnMutation = useDeleteConnection();
  const executorsQuery = useExecutors();
  const bindingsQuery = useBindings();
  const bindingsMutation = useUpsertBinding();
  const deleteBindingMutation = useDeleteBinding();

  const connections = useMemo(
    () => connectionsQuery.data ?? [],
    [connectionsQuery.data],
  );
  const executors = useMemo(
    () => executorsQuery.data ?? [],
    [executorsQuery.data],
  );
  const bindings = useMemo(
    () => bindingsQuery.data ?? [],
    [bindingsQuery.data],
  );

  const [view, setView] = useState<EditorView>(lockedView ?? "connection");
  const [selectedConnId, setSelectedConnId] = useState<string | null>(null);
  const [selectedBindId, setSelectedBindId] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [status, setStatus] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [connProbeResult, setConnProbeResult] = useState<ConnectionProbeResult | null>(null);
  const [accountAuthState, setAccountAuthState] = useState<AccountAuthStatus | null>(null);
  const [accountAuthPending, setAccountAuthPending] = useState(false);

  const testConnectionMutation = useTestConnection();
  const listConnectionModelsMutation = useListConnectionModels();
  const bindConnectionModelsMutation = useBindConnectionModels();

  useEffect(() => {
    if (creating) return;
    if (view === "connection") {
      if (selectedConnId && connections.some((c) => c.connectionId === selectedConnId)) return;
      setSelectedConnId(
        connections.find((c) => c.enabled)?.connectionId ?? connections[0]?.connectionId ?? null,
      );
    } else {
      if (selectedBindId && bindings.some((b) => b.bindingId === selectedBindId)) return;
      setSelectedBindId(
        bindings.find((b) => b.enabled)?.bindingId ?? bindings[0]?.bindingId ?? null,
      );
    }
  }, [view, creating, connections, bindings, selectedConnId, selectedBindId]);

  const selectedConnection = useMemo<Connection | null>(
    () => connections.find((c) => c.connectionId === selectedConnId) ?? null,
    [connections, selectedConnId],
  );

  const selectedBinding = useMemo<Binding | null>(
    () => bindings.find((b) => b.bindingId === selectedBindId) ?? null,
    [bindings, selectedBindId],
  );

  const busy =
    connectionsMutation.isPending ||
    deleteConnMutation.isPending ||
    bindingsMutation.isPending ||
    deleteBindingMutation.isPending ||
    testConnectionMutation.isPending;

  function clearMessages() {
    setStatus(null);
    setError(null);
    setConnProbeResult(null);
    setAccountAuthState(null);
  }

  /* The three list reads share one failure surface so the page states the
     problem once instead of scattering three separate alerts. */
  const failedReads = [
    connectionsQuery.isError ? "连接" : null,
    executorsQuery.isError ? "执行器" : null,
    bindingsQuery.isError ? "绑定" : null,
  ].filter((value): value is string => value !== null);
  const loadFailureCount = failedReads.length;
  const loadFailureMessage = `无法读取${failedReads.join("、")}；下面显示的不是真实数据。`;

  function retryFailedLoads() {
    if (connectionsQuery.isError) void connectionsQuery.refetch();
    if (executorsQuery.isError) void executorsQuery.refetch();
    if (bindingsQuery.isError) void bindingsQuery.refetch();
  }

  async function handleConnectionSave(input: ConnectionInput) {
    setStatus(null);
    setError(null);
    try {
      const saved = await connectionsMutation.mutateAsync({ input, createOnly: creating });
      setCreating(false);
      setSelectedConnId(saved.connectionId);
      setConnProbeResult(null);
      setStatus("连接已保存");
    } catch (cause) {
      setError(errorMessage(cause));
      throw cause;
    }
  }

  async function handleConnectionTest(connectionId: string) {
    setStatus(null);
    setError(null);
    setConnProbeResult(null);
    try {
      const result = await testConnectionMutation.mutateAsync(connectionId);
      setConnProbeResult(result);
      if (result.ok) {
        setStatus("连接验证成功");
      }
    } catch (cause) {
      setError(errorMessage(cause));
    }
  }

  async function handleConnectionModelsFetch(connectionId: string) {
    return listConnectionModelsMutation.mutateAsync(connectionId);
  }

  async function handleBindAllModels(connectionId: string, modelIds: string[], executorId: string) {
    return bindConnectionModelsMutation.mutateAsync({ connectionId, modelIds, executorId });
  }

  async function handleAccountAuthStart(connectionId: string) {
    setError(null);
    setStatus(null);
    setAccountAuthState(null);
    setAccountAuthPending(true);
    try {
      const result = await getDefaultModelControlClient().startAccountAuth(connectionId);
      setAccountAuthState(result);
      if (result.authorizationUrl) {
        window.open(result.authorizationUrl, "_blank", "noopener,noreferrer");
      }
    } catch (cause) {
      await reconcileAccountAuthFailure(connectionId, cause);
    } finally {
      setAccountAuthPending(false);
    }
  }

  async function handleAccountAuthComplete(connectionId: string, code?: string) {
    setError(null);
    setStatus(null);
    setAccountAuthPending(true);
    try {
      const result = await getDefaultModelControlClient().completeAccountAuth(
        connectionId,
        code,
      );
      setAccountAuthState(result);
      await connectionsQuery.refetch();
      setStatus(
        result.status === "authenticated"
          ? "OpenAI / ChatGPT（GPT）账号已登录"
          : "授权已完成，正在等待 OpenCode 会话复核",
      );
    } catch (cause) {
      await reconcileAccountAuthFailure(connectionId, cause);
      throw cause;
    } finally {
      setAccountAuthPending(false);
    }
  }

  async function reconcileAccountAuthFailure(connectionId: string, cause: unknown) {
    // Discard stale authorization links even if the status request also fails.
    setAccountAuthState(null);
    try {
      const latest = await getDefaultModelControlClient().getAccountAuthStatus(connectionId);
      setAccountAuthState(latest);
      setError(
        latest.status === "failed"
          ? "账号登录未完成。请检查服务端网络配置，然后重新点击浏览器登录。"
          : errorMessage(cause),
      );
    } catch {
      setError("暂时无法确认登录状态，请稍后重试。浏览器授权成功不代表账号连接已完成。");
    }
    await connectionsQuery.refetch();
  }

  async function handleAccountAuthCancel(connectionId: string) {
    setError(null);
    setAccountAuthPending(true);
    try {
      setAccountAuthState(
        await getDefaultModelControlClient().cancelAccountAuth(connectionId),
      );
    } catch (cause) {
      setError(errorMessage(cause));
      throw cause;
    } finally {
      setAccountAuthPending(false);
    }
  }

  async function handleAccountAuthLogout(connectionId: string) {
    setError(null);
    setAccountAuthPending(true);
    try {
      setAccountAuthState(
        await getDefaultModelControlClient().logoutAccountAuth(connectionId),
      );
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setAccountAuthPending(false);
    }
  }

  async function handleBindingSave(input: BindingInput) {
    clearMessages();
    try {
      const saved = await bindingsMutation.mutateAsync(input);
      setCreating(false);
      setSelectedBindId(saved.bindingId);
      setStatus("绑定已保存");
    } catch (cause) {
      setError(errorMessage(cause));
    }
  }

  async function handleConnectionDelete(connectionId: string) {
    clearMessages();
    try {
      await deleteConnMutation.mutateAsync(connectionId);
      setCreating(false);
      setSelectedConnId(null);
      setStatus("连接已删除");
    } catch (cause) {
      setError(errorMessage(cause));
    }
  }

  async function handleBindingDelete(bindingId: string) {
    clearMessages();
    try {
      await deleteBindingMutation.mutateAsync(bindingId);
      setCreating(false);
      setSelectedBindId(null);
      setStatus("绑定已删除");
    } catch (cause) {
      setError(errorMessage(cause));
    }
  }

  function switchView(next: EditorView) {
    clearMessages();
    setView(next);
    setCreating(true);
    setSelectedConnId(null);
    setSelectedBindId(null);
  }

  const editorBusy = busy || accountAuthPending;
  const Container = embedded ? "section" : "main";

  return (
    <Container
      data-testid={embedded ? "manual-settings" : "settings-page"}
      className={cn(
        "h-full overflow-auto bg-ra-workspace px-4 py-4 custom-scrollbar",
        "lg:px-7 lg:py-7",
      )}
    >
      {/*
       * Settings keeps its own compact header on purpose: this surface has its
       * own density contract (see the Settings density test), so it does not
       * adopt the larger shared page-title scale. What it did need fixing was
       * the missing `<main>` landmark, the `bg-transparent` surface that broke
       * the workspace token, and a page title rendered in *secondary* colour
       * as if it were de-emphasised metadata.
       */}
      <div className="mx-auto flex w-full max-w-5xl flex-col gap-4">
        {section !== "all" && !embedded ? (
          <Link to="/settings" className="self-start text-sm text-ra-text-tertiary hover:text-ra-text hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent">
            ← 返回设置
          </Link>
        ) : null}
        <header className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
          <div>
            <div className="flex items-center gap-2">
              <Settings className="h-5 w-5 text-ra-text-tertiary" />
              <h1 className="text-lg font-medium text-ra-text">
                {SECTION_HEADINGS[section]}
              </h1>
            </div>
            <p className="mt-2 max-w-2xl text-sm leading-6 text-ra-text-secondary">
              {section === "models"
                ? "主机当前可以派发的模型，以及它自己观测到的执行结果。手动编辑绑定在「高级配置」里。"
                : executors.some((executor) => executor.executorId === "codex" || executor.executorId === "claude_code")
                ? "管理 Model Control 连接与 OpenCode / Codex / Claude Code 绑定；ChatGPT 与 Claude 账号由各自 CLI 持久登录。"
                : "管理 Model Control 连接与 OpenCode 绑定。"}API Key 仅通过模型控制服务传输，
              不写入浏览器存储。
            </p>
          </div>
          <div className="flex shrink-0 flex-wrap gap-2">
            {showLegacyEditor && lockedView !== "binding" ? <button
              type="button"
              onClick={() => switchView("connection")}
              className={cn(
                "inline-flex items-center justify-center gap-2 rounded-md",
                "px-3 py-2 text-sm font-medium",
                view === "connection"
                  ? "bg-ra-accent text-ra-base hover:bg-ra-accent-hover"
                  : "border border-ra-border text-ra-text-secondary hover:bg-ra-tertiary",
              )}
            >
              <Plus className="h-4 w-4" aria-hidden="true" />
              新建连接
            </button> : null}
            {showLegacyEditor && lockedView !== "connection" ? <button
              type="button"
              onClick={() => switchView("binding")}
              className={cn(
                "inline-flex items-center justify-center gap-2 rounded-md",
                "px-3 py-2 text-sm font-medium",
                view === "binding"
                  ? "bg-ra-accent text-ra-base hover:bg-ra-accent-hover"
                  : "border border-ra-border text-ra-text-secondary hover:bg-ra-tertiary",
              )}
            >
              <Plus className="h-4 w-4" aria-hidden="true" />
              新建绑定
            </button> : null}
          </div>
        </header>

        <p
          data-testid="settings-credential-note"
          className="max-w-3xl text-xs leading-5 text-ra-text-tertiary"
        >
          浏览器不会把 API Key 写入 localStorage、sessionStorage 或任务数据。
          绑定只保存执行器、连接和 Model ID 引用，不包含凭据。
        </p>

        <SectionNote section={section} />

        {status && (
          <p role="status" className="text-sm text-ra-status-running">
            {status}
          </p>
        )}
        {error && (
          <p role="alert" className="text-sm text-ra-status-error">
            {error}
          </p>
        )}

        {/* A failed read must never be rendered as an empty collection: the
            page previously fell straight through to "还没有连接。/ 还没有绑定。",
            which asserts "you have none" when the truth may be "the request
            failed". Failures are stated once, here, with an explicit retry, and
            the two lists below repeat the reason in place of their empty text. */}
        {loadFailureCount > 0 && (
          <div
            data-testid="settings-load-error"
            role="alert"
            className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded-md border border-ra-status-error/40 bg-ra-status-error/5 px-3 py-2 text-sm text-ra-status-error"
          >
            <span>{loadFailureMessage}</span>
            <button
              type="button"
              data-testid="settings-load-retry"
              onClick={retryFailedLoads}
              className="inline-flex min-h-6 items-center rounded px-1.5 text-xs font-medium underline underline-offset-2 focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent"
            >
              重试
            </button>
          </div>
        )}

        {section === "all" ? <ThemeSelector /> : null}

        {showLegacyEditor ? (
        <div
          data-testid="settings-model-access-layout"
          className="grid min-h-0 grid-cols-1 items-start gap-5 lg:grid-cols-[224px_minmax(0,1fr)]"
        >
          <aside
            data-testid="settings-model-access-index"
            className="flex min-w-0 flex-col gap-1 self-start lg:pr-2"
          >
            {lockedView !== "binding" ? <>
            <h2 className="px-2 text-xs font-semibold text-ra-text-tertiary">
              连接
            </h2>
            {(connectionsQuery.isLoading || executorsQuery.isLoading) && (
              <p className="px-2 py-2 text-sm text-ra-text-tertiary">正在加载…</p>
            )}
            {connectionsQuery.isError ? (
              <p
                data-testid="settings-connections-error"
                role="alert"
                className="px-2 py-2 text-sm text-ra-status-error"
              >
                无法读取连接：{errorMessage(connectionsQuery.error)}
              </p>
            ) : connections.length === 0 && !connectionsQuery.isLoading ? (
              <p className="px-2 py-2 text-sm text-ra-text-tertiary">
                还没有连接。
              </p>
            ) : (
              connections.map((conn) => (
                <button
                  key={conn.connectionId}
                  type="button"
                  data-testid={`connection-item-${conn.connectionId}`}
                  onClick={() => {
                    clearMessages();
                    setView("connection");
                    setCreating(false);
                    setSelectedConnId(conn.connectionId);
                  }}
                  className={cn(
                    "flex w-full flex-col gap-0.5 rounded-md px-2 py-1.5 text-left transition-colors",
                    "focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent",
                    view === "connection" && !creating && selectedConnId === conn.connectionId
                      ? "bg-ra-tertiary"
                      : "hover:bg-ra-tertiary/70",
                  )}
                >
                  <span className="flex w-full items-center gap-2">
                    <span className="truncate text-sm font-medium text-ra-text">
                      {conn.name}
                    </span>
                    <span className="ml-auto shrink-0 text-xs font-medium text-ra-accent">
                      {conn.enabled ? "启用" : "禁用"}
                    </span>
                  </span>
                  <span className="truncate text-xs text-ra-text-tertiary">
                    {conn.provider} · {conn.authMethod}
                  </span>
                  <span className="text-xs text-ra-text-tertiary">
                    密钥：{secretStatusLabel(conn.secretStatus)}
                  </span>
                  {executorManagedAuth(conn.authMethod) && (
                    <span
                      className="text-xs text-ra-text-tertiary"
                      data-testid={`connection-list-external-session-${conn.connectionId}`}
                    >
                      外部会话：{externalSessionStatusLabel(conn.externalSessionStatus)}
                    </span>
                  )}
                </button>
              ))
            )}

            </> : null}

            {lockedView !== "connection" ? <>
            <h2 className={cn("px-2 text-xs font-semibold text-ra-text-tertiary", lockedView === null && "mt-3")}>
              绑定
            </h2>
            {bindingsQuery.isError ? (
              <p
                data-testid="settings-bindings-error"
                role="alert"
                className="px-2 py-2 text-sm text-ra-status-error"
              >
                无法读取绑定：{errorMessage(bindingsQuery.error)}
              </p>
            ) : bindings.length === 0 && !bindingsQuery.isLoading ? (
              <p className="px-2 py-2 text-sm text-ra-text-tertiary">
                还没有绑定。
              </p>
            ) : (
              <BindingList
                bindings={bindings}
                connections={connections}
                selectedId={view === "binding" && !creating ? selectedBindId : null}
                onSelect={(bindingId) => {
                  clearMessages();
                  setView("binding");
                  setCreating(false);
                  setSelectedBindId(bindingId);
                }}
              />
            )}
            </> : null}
          </aside>

          <ConnectionBindingEditor
            view={view}
            connection={selectedConnection}
            binding={selectedBinding}
            creating={creating}
            connections={connections}
            executors={executors}
            busy={editorBusy}
            onConnectionSave={handleConnectionSave}
            onBindingSave={handleBindingSave}
            onConnectionDelete={handleConnectionDelete}
            onBindingDelete={handleBindingDelete}
            onConnectionTest={handleConnectionTest}
            onConnectionModelsFetch={handleConnectionModelsFetch}
            onBindAllModels={handleBindAllModels}
            connectionProbeResult={connProbeResult}
            connectionProbePending={testConnectionMutation.isPending}
            connectionModelsPending={listConnectionModelsMutation.isPending}
            accountAuthState={accountAuthState}
            accountAuthPending={accountAuthPending}
            onAccountAuthStart={handleAccountAuthStart}
            onAccountAuthComplete={handleAccountAuthComplete}
            onAccountAuthCancel={handleAccountAuthCancel}
            onAccountAuthLogout={handleAccountAuthLogout}
          />
        </div>
        ) : null}
        {section === "resources" || section === "advanced" ? (
          <SettingsMigrationStatus connections={connections} connectionsFailed={connectionsQuery.isError} />
        ) : null}
        {section === "models" ? <ModelCatalog /> : null}
        {section === "all" || section === "resources" ? <MagpieSettingsEditor /> : null}
        {section === "all" ? <ResourceOverview /> : null}
        {section === "all" ? <AgentTeamEditor bindings={bindings} /> : null}
      </div>
    </Container>
  );
}

const NOTE_LINK = "text-ra-accent underline underline-offset-2 hover:text-ra-accent-hover focus:outline-none focus-visible:ring-2 focus-visible:ring-ra-accent";

function SectionNote({ section }: { section: SettingsSection }) {
  if (section === "resources") {
    return (
      <p data-testid="settings-section-note" className="max-w-3xl text-sm leading-6 text-ra-text-secondary">
        这里管理本地连接、账号会话和 Magpie。模型绑定在
        <Link to="/settings/models" className={NOTE_LINK}>模型与路由</Link>
        中管理。
      </p>
    );
  }
  if (section === "models") {
    return (
      <p data-testid="settings-section-note" className="max-w-3xl text-sm leading-6 text-ra-text-secondary">
        这里显示主机当前可派发的模型和它自己的观测结果。绑定仍然保存在主机上，
        但手工新建或编辑绑定是兼容性维护工作，放在
        <Link to="/settings/advanced" className={NOTE_LINK}>高级配置</Link>里。
        连接和账号登录在<Link to="/settings/resources" className={NOTE_LINK}>AI 资源与账号</Link>中管理。
        某一次任务实际使用的模型以运行记录为准，这里不做推断。
      </p>
    );
  }
  if (section === "advanced") {
    return (
      <p data-testid="settings-section-note" className="max-w-3xl text-sm leading-6 text-ra-text-secondary">
        旧版连接与绑定的合并编辑器。Magpie 路由迁移完成前，任务仍按这里的本地连接和绑定派发；
        打开此页不会删除凭据、移除绑定或停用本地账号；只有点击对应的删除或保存按钮才会修改。
      </p>
    );
  }
  return null;
}

function errorMessage(cause: unknown): string {
  return cause instanceof Error ? cause.message : "操作失败";
}

function secretStatusLabel(status: Connection["secretStatus"]): string {
  switch (status) {
    case "environment":
      return "环境变量";
    case "session":
      return "进程会话";
    case "stored":
      return "系统凭据库";
    case "store_locked":
      return "凭据库锁定";
    case "replacement_required":
      return "需重新输入";
    case "missing":
      return "未配置";
    case "not_applicable":
      return "不适用";
  }
}
