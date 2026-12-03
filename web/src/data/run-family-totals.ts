import { z } from "zod";

import type { ZeroRunRow } from "@/lib/zero-run-types";
import { passAtK } from "./analysis-stats";
import {
  configurationTotalKey, runFromZeroRow, type ConfigurationTotal, type Run,
} from "./runs-client";

/** One stored trial outcome's published body, as the family's totals read it. */
const outcomeSchema = z.object({
  configuration: z.string().nullable().default(null),
  eligible: z.boolean().default(false),
  graded: z.boolean().default(false),
  solved: z.boolean().default(false),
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

/** Harbor's ladder over one task's `graded` attempts with `successes` solved, pass@1 included. */
function binaryPassAtK(successes: number, graded: number): Record<string, number> {
  if (graded === 0) return {};
  const ks = [...new Set([1, ...eligibleKValues(graded), ...(graded >= 2 ? [graded] : [])])].sort((left, right) => left - right);
  return Object.fromEntries(ks.map((k) => [String(k), passAtK(graded, successes, k)]));
}

/** A run's outcome entries, each under the trial id the page keys its grades by. */
function outcomesOf(row: ZeroRunRow): [string, Outcome][] {
  return (row.outcomeParts ?? []).flatMap((part) => Object.entries(part.outcomes ?? {})
    .map(([trialId, body]): [string, Outcome] => [trialId, outcomeSchema.parse(body)]));
}

/** A family's graded rows as runs, with the totals and grade counts its whole history folds to.
 *  It matches `run_totals._configuration_totals` in the API, which still serves the no-replica REST path. */
export function familyTotals(rows: readonly ZeroRunRow[]): FamilyRuns {
  const runs: Run[] = [];
  const tallies = new Map<string, Tally>();
  const gradeCounts: Record<string, number> = {};
  for (const stored of rows) {
    const run = runFromZeroRow(stored);
    if (stored.graded) runs.push(run);
    const taskId = run.taskId;
    for (const [trialId, outcome] of outcomesOf(stored)) {
      if (outcome.grades.length > 1) gradeCounts[trialId] = outcome.grades.length;
      if (!outcome.eligible || !outcome.configuration || !taskId) continue;
      const key = configurationTotalKey(taskId, outcome.configuration);
      const tally = tallies.get(key) ?? { taskId, digest: outcome.configuration, trials: 0, graded: 0, successes: 0, bestReward: null, bestTrialId: null };
      tally.trials += 1;
      if (outcome.graded) tally.graded += 1;
      if (outcome.solved) tally.successes += 1;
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
