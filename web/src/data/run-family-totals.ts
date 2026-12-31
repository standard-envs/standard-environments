import { z } from "zod";

import type { ZeroRunRow } from "@/lib/zero-run-types";
import { passAtK } from "./analysis-stats";
import {
  configurationTotalKey, importedComparison, runFromZeroRow, type ConfigurationTotal, type Run,
} from "./runs-client";

/** One stored trial outcome's published body, as the family's totals read it. */
const outcomeSchema = z.object({
  configuration: z.string().nullable().default(null),
  eligible: z.boolean().default(false),
  individual: z.boolean().default(false),
  graded: z.boolean().default(false),
  solved: z.boolean().nullable().default(false),
  reward: z.number().nullable().default(null),
  grades: z.array(z.string()).default([]),
});

type Outcome = z.infer<typeof outcomeSchema>;

/** A family's runs as the Tasks tab lists them, and the totals it shows beside them. */
export type FamilyRuns = {
  readonly runs: readonly Run[];
  readonly totals: ReadonlyMap<string, ConfigurationTotal>;
  readonly gradeCounts: Readonly<Record<string, number>>;
};

/** One configuration's eligible outcomes, folded as the server's totals fold them. */
type Tally = { taskId: string; digest: string; trials: number; graded: number; successes: number; bestReward: number | null; bestTrialId: string | null };

/** k values Harbor's ladder holds up to a task's fewest attempts. */
function eligibleKValues(maxK: number): number[] {
  const ks = new Set<number>();
  for (let k = 2; k <= maxK; k *= 2) ks.add(k);
  for (let k = 5; k <= maxK; k += 5) ks.add(k);
  return [...ks].sort((left, right) => left - right);
}

/** Harbor's ladder over one task's attempts with `successes` solved, pass@1 included. */
function binaryPassAtK(successes: number, graded: number): Record<string, number> {
  // The server prints no ladder without a scored attempt. With one, its sample list is
  // successes then failures, so n is the larger count, as `[True]*c + [False]*(g-c)` is.
  if (graded === 0) return {};
  const attempts = Math.max(graded, successes);
  const ks = [...new Set([1, ...eligibleKValues(attempts), ...(attempts >= 2 ? [attempts] : [])])].sort((left, right) => left - right);
  return Object.fromEntries(ks.map((k) => [String(k), passAtK(attempts, successes, k)]));
}

/** One trial's outcome as the reader sees it, with every grade the held keys open. */
type Collected = { body: Outcome; grades: Set<string> };

/** *row*'s public outcome json, which the API publishes for every reader of the run. */
function publicOutcomes(row: ZeroRunRow): Record<string, unknown> {
  const read = row.row as { trial_outcomes?: Record<string, unknown> } | null;
  return read?.trial_outcomes ?? {};
}

/** A run's outcomes, keyed by trial id: the row's public json plus every held part, one entry per trial. */
function outcomesOf(row: ZeroRunRow): Map<string, Collected> {
  const merged = new Map<string, Collected>();
  /** Fold one trial's json into its entry, keeping the fuller body and every grade seen. */
  const add = (trialId: string, raw: unknown) => {
    // A row's outcome always names one of these; a grades-only part names grades. An empty or
    // renamed body is a schema drift, so it fails the fold and the caller reads REST.
    const fields = Object.keys(outcomeSchema.shape);
    const named = typeof raw === "object" && raw !== null
      && fields.some((key) => key in raw);
    if (!named) throw new Error("unparseable family outcome");
    const parsed = outcomeSchema.safeParse(raw);
    const seen = merged.get(trialId);
    // A body this bundle cannot parse fails the fold, so the caller reads REST rather than partial totals.
    if (!parsed.success) throw new Error("unparseable family outcome");
    const full = typeof raw === "object" && raw !== null && Object.keys(raw).some((key) => key !== "grades");
    const grades = new Set([...(seen?.grades ?? []), ...parsed.data.grades]);
    // A part a key opens for its grades alone carries no outcome; a body that arrives later is the trial's.
    const body = full || !seen ? parsed.data : seen.body;
    merged.set(trialId, { body, grades });
  };
  for (const [trialId, body] of Object.entries(publicOutcomes(row))) add(trialId, body);
  for (const part of row.outcomeParts ?? []) {
    for (const [trialId, body] of Object.entries(part.outcomes ?? {})) add(trialId, body);
  }
  return merged;
}

/** A listed run with the trial rewards its held parts open laid over the public row's, as REST overlaid them. */
function visibleRun(stored: ZeroRunRow, collected: Map<string, Collected>): Run {
  const run = runFromZeroRow(stored);
  const rewards = { ...run.trialRewards };
  const individualTrials: string[] = [];
  const splitConfigurations: Record<string, string | null> = {};
  for (const [trialId, { body }] of collected) {
    if (typeof body.reward === "number") rewards[trialId] = body.reward;
    if (body.individual && run.trialIds.includes(trialId)) individualTrials.push(trialId);
    splitConfigurations[trialId] = body.configuration;
  }
  return { ...run, trialRewards: rewards, individualTrials, splitConfigurations };
}

/** The digest an outcome totals under: a hosted run's configuration, or the comparison its listed import counts under. */
function totalDigest(trialId: string, outcome: Outcome, run: Run | undefined): string | null {
  if (outcome.individual) return null;
  if (outcome.eligible) return outcome.configuration;
  return run?.trialIds.includes(trialId) ? importedComparison(run) : null;
}

/** A family's graded rows as runs, with the totals and grade counts its whole history folds to.
 *  It matches `run_totals.task_run_totals` for the rows it gets; purged runs are not published. */
export function familyTotals(rows: readonly ZeroRunRow[]): FamilyRuns {
  const runs: Run[] = [];
  const tallies = new Map<string, Tally>();
  const gradeCounts: Record<string, number> = {};
  for (const stored of rows) {
    // A family's ungraded rows still tally, but only a listed row is parsed as a page reads it.
    const taskId = (stored.row as { task_id?: unknown } | null)?.task_id;
    const collected = outcomesOf(stored);
    const run = stored.graded ? visibleRun(stored, collected) : undefined;
    if (run) runs.push(run);
    for (const [trialId, { body: outcome, grades }] of collected) {
      if (grades.size > 1) gradeCounts[trialId] = grades.size;
      const digest = totalDigest(trialId, outcome, run);
      if (!digest || typeof taskId !== "string") continue;
      const key = configurationTotalKey(taskId, digest);
      const tally = tallies.get(key) ?? { taskId, digest, trials: 0, graded: 0, successes: 0, bestReward: null, bestTrialId: null };
      tally.trials += 1;
      if (outcome.graded) tally.graded += 1;
      if (outcome.solved === true) tally.successes += 1;
      const better = outcome.reward !== null && (tally.bestReward === null || outcome.reward > tally.bestReward
        || (outcome.reward === tally.bestReward && (tally.bestTrialId === null || trialId < tally.bestTrialId)));
      if (better) {
        tally.bestReward = outcome.reward;
        tally.bestTrialId = trialId;
      }
      tallies.set(key, tally);
    }
  }
  const totals = new Map([...tallies].map(([key, tally]) => [key, {
    taskId: tally.taskId,
    configurationDigest: tally.digest,
    trialCount: tally.trials,
    gradedCount: tally.graded,
    successCount: tally.successes,
    bestReward: tally.bestReward,
    bestTrialId: tally.bestTrialId,
    passAtK: binaryPassAtK(tally.successes, tally.graded),
  } satisfies ConfigurationTotal]));
  return { runs, totals, gradeCounts };
}
