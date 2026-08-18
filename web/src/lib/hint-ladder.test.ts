import { describe, expect, it } from "vitest";

import {
  CEILING_SCORE,
  deriveHintCurve,
  HINT_RUNGS,
  MIN_RUNS_PER_RUNG,
  RUNG_ORDER,
  type HintRun,
  type RungInput,
} from "./hint-ladder";

/** n runs at one score, enough to clear the statistical floor by default. */
function runs(score: number | null, n = MIN_RUNS_PER_RUNG): readonly HintRun[] {
  return Array.from({ length: n }, (_, i) => ({ agent: `agent-${i}`, model: null, score }));
}

/** A powered ladder: every hint rung has enough runs. */
function ladder(scores: Partial<Record<"oracle" | "L0" | "L1" | "L2" | "L3", number>>): RungInput {
  return Object.fromEntries(
    Object.entries(scores).map(([rung, score]) => [rung, runs(score)]),
  ) as RungInput;
}

describe("rung derivation", () => {
  it("keeps the oracle below L0, because it answers a different question", () => {
    expect(RUNG_ORDER[0]).toBe("oracle");
    expect(RUNG_ORDER.slice(1)).toEqual(HINT_RUNGS);
  });

  it("returns every rung even when nothing ran", () => {
    const curve = deriveHintCurve({});
    expect(curve.rungs.map((r) => r.id)).toEqual(RUNG_ORDER);
    expect(curve.rungs.every((r) => !r.ran && r.mean === null)).toBe(true);
  });

  it("excludes void runs from the mean rather than scoring them zero", () => {
    const curve = deriveHintCurve({ L0: [...runs(1, 2), { agent: "v", model: null, score: null }] });
    const l0 = curve.rungs.find((r) => r.id === "L0");
    expect(l0?.n).toBe(2);
    expect(l0?.voids).toBe(1);
    expect(l0?.mean).toBe(1);
  });

  it("computes spread across runs", () => {
    const curve = deriveHintCurve({
      L2: [
        { agent: "a", model: null, score: 0 },
        { agent: "b", model: null, score: 1 },
      ],
    });
    const l2 = curve.rungs.find((r) => r.id === "L2");
    expect(l2?.min).toBe(0);
    expect(l2?.max).toBe(1);
    expect(l2?.variance).toBeCloseTo(0.25, 10);
    expect(curve.l2Variance).toBeCloseTo(0.25, 10);
  });

  it("has no variance to report from a single run", () => {
    expect(deriveHintCurve({ L2: runs(0.5, 1) }).l2Variance).toBeNull();
  });

  it("marks a rung below the n floor as insufficient", () => {
    const curve = deriveHintCurve({ L0: runs(0.2, MIN_RUNS_PER_RUNG - 1) });
    expect(curve.rungs.find((r) => r.id === "L0")?.sufficient).toBe(false);
    expect(curve.underpowered).toContain("L0");
  });
});

describe("shape classification — blockers outrank everything", () => {
  it("reports an oracle below 1.0 first, whatever the hint curve does", () => {
    const curve = deriveHintCurve(ladder({ oracle: 0.6, L0: 0, L1: 0.3, L2: 0.6, L3: 1 }));
    expect(curve.shape).toBe("oracle_below_one");
    expect(curve.action).toBe("blocker");
    expect(curve.reading).toMatch(/nothing else on the ladder is interpretable/i);
  });

  it("reports a passing baseline even when the oracle is fine", () => {
    const curve = deriveHintCurve(ladder({ oracle: 1, L0: 1, L1: 1, L2: 1, L3: 1 }));
    expect(curve.shape).toBe("baseline_passes");
    expect(curve.action).toBe("blocker");
  });

  it("prefers the oracle blocker over the baseline blocker", () => {
    // Both are wrong, but an oracle below 1.0 invalidates the reading of the
    // baseline itself, so it has to be reported first.
    expect(deriveHintCurve(ladder({ oracle: 0.5, L0: 1 })).shape).toBe("oracle_below_one");
  });
});

describe("shape classification — the statistical floor", () => {
  it("refuses to name a shape when a rung is underpowered", () => {
    const input = ladder({ oracle: 1, L0: 0, L1: 0.3, L2: 0.6, L3: 1 });
    const thin = { ...input, L2: runs(0.6, 1) };
    const curve = deriveHintCurve(thin);
    expect(curve.shape).toBe("insufficient_data");
    expect(curve.underpowered).toEqual(["L2"]);
    expect(curve.reading).toMatch(/cannot be told from noise/);
  });

  it("refuses to name a shape when a rung never ran", () => {
    const curve = deriveHintCurve(ladder({ oracle: 1, L0: 0, L1: 0.3, L2: 0.6 }));
    expect(curve.shape).toBe("insufficient_data");
    expect(curve.missing).toEqual(["L3"]);
  });

  it("says plainly when no sweep has been run at all", () => {
    const curve = deriveHintCurve({ oracle: runs(1) });
    expect(curve.shape).toBe("insufficient_data");
    expect(curve.action).toBe("pending");
    expect(curve.reading).toMatch(/no hint sweep/i);
  });

  it("still reports a blocker on an underpowered ladder", () => {
    // The floor governs shape claims, not blockers: one oracle run settles
    // the oracle, because that rung is model-independent by construction.
    const curve = deriveHintCurve({ oracle: runs(0.4, 1), L0: runs(0, 1) });
    expect(curve.shape).toBe("oracle_below_one");
  });
});

