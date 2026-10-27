import { afterEach, expect, it, vi } from "vitest";

import { configurationKey, metricsReportSchema } from "./observability";
import { loadRunTraces, snapshotReport } from "./run-observability";

const GROUP = "11111111-1111-4111-8111-111111111111";
const TASK = "22222222-2222-4222-8222-222222222222";
const JOB = "33333333-3333-4333-8333-333333333333";
const TRIAL = "44444444-4444-4444-8444-444444444444";
const SLOT = "55555555-5555-4555-8555-555555555555";
const BENCHMARK = "66666666-6666-4666-8666-666666666666";
const DIGEST = `sha256:${"a".repeat(64)}`;

/** Release the snapshot transport stub after each production-wire case. */
afterEach(() => vi.unstubAllGlobals());

/** A production-shaped snapshot must preserve metrics without refetching warm traces. */
it("loads a run-group snapshot through the production wire parser and reuses warm traces", async () => {
  const projection = {
    trace_status: "available",
    trace_steps: [{ turn: 1, input_tokens: 100, output_tokens: 0, cached_tokens: 80, cost_usd: null }],
    metrics: { trace_cost_usd: { value: 0.4, covered: 1, eligible: 1, source: "primary ATIF final_metrics.total_cost_usd" } },
    tools: { exec: 2 }, inner_tools: { exec_command: 2 }, commands: { rg: 2 },
  };
  const fetcher = vi.fn(async () => Response.json({
    group: {
      group_id: GROUP, dataset_id: null, custom_benchmark_id: BENCHMARK,
      dataset_manifest_digest: DIGEST, task_set_digest: DIGEST,
      comparison_fingerprint: { version: "ge.comparison-fingerprint/v1", digest: DIGEST },
      selected_task_count: 1, total_task_count: 1, target_count: 1,
      n_attempts: 1, planned_trial_count: 1, submitted_by: "dev-contributor",
      created_at: "2026-10-12T12:00:00Z", environment: "gcpbatch",
      targets: [{ harness: "codex", harness_version: "0.162.1", model_name: "openai/gpt-6-luna",
        reasoning_effort: "high", model_provider: "openai", credential_source: null,
        judge: { backend: "rewardkit", model: "judge-model", effort: "medium" } }],
      children: [{ task_id: TASK, job_id: JOB, status: "succeeded" }],
      progress: { queued_count: 0, running_count: 0, terminal_count: 1, succeeded_count: 1, failed_count: 0, cancelled_count: 0 },
      attempts: { complete_count: 1, scored_count: 1, void_count: 0, unscored_count: 0, total_count: 1 },
      elapsed_seconds: 60, cost_usd: 0.5, harbor_aggregates: [],
    },
    lineage: [{ slot_id: SLOT, task_id: TASK, task_ordinal: 0, target_ordinal: 0, sample_ordinal: 0,
      attempt_number: 0, job_id: JOB, predecessor_job_id: null, status: "succeeded", reason_code: null,
      failure_reason: null, operator_retry_reason: null, next_attempt_at: null, automatic_retry_decision: null,
      automatic_retry_state: "not_applicable", automatic_retry_error: null, automatic_retry_evaluated_at: null, is_current: true }],
    jobs: { [JOB]: { status: "succeeded", trial_ids: [TRIAL], environment: "gcpbatch",
      draft_revision_id: null, model_sampling: { temperature: 0.2 }, model_load_settings: {} } },
    trials: { [TRIAL]: { trial_id: TRIAL, task_id: TASK, task_name: null, task_digest: DIGEST,
      agent_name: "codex", agent_version: "0.162.1", model_name: "openai/gpt-6-luna", model_provider: "openai",
      reasoning_effort: "high", exception_type: null, started_at: "2026-10-12T12:00:00Z",
      finished_at: "2026-10-12T12:01:00Z", cost_usd: 0.5, n_input_tokens: 100,
      n_output_tokens: 0, n_cache_tokens: 80, reward: 1, reward_dimension: "reward",
      rewards: [{ dimension: "reward", value: 1, status: "scored", error: null }], criterion_results: [], harbor_payload: {} } },
    tasks: { [TASK]: { org: "private-review", name: "find-regression", digest: DIGEST } },
    projections: { [TRIAL]: projection },
  }));
  vi.stubGlobal("fetch", fetcher);
  const signal = new AbortController().signal;

  const report = metricsReportSchema.parse(await stubbedSnapshot("run_group", signal));

  expect(report.executions).toHaveLength(1);
  expect(report.executions[0]).toMatchObject({
    execution_id: TRIAL, trial_id: TRIAL, task_id: TASK, task_name: "private-review/find-regression",
    harness: "codex", model: "openai/gpt-6-luna", outcome: "scored", reward: 1,
    configuration: { agent_version: "0.162.1", reasoning_effort: "high", model_provider: "openai",
      execution_lane: "gcpbatch", model_sampling: { temperature: 0.2 }, task_digest: DIGEST },
    requested: { harness: "codex", harness_version: "0.162.1", model: "openai/gpt-6-luna",
      reasoning_effort: "high", judge_backend: "rewardkit", judge_model: "judge-model", judge_effort: "medium" },
    lineage: { run_group_id: GROUP, job_id: JOB, task_ordinal: 0, target_ordinal: 0, sample_ordinal: 0, attempt_number: 0 },
    trace_status: "available", trace_steps: projection.trace_steps,
    tools: projection.tools, inner_tools: projection.inner_tools, commands: projection.commands,
    metrics: { cost_usd: { value: 0.5 }, trace_cost_usd: { value: 0.4 },
      input_tokens: { value: 100 }, output_tokens: { value: 0 }, wall_seconds: { value: 60 } },
  });
  await loadRunTraces(report, signal);
  expect(fetcher).toHaveBeenCalledTimes(1);
});

