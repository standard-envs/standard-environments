import { z } from "zod";
import { displayModelName } from "@/lib/self-hosted";

const nonNegative = z.number().finite().nonnegative().nullable();
const nonNegativeInt = z.number().int().nonnegative();

const measurement = z.object({
  // Review finding (PR 1175, signed reward dimensions) does not apply: rewards run from 0 to 1
  // and grader counts from 0.
  value: nonNegative,
  source: z.string(),
  covered: nonNegativeInt,
  eligible: nonNegativeInt,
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
      cache_write_tokens: nonNegative.optional(), reasoning_tokens: nonNegative.optional(),
      ttft_ms: nonNegative.optional(), duration_ms: nonNegative.optional(),
      tool_duration_ms: nonNegative.optional(), tool_errors: nonNegativeInt.nullable().optional(),
      compaction: z.boolean().nullable().optional(), cost_source: z.string().nullable().optional(),
      model: z.string().nullable().optional(), at: z.string().nullable().optional(),
    })).optional(),
    trace_metadata: z.object({
      schema_version: z.string(), agent: z.string(), version: z.string().nullable(), model: z.string().nullable(),
      document_type: z.string().nullable().optional(), repo: z.string().nullable().optional(),
      branch: z.string().nullable().optional(), commit: z.string().nullable().optional(),
      sandbox_mode: z.string().nullable().optional(),
    }).optional(),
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
      input_tokens: z.number().nullable(), cached_tokens: z.number().nullable(), output_tokens: z.number().nullable(),
      cache_write_tokens: nonNegative.optional(), reasoning_tokens: nonNegative.optional(), cost_usd: z.number().nullable(),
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
      // A failure's recorded kind, and whose it was: the agent's, the grader's or the platform's (`system`);
      // null on a failed execution means no failed attempt was recorded (a void or unscored trial).
      failure_kind: z.string().nullable().optional(), failure_class: z.enum(["system", "grader", "agent"]).nullable().optional(),
      /** A regrade's root trial: the original review this execution re-judged. */
      graded_trial_of: z.string().nullable().optional(),
      /** `additional`: another judge's grading of that trial, never the counted grade. */
      grading_purpose: z.enum(["replace", "additional"]).nullable().optional(),
      /** Its place in the boards' order of a task's repeats, among the trials read together; absent when the API sent no order. */
      sample_place: z.number().optional(),
      /** The trial set it was read with, such as a board row: places compare only within one. */
      sample_list: z.string().optional(),
      /** ATIF v2.0 environment and VCS metadata when recorded; absent on v1 trials. */
      repo: z.string().nullable().optional(),
      branch: z.string().nullable().optional(),
      commit: z.string().nullable().optional(),
      sandbox_mode: z.string().nullable().optional(),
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
    /** The task's pass verdict beside the mean `reward` (TrialRead.solved); absent in older reports. */
    solved: z.boolean().nullable().optional(),
    trace_error: z.string().optional(),
    /** Whether this trace's read failed (true) or was answered (false); absent when it was never read. */
    trace_failed: z.boolean().optional(),
    trace_status: z.enum(["available", "unavailable"]),
    metrics: z.record(z.string(), measurement),
    tools: z.record(z.string(), nonNegativeInt),
    /** Tool calls with code-mode wrappers unwrapped; `tools` keeps the recorded call objects (the version-1 unit). */
    inner_tools: z.record(z.string(), nonNegativeInt).optional(),
    commands: z.record(z.string(), nonNegativeInt).optional(),
    /** Canonical ATIF v2.0 action counts and distinct action types; absent on v1 traces. */
    action_counts: z.record(z.string(), nonNegativeInt).optional(),
    action_types: z.array(z.string()).optional(),
    /** Recorded tool/shell exit code counts keyed by exit code string; absent on v1 traces. */
    exit_codes: z.record(z.string(), nonNegativeInt).optional(),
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

/** Sort object fields recursively; array order remains part of the recorded configuration. */
function canonicalConfiguration(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(canonicalConfiguration);
  if (value !== null && typeof value === "object") return Object.fromEntries(Object.entries(value).sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0).map(([key, item]) => [key, canonicalConfiguration(item)]));
  return value;
}

/** "model · harness@version · effort" for a configuration key's fields; the requested version first, then what the agent reported.
 *  *effort* is the level to print when the key's own `reasoning_effort` is only the request. */
export function configurationName(c: Record<string, unknown>, effort?: string): string {
  return `${displayModelName(c.model) ?? "Unresolved model"} · ${c.harness ?? "Unknown harness"}@${c.harness_version ?? c.reported_agent_version ?? c.agent_version ?? "unknown version"} · ${effort ?? c.reasoning_effort ?? "unknown effort"}`;
}

/** Key on the requested target so a failed launch slot and its scored trials share one configuration; saved rows without it keep their recorded fields. */
export function configurationKey(e: ExecutionMetrics): string {
  if (e.comparison) return JSON.stringify(canonicalConfiguration(e.comparison));
  if (e.requested) return JSON.stringify(canonicalConfiguration(e.requested));
  // A row with no requested target (saved metrics.json, or a job packing several targets) keys on every
  // recorded field, reported ones included, so it never shares a key with a requested-target row of the
  // same target. Renaming it to the requested shape would drop the reported split saved rows rely on;
  // that grouping change is the principal's call.
  const configuration = Object.fromEntries(Object.entries(e.configuration).filter(([key]) => key !== "task_digest" && key !== "effective_reasoning_effort"));
  return JSON.stringify(canonicalConfiguration({ harness: e.harness, model: e.model, ...configuration }));
}

/** One execution's value for `key` only when complete; a partial sum (some steps unrecorded) would undercount. */
export function completeValue(e: ExecutionMetrics, key: string): number | null {
  const m = e.metrics[key];
  return m?.value != null && m.covered === m.eligible ? m.value : null;
}

/** Quantile `q` by linear interpolation between sorted values; empty input is unknown. */
export function quantile(values: readonly number[], q: number): number | null {
  if (!values.length) return null;
  const sorted = [...values].sort((a, b) => a - b), i = (sorted.length - 1) * q, lo = Math.floor(i);
  return sorted[lo] + (sorted[Math.ceil(i)] - sorted[lo]) * (i - lo);
}
