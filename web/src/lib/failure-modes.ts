/**
 * Failure-mode analysis (SPEC §8.4d, D18): is the task at fault, or the agent?
 *
 * The spec is careful about what this instrument is, so this module is careful
 * about what it claims. Three attribution buckets, and the discriminator is
 * **cross-model failure agreement** — "if several agents fail the same
 * criterion in the same way, that shape is task-attributable… if they fail at
 * different criteria in different ways, that is capability".
 *
 * ─── What is derived here, and what is not ───────────────────────────────
 *
 * Derived, deterministically, from artifacts we hold:
 *   • harness attribution — an exception with no reward file is not a score
 *   • cross-model agreement per criterion, and the task's discrimination
 *   • the oracle's verdict, which separates "hard" from "impossible"
 *
 * NOT derived here, and never faked: *which* task-attributable mode applies
 * (infeasible start state / over-strict criteria / ambiguous instruction /
 * missing affordance), and the remediation. Those need the bundle and an LLM
 * pass — SPEC §8.4i's "coding-agent-shaped job". Every signal carries a
 * `basis` saying which it is, and the UI renders the difference rather than
 * letting a derived fact and a pending analysis look alike.
 */

import type { GateError } from "@/contracts/atif";

import type { DerivedVerdict } from "./verifier";
import type { RungStatus } from "./verifier";

export type AttributionBucket = "task" | "agent" | "harness" | "undetermined";

/**
 * Whether a signal is a fact about the artifacts or a question for the
 * analyzer. Keeping these in one field means the UI cannot accidentally
 * present the second as the first.
 */
export type SignalBasis = "derived" | "needs-analysis";

export interface AttributionSignal {
  readonly code: string;
  readonly bucket: AttributionBucket;
  readonly title: string;
  /** What in the artifacts supports this. Empty for `needs-analysis`. */
  readonly evidence: string;
  readonly basis: SignalBasis;
}

/* ─────────────────────────────────────────────────────────────────────────
   Inputs
   ───────────────────────────────────────────────────────────────────────── */

/** One graded run of the task, as this analysis needs it. */
export interface TrialOutcome {
  readonly trialId: string;
  readonly agent: string;
  readonly model: string | null;
  readonly verdict: DerivedVerdict;
  /** Harbor exception type, when the trial raised. */
  readonly exceptionType: string | null;
}

export interface CriterionOutcome {
  readonly trialId: string;
  readonly agent: string;
  readonly model: string | null;
  readonly passed: boolean;
  readonly score: number;
  readonly reasoning: string | null;
}

/** One criterion, seen across every agent that was graded on it. */
export interface CriterionAgreement {
  /** rewardkit's stable criterion id — the key this analysis joins on. */
  readonly id: string;
  readonly name: string;
  readonly label: string;
  readonly outcomes: readonly CriterionOutcome[];
  readonly failedBy: number;
  readonly total: number;
  /** Every graded agent failed it. The task-attributable shape. */
  readonly unanimousFailure: boolean;
  /** Graded by every agent in the job. Only these support a cross-model claim. */
  readonly fullyGraded: boolean;
  /** Every graded agent passed it. Carries no ranking information. */
  readonly unanimousPass: boolean;
  /** Some passed, some failed — this criterion is doing work. */
  readonly discriminating: boolean;
}

export interface FailureAnalysis {
  readonly taskName: string;
  readonly gradedTrials: number;
  readonly agents: readonly string[];
  /** Trials excluded from every metric because they produced no score. */
  readonly voids: readonly { trialId: string; agent: string; gateError: GateError }[];
  readonly agreement: readonly CriterionAgreement[];
  /**
   * Fraction of criteria on which agents disagreed, in [0,1].
   *
   * SPEC §8.4f's discrimination measure: "A task every model passes or every
   * model fails carries no information regardless of how well-authored it is."
   * `null` when fewer than two agents were graded, because one agent cannot
   * disagree with itself and a number there would be meaningless.
   */
  readonly discrimination: number | null;
  readonly signals: readonly AttributionSignal[];
}

/* ─────────────────────────────────────────────────────────────────────────
   Harness attribution — deterministic
   ───────────────────────────────────────────────────────────────────────── */

const EXCEPTION_TO_GATE_ERROR: Readonly<Record<string, GateError>> = {
  RewardFileNotFoundError: "reward_file_missing",
  FileNotFoundError: "artifact_missing",
  NonZeroAgentExitCodeError: "harness_error",
  TimeoutError: "timeout",
  ContainerError: "container_crashed",
};

export function classifyHarnessException(exceptionType: string): GateError {
  return EXCEPTION_TO_GATE_ERROR[exceptionType] ?? "harness_error";
}

