import { defineConfig } from "@playwright/test";

function required(name: string): string {
  const value = process.env[name]?.trim();
  if (!value) {
    throw new Error(`${name} is required; use the p1_109_playwright.py launcher`);
  }
  return value;
}

function shellQuote(value: string): string {
  return `'${value.replaceAll("'", `'"'"'`)}'`;
}

const NEXT_URL = required("GE_P1_109_NEXT_URL");
const API_URL = required("GE_P1_109_API_URL");
const PROXY_URL = required("GE_P1_109_PROXY_URL");
const CONTRIBUTOR = required("GE_P1_109_CONTRIBUTOR_ID");
const managedServer = process.env.GE_P1_109_MANAGED_SERVER === "1";
const directCommand = managedServer
  ? undefined
  : [
      `exec env GE_P1_109_DATABASE_SUFFIX=${shellQuote(required("GE_P1_109_DATABASE_SUFFIX"))}`,
      "uv run python ../services/api/tests/p1_109_harness.py serve",
      `--database-url ${shellQuote(required("GE_P1_109_DATABASE_URL"))}`,
      `--api-port ${shellQuote(required("GE_P1_109_API_PORT"))}`,
      `--proxy-port ${shellQuote(required("GE_P1_109_PROXY_PORT"))}`,
      `--next-port ${shellQuote(required("GE_P1_109_NEXT_PORT"))}`,
      `--receipt ${shellQuote(required("GE_P1_109_RECEIPT"))}`,
    ].join(" ");

process.env.GE_P1_109_API_URL = API_URL;
process.env.GE_P1_109_PROXY_URL = PROXY_URL;

export default defineConfig({
  testDir: "./e2e",
  testMatch: ["api-harness.spec.ts", "fork-authoring.spec.ts"],
  fullyParallel: false,
  forbidOnly: true,
  retries: 0,
  workers: 1,
  reporter: [["list"]],
  use: {
    baseURL: NEXT_URL,
    extraHTTPHeaders: { "X-Dev-User": CONTRIBUTOR },
    trace: "retain-on-failure",
  },
  webServer: managedServer
    ? undefined
    : {
        command: directCommand as string,
        url: NEXT_URL,
        timeout: 300_000,
        reuseExistingServer: false,
        gracefulShutdown: { signal: "SIGTERM", timeout: 30_000 },
      },
});
