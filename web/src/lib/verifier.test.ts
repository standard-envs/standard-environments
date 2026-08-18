import { describe, expect, it } from "vitest";

import type { RealTrialRecord, RewardDetails } from "@/contracts/atif";

import { deriveGateFromTrials, deriveVerdict, type GateRungRun } from "./verifier";
import claudeCodeSample from "@/data/real/sample-claude-code.json";
import codexSample from "@/data/real/sample-codex.json";
import gates from "@/data/real/gates.json";

const CODEX = codexSample as unknown as RealTrialRecord;
const CLAUDE = claudeCodeSample as unknown as RealTrialRecord;

/** The real gate evidence, vendored by `scripts/extract-gates.mjs`. */
function runsFor(taskName: string): readonly GateRungRun[] {
  const task = gates.tasks.find((t) => t.taskName === taskName);
  if (!task) throw new Error(`no vendored gate evidence for ${taskName}`);
  return task.runs as readonly GateRungRun[];
}

describe("deriveVerdict — real reward artifacts", () => {
  it("reads the passing codex run", () => {
    const verdict = deriveVerdict(CODEX.reward, CODEX.rewardDetails);
    expect(verdict.reward).toBe(1);
    expect(verdict.hasDetails).toBe(true);
    expect(verdict.dimensions.map((d) => d.name)).toEqual(["mean_score"]);
    expect(verdict.passedCount).toBe(verdict.criteriaCount);
  });

  it("reads the partially-scoring claude-code run on the same task", () => {
    const verdict = deriveVerdict(CLAUDE.reward, CLAUDE.rewardDetails);
    // The real contrast worth rendering: the dimension scored fractionally
    // while the aggregate reward is 0. Collapsing them would erase it.
    expect(verdict.dimensions[0].score).toBeGreaterThan(0);
    expect(verdict.dimensions[0].score).toBeLessThan(1);
    expect(verdict.reward).toBe(0);
    expect(verdict.passedCount).toBeGreaterThan(0);
    expect(verdict.passedCount).toBeLessThan(verdict.criteriaCount);
  });

  it("recomputes each dimension from its own criteria and finds agreement", () => {
    for (const record of [CODEX, CLAUDE]) {
      const verdict = deriveVerdict(record.reward, record.rewardDetails);
      for (const dimension of verdict.dimensions) {
        expect(dimension.recomputedScore).not.toBeNull();
        expect(dimension.recomputedScore as number).toBeCloseTo(dimension.score, 3);
        expect(dimension.agrees).toBe(true);
      }
      expect(verdict.hasDisagreement).toBe(false);
    }
  });

  it("keeps the judge's literal answer beside the numeric score", () => {
    const verdict = deriveVerdict(CLAUDE.reward, CLAUDE.rewardDetails);
    const criteria = verdict.dimensions.flatMap((d) => d.criteria);
    expect(criteria.every((c) => c.raw !== null)).toBe(true);
    for (const criterion of criteria) {
      expect(criterion.passed).toBe(criterion.raw === "yes");
    }
  });

  it("carries judge reasoning through, which is the actionable half", () => {
    const verdict = deriveVerdict(CLAUDE.reward, CLAUDE.rewardDetails);
    const failing = verdict.dimensions.flatMap((d) => d.criteria).filter((c) => !c.passed);
    expect(failing.length).toBeGreaterThan(0);
    expect(failing.every((c) => (c.reasoning?.length ?? 0) > 0)).toBe(true);
  });

  it("records the judge's provenance", () => {
    const verdict = deriveVerdict(CODEX.reward, CODEX.rewardDetails);
    expect(verdict.dimensions[0].kind).toBe("agent");
    expect(verdict.dimensions[0].judgeAgent).toBe("codex");
  });
});

