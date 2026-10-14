import { expect, it } from "vitest";
import { configurationLabels, runColors, runLabel } from "./observability-labels";
import { metricsReportSchema } from "./observability";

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
