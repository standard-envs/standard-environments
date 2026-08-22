import { defineConfig } from "@playwright/test";

const NEXT_URL = "http://127.0.0.1:3109";

export default defineConfig({
  testDir: "./e2e",
  testMatch: "api-harness.spec.ts",
  fullyParallel: false,
  forbidOnly: true,
  retries: 0,
  workers: 1,
  reporter: [["list"]],
  use: { baseURL: NEXT_URL, trace: "retain-on-failure" },
  webServer: {
    command: [
      "exec uv run python ../services/api/tests/p1_109_harness.py serve",
      "--api-port 8109 --proxy-port 9109 --next-port 3109",
    ].join(" "),
    url: NEXT_URL,
    timeout: 300_000,
    reuseExistingServer: false,
    gracefulShutdown: { signal: "SIGTERM", timeout: 30_000 },
  },
});
