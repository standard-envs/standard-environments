import { describe, expect, it } from "vitest";
import { configurationKey, fiveNumber, quantile, metricsReportSchema, type ExecutionMetrics } from "./observability";

/** A minimal trace projection in the Python extractor's wire shape. */
function execution(task: string, reward: number | null, outcome = "scored"): ExecutionMetrics {
  return { execution_id: `${task}-${reward}`, trial_id: null, task_id: task, task_name: "same name", capability: "Coding", harness: "codex", model: "m", outcome, reward, trace_status: "unavailable", configuration: {}, metrics: {}, tools: {}, findings: {}, criteria: [] };
}

describe("benchmark observability", () => {
  it("rejects incompatible metric versions rather than displaying misleading results", () => {
    expect(() => metricsReportSchema.parse({ schema: 2, extractor_version: 2, scope: "benchmark", executions: [] })).toThrow();
  });
  it("summarises a distribution", () => {
    expect(fiveNumber([4, 1, 3, 2])).toEqual([1, 1.75, 2.5, 3.25, 4]);
    expect(fiveNumber([])).toBeNull();
    expect([quantile([4, 1, 3, 2], .5), quantile([10, 20], .95), quantile([], .5)]).toEqual([2.5, 19.5, null]);
  });
});

describe("per-task resource summaries", () => {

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
