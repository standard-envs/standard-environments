import { z } from "zod";
import { displayModelName } from "@/lib/self-hosted";

const measurement = z.object({
  // Review finding (PR 1175, signed reward dimensions) does not apply: rewards run from 0 to 1
  // and grader counts from 0.
  value: z.number().finite().nonnegative().nullable(),
  source: z.string(),
  covered: z.number().int().nonnegative(),
  eligible: z.number().int().nonnegative(),
});

/** One execution: a run-group slot's trial, a failed launch slot, or a grading of a trial. */
const executionSchema = z.object({
    execution_id: z.string(),
    trial_id: z.string().nullable(),
    /** False only when the snapshot knows this trial has no readable trace source. */
    trace_readable: z.boolean().optional(),
    started_at: z.string().nullable().optional(),
    finished_at: z.string().nullable().optional(),
    trace_steps: z.array(z.object({
      turn: z.number(), input_tokens: z.number().nullable(), output_tokens: z.number().nullable(),
      cached_tokens: z.number().nullable(), cost_usd: z.number().nullable(),
    })).optional(),
    trace_metadata: z.object({ schema_version: z.string(), agent: z.string(), version: z.string().nullable(), model: z.string().nullable() }).optional(),
    criteria: z.array(z.object({ dimension: z.string().nullable().optional(), criterion_id: z.string().nullable().optional(), name: z.string(), score: z.number().nullable(), description: z.string().optional() })).default([]),
    /** The requested target (harness, version, model, provider, effort, judge, lane); it keys the configuration. */
    requested: z.record(z.string(), z.unknown()).optional(),
    /** The comparison row this execution was selected under; it keys the configuration ahead of `requested`. */
    comparison: z.record(z.string(), z.unknown()).optional(),
    /** Run-group slot position of the execution (task, target, repeat and retry ordinals). */
    lineage: z.object({ run_group_id: z.string(), job_id: z.string(), task_ordinal: z.number().nullish(), target_ordinal: z.number().nullish(), sample_ordinal: z.number().nullish(), attempt_number: z.number().nullish(),
      /** False when a later retry replaced this attempt in its run group slot. */
      is_current: z.boolean().nullish() }).optional(),
    /** Every recorded reward by dimension, including per-step `<step>/<key>` dimensions. */
    rewards: z.record(z.string(), z.number().nullable()).optional(),
    /** Per-step records from Harbor's step results; turns and tool calls come from the step trajectory. */
    steps: z.array(z.object({
      step_name: z.string(), status: z.string(), exception_type: z.string().nullable(),
      input_tokens: z.number().nullable(), cached_tokens: z.number().nullable(), output_tokens: z.number().nullable(), cost_usd: z.number().nullable(),
      agent_seconds: z.number().nullable(), verifier_seconds: z.number().nullable(),
      rewards: z.record(z.string(), z.number()), turns: z.number().nullable().optional(), tool_calls: z.number().nullable().optional(),
    })).optional(),
    /** Every criterion result, errored ones included, with its judge. */
    criterion_results: z.array(z.object({
      dimension: z.string(), criterion_id: z.string(), weight: z.number().nullable(), score: z.number().nullable(), status: z.string(),
      kind: z.string().nullable(), judge_agent: z.string().nullable(), judge_model: z.string().nullable(), attempts: z.number().nullable(),
      description: z.string().nullable(), error: z.string().nullable().optional(),
    })).optional(),
    /** Fields shown beside the measurements that no dashboard metric carries. */
    detail: z.object({
      credential_source: z.string().nullable(), reported_agent: z.string().nullable(), reported_agent_version: z.string().nullable(),
      resolved_model: z.string().nullable(), estimated_cost_usd: z.number().nullable(), estimate_coverage: z.string().nullable(), pricing_basis: z.string().nullable(),
      setup_seconds: z.number().nullable(), agent_setup_seconds: z.number().nullable(), verifier_seconds: z.number().nullable(),
      gateway_requests: z.number().nullable(), gateway_failed_requests: z.number().nullable(), failure_reason: z.string().nullable(),
      // The dimension `reward` was read from (the trial read's reward_dimension): `reward` when the verifier wrote one,
      // otherwise the dimension chosen in its place; null only when nothing scored.
      reward_dimension: z.string().nullable().optional(),
      // A failure's recorded kind, and whether a system kind explains it (`system`) or the agent.
      failure_kind: z.string().nullable().optional(), failure_class: z.enum(["system", "agent"]).nullable().optional(),
      /** A regrade's root trial: the original review this execution re-judged. */
      graded_trial_of: z.string().nullable().optional(),
      /** `additional`: another judge's grading of that trial, never the counted grade. */
      grading_purpose: z.enum(["replace", "additional"]).nullable().optional(),
    }).optional(),
    task_id: z.string(),
    draft_revision_id: z.string().nullable().optional(),
    task_name: z.string().nullable(),
    capability: z.string().nullable(),
    configuration: z.record(z.string(), z.unknown()).default({}),
    harness: z.string().nullable(),
    model: z.string().nullable(),
    outcome: z.string(),
    reward: z.number().finite().nullable(),
    trace_error: z.string().optional(),
    trace_status: z.enum(["available", "unavailable"]),
    metrics: z.record(z.string(), measurement),
    tools: z.record(z.string(), z.number().int().nonnegative()),
    /** Tool calls with code-mode wrappers unwrapped; `tools` keeps the recorded call objects (the version-1 unit). */
    inner_tools: z.record(z.string(), z.number().int().nonnegative()).optional(),
    commands: z.record(z.string(), z.number().int().nonnegative()).optional(),
    findings: z.object({
      weaknesses: z.array(z.string()).optional(),
      strengths: z.array(z.string()).optional(),
      failure_mode: z.string().optional(),
      error_type: z.string().nullable().optional(),
    }).passthrough(),
});

