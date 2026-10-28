import { z } from "zod";
import { fetchCustomBenchmarkJson } from "./custom-benchmarks-client";
import { datasetJson } from "./dataset-client";

const num = z.number().nullable();
const spread = { n: z.number(), median: num, q1: num, q3: num, lo: num, hi: num };

const configurationSchema = z.object({
  key: z.string(), id: z.string(), model: z.string(), provider: z.string().nullable(), harness: z.string(),
  harness_version: z.string().nullable(), effort: z.string().nullable(),
  complete: z.boolean(), rank: z.number().nullable(), tasks: z.number(), task_count: z.number(),
  // What Export writes for the run group: the trials the board counts, and on a custom board each one's run and job.
  trial_ids: z.array(z.string()).optional(), trial_runs: z.record(z.string(), z.tuple([z.string(), z.string()])).optional(),
});
const metricSchema = z.object({
  key: z.string(), label: z.string(), unit: z.string(), direction: z.enum(["higher", "lower", "neutral"]), group: z.string(), method: z.string(),
  // How a run group's task values combine into its `value`, from the metric registry.
  config_aggregate: z.enum(["mean", "median"]),
  // Whether the grader sets the value (verifier time, every Quality row), from the metric registry.
  graded: z.boolean().optional(),
});
const passSchema = z.object({
  pass1: num, ci_low: num.optional(), ci_high: num.optional(), ci_method: z.string().optional(), consistency: num, mixed_share: num,
  k: z.number().optional(), pass_at_k: z.record(z.string(), num).optional(), pass_hat_k: z.record(z.string(), num).optional(),
  retry_gain: num.optional(), luck: num.optional(),
});
const configStatsSchema = z.object({
  n: z.number(), mean: num, se: num, k_min: z.number(), k_max: z.number(), boot_low: num.optional(), boot_high: num.optional(),
  pass: z.record(z.string(), passSchema), cover: z.record(z.string(), num), stable_share: num, cvar20: num,
  run_sd: num.optional(), best_minus_mean: num.optional(), resource_consistency: num.optional(),
  action_consistency: num.optional(), icc: num.optional(), effective_attempts: num.optional(),
});
const statPairSchema = z.object({
  a: z.string(), b: z.string(), n: z.number(), delta: z.number(), ci_low: num, ci_high: num, p_t: num, p_holm: num.optional(),
  p_wilcoxon: num, p_sign: num, mcnemar_a_only: z.number(), mcnemar_b_only: z.number(), p_mcnemar: num, mde: num,
  normalized_gain: num,
});
const omnibusSchema = z.object({
  configs: z.number(), tasks: z.number(), friedman_chi2: num, friedman_df: z.number(), friedman_p: num, kendall_w: num,
  anova_f: num, anova_df: z.tuple([z.number(), z.number()]), anova_p: num, holm_family: z.number(),
});
const lengthBiasSchema = z.object({ spearman: num, p: num, n: z.number(), points: z.array(z.tuple([num, num])) });

