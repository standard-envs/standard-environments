import outcomeCases from "../../../packages/plugins/run-analysis/tests/fixtures/execution_outcomes.json";
import { afterEach, expect, it, vi } from "vitest";
import { configurationKey, metricsReportSchema } from "./observability";
import { fetchRunGroup, fetchRunGroupLineage } from "./run-groups-client";
import { fetchRunObservability, loadRunTraces } from "./run-observability";

const TASK = "11111111-1111-4111-8111-111111111111";
const TRIAL = "22222222-2222-4222-8222-222222222222";
const JOB = "33333333-3333-4333-8333-333333333333";
vi.mock("./run-groups-client", () => ({
  fetchRunGroup: vi.fn(async () => ({ targets: [{ harness: "codex", modelName: "model" }], environment: "gcpbatch" })),
  fetchRunGroupLineage: vi.fn(async () => ({ items: [{ jobId: JOB, taskId: TASK, targetOrdinal: 0 }], nextCursor: null })),
}));
afterEach(() => vi.unstubAllGlobals());

it("retains a graded timeout and distinguishes missing telemetry from measured zero", async () => {
  vi.stubGlobal("fetch", vi.fn(async (path: string) => new Response(JSON.stringify(path.includes("/jobs/") ? {
    trial_ids: [TRIAL], status: "succeeded",
  } : {
    trial_id: TRIAL, task_id: TASK, agent_name: "codex", model_name: "model", exception_type: null,
    started_at: "2026-10-12T12:00:00Z", finished_at: "2026-10-12T12:01:00Z", cost_usd: null,
    n_input_tokens: 0, n_output_tokens: 0, reward: 0.5, attempt_outcome: null,
    rewards: [{ dimension: "reward", value: 0.5, status: "scored", error: null }],
    criterion_results: [{ dimension: "recall", criterion_id: "bug-1", criterion_name: "Bug", score: 1, status: "scored", weight: 1, passed: true, raw: null, reasoning: null, description: null, error: null, attempts: 1, kind: null, judge_agent: null, judge_model: null }],
  }), { status: 200 })));
  const report = await fetchRunObservability("group", new AbortController().signal);
  expect(report.executions[0]).toMatchObject({ outcome: "scored", reward: 0.5 });
  expect(report.executions[0].metrics.cost_usd).toMatchObject({ value: null, covered: 0 });
  expect(report.executions[0].metrics.input_tokens).toMatchObject({ value: 0, covered: 1 });
  expect(report.executions[0].metrics.wall_seconds.value).toBe(60);
  expect(metricsReportSchema.parse(report).executions[0].criteria).toEqual([{ dimension: "recall", criterion_id: "bug-1", name: "Bug", score: 1 }]);
});

vi.mock("./trial-stream", () => ({ fetchRecordedTrajectory: vi.fn(async () => ({ kind: "trajectory", trajectory: {
  schema_version: "ATIF-v1.7", agent: { name: "codex", version: "0.162.1" }, final_metrics: { total_cost_usd: .4 },
  steps: [{ step_id: 1, source: "agent", is_copied_context: true, metrics: { prompt_tokens: 999 } },
    { step_id: 2, source: "agent", metrics: { prompt_tokens: 100, completion_tokens: 0 } },
    { step_id: 3, source: "agent", metrics: {} }],
} })) }));

it("keeps cost sources separate and preserves missing turn usage while excluding copied context", async () => {
  const { metricsReportSchema } = await import("./observability");
  const report = metricsReportSchema.parse({ schema: 1, extractor_version: 1, scope: "test", executions: [{
    execution_id: TRIAL, trial_id: TRIAL, task_id: TASK, task_name: null, capability: null, harness: "codex", model: null,
    outcome: "scored", reward: 0, trace_status: "unavailable", tools: {}, findings: {},
    metrics: { cost_usd: { value: .5, covered: 1, eligible: 1, source: "model_gateway_snapshot" } },
  }] });
  const result = (await loadRunTraces(report)).executions[0];
  expect(result.metrics.cost_usd.value).toBe(.5);
  expect(result.metrics.trace_cost_usd.value).toBe(.4);
  expect(result.trace_steps).toEqual([
    { turn: 1, input_tokens: 100, output_tokens: 0, cached_tokens: null, cost_usd: null },
    { turn: 2, input_tokens: null, output_tokens: null, cached_tokens: null, cost_usd: null },
  ]);
});


