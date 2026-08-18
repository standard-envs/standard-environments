import { spawnSync } from "node:child_process";
import {
  chmodSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { gzipSync } from "node:zlib";

import { describe, expect, it } from "vitest";

import {
  containsExactSecret,
  redactArtifact,
  redactSecrets,
} from "../src/lib/credential-patterns.mjs";
import { auditArtifactPaths } from "./audit-artifacts.mjs";
import { extract } from "./extract-trials.mjs";

const JWT =
  "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" +
  ".eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ" +
  ".SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c";
const REFRESH = "rt_live_9f8e7d6c5b4a32100987654321abcdef";
const ACCOUNT = "acct_884412_not_a_real_one";
const AUDIT_SCRIPT = join(process.cwd(), "scripts", "audit-artifacts.mjs");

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

function writeTrial(jobDir) {
  const trialDir = join(jobDir, "widget__ABC123");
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
          },
        },
      ],
      final_metrics: { total_cost_usd: 1.01 },
    }),
  );
  writeFileSync(
    join(trialDir, "result.json"),
    JSON.stringify({
      trial_name: "widget__ABC123",
      task_name: "acme/widget",
      task_checksum: "abc123",
      started_at: "2026-08-18T12:00:00Z",
      finished_at: "2026-08-18T12:01:00Z",
      exception_info: null,
    }),
  );
  writeFileSync(join(trialDir, "verifier", "reward.json"), JSON.stringify({ reward: 1.0 }));
  return authJson;
}

describe("trial extraction credential boundary", () => {
  it("scrubs escaped and structured auth material before stored bytes are written", () => {
    const root = mkdtempSync(join(tmpdir(), "ge-extract-"));
    const jobDir = join(root, "job");
    const outDir = join(root, "out");
    const authJson = writeTrial(jobDir);

    extract([jobDir], { outputRoot: outDir });

    const bytes = readFileSync(join(outDir, "trials", "widget__abc123.json"), "utf8");
    expect(bytes).not.toContain(JWT);
    expect(bytes).not.toContain(REFRESH);
    expect(bytes).not.toContain(ACCOUNT);
    expect(bytes).not.toContain(authJson);
    expect(bytes).not.toContain("renewable-prefix");
    expect(bytes).not.toContain("opaque-array-refresh");
    expect(bytes).not.toContain("opaque-nested-refresh");
    expect(bytes).toContain("redacted:jwt");
    expect(bytes).toContain("redacted:keyed-secret");

    const stored = JSON.parse(bytes);
    const step = stored.trajectory.steps[0];
    expect(step.tool_calls[0].arguments.retry_count).toBe(101);
    expect(step.extra.score).toBe(1.01);
    expect(step.extra.nested.token_containers.refresh_token).toEqual([
      "«redacted:keyed-secret»",
      { value: "«redacted:keyed-secret»", retry_count: 101 },
    ]);
    expect(stored.reward.reward).toBe(1.0);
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

  it("never rewrites object keys or numeric values", () => {
    expect(
      redactArtifact({ account_id: 101, refresh_token: 1, nested: { score: 1.01 } }),
    ).toEqual({ account_id: 101, refresh_token: 1, nested: { score: 1.01 } });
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

  it("inventories exact and shape matches and remediates only into a new tree", () => {
    const root = mkdtempSync(join(tmpdir(), "ge-audit-"));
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

  it("detects depth-seven exact secrets inside bounded tar-gzip archives", () => {
    const root = mkdtempSync(join(tmpdir(), "ge-audit-archive-secret-"));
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
    const root = mkdtempSync(join(tmpdir(), "ge-audit-archive-clean-"));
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
    const root = mkdtempSync(join(tmpdir(), "ge-audit-archive-unknown-"));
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
    const root = mkdtempSync(join(tmpdir(), "ge-audit-archive-partial-"));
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

  it("refuses to overwrite a prior remediation copy", () => {
    const root = mkdtempSync(join(tmpdir(), "ge-audit-existing-"));
    const source = join(root, "trial.json");
    const destination = join(root, "already-there");
    writeFileSync(source, JSON.stringify({ score: 1 }));
    mkdirSync(destination);
    expect(() => auditArtifactPaths([source], { copyTo: destination })).toThrow(
      /refusing to overwrite/,
    );
  });

  it("refuses a partial remediation tree when the job has binary artifacts", () => {
    const root = mkdtempSync(join(tmpdir(), "ge-audit-binary-"));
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
    const root = mkdtempSync(join(tmpdir(), "ge-audit-link-"));
    const source = join(root, "job");
    mkdirSync(source);
    symlinkSync("/outside-the-audit-root", join(source, "external"));

    const report = auditArtifactPaths([source]);

    expect(report.binaryFiles).toBe(1);
    expect(report.files[0]).toMatchObject({ kind: "symlink", binary: true });
  });

  it("never prints or copies a credential-bearing source filename", () => {
    const root = mkdtempSync(join(tmpdir(), "ge-audit-secret-path-"));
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
    const root = mkdtempSync(join(tmpdir(), "ge-audit-containment-"));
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

  it("removes its staging tree when a remediation write fails mid-copy", () => {
    const root = mkdtempSync(join(tmpdir(), "ge-audit-atomic-copy-"));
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

    // The first root maps to <stage>/collision as a file. The second needs
    // <stage>/collision as a directory, forcing a failure after the first
    // write and exercising rollback rather than a preflight refusal.
    expect(() => auditArtifactPaths([firstRoot, secondRoot], { copyTo: destination })).toThrow();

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
});
