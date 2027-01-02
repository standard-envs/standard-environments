import { z } from "zod";
import type { WorkflowMetrics } from "@/data/workflow-runs-client";
import { formatDuration, formatUsd } from "@/lib/utils";
import type { GatewayCostSummary, RetainedMetrics } from "@/contracts";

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
  known_cache_write_tokens: z.number().nullable().optional(),
  cache_write_tokens_covered_trajectories: z.number().int().optional(),
  known_reasoning_tokens: z.number().nullable().optional(),
  reasoning_tokens_covered_trajectories: z.number().int().optional(),
});

/** Accept recorded totals only when their scope or retained coverage establishes authority. */
function hasRecordedCost(cost: number | null, metrics?: RetainedMetrics | null): cost is number {
  return cost !== null && (!metrics || metrics.recorded_cost_scope === "job" || (metrics.cost_usd_covered_trajectories === metrics.total_trajectories && !metrics.missing_trajectory_inventory));
}

/** Format recorded costs with enough precision to show positive sub-cent values. */
export function formatRecordedCost(cost: number): string {
  return cost > 0 ? formatUsd(cost) : "$0.00";
}

/** A measured total, with incomplete coverage distinguished from unknown and zero. */
export function formatMeasuredUsage(
  value: number,
  known: number,
  calls: number,
  money = false,
  formatMoney: (amount: number) => string = formatRecordedCost,
): string {
  if (known === 0) return "Unknown";
  const shown = money ? formatMoney(value) : value.toLocaleString();
  return known < calls ? `${shown} known (${known}/${calls} calls)` : shown;
}

/** Format a matched gateway cost, returning null when no call has a known price. */
export function formatWorkflowGatewayCost(
  cost: GatewayCostSummary | null | undefined,
): string | null {
  if (!cost || cost.cost_usd === null || cost.cost_usd_known === 0) return null;
  return formatMeasuredUsage(cost.cost_usd, cost.cost_usd_known, cost.call_count, true);
}

/** Format a workflow estimated cost with partial session coverage when only a subset is priced. */
export function formatWorkflowEstimatedCost(
  cost: number | null,
  pricedSessions?: number | null,
  totalSessions?: number | null,
): string | null {
  if (cost === null) return null;
  const amount = formatRecordedCost(cost);
  if (
    pricedSessions != null &&
    totalSessions != null &&
    pricedSessions > 0 &&
    pricedSessions < totalSessions
  ) {
    return `${amount} (${pricedSessions} of ${totalSessions} sessions priced)`;
  }
  return amount;
}

/** Build the cost segments for a workflow run row or header without adding figures. */
export function formatWorkflowRunCostParts(run: {
  readonly estimated_cost_usd: number | null;
  readonly priced_sessions?: number | null;
  readonly total_sessions?: number | null;
  readonly session_count?: number;
  readonly gateway_cost?:
    | (GatewayCostSummary & { readonly unmatched_estimated_cost_usd: number | null })
    | null;
}): string[] {
  const gateway = formatWorkflowGatewayCost(run.gateway_cost);
  if (gateway !== null && run.gateway_cost) {
    const parts = [gateway];
    if (run.gateway_cost.unmatched_estimated_cost_usd !== null) {
      parts.push(`estimated ${formatRecordedCost(run.gateway_cost.unmatched_estimated_cost_usd)}`);
    }
    return parts;
  }
  const estimated = formatWorkflowEstimatedCost(
    run.estimated_cost_usd,
    run.priced_sessions,
    run.total_sessions ?? run.session_count,
  );
  return estimated !== null ? [`estimated ${estimated}`] : [];
}

/** Format a time span from start to end via `formatDuration`; null when invalid or negative. */
export function formatWorkflowTimeSpan(startedAt: string, endedAt: string): string | null {
  const start = Date.parse(startedAt);
  const end = Date.parse(endedAt);
  if (Number.isNaN(start) || Number.isNaN(end) || end < start) return null;
  return formatDuration(end - start);
}

/** Format run length from start to end (or last event when open); null when invalid or negative. */
export function formatWorkflowRunDuration(run: {
  readonly started_at: string;
  readonly ended_at: string | null;
  readonly last_event_at: string;
}): string | null {
  return formatWorkflowTimeSpan(run.started_at, run.ended_at ?? run.last_event_at);
}

const WORKFLOW_PERCENT = new Intl.NumberFormat("en-US", {
  style: "percent",
  maximumFractionDigits: 1,
});

/** Format a nonnegative workflow metric count using a fixed US locale. */
function formatWorkflowCount(value: number): string {
  return value.toLocaleString("en-US");
}

