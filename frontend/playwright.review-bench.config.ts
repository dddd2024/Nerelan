import { defineConfig } from "@playwright/test";
import base from "./playwright.config";

export default defineConfig({
  ...base,
  testMatch: "**/review-bench-http.browser.ts",
  projects: base.projects?.filter((project) => project.name === "desktop-chromium"),
  use: { ...base.use, baseURL: "http://127.0.0.1:46290" },
  webServer: {
    command: "npm run dev -- --host 127.0.0.1 --port 46290 --strictPort",
    url: "http://127.0.0.1:46290",
    reuseExistingServer: false,
    timeout: 120_000,
  },
});
