import { act, fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { ConnectionBindingEditor } from "@/components/connection-binding-editor";
import type { Connection, ConnectionModelsResult } from "@/schemas/model-access";

const connections: Connection[] = ["alpha", "beta"].map(connectionId => ({
  connectionId, name: connectionId, provider: "openai-compatible", baseUrl: "https://example.invalid/" + connectionId,
  authMethod: "api_key", enabled: true, credentialConfigured: true, secretStatus: "stored",
  externalSessionStatus: "not_applicable",
}));
const binding = { bindingId: "existing", name: "Existing", executorId: "opencode", connectionId: "alpha", modelId: "manual", enabled: true };
function result(...models: string[]): ConnectionModelsResult {
  return { ok: true, status: "connected", message: "", latencyMs: null, models };
}
function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: Error) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
function setup() {
  const fetchModels = vi.fn<(id: string) => Promise<ConnectionModelsResult>>();
  const batch = vi.fn(async () => ({ created: ["one"], reused: [] as string[] }));
  const save = vi.fn(async () => {});
  const props = {
    view: "binding" as const, binding, connection: null, creating: false, connections,
    executors: [{ executorId: "opencode", name: "OpenCode", operational: true, capabilities: [] }],
    busy: false, onConnectionSave: vi.fn(), onBindingSave: save, onConnectionDelete: vi.fn(),
    onBindingDelete: vi.fn(), onConnectionTest: vi.fn(), connectionProbePending: false, connectionProbeResult: null,
    onConnectionModelsFetch: fetchModels, onBindAllModels: batch,
  };
  const editor = render(<ConnectionBindingEditor {...props} />);
  return { fetchModels, batch, save, change: (next: Connection[]) =>
    editor.rerender(<ConnectionBindingEditor {...props} connections={next} />) };
}
const options = () => Array.from(document.querySelectorAll<HTMLOptionElement>("datalist option"), o => o.getAttribute("value"));
const pick = (id: string) => fireEvent.change(screen.getByLabelText("连接"), { target: { value: id } });
const model = () => screen.getByLabelText("Model ID");
const choose = (value: string) => fireEvent.change(model(), { target: { value } });
const load = () => fireEvent.click(screen.getByTestId("fetch-models-button"));
const batchButton = () => screen.queryByTestId("bind-all-models-button");
const message = () => screen.queryByTestId("connection-models-message");

it("clears the selection and prevents sending alpha models to beta, including shared IDs", async () => {
  const { fetchModels, batch, save } = setup();
  fetchModels.mockResolvedValueOnce(result("shared", "alpha-only")).mockResolvedValueOnce(result("shared", "beta-only"));
  await act(async () => { load(); });
  choose("shared");
  pick("beta");
  await act(async () => { if (batchButton()) fireEvent.click(batchButton()!); });
  fireEvent.click(screen.getByRole("button", { name: "保存绑定" }));
  expect(batch).not.toHaveBeenCalled();
  expect(save).not.toHaveBeenCalled();
  expect(model()).toHaveValue("");
  expect(options()).toEqual([]);
  expect(message()).toBeNull();
  await act(async () => { load(); });
  await act(async () => { fireEvent.click(batchButton()!); });
  expect(batch).toHaveBeenCalledWith("beta", ["shared", "beta-only"], "auto");
  choose("manual-beta");
  fireEvent.click(screen.getByRole("button", { name: "保存绑定" }));
  expect(save).toHaveBeenCalledWith(expect.objectContaining({ connectionId: "beta", modelId: "manual-beta" }));
});

it.each(["early", "late", "failure", "back"])("ignores obsolete discovery on %s completion", async order => {
  const { fetchModels, batch } = setup();
  const old = deferred<ConnectionModelsResult>();
  fetchModels.mockReturnValueOnce(old.promise).mockResolvedValueOnce(result("current"));
  load();
  pick("beta");
  if (order === "back") pick("alpha");
  if (order === "early") {
    await act(async () => old.resolve(result("obsolete")));
    expect(options()).toEqual([]);
  }
  await act(async () => { load(); });
  await act(async () => {
    if (order === "failure") old.reject(new Error("stale failure"));
    else old.resolve(result("obsolete"));
  });
  expect(options()).toEqual(["current"]);
  expect(message()).toHaveTextContent("已获取 1");
  expect(batch).not.toHaveBeenCalled();
});

it("invalidates a same-ID endpoint change even if the original request is still pending", async () => {
  const { fetchModels, change } = setup();
  const old = deferred<ConnectionModelsResult>();
  fetchModels.mockReturnValueOnce(old.promise);
  load();
  change([{ ...connections[0], baseUrl: "https://other.invalid" }, connections[1]]);
  await act(async () => old.resolve(result("obsolete")));
  expect(options()).toEqual([]);
  expect(model()).toHaveValue("manual");
  expect(batchButton()).toBeNull();
});

it("invalidates a displayed catalog during refresh, allows retry, and ignores a cancelled batch result", async () => {
  const { fetchModels, batch } = setup();
  const refresh = deferred<ConnectionModelsResult>();
  fetchModels.mockResolvedValueOnce(result("first")).mockReturnValueOnce(refresh.promise).mockResolvedValueOnce(result("retry"));
  await act(async () => { load(); });
  load();
  expect(batchButton()).toBeNull();
  await act(async () => refresh.reject(new Error("offline")));
  expect(message()).toHaveTextContent("offline");
  await act(async () => { load(); });
  const pending = deferred<{ created: string[]; reused: string[] }>();
  batch.mockReturnValueOnce(pending.promise);
  fireEvent.click(batchButton()!);
  pick("beta");
  await act(async () => pending.resolve({ created: ["retry"], reused: [] }));
  expect(message()).toBeNull();
  expect(batch).toHaveBeenCalledWith("alpha", ["retry"], "auto");
});

it("keeps manual input and ignores cosmetic changes but clears catalog selections on authority changes", async () => {
  const { fetchModels, change, save } = setup();
  fetchModels.mockResolvedValue(result("shared"));
  await act(async () => { load(); });
  choose("shared");
  change([{ ...connections[0], name: "Renamed" }, connections[1]]);
  expect(options()).toEqual(["shared"]);
  change([{ ...connections[0], baseUrl: "https://other.invalid" }, connections[1]]);
  expect(model()).toHaveValue("");
  expect(batchButton()).toBeNull();
  choose("manual-only");
  pick("beta");
  expect(model()).toHaveValue("manual-only");
  fireEvent.click(screen.getByRole("button", { name: "保存绑定" }));
  expect(save).toHaveBeenCalledWith(expect.objectContaining({ connectionId: "beta", modelId: "manual-only" }));
});

it("ignores a rejected batch after switching away and back", async () => {
  const { fetchModels, batch } = setup();
  const old = deferred<{ created: string[]; reused: string[] }>();
  fetchModels.mockResolvedValueOnce(result("one")).mockResolvedValueOnce(result("fresh"));
  batch.mockReturnValueOnce(old.promise);
  await act(async () => { load(); });
  fireEvent.click(batchButton()!);
  pick("beta");
  pick("alpha");
  await act(async () => { load(); });
  await act(async () => old.reject(new Error("old error")));
  expect(message()).toHaveTextContent("已获取 1");
  expect(options()).toEqual(["fresh"]);
});
