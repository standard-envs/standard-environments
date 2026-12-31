import { z } from "zod";

/** Stored actor measures from analyze_team.py, shared by the role, seat and step displays. */
export const ACTOR_MEASURES = {
  "Time and speed": {
    ttft_p50_ms_median: ["TTFT p50 (median)", "milliseconds"],
    ttft_p90_ms_median: ["TTFT p90 (median)", "milliseconds"],
    ttft_p50_ms_mean: ["TTFT p50 (mean)", "milliseconds"],
    ttft_p90_ms_mean: ["TTFT p90 (mean)", "milliseconds"],
    ttft_trials: ["Trials with TTFT p50", "integer"],
    wall_seconds_mean: ["Mean wall time", "seconds"],
    wall_seconds_median: ["Median wall time", "seconds"],
    agent_seconds_mean: ["Mean agent time", "seconds"],
    agent_seconds_median: ["Median agent time", "seconds"],
    output_tokens_per_second_mean: ["Mean output speed", "tokens_per_second"],
  },
  "Cost and tokens": {
    cost_usd_mean: ["Mean measured cost", "usd"],
    estimated_cost_usd_mean: ["Mean catalog estimate", "usd"],
    cost_coverage: ["Cost coverage", "percent"],
    cost_usd_total: ["Total measured cost", "usd"],
    estimated_cost_usd_total: ["Total catalog estimate", "usd"],
    known_cost_usd_total: ["Total known cost", "usd"],
    effective_cost_usd_mean: ["Mean measured-or-estimated cost", "usd"],
    effective_cost_usd_total: ["Total measured-or-estimated cost", "usd"],
    cost_share: ["Share of measured-or-estimated seat cost", "percent"],
    cost_priced_trials: ["Trials with measured cost", "integer"],
    estimated_cost_trials: ["Trials with estimated cost", "integer"],
    priced_calls: ["Priced calls", "integer"],
    total_calls: ["Calls counted for cost", "integer"],
    unpriced_requests_total: ["Unpriced requests", "integer"],
    input_tokens_mean: ["Mean input tokens", "tokens"],
    uncached_input_tokens_mean: ["Mean uncached input tokens", "tokens"],
    cached_tokens_mean: ["Mean cache-read tokens", "tokens"],
    cache_write_tokens_mean: ["Mean cache-write tokens", "tokens"],
    output_tokens_mean: ["Mean output tokens", "tokens"],
    reasoning_tokens_mean: ["Mean reasoning tokens", "tokens"],
    cache_hit_rate: ["Cache hit rate", "percent"],
    thinking_share: ["Reasoning token share", "percent"],
  },
  Behaviour: {
    turns_mean: ["Mean turns", "count"],
    llm_calls_mean: ["Mean LLM calls", "count"],
    truncated_turns_mean: ["Mean truncated turns", "count"],
    tool_calls_mean: ["Mean tool calls", "count"],
    tool_errors_mean: ["Mean tool errors", "count"],
    tool_errors_total: ["Total tool errors", "integer"],
    tool_error_rate: ["Tool error rate", "percent"],
    read_edit_ratio: ["Read-to-edit ratio", "ratio"],
    commands_mean: ["Mean commands", "count"],
    skill_calls_mean: ["Mean skill calls", "count"],
    skills_used_mean: ["Mean skills used", "count"],
    mcp_calls_mean: ["Mean MCP calls", "count"],
    mcp_servers_used_mean: ["Mean MCP servers used", "count"],
  },
  "Outcomes and assignment": {
    trials: ["Step trials", "integer"],
    seat_trials: ["Seat trials", "integer"],
    scored_trials: ["Scored trials", "integer"],
    assigned_trials: ["Assigned trials", "integer"],
    assignment_rate: ["Assignment rate", "percent"],
    assignment_count_mean: ["Mean assignments", "count"],
    n_steps_mean: ["Mean steps", "count"],
    team_reward_mean: ["Mean team reward", "fraction"],
    team_reward_when_assigned: ["Team reward when assigned", "fraction"],
    assigned_scored_trials: ["Assigned scored trials", "integer"],
    team_reward_when_unassigned: ["Team reward when unassigned", "fraction"],
    unassigned_scored_trials: ["Unassigned scored trials", "integer"],
    reward_mean: ["Mean step reward", "fraction"],
    reward_trials: ["Scored step trials", "integer"],
    findings_mean: ["Mean step findings", "count"],
  },
} as const;

