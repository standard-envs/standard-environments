import { describe, expect, it } from "vitest";
import { readFileSync } from "node:fs";
import { join } from "node:path";

import type { GateResult, RealTrialIndexEntry } from "@/contracts";

import gates from "./gates.json";
import { taskVersionKey } from "./index";

const ENTRY: RealTrialIndexEntry = {
  id: "trial-a",
  trialName: "trial-a",
  taskName: "acme/widget",
  taskChecksum: "legacy-a",
  taskId: null,
  taskDigest: "sha256:" + "a".repeat(64),
  jobName: "job-a",
  agent: "nop",
  agentVersion: null,
  model: null,
  schemaVersion: "ATIF-v1.7",
  stepCount: 0,
  toolCallCount: 0,
  startedAt: null,
  finishedAt: null,
  exceptionType: null,
  reward: null,
  dimensions: {},
  costUsd: null,
  bytes: 0,
  sha256: "abc",
};

describe("authoritative gate corpus", () => {
  it("counts not_run from the same authoritative rows it ships", () => {
    const rows = gates.gates as readonly GateResult[];
    expect(gates.gateRowsTotal).toBe(rows.length);
    expect(gates.gateRowsNotRun).toBe(rows.filter((gate) => gate.outcome === "not_run").length);
  });

  it("keys task versions by durable identity, never task name", () => {
    expect(taskVersionKey(ENTRY)).toBe(ENTRY.taskDigest);
    expect(taskVersionKey({ ...ENTRY, taskDigest: "sha256:" + "b".repeat(64) })).not.toBe(
      taskVersionKey(ENTRY),
    );
    expect(taskVersionKey({ ...ENTRY, taskId: "0ddecafb-c12f-4a5f-bc19-e8b75a43720c" })).toBe(
      "0ddecafb-c12f-4a5f-bc19-e8b75a43720c",
    );
  });

  it("transports the server snapshot instead of querying trial evidence", () => {
    const extractor = readFileSync(join(process.cwd(), "scripts", "extract-gates.mjs"), "utf8");
    expect(extractor).toContain("ge_api.gate_snapshot");
    expect(extractor).not.toMatch(/\bselect\b|\bfrom\s+trials\b/i);
  });
});
