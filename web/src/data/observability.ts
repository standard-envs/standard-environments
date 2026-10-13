import { z } from "zod";
import { JUDGE_RATES } from "./judge-metrics";

const measurement = z.object({
  value: z.number().finite().nonnegative().nullable(),
  source: z.string(),
  covered: z.number().int().nonnegative(),
  eligible: z.number().int().nonnegative(),
});

export const metricsReportSchema = z.object({
  schema: z.literal(1),
  extractor_version: z.literal(1),
  scope: z.string(),
  executions: z.array(z.object({
    execution_id: z.string(),
    trial_id: z.string().nullable(),
    started_at: z.string().nullable().optional(),
    finished_at: z.string().nullable().optional(),
    trace_steps: z.array(z.object({
      turn: z.number(), input_tokens: z.number().nullable(), output_tokens: z.number().nullable(),
      cached_tokens: z.number().nullable(), cost_usd: z.number().nullable(),
    })).optional(),
    trace_metadata: z.object({ schema_version: z.string(), agent: z.string(), version: z.string().nullable(), model: z.string().nullable() }).optional(),
    criteria: z.array(z.object({ dimension: z.string().nullable().optional(), criterion_id: z.string().nullable().optional(), name: z.string(), score: z.number().nullable(), description: z.string().optional() })).default([]),
    task_id: z.string(),
    draft_revision_id: z.string().nullable().optional(),
    task_name: z.string().nullable(),
    capability: z.string().nullable(),
    configuration: z.record(z.string(), z.unknown()).default({}),
    harness: z.string().nullable(),
    model: z.string().nullable(),
    outcome: z.string(),
    reward: z.number().finite().nullable(),
    trace_status: z.enum(["available", "unavailable"]),
    metrics: z.record(z.string(), measurement),
    tools: z.record(z.string(), z.number().int().nonnegative()),
    commands: z.record(z.string(), z.number().int().nonnegative()).optional(),
    findings: z.object({
      weaknesses: z.array(z.string()).optional(),
      strengths: z.array(z.string()).optional(),
      failure_mode: z.string().optional(),
      error_type: z.string().nullable().optional(),
    }).passthrough(),
  })),
});

export type MetricsReport = z.infer<typeof metricsReportSchema>;
export type ExecutionMetrics = MetricsReport["executions"][number];

/** A measured subtotal and its execution-level completeness, without zero-filling gaps. */
export function metricTotal(executions: readonly ExecutionMetrics[], key: string) {
  const measured = executions.map((e) => e.metrics[key]).filter((m) => m?.value != null);
  return {
    value: measured.length ? measured.reduce((total, m) => total + m.value!, 0) : null,
    covered: measured.filter((m) => m.covered === m.eligible).length,
    eligible: executions.length,
  };
}

/** Gauges such as peak context are maximized, never added across executions. */
export function metricMaximum(executions: readonly ExecutionMetrics[], key: string): number | null {
  const values = executions.flatMap((e) => e.metrics[key]?.value != null ? [e.metrics[key].value!] : []);
  return values.length ? Math.max(...values) : null;
}

/** Mean reward of scored attempts only; execution errors remain a separate denominator. */
export function scoredMean(executions: readonly ExecutionMetrics[]): number | null {
  const scores = executions.filter((e) => e.outcome === "scored" && e.reward != null);
  return scores.length ? scores.reduce((sum, e) => sum + e.reward!, 0) / scores.length : null;
}

/** Match immutable task IDs and their recorded draft lineage, averaging scored repeats. */
export function matchedTasks(baseline: readonly ExecutionMetrics[], candidate: readonly ExecutionMetrics[]) {
  const ids = [...new Set(baseline.map((e) => e.task_id))];
  return ids.flatMap((taskId) => {
    const before = baseline.filter((e) => e.task_id === taskId && e.outcome === "scored" && e.reward != null);
    const after = candidate.filter((e) => e.task_id === taskId && e.outcome === "scored" && e.reward != null);
    const a = scoredMean(before), b = scoredMean(after);
    const draftChanged = JSON.stringify([...new Set(before.map((e) => e.draft_revision_id || "committed"))].sort()) !== JSON.stringify([...new Set(after.map((e) => e.draft_revision_id || "committed"))].sort());
    return a == null || b == null ? [] : [{ taskId, name: before[0].task_name ?? taskId, capability: before[0].capability, before: a, after: b, delta: b - a, ...(draftChanged ? { draftChanged: true } : {}) }];
  }).sort((a, b) => a.delta - b.delta);
}

/** Sort object fields recursively; array order remains part of the recorded configuration. */
function canonicalConfiguration(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(canonicalConfiguration);
  if (value !== null && typeof value === "object") return Object.fromEntries(Object.entries(value).sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0).map(([key, item]) => [key, canonicalConfiguration(item)]));
  return value;
}

