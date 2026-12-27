import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createHttpModelControlClient } from "@/lib/model-control-client";
import { MagpieSettingsEditor } from "@/components/magpie-settings";

const settings = { enabled: false, executable: "", base_url: "http://127.0.0.1:3425" };
function response(body: unknown, ok = true) {
  return { ok, text: async () => JSON.stringify(body) } as Response;
}
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe("Magpie settings", () => {
  it.each([
    ["MAGPIE_DISABLED", "未启用"],
    ["ALREADY_RUNNING", "运行中"],
    ["STARTED", "已启动"],
    ["START_FAILED", "启动失败"],
    ["UNREACHABLE", "无法连接"],
  ])("shows %s localized as %s with probe time, reason and model count", async (status, label) => {
    const iso = "2026-10-19T10:00:00Z";
    const expectedTime = new Date(Date.parse(iso)).toLocaleString("zh-CN", {
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ settings, runtime: {
      status, reason: "example reason", last_probe_at: iso, model_count: 9,
    } })));
    render(<MagpieSettingsEditor client={createHttpModelControlClient()} />);
    expect(await screen.findByText(`状态：${label}（example reason）`)).toBeInTheDocument();
    expect(screen.getByText("提供模型数：9")).toBeInTheDocument();
    expect(screen.getByText(`上次检测：${expectedTime}`)).toBeInTheDocument();
  });

  it("edits and saves Owner settings", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(response({ settings, runtime: {
      status: "MAGPIE_DISABLED", reason: "", last_probe_at: null, model_count: 0,
    } })).mockResolvedValueOnce(response({ ...settings, enabled: true }));
    vi.stubGlobal("fetch", fetch);
    const user = userEvent.setup();
    render(<MagpieSettingsEditor client={createHttpModelControlClient()} />);
    await user.click(await screen.findByRole("checkbox", { name: "随 Nerelan 启动 Magpie" }));
    await user.type(screen.getByLabelText("Magpie 可执行文件路径"), "F:\\magpie\\magpie.exe");
    await user.clear(screen.getByLabelText("Magpie 服务地址"));
    await user.type(screen.getByLabelText("Magpie 服务地址"), "http://localhost:3426");
    await user.click(screen.getByRole("button", { name: "保存 Magpie 设置" }));
    expect(await screen.findByText("Magpie 设置已保存。")).toBeInTheDocument();
    expect(JSON.parse(fetch.mock.calls[1][1].body)).toEqual({ enabled: true,
      executable: "F:\\magpie\\magpie.exe", base_url: "http://localhost:3426" });
    expect(fetch.mock.calls[1][1].method).toBe("PUT");
    expect(screen.getByText("上次检测：从未")).toBeInTheDocument();
  });

  it("keeps a newer service address unsaved when the previous save resolves", async () => {
    const user = userEvent.setup();
    let finish!: (value: typeof settings) => void;
    const pending = new Promise<typeof settings>(resolve => { finish = resolve; });
    const saveMagpie = vi.fn(async (value: typeof settings) => value).mockReturnValueOnce(pending);
    const client = { getMagpie: async () => ({ settings, runtime: {
      status: "MAGPIE_DISABLED", reason: "", last_probe_at: null, model_count: 0,
    } }), saveMagpie };
    render(<MagpieSettingsEditor client={client} />);
    const address = await screen.findByLabelText("Magpie 服务地址");
    const save = screen.getByRole("button", { name: "保存 Magpie 设置" });
    await user.click(save);
    expect(save).toBeDisabled();
    await user.clear(address);
    await user.type(address, "http://localhost:3427");
    await act(async () => finish(settings));
    expect(address).toHaveValue("http://localhost:3427");
    expect(saveMagpie).toHaveBeenCalledTimes(1);
    expect(saveMagpie).toHaveBeenCalledWith(settings);
    expect(screen.queryByText("Magpie 设置已保存。")).not.toBeInTheDocument();
    expect(screen.getByText(/当前修改尚未保存/)).toBeVisible();
    await user.click(save);
    expect(saveMagpie).toHaveBeenLastCalledWith({ ...settings, base_url: "http://localhost:3427" });
    expect(await screen.findByText("Magpie 设置已保存。")).toBeVisible();
    expect(screen.getByText("状态：未启用")).toBeVisible();
  });

  it("distinguishes a changed startup option or executable from a saved draft", async () => {
    const user = userEvent.setup();
    const client = { getMagpie: async () => ({ settings, runtime: {
      status: "MAGPIE_DISABLED", reason: "", last_probe_at: null, model_count: 0,
    } }), saveMagpie: async () => settings };
    render(<MagpieSettingsEditor client={client} />);
    await user.click(await screen.findByRole("button", { name: "保存 Magpie 设置" }));
    const toggle = screen.getByRole("checkbox");
    await user.click(toggle);
    expect(screen.queryByText("Magpie 设置已保存。")).not.toBeInTheDocument();
    expect(screen.getByText(/当前修改尚未保存/)).toBeVisible();
    await user.click(toggle);
    expect(screen.getByText("Magpie 设置已保存。")).toBeVisible();
    await user.type(screen.getByLabelText("Magpie 可执行文件路径"), "M");
    expect(screen.getByText(/当前修改尚未保存/)).toBeVisible();
  });

  it("reports rejected settings without claiming they were saved", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response({ settings, runtime: {
      status: "MAGPIE_DISABLED", reason: "", last_probe_at: null, model_count: 0,
    } })).mockResolvedValueOnce(response({ error: "Magpie executable must be an existing file" }, false)));
    render(<MagpieSettingsEditor client={createHttpModelControlClient()} />);
    await userEvent.click(await screen.findByRole("button", { name: "保存 Magpie 设置" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("must be an existing file"));
    expect(screen.queryByText("Magpie 设置已保存。")).not.toBeInTheDocument();
  });
});
