/**
 * Graded hinting — difficulty calibration (SPEC §8.4e, D19).
 *
 * The ladder is oracle + L0–L3, and the whole point is the *shape* of the
 * curve, not any single number. This module is the classifier: rung results
 * in, a named shape and a reading out. Every shape below is one of the seven
 * rows of SPEC §8.4e's own table, in that table's priority order, so a
 * disagreement between this code and the spec is a bug in this code.
 *
 * Provenance, restated because the spec insists on it: the ladder is our own
 * design. It is **not** attributable to Tencent, whose task validation uses
 * oracle gates rather than hints.
 *
 * On data: hint sweeps have not been run against this corpus, so L1–L3 arrive
 * as `not_run` and the classifier says so rather than drawing an imagined
 * curve. The oracle and L0 rungs are real — an L0 run is by definition "the
 * instruction as written", which is exactly what every ordinary trial is.
 */

export type HintRungId = "oracle" | "L0" | "L1" | "L2" | "L3";

/** Ladder order, low information to high. The oracle sits below L0 (D19). */
export const RUNG_ORDER: readonly HintRungId[] = ["oracle", "L0", "L1", "L2", "L3"];

/** The hint rungs proper — the oracle answers a different question. */
export const HINT_RUNGS: readonly HintRungId[] = ["L0", "L1", "L2", "L3"];

export const RUNG_META: Readonly<
  Record<HintRungId, { label: string; content: string; question: string }>
> = {
  oracle: {
    label: "Oracle",
    content: "run solution/solve.sh",
    question: "Does a solution path exist at all? Model-independent.",
  },
  L0: { label: "L0 — none", content: "the instruction as written", question: "baseline difficulty" },
  L1: { label: "L1 — light", content: "a nudge toward the right area, no method", question: "is the task findable?" },
  L2: { label: "L2 — standard", content: "meaningful guidance on approach", question: "is the task doable once oriented?" },
  L3: { label: "L3 — maximal", content: "effectively gives away the answer", question: "can this agent use full information?" },
};

/**
 * SPEC §8.4e: "n ≥ 3–5 runs per rung… This is a hard requirement, not a
 * nicety." Below it a curve cannot be told from noise, so the classifier
 * refuses to name a shape rather than naming one it cannot support.
 */
export const MIN_RUNS_PER_RUNG = 3;

/** At or above this a rung has passed. Judge scores are rarely exactly 1.0. */
export const CEILING_SCORE = 0.95;
/** At or below this a rung has not moved off the floor. */
export const FLOOR_SCORE = 0.05;
/** A dip smaller than this is measurement noise, not a non-monotonic curve. */
export const MONOTONIC_TOLERANCE = 0.05;
/** One gap carrying at least this share of the total rise is a step function. */
export const STEP_DOMINANCE = 0.6;

/**
 * Slack on the ceiling/floor comparisons.
 *
 * A mean of three runs each scoring exactly `CEILING_SCORE` computes to
 * 0.9499999999999998, so a bare `>=` reports a rung that mathematically hit
 * the threshold as having missed it. Every score here is an average of
 * floats; none of these boundaries is meaningful to nine decimal places.
 */
const COMPARISON_EPSILON = 1e-9;

const atCeiling = (score: number) => score >= CEILING_SCORE - COMPARISON_EPSILON;
const atFloor = (score: number) => score <= FLOOR_SCORE + COMPARISON_EPSILON;

export interface HintRun {
  readonly agent: string;
  readonly model: string | null;
  /** `null` for a void run — excluded from the mean, never counted as zero. */
  readonly score: number | null;
}

export type RungInput = Readonly<Partial<Record<HintRungId, readonly HintRun[]>>>;

export interface DerivedRung {
  readonly id: HintRungId;
  readonly label: string;
  readonly content: string;
  readonly question: string;
  readonly runs: readonly HintRun[];
  readonly n: number;
  readonly voids: number;
  readonly mean: number | null;
  readonly min: number | null;
  readonly max: number | null;
  /** Population variance across scored runs. `null` below two runs. */
  readonly variance: number | null;
  readonly ran: boolean;
  /** n ≥ MIN_RUNS_PER_RUNG. A rung below this cannot carry a conclusion. */
  readonly sufficient: boolean;
}

export type CurveShape =
  | "oracle_below_one"
  | "baseline_passes"
  | "insufficient_data"
  | "flat_ceiling"
  | "flat_floor"
  | "flat_unresponsive"
  | "non_monotonic"
  | "step"
  | "monotonic";