/** One stored board, of a custom group or a public dataset, as `analyze_stats` writes it. */
export const boardSchema = z.object({
  group: z.object({ id: z.string(), name: z.string(), partition_id: z.string(), revision: z.string().nullable(), default: z.boolean().optional() }),
  configurations: z.array(configurationSchema),
  metrics: z.array(metricSchema),
  // `task` is the `org/name` key every cell and statistic uses; `name` is what the page shows.
  tasks: z.array(z.object({ task: z.string(), org: z.string().nullable(), name: z.string(), case: z.string().nullable() })),
  cells: z.array(z.object({ config: z.string(), task: z.string(), key: z.string(), mean: z.number(), n: z.number(), lo: num, hi: num, sd: num })),
  configs: z.array(z.object({ config: z.string(), key: z.string(), value: num, mean: num, sd: num, ci_low: num, ci_high: num, attempts: num, ...spread })),
  pairs: z.array(z.object({ key: z.string(), a: z.string(), b: z.string(), delta: num, a_wins: z.number(), b_wins: z.number(), ties: z.number() })),
  outcomes: z.array(z.object({ config: z.string(), outcome_class: z.string(), no_answer: z.boolean(), fclass: z.string().nullable(), trials: z.number() })),
  task_field: z.array(z.object({ key: z.string(), task: z.string(), mean: num, ...spread })),
  frontier: z.array(z.object({ config: z.string(), reward: num, cost: num, wall: num, cost_frontier: z.boolean(), time_frontier: z.boolean(), cost_per_tenth: num })),
  metric_field: z.array(z.object({ key: z.string(), ...spread })),
  repeats: z.array(z.object({ config: z.string(), key: z.string(), mean_task_sd: num, repeated_tasks: z.number(), max_attempts: z.number() })),
  stats: z.object({
    config: z.record(z.string(), configStatsSchema),
    pairs: z.array(statPairSchema),
    omnibus: omnibusSchema.nullable(),
    ranks: z.record(z.string(), z.object({ point: z.number(), low: z.number(), high: z.number(), p_first: z.number() })),
    tiers: z.record(z.string(), z.number()),
    tasks: z.array(z.object({ task: z.string(), field_mean: num, spread: num, discrimination: num, snr: num.optional(), saturated: z.boolean() })),
    task_corr: z.array(z.object({ a: z.string(), b: z.string(), r: num })),
    irt_ability: z.record(z.string(), z.object({ ability: num, se: num })),
    irt_difficulty: z.record(z.string(), z.object({ difficulty: num, se: num })),
    length_bias: lengthBiasSchema.nullable(),
    pass_taus: z.array(z.number()),
    regrades: z.object({ regraded: z.number(), graded: z.number() }),
  }),
});

const agreementSchema = z.object({ n: z.number(), pearson: num, spearman: num, kendall: num, kendall_p: num, mean_abs_gap: num });
/** One benchmark's stored judge pairing, as `judge_agreement` writes it: every two graders of a
    case, each run group's mean on the cases both graded (`config` is the row id), and each case. */
export const judgeSchema = z.object({
  pairs: z.array(z.object({
    a: z.string(), b: z.string(),
    configs: z.array(z.object({ config: z.string(), a: num, b: num })),
    cases: z.array(z.tuple([num, num])),
    config_level: agreementSchema.nullable(),
    case_level: agreementSchema.nullable(),
  })),
});

const responseSchema = z.object({
  computed_at: z.string(), scores_updating: z.boolean(), scores_stale: z.boolean(), board: boardSchema, judge: judgeSchema.nullable(),
});

export type Board = z.infer<typeof boardSchema>;
export type BoardJudge = z.infer<typeof judgeSchema>;
export type BoardRead = z.infer<typeof responseSchema>;
export type BoardMetric = Board["metrics"][number];
export type BoardConfiguration = Board["configurations"][number];

/** Where a stored board lives: one leaderboard group partition of a custom benchmark, or a public
    dataset's community pool, which is one board. */
export type BoardSource =
  | { kind: "custom"; id: string; groupId: string; partitionId: string | null }
  | { kind: "dataset"; id: string };

/** The query key prefix of every stored board of one benchmark or dataset, for reads and their invalidation. */
export const analyzeBoardKey = (userId: string, sourceId: string) => ["analyze-board", userId, sourceId] as const;

/** A source's stored board (a custom group's default partition when none is named) and its judge
    pairing, each kind read through its own API client. */
export async function fetchAnalyzeBoard(source: BoardSource, signal: AbortSignal): Promise<BoardRead> {
  if (source.kind === "dataset") {
    return responseSchema.parse(await datasetJson(`/datasets/${encodeURIComponent(source.id)}/analyze`, signal));
  }
  const params = new URLSearchParams({ group_id: source.groupId });
  if (source.partitionId) params.set("partition_id", source.partitionId);
  return responseSchema.parse(await fetchCustomBenchmarkJson(`/custom-benchmarks/${source.id}/analyze?${params}`, { signal }));
}