describe("deriveVerdict — degenerate inputs", () => {
  it("survives a void trial with no artifacts at all", () => {
    const verdict = deriveVerdict(null, null);
    expect(verdict.reward).toBeNull();
    expect(verdict.hasDetails).toBe(false);
    expect(verdict.criteriaCount).toBe(0);
    expect(verdict.hasDisagreement).toBe(false);
  });

  it("reports a score with no details rather than inventing criteria", () => {
    const verdict = deriveVerdict({ reward: 0.5, mean_score: 0.5 }, null);
    expect(verdict.reward).toBe(0.5);
    expect(verdict.hasDetails).toBe(false);
    expect(verdict.dimensions).toEqual([]);
  });

  it("never counts the `reward` aggregate as a dimension", () => {
    const verdict = deriveVerdict(
      { reward: 0.5, mean_score: 0.5 },
      { mean_score: { score: 0.5, criteria: [] } },
    );
    expect(verdict.dimensions.map((d) => d.name)).toEqual(["mean_score"]);
  });

  it("flags a reported score that disagrees with its own criteria", () => {
    const details: RewardDetails = {
      mean_score: {
        score: 1,
        criteria: [
          { id: "a", name: "a", value: 1, weight: 1 },
          { id: "b", name: "b", value: 0, weight: 1 },
        ],
      },
    };
    const verdict = deriveVerdict({ reward: 1 }, details);
    expect(verdict.dimensions[0].recomputedScore).toBeCloseTo(0.5, 6);
    expect(verdict.dimensions[0].agrees).toBe(false);
    expect(verdict.hasDisagreement).toBe(true);
  });

  it("weights criteria rather than averaging them flat", () => {
    const details: RewardDetails = {
      d: {
        score: 0.75,
        criteria: [
          { id: "heavy", name: "heavy", value: 1, weight: 3 },
          { id: "light", name: "light", value: 0, weight: 1 },
        ],
      },
    };
    const verdict = deriveVerdict(null, details);
    expect(verdict.dimensions[0].recomputedScore).toBeCloseTo(0.75, 6);
    expect(verdict.dimensions[0].agrees).toBe(true);
  });

  it("falls back to the slug when a criterion has no description", () => {
    const details: RewardDetails = {
      d: { score: 1, criteria: [{ id: "x", name: "states_the_thing", value: 1, weight: 1 }] },
    };
    expect(deriveVerdict(null, details).dimensions[0].criteria[0].label).toBe("states_the_thing");
  });

  it("does not divide by zero on a dimension with no criteria", () => {
    const verdict = deriveVerdict(null, { d: { score: 0, criteria: [] } });
    expect(verdict.dimensions[0].recomputedScore).toBeNull();
    expect(verdict.dimensions[0].agrees).toBe(true);
  });
});

describe("deriveGateFromTrials — real evidence", () => {
  it("reads ge/gate-probe as passing: nop 0.0, oracle 1.0", () => {
    const gate = deriveGateFromTrials("ge/gate-probe", runsFor("ge/gate-probe"));
    expect(gate.outcome).toBe("passing");
    expect(gate.rungs.map((r) => r.status)).toEqual(["pass", "pass"]);
    expect(gate.rungs[0].observed).toBe(0);
    expect(gate.rungs[1].observed).toBe(1);
    expect(gate.rungs[0].runs).toBeGreaterThan(1);
  });

  it("reads ge/nop-positive as the blocker it is", () => {
    const gate = deriveGateFromTrials("ge/nop-positive", runsFor("ge/nop-positive"));
    expect(gate.outcome).toBe("nop_positive");
    expect(gate.rungs[0].status).toBe("fail");
    expect(gate.reading).toMatch(/measures nothing/);
  });

  it("excludes a voided oracle run from the mean instead of scoring it 0", () => {
    // world425-jrf-01 really has three oracle runs at 1.0 and one that raised
    // RewardFileNotFoundError. Counting the void as a zero would drop the
    // oracle to 0.75 and wrongly read the task as ungradeable.
    const gate = deriveGateFromTrials("apex-agents/world425-jrf-01", runsFor("apex-agents/world425-jrf-01"));
    const oracle = gate.rungs.find((r) => r.id === "oracle");
    expect(oracle?.voids).toBe(1);
    expect(oracle?.observed).toBe(1);
    expect(oracle?.status).toBe("pass");
    expect(gate.outcome).toBe("passing");
    expect(gate.gateErrors).toContain("reward_file_missing");
  });

  it("refuses to call world425-jcf-01 passing, because its nop rung never ran", () => {
    // This assertion previously read `passing`, which encoded the defect: the
    // task has an oracle at 1.0 and NO nop run, and the gate was reporting
    // "nop scores 0.0 and the oracle scores 1.0" on evidence that does not
    // exist. Two tasks in the shipped corpus are this shape.
    const gate = deriveGateFromTrials("apex-agents/world425-jcf-01", runsFor("apex-agents/world425-jcf-01"));
    expect(gate.rungs.find((r) => r.id === "nop")?.status).toBe("not_run");
    expect(gate.rungs.find((r) => r.id === "oracle")?.status).toBe("pass");
    expect(gate.outcome).toBe("checks_failed");
    expect(gate.reading).not.toMatch(/nop scores 0\.0/);
    expect(gate.reading).toMatch(/unmeasured rung is not a passing one/);
  });

  it("never claims a measurement no rung produced, across the whole corpus", () => {
    // The invariant behind the fix, asserted over every real task rather than
    // the one that happened to expose it.
    for (const task of gates.tasks) {
      const gate = deriveGateFromTrials(task.taskName, task.runs as readonly GateRungRun[]);
      if (gate.outcome === "passing") {
        expect(gate.rungs.every((r) => r.status === "pass")).toBe(true);
      }
      if (gate.reading.includes("nop scores 0.0")) {
        expect(gate.rungs.find((r) => r.id === "nop")?.status).toBe("pass");
      }
    }
  });

  it("surfaces a recovered void: one failed oracle run, then a clean one", () => {
    const gate = deriveGateFromTrials("apex-agents/world246-es-02", runsFor("apex-agents/world246-es-02"));
    const oracle = gate.rungs.find((r) => r.id === "oracle");
    expect(oracle?.runs).toBe(2);
    expect(oracle?.voids).toBe(1);
    expect(oracle?.observed).toBe(1);
    expect(oracle?.note).toMatch(/1 void excluded/);
  });

  it("carries the corpus-wide not-run fact honestly", () => {
    expect(gates.gateRowsNotRun).toBeGreaterThan(0);
    expect(gates.gateRowsNotRun).toBeLessThanOrEqual(gates.gateRowsTotal);
  });
});