it("expands a shared job once and retains each trial's own recorded configuration", async () => {
  const groupBy = Object.getOwnPropertyDescriptor(Map, "groupBy");
  Object.defineProperty(Map, "groupBy", { configurable: true, value: undefined });
  try {
    const second = "44444444-4444-4444-8444-444444444444";
    vi.mocked(fetchRunGroup).mockResolvedValueOnce({ targets: [{ harness: "codex", modelName: "first" }, { harness: "claude", modelName: "second" }], environment: "gcpbatch" } as never);
    vi.mocked(fetchRunGroupLineage).mockResolvedValueOnce({ items: [0, 1].map((targetOrdinal) => ({ jobId: JOB, taskId: TASK, targetOrdinal, sampleOrdinal: 0,
      ...(targetOrdinal === 0 ? { failureReason: "launch_failed" } : {}) })), nextCursor: null } as never);
    const fetcher = vi.fn(async (path: string) => new Response(JSON.stringify(path.includes("/jobs/") ? {
      trial_ids: [TRIAL, second], status: "succeeded",
    } : {
      trial_id: path.endsWith(TRIAL) ? TRIAL : second, task_id: TASK,
      agent_name: path.endsWith(TRIAL) ? "codex" : "claude", model_name: path.endsWith(TRIAL) ? "first" : "second",
      agent_version: "recorded-version", reasoning_effort: path.endsWith(TRIAL) ? "low" : "high", exception_type: null, started_at: null, finished_at: null,
      cost_usd: path.endsWith(TRIAL) ? 2 : 3, n_input_tokens: 100,
    }), { status: 200 }));
    vi.stubGlobal("fetch", fetcher);
    const report = await fetchRunObservability("group", new AbortController().signal);
    expect(report.executions).toHaveLength(2);
    expect(report.executions.map((e) => [e.trial_id, e.harness, e.model, e.configuration.agent_version, e.configuration.reasoning_effort])).toEqual([
      [TRIAL, "codex", "first", "recorded-version", "low"], [second, "claude", "second", "recorded-version", "high"],
    ]);
    expect(report.executions.reduce((sum, e) => sum + e.metrics.cost_usd.value!, 0)).toBe(5);
    expect(report.executions.reduce((sum, e) => sum + e.metrics.input_tokens.value!, 0)).toBe(200);
    expect(fetcher.mock.calls.filter(([path]) => path.includes("/jobs/"))).toHaveLength(1);
    // No trial says which slot it ran: fields the slots share stay, the rest are unknown.
    expect(report.executions.map((e) => [e.lineage?.target_ordinal, e.lineage?.sample_ordinal, e.detail?.failure_reason])).toEqual([[null, 0, null], [null, 0, null]]);
  } finally {
    if (groupBy) Object.defineProperty(Map, "groupBy", groupBy);
    else Reflect.deleteProperty(Map, "groupBy");
  }
});


it("shows the agent-reported provider and resolved revision without splitting the requested configuration", async () => {
  const identities = [
    { model_provider: "openai", resolved_model_name: "model-2026-10-01" },
    { model_provider: "openai", resolved_model_name: "model-2026-10-12" },
    { model_provider: "other", resolved_model_name: "model-2026-10-12" },
  ];
  const executions = [];
  for (const identity of identities) {
    vi.stubGlobal("fetch", vi.fn(async (path: string) => new Response(JSON.stringify(path.includes("/jobs/") ? {
      trial_ids: [TRIAL], status: "succeeded",
    } : {
      trial_id: TRIAL, task_id: TASK, agent_name: "codex", model_name: "model", ...identity,
      exception_type: null, started_at: null, finished_at: null, cost_usd: null,
    }), { status: 200 })));
    const report = await fetchRunObservability("group", new AbortController().signal);
    expect(report.executions[0].configuration).toMatchObject(identity);
    executions.push(report.executions[0]);
  }
  expect(executions.map((e) => e.model)).toEqual(["model", "model", "model"]);
  expect(new Set(executions.map(configurationKey)).size).toBe(1);
  // Saved analyses carry no requested target, so their rows keep keying on what was recorded.
  expect(new Set(executions.map((e) => configurationKey({ ...e, requested: undefined }))).size).toBe(3);
});

it("rejects with the abort reason when a multi-step trial's step reads are cancelled", async () => {
  const { fetchRecordedTrajectory } = await import("./trial-stream");
  const { metricsReportSchema } = await import("./observability");
  /** A recorded Harbor step result with no timings. */
  const step = (step_name: string) => ({ step_name, status: "scored", exception_type: null, input_tokens: null, cached_tokens: null, output_tokens: null, cost_usd: null, agent_seconds: null, verifier_seconds: null, rewards: {} });
  const report = metricsReportSchema.parse({ schema: 1, extractor_version: 1, scope: "test", executions: [{
    execution_id: TRIAL, trial_id: TRIAL, task_id: TASK, task_name: null, capability: null, harness: "codex", model: null,
    outcome: "scored", reward: 0, trace_status: "unavailable", metrics: {}, tools: {}, findings: {}, steps: [step("security"), step("tests")],
  }] });
  const controller = new AbortController();
  const fetcher = vi.mocked(fetchRecordedTrajectory);
  const original = fetcher.getMockImplementation()!;
  fetcher.mockClear();
  fetcher.mockImplementation((_id, signal) => new Promise((_resolve, reject) => {
    signal?.addEventListener("abort", () => reject(signal.reason), { once: true });
  }));
  try {
    const loading = loadRunTraces(report, controller.signal).catch((error) => error);
    await vi.waitFor(() => expect(fetcher).toHaveBeenCalledTimes(2));
    controller.abort();
    // A cancelled read is not an unreadable step: the whole load rejects, publishing no partial trace.
    expect(await loading).toBe(controller.signal.reason);
  } finally {
    fetcher.mockImplementation(original);
  }
});

