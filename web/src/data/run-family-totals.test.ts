import { describe, expect, it } from "vitest";

import { familyTotals } from "./run-family-totals";
import type { ZeroRunRow } from "@/lib/zero-run-types";

const DIGEST = `sha256:${"a".repeat(64)}`;
const TASK = "00000001-ccea-4887-b7f7-d8e53cd0d2f3";
/** Trial ids the wire schema accepts. */
const TRIALS = ["11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222", "33333333-3333-4333-8333-333333333333"];

/** A stored run row whose public json parses, with the outcome parts a family's totals fold. */
function row(n: number, options: {
  graded?: boolean; version?: number; digest?: string; taskId?: string;
  outcomes?: Record<string, object>; publicOutcomes?: Record<string, object>;
  parts?: readonly { outcomes?: Record<string, object> | null }[];
} = {}): ZeroRunRow {
  return {
    jobId: `3990fc52-2a51-4a02-9a8a-0b4f4f3e2c0${n}`,
    submittedAt: 1_000 - n,
    statusRank: 4,
    hasReward: true,
    bestReward: 1,
    graded: options.graded ?? true,
    row: {
      job_id: `3990fc52-2a51-4a02-9a8a-0b4f4f3e2c0${n}`,
      task_id: options.taskId ?? TASK,
      task_name: "apex-1",
      task_version: options.version ?? 1,
      task_org: "apex-agents",
      status: "succeeded",
      best_reward: 1,
      cost_usd: 0.1,
      submitted_at: "2026-08-27T02:15:00Z",
      submitted_by: "dev-contributor",
      trial_ids: Object.keys(options.outcomes ?? {}).filter((id) => /^[0-9a-f]{8}-/.test(id)),
      trial_outcomes: options.publicOutcomes ?? {},
      evaluation_configurations: [{
        digest: options.digest ?? DIGEST, model_provider: "openai", model_name: "gpt-5.4",
        harness: "codex", harness_version: "1", reasoning_effort: "high", agent_options: {},
        judge: { backend: "openai", model: "gpt-5.4", effort: "high" },
      }],
    },
    outcomeParts: options.parts ?? [{ outcomes: options.outcomes ?? {} }],
  };
}

/** An owner's imported attempt as its stored row and owner part publish it; `run` changes the row's own fields. */
function importedRow(n: number, imported: object, options: { solved?: boolean | null; graded?: boolean; run?: object } = {}): ZeroRunRow {
  const trialId = `55555555-5555-4555-8555-${String(n).padStart(12, "0")}`;
  const { solved = true, graded = true } = options;
  const reward = graded ? (solved ? 1 : 0.4) : null;
  const stored = row(n, { outcomes: { [trialId]: { configuration: null, eligible: false, graded, solved, reward, grades: [] } } });
  return { ...stored, bestReward: reward, row: {
    ...(stored.row as object), evaluation_configurations: [], best_reward: reward, solved, models: ["unknown"],
    imported: { trial_id: trialId, version: 1, executed: DIGEST, earned: 4, available: 5, models: ["opus"], comparison: "sha256:lineup-a", ...imported },
    ...options.run,
  } };
}

/** One outcome body as the replica publishes it. */
function outcome(solved: boolean, grades: string[] = []) {
  return { configuration: DIGEST, eligible: true, graded: true, solved, reward: solved ? 1 : 0, grades };
}

