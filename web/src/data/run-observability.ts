import { z } from "zod";
import { ApiRequestError, isActiveStatus, trialWireSchema } from "./client";
import { fromWire, groupWireSchema, lineageWireSchema, type RunGroup, type RunGroupAttemptExecution } from "./run-groups-client";
import { API_BASE_URL } from "@/lib/api-base";
import { tokenCount } from "@/lib/atif";
import { refusedRun } from "@/lib/query-client";
import { exportRead } from "./export-reads";
import { metricsReportSchema, type ExecutionMetrics, type MetricsReport } from "./observability";
import { frozenJobSchema, TARGET_FIELDS } from "./requested-target";

/** An explicit chart admission refusal that must not fall back to stale reports. */
export class ObservabilitySizeError extends Error {
  /** Preserve the size refusal separately from transient read failures. */
  constructor() {
    super("This run is too large for interactive charts. Raw trial evidence remains available.");
    this.name = "ObservabilitySizeError";
  }
}

/** Read existing authorized APIs; observability never launches or changes an analysis. */
async function read(path: string, signal: AbortSignal, body?: unknown): Promise<unknown> {
  const response = await fetch(`${API_BASE_URL}${path}`, body === undefined ? { signal } : { signal, method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  if (response.status === 413) throw new ObservabilitySizeError();
  if (!response.ok) throw new ApiRequestError(`Observability read failed (${response.status}): ${path}`, response.status);
  return response.json();
}

/** Keep artifact and trial reads bounded while retaining source order. */
export async function boundedMap<T, R>(rows: T[], fn: (row: T) => Promise<R>): Promise<R[]> {
  const result: R[] = new Array(rows.length);
  let next = 0;
  let failed = false;
  await Promise.all(Array.from({ length: Math.min(4, rows.length) }, async () => {
    while (!failed) {
      const index = next++;
      if (index >= rows.length) return;
      try { result[index] = await fn(rows[index]); }
      catch (error) { failed = true; throw error; }
    }
  }));
  return result;
}

/** Attach explicit coverage to indexed fields, including measured zero. */
function measured(value: number | null, source: string) {
  return { value, source, covered: value == null ? 0 : 1, eligible: 1 };
}

// execution_lane retains the submitted runner separately from the Harbor environment type.
// Only fields exposed by the job API participate; this is not its full internal fingerprint.
const configurationFields = ["agent_name", "reasoning_effort", "effective_reasoning_effort", "agent_version", "reported_agent_version", "model_provider", "resolved_model_name", "judge", "verifier_environment_mode", "task_digest"] as const;
const configurationSchema = trialWireSchema.pick({ agent_name: true, reasoning_effort: true, effective_reasoning_effort: true, agent_version: true, reported_agent_version: true, model_provider: true, resolved_model_name: true, judge: true, verifier_environment_mode: true, task_digest: true }).partial();
const jobSchema = z.object({ trial_ids: z.array(z.string()), status: z.string(), draft_revision_id: z.string().nullable().optional(),
  started_at: z.string().nullish(), finished_at: z.string().nullish(),
  failure_kind: z.string().nullish(), failure_class: z.enum(["system", "agent"]).nullish(), graded_trial_of: z.string().nullish(),
  grading_purpose: z.enum(["replace", "additional"]).nullish() })
  .extend(configurationSchema.shape).extend(frozenJobSchema.shape);
const taskSchema = z.object({ org: z.string(), name: z.string(), digest: z.string().nullish().catch(null) });

/** Resolve missing execution names through the injected task lookup; unavailable tasks stay unnamed. */
async function nameFromTasks(executions: ExecutionMetrics[], signal: AbortSignal, read: (id: string) => Promise<unknown>): Promise<void> {
  // A failed slot has no trial, so its task digest comes from the same read as its name.
  const unnamed = [...new Set(executions.flatMap((e) => (!e.task_name || (!e.trial_id && !e.configuration?.task_digest)) && e.task_id ? [e.task_id] : []))];
  // A failed task read only costs a label: the row keeps its task UUID, which shows the name is
  // missing, while scores, costs and timings stay intact. Failing the whole Analyze load over
  // one label would hide every measurement, so any non-abort error falls back here.
  const names = new Map((await boundedMap(unnamed, async (id) => {
    try { const task = taskSchema.parse(await read(id)); return [id, task] as const; } catch (error) { if (signal.aborted) throw error; return [id, null] as const; }
  })));
  for (const e of executions) {
    const task = e.task_id ? names.get(e.task_id) : null;
    if (!task) continue;
    if (!e.task_name) e.task_name = `${task.org}/${task.name}`;
    if (task.digest && !e.trial_id && !e.configuration?.task_digest) e.configuration = { ...e.configuration, task_digest: task.digest };
  }
}
/** Accept finite non-negative numbers and map missing, negative or non-finite values to null. */
function nonNegativeNumber(value: number | null): number | null {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null;
}

const trialSchema = trialWireSchema.extend({
  harbor_payload: z.unknown().optional(),
  failure_class: z.enum(["system", "grader", "agent"]).nullish(),
  n_cache_write_tokens: z.number().nullable().optional().default(null).transform(tokenCount),
  ttft_p50_ms: z.number().nullable().optional().default(null).transform(nonNegativeNumber),
  ttft_p90_ms: z.number().nullable().optional().default(null).transform(nonNegativeNumber),
});
// Each phase parses on its own, so one step that never started stays uncovered instead of voiding the rest.
const phaseSchema = z.object({ started_at: z.string(), finished_at: z.string() }).nullable().optional().catch(null);
const num = z.number().finite().nullish().catch(null);
const nonNegativeNum = z.number().finite().nonnegative().nullish().catch(null);
const stepSchema = z.object({
  // Admission refuses blank or repeated declared step names (declared_step_names, is_step_name), so the
  // ingest's `step[1]` / `@step[1]` fallback namespaces never name a step of an admitted task.
  step_name: z.string().catch(""), agent_execution: phaseSchema, agent_skipped: z.boolean().nullish().catch(null), verifier: phaseSchema,
  agent_result: z.object({
    n_input_tokens: num, n_cache_tokens: num, n_output_tokens: num,
    n_cache_write_tokens: nonNegativeNum, n_reasoning_tokens: nonNegativeNum, cost_usd: num,
  }).nullish().catch(null),
  verifier_result: z.object({ rewards: z.record(z.string(), z.number()).nullish().catch(null) }).nullish().catch(null),
  exception_info: z.object({ exception_type: z.string().nullish().catch(null) }).nullish().catch(null),
}).passthrough().catch({ step_name: "", agent_execution: null, verifier: null, agent_result: null, verifier_result: null, exception_info: null });
const payloadSchema = z.object({
  agent_execution: phaseSchema, agent_setup: phaseSchema, environment_setup: phaseSchema, verifier: phaseSchema,
  step_results: z.array(stepSchema).optional().catch(undefined),
  _ge_gateway_usage: z.object({ requests: num, failed_requests: num, scope: z.string().nullish() }).nullish().catch(null),
}).passthrough();

/** Elapsed seconds of a recorded phase; malformed, unordered or absent timestamps stay unknown. */
function phaseSeconds(phase: z.infer<typeof phaseSchema>): number | null {
  const seconds = phase ? (Date.parse(phase.finished_at) - Date.parse(phase.started_at)) / 1000 : NaN;
  return Number.isFinite(seconds) && seconds >= 0 ? seconds : null;
}

/** A phase's seconds from the whole run, else summed over the steps that recorded one, with how many did. */
function phaseTotal(whole: z.infer<typeof phaseSchema>, steps: readonly z.infer<typeof phaseSchema>[]) {
  const total = phaseSeconds(whole);
  const parts = steps.map(phaseSeconds).filter((n): n is number => n != null);
  if (total != null || !steps.length) return { value: total, covered: total == null ? 0 : 1, eligible: 1 };
  return { value: parts.length ? parts.reduce((a, b) => a + b, 0) : null, covered: parts.length, eligible: steps.length };
}

/** Agent time from Harbor's phase timings: the whole run, or the sum of each step's agent execution. */
function agentSeconds(payload: unknown) {
  const parsed = payloadSchema.safeParse(payload);
  if (!parsed.success) return measured(null, "result.agent_execution");
  // A step Harbor skipped started no agent, so it has no agent time to miss. With every step skipped
  // `phaseTotal` reports 0 of 1 covered, which shows nothing wrong: the value is null, and `completeValue`,
  // the only reader of this metric's coverage, returns null for it however `eligible` reads.
  const steps = (parsed.data.step_results ?? []).filter((step) => step.agent_skipped !== true);
  const total = phaseTotal(parsed.data.agent_execution, steps.map((step) => step.agent_execution));
  return { ...total, source: phaseSeconds(parsed.data.agent_execution) != null || !steps.length ? "result.agent_execution" : "result.step_results.agent_execution" };
}

/** Harbor's per-step records, setup and verifier timings and gateway counts from a trial payload; unrecorded stays null. */
function payloadDetail(payload: unknown) {
  const parsed = payloadSchema.safeParse(payload);
  const data = parsed.success ? parsed.data : null;
  const results = data?.step_results ?? [];
  const steps = results.map((step) => ({
    step_name: step.step_name, exception_type: step.exception_info?.exception_type ?? null,
    status: step.exception_info ? "errored" : Object.keys(step.verifier_result?.rewards ?? {}).length ? "scored" : "ungraded",
    input_tokens: step.agent_result?.n_input_tokens ?? null, cached_tokens: step.agent_result?.n_cache_tokens ?? null,
    output_tokens: step.agent_result?.n_output_tokens ?? null,
    ...(step.agent_result?.n_cache_write_tokens != null ? { cache_write_tokens: step.agent_result.n_cache_write_tokens } : {}),
    ...(step.agent_result?.n_reasoning_tokens != null ? { reasoning_tokens: step.agent_result.n_reasoning_tokens } : {}),
    cost_usd: step.agent_result?.cost_usd ?? null,
    agent_seconds: phaseSeconds(step.agent_execution), verifier_seconds: phaseSeconds(step.verifier), rewards: step.verifier_result?.rewards ?? {},
  }));
  const verifier = phaseTotal(data?.verifier, results.map((step) => step.verifier));
  return { steps, setup_seconds: phaseSeconds(data?.environment_setup), agent_setup_seconds: phaseSeconds(data?.agent_setup),
    // A sum over only some steps is not the trial's verifier time, so it stays unknown.
    verifier_seconds: verifier.covered === verifier.eligible ? verifier.value : null,
    gateway_requests: data?._ge_gateway_usage?.requests ?? null, gateway_failed_requests: data?._ge_gateway_usage?.failed_requests ?? null,
    gateway_scope: data?._ge_gateway_usage?.scope ?? null };
}

/** The requested target of one slot: the launch target's harness, version, model, provider, effort and judge, plus the job's frozen settings (lane, quantization, sampling); what the agent reports back never enters. */
function requestedTarget(group: Pick<RunGroup, "targets">, row: Pick<RunGroupAttemptExecution, "targetOrdinal">, frozen: Record<string, unknown>): Record<string, unknown> | undefined {
  const target = group.targets[row.targetOrdinal];
  if (!target) return undefined;
  // `frozen` arrives with the job's `environment` already renamed to `execution_lane` by the caller
  // (frozenConfiguration), so the export's execution_lane column reads it here.
  const fields = { ...Object.fromEntries(Object.entries(TARGET_FIELDS).map(([name, read]) => [name, read(target)])), ...frozen };
  return Object.fromEntries(Object.entries(fields).filter(([, value]) => value != null));
}

type Detail = NonNullable<ExecutionMetrics["detail"]>;
const NO_DETAIL: Detail = { credential_source: null, reported_agent: null, reported_agent_version: null, resolved_model: null, estimated_cost_usd: null,
  estimate_coverage: null, pricing_basis: null, setup_seconds: null, agent_setup_seconds: null, verifier_seconds: null,
  gateway_requests: null, gateway_failed_requests: null, failure_reason: null, reward_dimension: null,
  failure_kind: null, failure_class: null, graded_trial_of: null, grading_purpose: null };

/** A grading's purpose: a regrade replaces the counted grade unless it is another judge's. */
function purposeOf(job: z.infer<typeof jobSchema>): Detail["grading_purpose"] {
  return job.graded_trial_of ? job.grading_purpose ?? "replace" : null;
}

/** A failed execution's kind and class: its trial's own class, null included; with none sent, the job's
 *  recorded failure, else the agent's (nothing shows it was the system). */
function failureOf(job: z.infer<typeof jobSchema>, failed: boolean, own: Detail["failure_class"] = job.failure_class ?? "agent"): Pick<Detail, "failure_kind" | "failure_class"> {
  return failed ? { failure_kind: job.failure_kind ?? null, failure_class: own } : { failure_kind: null, failure_class: null };
}

/** Load one explicit trial set, such as a leaderboard row's evidence, read as a round is. */
export async function fetchTrialSetObservability(id: string, trialIds: readonly string[], signal: AbortSignal): Promise<MetricsReport> {
  return snapshotReport(await read("/observability/trials", signal, { trial_ids: trialIds }), id, "round", signal);
}

/** Project an authorized snapshot; a round or trial set carries no run group or lineage. */
export async function snapshotReport(raw: unknown, groupId: string, kind: "run_group" | "round", signal: AbortSignal): Promise<MetricsReport> {
  const snapshot = z.object({ group: z.unknown().nullable(), lineage: z.array(lineageWireSchema),
    projections: z.record(z.string(), z.unknown()).default({}),
    jobs: z.record(z.string(), z.unknown()), trials: z.record(z.string(), z.unknown()), tasks: z.record(z.string(), z.unknown()),
    sample_order: z.array(z.string()).nullish(),
  }).parse(raw);
  const places = new Map(snapshot.sample_order?.map((id, place) => [id, place]));
  snapshot.jobs = { ...snapshot.jobs };
  const group = snapshot.group ? fromWire(groupWireSchema.parse(snapshot.group)) : { targets: [] };
  const rows = snapshot.lineage.map((row) => ({ jobId: row.job_id, taskId: row.task_id, targetOrdinal: row.target_ordinal,
    taskOrdinal: row.task_ordinal, sampleOrdinal: row.sample_ordinal, attemptNumber: row.attempt_number, failureReason: row.failure_reason, reasonCode: row.reason_code, isCurrent: row.is_current }));
  const joblessTrials = new Set<string>();
  // Completed-round members without jobs need grouping slots for the shared projector.
  // These slots supply no job configuration, timing or measurements and are never persisted.
  if (kind === "round") {
    const linked = new Set(Object.values(snapshot.jobs).flatMap((job) => jobSchema.parse(job).trial_ids));
    for (const id of Object.keys(snapshot.trials)) {
      if (!linked.has(id)) {
        joblessTrials.add(id);
        snapshot.jobs[id] = { status: "completed", trial_ids: [id] };
      }
    }
  }
  if (kind === "round") for (const [jobId, value] of Object.entries(snapshot.jobs)) {
    const job = jobSchema.parse(value);
    // Another judge's grading of a member is a grading of that member's slot, never a member.
    if (job.grading_purpose === "additional") continue;
    const trial = trialSchema.parse(snapshot.trials[job.trial_ids[0]]);
    rows.push({ jobId, taskId: trial.task_id ?? "", targetOrdinal: 0, taskOrdinal: 0, sampleOrdinal: 0, attemptNumber: 0, failureReason: null, reasonCode: null, isCurrent: true });
  }
  const records = { job: async (id: string) => snapshot.jobs[id], trial: async (id: string) => snapshot.trials[id], task: async (id: string) => snapshot.tasks[id] };
  const report = await projectRunObservability({ groupId, group, rows, records, kind }, signal);
  const gradingRows = additionalGradingRows(snapshot.jobs, rows);
  const gradings = gradingRows.length ? (await projectRunObservability({ groupId, group, rows: gradingRows, records, kind }, signal)).executions : undefined;
  const active = Object.values(snapshot.jobs).map((value) => jobSchema.parse(value)).filter((job) => job.grading_purpose === "additional" && isActiveStatus(job.status)).length;
  return { ...report, ...(gradings ? { gradings } : {}), ...(active ? { gradings_active: active } : {}), executions: report.executions.map((execution) => {
    const place = places.get(execution.trial_id ?? "");
    const entry = kind === "round" ? { ...execution, detail: { ...execution.detail!, sample_list: groupId, ...(place == null ? {} : { sample_place: place }) } } : execution;
    if (entry.trial_id && joblessTrials.has(entry.trial_id)) return { ...entry, trace_readable: false };
    return entry.trial_id && snapshot.projections[entry.trial_id] ? enrichTrace(entry, snapshot.projections[entry.trial_id]) : entry;
  }) };
}

/** Another judge's gradings in a run-group snapshot, in every current slot of the trial it grades (so a packed
 *  job stays ambiguous and keys the same configuration); they never enter `executions`. */
function additionalGradingRows<R extends { jobId: string; isCurrent?: boolean | null }>(jobs: Record<string, unknown>, rows: readonly R[]): R[] {
  const slotsOfTrial = new Map<string, R[]>();
  for (const row of rows) {
    // A replaced attempt's output is no longer the run's, so neither is a grading of it.
    if (row.isCurrent === false) continue;
    const job = jobSchema.parse(jobs[row.jobId]);
    // A current operator Regrade re-judged its root's output, so a grading of that root keys this slot too.
    const root = job.grading_purpose !== "additional" && job.graded_trial_of ? [job.graded_trial_of] : [];
    for (const id of [...job.trial_ids, ...root]) slotsOfTrial.set(id, [...(slotsOfTrial.get(id) ?? []), row]);
  }
  return Object.entries(jobs).flatMap(([jobId, value]) => {
    const job = jobSchema.parse(value);
    const slots = job.grading_purpose === "additional" && job.graded_trial_of ? slotsOfTrial.get(job.graded_trial_of) ?? [] : [];
    return slots.map((slot) => ({ ...slot, jobId }));
  });
}

const traceDetailSchema = z.object({
  repo: z.string().nullable().optional(),
  branch: z.string().nullable().optional(),
  commit: z.string().nullable().optional(),
  sandbox_mode: z.string().nullable().optional(),
});

const traceProjectionSchema = metricsReportSchema.shape.executions.element.pick({
  trace_status: true, trace_steps: true, trace_metadata: true, metrics: true,
  tools: true, inner_tools: true, commands: true, action_counts: true, action_types: true, exit_codes: true,
}).partial().extend({
  trace_metadata: metricsReportSchema.shape.executions.element.shape.trace_metadata.nullable().transform(/** The API also sends null for absent metadata. */ (value) => value ?? undefined),
  detail: traceDetailSchema.nullable().optional().transform(/** Absent or null detail carries no environment metadata. */ (value) => value ?? undefined),
  step_metrics: z.record(z.string(), z.object({ turns: z.number(), tool_calls: z.number() })).optional(),
});

/** Merge trace measurements without overwriting covered indexed measurements. */
function mergeMetrics(
  indexed: ExecutionMetrics["metrics"],
  trace: ExecutionMetrics["metrics"] | undefined,
): ExecutionMetrics["metrics"] {
  if (!trace) return indexed;
  const merged = { ...indexed };
  for (const [key, value] of Object.entries(trace)) {
    const existing = merged[key];
    if (existing && existing.value != null && existing.covered === existing.eligible) continue;
    merged[key] = value;
  }
  return merged;
}

/** Backfill missing ATIF v2 environment fields on detail without overwriting indexed values. */
function mergeTraceDetail(
  detail: ExecutionMetrics["detail"],
  traceDetail: z.infer<typeof traceDetailSchema> | undefined,
  metadata: ExecutionMetrics["trace_metadata"],
): ExecutionMetrics["detail"] {
  if (!detail) return detail;
  const repo = traceDetail?.repo ?? metadata?.repo;
  const branch = traceDetail?.branch ?? metadata?.branch;
  const commit = traceDetail?.commit ?? metadata?.commit;
  const sandboxMode = traceDetail?.sandbox_mode ?? metadata?.sandbox_mode;
  if (repo == null && branch == null && commit == null && sandboxMode == null) return detail;
  return {
    ...detail,
    repo: detail.repo ?? repo ?? null,
    branch: detail.branch ?? branch ?? null,
    commit: detail.commit ?? commit ?? null,
    sandbox_mode: detail.sandbox_mode ?? sandboxMode ?? null,
  };
}

/** Merge only trace measurements into the indexed execution, retaining source provenance. */
function enrichTrace(entry: ExecutionMetrics, raw: unknown): ExecutionMetrics {
  const parsed = traceProjectionSchema.safeParse(raw);
  if (!parsed.success) return { ...entry, trace_status: "unavailable", trace_error: "Trace metrics were invalid; retry metrics" };
  const { step_metrics: stepMetrics, detail: traceDetail, ...projection } = parsed.data;
  const steps = entry.steps?.map((step) => ({ ...step, ...(stepMetrics?.[step.step_name] ?? (entry.steps?.length === 1 ? stepMetrics?.root : undefined)) }));
  const detail = mergeTraceDetail(entry.detail, traceDetail, projection.trace_metadata);
  return {
    ...entry, ...projection, trace_error: undefined,
    ...(detail ? { detail } : {}), ...(steps ? { steps } : {}),
    metrics: mergeMetrics(entry.metrics, projection.metrics),
  };
}

/** Authorized snapshot inputs shared by the production loader and fixture adapter. */
export interface RunObservabilitySnapshot {
  groupId: string;
  group: Pick<RunGroup, "targets">;
  rows: readonly Pick<RunGroupAttemptExecution, "jobId" | "taskId" | "targetOrdinal" | "taskOrdinal" | "sampleOrdinal" | "attemptNumber" | "failureReason" | "reasonCode" | "isCurrent">[];
  records: {
    job: (id: string) => Promise<unknown>;
    trial: (id: string) => Promise<unknown>;
    task: (id: string) => Promise<unknown>;
  };
  kind?: "run_group" | "round";
}

/** Project a batched snapshot using the established execution and configuration semantics. */
export async function projectRunObservability({ groupId, group, rows, records, kind = "run_group" }: RunObservabilitySnapshot, signal: AbortSignal): Promise<MetricsReport> {
  const jobs = new Map<string, Array<typeof rows[number]>>();
  for (const row of rows) {
    const slots = jobs.get(row.jobId);
    if (slots) slots.push(row);
    else jobs.set(row.jobId, [row]);
  }
  const executions = (await boundedMap([...jobs.values()], async (slots): Promise<ExecutionMetrics[]> => {
    const row = slots[0];
    const job = jobSchema.parse(await records.job(row.jobId));
    // A job whose slots span several targets cannot say which trial ran which target, so it reads the trial's own fields.
    const single = new Set(slots.map((slot) => slot.targetOrdinal)).size === 1;
    /** A slot field every slot of this job shares; null when they differ, since no trial says which slot it ran. */
    const agreed = <V>(pick: (slot: typeof row) => V) => (new Set(slots.map(pick)).size === 1 ? pick(row) : null);
    const target = single ? group.targets[row.targetOrdinal] : undefined;
    const promoted = { agent_version: target?.harnessVersion, judge: target?.judge, reasoning_effort: target?.reasoningEffort, model_provider: target?.modelProvider };
    const frozenConfiguration = Object.fromEntries(Object.entries(frozenJobSchema.parse(job)).filter(([, value]) => value != null).map(([key, value]) => [key === "environment" ? "execution_lane" : key, value]));
    const jobConfiguration = { ...frozenConfiguration, ...Object.fromEntries(configurationFields.flatMap((key) => job[key] != null ? [[key, job[key]]] : [])) };
    const base: ExecutionMetrics = {
      execution_id: row.jobId, trial_id: null, task_id: row.taskId, task_name: null,
      draft_revision_id: job.draft_revision_id, capability: null, harness: target?.harness ?? null,
      model: target?.modelName ?? null, outcome: job.status, reward: null, trace_status: "unavailable",
      configuration: Object.fromEntries(Object.entries({ ...promoted, ...jobConfiguration }).filter(([, value]) => value != null)),
      requested: single ? requestedTarget(group, row, frozenConfiguration) : undefined,
      // is_current agrees across a job's slots: both retry paths (operator and automatic) replace every
      // slot of a source job together in one transaction, so no job keeps some slots current and others
      // replaced (run_group_retries.py, retry_run_group_failures and schedule_automatic_run_group_retries).
      lineage: kind === "round" ? undefined : { run_group_id: groupId, job_id: row.jobId, task_ordinal: agreed((s) => s.taskOrdinal), target_ordinal: agreed((s) => s.targetOrdinal),
        sample_ordinal: agreed((s) => s.sampleOrdinal), attempt_number: agreed((s) => s.attemptNumber), is_current: agreed((s) => s.isCurrent) },
      // The launch target's credential route, when one target is unambiguous; a trial row reads its own.
      detail: { ...NO_DETAIL, credential_source: single ? target?.credentialSource ?? null : null, failure_reason: agreed((s) => s.failureReason ?? s.reasonCode ?? null),
        ...failureOf(job, job.status === "failed"), graded_trial_of: job.graded_trial_of ?? null, grading_purpose: purposeOf(job) },
      metrics: {}, tools: {}, findings: {}, criteria: [],
    };
    if (!job.trial_ids.length) {
      if (job.status !== "failed") return [];
      // A job that started and failed before a trial keeps its own times (JobSubmissionRead).
      const seconds = job.started_at && job.finished_at ? (Date.parse(job.finished_at) - Date.parse(job.started_at)) / 1000 : null;
      return [{ ...base, started_at: job.started_at ?? null, finished_at: job.finished_at ?? null,
        metrics: { wall_seconds: measured(seconds != null && Number.isFinite(seconds) && seconds >= 0 ? seconds : null, "job timestamps") } }];
    }
    return boundedMap([...new Set(job.trial_ids)], async (id) => {
      const trial = trialSchema.parse(await records.trial(id));
      const scored = trial.rewards.some((r) => r.status === "scored" && r.value != null) && !trial.rewards.some((r) => r.status === "errored");
      const failed = trial.attempt_outcome === "failed" || Boolean(trial.attempt_failure) || Boolean(trial.exception_type) || trial.rewards.some((r) => r.status === "errored") || (!scored && job.status === "failed");
      const seconds = trial.started_at && trial.finished_at ? (Date.parse(trial.finished_at) - Date.parse(trial.started_at)) / 1000 : null;
      // Quality is what the grader recorded, each scored dimension under its own name; nothing is derived.
      const quality = Object.fromEntries(trial.rewards.filter((r) => r.status === "scored" && r.value != null && r.dimension !== "reward").map((r) => [`reward:${r.dimension}`, r.value]));
      const payload = payloadDetail(trial.harbor_payload);
      const retained = trial.retained_metrics;
      return { ...base, execution_id: id, trial_id: id, task_id: trial.task_id ?? base.task_id, task_name: trial.task_name,
        harness: target?.harness ?? trial.agent_name, model: target?.modelName ?? trial.model_name,
        configuration: { ...base.configuration, ...Object.fromEntries(configurationFields.flatMap((key) => trial[key] != null ? [[key, trial[key]]] : [])) },
        started_at: trial.started_at, finished_at: trial.finished_at,
        outcome: failed ? "failed" : scored ? "scored" : "ungraded", reward: trial.reward ?? null, solved: trial.solved ?? null,
        criteria: trial.criterion_results.filter((c) => c.status === "scored").map((c) => ({ dimension: c.dimension, criterion_id: c.criterion_id, name: c.criterion_name ?? c.criterion_id, score: c.score, ...(c.description ? { description: c.description } : {}) })),
        rewards: Object.fromEntries(trial.rewards.map((r) => [r.dimension, r.value])),
        // Ingest stores a step's grading error as an errored `<step>/<dimension>` reward (collect_reward_errors).
        // The trial read carries no error scope, so a root error named after a recorded step
        // would mark that step too. That needs a root verifier dimension spelled `<step>/...` in a multi-step
        // task; disambiguating it needs a scope field on the API's reward rows.
        steps: payload.steps.map((step) => (step.status !== "errored" && trial.rewards.some((r) => r.status === "errored" && r.dimension.startsWith(`${step.step_name}/`))
          ? { ...step, status: "errored" } : step)),
        criterion_results: trial.criterion_results.map((c) => ({ dimension: c.dimension, criterion_id: c.criterion_id, weight: c.weight, score: c.score, status: c.status,
          kind: c.kind, judge_agent: c.judge_agent, judge_model: c.judge_model, attempts: c.attempts, description: c.description, error: c.error })),
        detail: { credential_source: trial.credential_source, reported_agent: trial.agent_name, reported_agent_version: trial.reported_agent_version,
          resolved_model: trial.resolved_model_name, estimated_cost_usd: retained?.estimated_cost_usd ?? null,
          estimate_coverage: retained?.estimated_cost_usd != null ? `${retained.estimated_trajectories}/${retained.total_trajectories}` : null,
          pricing_basis: retained?.pricing_basis ?? null, setup_seconds: payload.setup_seconds, agent_setup_seconds: payload.agent_setup_seconds,
          verifier_seconds: payload.verifier_seconds,
          // Ingest copies a job's whole gateway usage into each trial (scope "job"); it is a trial's own only when the job ran one.
          ...(payload.gateway_scope === "job" && new Set(job.trial_ids).size > 1
            ? { gateway_requests: null, gateway_failed_requests: null }
            : { gateway_requests: payload.gateway_requests, gateway_failed_requests: payload.gateway_failed_requests }),
          failure_reason: failed ? base.detail!.failure_reason : null, reward_dimension: trial.reward_dimension ?? null,
          // Review finding (a null class drops a failure from every count) does not hold: null marks a void or unscored trial,
          // which `roleOf` counts in `ungraded` and the board counts neither as a score nor as an agent failure.
          ...failureOf(job, failed, trial.failure_class), graded_trial_of: job.graded_trial_of ?? null, grading_purpose: purposeOf(job) },
        metrics: {
          ...Object.fromEntries(Object.entries(quality).map(([key, value]) => [key, measured(value, "recorded reward dimension")])),
          input_tokens: measured(trial.n_input_tokens, "indexed trial"), output_tokens: measured(trial.n_output_tokens, "indexed trial"),
          cached_tokens: measured(trial.n_cache_tokens, "indexed trial"),
          cache_write_tokens: measured(trial.n_cache_write_tokens, "indexed trial"),
          reasoning_tokens: measured(trial.n_reasoning_tokens, "indexed trial"),
          ttft_p50_ms: measured(trial.ttft_p50_ms, "indexed trial"),
          ttft_p90_ms: measured(trial.ttft_p90_ms, "indexed trial"),
          cost_usd: measured(trial.cost_usd, trial.cost_measurement_source ?? "indexed trial"),
          wall_seconds: measured(seconds != null && seconds >= 0 ? seconds : null, "trial timestamps"),
          agent_execution_seconds: agentSeconds(trial.harbor_payload),
        },
        findings: { error_type: trial.attempt_failure?.code ?? trial.exception_type, weaknesses: trial.attempt_failure?.message ? [trial.attempt_failure.message]
          // A grading failure with no attempt failure still names its cause: the first errored reward's.
          : trial.rewards.flatMap((r) => (r.status === "errored" && r.error ? [`${r.dimension}: ${r.error}`] : [])).slice(0, 1) },
      };
    });
  })).flat();
  await nameFromTasks(executions, signal, records.task);
  return { schema: 1, extractor_version: 1, scope: "Current indexed trial observations", executions };
}

/** Batch cold trace reads, coalesce progress, and publish the complete report without replacing indexed usage. */
export async function loadRunTraces(report: MetricsReport, signal?: AbortSignal, progress?: (report: MetricsReport) => void): Promise<MetricsReport> {
  const current = new Map<string, ExecutionMetrics>();
  let timer: ReturnType<typeof setTimeout> | undefined;
  let stopped = false;
  /** Retire pending progress on abort or settlement, including late in-flight completions. */
  const stopProgress = () => { stopped = true; if (timer !== undefined) clearTimeout(timer); timer = undefined; };
  /** Coalesce completed trials before allocating a full progress report. */
  const queueProgress = () => {
    if (!progress || stopped || timer !== undefined) return;
    timer = setTimeout(() => {
      timer = undefined;
      if (!stopped) progress({ ...report, executions: report.executions.map((e) => current.get(e.execution_id) ?? e) });
    }, 100);
  };
  signal?.addEventListener("abort", stopProgress, { once: true });
  try {
    const executions = await boundedMap(report.executions, async (entry) => {
      signal?.throwIfAborted();
      // An answered read is not asked again; a failed one is.
      if (!entry.trial_id || entry.trace_readable === false || entry.trace_status === "available" || entry.trace_failed === false) return entry;
      let enriched = entry;
      /** One try at this trace, in one of the export's places. */
      const ask = () => exportRead(async () => {
        const response = await fetch(`${API_BASE_URL}/observability/trials/${entry.trial_id}/trace-metrics`, { signal });
        if (!response.ok) throw new ApiRequestError(`Trace metrics failed (${response.status})`, response.status);
        const wire = z.object({ state: z.enum(["available", "unavailable", "pending"]), projection: z.unknown().optional(), reason: z.string().optional() }).parse(await response.json());
        if (wire.state === "available") traceProjectionSchema.parse(wire.projection);
        return wire;
      });
      try {
        let wire = await ask().catch((error) => {
          // A refusal and an ended sign-in would only be given again.
          if (signal?.aborted || refusedRun(error) || (error as { status?: unknown }).status === 401) throw error;
          return null;
        });
        // A failed read, and a source that changed under one, are asked once more.
        if (!wire || wire.state === "pending") wire = await ask();
        if (wire.state === "available") {
          enriched = enrichTrace(entry, wire.projection);
          if (enriched.trace_status !== "available" && !enriched.trace_error) enriched.trace_error = "Some step traces are not available yet";
        } else {
          enriched = { ...entry, trace_error: wire.reason === "projection_limit" ? "Some traces are malformed or exceed chart limits. Raw evidence remains available." : wire.state === "pending" ? "Trace evidence changed; retry metrics" : "Trace metrics are unavailable; retry when evidence is ready" };
        }
        enriched = { ...enriched, trace_failed: wire.state === "pending" };
      } catch (error) {
        if (signal?.aborted) throw error;
        // A 403 or 404 is no failed read: this reader has no figures there.
        enriched = { ...entry, trace_error: "Trace metrics could not be loaded", trace_failed: !refusedRun(error) };
      }
      signal?.throwIfAborted();
      current.set(entry.execution_id, enriched);
      queueProgress();
      return enriched;
    });
    signal?.throwIfAborted();
    const complete = { ...report, executions };
    if (current.size) progress?.(complete);
    return complete;
  } finally {
    stopProgress();
    signal?.removeEventListener("abort", stopProgress);
  }
}