it("aborts active trace reads, skips cancelled queued reads and frees slots for the next run", async () => {
  const { fetchRecordedTrajectory } = await import("./trial-stream");
  const { metricsReportSchema } = await import("./observability");
  const report = metricsReportSchema.parse({ schema: 1, extractor_version: 1, scope: "test", executions: Array.from({ length: 4 }, (_, i) => ({
    execution_id: `trial-${i}`, trial_id: `trial-${i}`, task_id: TASK, task_name: null, capability: null, harness: "codex", model: null,
    outcome: "scored", reward: 0, trace_status: "unavailable", metrics: {}, tools: {}, findings: {},
  })) });
  const controller = new AbortController();
  const rejects: ((reason: unknown) => void)[] = [];
  const fetcher = vi.mocked(fetchRecordedTrajectory);
  const original = fetcher.getMockImplementation()!;
  fetcher.mockClear();
  fetcher.mockImplementation((_id, signal) => new Promise((_resolve, reject) => {
    rejects.push(reject);
    signal?.addEventListener("abort", () => reject(signal.reason), { once: true });
  }));
  const active = loadRunTraces(report, controller.signal).catch((error) => error);
  const queuedController = new AbortController();
  let queued: Promise<unknown> | undefined;
  try {
    await vi.waitFor(() => expect(fetcher).toHaveBeenCalledTimes(4));
    queued = loadRunTraces(report, queuedController.signal).catch((error) => error);
    await new Promise((resolve) => setTimeout(resolve, 0));
    queuedController.abort();
    expect(fetcher.mock.calls.every(([, signal]) => signal === controller.signal)).toBe(true);
    controller.abort();
    expect(await active).toBe(controller.signal.reason);
    expect(await queued).toBe(queuedController.signal.reason);
    expect(fetcher).toHaveBeenCalledTimes(4);
    fetcher.mockResolvedValue(null);
    await loadRunTraces(report);
    expect(fetcher).toHaveBeenCalledTimes(8);
  } finally {
    controller.abort();
    queuedController.abort();
    rejects.forEach((reject) => reject(controller.signal.reason));
    await active;
    await queued;
    fetcher.mockImplementation(original);
  }
});


it.each(["pending", "running", "succeeded", "cancelled", "failed"])(
  "matches saved execution policy for a %s job without a trial", async (status) => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ trial_ids: [], status }), { status: 200 })));
    const report = await fetchRunObservability("group", new AbortController().signal);
    expect(report.executions).toHaveLength(status === "failed" ? 1 : 0);
    if (status === "failed") expect(report.executions[0]).toMatchObject({ execution_id: JOB, trial_id: null, outcome: "failed" });
  },
);


it.each(outcomeCases)("shares the extractor outcome: $name", async (example) => {
  vi.stubGlobal("fetch", vi.fn(async (path: string) => new Response(JSON.stringify(path.includes("/jobs/") ? {
    trial_ids: [TRIAL], status: example.job_status,
  } : { trial_id: TRIAL, task_id: TASK, agent_name: "codex", model_name: "model", exception_type: null,
    started_at: null, finished_at: null, cost_usd: null, ...example.trial }), { status: 200 })));
  const report = await fetchRunObservability("group", new AbortController().signal);
  expect(report.executions[0].outcome).toBe(example.outcome);
  expect(report.executions[0].reward).toBe("reward" in example.trial ? example.trial.reward : null);
});

it("preserves retained configuration fields with trial-over-job-over-target precedence", async () => {
  const judge = { backend: "rewardkit", model: "retained-judge", effort: "high" };
  const retained = { agent_name: "recorded-agent", agent_version: "trial-version", reported_agent_version: "reported-version",
    model_provider: "retained-provider", resolved_model_name: "revision", judge, reasoning_effort: "high",
    verifier_environment_mode: "isolated", task_digest: "sha256:task" };
  /** Read a trial that recorded the given verifier mode; the job API (JobSubmissionRead) carries none. */
  async function projected(mode: string) {
    vi.mocked(fetchRunGroup).mockResolvedValueOnce({ targets: [{ harness: "codex", modelName: "alias", harnessVersion: "target-version", reasoningEffort: "low", judge: { ...judge, model: "target-judge" } }], environment: "gcpbatch" } as never);
    vi.stubGlobal("fetch", vi.fn(async (path: string) => new Response(JSON.stringify(path.includes("/jobs/") ? {
      trial_ids: [TRIAL], status: "succeeded", agent_version: "job-version", reasoning_effort: "medium",
    } : { trial_id: TRIAL, task_id: TASK, model_name: "alias", exception_type: null, started_at: null, finished_at: null, cost_usd: null, ...retained, verifier_environment_mode: mode }), { status: 200 })));
    return (await fetchRunObservability("group", new AbortController().signal)).executions[0];
  }
  const execution = await projected("isolated");
  expect(execution.configuration).toEqual(retained);
  expect(execution.configuration).not.toHaveProperty("environment");
  const same = await projected("same");
  // The mode belongs to the task (its digest pins it), so it never splits a requested target.
  expect(configurationKey(execution)).toBe(configurationKey(same));
  const { EXECUTION_COLUMNS } = await import("./analysis-export");
  expect(EXECUTION_COLUMNS.find((c) => c.name === "verifier_environment_mode")!.read(same)).toBe("same");
  expect(configurationKey({ ...execution, requested: undefined })).not.toBe(configurationKey({ ...execution, requested: undefined, configuration: { ...retained, verifier_environment_mode: "same" } }));
});

