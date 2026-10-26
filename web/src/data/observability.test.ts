import { describe, expect, it } from "vitest";
import { cacheHitRate, configurationKey, executionTokens, fiveNumber, meanTurns, quantile, metricMean, tokenMix, matchedTasks, metricMaximum, metricSummary, metricTotal, metricsReportSchema, scoredMean, type ExecutionMetrics } from "./observability";

/** A minimal trace projection in the Python extractor's wire shape. */
function execution(task: string, reward: number | null, outcome = "scored"): ExecutionMetrics {
  return { execution_id: `${task}-${reward}`, trial_id: null, task_id: task, task_name: "same name", capability: "Coding", harness: "codex", model: "m", outcome, reward, trace_status: "unavailable", configuration: {}, metrics: {}, tools: {}, findings: {}, criteria: [] };
}

describe("benchmark observability", () => {
  it("averages a grader's recorded dimension across measured trials without adding missing grades", () => {
    const rows = [execution("a", 1), execution("b", 0), execution("c", null)];
    rows[0].metrics["reward:recall"] = { value: 1, source: "recorded reward dimension", covered: 1, eligible: 1 };
    rows[1].metrics["reward:recall"] = { value: 0.5, source: "recorded reward dimension", covered: 1, eligible: 1 };
    expect(metricSummary(rows, "reward:recall")).toEqual({ value: 0.75, covered: 2, eligible: 3 });
  });
  it("pairs immutable IDs, averages repeats, and excludes ungraded errors", () => {
    const before = [execution("a", 0), execution("a", 1), execution("a", null, "failed"), execution("old", 1)];
    const after = [execution("a", 1), execution("new", 0)];
    expect(matchedTasks(before, after)).toEqual([{ taskId: "a", name: "same name", capability: "Coding", before: 0.5, after: 1, delta: 0.5 }]);
    expect(scoredMean([execution("a", null, "failed")])).toBeNull();
  });
  it("preserves zero and distinguishes partial totals from complete coverage", () => {
    const a = execution("a", 1), b = execution("b", 1), c = execution("c", 1);
    a.metrics.cost_usd = { value: 0, source: "result", covered: 1, eligible: 1 };
    b.metrics.cost_usd = { value: 2, source: "steps", covered: 1, eligible: 3 };
    expect(metricTotal([a, b, c], "cost_usd")).toEqual({ value: 2, covered: 1, eligible: 3 });
    expect(metricTotal([c], "cost_usd").value).toBeNull();
  });
  it("rejects incompatible metric versions rather than displaying misleading results", () => {
    expect(() => metricsReportSchema.parse({ schema: 2, extractor_version: 2, scope: "benchmark", executions: [] })).toThrow();
  });
  it("labels draft changes when comparing recorded lineage of the same task", () => {
    const before = { ...execution("a", 0), draft_revision_id: "old" };
    const after = { ...execution("a", 1), draft_revision_id: "new" };
    expect(matchedTasks([before], [after])[0]).toMatchObject({ delta: 1, draftChanged: true });
    expect(matchedTasks([before], [{ ...after, draft_revision_id: "old" }])[0].draftChanged).toBeUndefined();
  });
  it("keeps an absent peak unknown and preserves a reported zero peak", () => {
    const row = execution("a", 1);
    expect(metricMaximum([row], "peak_prompt_tokens")).toBeNull();
    row.metrics.peak_prompt_tokens = { value: 0, source: "steps", covered: 1, eligible: 1 };
    expect(metricMaximum([row], "peak_prompt_tokens")).toBe(0);
  });
});

it("does not combine input-only and output-only attempts into a fabricated total", () => {
  const a = execution("a", 0), b = execution("b", 1);
  a.metrics.input_tokens = { value: 100, covered: 1, eligible: 1, source: "indexed" };
  b.metrics.output_tokens = { value: 20, covered: 1, eligible: 1, source: "indexed" };
  expect(tokenMix([a, b])).toMatchObject({ total: null, covered: 0, eligible: 2 });
  a.metrics.output_tokens = { value: 0, covered: 1, eligible: 1, source: "indexed" };
  expect(tokenMix([a, b])).toMatchObject({ total: 100, covered: 1, eligible: 2 });
});

it("shares scored-repeat pairing and draft provenance with the saved extractor", async () => {
  const { default: fixture } = await import("../../../packages/plugins/run-analysis/tests/fixtures/paired_metrics.json");
  const { metricsReportSchema, matchedTasks } = await import("./observability");
  /** Parse the same wire shape the saved report reader consumes. */
  const report = (executions: unknown) => metricsReportSchema.parse({ schema: 1, extractor_version: 1, scope: "contract", executions }).executions;
  const pairs = matchedTasks(report(fixture.baseline), report(fixture.candidate));
  expect(pairs).toHaveLength(1);
  expect(pairs[0]).toMatchObject({ taskId: fixture.expected.task_id, before: fixture.expected.baseline, after: fixture.expected.candidate, delta: fixture.expected.delta });
  expect(Boolean(pairs[0].draftChanged)).toBe(fixture.expected.draft_changed);
});

/** Attach indexed token counts to a minimal execution; null leaves the count unrecorded. */
function tokens(input: number | null, cached: number | null, output: number | null): ExecutionMetrics {
  const e = execution(`t-${input}-${cached}-${output}`, 1);
  for (const [key, value] of [["input_tokens", input], ["cached_tokens", cached], ["output_tokens", output]] as const) if (value != null) e.metrics[key] = { value, source: "indexed", covered: 1, eligible: 1 };
  return e;
}

