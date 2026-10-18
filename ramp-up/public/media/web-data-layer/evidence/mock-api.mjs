// MOCK GE API (not the real FastAPI). Serves hand-written *wire-shaped* JSON on :8001 so the REAL
// Next bridge, zod schemas, hooks and pages can be exercised. Logs every request incl. X-Dev-User.
import http from "node:http";
const J = "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10", T = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3", TR = "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f";
const base = { task_id: T, task_name: "q3-ledger-reconcile", task_org: "acme", dataset_name: "apex-agents/apex-agents", agents: ["codex"], models: ["gpt-5.4"], submitted_by: "dev-contributor", cancel_requested_at: null };
const runs = [
  { ...base, job_id: J, status: "succeeded", best_reward: 0.83, cost_usd: 0.36, last_error: null, submitted_at: "2026-10-18T02:15:00Z", started_at: "2026-10-18T02:15:04Z", finished_at: "2026-10-18T02:17:41Z", trial_ids: [TR], shiny_new_field: "ignored-by-zod" },
  { ...base, job_id: "aaaaaaaa-2a51-4a02-9a8a-0b4f4f3e2c10", status: "failed", best_reward: null, cost_usd: null, last_error: "agent exited with code 137 (OOM)", failure_stage: "agent", failure_reason: "oom", failure_retryable: true, can_retry_agent: true, submitted_at: "2026-10-18T01:10:00Z", finished_at: "2026-10-18T01:12:00Z", trial_ids: [] },
];
const active = [{ ...base, job_id: "bbbbbbbb-2a51-4a02-9a8a-0b4f4f3e2c10", task_name: "world226-rm-07", agents: ["claude-code"], models: ["claude-sonnet-5-5"], status: "running", stage: "acquiring_capacity", best_reward: null, submitted_at: "2026-10-18T02:30:00Z", trial_ids: [] }];
let t0; const page = (items) => ({ items, total: items.length, limit: 50, offset: 0 });
http.createServer((req, res) => {
  const u = new URL(req.url, "http://x");
  console.log(`[mock-api] ${req.method} ${u.pathname}${u.search}  x-dev-user=${req.headers["x-dev-user"] ?? "-"}`);
  const send = (code, body) => { res.writeHead(code, { "content-type": "application/json" }); res.end(JSON.stringify(body)); };
  if (u.pathname === "/runs") {
    const st = u.searchParams.getAll("status"), q = (u.searchParams.get("q") ?? "").toLowerCase();
    return send(200, page(runs.filter((r) => (!st.length || st.includes(r.status)) && (!q || `${r.task_name} ${r.agents} ${r.models}`.toLowerCase().includes(q)))));
  }
  if (u.pathname === "/runs/active") {
    // MOCK: advance the live job's stage every 5 s so the page's 5 s poll has something to show.
    t0 ??= Date.now();
    const stages = ["acquiring_capacity", "booting", "running", "grading"];
    const stage = stages[Math.min(stages.length - 1, Math.floor((Date.now() - t0) / 5000))];
    return send(200, page(active.map((r) => ({ ...r, stage }))));
  }
  send(404, { detail: "mock: not implemented" });
}).listen(8001, "127.0.0.1", () => console.log("[mock-api] listening on 127.0.0.1:8001"));
