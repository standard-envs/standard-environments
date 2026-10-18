// MOCK-API browser capture of the REAL web trial page (served by the already-running `next dev` on :3000).
// The browser's /api/ge/** calls are answered by Playwright route handlers that serve rows READ BACK FROM
// the local ge_test_rampup transaction written by replay_ingest.py (replay-data.json). Nothing is sent to :8001.
// usage: node shoot_trial_pages.mjs <replay-data.json> <outdir> [--video]
import { createRequire } from "node:module";
import fs from "node:fs";
import path from "node:path";

const require = createRequire("C:/Users/Froredion/Documents/GitHub/loop-engineering/erick-docs/runs/20261018-113751/artifacts/.tools/pw/package.json");
const { chromium } = require("playwright");

const [dataPath, outDir, ...flags] = process.argv.slice(2);
const wantVideo = flags.includes("--video");
const data = JSON.parse(fs.readFileSync(dataPath, "utf8"));
fs.mkdirSync(outDir, { recursive: true });

const iso = (s) => (s ? String(s).replace(" ", "T").replace("+00:00", "Z") : null);

/** Hand port of trial_projection._attach_attempt_outcome + load_trial_detail (read from code, not run). */
function detailFor(t) {
  const p = t.harbor_payload ?? {};
  const failed = p._ge_attempt_outcome === "failed";
  return {
    trial_id: t.trial_id, job_id: null, task_id: null, task_name: t.task_name,
    agent_name: t.agent_name, model_name: t.model_name, resolved_model_name: null,
    exception_type: t.exception_type, credential_source: "unknown",
    attempt_outcome: failed ? "failed" : null,
    attempt_failure: failed ? p._ge_attempt_failure : null,
    score_reason: p._ge_score_reason ?? null,
    started_at: iso(t.started_at), finished_at: iso(t.finished_at),
    cost_usd: t.cost_usd, n_input_tokens: t.n_input_tokens, n_cache_tokens: t.n_cache_tokens,
    n_output_tokens: t.n_output_tokens, cost_measurement_source: t.cost_measurement_source,
    redacted: false, can_analyze: false,
    rewards: data.rewards.filter((r) => r.trial_id === t.trial_id).map((r) => ({
      dimension: r.dimension, value: r.value, status: r.status, error: r.error,
      attempts: r.attempts, kind: r.kind })),
    criterion_results: data.criteria.filter((c) => c.trial_id === t.trial_id).map(({ trial_id, ...c }) => c),
    harbor_payload: p,
  };
}
const byId = new Map(data.trials.map((t) => [t.trial_id, t]));
const unknown = new Set();

const browser = await chromium.launch({ executablePath: "C:/Program Files/Google/Chrome/Application/chrome.exe" });
const ctx = await browser.newContext({
  viewport: { width: 1440, height: 900 },
  ...(wantVideo ? { recordVideo: { dir: outDir, size: { width: 1440, height: 900 } } } : {}),
});
await ctx.route("**/api/ge/**", async (route) => {
  const url = new URL(route.request().url());
  const rest = url.pathname.replace(/^\/api\/ge/, "");
  let m = rest.match(/^\/trials\/([0-9a-f-]{36})$/);
  if (m && byId.has(m[1])) return route.fulfill({ json: detailFor(byId.get(m[1])) });
  m = rest.match(/^\/trials\/([0-9a-f-]{36})\/rewards$/);
  if (m && byId.has(m[1])) return route.fulfill({ json: detailFor(byId.get(m[1])).rewards });
  m = rest.match(/^\/trials\/([0-9a-f-]{36})\/(artifacts|traces)$/);
  if (m) return route.fulfill({ json: [] });
  unknown.add(`${route.request().method()} ${rest}`);
  return route.fulfill({ status: 404, json: { detail: "mock: not served" } });
});
const page = await ctx.newPage();
page.on("pageerror", (e) => console.log("pageerror:", e.message.slice(0, 200)));

const only = flags.find((f) => f.startsWith("--case="))?.slice(7);
for (const item of data.report) {
  if (only && !item.case.startsWith(only)) continue;
  await page.goto(`http://127.0.0.1:3000/trials/${item.trial_id}`, { waitUntil: "domcontentloaded", timeout: 120000 });
  await page.waitForTimeout(7000);
  await page.screenshot({ path: path.join(outDir, `trial-${item.case}.png`) });
  console.log("shot", item.case);
}
await ctx.close();
await browser.close();
console.log("unserved requests:", [...unknown]);
