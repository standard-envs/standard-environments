import { judgeMeans, summarize, type Comparison, type ConfigurationSummary, type Difference, type Estimate, type JudgeConsistency, type JudgeMean, type TaskSummary } from "./analysis-stats";
import { completeValue, type ExecutionMetrics, type MetricsReport } from "./observability";
import { configurationLabels } from "./observability-labels";
import { REQUESTED_FIELDS } from "./requested-target";

/** Bumped whenever a column is renamed, removed or changes meaning; adding a column does not change it. */
export const EXPORT_COLUMN_VERSION = 4;

type Cell = string | number | boolean | null | undefined;
/** One output column: its header and how to read it from a row context. A new metric is one more entry. */
interface Column<C> { name: string; read: (row: C) => Cell }
type Step = NonNullable<ExecutionMetrics["steps"]>[number];
type CriterionRow = NonNullable<ExecutionMetrics["criterion_results"]>[number];

/** An ISO-8601 UTC timestamp, or empty when the recorded text is not a date. */
function iso(value: string | null | undefined): string | null {
  const time = value ? Date.parse(value) : NaN;
  return Number.isFinite(time) ? new Date(time).toISOString() : null;
}

/** A complete measurement of the execution; a partial sum stays unknown, as in the dashboard. */
const metric = (key: string) => (e: ExecutionMetrics) => completeValue(e, key);

/** A percentile measurement (TTFT) counts whenever at least one call was timed, matching metric_registry._ttft. */
const percentileMetric = (key: string) => (e: ExecutionMetrics): number | null => {
  const m = e.metrics[key];
  return m?.value != null && m.covered > 0 ? m.value : null;
};

/** Tool error rate from explicit metric or complete tool_errors / covered, matching metric_registry._tool_error_rate. */
function toolErrorRate(e: ExecutionMetrics): number | null {
  const explicit = completeValue(e, "tool_error_rate");
  if (explicit != null) return explicit;
  const errors = completeValue(e, "tool_errors");
  const covered = e.metrics.tool_errors?.covered ?? 0;
  return errors != null && covered > 0 ? errors / covered : null;
}

/** Deterministic key-sorted JSON for a non-empty trace count map; unavailable traces and empty maps stay empty. */
function sortedCountMapCell(e: ExecutionMetrics, counts: Readonly<Record<string, number>> | undefined): Cell {
  if (e.trace_status !== "available" || !counts) return null;
  const entries = Object.entries(counts).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
  return entries.length ? JSON.stringify(Object.fromEntries(entries)) : null;
}

/** Sorted comma-separated canonical ATIF v2 action types for an available trace; empty when absent. */
function actionTypesCell(e: ExecutionMetrics): Cell {
  if (e.trace_status !== "available") return null;
  const fromCounts = e.action_counts ? Object.entries(e.action_counts).filter(([, n]) => n > 0).map(([k]) => k) : [];
  const names = fromCounts.length ? fromCounts : (e.action_types ?? []).filter((name) => name.length > 0);
  const unique = [...new Set(names)].sort();
  return unique.length ? unique.join(",") : null;
}

/** Read an ATIF v2 environment field from detail first, then trace_metadata; null when unreported. */
const envField = (key: "repo" | "branch" | "commit" | "sandbox_mode") => (e: ExecutionMetrics): Cell =>
  e.detail?.[key] ?? e.trace_metadata?.[key] ?? null;

/** A configuration value as a cell: text and numbers as they are, settings objects as JSON, absent as unknown. */
function asCell(value: unknown): Cell {
  if (typeof value === "string" || typeof value === "number") return value;
  if (value != null && typeof value === "object") return JSON.stringify(value);
  return null;
}

/** A requested-target field, as a cell. */
const requested = (key: string) => (e: ExecutionMetrics): Cell => asCell(e.requested?.[key]);

/** The judge a trial recorded, as configuration carries it. */
const judgeOf = (e: ExecutionMetrics) => e.configuration?.judge as { backend?: unknown; model?: unknown; effort?: unknown } | undefined;

/** A requested-target field's observed counterpart, where the recorded name differs. */
const OBSERVED: Record<string, (e: ExecutionMetrics) => unknown> = {
  harness: (e) => e.harness, model: (e) => e.model, harness_version: (e) => e.configuration?.agent_version, provider: (e) => e.configuration?.model_provider,
  judge_backend: (e) => judgeOf(e)?.backend, judge_model: (e) => judgeOf(e)?.model, judge_effort: (e) => judgeOf(e)?.effort,
};