/** Format summed net tokens from live session metrics, or null when unavailable. */
export function formatWorkflowNetTokens(
  metrics: WorkflowMetrics | null | undefined,
): string | null {
  const value = metrics?.measures.net_tokens?.value;
  return value === null || value === undefined ? null : formatWorkflowCount(value);
}

/** Format cache hit rate from live session metrics, or null when unavailable. */
export function formatWorkflowCacheHitRate(
  metrics: WorkflowMetrics | null | undefined,
): string | null {
  const value = metrics?.measures.cache_hit_rate?.value;
  return value === null || value === undefined ? null : WORKFLOW_PERCENT.format(value);
}

/** Format model call count from live session metrics, or null when unavailable. */
export function formatWorkflowModelCalls(
  metrics: WorkflowMetrics | null | undefined,
): string | null {
  const value = metrics?.measures.model_calls?.value;
  return value === null || value === undefined ? null : formatWorkflowCount(value);
}

/** Classify tool call and error coverage once for both table cells and the run header. */
function workflowToolCounts(metrics: WorkflowMetrics | null | undefined) {
  const calls = metrics?.measures.tool_calls?.value;
  if (calls === null || calls === undefined) return null;
  if (calls === 0) return { kind: "zero" as const, calls: 0 };
  const errors = metrics?.measures.tool_errors;
  if (!errors || errors.value === null || errors.value === undefined) {
    return { kind: "unknown" as const, calls };
  }
  return {
    kind: errors.covered < errors.eligible ? ("partial" as const) : ("full" as const),
    calls,
    errors: errors.value,
    covered: errors.covered,
    eligible: errors.eligible,
  };
}

/** Format table-cell tool calls and errors, preserving unknown and partial coverage. */
export function formatWorkflowToolsSummary(
  metrics: WorkflowMetrics | null | undefined,
): string | null {
  const tools = workflowToolCounts(metrics);
  if (!tools) return null;
  if (tools.kind === "zero") return "0";
  if (tools.kind === "unknown") return `${formatWorkflowCount(tools.calls)} / —`;
  const base = `${formatWorkflowCount(tools.calls)} / ${formatWorkflowCount(tools.errors)}`;
  return tools.kind === "partial"
    ? `${base} (${formatWorkflowCount(tools.covered)}/${formatWorkflowCount(tools.eligible)})`
    : base;
}

/** Neutral hover detail when usage records are fewer than model calls (e.g. split Claude replies). */
export function formatWorkflowUsageCoverageTitle(
  metrics: WorkflowMetrics | null | undefined,
  key: "net_tokens" | "cache_hit_rate",
): string | undefined {
  const measure = metrics?.measures[key];
  if (
    !measure ||
    measure.value === null ||
    measure.value === undefined ||
    measure.covered <= 0 ||
    measure.covered >= measure.eligible
  ) {
    return undefined;
  }
  const records = measure.covered === 1 ? "usage record" : "usage records";
  const calls = measure.eligible === 1 ? "model call" : "model calls";
  return `Based on ${formatWorkflowCount(measure.covered)} ${records} across ${formatWorkflowCount(measure.eligible)} ${calls}`;
}

/** Hover detail when only a subset of tool calls reported error status. */
export function formatWorkflowToolErrorCoverageTitle(
  metrics: WorkflowMetrics | null | undefined,
): string | undefined {
  const errors = metrics?.measures.tool_errors;
  if (
    !errors ||
    errors.value === null ||
    errors.value === undefined ||
    errors.covered <= 0 ||
    errors.covered >= errors.eligible
  ) {
    return undefined;
  }
  const calls = errors.eligible === 1 ? "tool call" : "tool calls";
  return `${formatWorkflowCount(errors.covered)} of ${formatWorkflowCount(errors.eligible)} ${calls} reported error status`;
}

/** One inline run-header metric segment and its optional partial-coverage hover detail. */
export interface WorkflowRunMetricPart {
  readonly text: string;
  readonly title?: string;
}