export type ActorMeasureGroup = keyof typeof ACTOR_MEASURES;
type ActorMeasureKey = { [G in ActorMeasureGroup]: keyof (typeof ACTOR_MEASURES)[G] }[ActorMeasureGroup];

const actorValue = z.number().nullish();
const actorFields = Object.fromEntries(
  Object.values(ACTOR_MEASURES).flatMap((group) => Object.keys(group).map((key) => [key, actorValue])),
) as Record<ActorMeasureKey, typeof actorValue>;
const labels = z.record(z.string(), z.string());
const toolMix = z.record(z.string(), z.number());
const lifecycle = z.object({
  completed: z.number(), unassigned: z.number(), startup_failed: z.number(),
  errored: z.number(), timed_out: z.number(), unknown: z.number(),
});
const actorStats = z.object({ ...actorFields, tool_mix: toolMix.optional(), lifecycle: lifecycle.optional() });
const text = z.string().nullish();

const runtime = z.object({ role: text, labels: labels.optional(), cli: text, model: text, reasoning: text });
export const analyzeTeamSchema = z.object({
  lineup_digest: text, lineup_label: z.string(), launcher: text, outer_harness: text,
  n_seats: z.number(), mixed_lineups: z.boolean().optional(),
  seats: z.record(z.string(), runtime.extend({ harness_version: text, drifted: z.boolean().nullish() })),
});

const count = z.number().int().nonnegative().optional();
const seatScoreFields = {
  seat_score_mean: actorValue,
  seat_scored_count: count,
  seat_used_ungraded_count: count,
  seat_not_used_count: count,
  seat_unknown_count: count,
  seat_conflict_count: count,
};
const actorStep = actorStats.extend({ step: z.string(), trials: z.number(), is_other: z.literal(true).optional() });
const callCounts = z.record(z.string(), z.number());
const otherCalls = z.object({ other_count: z.number(), other_calls: z.number() });
const seatStats = actorStats.extend({
  ...seatScoreFields,
  config: z.string(), seat_name: z.string(), role: text, labels: labels.optional(), drifted: z.boolean().nullable(),
  planned_cli: text, observed_cli: text, planned_model: text, observed_model: text,
  planned_reasoning: text, observed_reasoning: text,
  steps: z.array(actorStep).optional(),
  skill_names: callCounts.optional(), skill_names_other: otherCalls.optional(),
  mcp_servers: callCounts.optional(), mcp_servers_other: otherCalls.optional(),
});
const appearance = actorStats.extend({ ...seatScoreFields, ...runtime.shape, lineups: z.number(), seat_instances: z.number() });

export const MATCH_MEASURES = {
  reward: ["Team reward", "fraction"], cost_usd: ["Measured team cost", "usd"], wall_seconds: ["Team wall time", "seconds"],
} as const;
const matchMetric = z.object({ shared_tasks: z.number(), mean_a: z.number(), mean_b: z.number(), delta: z.number() });
const match = z.object({
  config_a: z.string(), config_b: z.string(), seat_name: z.string(), fixed_seats: z.number(),
  metrics: z.partialRecord(z.enum(Object.keys(MATCH_MEASURES) as (keyof typeof MATCH_MEASURES)[]), matchMetric),
});