/** A field recorded under its own name: the job's frozen settings and the trial's reasoning effort. */
function observedSetting(name: string): (e: ExecutionMetrics) => unknown {
  return (e) => e.configuration?.[name];
}

/** The columns shared by every file, naming the run, job, trial and task of a row. */
const IDENTITY: Column<ExecutionMetrics>[] = [
  { name: "run_group_id", read: (e) => e.lineage?.run_group_id },
  { name: "job_id", read: (e) => e.lineage?.job_id },
  { name: "trial_id", read: (e) => e.trial_id },
  { name: "task_id", read: (e) => e.task_id },
  { name: "task_name", read: (e) => e.task_name },
  // One-based, as the run history shows it.
  { name: "round", read: (e) => (e.lineage?.sample_ordinal != null ? e.lineage.sample_ordinal + 1 : null) },
];

export const EXECUTION_COLUMNS: Column<ExecutionMetrics>[] = [
  ...IDENTITY,
  { name: "task_digest", read: (e) => e.configuration.task_digest as string | undefined },
  // The task's verifier topology as the trial recorded it; a failed slot has none.
  { name: "verifier_environment_mode", read: (e) => e.configuration.verifier_environment_mode as string | undefined },
  { name: "task_ordinal", read: (e) => e.lineage?.task_ordinal },
  { name: "target_ordinal", read: (e) => e.lineage?.target_ordinal },
  { name: "attempt", read: (e) => e.lineage?.attempt_number },
  { name: "status", read: (e) => e.outcome },
  { name: "error_type", read: (e) => e.findings.error_type },
  { name: "error_message", read: (e) => e.findings.weaknesses?.[0] },
  { name: "failure_reason", read: (e) => e.detail?.failure_reason },
  { name: "failure_kind", read: (e) => e.detail?.failure_kind },
  // Only `agent` failures count in the summary rates; `system` and `grader` ones, and a failed row with none, are left out.
  { name: "failure_class", read: (e) => e.detail?.failure_class },
  { name: "grading_kind", read: (e) => (e.trial_id ? (e.detail?.graded_trial_of ? "regrade" : "original") : null) },
  { name: "graded_trial_of", read: (e) => e.detail?.graded_trial_of },
  // `additional`: another judge's grade of that trial, stored beside the counted one and never counted.
  { name: "grading_purpose", read: (e) => e.detail?.grading_purpose },
  // The requested target, one column per field the configuration key reads, so a new field needs no edit here.
  // A row with no requested target (a job spanning several targets) shows what its job and trial recorded.
  // Another judge's grading keeps its slot's requested target, but its judge columns name the judge that graded.
  ...REQUESTED_FIELDS.map((name): Column<ExecutionMetrics> => ({ name, read: (e) => (e.requested && !(name.startsWith("judge_") && e.detail?.grading_purpose === "additional")
    ? requested(name)(e) : asCell((OBSERVED[name] ?? observedSetting(name))(e))) })),
  { name: "auth_route", read: (e) => e.detail?.credential_source },
  { name: "reported_agent", read: (e) => e.detail?.reported_agent },
  { name: "reported_agent_version", read: (e) => e.detail?.reported_agent_version },
  { name: "resolved_model", read: (e) => e.detail?.resolved_model },
  { name: "reward", read: (e) => e.reward },
  { name: "reward_dimension", read: (e) => e.detail?.reward_dimension },
  { name: "input_tokens", read: metric("input_tokens") },
  { name: "cached_tokens", read: metric("cached_tokens") },
  { name: "output_tokens", read: metric("output_tokens") },
  { name: "cost_usd", read: metric("cost_usd") },
  { name: "cost_source", read: (e) => e.metrics.cost_usd?.value != null && e.metrics.cost_usd.source !== "indexed trial" ? e.metrics.cost_usd.source : null },
  { name: "estimated_cost_usd", read: (e) => e.detail?.estimated_cost_usd },
  { name: "estimate_coverage", read: (e) => e.detail?.estimate_coverage },
  { name: "pricing_basis", read: (e) => e.detail?.pricing_basis },
  { name: "started_at", read: (e) => iso(e.started_at) },
  { name: "finished_at", read: (e) => iso(e.finished_at) },
  { name: "wall_seconds", read: metric("wall_seconds") },
  { name: "setup_seconds", read: (e) => e.detail?.setup_seconds },
  { name: "agent_setup_seconds", read: (e) => e.detail?.agent_setup_seconds },
  { name: "agent_seconds", read: metric("agent_execution_seconds") },
  { name: "verifier_seconds", read: (e) => e.detail?.verifier_seconds },
  // Turns only when every step's trace was read; a partial count is not the trial's.
  { name: "turns", read: (e) => (completeValue(e, "steps") != null ? e.trace_steps?.length : null) },
  { name: "tool_calls", read: metric("tool_calls") },
  { name: "llm_calls", read: metric("llm_calls") },
  { name: "gateway_requests", read: (e) => e.detail?.gateway_requests },
  { name: "gateway_failed_requests", read: (e) => e.detail?.gateway_failed_requests },
  // A trial Harbor ran as one step records no step_results; it is the one row steps.csv writes for it.
  { name: "step_count", read: (e) => (e.steps?.length ? e.steps.length : e.trial_id ? 1 : null) },
  // Additive ATIF v2.0 analytics columns; stay empty on ATIF v1 trials without these fields.
  { name: "cache_write_tokens", read: metric("cache_write_tokens") },
  { name: "reasoning_tokens", read: metric("reasoning_tokens") },
  { name: "ttft_p50_ms", read: percentileMetric("ttft_p50_ms") },
  { name: "ttft_p90_ms", read: percentileMetric("ttft_p90_ms") },
  { name: "tool_errors", read: metric("tool_errors") },
  { name: "tool_error_rate", read: toolErrorRate },
  { name: "tool_duration_ms", read: metric("tool_duration_ms") },
  { name: "compaction_count", read: metric("compaction_count") },
  { name: "action_types", read: actionTypesCell },
  { name: "action_counts", read: (e) => sortedCountMapCell(e, e.action_counts) },
  { name: "exit_codes", read: (e) => sortedCountMapCell(e, e.exit_codes) },
  { name: "repo", read: envField("repo") },
  { name: "branch", read: envField("branch") },
  { name: "commit", read: envField("commit") },
  { name: "sandbox_mode", read: envField("sandbox_mode") },
];

