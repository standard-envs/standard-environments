import { z } from "zod";
import { retainedMetricsSchema } from "@/lib/retained-metrics";
import { formatDuration } from "@/lib/utils";

/** One complete round's share of the scored sample's usage; with none complete, each covered task's mean summed. */
export const leaderboardRoundUsageSchema = z.object({
  input_tokens: z.number().nullable(), output_tokens: z.number().nullable(),
  cached_input_tokens: z.number().nullable(), total_tokens: z.number().nullable(),
  cost_usd: z.number().nullable(), completion_seconds: z.number().nullable(),
});

export const leaderboardUsageSchema = z.object({
  scored_attempts: z.number(), rounds: z.number(), per_round: leaderboardRoundUsageSchema.nullable(),
  retained_metrics: retainedMetricsSchema.nullable(),
  input_tokens: z.number().nullable(), input_covered_attempts: z.number(),
  output_tokens: z.number().nullable(), output_covered_attempts: z.number(),
  cached_input_tokens: z.number().nullable(), cached_input_covered_attempts: z.number(),
  total_tokens: z.number().nullable(), total_tokens_covered_attempts: z.number(),
  cost_usd: z.number().nullable(), cost_covered_attempts: z.number(),
  cost_complete_attempts: z.number(), cost_is_estimated: z.boolean(),
  average_agent_seconds: z.number().nullable(), agent_duration_covered_attempts: z.number(),
  total_completion_seconds: z.number().nullable(),
  average_completion_seconds: z.number().nullable(), completion_duration_covered_attempts: z.number(),
});
export type LeaderboardUsage = z.infer<typeof leaderboardUsageSchema>;

/** Label a known subtotal without presenting missing attempts as zero usage. */
export function leaderboardTokenLabel(value: number | null | undefined, covered: number, expected: number): string {
  return value == null ? "Not recorded" : `${Math.round(value).toLocaleString("en-US")}${covered < expected ? " · partial" : ""}`;
}

/** Preserve recorded, estimated and partial provenance; defaults to the per-round cost. */
export function leaderboardCostLabel(usage?: LeaderboardUsage | null, cost = usage?.per_round?.cost_usd): string {
  if (!usage || cost == null) return "Not recorded";
  const partial = usage.cost_complete_attempts < usage.scored_attempts;
  return `$${cost.toFixed(cost >= 0.01 ? 2 : 4)}${usage.cost_is_estimated ? " estimated" : ""}${partial ? " · partial" : ""}`;
}

/** Average only observed execution windows and show incomplete attempt coverage. */
export function leaderboardDurationLabel(seconds: number | null | undefined, covered: number, expected: number): string {
  return seconds == null ? "Not recorded" : `${formatDuration(seconds * 1000)}${covered < expected ? " · partial" : ""}`;
}

/** Label the per-round tokens, completion time and cost cells; with no complete round they sum each covered task's mean, labelled with that coverage. */
export function leaderboardRoundUsageCells(
  row: { completed_rounds: number; covered_tasks: number; task_count: number },
  usage?: LeaderboardUsage | null,
) {
  const missing = row.task_count - row.covered_tasks, tasks = `${row.task_count} ${row.task_count === 1 ? "task" : "tasks"}`;
  if (!row.completed_rounds && usage?.per_round) {
    /** *label* with the coverage it was summed over, unless nothing was recorded. */
    const over = (value: number | null | undefined, label: string) => (value == null ? label : `${label} · over ${row.covered_tasks} of ${tasks}`);
    const round = usage.per_round;
    return {
      title: `No complete round: tokens, completion time and cost sum the means of the ${row.covered_tasks} covered ${row.covered_tasks === 1 ? "task" : "tasks"}; ${missing} of ${tasks} ${missing === 1 ? "has" : "have"} no counted attempt.`,
      tokens: over(round.total_tokens, leaderboardTokenLabel(round.total_tokens, usage.total_tokens_covered_attempts, usage.scored_attempts)),
      duration: over(round.completion_seconds, leaderboardDurationLabel(round.completion_seconds, usage.completion_duration_covered_attempts, usage.scored_attempts)),
      cost: over(round.cost_usd, leaderboardCostLabel(usage)),
    };
  }
  if (!row.completed_rounds) return { title: `No complete round: ${missing} of ${tasks} ${missing === 1 ? "has" : "have"} no counted attempt. Tokens, completion time and cost are means per complete round.`, tokens: "—", duration: "—", cost: "—" };
  return {
    title: leaderboardUsageTitle(usage),
    tokens: usage ? leaderboardTokenLabel(usage.per_round?.total_tokens, usage.total_tokens_covered_attempts, usage.scored_attempts) : "Not recorded",
    duration: usage ? leaderboardDurationLabel(usage.per_round?.completion_seconds, usage.completion_duration_covered_attempts, usage.scored_attempts) : "Not recorded",
    cost: leaderboardCostLabel(usage),
  };
}

/** One line of usage for a row with no complete round, over the tasks it covered; null when nothing was summed. */
export function leaderboardCoveredUsageLine(row: { completed_rounds: number; covered_tasks: number; task_count: number }, usage?: LeaderboardUsage | null): string | null {
  const round = usage?.per_round;
  if (row.completed_rounds || !usage || !round) return null;
  return `tokens ${leaderboardTokenLabel(round.total_tokens, usage.total_tokens_covered_attempts, usage.scored_attempts)} · completion ${leaderboardDurationLabel(round.completion_seconds, usage.completion_duration_covered_attempts, usage.scored_attempts)} · cost ${leaderboardCostLabel(usage)}, over ${row.covered_tasks} of ${row.task_count} ${row.task_count === 1 ? "task" : "tasks"}`;
}

/** Explain denominators, cache inclusion, retry accounting and pricing provenance. */
export function leaderboardUsageTitle(usage?: LeaderboardUsage | null): string {
  if (!usage) return "Usage not recorded";
  return [
    `Tokens, completion time and cost are means per complete round over ${usage.rounds} ${usage.rounds === 1 ? "round" : "rounds"} (${usage.scored_attempts} scored attempts, including underlying agent retries).`,
    `Input: ${usage.input_covered_attempts}/${usage.scored_attempts} complete attempts; output: ${usage.output_covered_attempts}/${usage.scored_attempts}; cached input: ${usage.cached_input_covered_attempts}/${usage.scored_attempts}.`,
    "Total tokens = input + output. Cached input is included in input.",
    `Cost: ${usage.cost_covered_attempts}/${usage.scored_attempts} attempts with known cost; ${usage.cost_complete_attempts}/${usage.scored_attempts} complete.`,
    usage.retained_metrics?.pricing_basis,
    `Agent execution: ${usage.agent_duration_covered_attempts}/${usage.scored_attempts} attempts. Trial completion: ${usage.completion_duration_covered_attempts}/${usage.scored_attempts}.`,
    "Completion time per round sums each scored attempt's measured duration, including setup and grading, divided by rounds. Parallel tasks each contribute their duration. Queue time and earlier retries are excluded.",
  ].filter(Boolean).join(" ");
}