describe("shape classification — the readable curves", () => {
  it("flat at the ceiling: passes as soon as any hint lands", () => {
    const curve = deriveHintCurve(ladder({ oracle: 1, L0: 0.1, L1: 1, L2: 1, L3: 1 }));
    expect(curve.shape).toBe("flat_ceiling");
    expect(curve.action).toBe("revise");
    expect(curve.rungAtFirstPass).toBe("oracle");
  });

  it("flat at the floor with a passing oracle: review, never auto-reject", () => {
    const curve = deriveHintCurve(ladder({ oracle: 1, L0: 0, L1: 0, L2: 0, L3: 0 }));
    expect(curve.shape).toBe("flat_floor");
    expect(curve.action).toBe("review");
    expect(curve.reading).toMatch(/never auto-reject/);
  });

  it("flat at the floor with no oracle: run the oracle first", () => {
    const curve = deriveHintCurve(ladder({ L0: 0, L1: 0, L2: 0, L3: 0 }));
    expect(curve.shape).toBe("flat_floor");
    expect(curve.reading).toMatch(/run the oracle/i);
  });

  it("non-monotonic is an instrument fault, not an interesting task", () => {
    const curve = deriveHintCurve(ladder({ oracle: 1, L0: 0.1, L1: 0.7, L2: 0.3, L3: 0.9 }));
    expect(curve.shape).toBe("non_monotonic");
    expect(curve.action).toBe("fix-instrument");
  });

  it("tolerates a dip smaller than measurement noise", () => {
    const curve = deriveHintCurve(ladder({ oracle: 1, L0: 0.1, L1: 0.4, L2: 0.38, L3: 0.9 }));
    expect(curve.shape).not.toBe("non_monotonic");
  });

  it("step function names the rung that unlocked it", () => {
    const curve = deriveHintCurve(ladder({ oracle: 1, L0: 0.1, L1: 0.12, L2: 0.85, L3: 0.88 }));
    expect(curve.shape).toBe("step");
    expect(curve.reading).toMatch(/unlocked at L2/);
  });

  it("clean monotonic rise is the promotable shape", () => {
    const curve = deriveHintCurve(ladder({ oracle: 1, L0: 0.1, L1: 0.35, L2: 0.6, L3: 0.85 }));
    expect(curve.shape).toBe("monotonic");
    expect(curve.action).toBe("promote");
  });
});

describe("the two scalars SPEC §8.4e asks to be recorded", () => {
  it("rung-at-first-pass is the first rung in ladder order to reach the ceiling", () => {
    const curve = deriveHintCurve(ladder({ oracle: 1, L0: 0.1, L1: 0.3, L2: 1, L3: 1 }));
    // The oracle passes, so it is first — it sits below L0 on the ladder.
    expect(curve.rungAtFirstPass).toBe("oracle");

    const noOracle = deriveHintCurve(ladder({ L0: 0.1, L1: 0.3, L2: 1, L3: 1 }));
    expect(noOracle.rungAtFirstPass).toBe("L2");
  });

  it("is null when nothing ever reaches the ceiling", () => {
    expect(deriveHintCurve(ladder({ oracle: 0.5, L0: 0, L1: 0.1, L2: 0.2, L3: 0.3 })).rungAtFirstPass).toBeNull();
  });

  it("treats a near-ceiling score as a pass, since judges rarely emit exactly 1.0", () => {
    const curve = deriveHintCurve(ladder({ L0: 0, L1: CEILING_SCORE, L2: 1, L3: 1 }));
    expect(curve.rungAtFirstPass).toBe("L1");
  });

  it("reports L2 cross-agent variance as the discrimination proxy", () => {
    const flat = deriveHintCurve({
      L2: [
        { agent: "a", model: null, score: 0.5 },
        { agent: "b", model: null, score: 0.5 },
        { agent: "c", model: null, score: 0.5 },
      ],
    });
    // Every agent getting the same result at the standard rung carries no
    // ranking information, however clean the curve looks.
    expect(flat.l2Variance).toBe(0);
  });
});