export type CurveAction = "blocker" | "review" | "fix-instrument" | "revise" | "promote" | "pending";

export interface HintCurve {
  readonly rungs: readonly DerivedRung[];
  readonly shape: CurveShape;
  /** SPEC §8.4e's reading of this shape, verbatim in substance. */
  readonly reading: string;
  readonly action: CurveAction;
  /**
   * Ordinal difficulty: the first rung, in ladder order, that reached the
   * ceiling. SPEC calls this "directly fittable to an IRT model, and
   * available before you have a population of agents".
   */
  readonly rungAtFirstPass: HintRungId | null;
  /** Cross-agent variance at L2 — the discrimination proxy (§8.4e). */
  readonly l2Variance: number | null;
  /** Hint rungs that ran but with too few runs to support a conclusion. */
  readonly underpowered: readonly HintRungId[];
  /** Hint rungs never run at all. */
  readonly missing: readonly HintRungId[];
}

function deriveRung(id: HintRungId, runs: readonly HintRun[]): DerivedRung {
  const scored = runs.filter((r): r is HintRun & { score: number } => r.score !== null);
  const n = scored.length;
  const mean = n > 0 ? scored.reduce((s, r) => s + r.score, 0) / n : null;
  const variance =
    n > 1 && mean !== null ? scored.reduce((s, r) => s + (r.score - mean) ** 2, 0) / n : null;

  return {
    id,
    ...RUNG_META[id],
    runs,
    n,
    voids: runs.length - n,
    mean,
    min: n > 0 ? Math.min(...scored.map((r) => r.score)) : null,
    max: n > 0 ? Math.max(...scored.map((r) => r.score)) : null,
    variance,
    ran: runs.length > 0,
    sufficient: n >= MIN_RUNS_PER_RUNG,
  };
}

/**
 * What the caller knows that the hint rungs cannot say.
 *
 * `baselinePasses` is the SPEC §8.4e **baseline check** — "an untouched
 * environment must *fail*, or the task passes without work". That is the
 * empty environment, i.e. the gate's nop rung, and it is emphatically NOT L0.
 * L0 is "the instruction as written" run by a real agent, so an agent
 * succeeding at L0 means the task is *easy*, not that it measures nothing.
 * Conflating the two rendered a red "criteria are satisfied without work"
 * blocker over `apex-agents/world-133-ge-task-3`, a task two agents
 * legitimately solved.
 */
export interface CurveContext {
  /** From the gate's nop rung. `undefined` means unknown, never "no". */
  readonly baselinePasses?: boolean;
}

/**
 * Classify a task's hint ladder.
 *
 * Order is load-bearing, and it is:
 *
 *   1. the oracle, and 2. the baseline — the two blockers. Both are exempt
 *      from the run floor because neither is a claim about a curve: the
 *      oracle is model-independent by construction (D19) and the baseline is
 *      a property of the environment.
 *   3. the statistical floor. Everything below this point is a claim about
 *      the SHAPE of a curve, and SPEC's n ≥ 3 requirement outranks every one
 *      of them. It sat at position 5 and let a two-run rung produce verdicts.
 *   4+. the shapes, over rungs now guaranteed to be complete and powered.
 */
