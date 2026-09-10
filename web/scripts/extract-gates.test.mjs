import { spawnSync } from "node:child_process";
import {
  chmodSync,
  copyFileSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { afterEach, describe, expect, it } from "vitest";

const SOURCE = "validity_gate_results via ValidityGateRead";
const TASK_ID = "1e561b6d-3eaa-4691-89da-8f0ebad04ef7";
const TASK_DIGEST = `sha256:${"a".repeat(64)}`;
const ROOTS = [];

afterEach(() => {
  for (const root of ROOTS.splice(0)) rmSync(root, { recursive: true, force: true });
});

function harness() {
  const root = mkdtempSync(join(tmpdir(), "ge-extract-gates-"));
  ROOTS.push(root);
  const webRoot = join(root, "web");
  const scriptDir = join(webRoot, "scripts");
  const dataDir = join(webRoot, "src", "data", "real");
  const binDir = join(root, "bin");
  mkdirSync(scriptDir, { recursive: true });
  mkdirSync(dataDir, { recursive: true });
  mkdirSync(binDir, { recursive: true });
  const script = join(scriptDir, "extract-gates.mjs");
  const output = join(dataDir, "gates.json");
  const argsFile = join(root, "uv-args.json");
  copyFileSync(join(process.cwd(), "scripts", "extract-gates.mjs"), script);
  writeFileSync(output, "known-good-snapshot\n");
  const uv = join(binDir, "uv");
  writeFileSync(
    uv,
    `#!/usr/bin/env node
const fs = require("node:fs");
fs.writeFileSync(process.env.FAKE_UV_ARGS, JSON.stringify(process.argv.slice(2)));
process.stdout.write(process.env.FAKE_GATE_SNAPSHOT);
`,
  );
  chmodSync(uv, 0o755);

  return {
    argsFile,
    output,
    run(args, payload) {
      return spawnSync(process.execPath, [script, ...args], {
        encoding: "utf8",
        env: {
          ...process.env,
          FAKE_GATE_SNAPSHOT: JSON.stringify(payload),
          FAKE_UV_ARGS: argsFile,
          PATH: `${binDir}:${process.env.PATH}`,
        },
      });
    },
  };
}

function snapshot(gates) {
  return {
    source: SOURCE,
    gateRowsTotal: gates.length,
    gateRowsNotRun: gates.filter((gate) => gate.outcome === "not_run").length,
    gates,
  };
}

describe("authoritative gate snapshot extraction", () => {
  it("refuses an empty or mis-scoped snapshot without changing checked output", () => {
    const fixture = harness();
    const before = readFileSync(fixture.output);

    const result = fixture.run(["--org", "wrong-scope"], snapshot([]));

    expect(result.status).not.toBe(0);
    expect(readFileSync(fixture.output)).toEqual(before);
  });

  it("publishes a valid nonempty snapshot for an explicit organization", () => {
    const fixture = harness();
    const payload = snapshot([
      { taskId: TASK_ID, digest: TASK_DIGEST, outcome: "not_run" },
    ]);

    const result = fixture.run(["--org", "apex-agents"], payload);

    expect(result.status, result.stderr).toBe(0);
    expect(JSON.parse(readFileSync(fixture.output, "utf8"))).toEqual(payload);
    expect(JSON.parse(readFileSync(fixture.argsFile, "utf8"))).toEqual([
      "run", "--locked", "python", "-m", "ge_api.gate_snapshot",
      "--org", "apex-agents",
    ]);
  });

  it.each(["gateErrorDetail", "qualityCheckNotes", "schemaDiagnostics"])(
    "rejects a live-only diagnostic field %s before replacing checked output",
    (field) => {
      const fixture = harness();
      const before = readFileSync(fixture.output);
      const payload = snapshot([
        {
          taskId: TASK_ID,
          digest: TASK_DIGEST,
          outcome: "void",
          [field]: "provider failed with sk-secret-internal",
        },
      ]);

      const result = fixture.run(["--org", "apex-agents"], payload);

      expect(result.status).not.toBe(0);
      expect(readFileSync(fixture.output)).toEqual(before);
    },
  );

  it("rejects stale positional arguments before invoking the exporter or writing", () => {
    const fixture = harness();
    const before = readFileSync(fixture.output);
    const payload = snapshot([
      { taskId: TASK_ID, digest: TASK_DIGEST, outcome: "not_run" },
    ]);

    const result = fixture.run(["postgresql://stale-database-url"], payload);

    expect(result.status).not.toBe(0);
    expect(readFileSync(fixture.output)).toEqual(before);
    expect(() => readFileSync(fixture.argsFile)).toThrow();
  });
});
