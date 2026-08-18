import { defineConfig, devices } from "@playwright/test";

/**
 * One end-to-end suite over the product's core path.
 *
 * It runs against `next build && next start` rather than `next dev`: dev
 * compiles routes on first request, which turns the first navigation of every
 * test into a multi-second timeout race that has nothing to do with the app.
 *
 * There is no API and no database behind this. `src/data/client.ts` resolves
 * fixtures, so the suite proves the front end's own path -- routing, the lazy
 * module chunks, the host's projection, and what a reviewer actually sees --
 * and proves nothing about the server. That boundary is deliberate and is
 * recorded in ticket 019.
 *
 * Chromium only. Cross-browser matters for a public site; this is a
 * contributor-facing workbench, and three browsers would triple the install
 * for no signal anyone would act on.
 */

const PORT = Number(process.env.PLAYWRIGHT_PORT ?? 3100);
const BASE_URL = `http://127.0.0.1:${PORT}`;

export default defineConfig({
  testDir: "./e2e",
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
    reuseExistingServer: !process.env.CI,
  },
});