export function deriveHintCurve(input: RungInput, context: CurveContext = {}): HintCurve {
  const rungs = RUNG_ORDER.map((id) => deriveRung(id, input[id] ?? []));
  const by = Object.fromEntries(rungs.map((r) => [r.id, r])) as Record<HintRungId, DerivedRung>;

  const hintRungs = HINT_RUNGS.map((id) => by[id]);
  const ranHintRungs = hintRungs.filter((r) => r.ran);
  const underpowered = ranHintRungs.filter((r) => !r.sufficient).map((r) => r.id);
  const missing = hintRungs.filter((r) => !r.ran).map((r) => r.id);

  const rungAtFirstPass =
    RUNG_ORDER.find((id) => by[id].mean !== null && atCeiling(by[id].mean as number)) ?? null;

  const base = {
    rungs,
    rungAtFirstPass,
    l2Variance: by.L2.variance,
    underpowered,
    missing,
  };

  /* 1 — the oracle. Model-independent, so one run settles it. */
  if (by.oracle.mean !== null && !atCeiling(by.oracle.mean)) {
    return {
      ...base,
      shape: "oracle_below_one",
      action: "blocker",
      reading:
        "The reference solution does not satisfy the criteria. Nothing else on the ladder is interpretable until this is fixed.",
    };
  }

  /* 2 — the baseline check, from the EMPTY environment (the nop rung). */
  if (context.baselinePasses === true) {
    return {
      ...base,
      shape: "baseline_passes",
      action: "blocker",
      reading:
        "An untouched environment already satisfies the criteria. The task measures nothing as written.",
    };
  }

  /* 3 — the statistical floor, before any claim about a curve's shape. */
  if (ranHintRungs.length === 0 || missing.length > 0 || underpowered.length > 0) {
    return {
      ...base,
      shape: "insufficient_data",
      action: "pending",
      reading:
        ranHintRungs.length === 0
          ? "No hint sweep has been run. The ladder has no curve to read yet."
          : `Below the n ≥ ${MIN_RUNS_PER_RUNG} floor on ${[...underpowered, ...missing].join(", ")}. Agent pass rates are high-variance, so a curve read from this cannot be told from noise.`,
    };
  }

  // Past the floor, every hint rung ran with enough runs to carry a claim.
  const means = hintRungs.map((r) => r.mean as number);

  /* 4 — flat at the ceiling. Covers both "passes at L1" and the stronger
     "solved at L0 with no hint at all": same zero-discrimination finding,
     and neither is the baseline blocker above. */
  // Measured from L1 up, which is SPEC's literal row ("passes at L1"). An L0
  // also at ceiling satisfies this too and only changes the reading — it is a
  // stronger version of the same zero-discrimination finding, not a blocker.
  if (means.slice(1).every(atCeiling)) {
    return {
      ...base,
      shape: "flat_ceiling",
      action: "revise",
      reading: atCeiling(means[0])
        ? "Solved at every rung including L0, with no hint at all — too easy, leaked, or contaminated. Zero discrimination."
        : "Passes as soon as any hint arrives — too easy, leaked, or contaminated. Zero discrimination.",
    };
  }

  /* 5 — flat at the floor. The METR caveat applies with full force. */
  if (means.every(atFloor)) {
    const oraclePasses = by.oracle.mean !== null && atCeiling(by.oracle.mean);
    return {
      ...base,
      shape: "flat_floor",
      action: "review",
      reading: oraclePasses
        ? "A solution exists but no agent reaches it even at maximal information. Genuinely hard, or the scaffold rather than the task is the bottleneck. Flag for human review — never auto-reject."
        : "Nothing passes at any rung and no oracle has shown a solution path exists. Run the oracle before reading anything else.",
    };
  }

  /* 6 — flat anywhere else. Information demonstrably changes nothing, which
     is the same zero-information finding as the two rows above and is just as
     uninterpretable in the middle of the range. It reached `monotonic` and
     read "information helps proportionally" because the step branch is
     guarded on `rise > 0` and a level curve has no rise to dominate. */
  if (Math.max(...means) - Math.min(...means) < MONOTONIC_TOLERANCE) {
    return {
      ...base,
      shape: "flat_unresponsive",
      action: "fix-instrument",
      reading: `Every rung lands within ${MONOTONIC_TOLERANCE} of the others, so information changes nothing. Either the hints do not address what actually makes this task hard, or the rungs do not differ. Fix the instrument before reading difficulty off it.`,
    };
  }

  /* 7 — non-monotonic. An instrument fault, not an interesting task. */
  for (let i = 1; i < means.length; i += 1) {
    if (means[i] < means[i - 1] - MONOTONIC_TOLERANCE) {
      return {
        ...base,
        shape: "non_monotonic",
        action: "fix-instrument",
        reading:
          "More information made the agent do worse. That is hint wording, verifier flakiness, or too few runs — fix the instrument before drawing conclusions.",
      };
    }
  }

  /* 8 — step vs clean rise. */
  const rise = means[means.length - 1] - means[0];
  const gaps = means.slice(1).map((m, i) => m - means[i]);
  const largest = Math.max(...gaps);

  if (rise > 0 && largest / rise >= STEP_DOMINANCE) {
    const at = HINT_RUNGS[gaps.indexOf(largest) + 1];
    return {
      ...base,
      shape: "step",
      action: "promote",
      reading: `One gating sub-problem, unlocked at ${at}. That rung names the bottleneck — fine, but label what the task measures.`,
    };
  }

  return {
    ...base,
    shape: "monotonic",
    action: "promote",
    reading:
      "Well-formed. Difficulty is real and information helps proportionally — the shape a promotable task has.",
  };
}

export const CURVE_ACTION_TONE: Readonly<
  Record<CurveAction, "ok" | "err" | "warn" | "neutral">
> = {
  blocker: "err",
  "fix-instrument": "err",
  review: "warn",
  revise: "warn",
  promote: "ok",
  pending: "neutral",
};