const GRADING_JOB = "77777777-7777-4777-8777-777777777777";
const GRADING_TRIAL = "88888888-8888-4888-8888-888888888888";
const REGRADE_JOB = "99999999-9999-4999-8999-999999999999";
const REGRADE_TRIAL = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const TARGET = { harness: "codex", harness_version: "0.162.1", model_name: "openai/gpt-6-luna", reasoning_effort: "high", model_provider: "openai",
  credential_source: null, judge: { backend: "codex", model: "gpt-5.4", effort: null } };
/** One lineage row of JOB's slot, as the snapshot serves it. */
const slotRow = (overrides: Record<string, unknown> = {}) => ({ slot_id: SLOT, task_id: TASK, task_ordinal: 0, target_ordinal: 0, sample_ordinal: 0,
  attempt_number: 0, job_id: JOB, predecessor_job_id: null, status: "succeeded", reason_code: null, failure_reason: null, operator_retry_reason: null,
  next_attempt_at: null, automatic_retry_decision: null, automatic_retry_state: "not_applicable", automatic_retry_error: null,
  automatic_retry_evaluated_at: null, is_current: true, ...overrides });

/** An additional job in the snapshot projects into `gradings` in its graded run's slot, never into `executions`. */
it("reads another judge's grading of a slot run into gradings, keyed to that run's configuration", async () => {
  const report = await gradingSnapshot([slotRow()], [TARGET]);

  expect(report.executions.map((e) => e.trial_id)).toEqual([TRIAL]);
  expect(report.gradings?.map((e) => [e.trial_id, e.reward, e.detail?.graded_trial_of, e.detail?.grading_purpose])).toEqual([[GRADING_TRIAL, 0.5, TRIAL, "additional"]]);
  expect(report.gradings![0].configuration?.judge).toEqual({ backend: "claude", model: "sonnet", effort: null });
  expect(report.gradings![0].lineage).toMatchObject({ run_group_id: GROUP, job_id: GRADING_JOB, task_ordinal: 0, sample_ordinal: 0 });
  expect(configurationKey(report.gradings![0])).toBe(configurationKey(report.executions[0]));
});

it("leaves out another judge's grading of a replaced slot attempt", async () => {
  const report = await gradingSnapshot([slotRow({ is_current: false })], [TARGET]);

  expect(report.gradings ?? []).toEqual([]);
});

it("keys a grading of the root to the slot its operator Regrade now holds", async () => {
  // The Regrade replaced the slot's execution; it re-judged TRIAL's own output, so a grading of TRIAL stays.
  const report = await gradingSnapshot([slotRow({ is_current: false }), slotRow({ job_id: REGRADE_JOB, attempt_number: 1 })], [TARGET], true);

  expect(report.executions.map((e) => [e.trial_id, e.lineage?.is_current])).toEqual([[TRIAL, false], [REGRADE_TRIAL, true]]);
  expect(report.gradings?.map((e) => [e.trial_id, e.detail?.graded_trial_of, e.lineage?.attempt_number])).toEqual([[GRADING_TRIAL, TRIAL, 1]]);
});

it("counts another judge's gradings still queued or running, so Analyze polls until they land", async () => {
  expect((await gradingSnapshot([slotRow()], [TARGET], false, "running")).gradings_active).toBe(1);
  expect((await gradingSnapshot([slotRow()], [TARGET])).gradings_active).toBeUndefined();
});

it("reads another judge's grading of a round member into gradings, never into executions", async () => {
  const report = await gradingSnapshot([], [TARGET], false, "succeeded", "round");

  expect(report.executions.map((e) => e.trial_id)).toEqual([TRIAL]);
  expect(report.gradings?.map((e) => [e.trial_id, e.detail?.graded_trial_of, e.detail?.grading_purpose])).toEqual([[GRADING_TRIAL, TRIAL, "additional"]]);
});

