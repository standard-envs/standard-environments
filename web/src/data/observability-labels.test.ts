import { expect, it, vi } from "vitest";
import { configurationLabels } from "./observability-labels";
import { configurationKey, metricsReportSchema } from "./observability";

/** Two recorded configurations share their model, harness and effort but differ in judge. */
function report() {
  return metricsReportSchema.parse({ schema: 1, extractor_version: 1, scope: "test", executions: ["judge-a", "judge-b"].map((judge) => ({
    execution_id: judge, trial_id: judge, task_id: "task", task_name: "Review task", capability: null, model: "gpt-6-luna", harness: "codex", configuration: { agent_version: "0.162.1", reasoning_effort: "high", judge }, outcome: "scored", reward: 1, trace_status: "unavailable", metrics: {}, tools: {}, findings: {},
  })) });
}

/** Otherwise identical configurations expose their recorded distinguishing field. */
it("names actual configuration differences without anonymous config ordinals", () => {
  const labels = [...configurationLabels(report()).values()];
  expect(labels).toEqual(["gpt-6-luna · codex@0.162.1 · high · judge: judge-a", "gpt-6-luna · codex@0.162.1 · high · judge: judge-b"]);
});

/** Same-name configuration buckets should serialize fields once per member, not per pair. */
it("keeps label work linear for hundreds of same-name configurations", () => {
  const base = report().executions[0];
  const executions = Array.from({ length: 200 }, (_, index) => ({
    ...base, execution_id: `trial-${index}`, configuration: { ...base.configuration, judge: `judge-${index}` },
  }));
  const stringify = vi.spyOn(JSON, "stringify");
  let calls: number;
  let labels: Map<string, string>;
  try {
    labels = configurationLabels({ executions });
    calls = stringify.mock.calls.length;
  } finally {
    stringify.mockRestore();
  }
  expect(labels.size).toBe(executions.length);
  expect([...labels.values()][199]).toBe("gpt-6-luna · codex@0.162.1 · high · judge: judge-199");
  expect(calls).toBeLessThanOrEqual(executions.length * 20);
});

/** Bucketing must preserve insertion order and the distinction between absent and null fields. */
it("keeps differing fields local to each display name and preserves missing-value labels", () => {
  const base = report().executions[0];
  const common = { agent_version: "0.162.1", reasoning_effort: "high" };
  const executions = [
    { ...base, configuration: common },
    { ...base, model: "other-model", configuration: { ...common, model_sampling: { temperature: .9 } } },
    { ...base, configuration: { ...common, model_sampling: null } },
    { ...base, configuration: { ...common, model_sampling: { temperature: .2 } } },
    { ...base, configuration: common },
  ];
  const labels = configurationLabels({ executions });
  expect([...labels.keys()]).toEqual(executions.slice(0, 4).map(configurationKey));
  expect([...labels.values()]).toEqual([
    "gpt-6-luna · codex@0.162.1 · high · model sampling: not recorded",
    "other-model · codex@0.162.1 · high",
    "gpt-6-luna · codex@0.162.1 · high · model sampling: not recorded",
    'gpt-6-luna · codex@0.162.1 · high · model sampling: {"temperature":0.2}',
  ]);
});

/** A default key reads the level its own trials ran at; the key, which matches on the request, never moves. */
it("names a default configuration by the level its trials ran at, without changing its key", () => {
  /** A trial row as the report writes it, at this level. */
  const trial = (id: string, level: string | undefined) => ({
    execution_id: id, trial_id: id, task_id: "task", task_name: "Review task", capability: null, model: "claude-haiku-5-5", harness: "claude-code",
    comparison: { model: "claude-haiku-5-5", harness: "claude-code", harness_version: "2.1.309", reasoning_effort: "provider_default" },
    configuration: { reasoning_effort: "provider_default", ...(level ? { effective_reasoning_effort: level } : {}) },
    outcome: "graded", reward: 1, trace_status: "unavailable", metrics: {}, tools: {}, findings: {},
  });
  /** The configuration key of a report holding one trial at this level. */
  const keyOf = (level: string | undefined) => configurationKey(metricsReportSchema.parse({ schema: 1, extractor_version: 1, scope: "t", executions: [trial("a", level)] }).executions[0]);
  expect(keyOf("medium")).toBe(keyOf(undefined));
  /** The label a report's trials at these levels share. */
  const labelled = (levels: (string | undefined)[]) => [...configurationLabels(metricsReportSchema.parse({ schema: 1, extractor_version: 1, scope: "t", executions: levels.map((level, i) => trial(`t${i}`, level)) })).values()];
  expect(labelled(["medium", "medium"])).toEqual(["claude-haiku-5-5 · claude-code@2.1.309 · medium"]);
  expect(labelled(["medium", "low"])).toEqual(["claude-haiku-5-5 · claude-code@2.1.309 · Mixed (low, medium)"]);
  expect(labelled([undefined])).toEqual(["claude-haiku-5-5 · claude-code@2.1.309 · default effort"]);
});