it("omits unavailable configuration values and falls back to job then target fields", async () => {
  vi.mocked(fetchRunGroup).mockResolvedValueOnce({ targets: [{ harness: "codex", modelName: "alias", harnessVersion: "target-version", reasoningEffort: "low" }], environment: "gcpbatch" } as never);
  vi.stubGlobal("fetch", vi.fn(async (path: string) => new Response(JSON.stringify(path.includes("/jobs/") ? {
    trial_ids: [TRIAL], status: "succeeded", agent_version: "job-version", reasoning_effort: null,
  } : { trial_id: TRIAL, task_id: TASK, agent_name: "codex", model_name: "alias", agent_version: null, reasoning_effort: null,
    exception_type: null, started_at: null, finished_at: null, cost_usd: null }), { status: 200 })));
  const execution = (await fetchRunObservability("group", new AbortController().signal)).executions[0];
  expect(execution.configuration).toEqual({ agent_name: "codex", agent_version: "job-version", reasoning_effort: "low" });
});


it.each([false, true])("preserves the shared frozen job configuration contract (trial=%s)", async (withTrial) => {
  const { default: fixture } = await import("../../../packages/plugins/run-analysis/tests/fixtures/frozen_configuration.json");
  /** Read a job with or without retained trial artifacts through the real indexed projection. */
  async function projected(fields: Record<string, unknown>) {
    vi.stubGlobal("fetch", vi.fn(async (path: string) => new Response(JSON.stringify(path.includes("/jobs/") ? {
      trial_ids: withTrial ? [TRIAL] : [], status: "failed", ...fields,
    } : { trial_id: TRIAL, task_id: TASK, agent_name: "codex", model_name: "model", exception_type: null,
      started_at: null, finished_at: null, cost_usd: null }), { status: 200 })));
    return (await fetchRunObservability("group", new AbortController().signal)).executions[0];
  }
  const baseline = await projected(fixture.job);
  expect(baseline.configuration).toMatchObject(fixture.configuration);
  expect(baseline.configuration).not.toHaveProperty("environment");
  for (const [key, value] of Object.entries(fixture.changes)) expect(configurationKey(await projected({ ...fixture.job, [key]: value })), key).not.toBe(configurationKey(baseline));
  const reordered = Object.fromEntries(Object.entries(fixture.job).map(([key, value]) => [key, value && typeof value === "object" && !Array.isArray(value) ? Object.fromEntries(Object.entries(value).reverse()) : value]));
  expect(configurationKey(await projected(reordered))).toBe(configurationKey(baseline));
  expect(configurationKey(await projected({ ...fixture.job, model_load_settings: { ...fixture.job.model_load_settings, llama_extra_args: [...fixture.job.model_load_settings.llama_extra_args].reverse() } }))).not.toBe(configurationKey(baseline));
});

/** A team code-review trial shaped like recorded trial 1b5d4bba: namespaced recall criteria and per-step timings. */
const teamTrial = {
  trial_id: TRIAL, task_id: TASK, task_name: "code-review-team/vo-t01", agent_name: "codex", model_name: "model", exception_type: null,
  started_at: "2026-10-13T17:40:00Z", finished_at: "2026-10-13T18:20:00Z", cost_usd: .4, n_input_tokens: 1000, n_cache_tokens: 800, n_output_tokens: 50,
  reward: .5, attempt_outcome: null,
  rewards: [["findings", 2], ["recall", .5], ["reward", .5], ["validator/findings", 2], ["validator/recall", .5], ["architecture/findings", 4]]
    .map(([dimension, value]) => ({ dimension, value, status: "scored", error: null })),
  criterion_results: [0, 1].map((score, i) => ({ dimension: "validator/recall", criterion_id: `vo-t01-k0${i + 1}`, criterion_name: `vo-t01-k0${i + 1}`,
    score, weight: 2, passed: score === 1, raw: score ? "yes" : "no", reasoning: null, description: `Known bug ${i + 1}`, status: "scored", error: null,
    attempts: null, kind: "agent", judge_agent: "claude-code", judge_model: "claude-haiku-5-5" })),
  harbor_payload: { agent_execution: null, step_results: [
    { step_name: "security", agent_execution: { started_at: "2026-10-13T17:45:07Z", finished_at: "2026-10-13T17:50:27Z" } },
    { step_name: "tests", agent_execution: { started_at: "2026-10-13T17:50:30Z", finished_at: "2026-10-13T17:54:59Z" } },
  ] },
};

