import { defineConfig, devices } from "@playwright/test";

/**
 * One end-to-end suite over the product's core path.
 *
 * It runs against `next build && next start` rather than `next dev`: dev
 * compiles routes on first request, which turns the first navigation of every
 * test into a multi-second timeout race that has nothing to do with the app.
 *
 * There is no API or database process behind this suite. Task data still comes
 * from fixtures, while the job test intercepts the real HTTP boundary. The
 * suite therefore proves routing, mutation/polling wiring, lazy module chunks,
 * host projection, and what a reviewer sees; Python integration tests prove
 * the server and worker behind those requests.
 *
 * Chromium only. Cross-browser matters for a public site; this is a
 * contributor-facing workbench, and three browsers would triple the install
 * for no signal anyone would act on.
 */

const PORT = Number(process.env.PLAYWRIGHT_PORT ?? 3100);
const BASE_URL = `http://127.0.0.1:${PORT}`;

export default defineConfig({
  testDir: "./e2e",
  testIgnore: ["api-harness.spec.ts", "fork-authoring.spec.ts", "auth.spec.ts"],
  fullyParallel: true,
  forbidOnly: Boolean(process.env.CI),
  retries: process.env.CI ? 1 : 0,
  workers: process.env.CI ? 1 : undefined,
  reporter: process.env.CI ? [["github"], ["list"]] : [["list"]],
  use: {
    baseURL: BASE_URL,
    trace: "on-first-retry",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: {
    command: `pnpm build && pnpm start --port ${PORT}`,
    url: BASE_URL,
    timeout: 240_000,
    reuseExistingServer:
      !process.env.CI && process.env.PLAYWRIGHT_REUSE_EXISTING_SERVER !== "0",
  },
});
