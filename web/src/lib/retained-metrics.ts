import { z } from "zod";
import type { RetainedMetrics } from "@/contracts";

export type { RetainedMetrics } from "@/contracts";

export const retainedMetricsSchema: z.ZodType<RetainedMetrics> = z.object({
  total_trajectories: z.number().int().nonnegative(),
  observed_trajectories: z.number().int().nonnegative(),
  missing_trajectory_inventory: z.boolean().optional(),
  known_prompt_tokens: z.number().nullable().default(null),
  prompt_tokens_covered_trajectories: z.number().int().default(0),
  known_cached_tokens: z.number().nullable().default(null),
  cached_tokens_covered_trajectories: z.number().int().default(0),
  known_completion_tokens: z.number().nullable().default(null),
  completion_tokens_covered_trajectories: z.number().int().default(0),
  known_cost_usd: z.number().nullable().default(null),
  cost_usd_covered_trajectories: z.number().int().default(0),
  recorded_cost_scope: z.literal("job").nullable().optional(),
  estimated_cost_usd: z.number().nullable().default(null),
  estimated_trajectories: z.number().int().default(0),
  pricing_basis: z.string().nullable().default(null),
});

/** Accept recorded totals only when their scope or retained coverage establishes authority. */
function hasRecordedCost(cost: number | null, metrics?: RetainedMetrics | null): cost is number {
  return cost !== null && (!metrics || metrics.recorded_cost_scope === "job" || (metrics.cost_usd_covered_trajectories === metrics.total_trajectories && !metrics.missing_trajectory_inventory));
}

/** Format a retained cost with optional coverage and estimated qualifiers. */
function formatRetainedCost(
  cost: number | null,
  metrics: RetainedMetrics | null | undefined,
  missing: string,
  { includeCoverage, includeEstimated }: { includeCoverage: boolean; includeEstimated: boolean },
): string {
  if (hasRecordedCost(cost, metrics)) {
    return `$${cost.toFixed(2)}`;
  }
  if (metrics?.estimated_cost_usd != null) {
    const suffix = includeEstimated ? " estimated" : "";
    if (!includeCoverage) return `$${metrics.estimated_cost_usd.toFixed(4)}${suffix}`;
    const partial = metrics.estimated_trajectories < metrics.total_trajectories || metrics.missing_trajectory_inventory;
    return `$${metrics.estimated_cost_usd.toFixed(4)}${suffix}${partial ? " · partial" : ""}`;
  }
  if (metrics?.known_cost_usd != null) {
    return `$${metrics.known_cost_usd.toFixed(4)} recorded · partial`;
  }
  return metrics?.pricing_basis?.startsWith("No matching") ? `${missing} · pricing unavailable` : missing;
}

/** Label retained costs on run and trial views; includeCoverage=false omits "· partial" (#916) while keeping "estimated". */
export function retainedCostLabel(cost: number | null, metrics?: RetainedMetrics | null, missing = "Not recorded", includeCoverage = true): string {
  return formatRetainedCost(cost, metrics, missing, { includeCoverage, includeEstimated: true });
}

// Review (#2115), shown invalid: Run scores (custom-benchmark-rounds.tsx) and completed-runs-table.tsx are per-run/group
// inspection tables, not leaderboards, and keep "estimated" per custom-benchmarks.md and run-submission.md.
/** Label retained round costs on leaderboards without an "estimated" word; pricing_basis stays in the hover title. */
export function leaderboardRetainedCostLabel(cost: number | null, metrics?: RetainedMetrics | null, missing = "—"): string {
  return formatRetainedCost(cost, metrics, missing, { includeCoverage: true, includeEstimated: false });
}

/** Show a known token subtotal, marked partial, when a complete total is absent. */
export function retainedTokenLabel(total: number | null, metrics: RetainedMetrics | null | undefined, kind: "prompt" | "completion" | "cached"): string {
  if (total !== null) return total.toLocaleString("en-US");
  const known = kind === "cached" ? metrics?.known_cached_tokens : kind === "prompt" ? metrics?.known_prompt_tokens : metrics?.known_completion_tokens;
  return known == null ? "—" : `${known.toLocaleString("en-US")} · partial`;
}

type RetainedRunCost = { costUsd: number | null; retainedMetrics?: RetainedMetrics | null };

/** Identify partial inventory or cost coverage after recorded-cost authority is checked. */
function hasPartialCostCoverage(run: RetainedRunCost): boolean {
  const metrics = run.retainedMetrics;
  if (!metrics) return false;

  const hasRecordedJobCost = run.costUsd !== null && metrics.recorded_cost_scope === "job";
  const hasMissingInventory = Boolean(metrics.missing_trajectory_inventory) && !hasRecordedJobCost;
  const coveredTrajectories = metrics.estimated_cost_usd != null
    ? metrics.estimated_trajectories
    : metrics.cost_usd_covered_trajectories;
  const hasIncompleteCostCoverage = run.costUsd === null && coveredTrajectories < metrics.total_trajectories;
  return hasMissingInventory || hasIncompleteCostCoverage;
}

