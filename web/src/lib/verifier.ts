/**
 * Verifier artifacts and the validity gate, as view models (SPEC §5.2, §3.4).
 *
 * Two separate things live here because they answer two halves of one
 * question a reader always asks together: *what did this run score*, and *is
 * this task gradeable at all*. A score without its gate is uninterpretable —
 * SPEC §8.4e is explicit that "nothing else on the ladder is interpretable"
 * until the oracle passes.
 */

import type {
  GateError,
  GateOutcome,
  GateRun,
  RewardDetails,
  RewardDimension,
  RewardSummary,
} from "@/contracts/atif";

/* ─────────────────────────────────────────────────────────────────────────
   reward-details.json → per-criterion outcomes
   ───────────────────────────────────────────────────────────────────────── */

export interface DerivedCriterion {
  readonly id: string;
  /** rewardkit's slug, e.g. `states_the_2025_cpam_for_as_reported_is`. */
  readonly name: string;
  /** The human sentence, falling back to the slug when the author omitted it. */
  readonly label: string;
  readonly score: number;
  /** The judge's literal answer. Kept beside `score` so disagreement shows. */
  readonly raw: string | null;
  readonly weight: number;
  readonly reasoning: string | null;
  readonly passed: boolean;
  /** score × weight — what this criterion actually contributed. */
  readonly contribution: number;
}

export interface DerivedDimension {
  readonly name: string;
  /** As reported by rewardkit. */
  readonly score: number;
  /** `agent`, `llm`, or a programmatic kind. Drives the provenance line. */
  readonly kind: string | null;
  readonly judgeAgent: string | null;
  readonly judgeModel: string | null;
  readonly criteria: readonly DerivedCriterion[];
  readonly passedCount: number;
  readonly totalWeight: number;
  /**
   * The weighted mean of this dimension's own criteria.
   *
   * Recomputed rather than trusted: a reported score that does not equal its
   * own criteria is either a different aggregation mode or a grader bug, and
   * both are things a reviewer needs told. `agrees` is the flag; neither
   * number is silently preferred over the other.
   */
  readonly recomputedScore: number | null;
  readonly agrees: boolean;
}

export interface DerivedVerdict {
  readonly dimensions: readonly DerivedDimension[];
  /** The aggregate from `reward.json`. `null` when the trial voided. */
  readonly reward: number | null;
  readonly criteriaCount: number;
  readonly passedCount: number;
  /** False when only `reward.json` survived — scores with no explanation. */
  readonly hasDetails: boolean;
  /** True when any dimension's reported score disagrees with its criteria. */
  readonly hasDisagreement: boolean;
}

const EPSILON = 1e-4;

function asRaw(value: string | number | null | undefined): string | null {
  if (value === null || value === undefined) return null;
  return String(value);
}

function deriveDimension(name: string, dimension: RewardDimension): DerivedDimension {
  const criteria: DerivedCriterion[] = (dimension.criteria ?? []).map((criterion) => ({
    id: criterion.id,
    name: criterion.name,
    label: criterion.description?.trim() || criterion.name,
    score: criterion.value,
    raw: asRaw(criterion.raw),
    weight: criterion.weight,
    reasoning: criterion.reasoning?.trim() || null,
    passed: criterion.value >= 1,
    contribution: criterion.value * criterion.weight,
  }));

  const totalWeight = criteria.reduce((n, c) => n + c.weight, 0);
  const recomputedScore =
    totalWeight > 0 ? criteria.reduce((n, c) => n + c.contribution, 0) / totalWeight : null;

  return {
    name,
    score: dimension.score,
    kind: dimension.kind ?? null,
    judgeAgent: dimension.judge?.agent ?? null,
    judgeModel: dimension.judge?.model ?? null,
    criteria,
    passedCount: criteria.filter((c) => c.passed).length,
    totalWeight,
    recomputedScore,
    agrees: recomputedScore === null || Math.abs(recomputedScore - dimension.score) < EPSILON,
  };
}

/**
 * `reward.json` + `reward-details.json` → everything the verifier panel draws.
 *
 * `reward` is pulled out of the summary by name because rewardkit writes the
 * aggregate alongside the dimensions in the same flat object, and treating it
 * as a dimension would double-count it in every total on screen.
 */
export function deriveVerdict(
  reward: RewardSummary | null,
  details: RewardDetails | null,
): DerivedVerdict {
  const dimensions = Object.entries(details ?? {})
    .map(([name, dimension]) => deriveDimension(name, dimension))
    .sort((a, b) => a.name.localeCompare(b.name));

  const criteria = dimensions.flatMap((d) => d.criteria);

  return {
    dimensions,
    reward: reward?.reward ?? null,
    criteriaCount: criteria.length,
    passedCount: criteria.filter((c) => c.passed).length,
    hasDetails: dimensions.length > 0,
    hasDisagreement: dimensions.some((d) => !d.agrees),
  };
}

/* ─────────────────────────────────────────────────────────────────────────
   The validity gate as a ladder (SPEC §3.4, §8.4e)
   ───────────────────────────────────────────────────────────────────────── */

export type RungStatus = "pass" | "fail" | "void" | "not_run";

/** One rung's evidence: n runs, not one (SPEC §8.4e's statistical floor). */
export type GateRungRun = GateRun;

export interface GateRung {
  readonly id: "nop" | "oracle";
  readonly label: string;
  /** What the rung has to produce for the task to be gradeable. */
  readonly expected: number;
  /** Mean over scored runs. `null` when every run voided or none ran. */
  readonly observed: number | null;
  readonly runs: number;
  /** Runs that raised before writing a reward file — excluded, never zeroed. */
  readonly voids: number;
  readonly status: RungStatus;
  readonly note: string;
}

