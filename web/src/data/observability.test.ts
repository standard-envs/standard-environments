import { describe, expect, it } from "vitest";
import { configurationKey, quantile, metricsReportSchema, type ExecutionMetrics } from "./observability";

/** A minimal trace projection in the Python extractor's wire shape. */
function execution(task: string, reward: number | null, outcome = "scored"): ExecutionMetrics {
  return { execution_id: `${task}-${reward}`, trial_id: null, task_id: task, task_name: "same name", capability: "Coding", harness: "codex", model: "m", outcome, reward, trace_status: "unavailable", configuration: {}, metrics: {}, tools: {}, findings: {}, criteria: [] };
}

describe("benchmark observability", () => {
  it("rejects incompatible metric versions rather than displaying misleading results", () => {
    expect(() => metricsReportSchema.parse({ schema: 2, extractor_version: 2, scope: "benchmark", executions: [] })).toThrow();
  });
  it("accepts additive ATIF v2 fields under schema 1 while keeping v1 executions valid", () => {
    const v1 = execution("v1", 1);
    const v2 = {
      ...execution("v2", 1),
      trace_status: "available" as const,
      trace_metadata: { schema_version: "ATIF-v2.0", agent: "codex", version: "0.180.0", model: "gpt-6",
        document_type: "trajectories", repo: "org/repo", branch: "main", commit: "deadbeef", sandbox_mode: "docker" },
      trace_steps: [{ turn: 1, input_tokens: 100, output_tokens: 20, cached_tokens: 50, cost_usd: 0.01,
        cache_write_tokens: 30, reasoning_tokens: 10, ttft_ms: 120.5, duration_ms: 950, tool_duration_ms: 300,
        tool_errors: 0, compaction: true, cost_source: "reported", model: "gpt-6", at: "2026-10-13T00:00:00Z" }],
      action_counts: { shell: 2, file_edit: 1 },
      action_types: ["file_edit", "shell"],
      exit_codes: { "0": 2 },
    };
    const parsed = metricsReportSchema.parse({ schema: 1, extractor_version: 1, scope: "benchmark", executions: [v1, v2] });
    expect(parsed.executions[0].action_counts).toBeUndefined();
    expect(parsed.executions[1]).toMatchObject({ action_counts: { shell: 2, file_edit: 1 }, exit_codes: { "0": 2 },
      trace_metadata: { document_type: "trajectories", repo: "org/repo", sandbox_mode: "docker" } });
    expect(parsed.executions[1].trace_steps?.[0]).toMatchObject({ cache_write_tokens: 30, reasoning_tokens: 10, ttft_ms: 120.5, compaction: true });
    expect(() => metricsReportSchema.parse({ schema: 1, extractor_version: 1, scope: "benchmark",
      executions: [{ ...v2, action_counts: { shell: -1 } }] })).toThrow();
    expect(() => metricsReportSchema.parse({ schema: 1, extractor_version: 1, scope: "benchmark",
      executions: [{ ...v2, trace_steps: [{ ...v2.trace_steps[0], ttft_ms: -5 }] }] })).toThrow();
  });
  it("summarises a distribution", () => {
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