it("names no target for a grading of a job whose slots span two targets", async () => {
  const report = await gradingSnapshot([slotRow(), slotRow({ slot_id: crypto.randomUUID(), target_ordinal: 1 })], [TARGET, { ...TARGET, model_name: "openai/gpt-6-sol" }]);

  expect(report.gradings?.map((e) => [e.trial_id, e.lineage?.target_ordinal, e.requested])).toEqual([[GRADING_TRIAL, null, undefined]]);
});

/** Stub the snapshot endpoint with JOB's `lineage` rows over `targets` plus one additional grading of TRIAL, and read it;
 *  `regraded` adds an operator Regrade of TRIAL (observability._regraded_trials names its root in `graded_trial_of`). */
async function gradingSnapshot(lineage: unknown[], targets: unknown[], regraded = false, gradingStatus = "succeeded", kind: "run_group" | "round" = "run_group") {
  /** A trial read as the snapshot serves it, graded by `judge`. */
  const trial = (id: string, reward: number, judge: Record<string, unknown>) => ({ trial_id: id, task_id: TASK, task_name: null, task_digest: DIGEST,
    agent_name: "codex", agent_version: "0.162.1", model_name: "openai/gpt-6-luna", model_provider: "openai", reasoning_effort: "high",
    exception_type: null, started_at: "2026-10-12T12:00:00Z", finished_at: "2026-10-12T12:01:00Z", cost_usd: null, n_input_tokens: null,
    n_output_tokens: null, n_cache_tokens: null, reward, reward_dimension: "reward", judge,
    rewards: [{ dimension: "reward", value: reward, status: "scored", error: null }], criterion_results: [], harbor_payload: {} });
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({
    // A round snapshot carries no run group and no lineage (observability._resolve_target).
    group: kind === "round" ? null : { group_id: GROUP, dataset_id: null, custom_benchmark_id: BENCHMARK, dataset_manifest_digest: DIGEST, task_set_digest: DIGEST,
      comparison_fingerprint: { version: "ge.comparison-fingerprint/v1", digest: DIGEST }, selected_task_count: 1, total_task_count: 1, target_count: targets.length,
      n_attempts: 1, planned_trial_count: 1, submitted_by: "dev-contributor", created_at: "2026-10-12T12:00:00Z", environment: "docker",
      targets,
      children: [{ task_id: TASK, job_id: JOB, status: "succeeded" }],
      progress: { queued_count: 0, running_count: 0, terminal_count: 1, succeeded_count: 1, failed_count: 0, cancelled_count: 0 },
      attempts: { complete_count: 1, scored_count: 1, void_count: 0, unscored_count: 0, total_count: 1 }, elapsed_seconds: 60, cost_usd: null, harbor_aggregates: [] },
    lineage,
    // observability._with_additional_gradings: the grading's job names the run it grades and its purpose.
    jobs: { [JOB]: { status: "succeeded", trial_ids: [TRIAL], environment: "docker", graded_trial_of: null, grading_purpose: "replace" },
      // A queued or running grading has no trial yet, as the snapshot serves it.
      [GRADING_JOB]: { status: gradingStatus, trial_ids: gradingStatus === "succeeded" ? [GRADING_TRIAL] : [], environment: "docker", graded_trial_of: TRIAL, grading_purpose: "additional" },
      ...(regraded ? { [REGRADE_JOB]: { status: "succeeded", trial_ids: [REGRADE_TRIAL], environment: "docker", graded_trial_of: TRIAL, grading_purpose: "replace" } } : {}) },
    trials: { [TRIAL]: trial(TRIAL, 1, { backend: "codex", model: "gpt-5.4", effort: null }),
      [GRADING_TRIAL]: trial(GRADING_TRIAL, 0.5, { backend: "claude", model: "sonnet", effort: null }),
      ...(regraded ? { [REGRADE_TRIAL]: trial(REGRADE_TRIAL, 0.7, { backend: "codex", model: "gpt-5.4", effort: null }) } : {}) },
    tasks: { [TASK]: { org: "private-review", name: "find-regression", digest: DIGEST } },
    projections: {},
  })));

  return metricsReportSchema.parse(await stubbedSnapshot(kind, new AbortController().signal));
}

/** The stubbed snapshot response projected as a *kind* snapshot, as the trial-set reader projects one. */
async function stubbedSnapshot(kind: "run_group" | "round", signal: AbortSignal) {
  return snapshotReport(await (await fetch("/observability/snapshot")).json(), GROUP, kind, signal);
}
