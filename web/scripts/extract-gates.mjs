#!/usr/bin/env node
/**
 * Vendor the real validity-gate evidence out of Postgres (SPEC §3.4, D19).
 *
 * The gate ladder renders nop/oracle rungs. Those rungs are *trials*, so the
 * evidence lives in the `trials` table rather than in
 * `validity_gate_results` — which at time of extraction holds 483 rows all in
 * the `not_run` state, itself a fact worth carrying into the UI rather than
 * papering over.
 *
 * Rungs are aggregated per task the way SPEC §8.4e requires them to be read:
 * a rung is n runs, not one, and a trial that raised before writing a reward
 * file is a *void* excluded from the mean (§5.3a, §8.4d harness attribution)
 * — never a zero.
 *
 * Usage:  node scripts/extract-gates.mjs [DATABASE_URL]
 * Default URL matches the repo's docker-compose dev database.
 */

import { execFileSync } from "node:child_process";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { mkdirSync, writeFileSync } from "node:fs";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const OUT = join(ROOT, "src", "data", "real", "gates.json");
const URL_ = process.argv[2] ?? process.env.DATABASE_URL ?? "postgresql://ge:ge@localhost:5432/ge";

const QUERY = `
select t.task_name,
       t.agent_name,
       coalesce(t.exception_type, ''),
       coalesce((select value from trial_rewards r
                 where r.trial_id = t.trial_id and r.dimension = 'reward')::text, ''),
       t.started_at,
       coalesce(t.finished_at::text, '')
from trials t
where t.agent_name in ('nop', 'oracle')
order by t.task_name, t.agent_name, t.started_at
`;

function psql(sql) {
  return execFileSync("psql", [URL_, "-At", "-F", "", "-c", sql], { encoding: "utf8" })
    .split("\n")
    .filter((line) => line.trim() !== "")
    .map((line) => line.split(""));
}

function main() {
  const rows = psql(QUERY);
  const byTask = new Map();

  for (const [taskName, agent, exceptionType, reward, startedAt, finishedAt] of rows) {
    if (!byTask.has(taskName)) byTask.set(taskName, { taskName, runs: [] });
    byTask.get(taskName).runs.push({
      rung: agent, // "nop" | "oracle"
      reward: reward === "" ? null : Number(reward),
      exceptionType: exceptionType === "" ? null : exceptionType,
      startedAt,
      finishedAt: finishedAt === "" ? null : finishedAt,
    });
  }

  // The 483 not-run rows: carried as a single honest count, not 483 objects.
  const [[notRun]] = psql(
    "select count(*) from validity_gate_results where checked_at is null and gate_error is null",
  );
  const [[total]] = psql("select count(*) from validity_gate_results");

  const payload = {
    extractedAt: new Date().toISOString(),
    source: "trials + validity_gate_results",
    gateRowsTotal: Number(total),
    gateRowsNotRun: Number(notRun),
    tasks: [...byTask.values()].sort((a, b) => a.taskName.localeCompare(b.taskName)),
  };

  mkdirSync(dirname(OUT), { recursive: true });
  writeFileSync(OUT, `${JSON.stringify(payload, null, 2)}\n`);
  console.log(
    `${payload.tasks.length} tasks with nop/oracle evidence, ` +
      `${payload.gateRowsNotRun}/${payload.gateRowsTotal} gate rows not run → ${OUT}`,
  );
}

main();
