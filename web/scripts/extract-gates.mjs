#!/usr/bin/env node
/**
 * Vendor the server's authoritative validity-gate read model.
 *
 * Python owns the query, corpus filter, ORM outcome property, and
 * `ValidityGateRead.model_validate`. This script deliberately does no SQL and
 * no outcome calculation; it only checks the transport envelope and writes it.
 *
 * Usage: node scripts/extract-gates.mjs [--org ORGANIZATION]
 */

import { execFileSync } from "node:child_process";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { writeFileSync } from "node:fs";

const WEB_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const REPO_ROOT = resolve(WEB_ROOT, "..");
const OUT = join(WEB_ROOT, "src", "data", "real", "gates.json");
const ORG_NAME = /^[a-z0-9][a-z0-9._-]{0,127}$/i;
// Free text is internal; the safe schema categories are live author feedback.
// Neither contract belongs in the public, vendored browser snapshot.
const FORBIDDEN_SNAPSHOT_FIELDS = ["gateErrorDetail", "qualityCheckNotes", "schemaDiagnostics"];

function parseArguments(argv) {
  let org = "apex-agents";
  for (let index = 0; index < argv.length; index += 1) {
    if (argv[index] !== "--org") {
      throw new TypeError(`unexpected argument: ${argv[index]}`);
    }
    const value = argv[++index];
    if (typeof value !== "string" || !ORG_NAME.test(value)) {
      throw new TypeError("--org requires an organization name");
    }
    org = value;
  }
  return { org };
}

function main(argv = process.argv.slice(2)) {
  const { org } = parseArguments(argv);
  const document = execFileSync(
    "uv",
    ["run", "--locked", "python", "-m", "ge_api.gate_snapshot", "--org", org],
    { cwd: REPO_ROOT, encoding: "utf8", env: process.env },
  );
  const payload = JSON.parse(document);
  if (
    payload?.source !== "validity_gate_results via ValidityGateRead" ||
    !Array.isArray(payload.gates) ||
    payload.gates.length === 0 ||
    payload.gateRowsTotal !== payload.gates.length ||
    payload.gateRowsNotRun !== payload.gates.filter((gate) => gate.outcome === "not_run").length ||
    payload.gates.some(
      (gate) =>
        typeof gate.taskId !== "string" ||
        typeof gate.digest !== "string" ||
        typeof gate.outcome !== "string" ||
        Object.hasOwn(gate, "taskName") ||
        FORBIDDEN_SNAPSHOT_FIELDS.some((field) => Object.hasOwn(gate, field)),
    )
  ) {
    throw new Error("gate snapshot does not match the authoritative server contract");
  }
  writeFileSync(OUT, `${JSON.stringify(payload, null, 2)}\n`);
  console.log(`${payload.gateRowsTotal} authoritative gate rows (${org}) → ${OUT}`);
}

main();
