import { z } from "zod";
import { answerKeyCriteria, judgeMetrics } from "./judge-metrics";
import { toolUsage } from "./tool-activity";
import { trialWireSchema } from "./client";
import { fetchRunGroup, fetchRunGroupLineage } from "./run-groups-client";
import { API_BASE_URL } from "@/lib/api-base";
import type { ExecutionMetrics, MetricsReport } from "./observability";

/** Read existing authorized APIs; observability never launches or changes an analysis. */
async function read(path: string, signal: AbortSignal): Promise<unknown> {
  const response = await fetch(`${API_BASE_URL}${path}`, { signal });
  if (!response.ok) throw new Error(`Observability read failed (${response.status}): ${path}`);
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
const configurationFields = ["agent_name", "reasoning_effort", "agent_version", "reported_agent_version", "model_provider", "resolved_model_name", "judge", "verifier_environment_mode", "task_digest"] as const;
const configurationSchema = trialWireSchema.pick({ agent_name: true, reasoning_effort: true, agent_version: true, reported_agent_version: true, model_provider: true, resolved_model_name: true, judge: true, verifier_environment_mode: true, task_digest: true }).partial();
const frozenJobSchema = z.object({
  environment: z.string().nullable().optional(),
  model_quantization: z.string().nullable().optional(), judge_model_quantization: z.string().nullable().optional(),
  model_sampling: z.record(z.string(), z.union([z.number(), z.string()])).nullable().optional(),
  judge_model_sampling: z.record(z.string(), z.union([z.number(), z.string()])).nullable().optional(),
  model_load_settings: z.record(z.string(), z.union([z.string(), z.array(z.string())])).optional(),
  model_parallel_slots: z.number().int().nullable().optional(),
});
const jobSchema = z.object({ trial_ids: z.array(z.string()), status: z.string(), draft_revision_id: z.string().nullable().optional() })
  .extend(configurationSchema.shape).extend(frozenJobSchema.shape);
const taskSchema = z.object({ org: z.string(), name: z.string() });

/** Name executions no trial named from their task read, once per task; a refused or deleted task stays unnamed. */
async function nameFromTasks(executions: ExecutionMetrics[], signal: AbortSignal): Promise<void> {
  const unnamed = [...new Set(executions.flatMap((e) => !e.task_name && e.task_id ? [e.task_id] : []))];
  // A failed task read only costs a label: the row keeps its task UUID, which shows the name is
  // missing, while scores, costs and timings stay intact. Failing the whole Analyze load over
  // one label would hide every measurement, so any non-abort error falls back here.
  const names = new Map((await boundedMap(unnamed, async (id) => {
    try { const task = taskSchema.parse(await read(`/tasks/${id}`, signal)); return [id, `${task.org}/${task.name}`] as const; } catch (error) { if (signal.aborted) throw error; return [id, null] as const; }
  })));
  for (const e of executions) if (!e.task_name && e.task_id) e.task_name = names.get(e.task_id) ?? null;
}
const trialSchema = trialWireSchema.extend({ reward: z.number().nullable().optional(), harbor_payload: z.unknown().optional() });
// Each phase parses on its own, so one step that never started stays uncovered instead of voiding the rest.
const phaseSchema = z.object({ started_at: z.string(), finished_at: z.string() }).nullable().optional().catch(null);
const stepSchema = z.object({ agent_execution: phaseSchema }).passthrough().catch({ agent_execution: null });
const payloadSchema = z.object({ agent_execution: phaseSchema, step_results: z.array(stepSchema).optional().catch(undefined) }).passthrough();

/** Elapsed seconds of a recorded phase; malformed, unordered or absent timestamps stay unknown. */
function phaseSeconds(phase: z.infer<typeof phaseSchema>): number | null {
  const seconds = phase ? (Date.parse(phase.finished_at) - Date.parse(phase.started_at)) / 1000 : NaN;
  return Number.isFinite(seconds) && seconds >= 0 ? seconds : null;
}

/** Agent time from Harbor's phase timings: the whole run, or the sum of each step's agent execution. */
function agentSeconds(payload: unknown) {
  const parsed = payloadSchema.safeParse(payload);
  if (!parsed.success) return measured(null, "result.agent_execution");
  const whole = phaseSeconds(parsed.data.agent_execution);
  const steps = parsed.data.step_results ?? [];
  if (whole != null || !steps.length) return measured(whole, "result.agent_execution");
  const parts = steps.map((step) => phaseSeconds(step.agent_execution)).filter((n): n is number => n != null);
  return { value: parts.length ? parts.reduce((a, b) => a + b, 0) : null, source: "result.step_results.agent_execution", covered: parts.length, eligible: steps.length };
}

/** Project recorded trials and failed launch slots, matching saved analysis execution counts. */
export async function fetchRunObservability(groupId: string, signal: AbortSignal): Promise<MetricsReport> {
  const group = await fetchRunGroup(groupId, signal);
  const rows = [];
  let cursor: string | null = null;
  do {
    const page = await fetchRunGroupLineage(groupId, { limit: 200, cursor }, signal);
    rows.push(...page.items);
    cursor = page.nextCursor;
  } while (cursor);
  const jobs = new Map<string, typeof rows>();
  for (const row of rows) {
    const slots = jobs.get(row.jobId);
    if (slots) slots.push(row);
    else jobs.set(row.jobId, [row]);
  }
  const executions = (await boundedMap([...jobs.values()], async (slots): Promise<ExecutionMetrics[]> => {
    const row = slots[0];
    const job = jobSchema.parse(await read(`/jobs/${row.jobId}`, signal));
    const target = slots.length === 1 ? group.targets[row.targetOrdinal] : undefined;
    const promoted = { agent_version: target?.harnessVersion, judge: target?.judge, reasoning_effort: target?.reasoningEffort, model_provider: target?.modelProvider };
    const frozenConfiguration = Object.fromEntries(Object.entries(frozenJobSchema.parse(job)).filter(([, value]) => value != null).map(([key, value]) => [key === "environment" ? "execution_lane" : key, value]));
    const jobConfiguration = { ...frozenConfiguration, ...Object.fromEntries(configurationFields.flatMap((key) => job[key] != null ? [[key, job[key]]] : [])) };
    const base: ExecutionMetrics = {
      execution_id: row.jobId, trial_id: null, task_id: row.taskId, task_name: null,
      draft_revision_id: job.draft_revision_id, capability: null, harness: target?.harness ?? null,
      model: target?.modelName ?? null, outcome: job.status, reward: null, trace_status: "unavailable",
      configuration: Object.fromEntries(Object.entries({ ...promoted, ...jobConfiguration }).filter(([, value]) => value != null)),
      metrics: {}, tools: {}, findings: {}, criteria: [],
    };
    if (!job.trial_ids.length) return job.status === "failed" ? [base] : [];
    return boundedMap([...new Set(job.trial_ids)], async (id) => {
      const trial = trialSchema.parse(await read(`/trials/${id}`, signal));
      const scored = trial.rewards.some((r) => r.status === "scored" && r.value != null) && !trial.rewards.some((r) => r.status === "errored");
      const failed = trial.attempt_outcome === "failed" || Boolean(trial.attempt_failure) || Boolean(trial.exception_type) || trial.rewards.some((r) => r.status === "errored") || (!scored && job.status === "failed");
      const seconds = trial.started_at && trial.finished_at ? (Date.parse(trial.finished_at) - Date.parse(trial.started_at)) / 1000 : null;
      /** Read only explicit scored reward dimensions. */
      const rewardDimension = (name: string) => trial.rewards.find((r) => r.dimension === name && r.status === "scored")?.value ?? null;
      const quality = judgeMetrics(rewardDimension("recall"), rewardDimension("findings"), answerKeyCriteria(trial.criterion_results).map((c) => ({ name: c.criterion_id, value: c.score, status: c.status, error: c.error })));
      return { ...base, execution_id: id, trial_id: id, task_id: trial.task_id ?? base.task_id, task_name: trial.task_name,
        harness: target?.harness ?? trial.agent_name, model: target?.modelName ?? trial.model_name,
        configuration: { ...base.configuration, ...Object.fromEntries(configurationFields.flatMap((key) => trial[key] != null ? [[key, trial[key]]] : [])) },
        started_at: trial.started_at, finished_at: trial.finished_at,
        outcome: failed ? "failed" : scored ? "scored" : "ungraded", reward: trial.reward ?? null,
        criteria: trial.criterion_results.filter((c) => c.status === "scored").map((c) => ({ dimension: c.dimension, criterion_id: c.criterion_id, name: c.criterion_name ?? c.criterion_id, score: c.score, ...(c.description ? { description: c.description } : {}) })),
        metrics: {
          ...Object.fromEntries(Object.entries(quality).map(([key, value]) => [key, measured(value, "indexed recall rubric and findings reward")])),
          input_tokens: measured(trial.n_input_tokens, "indexed trial"), output_tokens: measured(trial.n_output_tokens, "indexed trial"),
          cached_tokens: measured(trial.n_cache_tokens, "indexed trial"), cost_usd: measured(trial.cost_usd, trial.cost_measurement_source ?? "indexed trial"),
          wall_seconds: measured(seconds != null && seconds >= 0 ? seconds : null, "trial timestamps"),
          agent_execution_seconds: agentSeconds(trial.harbor_payload),
        },
        findings: { error_type: trial.attempt_failure?.code ?? trial.exception_type, weaknesses: trial.attempt_failure?.message ? [trial.attempt_failure.message] : [] },
      };
    });
  })).flat();
  await nameFromTasks(executions, signal);
  return { schema: 1, extractor_version: 1, scope: "Current indexed trial observations", executions };
}

const traceWaiters: (() => void)[] = [];
let traceReaders = 0;

/** Bound trace downloads across selected runs; cancellation stops queued work. */
async function withTraceSlot<T>(signal: AbortSignal | undefined, read: () => Promise<T>): Promise<T> {
  if (traceReaders >= 4) await new Promise<void>((resolve) => traceWaiters.push(resolve));
  else traceReaders++;
  try { signal?.throwIfAborted(); return await read(); }
  finally { const next = traceWaiters.shift(); if (next) next(); else traceReaders--; }
}

/** Enrich primary traces automatically; retain indexed usage and expose trace totals separately. */
export async function loadRunTraces(report: MetricsReport, signal?: AbortSignal): Promise<MetricsReport> {
  const { fetchRecordedTrajectory } = await import("./trial-stream");
  const { deriveRun } = await import("@/lib/atif");
  let unreadable = 0;
  const executions = await boundedMap(report.executions, async (entry) => {
    signal?.throwIfAborted();
    if (!entry.trial_id) return entry;
    try {
      const recorded = await withTraceSlot(signal, () => fetchRecordedTrajectory(entry.trial_id!, signal));
      signal?.throwIfAborted();
      if (recorded?.kind !== "trajectory") { unreadable++; return entry; }
      const trajectory = { ...recorded.trajectory, steps: recorded.trajectory.steps.filter((s) => !("is_copied_context" in s && s.is_copied_context)) };
      const derived = deriveRun(trajectory);
      const usage = toolUsage(trajectory.steps.flatMap((s) => s.tool_calls ?? []));
      const modelSteps = trajectory.steps.filter((s) => s.source === "agent");
      const calls = modelSteps.flatMap((s) => s.llm_call_count != null ? [s.llm_call_count] : []);
      const metrics = { ...entry.metrics,
        trace_cost_usd: measured(trajectory.final_metrics?.total_cost_usd ?? null, "primary ATIF final_metrics.total_cost_usd"),
        tool_calls: measured(derived.summary.toolCallCount, "primary ATIF trace"),
        steps: measured(derived.summary.stepCount, "primary ATIF trace"),
        llm_calls: { value: calls.length ? calls.reduce((a, b) => a + b, 0) : null, source: "ATIF steps", covered: calls.length, eligible: modelSteps.length },
      };
      return { ...entry,
        trace_steps: modelSteps.map((step, i) => ({ turn: i + 1, input_tokens: step.metrics?.prompt_tokens ?? null,
          output_tokens: step.metrics?.completion_tokens ?? null, cached_tokens: step.metrics?.cached_tokens ?? null, cost_usd: step.metrics?.cost_usd ?? null })),
        trace_metadata: { schema_version: trajectory.schema_version, agent: trajectory.agent.name,
          version: trajectory.agent.version ?? null, model: trajectory.agent.model_name ?? null },
        trace_status: "available" as const, metrics,
        tools: Object.fromEntries(derived.tools.map((t) => [t.name, t.calls])), inner_tools: usage.tools, commands: usage.commands,
      };
    } catch (error) { if (signal?.aborted) throw error; unreadable++; return entry; }
  });
  return { ...report, scope: `${report.scope}; primary trace reads requested (${unreadable} absent, truncated or unreadable)`, executions };
}