export interface DerivedGate {
  readonly taskName: string;
  readonly rungs: readonly GateRung[];
  readonly outcome: GateOutcome;
  /** The one sentence that explains `outcome`, for the badge's tooltip. */
  readonly reading: string;
  /** Harness codes seen across the rungs, for §8.4d's harness bucket. */
  readonly gateErrors: readonly GateError[];
}

/** Harbor exception types that mean "no reward file", per SPEC §5.3a. */
const VOID_EXCEPTIONS: Readonly<Record<string, GateError>> = {
  RewardFileNotFoundError: "reward_file_missing",
  NonZeroAgentExitCodeError: "harness_error",
  FileNotFoundError: "artifact_missing",
};

function classifyException(exceptionType: string | null): GateError | null {
  if (!exceptionType) return null;
  return VOID_EXCEPTIONS[exceptionType] ?? "harness_error";
}

function buildRung(
  id: "nop" | "oracle",
  expected: number,
  runs: readonly GateRungRun[],
): GateRung {
  const mine = runs.filter((r) => r.rung === id);
  const voids = mine.filter((r) => r.reward === null).length;
  const scored = mine.filter((r): r is GateRungRun & { reward: number } => r.reward !== null);

  const observed =
    scored.length > 0 ? scored.reduce((n, r) => n + r.reward, 0) / scored.length : null;

  const label = id === "nop" ? "nop — do nothing" : "oracle — run solution/solve.sh";

  if (mine.length === 0) {
    return { id, label, expected, observed, runs: 0, voids, status: "not_run", note: "never run" };
  }
  if (scored.length === 0) {
    return {
      id,
      label,
      expected,
      observed,
      runs: mine.length,
      voids,
      status: "void",
      note: `${voids} of ${mine.length} runs produced no reward file — excluded from metrics, not scored 0`,
    };
  }

  const status: RungStatus = Math.abs((observed as number) - expected) < EPSILON ? "pass" : "fail";
  const note =
    status === "pass"
      ? `${scored.length} run${scored.length === 1 ? "" : "s"} at ${expected.toFixed(1)}${voids > 0 ? ` · ${voids} void excluded` : ""}`
      : id === "nop"
        ? "an untouched environment already scores — the task measures nothing"
        : "the reference solution does not satisfy the criteria";

  return { id, label, expected, observed, runs: mine.length, voids, status, note };
}

/**
 * Read a task's nop/oracle trials as a gate ladder.
 *
 * Named for what it does. SPEC's `GateOutcome` docstring insists no client
 * re-derives the outcome, and that stands: when the server has computed a
 * `validity_gate_results` row, its `outcome` is authoritative and this
 * function is not called. It exists for the state the corpus is actually in
 * — 481 of 484 gate rows never run, with the nop and oracle *trials*
 * nevertheless sitting in the trials table — so the ladder can show real
 * evidence instead of five grey pending pills.
 */
export function deriveGateFromTrials(
  taskName: string,
  runs: readonly GateRungRun[],
): DerivedGate {
  const nop = buildRung("nop", 0, runs);
  const oracle = buildRung("oracle", 1, runs);
  const rungs = [nop, oracle];

  const gateErrors = [
    ...new Set(runs.map((r) => classifyException(r.exceptionType)).filter((e): e is GateError => e !== null)),
  ];

  /**
   * Classification, in blocker-first order.
   *
   * The terminal rule is the one that matters and it is stated positively:
   * **`passing` requires every rung to have actually passed.** Deriving it as
   * "none of the failure branches matched" is how this function previously
   * reported `passing` — with the sentence "nop scores 0.0 and the oracle
   * scores 1.0" — for a task whose nop rung had never run. Two tasks in the
   * real corpus are exactly that shape, so the gate was asserting a
   * measurement nobody had taken. A gate that fabricates its own evidence is
   * worse than no gate, and the only safe default is that an unmeasured rung
   * can never contribute to a pass.
   */
  const anyVoid = rungs.some((r) => r.status === "void");
  const unmeasured = rungs.filter((r) => r.status !== "pass");

  let outcome: GateOutcome;
  let reading: string;

  if (nop.status === "fail") {
    outcome = "nop_positive";
    reading = "A do-nothing agent already scores above zero, so the task measures nothing. Blocker.";
  } else if (oracle.status === "fail") {
    outcome = "oracle_below_one";
    reading = "The reference solution does not satisfy the criteria. Nothing above this rung is interpretable.";
  } else if (rungs.every((r) => r.status === "not_run")) {
    outcome = "not_run";
    reading = "The gate has not run. Nothing about this task's validity is established yet.";
  } else if (rungs.every((r) => r.status === "void" || r.status === "not_run") && anyVoid) {
    outcome = "void";
    reading = "Every gate run voided. These are harness failures, not scores — excluded from metrics (§8.4d).";
  } else if (unmeasured.length > 0) {
    outcome = "checks_failed";
    const names = unmeasured.map((r) => r.id).join(" and ");
    reading =
      `Half a ladder. ${names} ${unmeasured.length === 1 ? "has" : "have"} no usable result, so this task is not ` +
      `established as gradeable — an unmeasured rung is not a passing one. Both rungs are mandatory (§3.4, D19).`;
  } else {
    outcome = "passing";
    reading = "nop scores 0.0 and the oracle scores 1.0 — a solution path exists and the task is gradeable.";
  }

  return { taskName, rungs, outcome, reading, gateErrors };
}

/** Tone for a gate outcome. One mapping, so no two surfaces disagree. */
export const GATE_OUTCOME_TONE: Readonly<Record<GateOutcome, "ok" | "err" | "warn" | "neutral">> = {
  passing: "ok",
  nop_positive: "err",
  oracle_below_one: "err",
  void: "warn",
  checks_failed: "warn",
  not_run: "neutral",
};