it("names failed launch slots from their task read, and reads namespaced answer keys and per-step agent time", async () => {
  const failedJob = "55555555-5555-4555-8555-555555555555", failedTask = "66666666-6666-4666-8666-666666666666";
  vi.mocked(fetchRunGroupLineage).mockResolvedValueOnce({ items: [{ jobId: failedJob, taskId: failedTask, targetOrdinal: 0 }, { jobId: JOB, taskId: TASK, targetOrdinal: 0 }], nextCursor: null } as never);
  // `JobSubmissionRead` carries no task name, so the failed slot's only source is `GET /tasks/{id}`.
  const fetchMock = vi.fn(async (path: string) => new Response(JSON.stringify(path.includes(`/jobs/${failedJob}`) ? { trial_ids: [], status: "failed", task_id: failedTask }
    : path.includes("/jobs/") ? { trial_ids: [TRIAL], status: "succeeded", task_id: TASK }
    : path.includes(`/tasks/${failedTask}`) ? { id: failedTask, org: "code-review-team", name: "vo-t02" } : teamTrial), { status: 200 }));
  vi.stubGlobal("fetch", fetchMock);
  const [failed, scored] = (await fetchRunObservability("group", new AbortController().signal)).executions;
  expect(failed).toMatchObject({ trial_id: null, outcome: "failed", task_name: "code-review-team/vo-t02" });
  expect(fetchMock.mock.calls.filter(([path]) => String(path).includes("/tasks/"))).toHaveLength(1);
  expect(scored.metrics.key_recall.value).toBe(.5);
  expect(scored.metrics.key_precision.value).toBe(.5);
  expect(scored.metrics.agent_execution_seconds).toMatchObject({ value: 320 + 269, covered: 2, eligible: 2 });
  expect(metricsReportSchema.parse({ schema: 1, extractor_version: 1, scope: "test", executions: [scored] }).executions[0].criteria[0])
    .toEqual({ dimension: "validator/recall", criterion_id: "vo-t01-k01", name: "vo-t01-k01", score: 0, description: "Known bug 1" });
});

it("prefers the whole-run agent phase over the step sum when both are recorded, as the extractor does", async () => {
  const payload = { ...teamTrial.harbor_payload, agent_execution: { started_at: "2026-10-13T17:45:00Z", finished_at: "2026-10-13T17:55:00Z" } };
  vi.stubGlobal("fetch", vi.fn(async (path: string) => new Response(JSON.stringify(path.includes("/jobs/")
    ? { trial_ids: [TRIAL], status: "succeeded" } : { ...teamTrial, harbor_payload: payload }), { status: 200 })));
  const [execution] = (await fetchRunObservability("group", new AbortController().signal)).executions;
  expect(execution.metrics.agent_execution_seconds).toEqual({ value: 600, source: "result.agent_execution", covered: 1, eligible: 1 });
});

it("keeps a failed slot's task unnamed when its task read is refused", async () => {
  vi.mocked(fetchRunGroupLineage).mockResolvedValueOnce({ items: [{ jobId: JOB, taskId: TASK, targetOrdinal: 0 }], nextCursor: null } as never);
  vi.stubGlobal("fetch", vi.fn(async (path: string) => path.includes("/tasks/") ? new Response("{}", { status: 404 })
    : new Response(JSON.stringify({ trial_ids: [], status: "failed", task_id: TASK }), { status: 200 })));
  const [failed] = (await fetchRunObservability("group", new AbortController().signal)).executions;
  expect(failed).toMatchObject({ outcome: "failed", task_id: TASK, task_name: null });
});

it("keeps job-scoped gateway counts only on a job's single trial", async () => {
  const second = "44444444-4444-4444-8444-444444444444";
  // Ingest writes the job's whole gateway usage into every trial, marked scope "job" (gateway_route.projection).
  const payload = { ...teamTrial.harbor_payload, _ge_gateway_usage: { requests: 10, failed_requests: 1, scope: "job" } };
  /** Executions of a job holding the given trials, each carrying the job-wide counts. */
  async function executions(trialIds: string[]) {
    vi.stubGlobal("fetch", vi.fn(async (path: string) => new Response(JSON.stringify(path.includes("/jobs/")
      ? { trial_ids: trialIds, status: "succeeded" } : { ...teamTrial, trial_id: path.split("/").pop(), harbor_payload: payload }), { status: 200 })));
    return (await fetchRunObservability("group", new AbortController().signal)).executions;
  }
  expect((await executions([TRIAL])).map((e) => e.detail!.gateway_requests)).toEqual([10]);
  expect((await executions([TRIAL, second])).map((e) => [e.detail!.gateway_requests, e.detail!.gateway_failed_requests])).toEqual([[null, null], [null, null]]);
});

