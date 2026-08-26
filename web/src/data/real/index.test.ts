import { describe, expect, it } from "vitest";
import { readFileSync } from "node:fs";
import { join } from "node:path";

import type { GateResult, RealTrialIndexEntry } from "@/contracts";

import gates from "./gates.json";
import verdicts from "./verdicts.json";
import { listTaskGroups, taskTrialsFor, taskVersionKey, TRIAL_INDEX } from "./index";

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

  it("never publishes raw internal gate diagnostics", () => {
    for (const gate of gates.gates) {
      expect(gate).not.toHaveProperty("gateErrorDetail");
      expect(gate).not.toHaveProperty("qualityCheckNotes");
    }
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

  it("ships durable task identity on every real trial and keeps agent pairs together", () => {
    expect(
      TRIAL_INDEX.every(
        (entry) =>
          "taskChecksum" in entry && entry.taskId !== null && entry.taskDigest !== null,
      ),
    ).toBe(true);
    const groups = listTaskGroups();
    expect(groups).toHaveLength(7);
    expect(groups.every((group) => group.trials.length === 2)).toBe(true);
    expect(
      groups.every(
        (group) =>
          group.validityGate !== null && group.validityGate.digest === group.taskDigest,
      ),
    ).toBe(true);
    expect(
      Object.values(verdicts).every(
        (verdict) =>
          "taskId" in verdict &&
          "taskDigest" in verdict &&
          "taskChecksum" in verdict &&
          verdict.taskId !== null &&
          verdict.taskDigest !== null,
      ),
    ).toBe(true);
  });

  it("scopes task groups to a benchmark's own membership", () => {
    // The Results tab of `/benchmarks/[id]` renders this. Membership is the
    // benchmark's own task-name list, never a prefix of its publication org:
    // gair publishes as `org: "gair"` while its tasks are tagged otherwise,
    // so a prefix join showed it an empty tab over real runs.
    const all = listTaskGroups();
    const names = new Set(all.map((group) => group.taskName));
    expect(listTaskGroups(names)).toHaveLength(all.length);

    const one = new Set([all[0].taskName]);
    expect(listTaskGroups(one)).toHaveLength(1);
  });

  it("returns nothing rather than everything for membership it cannot resolve", () => {
    // The page passes an empty set while the membership walk is unresolved.
    // Widening to the corpus there would attribute every trial to whichever
    // benchmark happened to be open.
    expect(listTaskGroups(new Set())).toHaveLength(0);
    expect(listTaskGroups(new Set(["gair/never-ingested"]))).toHaveLength(0);
    // `null` is the derived corpus row, which really is the whole corpus.
    expect(listTaskGroups(null).length).toBeGreaterThan(0);
  });

  it("uses durable identity to supply the complete cross-agent task resource", () => {
    const entry = TRIAL_INDEX[0];
    const trials = taskTrialsFor(
      entry.taskName ?? "",
      entry.taskId,
      entry.taskDigest,
    );
    expect(trials.trials).toHaveLength(2);
  });

  it("returns no cross-trial resource when durable identity is unavailable", () => {
    const trials = taskTrialsFor("acme/widget", null, null);
    expect(trials.trials).toEqual([]);
  });
});
