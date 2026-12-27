import { describe, expect, it } from "vitest";
import { listUsableExecutors } from "@/lib/usable-executors";

describe("listUsableExecutors", () => {
  it("matches the live Nerelan host shape: Codex and OpenCode usable, Claude Code excluded", () => {
    const result = listUsableExecutors(
      { codex: "managed_login_ready", claude_code: "managed_login_unavailable" },
      [
        { executorId: "opencode", name: "OpenCode", operational: true, capabilities: [] },
        { executorId: "codex", name: "Codex", operational: true, capabilities: [] },
        { executorId: "claude_code", name: "Claude Code", operational: false, capabilities: [] },
      ],
    );
    expect(result.map((item) => item.id)).toEqual(["codex", "opencode"]);
  });

  it("returns empty when zero executors are usable", () => {
    const result = listUsableExecutors(
      { codex: "cli_unavailable", claude_code: "managed_login_unavailable" },
      [{ executorId: "opencode", name: "OpenCode", operational: false, capabilities: [] }],
    );
    expect(result).toEqual([]);
  });

  it("falls back to operational executors when desktop_assistants omits a key", () => {
    const result = listUsableExecutors(
      undefined,
      [
        { executorId: "opencode", name: "OpenCode", operational: true, capabilities: [] },
        { executorId: "codex", name: "Codex", operational: true, capabilities: [] },
      ],
    );
    expect(result.map((item) => item.id)).toEqual(["codex", "opencode"]);
  });
});
