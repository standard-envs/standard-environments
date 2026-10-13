import { describe, expect, it } from "vitest";
import { retainedCostLabel, retainedMetricsSchema, retainedTokenLabel, retainedRunCostsLabel } from "./retained-metrics";

const partial = retainedMetricsSchema.parse({ total_trajectories: 8, observed_trajectories: 8, estimated_cost_usd: 0.498696, estimated_trajectories: 6, known_prompt_tokens: 4747516, prompt_tokens_covered_trajectories: 6 });

describe("retained usage labels", () => {
  it("shows estimated cost and missing trajectory coverage", () => {
    expect(retainedCostLabel(null, partial)).toBe("$0.4987 estimated · partial (6/8 trajectories)");
    expect(retainedTokenLabel(null, partial, "prompt")).toBe("4,747,516 · partial (6/8 trajectories)");
  });

  it("keeps a complete recorded cost ahead of estimates", () => {
    expect(retainedCostLabel(0.75, { ...partial, cost_usd_covered_trajectories: 8 })).toBe("$0.75");
  });

  it("does not describe unknown usage as zero", () => {
    expect(retainedCostLabel(null)).toBe("Not recorded");
    expect(retainedTokenLabel(null, partial, "completion")).toBe("—");
  });
});


it("marks additional missing inventory without inventing a trajectory count", () => {
  const mixed = { ...partial, estimated_trajectories: 8, missing_trajectory_inventory: true };
  expect(retainedCostLabel(null, mixed)).toBe("$0.4987 estimated · partial (8/8 trajectories + unreported usage)");
});

it("labels partial recorded subtotals even when an API supplies a summed cost", () => {
  const measured = { ...partial, estimated_cost_usd: null, known_cost_usd: 0.25, cost_usd_covered_trajectories: 6 };
  expect(retainedCostLabel(0.25, measured)).toBe("$0.2500 recorded · partial (6/8 trajectories)");
});

it("keeps task inspector totals unknown or partial rather than imputing zero", () => {
  expect(retainedRunCostsLabel([{ costUsd: null }])).toBe("Not recorded");
  expect(retainedRunCostsLabel([{ costUsd: 0.25 }, { costUsd: null }])).toBe("$0.25 recorded · partial (1/2 runs)");
  expect(retainedRunCostsLabel([{ costUsd: null, retainedMetrics: partial }])).toBe("$0.4987 estimated · partial (1/1 runs)");
});

it("identifies a recorded job aggregate without inventing complete token usage", () => {
  const recorded = retainedMetricsSchema.parse({ ...partial, known_cost_usd: 1.5, cost_usd_covered_trajectories: 8, estimated_cost_usd: null, recorded_cost_scope: "job" });
  expect(retainedCostLabel(1.5, recorded)).toBe("$1.50 recorded · aggregate");
  expect(retainedTokenLabel(null, recorded, "prompt")).toBe("4,747,516 · partial (6/8 trajectories)");
});


/** Recorded receipts retain currency authority while token inventory stays partial. */
it("keeps recorded aggregate money ahead of incomplete inventory", () => {
  const recorded = retainedMetricsSchema.parse({ ...partial, known_cost_usd: 0.7, cost_usd_covered_trajectories: 8, recorded_cost_scope: "job", missing_trajectory_inventory: true });
  expect(retainedCostLabel(0.7, recorded)).toBe("$0.70 recorded · aggregate");
  expect(retainedTokenLabel(null, recorded, "prompt")).toBe("4,747,516 · partial (6/8 trajectories + unreported usage)");
  expect(retainedRunCostsLabel([{ costUsd: 0.7, retainedMetrics: recorded }])).toBe("$0.70 recorded");
  expect(retainedRunCostsLabel([{ costUsd: 0.7, retainedMetrics: recorded }, { costUsd: null }])).toBe("$0.70 recorded · partial (1/2 runs)");
});