/** A step row reads from its execution and the step; a trial without recorded steps is one step with no name. */
interface StepRow { e: ExecutionMetrics; step: Step }
export const STEP_COLUMNS: Column<StepRow>[] = [
  ...IDENTITY.map((c): Column<StepRow> => ({ name: c.name, read: ({ e }) => c.read(e) })),
  { name: "step_name", read: ({ step }) => step.step_name },
  { name: "status", read: ({ step }) => step.status },
  { name: "exception_type", read: ({ step }) => step.exception_type },
  { name: "reward", read: ({ step }) => step.rewards.reward },
  { name: "input_tokens", read: ({ step }) => step.input_tokens },
  { name: "cached_tokens", read: ({ step }) => step.cached_tokens },
  { name: "output_tokens", read: ({ step }) => step.output_tokens },
  { name: "cost_usd", read: ({ step }) => step.cost_usd },
  { name: "agent_seconds", read: ({ step }) => step.agent_seconds },
  { name: "verifier_seconds", read: ({ step }) => step.verifier_seconds },
  { name: "turns", read: ({ step }) => step.turns },
  { name: "tool_calls", read: ({ step }) => step.tool_calls },
  { name: "cache_write_tokens", read: ({ step }) => step.cache_write_tokens },
  { name: "reasoning_tokens", read: ({ step }) => step.reasoning_tokens },
];