/** Sum known run costs while preserving missing usage and estimated provenance. */
export function retainedRunCostsLabel(runs: readonly RetainedRunCost[]): string {
  const coveredRuns = runs.map((run) => ({ ...run, costUsd: hasRecordedCost(run.costUsd, run.retainedMetrics) ? run.costUsd : null }));
  const values = coveredRuns.map((run) => run.costUsd ?? run.retainedMetrics?.estimated_cost_usd ?? run.retainedMetrics?.known_cost_usd);
  const known = values.filter((value): value is number => value != null);
  if (!known.length) return "Not recorded";
  const estimated = coveredRuns.some((run) => run.costUsd === null && run.retainedMetrics?.estimated_cost_usd != null);
  const complete = coveredRuns.filter((run, index) => values[index] != null && !hasPartialCostCoverage(run)).length;
  const partial = complete < runs.length;
  const sum = known.reduce((total, value) => total + value, 0);
  // A complete recorded total is shown bare; only estimates and partial sums carry a qualifier.
  return `$${sum.toFixed(estimated ? 4 : 2)}${estimated ? " estimated" : partial ? " recorded" : ""}${partial ? " · partial" : ""}`;
}

/** Sum each job's usage once, preserving missing inventory and category coverage. */
export function retainedRunMetrics(runs: readonly { retainedMetrics?: RetainedMetrics | null }[]): RetainedMetrics | null {
  const metrics = runs.flatMap((run) => run.retainedMetrics ? [run.retainedMetrics] : []);
  if (!metrics.length) return null;
  /** Sum a numeric retained field without turning absent subtotals into observations. */
  const sum = (key: keyof RetainedMetrics) => metrics.reduce((total, value) => total + (typeof value[key] === "number" ? value[key] as number : 0), 0);
  /** Leave a subtotal unknown when no run reported that category. */
  const known = (key: keyof RetainedMetrics) => metrics.some((value) => value[key] != null) ? sum(key) : null;
  return {
    total_trajectories: sum("total_trajectories"),
    observed_trajectories: sum("observed_trajectories"),
    missing_trajectory_inventory: metrics.length !== runs.length || metrics.some((value) => value.missing_trajectory_inventory),
    known_prompt_tokens: known("known_prompt_tokens"),
    prompt_tokens_covered_trajectories: sum("prompt_tokens_covered_trajectories"),
    known_cached_tokens: known("known_cached_tokens"),
    cached_tokens_covered_trajectories: sum("cached_tokens_covered_trajectories"),
    known_completion_tokens: known("known_completion_tokens"),
    completion_tokens_covered_trajectories: sum("completion_tokens_covered_trajectories"),
    known_cost_usd: known("known_cost_usd"),
    cost_usd_covered_trajectories: sum("cost_usd_covered_trajectories"),
    estimated_cost_usd: known("estimated_cost_usd"),
    estimated_trajectories: sum("estimated_trajectories"),
    pricing_basis: [...new Set(metrics.flatMap((value) => value.pricing_basis ? [value.pricing_basis] : []))].join("; ") || null,
  };
}

/** A count is complete only when every expected trajectory supplied that category.
 * Recorded aggregate costs can be known independently of token inventory. */
function completeTokens(covered: number, metrics: RetainedMetrics): boolean {
  return metrics.total_trajectories > 0 && covered === metrics.total_trajectories
    && !metrics.missing_trajectory_inventory;
}

/** Combine retained categories with counter-only jobs without inventing trajectory coverage. */
export function retainedRunTokenCounts(metrics: RetainedMetrics | null | undefined, counters: readonly { retainedMetrics?: RetainedMetrics | null; inputTokens?: number | null; cachedTokens?: number | null; outputTokens?: number | null }[]) {
  const legacy = counters.filter((source) => !source.retainedMetrics);
  const categories = [
    ["Input", "prompt", "inputTokens", metrics?.known_prompt_tokens ?? null, metrics?.prompt_tokens_covered_trajectories ?? 0],
    ["Output", "completion", "outputTokens", metrics?.known_completion_tokens ?? null, metrics?.completion_tokens_covered_trajectories ?? 0],
    ["Cached input", "cached", "cachedTokens", metrics?.known_cached_tokens ?? null, metrics?.cached_tokens_covered_trajectories ?? 0],
  ] as const;
  const counts = categories.map(([label, kind, key, retained, covered]) => {
    const known = legacy.flatMap((source) => source[key] != null ? [source[key]!] : []);
    const value = retained !== null || known.length ? (retained ?? 0) + known.reduce((sum, count) => sum + count, 0) : null;
    const partial = metrics ? !completeTokens(covered, metrics) || legacy.length > 0 : known.length !== legacy.length;
    const text = metrics && known.length
      ? `${value?.toLocaleString("en-US")} · partial`
      : metrics ? retainedTokenLabel(partial ? null : value, metrics, kind)
      : `${value?.toLocaleString("en-US") ?? "—"}${value !== null && partial ? " · partial" : ""}`;
    return { label, value, partial, text };
  });
  return counts;
}