export const metricsReportSchema = z.object({
  schema: z.literal(1),
  extractor_version: z.literal(1),
  scope: z.string(),
  executions: z.array(executionSchema),
  /** Additional judges' gradings of these executions' trials: read by the judge panels and
   *  the export, never by a score, rate or count of executions. */
  gradings: z.array(executionSchema).optional(),
  /** How many of those gradings are still queued or running, so Analyze polls until they land. */
  gradings_active: z.number().int().positive().optional(),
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

/** "model · harness@version · effort" for a configuration key's fields; the requested version first, then what the agent reported. */
export function configurationName(c: Record<string, unknown>): string {
  return `${displayModelName(c.model) ?? "Unresolved model"} · ${c.harness ?? "Unknown harness"}@${c.harness_version ?? c.reported_agent_version ?? c.agent_version ?? "unknown version"} · ${c.reasoning_effort ?? "unknown effort"}`;
}

/** Key on the requested target so a failed launch slot and its scored trials share one configuration; saved rows without it keep their recorded fields. */
export function configurationKey(e: ExecutionMetrics): string {
  if (e.comparison) return JSON.stringify(canonicalConfiguration(e.comparison));
  if (e.requested) return JSON.stringify(canonicalConfiguration(e.requested));
  // A row with no requested target (saved metrics.json, or a job packing several targets) keys on every
  // recorded field, reported ones included, so it never shares a key with a requested-target row of the
  // same target. Renaming it to the requested shape would drop the reported split saved rows rely on;
  // that grouping change is the principal's call.
  const configuration = Object.fromEntries(Object.entries(e.configuration).filter(([key]) => key !== "task_digest"));
  return JSON.stringify(canonicalConfiguration({ harness: e.harness, model: e.model, ...configuration }));
}

/** Average a grader's per-trial dimensions (`reward:*`); resource counters retain subtotal semantics. */
export function metricSummary(executions: readonly ExecutionMetrics[], key: string) {
  const total = metricTotal(executions, key);
  const measured = executions.filter((e) => e.metrics[key]?.value != null).length;
  return { ...total, value: key.startsWith("reward:") && total.value != null ? total.value / measured : total.value };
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
  return [sorted[0], quantile(sorted, .25)!, quantile(sorted, .5)!, quantile(sorted, .75)!, sorted[sorted.length - 1]];
}

/** Quantile `q` by linear interpolation between sorted values; empty input is unknown. */
export function quantile(values: readonly number[], q: number): number | null {
  if (!values.length) return null;
  const sorted = [...values].sort((a, b) => a - b), i = (sorted.length - 1) * q, lo = Math.floor(i);
  return sorted[lo] + (sorted[Math.ceil(i)] - sorted[lo]) * (i - lo);
}
