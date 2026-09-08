import { defineConfig, devices } from "@playwright/test";

const port = Number(process.env.PLAYWRIGHT_AUTH_PORT ?? 3117);
const origin = `http://127.0.0.1:${port}`;

export default defineConfig({
  testDir: "./e2e", testMatch: "auth.spec.ts", workers: 1,
  use: { baseURL: origin, trace: "off" },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: {
    command: `pnpm build && pnpm start --hostname 127.0.0.1 --port ${port}`,
    url: `${origin}/auth/signed-out`, reuseExistingServer: false, timeout: 180_000,
    env: {
      GE_IDENTITY__BACKEND: "oidc", GE_WEB_ORIGIN: origin,
      GE_API_INTERNAL_URL: "http://127.0.0.1:9",
      GE_P1_109_NEXT_DIST_DIR: ".next/auth-test",
      GE_P1_109_NEXT_TSCONFIG: "tsconfig.auth.json",
      WORKOS_CLIENT_ID: "client_synthetic", WORKOS_API_KEY: "sk_test_synthetic",
      WORKOS_COOKIE_PASSWORD: "synthetic-cookie-secret-for-isolated-tests-only",
      NEXT_PUBLIC_WORKOS_REDIRECT_URI: `${origin}/auth/callback`,
    },
  },
});