describe("familyTotals", () => {
  it("lists graded runs only and folds every row's eligible outcomes into one configuration total", () => {
    const { runs, totals, gradeCounts } = familyTotals([
      row(1, { outcomes: { [TRIALS[0]]: outcome(true, ["grade-a", "grade-b"]), [TRIALS[1]]: outcome(false) } }),
      row(2, { graded: false, outcomes: { [TRIALS[2]]: outcome(true) } }),
    ]);
    expect(runs.map((run) => run.jobId)).toEqual(["3990fc52-2a51-4a02-9a8a-0b4f4f3e2c01"]);
    const total = totals.get(`${TASK} ${DIGEST}`);
    expect(total).toMatchObject({ trialCount: 3, gradedCount: 3, successCount: 2, bestReward: 1 });
    expect(total?.passAtK["1"]).toBeCloseTo(2 / 3, 12);
    expect(total?.passAtK["2"]).toBe(1);
    expect(gradeCounts).toEqual({ [TRIALS[0]]: 2 });
  });

  it("holds Harbor's ladder over a configuration's attempts and nothing for no graded attempt", () => {
    const total = familyTotals([row(1, { outcomes: { [TRIALS[0]]: outcome(true), [TRIALS[1]]: outcome(false), [TRIALS[2]]: outcome(true) } })])
      .totals.get(`${TASK} ${DIGEST}`);
    expect(Object.keys(total?.passAtK ?? {})).toEqual(["1", "2", "3"]);
    expect(total?.passAtK["1"]).toBeCloseTo(2 / 3, 12);
    expect(total?.passAtK["2"]).toBe(1);
    expect(familyTotals([row(1, { graded: true })]).totals.size).toBe(0);
  });

  it("holds every ladder step up to the attempts, powers and fives included", () => {
    /** A distinct trial id for the `n`th attempt. */
    const trial = (n: number) => `44444444-4444-4444-8444-${String(n).padStart(12, "0")}`;
    const outcomes = Object.fromEntries(Array.from({ length: 8 }, (_, index) => [trial(index), outcome(index < 5)]));
    const total = familyTotals([row(1, { outcomes })]).totals.get(`${TASK} ${DIGEST}`);
    expect(Object.keys(total?.passAtK ?? {})).toEqual(["1", "2", "4", "5", "8"]);
    expect(total?.passAtK["1"]).toBeCloseTo(5 / 8, 12);
  });

  it("keeps each task version's totals under its own key", () => {
    const other = "00000002-ccea-4887-b7f7-d8e53cd0d2f3";
    const { totals } = familyTotals([
      row(1, { taskId: TASK, outcomes: { [TRIALS[0]]: outcome(true) } }),
      row(2, { taskId: other, outcomes: { [TRIALS[1]]: outcome(false) } }),
    ]);
    expect(totals.get(`${TASK} ${DIGEST}`)).toMatchObject({ trialCount: 1, successCount: 1 });
    expect(totals.get(`${other} ${DIGEST}`)).toMatchObject({ trialCount: 1, successCount: 0 });
  });

  it("keeps a configuration's best trial id the lower one on a tie", () => {
    const first = row(1, { outcomes: { [TRIALS[1]]: outcome(true) } });
    const second = row(2, { outcomes: { [TRIALS[0]]: outcome(true) } });
    expect(familyTotals([first, second]).totals.get(`${TASK} ${DIGEST}`)?.bestTrialId).toBe(TRIALS[0]);
  });

  it("folds the outcomes every reader sees from the run row itself", () => {
    const { totals, gradeCounts } = familyTotals([row(1, {
      outcomes: {}, publicOutcomes: { [TRIALS[0]]: outcome(true), [TRIALS[1]]: outcome(false) },
    })]);
    expect(totals.get(`${TASK} ${DIGEST}`)).toMatchObject({ trialCount: 2, gradedCount: 2, successCount: 1 });
    expect(gradeCounts).toEqual({});
  });

  it("counts a trial seen through two keys once and unions its grades", () => {
    const { totals, gradeCounts } = familyTotals([row(1, {
      publicOutcomes: { [TRIALS[0]]: outcome(true) },
      parts: [
        { outcomes: { [TRIALS[0]]: outcome(true, ["grade-a"]) } },
        { outcomes: { [TRIALS[0]]: { grades: ["grade-b"] } } },
      ],
    })]);
    expect(totals.get(`${TASK} ${DIGEST}`)).toMatchObject({ trialCount: 1, gradedCount: 1, successCount: 1 });
    expect(gradeCounts).toEqual({ [TRIALS[0]]: 2 });
  });

  it("counts a trial whose pass value is null but not as a success", () => {
    const { totals } = familyTotals([row(1, { outcomes: {
      [TRIALS[0]]: { ...outcome(true), solved: null }, [TRIALS[1]]: outcome(true),
    } })]);
    expect(totals.get(`${TASK} ${DIGEST}`)).toMatchObject({ trialCount: 2, gradedCount: 2, successCount: 1 });
  });

  it("lays a keyed trial's authorized reward over the public row's rewards", () => {
    const { runs } = familyTotals([row(1, { outcomes: {
      [TRIALS[0]]: { ...outcome(true), reward: 0.75 },
    } })]);
    expect(runs[0]?.trialRewards?.[TRIALS[0]]).toBe(0.75);
  });

  it("leaves an ungraded row the list never parses out of the rendered runs", () => {
    const broken = { ...row(2, { graded: false }), row: { job_id: "not-a-run" } };
    const { runs, totals } = familyTotals([row(1, { outcomes: { [TRIALS[0]]: outcome(true) } }), broken]);
    expect(runs.map((run) => run.jobId)).toEqual(["3990fc52-2a51-4a02-9a8a-0b4f4f3e2c01"]);
    expect(totals.get(`${TASK} ${DIGEST}`)?.trialCount).toBe(1);
  });

  it("counts an eligible but ungraded outcome without a pass rate", () => {
    const { totals } = familyTotals([row(1, { outcomes: {
      [TRIALS[0]]: { configuration: DIGEST, eligible: true, graded: false, solved: null, reward: null, grades: [] },
    } })]);
    const total = totals.get(`${TASK} ${DIGEST}`);
    expect(total).toMatchObject({ trialCount: 1, gradedCount: 0, successCount: 0 });
    expect(total?.passAtK).toEqual({});
  });

  it("refuses an outcome body this bundle cannot parse instead of counting it partially", () => {
    expect(() => familyTotals([row(1, { outcomes: { [TRIALS[0]]: { ...outcome(true), reward: "high" } } })]))
      .toThrow("unparseable family outcome");
  });

  it("refuses an empty or renamed outcome body rather than folding it as zero", () => {
    expect(() => familyTotals([row(1, { outcomes: { [TRIALS[0]]: {} } })]))
      .toThrow("unparseable family outcome");
    expect(() => familyTotals([row(1, { outcomes: { [TRIALS[0]]: { score: 1 } } })]))
      .toThrow("unparseable family outcome");
  });

  it("still accepts a grades-only part, which names grades and no outcome", () => {
    const { totals, gradeCounts } = familyTotals([row(1, {
      publicOutcomes: { [TRIALS[0]]: outcome(true) },
      parts: [{ outcomes: { [TRIALS[0]]: { grades: ["grade-a", "grade-b"] } } }],
    })]);
    expect(totals.get(`${TASK} ${DIGEST}`)?.trialCount).toBe(1);
    expect(gradeCounts).toEqual({ [TRIALS[0]]: 2 });
  });

  it("prints no ladder without a scored attempt, as the server folds it", () => {
    const { totals } = familyTotals([row(1, { outcomes: {
      [TRIALS[0]]: { configuration: DIGEST, eligible: true, graded: false, solved: true, reward: null, grades: [] },
    } })]);
    const total = totals.get(`${TASK} ${DIGEST}`);
    expect(total).toMatchObject({ gradedCount: 0, successCount: 1 });
    expect(total?.passAtK).toEqual({});
  });

  it("counts a solved attempt beyond the scored ones in the ladder", () => {
    const { totals } = familyTotals([row(1, { outcomes: {
      [TRIALS[0]]: outcome(true),
      [TRIALS[1]]: { configuration: DIGEST, eligible: true, graded: false, solved: true, reward: null, grades: [] },
    } })]);
    expect(totals.get(`${TASK} ${DIGEST}`)?.passAtK).toEqual({ "1": 1, "2": 1 });
  });

  it("skips an ineligible outcome in the totals but keeps its grade count", () => {
    const { totals, gradeCounts } = familyTotals([row(1, { outcomes: {
      [TRIALS[0]]: { configuration: DIGEST, eligible: false, graded: true, solved: true, reward: 1, grades: ["a", "b"] },
    } })]);
    expect(totals.size).toBe(0);
    expect(gradeCounts).toEqual({ [TRIALS[0]]: 2 });
  });

  it("keeps an individual import visible without adding its success to a matching lineup", () => {
    const trial = "55555555-5555-4555-8555-000000000001";
    const individual = { ...importedRow(1, {}), outcomeParts: [{ outcomes: {
      [trial]: { ...outcome(true), eligible: false, individual: true, configuration: null },
    } }] };
    const { runs, totals } = familyTotals([individual, importedRow(2, {}, { solved: false })]);
    expect(runs[0].individualTrials).toEqual([trial]);
    expect(runs[0].trialRewards?.[trial]).toBe(1);
    expect(totals.get(`${TASK} sha256:lineup-a`)).toMatchObject({
      trialCount: 1, successCount: 0, bestReward: 0.4, passAtK: { "1": 0 },
    });
  });

  it("totals each imported lineup apart, from the attempts the server counts", () => {
    const { runs, totals } = familyTotals([
      importedRow(1, {}),
      importedRow(2, {}, { solved: false }),
      importedRow(3, { comparison: "sha256:lineup-b" }),
      // A control has no comparison; each other row fails one thing the server's sample needs.
      importedRow(4, { comparison: null, label: "control" }, { solved: false }),
      importedRow(5, {}, { run: { trial_ids: [] } }),
      importedRow(6, {}, { run: { status: "failed" } }),
      importedRow(7, {}, { graded: false }),
      importedRow(8, {}, { solved: null }),
      // The table groups by the row, so a row without its reward yet adds nothing the table cannot place.
      importedRow(9, {}, { run: { best_reward: null } }),
    ]);
    expect(runs).toHaveLength(9);
    expect([...totals.keys()].sort()).toEqual([`${TASK} sha256:lineup-a`, `${TASK} sha256:lineup-b`]);
    expect(totals.get(`${TASK} sha256:lineup-a`)).toEqual({
      taskId: TASK, configurationDigest: "sha256:lineup-a", trialCount: 2, gradedCount: 2, successCount: 1,
      bestReward: 1, bestTrialId: "55555555-5555-4555-8555-000000000001", passAtK: { "1": 0.5, "2": 1 },
    });
    expect(totals.get(`${TASK} sha256:lineup-b`)).toMatchObject({ trialCount: 1, successCount: 1, passAtK: { "1": 1 } });
  });
});
