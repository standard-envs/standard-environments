import { z } from "zod";
import { retainedMetricsSchema } from "@/lib/retained-metrics";
import { formatDuration } from "@/lib/utils";

export const leaderboardUsageSchema = z.object({
  scored_attempts: z.number(),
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
export function leaderboardTokenLabel(value: number | null, covered: number, expected: number): string {
  return value === null ? "Not recorded" : `${value.toLocaleString("en-US")}${covered < expected ? " · partial" : ""}`;
}

/** Preserve recorded, estimated and partial cost provenance in the main label. */
export function leaderboardCostLabel(usage?: LeaderboardUsage | null): string {
  if (usage?.cost_usd == null) return "Not recorded";
  const partial = usage.cost_complete_attempts < usage.scored_attempts;
  return `$${usage.cost_usd.toFixed(usage.cost_usd >= 0.01 ? 2 : 4)}${usage.cost_is_estimated ? " estimated" : ""}${partial ? " · partial" : ""}`;
}

/** Average only observed execution windows and show incomplete attempt coverage. */
export function leaderboardDurationLabel(seconds: number | null, covered: number, expected: number): string {
  return seconds === null ? "Not recorded" : `${formatDuration(seconds * 1000)}${covered < expected ? " · partial" : ""}`;
}

/** Explain denominators, cache inclusion, retry accounting and pricing provenance. */
export function leaderboardUsageTitle(usage?: LeaderboardUsage | null): string {
  if (!usage) return "Usage not recorded";
  return [
    `Usage for ${usage.scored_attempts} scored attempts, including underlying agent retries.`,
    `Input: ${usage.input_covered_attempts}/${usage.scored_attempts} complete attempts; output: ${usage.output_covered_attempts}/${usage.scored_attempts}; cached input: ${usage.cached_input_covered_attempts}/${usage.scored_attempts}.`,
    "Total tokens = input + output. Cached input is included in input.",
    `Cost: ${usage.cost_covered_attempts}/${usage.scored_attempts} attempts with known cost; ${usage.cost_complete_attempts}/${usage.scored_attempts} complete.`,
    usage.retained_metrics?.pricing_basis,
    `Agent execution: ${usage.agent_duration_covered_attempts}/${usage.scored_attempts} attempts. Trial completion: ${usage.completion_duration_covered_attempts}/${usage.scored_attempts}.`,
    "Total completion time sums each scored attempt's measured duration, including setup and grading. Parallel tasks each contribute their duration. Queue time and earlier retries are excluded.",
  ].filter(Boolean).join(" ");
}
