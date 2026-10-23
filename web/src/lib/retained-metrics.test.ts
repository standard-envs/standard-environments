import { describe, expect, it, vi } from "vitest";
import { retainedCostLabel, retainedMetricsSchema, retainedTokenLabel, retainedRunCostsLabel } from "./retained-metrics";

const partial = retainedMetricsSchema.parse({ total_trajectories: 8, observed_trajectories: 8, estimated_cost_usd: 0.498696, estimated_trajectories: 6, known_prompt_tokens: 4747516, prompt_tokens_covered_trajectories: 6 });

describe("retained usage labels", () => {
  it("shows estimated cost and missing trajectory coverage", () => {
    expect(retainedCostLabel(null, partial)).toBe("$0.4987 estimated · partial (6/8 trajectories)");
    expect(retainedCostLabel(null, partial, "Not recorded", false)).toBe("$0.4987 estimated");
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
  expect(retainedRunCostsLabel([{ costUsd: 0.25 }, { costUsd: null }])).toBe("$0.25 recorded · partial (1/2 runs complete)");
  expect(retainedRunCostsLabel([{ costUsd: null, retainedMetrics: partial }])).toBe("$0.4987 estimated · partial (0/1 runs complete)");
});

it("counts fully costed runs, so every run having a partial cost does not read as complete", () => {
  const runs = [{ costUsd: null, retainedMetrics: partial }, { costUsd: null, retainedMetrics: partial }];
  expect(retainedRunCostsLabel(runs)).toBe("$0.9974 estimated · partial (0/2 runs complete)");
});

it("identifies a recorded job aggregate without inventing complete token usage", () => {
  const recorded = retainedMetricsSchema.parse({ ...partial, known_cost_usd: 1.5, cost_usd_covered_trajectories: 8, estimated_cost_usd: null, recorded_cost_scope: "job" });
  expect(retainedCostLabel(1.5, recorded)).toBe("$1.50");
  expect(retainedTokenLabel(null, recorded, "prompt")).toBe("4,747,516 · partial (6/8 trajectories)");
});


/** Recorded receipts retain currency authority while token inventory stays partial. */
it("keeps recorded aggregate money ahead of incomplete inventory", () => {
  const recorded = retainedMetricsSchema.parse({ ...partial, known_cost_usd: 0.7, cost_usd_covered_trajectories: 8, recorded_cost_scope: "job", missing_trajectory_inventory: true });
  expect(retainedCostLabel(0.7, recorded)).toBe("$0.70");
  expect(retainedTokenLabel(null, recorded, "prompt")).toBe("4,747,516 · partial (6/8 trajectories + unreported usage)");
  expect(retainedRunCostsLabel([{ costUsd: 0.7, retainedMetrics: recorded }])).toBe("$0.70");
  expect(retainedRunCostsLabel([{ costUsd: 0.7, retainedMetrics: recorded }, { costUsd: null }])).toBe("$0.70 recorded · partial (1/2 runs complete)");
});


/** Shared parsing preserves partial cached-token evidence from every API surface. */
it("retains cached-token subtotals and coverage", () => {
  const metrics = retainedMetricsSchema.parse({ total_trajectories: 3, observed_trajectories: 2, known_cached_tokens: 120, cached_tokens_covered_trajectories: 2 });
  expect(metrics.known_cached_tokens).toBe(120);
  expect(metrics.cached_tokens_covered_trajectories).toBe(2);
  const absent = retainedMetricsSchema.parse({ total_trajectories: 1, observed_trajectories: 0 });
  expect(absent.known_cached_tokens).toBeNull();
  expect(absent.cached_tokens_covered_trajectories).toBe(0);
});

/** Cache coverage is independent of completion coverage, including recorded zero. */
it("formats cached-token coverage independently", () => {
  const metrics = { ...partial, known_cached_tokens: 0, cached_tokens_covered_trajectories: 3, known_completion_tokens: 50, completion_tokens_covered_trajectories: 8 };
  expect(retainedTokenLabel(null, metrics, "cached")).toBe("0 · partial (3/8 trajectories)");
});


/** Server and browser defaults must not change complete or partial token labels. */
it("uses the same token formatting with a different environment locale", () => {
  const original = Number.prototype.toLocaleString;
  const formatter = vi.spyOn(Number.prototype, "toLocaleString").mockImplementation(
    /** Simulate a browser whose default locale differs from the server. */
    function (this: number, locales, options) {
    return original.call(this, locales ?? "de-DE", options);
  });
  try {
    expect(retainedTokenLabel(1000, null, "prompt")).toBe("1,000");
    expect(retainedTokenLabel(null, { ...partial, known_cached_tokens: 1000, cached_tokens_covered_trajectories: 3 }, "cached")).toBe("1,000 · partial (3/8 trajectories)");
  } finally {
    formatter.mockRestore();
  }
});

/** Aggregate labels use the same recorded-cost authority as individual runs. */
it("uses retained evidence instead of an unproven job amount", () => {
  expect(retainedRunCostsLabel([{ costUsd: 0, retainedMetrics: partial }])).toBe("$0.4987 estimated · partial (0/1 runs complete)");
  expect(retainedRunCostsLabel([{ costUsd: 0.25, retainedMetrics: partial }])).toBe("$0.4987 estimated · partial (0/1 runs complete)");
  const measured = { ...partial, estimated_cost_usd: null, known_cost_usd: 0.25, cost_usd_covered_trajectories: 6 };
  expect(retainedRunCostsLabel([{ costUsd: 0, retainedMetrics: measured }])).toBe("$0.25 recorded · partial (0/1 runs complete)");
});

/** Explicit aggregate scope and complete measurement preserve genuine free runs. */
it("preserves authoritative recorded zero ahead of estimates", () => {
  expect(retainedRunCostsLabel([{ costUsd: 0, retainedMetrics: { ...partial, cost_usd_covered_trajectories: 8 } }])).toBe("$0.00");
  expect(retainedRunCostsLabel([{ costUsd: 0, retainedMetrics: { ...partial, recorded_cost_scope: "job", missing_trajectory_inventory: true } }])).toBe("$0.00");
});
