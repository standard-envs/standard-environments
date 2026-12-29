// Reads the Worker's public vars from wrangler.jsonc, so the page and the Worker share one setting.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

/** Build-time Tag Manager container ID for the public pages. */
export const LANDING_GTM_ID = process.env.PUBLIC_GTM_ID?.trim();

/** The `vars` block of landing/wrangler.jsonc, with JSONC comments removed; a set environment variable wins for local test builds. */
export function workerVars(): Record<string, string> {
  const text = readFileSync(resolve("wrangler.jsonc"), "utf8").replace(/^\s*\/\/.*$/gm, "");
  const vars: Record<string, string> = JSON.parse(text).vars ?? {};
  return Object.fromEntries(Object.entries(vars).map(([k, v]) => [k, process.env[k] ?? v]));
}