describe("deriveGateFromTrials — outcome classification", () => {
  const run = (over: Partial<GateRungRun> & Pick<GateRungRun, "rung">): GateRungRun => ({
    reward: null,
    exceptionType: null,
    startedAt: "2026-08-17T12:00:00Z",
    finishedAt: null,
    ...over,
  });

  it("is not_run with no evidence at all", () => {
    const gate = deriveGateFromTrials("t", []);
    expect(gate.outcome).toBe("not_run");
    expect(gate.rungs.every((r) => r.status === "not_run")).toBe(true);
  });

  it("is void when every run raised", () => {
    const gate = deriveGateFromTrials("t", [
      run({ rung: "nop", exceptionType: "RewardFileNotFoundError" }),
      run({ rung: "oracle", exceptionType: "RewardFileNotFoundError" }),
    ]);
    expect(gate.outcome).toBe("void");
    expect(gate.gateErrors).toEqual(["reward_file_missing"]);
  });

  it("is oracle_below_one when the reference solution underperforms", () => {
    const gate = deriveGateFromTrials("t", [
      run({ rung: "nop", reward: 0 }),
      run({ rung: "oracle", reward: 0.6 }),
    ]);
    expect(gate.outcome).toBe("oracle_below_one");
  });

  it("prefers nop_positive over oracle_below_one when both fail", () => {
    // A task that passes without work is unsalvageable; an oracle below 1.0
    // is fixable. Reporting the deeper blocker first is the useful order.
    const gate = deriveGateFromTrials("t", [
      run({ rung: "nop", reward: 1 }),
      run({ rung: "oracle", reward: 0.5 }),
    ]);
    expect(gate.outcome).toBe("nop_positive");
  });

  it("refuses to call a task passing with no oracle evidence", () => {
    const gate = deriveGateFromTrials("t", [run({ rung: "nop", reward: 0 })]);
    expect(gate.outcome).toBe("checks_failed");
    expect(gate.reading).toMatch(/mandatory/);
  });

  it("refuses to call a task passing when the nop rung voided", () => {
    const gate = deriveGateFromTrials("t", [
      run({ rung: "nop", exceptionType: "RewardFileNotFoundError" }),
      run({ rung: "oracle", reward: 1 }),
    ]);
    expect(gate.rungs.find((r) => r.id === "nop")?.status).toBe("void");
    expect(gate.outcome).toBe("checks_failed");
  });

  it("passes only when BOTH rungs produced their expected result", () => {
    const gate = deriveGateFromTrials("t", [
      run({ rung: "nop", reward: 0 }),
      run({ rung: "oracle", reward: 1 }),
    ]);
    expect(gate.outcome).toBe("passing");
    expect(gate.rungs.every((r) => r.status === "pass")).toBe(true);
  });

  it("maps unknown Harbor exceptions to the honest catch-all", () => {
    const gate = deriveGateFromTrials("t", [
      run({ rung: "oracle", exceptionType: "SomethingNobodyPredicted" }),
    ]);
    expect(gate.gateErrors).toEqual(["harness_error"]);
  });

  it("averages a rung over its runs", () => {
    const gate = deriveGateFromTrials("t", [
      run({ rung: "nop", reward: 0 }),
      run({ rung: "nop", reward: 0.5 }),
      run({ rung: "oracle", reward: 1 }),
    ]);
    expect(gate.rungs[0].observed).toBeCloseTo(0.25, 6);
    expect(gate.rungs[0].status).toBe("fail");
  });
});
