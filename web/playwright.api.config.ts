import { defineConfig } from "@playwright/test";

const NEXT_URL = "http://127.0.0.1:3109";

export default defineConfig({
  testDir: "./e2e",
  testMatch: ["api-harness.spec.ts", "fork-authoring.spec.ts"],
  fullyParallel: false,
  forbidOnly: true,
  retries: 0,
  workers: 1,
  reporter: [["list"]],
  use: { baseURL: NEXT_URL, trace: "retain-on-failure" },
  webServer: {
    command: [
      "exec uv run python ../services/api/tests/p1_109_harness.py serve",
      "--database-url postgresql+asyncpg://ge:ge@127.0.0.1:5432/ge_test_p1_109_b1a",
      "--api-port 8109 --proxy-port 9109 --next-port 3109",
    ].join(" "),
    url: NEXT_URL,
    timeout: 300_000,
    reuseExistingServer: false,
    gracefulShutdown: { signal: "SIGTERM", timeout: 30_000 },
  },
});
