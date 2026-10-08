import { spawnSync } from "node:child_process";
import {
  chmodSync,
  cpSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  realpathSync,
  renameSync,
  rmSync,
  symlinkSync,
  statSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { gzipSync } from "node:zlib";

import { afterEach, describe, expect, it, vi } from "vitest";

import {
  containsExactSecret,
  isSensitiveKey,
  redactArtifact,
  redactSecrets,
} from "../src/lib/credential-patterns.mjs";
import { auditArtifactPaths, publishRemediation } from "./audit-artifacts.mjs";
import { extract, loadTaskIdentities } from "./extract-trials.mjs";

const JWT =
  "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" +
  ".eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ" +
  ".SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c";
const REFRESH = "rt_live_9f8e7d6c5b4a32100987654321abcdef";
const ACCOUNT = "acct_884412_not_a_real_one";
const TRIAL_UUID = "8f5ab23e-70c1-4b2a-a419-e53c475f6b31";
const TASK_ID = "1e561b6d-3eaa-4691-89da-8f0ebad04ef7";
const TASK_DIGEST = `sha256:${"b".repeat(64)}`;
const AUDIT_SCRIPT = join(process.cwd(), "scripts", "audit-artifacts.mjs");
const EXTRACT_SCRIPT = join(process.cwd(), "scripts", "extract-trials.mjs");
const TEMP_ROOTS = [];

function temporaryRoot(prefix) {
  const root = mkdtempSync(prefix);
  TEMP_ROOTS.push(root);
  return root;
}

function extractTrials(jobDirs, { outputRoot }) {
  return extract(jobDirs, {
    outputRoot,
    taskIdentities: new Map([[TASK_DIGEST, TASK_ID]]),
  });
}

afterEach(() => {
  for (const root of TEMP_ROOTS.splice(0)) rmSync(root, { recursive: true, force: true });
});

function encodeJson(value, depth) {
  let encoded = value;
  for (let index = 0; index < depth; index += 1) encoded = JSON.stringify(encoded);
  return encoded;
}

function writeTarOctal(header, offset, length, value) {
  header.write(`${value.toString(8).padStart(length - 1, "0")}\0`, offset, length, "ascii");
}

function tarArchive(entries) {
  const parts = [];
  for (const { name, content = "", declaredSize = null, type = 0x30 } of entries) {
    const body = Buffer.from(content);
    const header = Buffer.alloc(512);
    header.write(name, 0, 100, "utf8");
    writeTarOctal(header, 100, 8, 0o600);
    writeTarOctal(header, 108, 8, 0);
    writeTarOctal(header, 116, 8, 0);
    writeTarOctal(header, 124, 12, declaredSize ?? body.length);
    writeTarOctal(header, 136, 12, 0);
    header.fill(0x20, 148, 156);
    header[156] = type;
    header.write("ustar\0", 257, 6, "ascii");
    header.write("00", 263, 2, "ascii");
    const checksum = header.reduce((sum, byte) => sum + byte, 0);
    header.write(`${checksum.toString(8).padStart(6, "0")}\0 `, 148, 8, "ascii");
    parts.push(header, body, Buffer.alloc((512 - (body.length % 512)) % 512));
  }
  parts.push(Buffer.alloc(1024));
  return Buffer.concat(parts);
}

function writeTrial(
  jobDir,
  {
    trialDirectory = "widget__ABC123",
    trialName = "widget__ABC123",
    trialId = TRIAL_UUID,
    startedAt = "2026-08-18T12:00:00Z",
    finishedAt = "2026-08-18T12:01:00Z",
  } = {},
) {
  const trialDir = join(jobDir, trialDirectory);
  mkdirSync(join(trialDir, "agent"), { recursive: true });
  mkdirSync(join(trialDir, "verifier"), { recursive: true });

  const authJson = JSON.stringify({
    auth_mode: "chatgpt",
    tokens: { access_token: JWT, refresh_token: REFRESH, account_id: ACCOUNT },
  });
  const shellEscapedAuth = authJson.replaceAll('"', '\\"');
  writeFileSync(
    join(trialDir, "agent", "trajectory.json"),
    JSON.stringify({
      schema_version: "ATIF-v1.7",
      agent: { name: "codex", model_name: "gpt-test" },
      steps: [
        {
          step_id: 1,
          timestamp: "2026-08-18T12:00:00Z",
          source: "agent",
          tool_calls: [
            {
              tool_call_id: "call-1",
              function_name: "shell",
              // This becomes an escaped JSON string in the stored artifact.
              arguments: {
                auth_json: authJson,
                double_encoded_auth: JSON.stringify(JSON.stringify(authJson)),
                shell_escaped_auth: `shell --auth '${shellEscapedAuth}'`,
                retry_count: 101,
              },
            },
          ],
          extra: {
            nested: {
              tokens: {
                refresh_token: REFRESH,
                account_id: ACCOUNT,
                client_secret: `renewable-prefix::${JWT}`,
              },
              token_containers: {
                refresh_token: [
                  "opaque-array-refresh",
                  { value: "opaque-nested-refresh", retry_count: 101 },
                ],
              },
            },
            score: 1.01,
            credential_fields: {
              api_key: "k7",
              vendor_api_key: "opaque-vendor-api-key",
              password: "opaque-password",
              database_password: "opaque-database-password",
              secret: "opaque-secret",
              signing_secret: "opaque-signing-secret",
              authorization: "opaque-authorization",
              cookie: "opaque-cookie",
              AWS_SECRET_ACCESS_KEY: "opaque-aws-secret",
              aws_session_token: "opaque-aws-session",
              azure_client_secret: "opaque-azure-secret",
              google_application_credentials: "opaque-google-credentials",
            },
          },
        },
      ],
      final_metrics: { total_cost_usd: 1.01 },
    }),
  );
  writeFileSync(
    join(trialDir, "result.json"),
    JSON.stringify({
      id: trialId,
      trial_name: trialName,
      task_name: "acme/widget",
      // Harbor's TaskId is a structured source descriptor, never the platform UUID.
      task_id: { path: "data/harbor/acme/tasks/widget" },
      task_checksum: "abc123",
      started_at: startedAt,
      finished_at: finishedAt,
      exception_info: null,
    }),
  );
  writeFileSync(
    join(trialDir, "lock.json"),
    JSON.stringify({ schema_version: 2, task: { name: "widget", digest: TASK_DIGEST } }),
  );
  writeFileSync(join(trialDir, "verifier", "reward.json"), JSON.stringify({ reward: 1.0 }));
  return authJson;
}

describe("trial extraction credential boundary", () => {
  it.each([
    "agent/trajectory.json",
    "result.json",
    "lock.json",
    "verifier/reward.json",
    "verifier/reward-details.json",
    "agent",
    "verifier",
  ])("refuses an artifact symlink outside its job: %s", (artifact) => {
    const root = temporaryRoot(join(tmpdir(), "ge-extract-link-escape-"));
    const jobDir = join(root, "job");
    const outDir = join(root, "out");
    writeTrial(jobDir);
    const path = join(jobDir, "widget__ABC123", artifact);
    const outside = join(root, "job-sibling-artifact");
    if (existsSync(path)) renameSync(path, outside);
    else writeFileSync(outside, JSON.stringify({ marker: "outside-job-data" }));
    symlinkSync(outside, path);

    expect(() => extractTrials([jobDir], { outputRoot: outDir })).toThrow(
      /artifact path escapes its Harbor job/,
    );
    expect(readdirSync(join(outDir, "trials"))).toEqual([]);
  });

  it("scrubs escaped and structured auth material before stored bytes are written", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-extract-"));
    const jobDir = join(root, "job");
    const outDir = join(root, "out");
    const authJson = writeTrial(jobDir);

    extractTrials([jobDir], { outputRoot: outDir });

    const bytes = readFileSync(join(outDir, "trials", `${TRIAL_UUID}.json`), "utf8");
    expect(bytes).not.toContain(JWT);
    expect(bytes).not.toContain(REFRESH);
    expect(bytes).not.toContain(ACCOUNT);
    expect(bytes).not.toContain(authJson);
    expect(bytes).not.toContain("renewable-prefix");
    expect(bytes).not.toContain("opaque-array-refresh");
    expect(bytes).not.toContain("opaque-nested-refresh");
    for (const sensitiveValue of [
      "opaque-vendor-api-key",
      "opaque-password",
      "opaque-database-password",
      "opaque-secret",
      "opaque-signing-secret",
      "opaque-authorization",
      "opaque-cookie",
      "opaque-aws-secret",
      "opaque-aws-session",
      "opaque-azure-secret",
      "opaque-google-credentials",
    ]) {
      expect(bytes).not.toContain(sensitiveValue);
    }
    expect(bytes).toContain("redacted:oauth-jwt");
    expect(bytes).toContain("redacted:keyed-secret");

    const stored = JSON.parse(bytes);
    const step = stored.trajectory.steps[0];
    expect(step.tool_calls[0].arguments.retry_count).toBe(101);
    expect(step.extra.score).toBe(1.01);
    expect(step.extra.credential_fields.api_key).toBe("«redacted:keyed-secret»");
    expect(step.extra.nested.token_containers.refresh_token).toEqual([
      "«redacted:keyed-secret»",
      { value: "«redacted:keyed-secret»", retry_count: 101 },
    ]);
    expect(stored.reward.reward).toBe(1.0);
    expect(stored.taskId).toBe(TASK_ID);
    expect(stored.taskDigest).toBe(TASK_DIGEST);
    expect(JSON.parse(readFileSync(join(outDir, "manifest.json"), "utf8"))[0].taskDigest).toBe(
      TASK_DIGEST,
    );
  });

  it("fails closed when the lock digest has no authoritative platform UUID", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-extract-missing-task-identity-"));
    const jobDir = join(root, "job");
    const outDir = join(root, "out");
    writeTrial(jobDir);

    expect(() =>
      extract([jobDir], {
        outputRoot: outDir,
        taskIdentities: new Map([[`sha256:${"c".repeat(64)}`, TASK_ID]]),
      }),
    ).toThrow(/no authoritative task UUID for lock digest/);
  });

  it("CLI resolves Harbor task objects through a validated gate snapshot", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-extract-task-snapshot-"));
    const jobDir = join(root, "job");
    const outDir = join(root, "out");
    const snapshot = join(root, "gates.json");
    writeTrial(jobDir);
    writeFileSync(
      snapshot,
      JSON.stringify({
        source: "validity_gate_results via ValidityGateRead",
        gateRowsTotal: 1,
        gateRowsNotRun: 1,
        gates: [{ taskId: TASK_ID, digest: TASK_DIGEST, outcome: "not_run" }],
      }),
    );

    const result = spawnSync(
      process.execPath,
      [EXTRACT_SCRIPT, "--output-root", outDir, "--gate-snapshot", snapshot, jobDir],
      { cwd: process.cwd(), encoding: "utf8" },
    );

    expect(result.status, result.stderr).toBe(0);
    const [manifest] = JSON.parse(readFileSync(join(outDir, "manifest.json"), "utf8"));
    expect(manifest.taskId).toBe(TASK_ID);
    expect(manifest.taskDigest).toBe(TASK_DIGEST);
  });

  it("fresh real-corpus regeneration preserves seven durable task pairs with two trials each", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-extract-real-corpus-"));
    const stagedJobs = [join(root, "complete"), join(root, "partial")];
    const source = join(
      process.cwd(),
      "..",
      "services",
      "api",
      "tests",
      "data",
      "harbor_job_complete",
    );
    const committedManifest = JSON.parse(
      readFileSync(join(process.cwd(), "src", "data", "real", "manifest.json"), "utf8"),
    );
    const expectedPairs = new Set(
      committedManifest.map(({ taskId, taskDigest }) => `${taskDigest}\0${taskId}`),
    );
    const selectedDigests = new Set(committedManifest.map(({ taskDigest }) => taskDigest));

    stagedJobs.forEach((job) => mkdirSync(job, { recursive: true }));
    let replayIndex = 0;
    for (const entry of readdirSync(source, { withFileTypes: true })) {
      if (!entry.isDirectory()) continue;
      const trialDir = join(source, entry.name);
      const lock = JSON.parse(readFileSync(join(trialDir, "lock.json"), "utf8"));
      if (!selectedDigests.has(lock.task.digest)) continue;
      const firstDir = join(stagedJobs[0], entry.name);
      cpSync(trialDir, firstDir, { recursive: true });
      const replayName = `${entry.name}-replay`;
      const replayDir = join(stagedJobs[1], replayName);
      cpSync(trialDir, replayDir, { recursive: true });
      const resultPath = join(replayDir, "result.json");
      const result = JSON.parse(readFileSync(resultPath, "utf8"));
      replayIndex += 1;
      result.id = `00000000-0000-4000-8000-${String(replayIndex).padStart(12, "0")}`;
      writeFileSync(resultPath, JSON.stringify(result));
      for (const stagedDir of [firstDir, replayDir]) {
        const stagedResult = JSON.parse(
          readFileSync(join(stagedDir, "result.json"), "utf8"),
        );
        mkdirSync(join(stagedDir, "agent"), { recursive: true });
        writeFileSync(
          join(stagedDir, "agent", "trajectory.json"),
          JSON.stringify({
            schema_version: "ATIF-v1.7",
            agent: {
              name: stagedResult.config.agent.name,
              model_name: stagedResult.config.agent.model_name,
            },
            steps: [],
          }),
        );
      }
    }

    const outputRoot = join(root, "out");
    const taskIdentities = loadTaskIdentities(
      join(process.cwd(), "src", "data", "real", "gates.json"),
    );
    extract(stagedJobs, { outputRoot, taskIdentities });

    const regenerated = JSON.parse(
      readFileSync(join(outputRoot, "manifest.json"), "utf8"),
    );
    const grouped = Map.groupBy(regenerated, ({ taskId }) => taskId);
    expect(regenerated).toHaveLength(14);
    expect(grouped.size).toBe(7);
    expect([...grouped.values()].map((trials) => trials.length)).toEqual(
      Array(7).fill(2),
    );
    expect(
      new Set(regenerated.map(({ taskId, taskDigest }) => `${taskDigest}\0${taskId}`)),
    ).toEqual(expectedPairs);
    expect(
      regenerated.every(({ taskId, taskDigest }) => taskIdentities.get(taskDigest) === taskId),
    ).toBe(true);
  });

  it("never publishes or prints a raw trial-derived identifier", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-extract-unsafe-id-"));
    const jobDir = join(root, "job");
    const outDir = join(root, "out");
    const rawId = "opaque_trial_identifier_4f72c9a8";
    writeTrial(jobDir, {
      trialDirectory: rawId,
      trialName: rawId,
      trialId: rawId,
    });
    const trajectoryPath = join(jobDir, rawId, "agent", "trajectory.json");
    const trajectory = JSON.parse(readFileSync(trajectoryPath, "utf8"));
    trajectory.raw_trial_id = rawId;
    trajectory.source_identity = {
      job_path: jobDir,
      trial_path: join(jobDir, rawId),
      job_component: "job",
      nested: [{ value: `opened ${join(jobDir, rawId, "agent", "trajectory.json")}` }],
    };
    trajectory[jobDir] = { [rawId]: "job" };
    writeFileSync(trajectoryPath, JSON.stringify(trajectory));
    const brokenDir = join(jobDir, `${rawId}-broken`, "agent");
    mkdirSync(brokenDir, { recursive: true });
    writeFileSync(join(brokenDir, "trajectory.json"), "{");
    const output = [];
    const log = vi.spyOn(console, "log").mockImplementation((...values) => {
      output.push(values.join(" "));
    });
    const warn = vi.spyOn(console, "warn").mockImplementation((...values) => {
      output.push(values.join(" "));
    });

    try {
      extractTrials([jobDir], { outputRoot: outDir });
    } finally {
      log.mockRestore();
      warn.mockRestore();
    }

    const manifestText = readFileSync(join(outDir, "manifest.json"), "utf8");
    const verdictText = readFileSync(join(outDir, "verdicts.json"), "utf8");
    const manifest = JSON.parse(manifestText);
    const filenames = readdirSync(join(outDir, "trials"));
    const storedText = readFileSync(join(outDir, "trials", filenames[0]), "utf8");
    const stored = JSON.parse(storedText);
    expect(manifest[0].id).toMatch(/^trial-[0-9a-f]{32}$/);
    expect(manifest[0].trialName).toBe(manifest[0].id);
    expect(filenames).toEqual([`${manifest[0].id}.json`]);
    for (const surface of [
      manifestText,
      verdictText,
      output.join("\n"),
      filenames.join("\n"),
      storedText,
    ]) {
      expect(surface).not.toContain(rawId);
      expect(surface).not.toContain(jobDir);
    }
    expect(stored.trajectory.source_identity.job_path).toBe(stored.jobName);
    expect(stored.trajectory.source_identity.trial_path).toBe(
      `${stored.jobName}/${stored.id}`,
    );
    expect(stored.trajectory.source_identity.job_component).toBe("job");
    expect(Object.keys(stored.trajectory)).not.toContain(jobDir);
    expect(JSON.stringify(stored.trajectory.source_identity.nested)).toContain(stored.id);
  });

  it("normalizes lexical and canonical identities when a job root is a symlink", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-extract-source-symlink-"));
    const physicalJob = join(root, "physical-job-sensitive-name");
    const jobAlias = join(root, "job-alias-sensitive-name");
    const outDir = join(root, "out");
    const rawId = "opaque_trial_symlink_identity_4f72c9a8";
    writeTrial(physicalJob, {
      trialDirectory: rawId,
      trialName: rawId,
      trialId: rawId,
    });
    symlinkSync(physicalJob, jobAlias);
    const lexicalTrial = join(jobAlias, rawId);
    const canonicalJob = realpathSync(jobAlias);
    const canonicalTrial = realpathSync(lexicalTrial);
    const trajectoryPath = join(physicalJob, rawId, "agent", "trajectory.json");
    const trajectory = JSON.parse(readFileSync(trajectoryPath, "utf8"));
    trajectory.source_paths = {
      lexical_job: jobAlias,
      canonical_job: canonicalJob,
      lexical_trial: lexicalTrial,
      canonical_trial: canonicalTrial,
      log: `opened ${canonicalTrial}/agent/trajectory.json`,
    };
    writeFileSync(trajectoryPath, JSON.stringify(trajectory));
    const resultPath = join(physicalJob, rawId, "result.json");
    const result = JSON.parse(readFileSync(resultPath, "utf8"));
    result.task_name = `task loaded from ${canonicalJob}`;
    writeFileSync(resultPath, JSON.stringify(result));
    writeFileSync(
      join(physicalJob, rawId, "verifier", "reward-details.json"),
      JSON.stringify({ reason: `graded ${canonicalTrial}` }),
    );
    const output = [];
    const log = vi.spyOn(console, "log").mockImplementation((...values) => {
      output.push(values.join(" "));
    });

    try {
      extractTrials([jobAlias], { outputRoot: outDir });
    } finally {
      log.mockRestore();
    }

    const manifestText = readFileSync(join(outDir, "manifest.json"), "utf8");
    const verdictText = readFileSync(join(outDir, "verdicts.json"), "utf8");
    const [trialFile] = readdirSync(join(outDir, "trials"));
    const trialText = readFileSync(join(outDir, "trials", trialFile), "utf8");
    for (const surface of [trialText, manifestText, verdictText, output.join("\n")]) {
      for (const sourceIdentity of [
        jobAlias,
        canonicalJob,
        lexicalTrial,
        canonicalTrial,
      ]) {
        expect(surface).not.toContain(sourceIdentity);
      }
      expect(surface).not.toContain(rawId);
    }
  });

  it("keeps semantic keys intact when a job basename is an ATIF field name", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-extract-semantic-key-"));
    const jobDir = join(root, "agent");
    const outDir = join(root, "out");
    writeTrial(jobDir);

    extractTrials([jobDir], { outputRoot: outDir });

    const stored = JSON.parse(
      readFileSync(join(outDir, "trials", `${TRIAL_UUID}.json`), "utf8"),
    );
    expect(stored.trajectory.agent.name).toBe("codex");
    expect(Object.hasOwn(stored.trajectory, "agent")).toBe(true);
  });

  it("derives the same fallback trial id after relocating identical input", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-extract-relocation-"));
    const first = join(root, "first", "job");
    const second = join(root, "second", "job");
    const firstOut = join(root, "first-out");
    const secondOut = join(root, "second-out");
    writeTrial(first, { trialId: "not-a-uuid" });
    writeTrial(second, { trialId: "not-a-uuid" });

    extractTrials([first], { outputRoot: firstOut });
    extractTrials([second], { outputRoot: secondOut });

    expect(JSON.parse(readFileSync(join(firstOut, "manifest.json"), "utf8"))[0].id).toBe(
      JSON.parse(readFileSync(join(secondOut, "manifest.json"), "utf8"))[0].id,
    );
  });

  it("deduplicates relocated copies with identical stable fallback metadata", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-extract-fallback-jobs-"));
    const first = join(root, "first", "job");
    const second = join(root, "second", "job");
    const out = join(root, "out");
    writeTrial(first, { trialId: "not-a-uuid" });
    writeTrial(second, { trialId: "not-a-uuid" });

    extractTrials([first, second], { outputRoot: out });

    const manifest = JSON.parse(readFileSync(join(out, "manifest.json"), "utf8"));
    expect(manifest).toHaveLength(1);
    expect(readdirSync(join(out, "trials"))).toHaveLength(1);
  });

  it("distinguishes fallback trials from separate runs without using input order", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-extract-fallback-runs-"));
    const first = join(root, "first", "job");
    const second = join(root, "second", "job");
    const forwardOut = join(root, "forward-out");
    const reverseOut = join(root, "reverse-out");
    writeTrial(first, { trialId: "not-a-uuid" });
    writeTrial(second, {
      trialId: "not-a-uuid",
      startedAt: "2026-08-18T13:00:00Z",
      finishedAt: "2026-08-18T13:01:00Z",
    });

    extractTrials([first, second], { outputRoot: forwardOut });
    extractTrials([second, first], { outputRoot: reverseOut });

    const ids = (output) =>
      JSON.parse(readFileSync(join(output, "manifest.json"), "utf8"))
        .map(({ id }) => id)
        .sort();
    expect(new Set(ids(forwardOut)).size).toBe(2);
    expect(ids(reverseOut)).toEqual(ids(forwardOut));
  });

  it("refuses conflicting fallback content with the same stable run metadata", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-extract-fallback-collision-"));
    const first = join(root, "first", "job");
    const second = join(root, "second", "job");
    const out = join(root, "out");
    writeTrial(first, { trialId: "not-a-uuid" });
    writeTrial(second, { trialId: "not-a-uuid" });
    const secondTrajectory = join(
      second,
      "widget__ABC123",
      "agent",
      "trajectory.json",
    );
    const changed = JSON.parse(readFileSync(secondTrajectory, "utf8"));
    changed.steps[0].message = "different run content";
    writeFileSync(secondTrajectory, JSON.stringify(changed));

    expect(() => extractTrials([first, second], { outputRoot: out })).toThrow(
      /trial identifier collision/,
    );
  });

  it("runs exact composite values before token-shape replacement", () => {
    const authJson = JSON.stringify({
      tokens: { access_token: JWT, refresh_token: REFRESH, account_id: ACCOUNT },
    });
    expect(redactSecrets(`auth=${authJson}`, [authJson])).toBe(
      "auth=«redacted:exact-secret»",
    );
    expect(containsExactSecret(JSON.parse(authJson), [authJson])).toBe(true);
    const reordered = {
      tokens: { account_id: ACCOUNT, refresh_token: REFRESH, access_token: JWT },
    };
    expect(redactArtifact(reordered, [authJson])).toBe(
      "«redacted:exact-secret»",
    );
    for (const encoded of [
      JSON.stringify(JSON.stringify(authJson)),
      `shell --auth '${authJson.replaceAll('"', '\\"')}'`,
    ]) {
      expect(redactSecrets(encoded, [authJson])).toContain("redacted:exact-secret");
      expect(redactSecrets(encoded, [authJson])).not.toContain(REFRESH);
      expect(containsExactSecret(encoded, [authJson])).toBe(true);
    }
  });

  it("orders composite object keys by Unicode code point like Python", () => {
    const secret = JSON.stringify({ "\ue000": "private", "😀": "credential" });
    const reordered = { "😀": "credential", "\ue000": "private" };
    expect(redactArtifact(reordered, [secret])).toBe("«redacted:exact-secret»");
  });

  it("uses JSON types for exact composites and the shared sensitive-key policy", () => {
    for (const [registered, numeric] of [
      [true, 1],
      [false, 0],
    ]) {
      const typedSecret = JSON.stringify({ enabled: registered, access_token: JWT });
      expect(redactArtifact({ access_token: JWT, enabled: registered }, [typedSecret])).toBe(
        "«redacted:exact-secret»",
      );
      expect(redactArtifact({ access_token: JWT, enabled: numeric }, [typedSecret])).not.toBe(
        "«redacted:exact-secret»",
      );
      expect(
        containsExactSecret({ access_token: JWT, enabled: numeric }, [typedSecret]),
      ).toBe(false);
    }

    for (const key of [
      "api_key",
      "vendor_api_key",
      "password",
      "database-password",
      "secret",
      "signing_secret",
      "Authorization",
      "Cookie",
      "Set-Cookie",
      "AWS_SECRET_ACCESS_KEY",
      "aws_session_token",
      "azure_client_secret",
      "google_application_credentials",
      "github_pat",
      "GITHUB_TOKEN",
      "oauth_token",
      "ssh_private_key",
      "vendor_private_key",
      "vendor_token",
      String.raw`github\u005ftoken`,
      "refreshToken",
      "accessToken",
      "clientSecret",
      "githubToken",
      "APIKey",
      "openAIKey",
      String.raw`refresh\u0054oken`,
    ]) {
      expect(isSensitiveKey(key), key).toBe(true);
    }
    for (const key of [
      "password_policy",
      "secretary",
      "api_keyboard",
      "token_count",
      "bos_token",
      "eos_token",
      "mask_token",
      "pad_token",
      "start_token",
      "stop_token",
      "unk_token",
    ]) {
      expect(isSensitiveKey(key), key).toBe(false);
    }
    const unicodeKey = String.raw`{\"github\u005ftoken\":\"opaque-renewable-material-4f72c9a8\"}`;
    expect(redactSecrets(unicodeKey)).not.toContain("opaque-renewable-material-4f72c9a8");

    // Contract: decode JSON Unicode escapes, fold ASCII A-Z only, then turn
    // every non-ASCII/non-alphanumeric run into one underscore. Python uses
    // the same rule; neither runtime may apply its own Unicode case folding.
    for (const [literal, escaped] of [
      ["paßword", String.raw`pa\u00dfword`],
      ["ſecret", String.raw`\u017fecret`],
    ]) {
      expect(isSensitiveKey(literal)).toBe(false);
      expect(isSensitiveKey(escaped)).toBe(false);
    }
  });

  it("redacts the Bearer scheme with ASCII-case-insensitive matching", () => {
    const token = "m".repeat(40);
    for (const scheme of ["Bearer", "bearer", "bEaReR", "BEARER"]) {
      const scrubbed = redactSecrets(`Authorization: ${scheme} ${token}`);
      expect(scrubbed).not.toContain(token);
      expect(scrubbed).toContain("redacted:bearer");
    }
  });

  it("finds exact composites beyond four JSON encoding layers without a depth cap", () => {
    const authJson = JSON.stringify({ opaque: "refresh_material_4f72c9a8" });
    for (const depth of [4, 7]) {
      const encoded = encodeJson(authJson, depth);
      expect(redactSecrets(encoded, [authJson])).toBe("«redacted:exact-secret»");
      expect(containsExactSecret(encoded, [authJson])).toBe(true);
    }

    const ordinary = "ordinary diagnostic output\n".repeat(10_000);
    expect(redactSecrets(ordinary, [authJson])).toBe(ordinary);
  });

  it("reuses prepared exact forms across large structured inventories", () => {
    const authJson = JSON.stringify({ opaque: "refresh_material_4f72c9a8" });
    const inventory = Array.from({ length: 10_000 }, (_, index) => `ordinary-${index}`);
    inventory.unshift("ordinary".repeat(100));
    inventory.push(JSON.stringify(authJson));
    const preparations = [];
    expect(
      containsExactSecret(inventory, [authJson], {
        onPrepare: (kind) => preparations.push(kind),
      }),
    ).toBe(true);
    expect(preparations.filter((kind) => kind === "context")).toHaveLength(1);
    expect(preparations.filter((kind) => kind === "forms")).toHaveLength(1);
  });

  it("preserves numeric values and only rewrites credential-bearing keys", () => {
    expect(
      redactArtifact({ account_id: 101, refresh_token: 1, nested: { score: 1.01 } }),
    ).toEqual({ account_id: 101, refresh_token: 1, nested: { score: 1.01 } });

    const opaqueKey = "opaque_object_key_4f72c9a8";
    const scrubbedKeys = redactArtifact({ [opaqueKey]: 101, [JWT]: 1.01 }, [opaqueKey]);
    expect(JSON.stringify(scrubbedKeys)).not.toContain(opaqueKey);
    expect(JSON.stringify(scrubbedKeys)).not.toContain(JWT);
    expect(Object.values(scrubbedKeys)).toEqual([101, 1.01]);

    const prototypeKey = redactArtifact(
      JSON.parse('{"__proto__":{"refresh_token":"opaque-renewable-value"}}'),
    );
    expect(Object.hasOwn(prototypeKey, "__proto__")).toBe(true);
    expect(prototypeKey.__proto__).toEqual({
      refresh_token: "«redacted:keyed-secret»",
    });
  });

  it("names scrubbed key collisions independently of source object order", () => {
    const first = `sk-proj-${"FirstCredential9".repeat(2)}`;
    const second = `sk-proj-${"SecondCredential8".repeat(2)}`;
    const existingMarker = "«redacted:credential-key-1»";
    const forward = redactArtifact({
      [first]: "first",
      [existingMarker]: "safe",
      [second]: "second",
    });
    const reverse = redactArtifact({
      [second]: "second",
      [existingMarker]: "safe",
      [first]: "first",
    });

    expect(forward).toEqual(reverse);
    expect(forward).toEqual({
      [existingMarker]: "safe",
      "«redacted:credential-key-2»": "first",
      "«redacted:credential-key-3»": "second",
    });
    expect(JSON.stringify(forward)).not.toContain(first);
    expect(JSON.stringify(forward)).not.toContain(second);
  });

  it("lets sensitive key context dominate partial hits and propagate through containers", () => {
    const partial = `renewable-prefix::${JWT}`;
    expect(
      redactArtifact({
        refresh_token: partial,
        account_id: ["opaque-account", { nested: "opaque-nested", sequence: 101 }],
      }),
    ).toEqual({
      refresh_token: "«redacted:keyed-secret»",
      account_id: [
        "«redacted:keyed-secret»",
        { nested: "«redacted:keyed-secret»", sequence: 101 },
      ],
    });
  });

  it("does not mark empty credential fields or leak credential-shaped object keys", () => {
    const hostileKey = `sk-ant-${"A9x_Kd3".repeat(8)}_token`;
    expect(redactArtifact({ refreshToken: "", clientSecret: "   " })).toEqual({
      refreshToken: "",
      clientSecret: "   ",
    });
    expect(JSON.stringify(redactArtifact({ [hostileKey]: "opaque-renewable-value" }))).not.toContain(
      hostileKey,
    );
  });

  it("keeps following fields intact when a keyed value ends in a backslash", () => {
    let artifact = JSON.stringify({ refreshToken: "opaque\\", score: 1.01 });
    for (let depth = 0; depth < 4; depth += 1) {
      let decoded = redactSecrets(artifact);
      for (let layer = 0; layer < depth; layer += 1) decoded = JSON.parse(decoded);
      expect(JSON.parse(decoded)).toEqual({
        refreshToken: "«redacted:keyed-secret»",
        score: 1.01,
      });
      artifact = JSON.stringify(artifact);
    }
  });

  it("does not let a noncanonical escape prefix hide later keyed JSON", () => {
    const scrubbed = redactSecrets(
      String.raw`\\"prefix {"refresh_token":"opaque-renewable-material"}`,
    );

    expect(scrubbed).not.toContain("opaque-renewable-material");
    expect(scrubbed).toContain("«redacted:keyed-secret»");
  });

  it("scans a JSON document carried by an innocuous key", () => {
    // Adapters routinely stuff a whole document into a `data`/`output` field.
    // The outer key says nothing, so the scan has to descend into the value.
    const scrubbed = redactSecrets(
      JSON.stringify({ data: JSON.stringify({ refresh_token: "opaque-renewable-material" }) }),
    );

    expect(scrubbed).not.toContain("opaque-renewable-material");
    expect(JSON.parse(JSON.parse(scrubbed).data)).toEqual({
      refresh_token: "«redacted:keyed-secret»",
    });
  });

  it("descends through every encoding layer of an innocuous value", () => {
    const inner = JSON.stringify({ api_key: "opaque-renewable-material" });
    const scrubbed = redactSecrets(
      JSON.stringify({ note: JSON.stringify({ output: inner }) }),
    );

    expect(scrubbed).not.toContain("opaque-renewable-material");
    expect(JSON.parse(JSON.parse(JSON.parse(scrubbed).note).output)).toEqual({
      api_key: "«redacted:keyed-secret»",
    });
  });

  it("handles backslash-heavy text in bounded time without missing keyed JSON", () => {
    const start = performance.now();
    expect(redactSecrets(`{"refreshToken":"opaque-renewable-value"}${"\\".repeat(50_000)}`)).not.toContain(
      "opaque-renewable-value",
    );
    expect(performance.now() - start).toBeLessThan(500);
  });

  it("inventories exact and shape matches and remediates only into a new tree", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-"));
    const source = join(root, "job");
    const copy = join(root, "scrubbed-copy");
    const opaque = "opaque_live_secret_4f72c9a8";
    mkdirSync(source);
    const originalPath = join(source, "trial.json");
    writeFileSync(
      originalPath,
      JSON.stringify({
        credential: opaque,
        log: `Authorization: Bearer ${"a".repeat(32)}`,
        score: 1.01,
      }),
    );

    const report = auditArtifactPaths([source], {
      exactSecrets: [opaque],
      copyTo: copy,
    });

    expect(report.originalsModified).toBe(false);
    expect(report.affectedFiles).toBe(1);
    expect(report.files[0]).toMatchObject({
      exactMatch: true,
      shapeOrKeyMatch: true,
      affected: true,
    });
    expect(readFileSync(originalPath, "utf8")).toContain(opaque);
    const scrubbed = readFileSync(join(copy, "job", "trial.json"), "utf8");
    expect(scrubbed).not.toContain(opaque);
    expect(scrubbed).toContain("redacted:exact-secret");
    expect(JSON.parse(scrubbed).score).toBe(1.01);
  });

  it("classifies oversized non-archive files as unknown without reading them", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-oversized-text-"));
    const source = join(root, "huge.log");
    writeFileSync(source, Buffer.alloc(16 * 1024 * 1024 + 1, 0x61));

    const report = auditArtifactPaths([source]);

    expect(report).toMatchObject({ unknownFiles: 1, affectedFiles: 0, cleanFiles: 0 });
    expect(report.files[0]).toMatchObject({
      kind: "oversized",
      status: "unknown",
      affected: null,
      inspectionComplete: false,
    });
  });

  it("scans raw JSON keys and fails closed on duplicate shadowed keys", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-json-keys-"));
    const source = join(root, "job");
    const copy = join(root, "copy");
    const opaque = "opaque_key_secret_4f72c9a8";
    const shaped = `sk-proj-${"KeySecret9".repeat(3)}`;
    mkdirSync(source);
    writeFileSync(join(source, "key.json"), `{"${opaque}":1,"${shaped}":2}`);
    writeFileSync(
      join(source, "duplicate.json"),
      `{"shadow":"${opaque}","shadow":"safe-value"}`,
    );

    const report = auditArtifactPaths([source], { exactSecrets: [opaque] });

    expect(report).toMatchObject({ affectedFiles: 2, unknownFiles: 1 });
    expect(report.files[0]).toMatchObject({
      exactMatch: true,
      status: "unknown",
      inspectionComplete: false,
      affected: true,
    });
    expect(report.files[1]).toMatchObject({
      exactMatch: true,
      shapeOrKeyMatch: true,
      status: "affected",
    });
    expect(() =>
      auditArtifactPaths([source], { exactSecrets: [opaque], copyTo: copy }),
    ).toThrow(/cannot preserve non-secret JSON bytes|not completely inspected/);
    expect(existsSync(copy)).toBe(false);

    const keyOnly = join(root, "key-only.json");
    const keyCopy = join(root, "key-copy");
    writeFileSync(keyOnly, `{"${opaque}":1,"${shaped}":2}`);
    auditArtifactPaths([keyOnly], { exactSecrets: [opaque], copyTo: keyCopy });
    const copied = readFileSync(join(keyCopy, "key-only.json"), "utf8");
    expect(copied).not.toContain(opaque);
    expect(copied).not.toContain(shaped);
  });

  it("refuses JSON remediation that would collapse distinct keys", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-key-collision-"));
    const source = join(root, "trial.json");
    const copy = join(root, "copy");
    const first = "opaque_first_key_4f72c9a8";
    const second = "opaque_second_key_5e83d0b9";
    writeFileSync(source, `{"${first}":1,"${second}":2}`);

    const report = auditArtifactPaths([source], { exactSecrets: [first, second] });

    expect(report).toMatchObject({ affectedFiles: 1, unknownFiles: 0 });
    expect(() =>
      auditArtifactPaths([source], {
        exactSecrets: [first, second],
        copyTo: copy,
      }),
    ).toThrow(/cannot preserve non-secret JSON bytes/);
    expect(existsSync(copy)).toBe(false);
  });

  it("detects exact-secret JSON keys hidden behind Unicode escapes", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-escaped-key-"));
    const source = join(root, "trial.json");
    const opaque = "opaque_escaped_key_4f72c9a8";
    const escapedKey = [...opaque]
      .map((character) => `\\u${character.codePointAt(0).toString(16).padStart(4, "0")}`)
      .join("");
    writeFileSync(source, `{"${escapedKey}":1}`);

    const report = auditArtifactPaths([source], { exactSecrets: [opaque] });

    expect(JSON.stringify(report)).not.toContain(opaque);
    expect(report).toMatchObject({ affectedFiles: 1, cleanFiles: 0 });
    expect(report.files[0]).toMatchObject({ exactMatch: true, status: "affected" });
  });

  it("preserves JSON numeric lexemes and unrelated bytes during remediation", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-json-lexemes-"));
    const source = join(root, "trial.json");
    const copy = join(root, "copy");
    const opaque = "opaque_numeric_secret_4f72c9a8";
    const original = ` {\n  "score": 1.0,\n  "large": 90071992547409931234567890,\n  "secret": "${opaque}"\n}\n`;
    writeFileSync(source, original);

    auditArtifactPaths([source], { exactSecrets: [opaque], copyTo: copy });

    const remediated = readFileSync(join(copy, "trial.json"), "utf8");
    expect(remediated).toBe(original.replace(opaque, "«redacted:exact-secret»"));
    expect(remediated).toContain('"score": 1.0');
    expect(remediated).toContain("90071992547409931234567890");
  });

  it("detects depth-seven exact secrets inside bounded tar-gzip archives", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-archive-secret-"));
    const source = join(root, "apex_final.tar.gz");
    const destination = join(root, "scrubbed-copy");
    const authJson = JSON.stringify({ opaque: "refresh_material_4f72c9a8" });
    const encoded = encodeJson(authJson, 7);
    const pathToken = `sk-proj-${"ArchivePath9".repeat(3)}`;
    const original = gzipSync(
      tarArchive([{ name: `${pathToken}.json`, content: encoded }]),
    );
    writeFileSync(source, original);

    const report = auditArtifactPaths([source], { exactSecrets: [authJson] });
    const printed = JSON.stringify(report);

    expect(report).toMatchObject({
      cleanFiles: 0,
      affectedFiles: 1,
      unknownFiles: 0,
      originalsModified: false,
    });
    expect(report.files[0]).toMatchObject({
      kind: "tar-gzip",
      status: "affected",
      exactMatch: true,
      shapeOrKeyMatch: true,
      affected: true,
    });
    expect(printed).not.toContain(pathToken);
    expect(() =>
      auditArtifactPaths([source], { exactSecrets: [authJson], copyTo: destination }),
    ).toThrow(/require whole-job quarantine/);
    expect(readFileSync(source)).toEqual(original);
    expect(existsSync(destination)).toBe(false);
  });

  it("classifies fully inspected clean tar-gzip and gzip artifacts as clean", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-archive-clean-"));
    const source = join(root, "apex_final.tar.gz");
    const plainGzip = join(root, "result.json.gz");
    writeFileSync(
      source,
      gzipSync(tarArchive([{ name: "results/trial.json", content: '{"score":1.01}' }])),
    );
    writeFileSync(plainGzip, gzipSync(Buffer.from('{"reward":1.0}')));

    const report = auditArtifactPaths([source, plainGzip]);

    expect(report).toMatchObject({ cleanFiles: 2, affectedFiles: 0, unknownFiles: 0 });
    expect(report.files[0]).toMatchObject({
      kind: "tar-gzip",
      status: "clean",
      affected: false,
    });
    expect(report.files[1]).toMatchObject({
      kind: "gzip",
      status: "clean",
      affected: false,
    });
  });

  it("fails closed on unsafe, oversized, and malformed archives", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-archive-unknown-"));
    const traversal = join(root, "traversal.tar.gz");
    const oversized = join(root, "oversized.tar.gz");
    const bomb = join(root, "bomb.gz");
    const concatenated = join(root, "concatenated.gz");
    const malformed = join(root, "malformed.gz");
    writeFileSync(traversal, gzipSync(tarArchive([{ name: "../escape.json" }])));
    writeFileSync(
      oversized,
      gzipSync(
        tarArchive([
          { name: "large.bin", declaredSize: 8 * 1024 * 1024 + 1 },
        ]),
      ),
    );
    writeFileSync(bomb, gzipSync(Buffer.alloc(16 * 1024 * 1024 + 1, 0x61)));
    writeFileSync(
      concatenated,
      Buffer.concat([gzipSync(Buffer.from("one")), gzipSync(Buffer.from("two"))]),
    );
    writeFileSync(malformed, Buffer.from("not a gzip stream"));

    const report = auditArtifactPaths([
      traversal,
      oversized,
      bomb,
      concatenated,
      malformed,
    ]);

    expect(report).toMatchObject({ cleanFiles: 0, affectedFiles: 0, unknownFiles: 5 });
    for (const file of report.files) {
      expect(file).toMatchObject({
        status: "unknown",
        affected: null,
      });
    }
    expect(report.files.map((file) => file.kind)).toEqual([
      "tar-gzip",
      "tar-gzip",
      "archive-unknown",
      "archive-unknown",
      "archive-unknown",
    ]);
  });

  it("preserves an early exact match when a later tar member forces unknown", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-archive-partial-"));
    const source = join(root, "apex_final.tar.gz");
    const opaque = "opaque_archive_secret_4f72c9a8";
    writeFileSync(
      source,
      gzipSync(
        tarArchive([
          { name: "first.json", content: JSON.stringify({ leaked: opaque }) },
          { name: "unsupported-link", type: 0x32 },
        ]),
      ),
    );

    const report = auditArtifactPaths([source], { exactSecrets: [opaque] });

    expect(report).toMatchObject({ affectedFiles: 1, unknownFiles: 1 });
    expect(report.files[0]).toMatchObject({
      status: "unknown",
      inspectionComplete: false,
      exactMatch: true,
      affected: true,
    });
  });

  it("keeps exact-matching standalone and archived binary data unknown", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-binary-exact-"));
    const standalone = join(root, "attachment.bin");
    const archived = join(root, "attachment.tar.gz");
    const opaque = "opaque_binary_secret_4f72c9a8";
    const binary = Buffer.concat([Buffer.from(opaque), Buffer.from([0, 1, 2, 3])]);
    writeFileSync(standalone, binary);
    writeFileSync(
      archived,
      gzipSync(tarArchive([{ name: "attachment.bin", content: binary }])),
    );

    const report = auditArtifactPaths([standalone, archived], {
      exactSecrets: [opaque],
    });

    expect(report).toMatchObject({ affectedFiles: 2, unknownFiles: 2, cleanFiles: 0 });
    for (const file of report.files) {
      expect(file).toMatchObject({
        exactMatch: true,
        affected: true,
        status: "unknown",
        inspectionComplete: false,
      });
    }
  });

  it("fails closed and retains matches in directory bodies and tar padding", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-archive-padding-"));
    const opaque = "opaque_tar_padding_secret_4f72c9a8";
    const directoryBody = join(root, "directory-body.tar.gz");
    const padded = join(root, "padding.tar.gz");
    writeFileSync(
      directoryBody,
      gzipSync(tarArchive([{ name: "directory", content: opaque, type: 0x35 }])),
    );
    const paddedTar = tarArchive([{ name: "value.txt", content: "x" }]);
    paddedTar.write(opaque, 513, "utf8");
    writeFileSync(padded, gzipSync(paddedTar));

    const report = auditArtifactPaths([directoryBody, padded], { exactSecrets: [opaque] });

    expect(report).toMatchObject({ affectedFiles: 2, unknownFiles: 2 });
    for (const file of report.files) {
      expect(file).toMatchObject({
        kind: "tar-gzip",
        status: "unknown",
        exactMatch: true,
        affected: true,
      });
    }
  });

  it("scans credential material in otherwise ignored tar header fields", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-archive-header-"));
    const opaque = JSON.stringify({
      refresh_token: String.raw`opaque\quoted_material_4f72c9a8`,
    });
    const quoted = JSON.stringify(opaque);
    const sources = [quoted, quoted.slice(1, -1)].map(
      (encoded, index) => {
        const source = join(root, `header-${index}.tar.gz`);
        const archive = tarArchive([{ name: "value.txt", content: "safe" }]);
        // linkname is ignored for a regular member, but every header byte must
        // still receive the same encoded exact-secret inspection as a body.
        archive.write(encoded, 157, 100, "utf8");
        archive.fill(0x20, 148, 156);
        const checksum = archive.subarray(0, 512).reduce((sum, byte) => sum + byte, 0);
        archive.write(`${checksum.toString(8).padStart(6, "0")}\0 `, 148, 8, "ascii");
        writeFileSync(source, gzipSync(archive));
        return source;
      },
    );

    const report = auditArtifactPaths(sources, { exactSecrets: [opaque] });

    expect(report).toMatchObject({ affectedFiles: 2, unknownFiles: 0 });
    for (const file of report.files) {
      expect(file).toMatchObject({
        kind: "tar-gzip",
        status: "affected",
        exactMatch: true,
        inspectionComplete: true,
      });
    }
  });

  it("refuses to overwrite a prior remediation copy", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-existing-"));
    const source = join(root, "trial.json");
    const destination = join(root, "already-there");
    writeFileSync(source, JSON.stringify({ score: 1 }));
    mkdirSync(destination);
    expect(() => auditArtifactPaths([source], { copyTo: destination })).toThrow(
      /refusing to overwrite/,
    );
  });

  it("refuses a partial remediation tree when the job has binary artifacts", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-binary-"));
    const source = join(root, "job");
    const destination = join(root, "scrubbed-copy");
    mkdirSync(source);
    writeFileSync(join(source, "trajectory.json"), JSON.stringify({ score: 1 }));
    writeFileSync(join(source, "attachment.bin"), Buffer.from([0, 1, 2, 3]));

    expect(() => auditArtifactPaths([source], { copyTo: destination })).toThrow(
      /refusing partial remediation/,
    );
    expect(existsSync(destination)).toBe(false);
  });

  it("reports symlinks instead of silently following or omitting them", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-link-"));
    const source = join(root, "job");
    mkdirSync(source);
    symlinkSync("/outside-the-audit-root", join(source, "external"));

    const report = auditArtifactPaths([source]);

    expect(report.binaryFiles).toBe(1);
    expect(report.files[0]).toMatchObject({ kind: "symlink", binary: true });
  });

  it("never prints or copies a credential-bearing source filename", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-secret-path-"));
    const source = join(root, "job");
    const destination = join(root, "scrubbed-copy");
    const token = `sk-proj-${"PathSecret9".repeat(4)}`;
    const opaque = "opaque_path_secret_4f72c9a8";
    mkdirSync(source);
    const secretPath = join(source, `${token}.json`);
    const opaquePath = join(source, `${opaque}.json`);
    writeFileSync(secretPath, JSON.stringify({ score: 1.01 }));
    writeFileSync(opaquePath, JSON.stringify({ score: 0.99 }));

    const report = auditArtifactPaths([source], { exactSecrets: [opaque] });
    const printed = JSON.stringify(report);

    expect(printed).not.toContain(token);
    expect(printed).not.toContain(opaque);
    expect(report.credentialBearingPaths).toBe(2);
    expect(report.files).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ path: null, pathRedacted: true }),
        expect.objectContaining({ path: null, pathRedacted: true }),
      ]),
    );
    expect(() =>
      auditArtifactPaths([source], { exactSecrets: [opaque], copyTo: destination }),
    ).toThrow(/credential-bearing source paths/);
    expect(readFileSync(secretPath, "utf8")).toBe(JSON.stringify({ score: 1.01 }));
    expect(readFileSync(opaquePath, "utf8")).toBe(JSON.stringify({ score: 0.99 }));
    expect(existsSync(destination)).toBe(false);

    const secretsPath = join(root, "live-secrets.json");
    writeFileSync(secretsPath, JSON.stringify([opaque]));
    chmodSync(secretsPath, 0o600);
    const cli = spawnSync(
      process.execPath,
      [AUDIT_SCRIPT, "--secrets-json", secretsPath, source],
      { encoding: "utf8" },
    );
    expect(cli.status).toBe(0);
    expect(`${cli.stdout}${cli.stderr}`).not.toContain(token);
    expect(`${cli.stdout}${cli.stderr}`).not.toContain(opaque);

    const refused = spawnSync(
      process.execPath,
      [
        AUDIT_SCRIPT,
        "--secrets-json",
        secretsPath,
        "--copy-to",
        destination,
        source,
      ],
      { encoding: "utf8" },
    );
    expect(refused.status).toBe(2);
    expect(`${refused.stdout}${refused.stderr}`).not.toContain(token);
    expect(`${refused.stdout}${refused.stderr}`).not.toContain(opaque);
  });

  it("refuses equal, nested, and symlink-aliased remediation destinations", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-containment-"));
    const source = join(root, "job");
    const original = join(source, "trial.json");
    const alias = join(root, "job-alias");
    mkdirSync(source);
    writeFileSync(original, JSON.stringify({ score: 1.01 }));
    symlinkSync(source, alias);
    const before = readFileSync(original, "utf8");

    for (const destination of [source, join(source, "copy"), join(alias, "copy")]) {
      expect(() => auditArtifactPaths([source], { copyTo: destination })).toThrow(
        /outside every source root/,
      );
    }

    expect(readFileSync(original, "utf8")).toBe(before);
    expect(existsSync(join(source, "copy"))).toBe(false);
    expect(existsSync(join(alias, "copy"))).toBe(false);
  });

  it("rejects same-basename source roots before staging or merging them", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-atomic-copy-"));
    const firstParent = join(root, "first");
    const secondParent = join(root, "second");
    const firstRoot = join(firstParent, "collision");
    const secondRoot = join(secondParent, "collision");
    const secondFile = join(secondRoot, "nested.json");
    const destination = join(root, "scrubbed-copy");
    mkdirSync(firstParent);
    mkdirSync(secondRoot, { recursive: true });
    writeFileSync(firstRoot, JSON.stringify({ score: 1.01 }));
    writeFileSync(secondFile, JSON.stringify({ score: 0.99 }));
    const firstBefore = readFileSync(firstRoot);
    const secondBefore = readFileSync(secondFile);

    expect(() => auditArtifactPaths([firstRoot, secondRoot], { copyTo: destination })).toThrow(
      /share a basename/,
    );

    expect(existsSync(destination)).toBe(false);
    expect(readFileSync(firstRoot)).toEqual(firstBefore);
    expect(readFileSync(secondFile)).toEqual(secondBefore);
    expect(readdirSync(root).some((name) => name.startsWith(".ge-remediation-"))).toBe(false);

    const cli = spawnSync(
      process.execPath,
      [AUDIT_SCRIPT, "--copy-to", destination, firstRoot, secondRoot],
      { encoding: "utf8" },
    );
    expect(cli.status).toBe(2);
    expect(existsSync(destination)).toBe(false);
    expect(readdirSync(root).some((name) => name.startsWith(".ge-remediation-"))).toBe(false);
  });

  it("rolls back staging after a mid-write remediation failure", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-write-failure-"));
    const firstRoot = join(root, "first");
    const secondRoot = join(root, "second");
    const firstFile = join(firstRoot, "one.json");
    const secondFile = join(secondRoot, "two.json");
    const destination = join(root, "scrubbed-copy");
    mkdirSync(firstRoot);
    mkdirSync(secondRoot);
    writeFileSync(firstFile, JSON.stringify({ score: 1.01 }));
    writeFileSync(secondFile, JSON.stringify({ score: 0.99 }));
    const firstBefore = readFileSync(firstFile);
    const secondBefore = readFileSync(secondFile);
    let writes = 0;

    expect(() =>
      auditArtifactPaths([firstRoot, secondRoot], {
        copyTo: destination,
        writeArtifact(path, contents) {
          writes += 1;
          if (writes === 2) throw new Error("injected write failure");
          writeFileSync(path, contents);
        },
      }),
    ).toThrow(/injected write failure/);

    expect(existsSync(destination)).toBe(false);
    expect(readFileSync(firstFile)).toEqual(firstBefore);
    expect(readFileSync(secondFile)).toEqual(secondBefore);
    expect(readdirSync(root).some((name) => name.startsWith(".ge-remediation-"))).toBe(false);
  });

  it("refuses a missing copy parent before creating any path segment", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-missing-parent-"));
    const source = join(root, "trial.json");
    const missingParent = join(root, "missing", "nested");
    const destination = join(missingParent, "copy");
    writeFileSync(source, JSON.stringify({ score: 1.0 }));

    expect(() => auditArtifactPaths([source], { copyTo: destination })).toThrow(
      /parent must already exist/,
    );
    expect(existsSync(join(root, "missing"))).toBe(false);
  });

  it("refuses a shared writable copy parent before creating staging or reservation", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-shared-parent-"));
    const source = join(root, "trial.json");
    const sharedParent = join(root, "shared");
    const destination = join(sharedParent, "copy");
    writeFileSync(source, JSON.stringify({ score: 1.0 }));
    mkdirSync(sharedParent);
    chmodSync(sharedParent, 0o777);

    expect(() => auditArtifactPaths([source], { copyTo: destination })).toThrow(
      /must not be writable by group or other users/,
    );
    expect(readdirSync(sharedParent)).toEqual([]);
    expect(existsSync(destination)).toBe(false);
  });

  it("uses a no-clobber reservation when the destination appears at publication", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-publish-race-"));
    const staging = join(root, ".ge-remediation-stage");
    const destination = join(root, "copy");
    mkdirSync(staging);
    writeFileSync(join(staging, "trial.json"), JSON.stringify({ score: 1.0 }));
    mkdirSync(destination);

    expect(() => publishRemediation(staging, destination)).toThrow();
    expect(readdirSync(destination)).toEqual([]);
    expect(readFileSync(join(staging, "trial.json"), "utf8")).toBe(
      JSON.stringify({ score: 1.0 }),
    );
  });

  it("atomically refuses an uncooperative destination created after preflight", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-post-reservation-race-"));
    const staging = join(root, ".ge-remediation-stage");
    const destination = join(root, "copy");
    mkdirSync(staging);
    writeFileSync(join(staging, "one.json"), JSON.stringify({ score: 1.0 }));

    expect(() =>
      publishRemediation(staging, destination, {
        beforeReservation() {
          expect(existsSync(destination)).toBe(false);
          mkdirSync(destination);
          writeFileSync(join(destination, "uncooperative.txt"), "do not replace");
        },
      }),
    ).toThrow();

    expect(readdirSync(destination)).toEqual(["uncooperative.txt"]);
    expect(readFileSync(join(destination, "uncooperative.txt"), "utf8")).toBe(
      "do not replace",
    );
    expect(readFileSync(join(staging, "one.json"), "utf8")).toBe(
      JSON.stringify({ score: 1.0 }),
    );
    const secondStaging = join(root, ".ge-remediation-stage-2");
    const complete = join(root, "complete-copy");
    mkdirSync(secondStaging);
    writeFileSync(join(secondStaging, "two.json"), JSON.stringify({ score: 2.0 }));
    publishRemediation(secondStaging, complete, {
      afterReservation() {
        expect(existsSync(complete)).toBe(true);
        expect(existsSync(join(complete, ".ge-remediation-incomplete"))).toBe(true);
      },
    });
    expect(readFileSync(join(complete, "two.json"), "utf8")).toBe(
      JSON.stringify({ score: 2.0 }),
    );
    expect(existsSync(secondStaging)).toBe(false);
  });

  it("refuses a destination-parent swap before reserving the destination", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-parent-swap-"));
    const staging = join(root, "stage");
    const parent = join(root, "parent");
    const displaced = join(root, "displaced-parent");
    const victim = join(root, "victim");
    const destination = join(parent, "copy");
    mkdirSync(staging);
    // 0o755 whatever the umask: a group-writable parent is refused before the swap check.
    mkdirSync(parent, { mode: 0o755 });
    mkdirSync(victim);
    writeFileSync(join(staging, "trial.json"), "{}\n");

    expect(() =>
      publishRemediation(staging, destination, {
        beforeReservation() {
          renameSync(parent, displaced);
          symlinkSync(victim, parent);
        },
      }),
    ).toThrow(/no longer a real directory|identity changed/);

    expect(readdirSync(victim)).toEqual([]);
    expect(existsSync(join(staging, "trial.json"))).toBe(true);
  });

  it("preserves staged directory modes even under a restrictive umask", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-directory-mode-"));
    const staging = join(root, "stage");
    const nested = join(staging, "nested");
    const destination = join(root, "copy");
    mkdirSync(nested, { recursive: true });
    chmodSync(nested, 0o751);
    writeFileSync(join(nested, "trial.json"), "{}\n");
    const previous = process.umask(0o077);
    try {
      publishRemediation(staging, destination);
    } finally {
      process.umask(previous);
    }
    expect(statSync(join(destination, "nested")).mode & 0o777).toBe(0o751);
    expect(statSync(destination).mode & 0o777).toBe(0o700);
  });

  it("fails closed if the reservation root stops being owner-private", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-reservation-mode-"));
    const staging = join(root, "stage");
    const destination = join(root, "copy");
    mkdirSync(staging);
    writeFileSync(join(staging, "trial.json"), "{}\n");

    expect(() =>
      publishRemediation(staging, destination, {
        afterReservation() {
          chmodSync(destination, 0o755);
        },
      }),
    ).toThrow(/owner-private/);

    expect(existsSync(join(destination, "trial.json"))).toBe(false);
    expect(existsSync(join(staging, "trial.json"))).toBe(true);
  });

  it("serializes concurrent publishers through the no-clobber destination reservation", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-concurrent-publishers-"));
    const firstStaging = join(root, ".ge-remediation-first");
    const secondStaging = join(root, ".ge-remediation-second");
    const destination = join(root, "copy");
    mkdirSync(firstStaging);
    mkdirSync(secondStaging);
    writeFileSync(join(firstStaging, "winner.json"), JSON.stringify({ score: 1.0 }));
    writeFileSync(join(secondStaging, "loser.json"), JSON.stringify({ score: 2.0 }));

    publishRemediation(firstStaging, destination, {
      afterReservation() {
        expect(() => publishRemediation(secondStaging, destination)).toThrow();
        expect(existsSync(destination)).toBe(true);
        expect(existsSync(join(destination, ".ge-remediation-incomplete"))).toBe(true);
      },
    });

    expect(readdirSync(destination)).toEqual(["winner.json"]);
    expect(readFileSync(join(secondStaging, "loser.json"), "utf8")).toBe(
      JSON.stringify({ score: 2.0 }),
    );
  });

  it("never overwrites a file created inside a reserved publication", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-entry-race-"));
    const staging = join(root, ".ge-remediation-stage");
    const destination = join(root, "copy");
    mkdirSync(staging);
    writeFileSync(join(staging, "trial.json"), JSON.stringify({ score: 1.0 }));

    expect(() =>
      publishRemediation(staging, destination, {
        afterReservation() {
          writeFileSync(join(destination, "trial.json"), "uncooperative writer", {
            flag: "wx",
          });
        },
      }),
    ).toThrow();

    expect(readFileSync(join(destination, "trial.json"), "utf8")).toBe(
      "uncooperative writer",
    );
    expect(existsSync(join(destination, ".ge-remediation-incomplete"))).toBe(true);
    expect(existsSync(join(staging, "trial.json"))).toBe(true);
    const report = auditArtifactPaths([destination]);
    expect(report.unknownFiles).toBe(1);
  });

  it("never follows a destination swapped to a victim symlink after reservation", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-reservation-symlink-swap-"));
    const staging = join(root, ".ge-remediation-stage");
    const destination = join(root, "copy");
    const displaced = join(root, "displaced-reservation");
    const victim = join(root, "victim");
    mkdirSync(staging);
    mkdirSync(victim);
    writeFileSync(join(staging, "trial.json"), JSON.stringify({ score: 1.0 }));
    writeFileSync(join(victim, "keep.txt"), "victim bytes");

    expect(() =>
      publishRemediation(staging, destination, {
        afterReservation() {
          renameSync(destination, displaced);
          symlinkSync(victim, destination);
        },
      }),
    ).toThrow();

    expect(readdirSync(victim)).toEqual(["keep.txt"]);
    expect(readFileSync(join(victim, "keep.txt"), "utf8")).toBe("victim bytes");
    expect(existsSync(join(victim, "trial.json"))).toBe(false);
    expect(existsSync(join(staging, "trial.json"))).toBe(true);
    expect(existsSync(join(displaced, ".ge-remediation-incomplete"))).toBe(true);
  });

  it("never certifies an incomplete remediation publication as clean", () => {
    const root = temporaryRoot(join(tmpdir(), "ge-audit-incomplete-copy-"));
    writeFileSync(join(root, "trial.json"), JSON.stringify({ score: 1.0 }));
    writeFileSync(
      join(root, ".ge-remediation-incomplete"),
      "remediation publication is incomplete\n",
    );

    const report = auditArtifactPaths([root]);

    expect(report).toMatchObject({ cleanFiles: 1, unknownFiles: 1 });
    expect(report.files).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          kind: "incomplete-remediation",
          status: "unknown",
          inspectionComplete: false,
        }),
      ]),
    );
  });
});
