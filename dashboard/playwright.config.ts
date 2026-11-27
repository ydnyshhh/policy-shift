import { defineConfig } from "@playwright/test";

const origin = "http://127.0.0.1:4173";
const base = process.env.NEXT_PUBLIC_BASE_PATH ?? "";

export default defineConfig({
  testDir: "./tests/browser",
  use: { baseURL: origin, browserName: "chromium", launchOptions: { executablePath: process.env.POLICYSHIFT_BROWSER_EXECUTABLE } },
  webServer: { command: "node scripts/serve.mjs 4173", url: `${origin}${base}/`, reuseExistingServer: false },
});
