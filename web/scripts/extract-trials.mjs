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
 *   node scripts/extract-trials.mjs [--gate-snapshot gates.json] <job-dir> [<job-dir> …]
 *
 * Writes one record per trial to `public/trials/<trialId>.json` (fetched at
 * runtime, never bundled) and rewrites `src/data/real/manifest.json` (small,
 * bundled, the index the UI lists from).
 *
 * Records preserve the source shape. Nothing is truncated, summarised, or
 * synthesised — the only transformations are credential redaction and the
 * lock-digest join to the server-validated platform task UUID. Harbor's
 * result.task_id is a source descriptor, not that UUID, and is never used.
 *
 * `MAX_KB` (default 800) skips whole trials that exceed it rather than
 * truncating them, because a half-written observation would be a lie about
 * what the agent saw. Skips are printed, never silent.
 */

import { createHash } from "node:crypto";
import {
  existsSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  realpathSync,
  writeFileSync,
} from "node:fs";
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import {
  isSafeExactSecret,
  redactArtifact,
} from "../src/lib/credential-patterns.mjs";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const OUT_TRIALS = join(ROOT, "public", "trials");
const OUT_MANIFEST = join(ROOT, "src", "data", "real", "manifest.json");
const OUT_VERDICTS = join(ROOT, "src", "data", "real", "verdicts.json");
const OUT_GATES = join(ROOT, "src", "data", "real", "gates.json");
const GATE_SNAPSHOT_SOURCE = "validity_gate_results via ValidityGateRead";

