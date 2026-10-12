import { describe, expect, it } from "vitest";
import { totalTokens, matchedTasks, metricMaximum, metricSummary, metricTotal, metricsReportSchema, scoredMean, type ExecutionMetrics } from "./observability";

/** A minimal trace projection in the Python extractor's wire shape. */
function execution(task: string, reward: number | null, outcome = "scored"): ExecutionMetrics {
  return { execution_id: `${task}-${reward}`, trial_id: null, task_id: task, task_name: "same name", capability: "Coding", harness: "codex", model: "m", outcome, reward, trace_status: "unavailable", configuration: {}, metrics: {}, tools: {}, findings: {}, criteria: [] };
}

describe("benchmark observability", () => {
  it("averages count recall across measured trials without adding missing grades", () => {
    const rows = [execution("a", 1), execution("b", 0), execution("c", null)];
    rows[0].metrics.key_recall = { value: 1, source: "judge", covered: 1, eligible: 1 };
    rows[1].metrics.key_recall = { value: 0.5, source: "judge", covered: 1, eligible: 1 };
    expect(metricSummary(rows, "key_recall")).toEqual({ value: 0.75, covered: 2, eligible: 3 });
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
  expect(totalTokens([a, b])).toEqual({ value: null, covered: 0, eligible: 2 });
  a.metrics.output_tokens = { value: 0, covered: 1, eligible: 1, source: "indexed" };
  expect(totalTokens([a, b])).toEqual({ value: 100, covered: 1, eligible: 2 });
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