/** A criterion row reads from its execution and one criterion result. */
interface CriterionContext { e: ExecutionMetrics; c: CriterionRow }
export const CRITERION_COLUMNS: Column<CriterionContext>[] = [
  ...IDENTITY.map((c): Column<CriterionContext> => ({ name: c.name, read: ({ e }) => c.read(e) })),
  // The same proof as a reward: the step must have recorded the criterion's key. An errored criterion
  // has no numeric key (RewardKit drops it), so the recorded step its prefix names is the only evidence.
  { name: "step", read: ({ e, c }) => (c.status === "errored" || !isTrialReward(e, c.dimension) ? recordedStep(e, c.dimension)?.step_name : null) },
  { name: "dimension", read: ({ c }) => c.dimension },
  { name: "criterion_id", read: ({ c }) => c.criterion_id },
  { name: "weight", read: ({ c }) => c.weight },
  { name: "value", read: ({ c }) => c.score },
  { name: "status", read: ({ c }) => c.status },
  { name: "error", read: ({ c }) => c.error },
  { name: "kind", read: ({ c }) => c.kind },
  { name: "judge_agent", read: ({ c }) => c.judge_agent },
  { name: "judge_model", read: ({ c }) => c.judge_model },
  { name: "attempts", read: ({ c }) => c.attempts },
];
/** The answer-key text of a criterion; private ground truth, so it joins the file only when asked for. */
const CRITERION_TEXT: Column<CriterionContext> = { name: "criterion_text", read: ({ c }) => c.description };