/** Read an artifact only when its canonical path remains inside its job. */
function readJson(path, artifactKind, jobRoot) {
  if (!existsSync(path)) return null;
  const canonical = realpathSync(path);
  const withinJob = relative(jobRoot, canonical);
  if (withinJob === ".." || withinJob.startsWith(`..${sep}`) || isAbsolute(withinJob)) {
    throw new Error("artifact path escapes its Harbor job");
  }
  try {
    return JSON.parse(readFileSync(canonical, "utf8"));
  } catch {
    // A trial still being written has a truncated trajectory.json. That is a
    // real state (§8.4i tails a *running* trial), not a reason to abort the run.
    // The path includes Harbor's untrusted trial identifier, so it must never
    // be echoed while reporting the skip.
    console.warn(`  ! unparseable ${artifactKind}; content ignored`);
    return null;
  }
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const TASK_DIGEST = /^sha256:[0-9a-f]{64}$/;

function stableDigest(...parts) {
  return createHash("sha256").update(JSON.stringify(parts)).digest("hex").slice(0, 32);
}

function validUuid(value) {
  return typeof value === "string" && UUID.test(value) ? value.toLowerCase() : null;
}

/** Read the server-validated digest→UUID identity seam without name joins. */
export function loadTaskIdentities(snapshotPath) {
  let snapshot;
  try {
    snapshot = JSON.parse(readFileSync(snapshotPath, "utf8"));
  } catch {
    throw new Error("authoritative gate snapshot is unreadable or malformed");
  }
  if (
    snapshot?.source !== GATE_SNAPSHOT_SOURCE ||
    !Array.isArray(snapshot.gates) ||
    snapshot.gateRowsTotal !== snapshot.gates.length
  ) {
    throw new Error("gate snapshot does not match the authoritative server contract");
  }

  const identities = new Map();
  for (const gate of snapshot.gates) {
    const taskId = validUuid(gate?.taskId);
    const digest = gate?.digest;
    if (taskId === null || typeof digest !== "string" || !TASK_DIGEST.test(digest)) {
      throw new Error("gate snapshot contains an invalid task identity");
    }
    const previous = identities.get(digest);
    if (previous !== undefined && previous !== taskId) {
      throw new Error(`gate snapshot maps one task digest to multiple UUIDs: ${digest}`);
    }
    identities.set(digest, taskId);
  }
  return identities;
}

/** Publish only a validated UUID or a one-way, move-stable identifier. */
function trialId(result, entryName) {
  const harborId = result?.id;
  if (validUuid(harborId) !== null) return validUuid(harborId);
  return `trial-${stableDigest(
    validUuid(result?.config?.job_id),
    result?.trial_name ?? null,
    result?.task_name ?? null,
    result?.task_checksum ?? null,
    result?.started_at ?? null,
    result?.finished_at ?? null,
    entryName,
  )}`;
}

function stableJobIdentity(result) {
  return `job-${stableDigest(
    validUuid(result?.config?.job_id),
    result?.started_at ?? null,
    result?.finished_at ?? null,
    result?.task_checksum ?? null,
  )}`;
}

const IDENTITY_FIELDS = new Set([
  "id",
  "job_id",
  "job_name",
  "jobName",
  "trial_id",
  "trial_name",
  "trialId",
  "trialName",
]);

function normalizeSourceIdentity(value, replacements, field = null) {
  if (typeof value === "string") {
    for (const { source, replacement } of replacements) {
      if (value === source && (isSafeExactSecret(source) || IDENTITY_FIELDS.has(field))) {
        return replacement;
      }
    }
    let normalized = value;
    for (const { source, replacement } of replacements) {
      // Short names are common prose fragments. They are still normalized
      // when they occupy a complete leaf/key, but only credential-safe,
      // distinctive identifiers may be rewritten inside larger strings.
      if (isSafeExactSecret(source)) normalized = normalized.replaceAll(source, replacement);
    }
    return normalized;
  }
  if (Array.isArray(value)) {
    return value.map((child) => normalizeSourceIdentity(child, replacements, field));
  }
  if (value !== null && typeof value === "object") {
    const normalized = [];
    const keys = new Set();
    for (const [key, child] of Object.entries(value)) {
      // Object keys are schema. Only a distinctive source identity may be
      // replaced globally; a job named `agent` must not erase ATIF's `agent`.
      let safeKey = normalizeSourceIdentity(
        key,
        replacements.filter(({ source }) => isSafeExactSecret(source)),
      );
      if (keys.has(safeKey)) safeKey = `field-${stableDigest(key, safeKey)}`;
      keys.add(safeKey);
      normalized.push([safeKey, normalizeSourceIdentity(child, replacements, key)]);
    }
    return Object.fromEntries(normalized);
  }
  return value;
}

/** Collect job-confined artifacts and normalize their public identities. */
function collect(jobDir, taskIdentities) {
  const records = [];
  const sourceJobIdentity = resolve(jobDir);
  const canonicalJobIdentity = realpathSync(sourceJobIdentity);
  for (const entry of readdirSync(jobDir, { withFileTypes: true })) {
    if (!entry.isDirectory()) continue;
    const dir = join(jobDir, entry.name);
    const trajectory = readJson(
      join(dir, "agent", "trajectory.json"), "trajectory", canonicalJobIdentity,
    );
    if (!trajectory) continue;

    const result = readJson(join(dir, "result.json"), "result", canonicalJobIdentity);
    const lock = readJson(join(dir, "lock.json"), "lock", canonicalJobIdentity);
    const reward = readJson(
      join(dir, "verifier", "reward.json"), "reward", canonicalJobIdentity,
    );
    const rewardDetails = readJson(
      join(dir, "verifier", "reward-details.json"),
      "reward details",
      canonicalJobIdentity,
    );

    const id = trialId(result, entry.name);
    const safeJobIdentity = stableJobIdentity(result);
    const sourceTrialIdentity = resolve(dir);
    const canonicalTrialIdentity = realpathSync(sourceTrialIdentity);
    const replacements = [
      { source: canonicalTrialIdentity, replacement: `${safeJobIdentity}/${id}` },
      { source: sourceTrialIdentity, replacement: `${safeJobIdentity}/${id}` },
      { source: canonicalJobIdentity, replacement: safeJobIdentity },
      { source: sourceJobIdentity, replacement: safeJobIdentity },
      { source: result?.trial_name, replacement: id },
      { source: result?.id, replacement: id },
      { source: entry.name, replacement: id },
      { source: basename(canonicalJobIdentity), replacement: safeJobIdentity },
      { source: basename(sourceJobIdentity), replacement: safeJobIdentity },
    ]
      .filter(({ source }) => typeof source === "string" && source.length > 0)
      .sort((left, right) => right.source.length - left.source.length);
    const exactIdentifiers = [result?.id, result?.trial_name, entry.name].filter(
      (candidate) =>
        typeof candidate === "string" &&
        candidate !== id &&
        isSafeExactSecret(candidate),
    );
    const taskDigest =
      typeof lock?.task?.digest === "string" && TASK_DIGEST.test(lock.task.digest)
        ? lock.task.digest
        : null;
    if (taskDigest === null) {
      throw new Error("trial has no valid task lock digest");
    }
    const authoritativeTaskId = taskIdentities.get(taskDigest);
    if (validUuid(authoritativeTaskId) === null) {
      throw new Error(`no authoritative task UUID for lock digest ${taskDigest}`);
    }
    const record = {
      id,
      // Harbor's trial_name and directory name are untrusted identifiers.
      // The stable published id is the only representation allowed into
      // stored or served output.
      trialName: id,
      taskName: result?.task_name ?? null,
      taskChecksum: result?.task_checksum ?? null,
      // Harbor's result.task_id is a source descriptor such as {path: ...},
      // not the server-generated Task UUID. The lock digest is the durable
      // version identity shared with the authoritative server snapshot.
      taskId: validUuid(authoritativeTaskId),
      taskDigest,
      jobName: safeJobIdentity,
      startedAt: result?.started_at ?? trajectory.steps?.[0]?.timestamp ?? null,
      finishedAt: result?.finished_at ?? null,
      exceptionType: result?.exception_info?.exception_type ?? null,
      trajectory,
      reward,
      rewardDetails,
    };
    records.push({
      exactIdentifiers,
      // Normalize source identities before the credential pass and before any
      // trial/manifest/verdict/stdout surface is derived from the record.
      record: normalizeSourceIdentity(record, replacements),
    });
  }
  return records;
}

function parseArguments(argv) {
  const paths = [];
  let outputRoot = null;
  let gateSnapshot = OUT_GATES;
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === "--output-root") {
      outputRoot = resolve(argv[++i] ?? "");
    } else if (argv[i] === "--gate-snapshot") {
      gateSnapshot = resolve(argv[++i] ?? "");
    } else {
      paths.push(resolve(argv[i]));
    }
  }
  return { gateSnapshot, jobDirs: paths, outputRoot };
}

