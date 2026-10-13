import { describe, expect, it } from "vitest";
import { retainedCostLabel, retainedMetricsSchema, retainedTokenLabel } from "./retained-metrics";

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