describe("per-task resource summaries", () => {
  it("splits cached input only when every counted execution reports it", () => {
    expect(tokenMix([tokens(1000, 800, 100), tokens(500, 100, 50)])).toMatchObject({ uncachedInput: 300, cachedInput: 450, output: 75, total: 825, covered: 2, eligible: 2 });
    expect(tokenMix([tokens(1000, 800, 100), tokens(500, null, 50), tokens(10, 0, null)])).toMatchObject({ uncachedInput: null, cachedInput: null, input: 750, total: 825, covered: 2, eligible: 3 });
  });

  it("pools the cache hit rate over executions that recorded both counts", () => {
    expect(cacheHitRate([tokens(1000, 800, 1), tokens(1000, 0, 1), tokens(1000, null, 1)])).toEqual({ value: .4, covered: 2, eligible: 3 });
    expect(cacheHitRate([tokens(null, 5, 1)]).value).toBeNull();
  });

  it("treats a partially recorded trace token count as unmeasured in per-execution figures", () => {
    const partial = tokens(400, 100, 50);
    partial.metrics.input_tokens = { value: 400, source: "trajectory.steps", covered: 2, eligible: 5 };
    expect(executionTokens(partial)).toBeNull();
    expect(tokenMix([tokens(1000, 800, 100), partial])).toMatchObject({ total: 1100, covered: 1, eligible: 2 });
    expect(cacheHitRate([tokens(1000, 800, 100), partial])).toEqual({ value: .8, covered: 1, eligible: 2 });
  });

  it("leaves out executions whose cached count exceeds input, as the token split does", () => {
    expect(cacheHitRate([tokens(1000, 1200, 1), tokens(1000, 500, 1)])).toEqual({ value: .5, covered: 1, eligible: 2 });
  });

  it("counts a recorded zero-input execution as measured without dividing by zero", () => {
    expect(cacheHitRate([tokens(1000, 500, 1), tokens(0, 0, 1)])).toEqual({ value: .5, covered: 2, eligible: 2 });
    expect(cacheHitRate([tokens(0, 0, 1)])).toEqual({ value: null, covered: 1, eligible: 1 });
  });

  it("averages only complete measurements, so partially timed multi-step trials do not pull the mean down", () => {
    const full = { ...execution("a", 1), metrics: { agent_execution_seconds: { value: 600, source: "result.step_results.agent_execution", covered: 5, eligible: 5 } } };
    const partial = { ...execution("b", 1), metrics: { agent_execution_seconds: { value: 120, source: "result.step_results.agent_execution", covered: 2, eligible: 5 } } };
    expect(metricMean([full, partial], "agent_execution_seconds")).toEqual({ value: 600, covered: 1, eligible: 2 });
  });

  it("counts turns from readable traces and summarises a distribution", () => {
    const traced = { ...execution("a", 1), trace_steps: [1, 2, 3].map((turn) => ({ turn, input_tokens: null, output_tokens: null, cached_tokens: null, cost_usd: null })) };
    expect(meanTurns([traced, execution("b", 1)])).toEqual({ value: 3, covered: 1, eligible: 2 });
    expect(fiveNumber([4, 1, 3, 2])).toEqual([1, 1.75, 2.5, 3.25, 4]);
    expect(fiveNumber([])).toBeNull();
    expect([quantile([4, 1, 3, 2], .5), quantile([10, 20], .95), quantile([], .5)]).toEqual([2.5, 19.5, null]);
  });
  it("keys a failed launch slot with the scored trials of the same requested target, whatever the agent reported", () => {
    const requested = { harness: "codex", harness_version: "0.162.1", model: "alias", provider: "openai", execution_lane: "gcpbatch" };
    const failed = { ...execution("a", null, "failed"), requested, configuration: { agent_version: "0.162.1" } };
    const scored = { ...execution("b", 1), requested, configuration: { agent_name: "codex", reported_agent_version: "0.162.2", resolved_model_name: "alias-2026" } };
    // Without a requested target, the reported fields are part of the key.
    expect(configurationKey({ ...failed, requested: undefined })).not.toBe(configurationKey({ ...scored, requested: undefined }));
    expect(configurationKey(failed)).toBe(configurationKey(scored));
    expect(configurationKey(failed)).not.toBe(configurationKey({ ...scored, requested: { ...requested, harness_version: "0.163.0" } }));
    expect(configurationKey({ ...scored, requested: { z: 1, a: { y: 2, b: 3 } } })).toBe(configurationKey({ ...scored, requested: { a: { b: 3, y: 2 }, z: 1 } }));
  });
});

describe("configurationKey", () => {
  it("keys every execution of a model row together, whatever harness version each run requested", () => {
    const row = { model: "gpt-6-luna", model_provider: "openai", reasoning_effort: "high", harness: "codex", harness_version: "Mixed (0.161.0, 0.162.1)" };
    const older = { ...execution("a", 1), requested: { harness: "codex", harness_version: "0.161.0" }, comparison: row };
    const newer = { ...execution("b", 1), requested: { harness: "codex", harness_version: "0.162.1" }, comparison: row };
    expect(configurationKey(older)).toBe(configurationKey(newer));
    expect(configurationKey({ ...older, comparison: undefined })).not.toBe(configurationKey({ ...newer, comparison: undefined }));
  });
});

it("keeps a grader's signed reward dimension among an execution's recorded measurements", () => {
  const metrics = metricsReportSchema.shape.executions.element.shape.metrics;
  expect(metrics.safeParse({ "reward:margin": { value: -0.5, source: "recorded reward dimension", covered: 1, eligible: 1 } }).success).toBe(true);
});