it("calls a step whose verifier recorded no rewards ungraded", async () => {
  const [security, tests] = teamTrial.harbor_payload.step_results;
  // Harbor writes `rewards: {}` for a step its verifier never scored.
  const payload = { agent_execution: null, step_results: [{ ...security, verifier_result: { rewards: { recall: 0.5 } } }, { ...tests, verifier_result: { rewards: {} } }] };
  vi.stubGlobal("fetch", vi.fn(async (path: string) => new Response(JSON.stringify(path.includes("/jobs/")
    ? { trial_ids: [TRIAL], status: "succeeded" } : { ...teamTrial, harbor_payload: payload }), { status: 200 })));
  const [execution] = (await fetchRunObservability("group", new AbortController().signal)).executions;
  expect(execution.steps!.map((s) => [s.step_name, s.status])).toEqual([["security", "scored"], ["tests", "ungraded"]]);
});

it("leaves verifier time unknown when only some steps recorded one", async () => {
  const [security, tests] = teamTrial.harbor_payload.step_results;
  const payload = { agent_execution: null, verifier: null, step_results: [
    { ...security, verifier: { started_at: "2026-10-13T17:50:27Z", finished_at: "2026-10-13T17:50:28Z" } }, { ...tests, verifier: null },
  ] };
  vi.stubGlobal("fetch", vi.fn(async (path: string) => new Response(JSON.stringify(path.includes("/jobs/")
    ? { trial_ids: [TRIAL], status: "succeeded" } : { ...teamTrial, harbor_payload: payload }), { status: 200 })));
  const [execution] = (await fetchRunObservability("group", new AbortController().signal)).executions;
  expect(execution.steps!.map((s) => s.verifier_seconds)).toEqual([1, null]);
  expect(execution.detail!.verifier_seconds).toBeNull();
});

it("keeps the timed steps when another step never started, matching the Python extractor", async () => {
  const payload = { agent_execution: null, step_results: [
    teamTrial.harbor_payload.step_results[0],
    { step_name: "late", agent_execution: { started_at: null, finished_at: null } },
  ] };
  vi.stubGlobal("fetch", vi.fn(async (path: string) => new Response(JSON.stringify(path.includes("/jobs/")
    ? { trial_ids: [TRIAL], status: "succeeded" } : { ...teamTrial, harbor_payload: payload }), { status: 200 })));
  const [execution] = (await fetchRunObservability("group", new AbortController().signal)).executions;
  expect(execution.metrics.agent_execution_seconds).toEqual({ value: 320, source: "result.step_results.agent_execution", covered: 1, eligible: 2 });
});

it("loadRunTraces reads steps/<step>/agent/trajectory.json when the trial has no root trajectory", async () => {
  const { fetchRecordedTrajectory } = await import("./trial-stream");
  /** One agent step with `calls` shell calls, as Codex's ATIF writes it. */
  const agentStep = (id: number, calls: number) => ({ step_id: id, source: "agent", metrics: { prompt_tokens: 10 * id },
    tool_calls: Array.from({ length: calls }, (_, i) => ({ tool_call_id: `c${id}-${i}`, function_name: "shell", arguments: { cmd: "ls" } })) });
  const byStep: Record<string, unknown> = {
    "steps/security/agent/trajectory.json": [agentStep(1, 1), agentStep(2, 1)], "steps/tests/agent/trajectory.json": [agentStep(1, 0)],
  };
  const original = vi.mocked(fetchRecordedTrajectory).getMockImplementation()!;
  vi.mocked(fetchRecordedTrajectory).mockClear();
  vi.mocked(fetchRecordedTrajectory).mockImplementation((async (_id: string, _signal: unknown, path: string) => byStep[path]
    ? { kind: "trajectory", trajectory: { schema_version: "ATIF-v1.7", agent: { name: "codex", version: "0.162.1" }, steps: byStep[path] } } : null) as never);
  try {
    /** A recorded Harbor step result with no timings. */
    const step = (step_name: string) => ({ step_name, status: "scored", exception_type: null, input_tokens: null, cached_tokens: null, output_tokens: null, cost_usd: null, agent_seconds: null, verifier_seconds: null, rewards: {} });
    const report = metricsReportSchema.parse({ schema: 1, extractor_version: 1, scope: "test", executions: [{
      execution_id: TRIAL, trial_id: TRIAL, task_id: TASK, task_name: null, capability: null, harness: "codex", model: null,
      outcome: "scored", reward: 0, trace_status: "unavailable", tools: {}, findings: {}, metrics: {}, steps: [step("security"), step("tests")],
    }] });
    const result = (await loadRunTraces(report)).executions[0];
    expect(vi.mocked(fetchRecordedTrajectory).mock.calls.map(([, , path]) => path)).toEqual(["steps/security/agent/trajectory.json", "steps/tests/agent/trajectory.json"]);
    expect(result.trace_status).toBe("available");
    expect(result.steps!.map((s) => [s.step_name, s.turns, s.tool_calls])).toEqual([["security", 2, 2], ["tests", 1, 0]]);
    expect(result.metrics.tool_calls).toMatchObject({ value: 2, covered: 2, eligible: 2 });
    expect(result.trace_steps).toHaveLength(3);
    expect(result.tools).toEqual({ shell: 2 });
  } finally {
    vi.mocked(fetchRecordedTrajectory).mockImplementation(original);
  }
});

