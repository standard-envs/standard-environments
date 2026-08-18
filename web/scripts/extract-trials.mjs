#!/usr/bin/env node
/**
 * Vendor real Harbor trial artifacts into the web app.
 *
 * This exists because the diagnostics surfaces are only worth anything if they
 * are shaped against real data. Two agents write ATIF differently in ways no
 * invented fixture would have predicted — codex emits `observation` as a
 * structured object, claude-code emits it as a JSON *string*; codex carries
 * `cost_usd` per step, claude-code only in `final_metrics`. Both are valid
 * ATIF-v1.7. A viewer built against one of them silently breaks on the other.
 *
 * Usage:
 *   node scripts/extract-trials.mjs <job-dir> [<job-dir> …]
 *
 * Writes one record per trial to `public/trials/<trialId>.json` (fetched at
 * runtime, never bundled) and rewrites `src/data/real/manifest.json` (small,
 * bundled, the index the UI lists from).
 *
 * Records are written verbatim. Nothing is truncated, summarised, or
 * synthesised — if a field is absent here it was absent in the artifact.
 *
 * `MAX_KB` (default 800) skips whole trials that exceed it rather than
 * truncating them, because a half-written observation would be a lie about
 * what the agent saw. Skips are printed, never silent.
 */

import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { basename, dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { redactSecrets } from "../src/lib/credential-patterns.mjs";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const OUT_TRIALS = join(ROOT, "public", "trials");
const OUT_MANIFEST = join(ROOT, "src", "data", "real", "manifest.json");
const OUT_VERDICTS = join(ROOT, "src", "data", "real", "verdicts.json");

function readJson(path) {
  if (!existsSync(path)) return null;
  try {
    return JSON.parse(readFileSync(path, "utf8"));
  } catch (error) {
    // A trial still being written has a truncated trajectory.json. That is a
    // real state (§8.4i tails a *running* trial), not a reason to abort the run.
    console.warn(`  ! unparseable, skipped: ${path} (${error.message})`);
    return null;
  }
}

/** Stable id from the Harbor trial name, so re-extraction is idempotent. */
function trialId(trialName) {
  return `${trialName.replace(/[^a-zA-Z0-9_-]/g, "-")}`.toLowerCase();
}

function collect(jobDir) {
  const records = [];
  for (const entry of readdirSync(jobDir, { withFileTypes: true })) {
    if (!entry.isDirectory()) continue;
    const dir = join(jobDir, entry.name);
    const trajectory = readJson(join(dir, "agent", "trajectory.json"));
    if (!trajectory) continue;

    const result = readJson(join(dir, "result.json"));
    const reward = readJson(join(dir, "verifier", "reward.json"));
    const rewardDetails = readJson(join(dir, "verifier", "reward-details.json"));

    const name = result?.trial_name ?? entry.name;
    records.push({
      id: trialId(name),
      trialName: name,
      taskName: result?.task_name ?? null,
      taskChecksum: result?.task_checksum ?? null,
      jobName: basename(jobDir),
      startedAt: result?.started_at ?? trajectory.steps?.[0]?.timestamp ?? null,
      finishedAt: result?.finished_at ?? null,
      exceptionType: result?.exception_info?.exception_type ?? null,
      trajectory,
      reward,
      rewardDetails,
    });
  }
  return records;
}

function main() {
  const jobDirs = process.argv.slice(2).map((p) => resolve(p));
  if (jobDirs.length === 0) {
    console.error("usage: node scripts/extract-trials.mjs <job-dir> [<job-dir> …]");
    process.exit(2);
  }

  const maxBytes = Number(process.env.MAX_KB ?? 800) * 1024;
  mkdirSync(OUT_TRIALS, { recursive: true });
  mkdirSync(dirname(OUT_MANIFEST), { recursive: true });

  const index = [];
  /**
   * Verifier artifacts only, keyed by trial id.
   *
   * Cross-model analysis needs every trial's reward-details for a task, and
   * those are kilobytes while the trajectories they sit beside are megabytes.
   * Bundling this separately means the diagnostics surfaces load without
   * fetching a single trajectory.
   */
  const verdicts = {};

  for (const jobDir of jobDirs) {
    console.log(`job ${basename(jobDir)}`);
    for (const record of collect(jobDir)) {
      // Redact BEFORE measuring and writing, not at render time.
      //
      // The viewer masks credentials when it draws them, which is why its
      // badge reads "credential in artifact" rather than "credential
      // redacted" — an honest label for a view-only mask. But the file on
      // disk was the raw trajectory, so `/trials/<id>.json` served the token
      // verbatim to anyone who fetched it, and the reassuring badge sat above
      // a leak. Masking here is what makes the stored artifact clean.
      //
      // Applied to the serialized JSON rather than walking the object: a
      // token can appear in a tool argument, a result, an error message, or
      // free text in a step, and a walker that misses one field is worse than
      // a pass that cannot.
      const json = redactSecrets(JSON.stringify(record));
      if (json.length > maxBytes) {
        console.log(
          `  - ${record.id} skipped: ${(json.length / 1024) | 0} KB > MAX_KB=${maxBytes / 1024}`,
        );
        continue;
      }
      writeFileSync(join(OUT_TRIALS, `${record.id}.json`), json);

      verdicts[record.id] = {
        trialId: record.id,
        taskName: record.taskName,
        agent: record.trajectory.agent?.name ?? "unknown",
        model: record.trajectory.agent?.model_name ?? null,
        reward: record.reward,
        rewardDetails: record.rewardDetails,
        exceptionType: record.exceptionType,
      };

      const steps = record.trajectory.steps ?? [];
      index.push({
        id: record.id,
        trialName: record.trialName,
        taskName: record.taskName,
        jobName: record.jobName,
        agent: record.trajectory.agent?.name ?? "unknown",
        agentVersion: record.trajectory.agent?.version ?? null,
        model: record.trajectory.agent?.model_name ?? null,
        schemaVersion: record.trajectory.schema_version ?? null,
        stepCount: steps.length,
        toolCallCount: steps.reduce((n, s) => n + (s.tool_calls?.length ?? 0), 0),
        startedAt: record.startedAt,
        finishedAt: record.finishedAt,
        exceptionType: record.exceptionType,
        reward: record.reward?.reward ?? null,
        dimensions: record.reward
          ? Object.fromEntries(Object.entries(record.reward).filter(([k]) => k !== "reward"))
          : {},
        costUsd: record.trajectory.final_metrics?.total_cost_usd ?? null,
        bytes: json.length,
        sha256: createHash("sha256").update(json).digest("hex").slice(0, 16),
      });
      console.log(
        `  + ${record.id} (${index.at(-1).agent}, ${steps.length} steps, ${(json.length / 1024) | 0} KB)`,
      );
    }
  }

  index.sort((a, b) => (a.taskName ?? "").localeCompare(b.taskName ?? "") || a.agent.localeCompare(b.agent));
  writeFileSync(OUT_MANIFEST, `${JSON.stringify(index, null, 2)}\n`);
  writeFileSync(OUT_VERDICTS, `${JSON.stringify(verdicts, null, 2)}\n`);
  console.log(`\n${index.length} trials → ${OUT_MANIFEST}`);
  console.log(`${Object.keys(verdicts).length} verdicts → ${OUT_VERDICTS}`);
}

main();