export const SEAT_TASK_MEASURES = {
  cost_usd: ["Measured cost", "usd"], estimated_cost_usd: ["Catalog estimate", "usd"],
  input_tokens: ["Input tokens", "tokens"], output_tokens: ["Output tokens", "tokens"],
  agent_seconds: ["Agent time", "seconds"], ttft_p50_ms: ["TTFT p50", "milliseconds"],
  tool_calls: ["Tool calls", "count"], assigned_rate: ["Assignment rate", "percent"],
  seat_score: ["Seat score", "fraction"],
} as const;
const vector = z.array(z.number().nullable());
const countVector = z.array(z.number().int().nonnegative());
const seatTaskScoreCoverage = z.object({
  scored: countVector,
  used_ungraded: countVector,
  not_used: countVector,
  unknown: countVector,
  conflict: countVector,
});
const seatTaskValues = z.object({
  task_indices: z.array(z.number().int().nonnegative()).optional(),
  mean: z.record(z.string(), vector), n: vector,
  seat_score: seatTaskScoreCoverage.optional(),
});

const workflowStep = actorStep.extend({
  config: z.string(), dimensions: z.record(z.string(), z.object({ mean: z.number(), n: z.number() })).optional(),
});

/** Optional Analytics document sections from whole REST or verified Zero parts. */
export const teamSections = z.object({
  team_seats: z.array(seatStats).optional(),
  team_roles: z.object({ appearances: z.array(appearance), matched_substitutions: z.array(match).optional() }).optional(),
  team_seat_tasks: z.array(z.object({ config: z.string(), tasks: z.array(z.string()), seats: z.record(z.string(), seatTaskValues) })).optional(),
  workflow_steps: z.array(workflowStep).optional(),
});

export type AnalyzeTeam = z.infer<typeof analyzeTeamSchema>;
export type ActorStats = z.infer<typeof actorStats>;
export type TeamAppearance = z.infer<typeof appearance>;
export type TeamMatch = z.infer<typeof match>;
export type TeamSeat = z.infer<typeof seatStats>;
export type SeatTaskValues = z.infer<typeof seatTaskValues>;

/** Additive seat-score rollup fields carried on seats, roles, and per-task rows. */
export interface SeatScoreFields {
  seat_score_mean?: number | null;
  seat_scored_count?: number;
  seat_used_ungraded_count?: number;
  seat_not_used_count?: number;
  seat_unknown_count?: number;
  seat_conflict_count?: number;
}

export type SeatScoreDisplayKind = "scored" | "not_used" | "ungraded";

export interface SeatScoreDisplay {
  kind: SeatScoreDisplayKind;
  score: number | null;
  gradedCount: number;
  usedUngradedCount: number;
  notUsedCount: number;
  unknownCount: number;
  conflictCount: number;
}

/** Mirror `seat_grade_resolution.classify_seat_score_aggregate` for Analyze UI cells. */
export function classifySeatScoreAggregate(fields: SeatScoreFields): SeatScoreDisplay {
  const gradedCount = Math.max(Math.trunc(fields.seat_scored_count ?? 0), 0);
  const usedUngradedCount = Math.max(Math.trunc(fields.seat_used_ungraded_count ?? 0), 0);
  const notUsedCount = Math.max(Math.trunc(fields.seat_not_used_count ?? 0), 0);
  const unknownCount = Math.max(Math.trunc(fields.seat_unknown_count ?? 0), 0);
  const conflictCount = Math.max(Math.trunc(fields.seat_conflict_count ?? 0), 0);
  const raw = fields.seat_score_mean;
  const mean = typeof raw === "number" && Number.isFinite(raw) ? raw : null;
  if (gradedCount > 0 && mean !== null) {
    return { kind: "scored", score: mean, gradedCount, usedUngradedCount, notUsedCount, unknownCount, conflictCount };
  }
  if (gradedCount === 0 && usedUngradedCount === 0 && unknownCount === 0 && conflictCount === 0 && notUsedCount > 0) {
    return { kind: "not_used", score: null, gradedCount: 0, usedUngradedCount: 0, notUsedCount, unknownCount: 0, conflictCount: 0 };
  }
  return { kind: "ungraded", score: null, gradedCount, usedUngradedCount, notUsedCount, unknownCount, conflictCount };
}