/** Build the inline run-header metric segments from stored live session metrics. */
export function formatWorkflowRunMetricParts(
  metrics: WorkflowMetrics | null | undefined,
): WorkflowRunMetricPart[] {
  if (!metrics) return [];
  const parts: WorkflowRunMetricPart[] = [];
  const net = formatWorkflowNetTokens(metrics);
  if (net !== null) {
    const title = formatWorkflowUsageCoverageTitle(metrics, "net_tokens");
    parts.push(title !== undefined ? { text: `${net} net tokens`, title } : { text: `${net} net tokens` });
  }
  const hit = formatWorkflowCacheHitRate(metrics);
  if (hit !== null) {
    const title = formatWorkflowUsageCoverageTitle(metrics, "cache_hit_rate");
    parts.push(title !== undefined ? { text: `${hit} cache hit`, title } : { text: `${hit} cache hit` });
  }
  const modelCalls = metrics.measures.model_calls?.value;
  if (modelCalls !== null && modelCalls !== undefined) {
    parts.push({
      text: `${formatWorkflowCount(modelCalls)} ${modelCalls === 1 ? "model call" : "model calls"}`,
    });
  }
  const tools = workflowToolCounts(metrics);
  if (tools) {
    const label = `${formatWorkflowCount(tools.calls)} ${tools.calls === 1 ? "tool" : "tools"}`;
    const title = formatWorkflowToolErrorCoverageTitle(metrics);
    let text = label;
    if (tools.kind === "unknown") {
      text = `${label} (errors —)`;
    } else if (tools.kind !== "zero") {
      const errLabel = `${formatWorkflowCount(tools.errors)} ${tools.errors === 1 ? "error" : "errors"}`;
      text =
        tools.kind === "partial"
          ? `${label} (${errLabel}, ${formatWorkflowCount(tools.covered)}/${formatWorkflowCount(tools.eligible)} checked)`
          : `${label} (${errLabel})`;
    }
    parts.push(title !== undefined ? { text, title } : { text });
  }
  // Review note (STA-1942): partial session coverage mirrors priced_sessions (STA-1928).
  if (metrics.measured_sessions > 0 && metrics.measured_sessions < metrics.total_sessions) {
    parts.push({
      text: `${formatWorkflowCount(metrics.measured_sessions)} of ${formatWorkflowCount(metrics.total_sessions)} sessions measured`,
    });
  }
  return parts;
}

/** Format a retained cost: an estimate prints bare like a recorded total, with optional coverage. */
function formatRetainedCost(
  cost: number | null,
  metrics: RetainedMetrics | null | undefined,
  missing: string,
  includeCoverage: boolean,
): string {
  if (hasRecordedCost(cost, metrics)) {
    return formatRecordedCost(cost);
  }
  if (metrics?.estimated_cost_usd != null) {
    if (!includeCoverage) return `$${metrics.estimated_cost_usd.toFixed(4)}`;
    const partial = metrics.estimated_trajectories < metrics.total_trajectories || metrics.missing_trajectory_inventory;
    return `$${metrics.estimated_cost_usd.toFixed(4)}${partial ? " · partial" : ""}`;
  }
  if (metrics?.known_cost_usd != null) {
    return `$${metrics.known_cost_usd.toFixed(4)} recorded · partial`;
  }
  return missing;
}

/** Label retained costs on run, trial and Run scores views; pricing_basis stays in the
 *  hover title, and includeCoverage=false drops "· partial" on estimates only (#916). */
export function retainedCostLabel(cost: number | null, metrics?: RetainedMetrics | null, missing = "Not recorded", includeCoverage = true): string {
  return formatRetainedCost(cost, metrics, missing, includeCoverage);
}

/** Label retained round costs on leaderboards; pricing_basis stays in the hover title when present. */
export function leaderboardRetainedCostLabel(cost: number | null, metrics?: RetainedMetrics | null, missing = "—"): string {
  return formatRetainedCost(cost, metrics, missing, true);
}

/** Label one team seat's cost, unknown when some of its calls had no price: their sum is not the seat's cost. */
export function seatCostLabel(cost: number | null, unpricedCalls: number | null): string {
  return cost === null || unpricedCalls ? "—" : formatRecordedCost(cost);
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

/** Sum known run costs, an estimate printed bare like a recorded total, keeping partial coverage. */
export function retainedRunCostsLabel(runs: readonly RetainedRunCost[]): string {
  const coveredRuns = runs.map((run) => ({ ...run, costUsd: hasRecordedCost(run.costUsd, run.retainedMetrics) ? run.costUsd : null }));
  const values = coveredRuns.map((run) => run.costUsd ?? run.retainedMetrics?.estimated_cost_usd ?? run.retainedMetrics?.known_cost_usd);
  const known = values.filter((value): value is number => value != null);
  if (!known.length) return "Not recorded";
  const estimated = coveredRuns.some((run) => run.costUsd === null && run.retainedMetrics?.estimated_cost_usd != null);
  const complete = coveredRuns.filter((run, index) => values[index] != null && !hasPartialCostCoverage(run)).length;
  const partial = complete < runs.length;
  const sum = known.reduce((total, value) => total + value, 0);
  // Only a partial sum carries a qualifier; a recorded one says so.
  return `${estimated ? `$${sum.toFixed(4)}` : formatRecordedCost(sum)}${!estimated && partial ? " recorded" : ""}${partial ? " · partial" : ""}`;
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
