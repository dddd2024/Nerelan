// @vitest-environment node
import { mkdtempSync, realpathSync, rmdirSync, symlinkSync, unlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { loadConfigFromFile } from "vite";
import { expect, test } from "vitest";

test("the launcher uses the physical frontend root through a directory link", async () => {
  const frontend = realpathSync(fileURLToPath(new URL("../", import.meta.url)));
  const temp = mkdtempSync(join(tmpdir(), "nerelan-vite-"));
  const link = join(temp, "linked frontend");
  try {
    symlinkSync(frontend, link, "junction");
    // Match dev-up.ps1. A linked cwd with a real TSX path can serve untransformed JSX.
    const loaded = await loadConfigFromFile(
      { command: "serve", mode: "development" }, join(link, "vite.config.ts"),
      link, "error", undefined, "runner",
    );
    expect(resolve(loaded?.config.root ?? link)).toBe(frontend);
    expect(loaded?.config.resolve?.alias).toMatchObject({ "@": join(frontend, "src") });
  } finally {
    unlinkSync(link);
    rmdirSync(temp);
  }
});