/**
 * A trial is void when it raised and produced no reward.
 *
 * Both halves matter. A trial that raised *after* grading still has a real
 * score, and excluding it would throw away signal; a trial with no reward is
 * "not a score at all" (§8.4d) whatever it looks like.
 */
function isVoid(trial: TrialOutcome): boolean {
  return trial.exceptionType !== null && trial.verdict.reward === null;
}

/* ─────────────────────────────────────────────────────────────────────────
   The analysis
   ───────────────────────────────────────────────────────────────────────── */

/**
 * Cross-model agreement over a task's trials.
 *
 * Criteria are matched on rewardkit's `id`, which is stable across gradings
 * of the same task version — verified against the corpus, where both agents'
 * gradings of all seven shared tasks reuse identical `ver_<hex>` ids.
 *
 * Explicitly NOT matched on `name`: rewardkit truncates names to 40
 * characters, and two dimensions in the real corpus already contain duplicate
 * names as a result. Keying on them would silently merge distinct criteria
 * and report agreement between things that were never compared.
 */
export function deriveAgreement(trials: readonly TrialOutcome[]): readonly CriterionAgreement[] {
  const byId = new Map<string, { name: string; label: string; outcomes: CriterionOutcome[] }>();
  const graded = trials.filter((t) => !isVoid(t));
  const agentCount = new Set(graded.map((t) => t.agent)).size;

  for (const trial of graded) {
    for (const dimension of trial.verdict.dimensions) {
      for (const criterion of dimension.criteria) {
        const entry =
          byId.get(criterion.id) ?? { name: criterion.name, label: criterion.label, outcomes: [] };
        entry.outcomes.push({
          trialId: trial.trialId,
          agent: trial.agent,
          model: trial.model,
          passed: criterion.passed,
          score: criterion.score,
          reasoning: criterion.reasoning,
        });
        byId.set(criterion.id, entry);
      }
    }
  }

  return [...byId.entries()]
    .map(([id, { name, label, outcomes }]) => {
      const failedBy = outcomes.filter((o) => !o.passed).length;
      /**
       * Whether every agent in the job was graded on this criterion.
       *
       * Rubrics drift between gradings, so a criterion can appear in one
       * agent's `reward-details.json` and not another's. Without this guard a
       * criterion only ONE agent was graded on scored `total: 1, failedBy: 1`
       * and came out `unanimousFailure: true` — a cross-model conclusion from
       * a single model, which is precisely the inference this whole module
       * exists to prevent.
       */
      const fullyGraded =
        agentCount > 0 && new Set(outcomes.map((o) => o.agent)).size === agentCount;

      return {
        id,
        name,
        label,
        outcomes,
        failedBy,
        total: outcomes.length,
        fullyGraded,
        // A cross-model verdict needs cross-model evidence: every agent
        // graded, and at least two of them.
        unanimousFailure: fullyGraded && agentCount > 1 && failedBy === outcomes.length,
        unanimousPass: fullyGraded && agentCount > 1 && failedBy === 0,
        discriminating: failedBy > 0 && failedBy < outcomes.length,
      };
    })
    // Unanimous failures first: they are the ones that might indict the task.
    .sort(
      (a, b) =>
        Number(b.unanimousFailure) - Number(a.unanimousFailure) ||
        b.failedBy - a.failedBy ||
        a.name.localeCompare(b.name),
    );
}

export interface AnalysisContext {
  readonly taskName: string;
  /** The oracle rung's verdict. Separates "hard" from "impossible" (D19). */
  readonly oracleStatus: RungStatus;
}