/** One CSV cell: unknown is empty, never 0, "null" or "undefined"; RFC 4180 quoting; text a spreadsheet would run as a formula gets a leading quote. */
export function csvCell(value: Cell): string {
  if (value == null || (typeof value === "number" && !Number.isFinite(value))) return "";
  const text = typeof value === "string" && /^(\s*[=+\-@]|[\t\r])/.test(value) ? `'${value}` : String(value);
  return /[",\r\n]/.test(text) ? `"${text.replaceAll('"', '""')}"` : text;
}

/** A CSV document: header row, then one line per row; LF endings and a trailing newline. */
function csv<C>(columns: readonly Column<C>[], rows: readonly C[]): string {
  return [columns.map((c) => csvCell(c.name)).join(","), ...rows.map((row) => columns.map((c) => csvCell(c.read(row))).join(","))].map((line) => `${line}\n`).join("");
}

/** `reward.<key>` columns for the sorted union of reward keys found; the primary `reward` has its own column. */
function rewardColumns<C>(rows: readonly C[], keys: (row: C) => string[], read: (row: C, key: string) => Cell): Column<C>[] {
  return [...new Set(rows.flatMap(keys))].filter((key) => key !== "reward").sort().map((key) => ({ name: `reward.${key}`, read: (row: C) => read(row, key) }));
}

export interface ExportOptions {
  /** ISO time of the export, recorded in the manifest. */
  exportedAt: string;
  /** The run groups the export covers, in picker order. */
  runIds: readonly string[];
  /** The run picker's filter text, recorded so the selection can be reproduced. */
  filter: string;
  includeCriterionText: boolean;
  /** The reward at or above which an attempt passes, for pass@k and pass^k. */
  passLine: number;
}

/** An estimate's mean, SD, SE and 95% interval as `<prefix>_mean` … `<prefix>_ci_high` columns. */
function estimateColumns<C>(prefix: string, read: (row: C) => Estimate): Column<C>[] {
  return (["mean", "sd", "se", "low", "high"] as const).map((key) => ({ name: `${prefix}_${key === "low" || key === "high" ? `ci_${key}` : key}`, read: (row: C) => read(row)[key] }));
}

/** A difference's delta, SE, Welch degrees of freedom, 95% interval and whether it excludes 0. */
function differenceColumns(prefix: string, read: (row: Comparison) => Difference): Column<Comparison>[] {
  return [
    { name: `${prefix}_delta`, read: (r) => read(r).delta }, { name: `${prefix}_se`, read: (r) => read(r).se }, { name: `${prefix}_df`, read: (r) => read(r).df },
    { name: `${prefix}_ci_low`, read: (r) => read(r).low }, { name: `${prefix}_ci_high`, read: (r) => read(r).high }, { name: `${prefix}_excludes_zero`, read: (r) => read(r).excludesZero },
  ];
}

export const TASK_SUMMARY_COLUMNS: Column<TaskSummary>[] = [
  { name: "configuration", read: (t) => t.configuration }, { name: "task_id", read: (t) => t.taskId }, { name: "task_name", read: (t) => t.taskName },
  { name: "runs", read: (t) => t.runs }, { name: "passes", read: (t) => t.passes }, { name: "mean_reward", read: (t) => t.meanReward }, { name: "sd_reward", read: (t) => t.sdReward },
  { name: "k", read: (t) => t.k }, { name: "pass_at_k", read: (t) => t.passAtK }, { name: "pass_hat_k", read: (t) => t.passHatK },
  { name: "agent_failures", read: (t) => t.agentFailures }, { name: "system_failures", read: (t) => t.systemFailures }, { name: "ungraded", read: (t) => t.ungraded }, { name: "regrades", read: (t) => t.regrades },
  { name: "retried", read: (t) => t.retried }, { name: "grading_failures", read: (t) => t.gradingFailures },
];

export const CONFIGURATION_SUMMARY_COLUMNS: Column<ConfigurationSummary>[] = [
  { name: "configuration", read: (c) => c.configuration }, { name: "tasks", read: (c) => c.tasks }, { name: "scored_tasks", read: (c) => c.scoredTasks }, { name: "runs", read: (c) => c.runs },
  { name: "rounds", read: (c) => c.passRate.n }, { name: "round_tasks", read: (c) => c.roundTasks },
  // Over every scored task, where a pass rate is pass@1; the `_round_` columns carry their own mean, the one their interval sits around.
  { name: "pass_rate_mean", read: (c) => c.passAt1 }, { name: "reward_mean", read: (c) => c.meanReward },
  ...estimateColumns<ConfigurationSummary>("pass_rate_round", (c) => c.passRate), ...estimateColumns<ConfigurationSummary>("reward_round", (c) => c.reward),
  { name: "k", read: (c) => c.k }, { name: "pass_at_1", read: (c) => c.passAt1 }, { name: "pass_at_k", read: (c) => c.passAtK }, { name: "pass_hat_k", read: (c) => c.passHatK },
  // Large: retries rescue tasks. Large consistency gap: success depends on chance.
  { name: "retry_gain", read: (c) => (c.passAtK != null && c.passAt1 != null ? c.passAtK - c.passAt1 : null) },
  { name: "consistency_gap", read: (c) => (c.passAt1 != null && c.passHatK != null ? c.passAt1 - c.passHatK : null) },
  { name: "agent_failures", read: (c) => c.agentFailures }, { name: "system_failures", read: (c) => c.systemFailures }, { name: "ungraded", read: (c) => c.ungraded }, { name: "regrades", read: (c) => c.regrades },
  { name: "retried", read: (c) => c.retried }, { name: "grading_failures", read: (c) => c.gradingFailures },
];

/** Judge consistency over agent outputs judged two or more times (an original and its regrades). */
export const JUDGE_COLUMNS: Column<JudgeConsistency>[] = [
  { name: "configuration", read: (j) => j.configuration }, { name: "examples", read: (j) => j.examples }, { name: "judgings", read: (j) => j.judgings },
  { name: "verdict_flip_rate", read: (j) => j.flipRate }, { name: "mean_pairwise_disagreement", read: (j) => j.pairwiseDisagreement },
  { name: "mean_pairwise_delta", read: (j) => j.pairwiseDelta }, { name: "criteria", read: (j) => j.criteria },
  { name: "criterion_flip_rate", read: (j) => j.criterionFlipRate }, { name: "criterion_pairwise_disagreement", read: (j) => j.criterionPairwiseDisagreement },
];

/** Mean reward per configuration and judge, over the launch judge's and every other judge's grades. */
export const JUDGE_MEAN_COLUMNS: Column<JudgeMean>[] = [
  { name: "configuration", read: (j) => j.configuration }, { name: "judge", read: (j) => j.judge },
  { name: "judge_backend", read: (j) => asCell(j.judgeBackend) }, { name: "judge_model", read: (j) => asCell(j.judgeModel) }, { name: "judge_effort", read: (j) => asCell(j.judgeEffort) },
  { name: "gradings", read: (j) => j.gradings }, { name: "mean_reward", read: (j) => j.meanReward },
];

export const COMPARISON_COLUMNS: Column<Comparison>[] = [
  { name: "baseline", read: (c) => c.baseline }, { name: "candidate", read: (c) => c.candidate }, { name: "shared_tasks", read: (c) => c.sharedTasks }, { name: "round_tasks", read: (c) => c.roundTasks },
  { name: "pass_rate_delta", read: (c) => c.passRateDelta }, { name: "reward_delta", read: (c) => c.rewardDelta },
  ...differenceColumns("pass_rate_round", (c) => c.passRate), ...differenceColumns("reward_round", (c) => c.reward),
];

/** Slot position of an execution: run order, then task, target, repeat and retry, so rows come out in a stable order. */
function position(e: ExecutionMetrics, runs: readonly string[]): number[] {
  const l = e.lineage;
  return [runs.indexOf(l?.run_group_id ?? ""), l?.task_ordinal ?? 0, l?.target_ordinal ?? 0, l?.sample_ordinal ?? 0, l?.attempt_number ?? 0];
}

/** Whether reward `key` is the trial's own: `<step>/<key>` is a step's only when that step recorded `<key>`
 *  (Harbor keeps root dimensions verbatim, so a prefix alone proves nothing). */
function isTrialReward(e: ExecutionMetrics, key: string): boolean {
  const step = recordedStep(e, key);
  return !(step && Object.hasOwn(step.rewards, key.slice(key.indexOf("/") + 1)));
}

/** The recorded step a `<step>/<key>` name's prefix names, if the trial recorded one. */
function recordedStep(e: ExecutionMetrics, key: string) {
  const slash = key.indexOf("/");
  return slash < 0 ? undefined : (e.steps ?? []).find((s) => s.step_name === key.slice(0, slash));
}

/** Build executions.csv, steps.csv, criteria.csv and manifest.json for the given live reports. */
export function buildExport(reports: readonly MetricsReport[], options: ExportOptions): { name: string; content: string }[] {
  /** Slot order: run, then task, target, repeat and retry. */
  const bySlot = (a: ExecutionMetrics, b: ExecutionMetrics) => {
    const [x, y] = [position(a, options.runIds), position(b, options.runIds)];
    const differs = x.findIndex((v, i) => v !== y[i]);
    return differs < 0 ? 0 : x[differs] - y[differs];
  };
  const counted = reports.flatMap((r) => r.executions).sort(bySlot);
  const gradings = reports.flatMap((r) => r.gradings ?? []).sort(bySlot);
  // Other judges' gradings are rows of their own (grading_purpose additional), after the slot executions.
  const executions = [...counted, ...gradings];
  const stepRows: StepRow[] = executions.flatMap((e) => e.steps?.length ? e.steps.map((step) => ({ e, step })) : e.trial_id ? [{ e, step: {
    // A failed trial's one step is errored, with the error the trial recorded, as a multi-step one is.
    step_name: "", status: e.outcome === "failed" ? "errored" : e.outcome, exception_type: e.outcome === "failed" ? e.findings.error_type ?? null : null, input_tokens: completeValue(e, "input_tokens"), cached_tokens: completeValue(e, "cached_tokens"),
    output_tokens: completeValue(e, "output_tokens"), cache_write_tokens: completeValue(e, "cache_write_tokens"), reasoning_tokens: completeValue(e, "reasoning_tokens"), cost_usd: completeValue(e, "cost_usd"), agent_seconds: completeValue(e, "agent_execution_seconds"),
    verifier_seconds: e.detail?.verifier_seconds ?? null, turns: e.trace_steps?.length, tool_calls: completeValue(e, "tool_calls"),
    // The trial's own top-level reward dimensions; `<step>/<key>` ones belong to named steps.
    rewards: { ...(e.reward != null ? { reward: e.reward } : {}),
      ...Object.fromEntries(Object.entries(e.rewards ?? {}).filter(([key, value]) => isTrialReward(e, key) && value != null)) },
  } }] : []);
  const criterionRows: CriterionContext[] = executions.flatMap((e) => (e.criterion_results ?? []).map((c) => ({ e, c })));
  const executionColumns = [...EXECUTION_COLUMNS, ...rewardColumns(executions, (e) => Object.keys(e.rewards ?? {}).filter((k) => isTrialReward(e, k)), (e, key) => e.rewards?.[key])];
  const stepColumns = [...STEP_COLUMNS, ...rewardColumns(stepRows, ({ step }) => Object.keys(step.rewards), ({ step }, key) => step.rewards[key])];
  const criterionColumns = options.includeCriterionText ? [...CRITERION_COLUMNS, CRITERION_TEXT] : CRITERION_COLUMNS;
  const labels = configurationLabels({ executions: counted });
  const stats = summarize(counted, options.passLine, labels, gradings);
  const byJudge = judgeMeans(counted, gradings, labels);
  const taskColumns = [...TASK_SUMMARY_COLUMNS, ...[...new Set(stats.tasks.flatMap((t) => Object.keys(t.rewardMeans)))].sort()
    .map((key): Column<TaskSummary> => ({ name: `mean.${key}`, read: (t) => t.rewardMeans[key] }))];
  const files = [
    { name: "executions.csv", columns: executionColumns.map((c) => c.name), rows: executions.length, content: csv(executionColumns, executions) },
    { name: "steps.csv", columns: stepColumns.map((c) => c.name), rows: stepRows.length, content: csv(stepColumns, stepRows) },
    { name: "criteria.csv", columns: criterionColumns.map((c) => c.name), rows: criterionRows.length, content: csv(criterionColumns, criterionRows) },
    { name: "summary_tasks.csv", columns: taskColumns.map((c) => c.name), rows: stats.tasks.length, content: csv(taskColumns, stats.tasks) },
    { name: "summary_configurations.csv", columns: CONFIGURATION_SUMMARY_COLUMNS.map((c) => c.name), rows: stats.configurations.length, content: csv(CONFIGURATION_SUMMARY_COLUMNS, stats.configurations) },
    { name: "comparisons.csv", columns: COMPARISON_COLUMNS.map((c) => c.name), rows: stats.comparisons.length, content: csv(COMPARISON_COLUMNS, stats.comparisons) },
    { name: "judge_consistency.csv", columns: JUDGE_COLUMNS.map((c) => c.name), rows: stats.judge.length, content: csv(JUDGE_COLUMNS, stats.judge) },
    { name: "judge_means.csv", columns: JUDGE_MEAN_COLUMNS.map((c) => c.name), rows: byJudge.length, content: csv(JUDGE_MEAN_COLUMNS, byJudge) },
  ];
  const manifest = {
    column_version: EXPORT_COLUMN_VERSION, exported_at: options.exportedAt, run_group_ids: options.runIds,
    filters: { run_filter: options.filter, include_criterion_text: options.includeCriterionText },
    statistics: {
      pass_line: options.passLine,
      method: "Rates leave out four kinds of attempt, each counted in its own summary column: system_failures (failure_class=system), grading_failures (failure_class=grader), "
        + "ungraded (no grade, or status=failed with an empty failure_class) and retried (a later retry or a new launch replaced it). agent_failures (failure_class=agent) stay in runs as reward 0. "
        + "A regraded run counts by the grade its board kept, and regrades counts every listed regrade, each of which is also in runs or in one of those four columns. "
        + "pass_rate_mean and reward_mean average each task's own mean over scored_tasks, the tasks with a counted run; in comparisons.csv pass_rate_delta and reward_delta average the difference over shared_tasks, the tasks both configurations have a counted run on. Every delta in comparisons.csv is candidate minus baseline. "
        + "The page leaves failed attempts out and this export counts an agent failure as reward 0, so the two can differ; agent_failures gives the count. "
        + "The _round_ columns are 95% intervals over rounds, Student's t and in comparisons.csv Welch's t, with their own mean or delta (a round is each run group's repeat ordinal, else the board's order of a task's attempts, where a regrade or a retry keeps the place of the run it stands for). "
        + "They rest on round_tasks, the tasks counted in every round (of both configurations in comparisons.csv), and are empty when those are under half of scored_tasks or shared_tasks. "
        + "pass@k (Chen et al. 2021) and pass^k (Yao et al. 2025) use one k per configuration: its fewest counted runs on any task, so one task run once makes k 1. "
        + "Rows with grading_purpose=additional are other judges' grades of a run, read only by the judge files. "
        + "Judge consistency counts an agent output judged two or more times (an original, its regrades and other judges' gradings) as one example: verdict flip rate is the share "
        + "with more than one verdict, mean pairwise disagreement averages 2s(n-s)/(n(n-1)), mean pairwise delta the mean |difference| of repeat rewards.",
    },
    files: Object.fromEntries(files.map((f) => [f.name, { rows: f.rows, columns: f.columns }])),
  };
  return [...files.map(({ name, content }) => ({ name, content })), { name: "manifest.json", content: `${JSON.stringify(manifest, null, 2)}\n` }];
}