it("counts tools named like object properties across a multi-step trial's traces", async () => {
  const { fetchRecordedTrajectory } = await import("./trial-stream");
  /** One agent step calling each tool in `names` once. */
  const agentStep = (names: string[]) => ({ step_id: 1, source: "agent", metrics: { prompt_tokens: 10 },
    tool_calls: names.map((function_name, i) => ({ tool_call_id: `c${i}`, function_name, arguments: {} })) });
  const byStep: Record<string, unknown> = {
    "steps/security/agent/trajectory.json": [agentStep(["toString", "__proto__"])], "steps/tests/agent/trajectory.json": [agentStep(["toString", "__proto__"])],
  };
  const original = vi.mocked(fetchRecordedTrajectory).getMockImplementation()!;
  vi.mocked(fetchRecordedTrajectory).mockImplementation((async (_id: string, _signal: unknown, path: string) => byStep[path]
    ? { kind: "trajectory", trajectory: { schema_version: "ATIF-v1.7", agent: { name: "codex", version: "0.162.1" }, steps: byStep[path] } } : null) as never);
  try {
    /** A recorded Harbor step result with no timings. */
    const step = (step_name: string) => ({ step_name, status: "scored", exception_type: null, input_tokens: null, cached_tokens: null, output_tokens: null, cost_usd: null, agent_seconds: null, verifier_seconds: null, rewards: {} });
    const report = metricsReportSchema.parse({ schema: 1, extractor_version: 1, scope: "test", executions: [{
      execution_id: TRIAL, trial_id: TRIAL, task_id: TASK, task_name: null, capability: null, harness: "codex", model: null,
      outcome: "scored", reward: 0, trace_status: "unavailable", tools: {}, findings: {}, metrics: {}, steps: [step("security"), step("tests")],
    }] });
    const { tools } = (await loadRunTraces(report)).executions[0];
    expect([Object.hasOwn(tools, "__proto__") && tools["__proto__"], tools.toString]).toEqual([2, 2]);
  } finally {
    vi.mocked(fetchRecordedTrajectory).mockImplementation(original);
  }
});

it("a missing step trajectory leaves turns unknown, and a one-step trial reads its step's trajectory", async () => {
  const { fetchRecordedTrajectory } = await import("./trial-stream");
  const { EXECUTION_COLUMNS } = await import("./analysis-export");
  /** One agent step with `calls` shell calls, as Codex's ATIF writes it. */
  const agentStep = (id: number, calls: number) => ({ step_id: id, source: "agent", metrics: { prompt_tokens: 10 * id },
    tool_calls: Array.from({ length: calls }, (_, i) => ({ tool_call_id: `c${id}-${i}`, function_name: "shell", arguments: { cmd: "ls" } })) });
  const byPath: Record<string, unknown> = { "steps/security/agent/trajectory.json": [agentStep(1, 1)], "steps/review/agent/trajectory.json": [agentStep(1, 2), agentStep(2, 0)] };
  const original = vi.mocked(fetchRecordedTrajectory).getMockImplementation()!;
  vi.mocked(fetchRecordedTrajectory).mockImplementation((async (_id: string, _signal: unknown, path: string) => byPath[path]
    ? { kind: "trajectory", trajectory: { schema_version: "ATIF-v1.7", agent: { name: "codex", version: "0.162.1" }, steps: byPath[path] } } : null) as never);
  /** A recorded Harbor step result with no timings. */
  const step = (step_name: string) => ({ step_name, status: "scored", exception_type: null, input_tokens: null, cached_tokens: null, output_tokens: null, cost_usd: null, agent_seconds: null, verifier_seconds: null, rewards: {} });
  /** A scored trial with the given recorded steps. */
  const trial = (id: string, steps: ReturnType<typeof step>[]) => ({ execution_id: id, trial_id: id, task_id: TASK, task_name: null, capability: null, harness: "codex", model: null,
    outcome: "scored", reward: 0, trace_status: "unavailable", tools: {}, findings: {}, metrics: {}, steps });
  const turns = EXECUTION_COLUMNS.find((c) => c.name === "turns")!;
  try {
    const report = metricsReportSchema.parse({ schema: 1, extractor_version: 1, scope: "test",
      executions: [trial("11111111-1111-4111-8111-111111111111", [step("security"), step("tests")]), trial("22222222-2222-4222-8222-222222222222", [step("review")])] });
    const [partial, single] = (await loadRunTraces(report)).executions;
    expect(partial.steps!.map((s) => [s.step_name, s.turns ?? null])).toEqual([["security", 1], ["tests", null]]);
    expect(turns.read(partial)).toBeNull();
    expect(single.steps!.map((s) => [s.step_name, s.turns, s.tool_calls])).toEqual([["review", 2, 2]]);
    expect(turns.read(single)).toBe(2);
  } finally {
    vi.mocked(fetchRecordedTrajectory).mockImplementation(original);
  }
});