export function analyzeFailures(
  context: AnalysisContext,
  trials: readonly TrialOutcome[],
): FailureAnalysis {
  const voids = trials.filter(isVoid).map((t) => ({
    trialId: t.trialId,
    agent: t.agent,
    gateError: classifyHarnessException(t.exceptionType as string),
  }));

  const graded = trials.filter((t) => !isVoid(t));
  const agents = [...new Set(graded.map((t) => t.agent))].sort();
  const agreement = deriveAgreement(graded);

  const multiAgent = agents.length > 1;
  /**
   * Discrimination is measured only over criteria every agent was graded on.
   *
   * A criterion one agent was never graded against cannot discriminate by
   * construction, so counting it in the denominator drags the score toward 0
   * and can trip the `zero_discrimination` blocker on nothing but rubric
   * drift.
   */
  const comparable = agreement.filter((a) => a.fullyGraded);
  const discrimination =
    multiAgent && comparable.length > 0
      ? comparable.filter((a) => a.discriminating).length / comparable.length
      : null;

  const signals: AttributionSignal[] = [];

  /* — harness — */
  for (const gateError of [...new Set(voids.map((v) => v.gateError))]) {
    const affected = voids.filter((v) => v.gateError === gateError);
    signals.push({
      code: gateError,
      bucket: "harness",
      title: "Void trial — not a score",
      evidence: `${affected.length} trial${affected.length === 1 ? "" : "s"} (${affected
        .map((v) => v.agent)
        .join(", ")}) produced no reward file. Excluded from every metric on this page.`,
      basis: "derived",
    });
  }

  /* — task, from the gate — */
  if (context.oracleStatus === "fail") {
    signals.push({
      code: "oracle_below_one",
      bucket: "task",
      title: "The reference solution does not pass",
      evidence:
        "The oracle scored below 1.0, so the criteria reject a known-correct solution. Every agent result above this rung is uninterpretable until it is fixed.",
      basis: "derived",
    });
  }

  /* — task, from cross-model agreement — */
  const unanimous = agreement.filter((a) => a.unanimousFailure);
  if (multiAgent && unanimous.length > 0) {
    const oraclePasses = context.oracleStatus === "pass";
    // "both" is only true of two agents. With three it read
    // "claude-code, codex and gemini both failed".
    const allAgents = agents.length === 2 ? `${agents.join(" and ")} both` : `all ${agents.length} agents`;
    const theSame = unanimous.length === 1 ? "the same criterion" : "the same criteria";
    const named = unanimous.map((a) => a.name).join(", ");
    signals.push({
      code: "unanimous_criterion_failure",
      bucket: oraclePasses ? "undetermined" : "task",
      title: `${unanimous.length} criteri${unanimous.length === 1 ? "on" : "a"} failed by every agent`,
      evidence: oraclePasses
        ? `${allAgents} failed ${theSame}: ${named}. The oracle passes, so a solution path exists — this is genuinely hard, or the scaffold rather than the task is the bottleneck. SPEC §8.4e: flag for human review, never auto-reject.`
        : `${allAgents} failed ${theSame}: ${named}, with no oracle evidence that the criteria are satisfiable at all.`,
      basis: "derived",
    });
  }

  /* — agent — */
  const discriminating = agreement.filter((a) => a.discriminating);
  if (discriminating.length > 0) {
    signals.push({
      code: "capability_spread",
      bucket: "agent",
      title: `${discriminating.length} criteri${discriminating.length === 1 ? "on" : "a"} separate the agents`,
      evidence: `Agents disagreed on ${discriminating
        .map((a) => a.name)
        .join(", ")}. Different agents failing different criteria is capability, not authoring — the task is doing its job here.`,
      basis: "derived",
    });
  }

  /* — zero discrimination — */
  if (discrimination === 0 && comparable.length > 0) {
    signals.push({
      code: "zero_discrimination",
      bucket: "task",
      title: "The task carries no ranking information",
      evidence:
        "Every graded agent got the identical result on every criterion. However well authored, an item that separates nothing cannot contribute to a benchmark (§8.4f).",
      basis: "derived",
    });
  }

  /* — single agent — */
  if (!multiAgent && graded.length > 0) {
    signals.push({
      code: "insufficient_spread",
      bucket: "undetermined",
      title: "One agent cannot separate a weak model from a broken task",
      evidence:
        "Cross-model agreement is the discriminator (§8.4d), so attribution needs a spread of models. Run a cheap sweep before promoting this task.",
      basis: "derived",
    });
  }

  /* — the analyzer's half — */
  if (unanimous.length > 0 || context.oracleStatus === "fail") {
    signals.push({
      code: "mode_and_remediation",
      bucket: "undetermined",
      title: "Which task-attributable mode, and what would close the gap",
      evidence: "",
      basis: "needs-analysis",
    });
  }

  return {
    taskName: context.taskName,
    gradedTrials: graded.length,
    agents,
    voids,
    agreement,
    discrimination,
    signals,
  };
}

/** The taxonomy from SPEC §8.4d, for the legend the surface renders. */
export const ATTRIBUTION_TAXONOMY: readonly {
  bucket: AttributionBucket;
  label: string;
  action: string;
  modes: readonly string[];
}[] = [
  {
    bucket: "task",
    label: "Task-attributable",
    action: "revise and re-gate",
    modes: [
      "infeasible from the start state",
      "criteria stricter than the instruction asks",
      "instruction ambiguous — several valid readings, one passes",
      "missing affordance — needs a tool, app, or data not mounted",
      "rubric measures something the instruction never requested",
      "environment defect — staging failed, data corrupt, MCP down",
    ],
  },
  {
    bucket: "agent",
    label: "Agent-attributable",
    action: "the task is working; this is signal",
    modes: [
      "genuine capability gap",
      "premature stop — declared done early",
      "tool misuse — right tool, wrong use",
      "instruction drift — solved a different problem",
      "context loss over a long horizon",
    ],
  },
  {
    bucket: "harness",
    label: "Harness-attributable",
    action: "not a score at all — exclude from metrics",
    modes: ["timeout", "container crash", "credential failure", "void trial — no reward file"],
  },
];
