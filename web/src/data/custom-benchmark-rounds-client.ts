import { MEMBER_KEY, roundKeys } from "../../../services/zero/src/benchmark-flags";
import { SIGNED_IN_KEY } from "../../../services/zero/src/queries";
import { retainedMetricsSchema, type RetainedMetrics } from "@/lib/retained-metrics";
import { z } from "zod";

import { fetchCustomBenchmarkJson } from "./custom-benchmarks-client";
import {
  leaderboardConfigurationFromWire,
  leaderboardConfigurationWireSchema,
  type LeaderboardConfiguration,
} from "./dataset-client";

const nullableCount = z.number().int().nonnegative().nullable();

const roundWireSchema = z.object({
  group_id: z.string().uuid(),
  group_submitted_at: z.string().datetime({ offset: true }),
  configuration: leaderboardConfigurationWireSchema,
  round_number: z.number().int().positive(),
  score: z.number(),
  best_grade: z.number(),
  task_count: z.number().int().positive(),
  covered_tasks: z.number().int().nonnegative(),
  complete: z.boolean(),
  completed_at: z.string().datetime({ offset: true }),
  full_marks_tasks: z.number().int().nonnegative(),
  retained_metrics: retainedMetricsSchema.nullable().default(null),
  cost_usd: z.number().nullable(),
  cost_covered_tasks: z.number().int().nonnegative(),
  cost_per_full_marks_task: z.number().nullable(),
  reward_per_dollar: z.number().nullable(),
  input_tokens: nullableCount,
  cache_tokens: nullableCount,
  output_tokens: nullableCount,
  token_covered_tasks: z.number().int().nonnegative(),
  cache_ratio: z.number().nullable(),
  runtime_seconds: z.number().nullable(),
  runtime_covered_tasks: z.number().int().nonnegative(),
  attempt_count: z.number().int().positive(),
  retry_rate: z.number(),
  timeout_trials: z.number().int().nonnegative(),
  timeout_rate: z.number(),
  error_trials: z.number().int().nonnegative(),
  error_rate: z.number(),
});

const roundsPageWireSchema = z.object({
  items: z.array(roundWireSchema),
  total: z.number().int().nonnegative(),
  limit: z.number().int().positive(),
  offset: z.number().int().nonnegative(),
  benchmark_id: z.string().uuid(),
  unattributed_failures: z.array(
    z.object({ group_id: z.string().uuid(), failed_trials: z.number().int().positive() }),
  ),
  scores_updating: z.boolean().default(false),
  scores_stale: z.boolean().default(false),
});

/** One run group's attempt at one target configuration, scored over its tasks so far. */
export interface CustomBenchmarkRound {
  readonly groupId: string;
  readonly groupSubmittedAt: string;
  readonly configuration: LeaderboardConfiguration;
  readonly roundNumber: number;
  readonly score: number;
  readonly bestGrade: number;
  readonly taskCount: number;
  readonly coveredTasks: number;
  /** False while tasks are still unscored: the round is in progress. */
  readonly complete: boolean;
  readonly completedAt: string;
  /** Tasks solved: reward 1.0, or the dataset's pass measure. */
  readonly fullMarksTasks: number;
  readonly retainedMetrics?: RetainedMetrics | null;
  readonly costUsd: number | null;
  readonly costCoveredTasks: number;
  readonly costPerFullMarksTask: number | null;
  readonly rewardPerDollar: number | null;
  /** Includes cache; null when no trial reported it. */
  readonly inputTokens: number | null;
  readonly cacheTokens: number | null;
  readonly outputTokens: number | null;
  readonly tokenCoveredTasks: number;
  readonly cacheRatio: number | null;
  readonly runtimeSeconds: number | null;
  readonly runtimeCoveredTasks: number;
  readonly attemptCount: number;
  readonly retryRate: number;
  readonly timeoutTrials: number;
  readonly timeoutRate: number;
  readonly errorTrials: number;
  readonly errorRate: number;
}

export interface CustomBenchmarkRoundsPage {
  readonly items: readonly CustomBenchmarkRound[];
  readonly total: number;
  /** Failed trials per group that never resolved a configuration, so no row owns them. */
  readonly unattributedFailures: ReadonlyMap<string, number>;
  /** A round task's scores are still being stored, or their last update failed. */
  readonly scoresUpdating: boolean;
  readonly scoresStale: boolean;
}

const grantSchema = z.object({
  benchmarkId: z.uuid(),
  key: z.string(),
  pageVersion: z.uuid(),
  answer: roundsPageWireSchema.extend({ scores_updating: z.boolean(), scores_stale: z.boolean() }),
});

const authorizedGrantSchema = grantSchema.extend({
  // Review finding (accept an omitted `organizationId`): Zero sends SQL NULL as null (`fromSQLiteType`), so no row omits it.
  organizationId: z.uuid().nullable(),
});