it("keeps the steps that read when another step's read fails", async () => {
  const { fetchRecordedTrajectory } = await import("./trial-stream");
  const original = vi.mocked(fetchRecordedTrajectory).getMockImplementation()!;
  vi.mocked(fetchRecordedTrajectory).mockImplementation((async (_id: string, _signal: unknown, path: string) => {
    if (path.includes("tests")) throw new Error("artifact read failed");
    return { kind: "trajectory", trajectory: { schema_version: "ATIF-v1.7", agent: { name: "codex" }, steps: [{ step_id: 1, source: "agent", tool_calls: [] }] } };
  }) as never);
  /** A recorded Harbor step result with no timings. */
  const step = (step_name: string) => ({ step_name, status: "scored", exception_type: null, input_tokens: null, cached_tokens: null, output_tokens: null, cost_usd: null, agent_seconds: null, verifier_seconds: null, rewards: {} });
  try {
    const report = metricsReportSchema.parse({ schema: 1, extractor_version: 1, scope: "test", executions: [{
      execution_id: TRIAL, trial_id: TRIAL, task_id: TASK, task_name: null, capability: null, harness: "codex", model: null,
      outcome: "scored", reward: 0, trace_status: "unavailable", tools: {}, findings: {}, metrics: {}, steps: [step("security"), step("tests")],
    }] });
    const [result] = (await loadRunTraces(report)).executions;
    expect(result.steps!.map((s) => [s.step_name, s.turns ?? null])).toEqual([["security", 1], ["tests", null]]);
    // Trial totals would undercount, so the trial stays out of every trace aggregate.
    expect(result.trace_status).toBe("unavailable");
    expect(result.trace_steps).toBeUndefined();
    expect(result.tools).toEqual({});
    expect(result.metrics.steps).toEqual({ value: null, source: "primary ATIF trace", covered: 1, eligible: 2 });
    expect(result.metrics.llm_calls).toBeUndefined();
  } finally {
    vi.mocked(fetchRecordedTrajectory).mockImplementation(original);
  }
});

it("unwraps Codex code-mode exec into its tools and shell programs", async () => {
  const { default: cases } = await import("../../../packages/plugins/run-analysis/tests/fixtures/tool_usage.json");
  const { fetchRecordedTrajectory } = await import("./trial-stream");
  vi.mocked(fetchRecordedTrajectory).mockResolvedValueOnce({ kind: "trajectory", trajectory: {
    schema_version: "ATIF-v1.7", agent: { name: "codex", version: "0.162.1" },
    steps: [{ step_id: 1, source: "agent", tool_calls: cases[0].calls.map((c, i) => ({ tool_call_id: `call-${i}`, ...c })) }],
  } } as never);
  const report = metricsReportSchema.parse({ schema: 1, extractor_version: 1, scope: "test", executions: [{
    execution_id: TRIAL, trial_id: TRIAL, task_id: TASK, task_name: null, capability: null, harness: "codex", model: null,
    outcome: "scored", reward: 0, trace_status: "unavailable", tools: {}, findings: {}, metrics: {},
  }] });
  const result = (await loadRunTraces(report)).executions[0];
  expect(result.inner_tools).toEqual(cases[0].expected.tools);
  expect(result.commands).toEqual(cases[0].expected.commands);
  // Version-1 contract: `tool_calls` and `tools` count the recorded call objects, so older saved reports stay comparable.
  expect(result.tools).toEqual({ exec: 4 });
  expect(result.metrics.tool_calls.value).toBe(4);
});

it("gives saved metrics rows the steps the live projection recorded, so step traces load", async () => {
  const { withIndexedSteps } = await import("./run-observability");
  /** A recorded Harbor step result with no timings. */
  const step = (step_name: string) => ({ step_name, status: "scored", exception_type: null, input_tokens: null, cached_tokens: null, output_tokens: null, cost_usd: null, agent_seconds: null, verifier_seconds: null, rewards: {} });
  /** An execution row; ra_metrics's saved metrics.json carries no `steps`. */
  const row = (trial_id: string, steps?: ReturnType<typeof step>[]) => ({ execution_id: trial_id, trial_id, task_id: TASK, task_name: null, capability: null, harness: "codex", model: null,
    outcome: "scored", reward: 0, trace_status: "unavailable", tools: {}, findings: {}, metrics: {}, ...(steps ? { steps } : {}) });
  const saved = metricsReportSchema.parse({ schema: 1, extractor_version: 1, scope: "saved", executions: [row(TRIAL), row("other")] });
  const indexed = metricsReportSchema.parse({ schema: 1, extractor_version: 1, scope: "live", executions: [row(TRIAL, [step("security"), step("tests")])] });
  const merged = withIndexedSteps(saved, indexed);
  expect(merged.executions.map((e) => e.steps?.map((s) => s.step_name) ?? null)).toEqual([["security", "tests"], null]);
  expect(merged.scope).toBe("saved");
});
