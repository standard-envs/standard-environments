import { expect, it, vi } from "vitest";
import { configurationLabels, runColors, runLabel } from "./observability-labels";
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

/** Display labels stay human-readable while selected run identities determine colors. */
it("uses readable configuration and date, while color depends only on run identity", () => {
  const run = { id: "run-uuid", date: "2026-10-12T12:00:00Z", label: "legacy", report: report() };
  expect(runLabel(run)).toContain("codex@0.162.1 · high");
  expect(runLabel(run)).not.toContain("run-uuid");
  expect(runColors([run.id, "other"])).toEqual(runColors(["other", run.id]));
  runColors(Array.from({ length: 20 }, (_, i) => `previous-${i}`));
  expect(new Set(runColors(["first", "ninth"]).values()).size).toBe(2);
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

/** Singleton runs still need their differences named in a comparison. */
it("uses shared configuration labels to distinguish singleton runs", () => {
  const runs = ["q4", "q8"].map((model_quantization, index) => ({
    id: `technical-id-${index}`, label: "legacy", date: "2026-10-12T12:00:00Z",
    report: { ...report(), executions: [{ ...report().executions[0],
      configuration: { ...report().executions[0].configuration, model_quantization, model_sampling: { temperature: index / 2 } },
    }] },
  }));
  const shared = configurationLabels({ executions: runs.flatMap((run) => run.report.executions) });
  const labels = runs.map((run) => runLabel(run, shared));
  expect(labels[0]).toContain("model quantization: q4");
  expect(labels[1]).toContain("model quantization: q8");
  expect(labels[0]).toContain('model sampling: {"temperature":0}');
  expect(labels[1]).toContain('model sampling: {"temperature":0.5}');
  expect(labels.every((label) => label.includes(new Date(runs[0].date).toLocaleString()))).toBe(true);
  expect(labels.join(" ")).not.toContain("technical-id");
});

/** Compared runs draw from the shared chart palette, then fall back to generated hues. */
it("colours compared runs from the shared chart palette before falling back", () => {
  const colors = runColors(Array.from({ length: 8 }, (_, i) => `run-${i}`));
  expect([...colors.values()].slice(0, 7)).toEqual(Array.from({ length: 7 }, (_, i) => `var(--chart-${i + 1})`));
  expect(colors.get("run-7")).toMatch(/^hsl\(/);
});
