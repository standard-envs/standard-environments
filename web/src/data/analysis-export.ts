import { completeValue, type ExecutionMetrics, type MetricsReport } from "./observability";
import { REQUESTED_FIELDS } from "./requested-target";

/** Bumped whenever a column is renamed, removed or changes meaning; adding a column does not change it. */
export const EXPORT_COLUMN_VERSION = 1;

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
  // The requested target, one column per field the configuration key reads, so a new field needs no edit here.
  // A row with no requested target (a job spanning several targets) shows what its job and trial recorded.
  ...REQUESTED_FIELDS.map((name): Column<ExecutionMetrics> => ({ name, read: (e) => (e.requested ? requested(name)(e) : asCell((OBSERVED[name] ?? observedSetting(name))(e))) })),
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
}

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
  const executions = reports.flatMap((r) => r.executions).sort((a, b) => {
    const [x, y] = [position(a, options.runIds), position(b, options.runIds)];
    const differs = x.findIndex((v, i) => v !== y[i]);
    return differs < 0 ? 0 : x[differs] - y[differs];
  });
  const stepRows: StepRow[] = executions.flatMap((e) => e.steps?.length ? e.steps.map((step) => ({ e, step })) : e.trial_id ? [{ e, step: {
    // A failed trial's one step is errored, with the error the trial recorded, as a multi-step one is.
    step_name: "", status: e.outcome === "failed" ? "errored" : e.outcome, exception_type: e.outcome === "failed" ? e.findings.error_type ?? null : null, input_tokens: completeValue(e, "input_tokens"), cached_tokens: completeValue(e, "cached_tokens"),
    output_tokens: completeValue(e, "output_tokens"), cost_usd: completeValue(e, "cost_usd"), agent_seconds: completeValue(e, "agent_execution_seconds"),
    verifier_seconds: e.detail?.verifier_seconds ?? null, turns: e.trace_steps?.length, tool_calls: completeValue(e, "tool_calls"),
    // The trial's own top-level reward dimensions; `<step>/<key>` ones belong to named steps.
    rewards: { ...(e.reward != null ? { reward: e.reward } : {}),
      ...Object.fromEntries(Object.entries(e.rewards ?? {}).filter(([key, value]) => isTrialReward(e, key) && value != null)) },
  } }] : []);
  const criterionRows: CriterionContext[] = executions.flatMap((e) => (e.criterion_results ?? []).map((c) => ({ e, c })));
  const executionColumns = [...EXECUTION_COLUMNS, ...rewardColumns(executions, (e) => Object.keys(e.rewards ?? {}).filter((k) => isTrialReward(e, k)), (e, key) => e.rewards?.[key])];
  const stepColumns = [...STEP_COLUMNS, ...rewardColumns(stepRows, ({ step }) => Object.keys(step.rewards), ({ step }, key) => step.rewards[key])];
  const criterionColumns = options.includeCriterionText ? [...CRITERION_COLUMNS, CRITERION_TEXT] : CRITERION_COLUMNS;
  const files = [
    { name: "executions.csv", columns: executionColumns.map((c) => c.name), rows: executions.length, content: csv(executionColumns, executions) },
    { name: "steps.csv", columns: stepColumns.map((c) => c.name), rows: stepRows.length, content: csv(stepColumns, stepRows) },
    { name: "criteria.csv", columns: criterionColumns.map((c) => c.name), rows: criterionRows.length, content: csv(criterionColumns, criterionRows) },
  ];
  const manifest = {
    column_version: EXPORT_COLUMN_VERSION, exported_at: options.exportedAt, run_group_ids: options.runIds,
    filters: { run_filter: options.filter, include_criterion_text: options.includeCriterionText },
    files: Object.fromEntries(files.map((f) => [f.name, { rows: f.rows, columns: f.columns }])),
  };
  return [...files.map(({ name, content }) => ({ name, content })), { name: "manifest.json", content: `${JSON.stringify(manifest, null, 2)}\n` }];
}