type Grant = z.infer<typeof grantSchema>;

/** A grant carries the entire page, including explicit freshness flags even with no rows. */
function wholePage(benchmarkId: string, { answer, benchmarkId: id }: Grant): CustomBenchmarkRoundsPage | undefined {
  if (id !== benchmarkId.toLowerCase() || answer.benchmark_id !== id ||
      answer.offset !== 0 || answer.limit !== Math.max(1, answer.total) || answer.items.length !== answer.total) return undefined;
  return roundsPage(answer, failuresByGroup(answer));
}

/** The page every signed-in account may read. */
export function roundsFromZero(benchmarkId: string, row: unknown): CustomBenchmarkRoundsPage | undefined {
  const { data } = grantSchema.safeParse(row);
  return data?.key === SIGNED_IN_KEY ? wholePage(benchmarkId, data) : undefined;
}

/** The page of one audience *viewer* belongs to: its owner, operators, sharees or members (ADR-0126). */
export function authorizedRoundsFromZero(viewer: string, benchmarkId: string, row: unknown): CustomBenchmarkRoundsPage | undefined {
  const { data } = authorizedGrantSchema.safeParse(row);
  if (!data) return undefined;
  const { own, share } = roundKeys(viewer, data.benchmarkId);
  const keys = data.organizationId === null ? [...own, share] : [`${MEMBER_KEY}${data.organizationId}`];
  return keys.includes(data.key) ? wholePage(benchmarkId, data) : undefined;
}

/** The benchmark's rounds, complete ones first, as `GET /custom-benchmarks/{id}/rounds`. */
export async function fetchCustomBenchmarkRounds(
  benchmarkId: string,
  signal?: AbortSignal,
): Promise<CustomBenchmarkRoundsPage> {
  // The route caps a page at 500 rows; read them all so no score or best goes missing.
  const items: z.infer<typeof roundsPageWireSchema>["items"] = [];
  const failures = new Map<string, number>();
  let total = 0;
  let scoresUpdating = false;
  let scoresStale = false;
  do {
    const offset = items.length;
    const wire = roundsPageWireSchema.parse(
      await fetchCustomBenchmarkJson(
        `/custom-benchmarks/${benchmarkId}/rounds?limit=500${offset ? `&offset=${offset}` : ""}`,
        { signal },
      ),
    );
    total = wire.total;
    scoresUpdating ||= wire.scores_updating;
    scoresStale ||= wire.scores_stale;
    failuresByGroup(wire, failures);
    if (wire.items.length === 0) break;
    items.push(...wire.items);
  } while (items.length < total);
  return roundsPage({ total, items, scores_updating: scoresUpdating, scores_stale: scoresStale }, failures);
}

type RoundsWire = z.infer<typeof roundsPageWireSchema>;

/** A failure repeated across windows counts once. */
function failuresByGroup(wire: RoundsWire, failures = new Map<string, number>()) {
  for (const entry of wire.unattributed_failures) failures.set(entry.group_id, entry.failed_trials);
  return failures;
}

/** Preserve the response order and metrics on both paths. */
function roundsPage(
  wire: Pick<RoundsWire, "items" | "total" | "scores_updating" | "scores_stale">,
  unattributedFailures: Map<string, number>,
): CustomBenchmarkRoundsPage {
  return {
    total: wire.total,
    unattributedFailures,
    scoresUpdating: wire.scores_updating,
    scoresStale: wire.scores_stale,
    items: wire.items.map((item) => ({
      groupId: item.group_id,
      groupSubmittedAt: item.group_submitted_at,
      configuration: leaderboardConfigurationFromWire(item.configuration),
      roundNumber: item.round_number,
      score: item.score,
      bestGrade: item.best_grade,
      taskCount: item.task_count,
      coveredTasks: item.covered_tasks,
      complete: item.complete,
      completedAt: item.completed_at,
      fullMarksTasks: item.full_marks_tasks,
      retainedMetrics: item.retained_metrics,
      costUsd: item.cost_usd,
      costCoveredTasks: item.cost_covered_tasks,
      costPerFullMarksTask: item.cost_per_full_marks_task,
      rewardPerDollar: item.reward_per_dollar,
      inputTokens: item.input_tokens,
      cacheTokens: item.cache_tokens,
      outputTokens: item.output_tokens,
      tokenCoveredTasks: item.token_covered_tasks,
      cacheRatio: item.cache_ratio,
      runtimeSeconds: item.runtime_seconds,
      runtimeCoveredTasks: item.runtime_covered_tasks,
      attemptCount: item.attempt_count,
      retryRate: item.retry_rate,
      timeoutTrials: item.timeout_trials,
      timeoutRate: item.timeout_rate,
      errorTrials: item.error_trials,
      errorRate: item.error_rate,
    })),
  };
}