/** Keep model and harness revisions distinct while leaving task digests to the task matcher. */
export function configurationKey(e: ExecutionMetrics): string {
  const configuration = Object.fromEntries(Object.entries(e.configuration).filter(([key]) => key !== "task_digest"));
  return JSON.stringify(canonicalConfiguration({ harness: e.harness, model: e.model, ...configuration }));
}

/** Sum input and output only on the same attempts; never combine different coverage cohorts. */
export function totalTokens(executions: readonly ExecutionMetrics[]) {
  const rows = executions.filter((e) => e.metrics.input_tokens?.value != null && e.metrics.output_tokens?.value != null);
  return { value: rows.length ? rows.reduce((sum, e) => sum + e.metrics.input_tokens.value! + e.metrics.output_tokens.value!, 0) : null,
    covered: rows.filter((e) => [e.metrics.input_tokens, e.metrics.output_tokens].every((m) => m.covered === m.eligible)).length,
    eligible: executions.length };
}

/** Average per-trial quality rates; resource counters retain subtotal semantics. */
export function metricSummary(executions: readonly ExecutionMetrics[], key: string) {
  const total = metricTotal(executions, key);
  const measured = executions.filter((e) => e.metrics[key]?.value != null).length;
  return { ...total, value: key in JUDGE_RATES && total.value != null ? total.value / measured : total.value };
}

/** One execution's value for `key` only when complete; a partial sum (some steps unrecorded) would undercount. */
export function completeValue(e: ExecutionMetrics, key: string): number | null {
  const m = e.metrics[key];
  return m?.value != null && m.covered === m.eligible ? m.value : null;
}

/** Per-execution mean over complete measurements, with the complete count as coverage. */
export function metricMean(executions: readonly ExecutionMetrics[], key: string) {
  const values = executions.flatMap((e) => { const v = completeValue(e, key); return v == null ? [] : [v]; });
  return { value: values.length ? values.reduce((a, b) => a + b, 0) / values.length : null, covered: values.length, eligible: executions.length };
}

/** One execution's total tokens, only when both input and output are complete. */
export function executionTokens(e: ExecutionMetrics): number | null {
  const input = completeValue(e, "input_tokens"), output = completeValue(e, "output_tokens");
  return input != null && output != null ? input + output : null;
}

/** Complete input and cached counts that agree: cached within input, which already includes it. */
function cachedSplit(e: ExecutionMetrics): { input: number; cached: number } | null {
  const input = completeValue(e, "input_tokens"), cached = completeValue(e, "cached_tokens");
  return input != null && cached != null && cached <= input ? { input, cached } : null;
}

/** Mean token mix per execution; cached input is split out only when every counted execution reports it. */
export function tokenMix(executions: readonly ExecutionMetrics[]) {
  const cohort = executions.flatMap((e) => { const total = executionTokens(e); return total == null ? [] : [{ e, total, split: cachedSplit(e) }]; });
  /** Mean of a per-execution value over the cohort. */
  const mean = (read: (row: (typeof cohort)[number]) => number) => cohort.length ? cohort.reduce((sum, row) => sum + read(row), 0) / cohort.length : null;
  const split = cohort.every((row) => row.split);
  return {
    uncachedInput: split ? mean((row) => row.split!.input - row.split!.cached) : null,
    cachedInput: split ? mean((row) => row.split!.cached) : null,
    input: mean((row) => completeValue(row.e, "input_tokens")!), output: mean((row) => completeValue(row.e, "output_tokens")!),
    total: mean((row) => row.total), covered: cohort.length, eligible: executions.length,
  };
}

/** Cached share of input, pooled over executions with complete, consistent counts. */
export function cacheHitRate(executions: readonly ExecutionMetrics[]) {
  const rows = executions.flatMap((e) => { const split = cachedSplit(e); return split ? [split] : []; });
  const input = rows.reduce((sum, r) => sum + r.input, 0);
  return { value: input ? rows.reduce((sum, r) => sum + r.cached, 0) / input : null, covered: rows.length, eligible: executions.length };
}

/** Mean agent turns per execution, counted from readable primary traces. */
export function meanTurns(executions: readonly ExecutionMetrics[]) {
  const turns = executions.flatMap((e) => e.trace_steps ? [e.trace_steps.length] : []);
  return { value: turns.length ? turns.reduce((a, b) => a + b, 0) / turns.length : null, covered: turns.length, eligible: executions.length };
}

/** Minimum, quartiles and maximum by linear interpolation; empty input is unknown. */
export function fiveNumber(values: readonly number[]): [number, number, number, number, number] | null {
  if (!values.length) return null;
  const sorted = [...values].sort((a, b) => a - b);
  /** Interpolated quantile of the sorted values. */
  const at = (q: number) => { const i = (sorted.length - 1) * q, lo = Math.floor(i); return sorted[lo] + (sorted[Math.ceil(i)] - sorted[lo]) * (i - lo); };
  return [sorted[0], at(.25), at(.5), at(.75), sorted[sorted.length - 1]];
}