export function extract(jobDirs, { outputRoot = null, taskIdentities } = {}) {
  if (jobDirs.length === 0) {
    throw new TypeError("at least one Harbor job directory is required");
  }
  if (!(taskIdentities instanceof Map)) {
    throw new TypeError("authoritative task identities are required");
  }

  const outTrials = outputRoot ? join(outputRoot, "trials") : OUT_TRIALS;
  const outManifest = outputRoot ? join(outputRoot, "manifest.json") : OUT_MANIFEST;
  const outVerdicts = outputRoot ? join(outputRoot, "verdicts.json") : OUT_VERDICTS;
  const maxBytes = Number(process.env.MAX_KB ?? 800) * 1024;
  mkdirSync(outTrials, { recursive: true });
  mkdirSync(dirname(outManifest), { recursive: true });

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
  const published = new Map();

  for (const [jobIndex, jobDir] of jobDirs.entries()) {
    console.log(`job ${jobIndex + 1}`);
    for (const { exactIdentifiers, record } of collect(jobDir, taskIdentities)) {
      // Redact BEFORE measuring and writing, not at render time.
      //
      // The viewer masks credentials when it draws them, which is why its
      // badge reads "credential in artifact" rather than "credential
      // redacted" — an honest label for a view-only mask. But the file on
      // disk was the raw trajectory, so `/trials/<id>.json` served the token
      // verbatim to anyone who fetched it, and the reassuring badge sat above
      // a leak. Masking here is what makes the stored artifact clean.
      //
      // Walk the record BEFORE serializing it. Scrubbing JSON.stringify(record)
      // sees `\"refresh_token\"` when an agent embeds auth.json in a string,
      // so a JSON-key pattern never matches and the renewable token survives.
      // The structured pass sees raw string leaves, preserves keys/numbers,
      // and still scans every free-text value.
      const redactedRecord = redactArtifact(record, exactIdentifiers);
      const json = JSON.stringify(redactedRecord);
      if (json.length > maxBytes) {
        console.log(
          `  - ${record.id} skipped: ${(json.length / 1024) | 0} KB > MAX_KB=${maxBytes / 1024}`,
        );
        continue;
      }
      const previous = published.get(record.id);
      if (previous !== undefined) {
        if (previous === json) {
          console.log(`  = ${record.id} duplicate input ignored`);
          continue;
        }
        throw new Error(`trial identifier collision for ${record.id}`);
      }
      published.set(record.id, json);
      writeFileSync(join(outTrials, `${record.id}.json`), json);

      verdicts[record.id] = {
        trialId: record.id,
        taskName: redactedRecord.taskName,
        taskChecksum: redactedRecord.taskChecksum,
        taskId: redactedRecord.taskId,
        taskDigest: redactedRecord.taskDigest,
        agent: redactedRecord.trajectory.agent?.name ?? "unknown",
        model: redactedRecord.trajectory.agent?.model_name ?? null,
        reward: redactedRecord.reward,
        rewardDetails: redactedRecord.rewardDetails,
        exceptionType: redactedRecord.exceptionType,
      };

      const steps = redactedRecord.trajectory.steps ?? [];
      index.push({
        id: record.id,
        trialName: redactedRecord.trialName,
        taskName: redactedRecord.taskName,
        taskChecksum: redactedRecord.taskChecksum,
        taskId: redactedRecord.taskId,
        taskDigest: redactedRecord.taskDigest,
        jobName: redactedRecord.jobName,
        agent: redactedRecord.trajectory.agent?.name ?? "unknown",
        agentVersion: redactedRecord.trajectory.agent?.version ?? null,
        model: redactedRecord.trajectory.agent?.model_name ?? null,
        schemaVersion: redactedRecord.trajectory.schema_version ?? null,
        stepCount: steps.length,
        toolCallCount: steps.reduce((n, s) => n + (s.tool_calls?.length ?? 0), 0),
        startedAt: redactedRecord.startedAt,
        finishedAt: redactedRecord.finishedAt,
        exceptionType: redactedRecord.exceptionType,
        reward: redactedRecord.reward?.reward ?? null,
        dimensions: redactedRecord.reward
          ? Object.fromEntries(
              Object.entries(redactedRecord.reward).filter(([k]) => k !== "reward"),
            )
          : {},
        costUsd: redactedRecord.trajectory.final_metrics?.total_cost_usd ?? null,
        bytes: json.length,
        sha256: createHash("sha256").update(json).digest("hex").slice(0, 16),
      });
      console.log(
        `  + ${record.id} (${index.at(-1).agent}, ${steps.length} steps, ${(json.length / 1024) | 0} KB)`,
      );
    }
  }

  index.sort((a, b) => (a.taskName ?? "").localeCompare(b.taskName ?? "") || a.agent.localeCompare(b.agent));
  writeFileSync(outManifest, `${JSON.stringify(index, null, 2)}\n`);
  writeFileSync(outVerdicts, `${JSON.stringify(verdicts, null, 2)}\n`);
  console.log(`\n${index.length} trials → ${outManifest}`);
  console.log(`${Object.keys(verdicts).length} verdicts → ${outVerdicts}`);
}

if (import.meta.url === pathToFileURL(process.argv[1]).href) {
  const { gateSnapshot, jobDirs, outputRoot } = parseArguments(process.argv.slice(2));
  if (jobDirs.length === 0) {
    console.error(
      "usage: node scripts/extract-trials.mjs [--output-root DIR] [--gate-snapshot FILE] <job-dir> [<job-dir> …]",
    );
    process.exit(2);
  }
  extract(jobDirs, { outputRoot, taskIdentities: loadTaskIdentities(gateSnapshot) });
}
