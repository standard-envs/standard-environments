import { z } from "zod";

export const retainedMetricsSchema = z.object({
  total_trajectories: z.number().int().nonnegative(),
  observed_trajectories: z.number().int().nonnegative(),
  known_prompt_tokens: z.number().nullable().default(null),
  prompt_tokens_covered_trajectories: z.number().int().default(0),
  known_completion_tokens: z.number().nullable().default(null),
  completion_tokens_covered_trajectories: z.number().int().default(0),
  known_cost_usd: z.number().nullable().default(null),
  cost_usd_covered_trajectories: z.number().int().default(0),
  estimated_cost_usd: z.number().nullable().default(null),
  estimated_trajectories: z.number().int().default(0),
  pricing_basis: z.string().nullable().default(null),
});

export type RetainedMetrics = z.infer<typeof retainedMetricsSchema>;

/** Label estimates and known subtotals with their original trajectory coverage. */
export function retainedCostLabel(cost: number | null, metrics?: RetainedMetrics | null, missing = "Not recorded"): string {
  if (cost !== null && (!metrics || metrics.cost_usd_covered_trajectories === metrics.total_trajectories || metrics.estimated_cost_usd === null)) {
    return `$${cost.toFixed(2)}`;
  }
  if (metrics?.estimated_cost_usd != null) {
    const partial = metrics.estimated_trajectories < metrics.total_trajectories;
    return `$${metrics.estimated_cost_usd.toFixed(4)} estimated${partial ? " · partial" : ""} (${metrics.estimated_trajectories}/${metrics.total_trajectories} trajectories)`;
  }
  if (metrics?.known_cost_usd != null) {
    return `$${metrics.known_cost_usd.toFixed(4)} recorded · partial (${metrics.cost_usd_covered_trajectories}/${metrics.total_trajectories} trajectories)`;
  }
  return metrics?.pricing_basis?.startsWith("No matching") ? `${missing} · pricing unavailable` : missing;
}

/** Show a known token subtotal with coverage when a complete total is absent. */
export function retainedTokenLabel(total: number | null, metrics: RetainedMetrics | null | undefined, kind: "prompt" | "completion"): string {
  if (total !== null) return total.toLocaleString();
  const known = kind === "prompt" ? metrics?.known_prompt_tokens : metrics?.known_completion_tokens;
  const covered = kind === "prompt" ? metrics?.prompt_tokens_covered_trajectories : metrics?.completion_tokens_covered_trajectories;
  return known == null ? "—" : `${known.toLocaleString()} · partial (${covered}/${metrics?.total_trajectories} trajectories)`;
}
