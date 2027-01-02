import { describe, expect, it, vi } from "vitest";
import {
  formatMeasuredUsage,
  formatWorkflowCacheHitRate,
  formatWorkflowEstimatedCost,
  formatWorkflowGatewayCost,
  formatWorkflowModelCalls,
  formatWorkflowNetTokens,
  formatWorkflowRunCostParts,
  formatWorkflowRunDuration,
  formatWorkflowRunMetricParts,
  formatWorkflowTimeSpan,
  formatWorkflowToolErrorCoverageTitle,
  formatWorkflowToolsSummary,
  formatWorkflowUsageCoverageTitle,
  leaderboardRetainedCostLabel,
  retainedCostLabel,
  retainedMetricsSchema,
  retainedRunCostsLabel,
  retainedRunTokenCounts,
  retainedTokenLabel,
  seatCostLabel,
} from "./retained-metrics";

const partial = retainedMetricsSchema.parse({ total_trajectories: 8, observed_trajectories: 8, estimated_cost_usd: 0.498696, estimated_trajectories: 6, known_prompt_tokens: 4747516, prompt_tokens_covered_trajectories: 6 });

describe("retained usage labels", () => {
  it("prints an estimated cost bare with its missing trajectory coverage, on every view", /** No caller writes an 'estimated' word; leaderboards and run views read alike. */ () => {
    expect(retainedCostLabel(null, partial)).toBe("$0.4987 · partial");
    expect(retainedCostLabel(null, partial, "Not recorded", false)).toBe("$0.4987");
    expect(leaderboardRetainedCostLabel(null, partial)).toBe("$0.4987 · partial");
    expect(leaderboardRetainedCostLabel(null, { ...partial, estimated_trajectories: 8 })).toBe("$0.4987");
    expect(retainedTokenLabel(null, partial, "prompt")).toBe("4,747,516 · partial");
  });

  it("formats a recorded sub-cent cost in retained labels", () => {
    expect(retainedCostLabel(0.0026)).toBe("$0.0026");
  });

  it("formats a recorded sub-cent cost in leaderboard labels", () => {
    expect(leaderboardRetainedCostLabel(0.0026)).toBe("$0.0026");
  });

  it("keeps zero and cent-level costs in retained labels", () => {
    expect(retainedCostLabel(0)).toBe("$0.00");
    expect(retainedCostLabel(0.01)).toBe("$0.01");
    expect(retainedCostLabel(1.5)).toBe("$1.50");
  });

  it("keeps zero and cent-level costs in leaderboard labels", () => {
    expect(leaderboardRetainedCostLabel(0)).toBe("$0.00");
    expect(leaderboardRetainedCostLabel(0.01)).toBe("$0.01");
    expect(leaderboardRetainedCostLabel(1.5)).toBe("$1.50");
  });

  it("keeps a complete recorded cost ahead of estimates", () => {
    expect(retainedCostLabel(0.75, { ...partial, cost_usd_covered_trajectories: 8 })).toBe("$0.75");
  });

  it("does not describe unknown usage as zero", () => {
    expect(retainedCostLabel(null)).toBe("Not recorded");
    expect(retainedTokenLabel(null, partial, "completion")).toBe("—");
  });

  it("keeps a seat's true zero cost apart from one no price was found for", () => {
    expect(seatCostLabel(0, 0)).toBe("$0.00");
    expect(seatCostLabel(0, null)).toBe("$0.00");
    expect(seatCostLabel(0, 3)).toBe("—");
    expect(seatCostLabel(null, null)).toBe("—");
  });

  it("shows no cost for a seat that has a price for only some of its calls", () => {
    expect(seatCostLabel(0.12, 1)).toBe("—");
    expect(seatCostLabel(0.12, 0)).toBe("$0.12");
    expect(seatCostLabel(0.12, null)).toBe("$0.12");
  });
});


it("marks additional missing inventory without inventing a trajectory count", () => {
  const mixed = { ...partial, estimated_trajectories: 8, missing_trajectory_inventory: true };
  expect(retainedCostLabel(null, mixed)).toBe("$0.4987 · partial");
});

it("labels partial recorded subtotals even when an API supplies a summed cost", () => {
  const measured = { ...partial, estimated_cost_usd: null, known_cost_usd: 0.25, cost_usd_covered_trajectories: 6 };
  expect(retainedCostLabel(0.25, measured)).toBe("$0.2500 recorded · partial");
});

it("keeps task inspector totals unknown or partial rather than imputing zero", () => {
  expect(retainedRunCostsLabel([{ costUsd: null }])).toBe("Not recorded");
  expect(retainedRunCostsLabel([{ costUsd: 0.25 }, { costUsd: null }])).toBe("$0.25 recorded · partial");
  expect(retainedRunCostsLabel([{ costUsd: null, retainedMetrics: partial }])).toBe("$0.4987 · partial");
});

it("formats a recorded sub-cent total across runs", () => {
  expect(retainedRunCostsLabel([{ costUsd: 0.001 }, { costUsd: 0.0016 }])).toBe("$0.0026");
});

it("counts fully costed runs, so every run having a partial cost does not read as complete", () => {
  const runs = [{ costUsd: null, retainedMetrics: partial }, { costUsd: null, retainedMetrics: partial }];
  expect(retainedRunCostsLabel(runs)).toBe("$0.9974 · partial");
});

/** A run mixing retained trajectories with counter-only jobs reads one partial total, no counts. */
it("sums retained and counter-only token totals as one partial figure", () => {
  const [input] = retainedRunTokenCounts(partial, [{ retainedMetrics: partial }, { inputTokens: 100 }]);
  expect(input.text).toBe("4,747,616 · partial");
});

it("identifies a recorded job aggregate without inventing complete token usage", () => {
  const recorded = retainedMetricsSchema.parse({ ...partial, known_cost_usd: 1.5, cost_usd_covered_trajectories: 8, estimated_cost_usd: null, recorded_cost_scope: "job" });
  expect(retainedCostLabel(1.5, recorded)).toBe("$1.50");
  expect(retainedTokenLabel(null, recorded, "prompt")).toBe("4,747,516 · partial");
});


/** Recorded receipts retain currency authority while token inventory stays partial. */
it("keeps recorded aggregate money ahead of incomplete inventory", () => {
  const recorded = retainedMetricsSchema.parse({ ...partial, known_cost_usd: 0.7, cost_usd_covered_trajectories: 8, recorded_cost_scope: "job", missing_trajectory_inventory: true });
  expect(retainedCostLabel(0.7, recorded)).toBe("$0.70");
  expect(retainedTokenLabel(null, recorded, "prompt")).toBe("4,747,516 · partial");
  expect(retainedRunCostsLabel([{ costUsd: 0.7, retainedMetrics: recorded }])).toBe("$0.70");
  expect(retainedRunCostsLabel([{ costUsd: 0.7, retainedMetrics: recorded }, { costUsd: null }])).toBe("$0.70 recorded · partial");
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
  expect(retainedTokenLabel(null, metrics, "cached")).toBe("0 · partial");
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
    expect(retainedTokenLabel(null, { ...partial, known_cached_tokens: 1000, cached_tokens_covered_trajectories: 3 }, "cached")).toBe("1,000 · partial");
  } finally {
    formatter.mockRestore();
  }
});

/** Aggregate labels use the same recorded-cost authority as individual runs. */
it("uses retained evidence instead of an unproven job amount", () => {
  expect(retainedRunCostsLabel([{ costUsd: 0, retainedMetrics: partial }])).toBe("$0.4987 · partial");
  expect(retainedRunCostsLabel([{ costUsd: 0.25, retainedMetrics: partial }])).toBe("$0.4987 · partial");
  const measured = { ...partial, estimated_cost_usd: null, known_cost_usd: 0.25, cost_usd_covered_trajectories: 6 };
  expect(retainedRunCostsLabel([{ costUsd: 0, retainedMetrics: measured }])).toBe("$0.25 recorded · partial");
});

/** Explicit aggregate scope and complete measurement preserve genuine free runs. */
it("preserves authoritative recorded zero ahead of estimates", () => {
  expect(retainedRunCostsLabel([{ costUsd: 0, retainedMetrics: { ...partial, cost_usd_covered_trajectories: 8 } }])).toBe("$0.00");
  expect(retainedRunCostsLabel([{ costUsd: 0, retainedMetrics: { ...partial, recorded_cost_scope: "job", missing_trajectory_inventory: true } }])).toBe("$0.00");
});

describe("workflow gateway cost formatting", () => {
  it("formats full, sub-cent, free, and partial gateway costs and returns null when unpriced", () => {
    expect(formatWorkflowGatewayCost({ cost_usd: 2.4, cost_usd_known: 3, call_count: 3 })).toBe("$2.40");
    expect(formatWorkflowGatewayCost({ cost_usd: 0.0026, cost_usd_known: 1, call_count: 1 })).toBe("$0.0026");
    expect(formatWorkflowGatewayCost({ cost_usd: 0, cost_usd_known: 3, call_count: 3 })).toBe("$0.00");
    expect(formatWorkflowGatewayCost({ cost_usd: 0.3, cost_usd_known: 2, call_count: 3 })).toBe("$0.30 known (2/3 calls)");
    expect(formatWorkflowGatewayCost({ cost_usd: null, cost_usd_known: 0, call_count: 3 })).toBeNull();
    expect(formatWorkflowGatewayCost({ cost_usd: null, cost_usd_known: 2, call_count: 3 })).toBeNull();
    expect(formatWorkflowGatewayCost(null)).toBeNull();
  });

  it("keeps measured usage wording shared while letting Settings pass its zero formatter", () => {
    expect(formatMeasuredUsage(0, 0, 2, true)).toBe("Unknown");
    expect(formatMeasuredUsage(0, 2, 2, true)).toBe("$0.00");
    expect(formatMeasuredUsage(0, 2, 2, true, (n) => `$${n.toFixed(4)}`)).toBe("$0.0000");
    expect(formatMeasuredUsage(0.0012, 1, 2, true)).toBe("$0.0012 known (1/2 calls)");
  });

  it("builds separate gateway and estimate parts and falls back when gateway cost is null", () => {
    expect(
      formatWorkflowRunCostParts({
        estimated_cost_usd: 3.5,
        gateway_cost: {
          cost_usd: 2.4,
          cost_usd_known: 3,
          call_count: 3,
          unmatched_estimated_cost_usd: 0.5,
        },
      }),
    ).toEqual(["$2.40", "estimated $0.50"]);
    expect(
      formatWorkflowRunCostParts({
        estimated_cost_usd: 3.5,
        gateway_cost: {
          cost_usd: 0.3,
          cost_usd_known: 2,
          call_count: 3,
          unmatched_estimated_cost_usd: null,
        },
      }),
    ).toEqual(["$0.30 known (2/3 calls)"]);
    expect(
      formatWorkflowRunCostParts({
        estimated_cost_usd: 3.5,
        gateway_cost: {
          cost_usd: null,
          cost_usd_known: 0,
          call_count: 3,
          unmatched_estimated_cost_usd: 3.5,
        },
      }),
    ).toEqual(["estimated $3.50"]);
    expect(
      formatWorkflowRunCostParts({
        estimated_cost_usd: 0,
        gateway_cost: null,
      }),
    ).toEqual(["estimated $0.00"]);
    expect(formatWorkflowRunCostParts({ estimated_cost_usd: null })).toEqual([]);
  });

  it("includes partial session pricing coverage when only a subset of sessions is priced", () => {
    expect(formatWorkflowEstimatedCost(null, 0, 3)).toBeNull();
    expect(formatWorkflowEstimatedCost(0, 1, 3)).toBe("$0.00 (1 of 3 sessions priced)");
    expect(formatWorkflowEstimatedCost(0, 3, 3)).toBe("$0.00");
    expect(formatWorkflowEstimatedCost(0.0026, 1, 2)).toBe("$0.0026 (1 of 2 sessions priced)");
    expect(formatWorkflowEstimatedCost(0.18, 0, 3)).toBe("$0.18");
    expect(formatWorkflowEstimatedCost(0.18, undefined, 3)).toBe("$0.18");
    expect(
      formatWorkflowRunCostParts({
        estimated_cost_usd: 0.18,
        priced_sessions: 2,
        total_sessions: 3,
      }),
    ).toEqual(["estimated $0.18 (2 of 3 sessions priced)"]);
    expect(
      formatWorkflowRunCostParts({
        estimated_cost_usd: 0.18,
        priced_sessions: 2,
        session_count: 3,
      }),
    ).toEqual(["estimated $0.18 (2 of 3 sessions priced)"]);
    expect(
      formatWorkflowRunCostParts({
        estimated_cost_usd: 0.0026,
        priced_sessions: 1,
        total_sessions: 4,
        gateway_cost: {
          cost_usd: null,
          cost_usd_known: 0,
          call_count: 2,
          unmatched_estimated_cost_usd: null,
        },
      }),
    ).toEqual(["estimated $0.0026 (1 of 4 sessions priced)"]);
    expect(
      formatWorkflowRunCostParts({
        estimated_cost_usd: 0.18,
        priced_sessions: 3,
        total_sessions: 3,
      }),
    ).toEqual(["estimated $0.18"]);
    expect(formatWorkflowTimeSpan("2026-12-26T02:00:00Z", "2026-12-26T02:20:00Z")).toBe("20:00");
    expect(formatWorkflowTimeSpan("2026-12-26T02:20:00Z", "2026-12-26T02:00:00Z")).toBeNull();
  });
});

describe("workflow run duration formatting", () => {
  it("uses ended_at for closed runs and last_event_at for open runs via formatDuration", () => {
    expect(
      formatWorkflowRunDuration({
        started_at: "2026-12-26T02:00:00Z",
        last_event_at: "2026-12-26T03:45:00Z",
        ended_at: "2026-12-26T03:30:00Z",
      }),
    ).toBe("1:30:00");
    expect(
      formatWorkflowRunDuration({
        started_at: "2026-12-26T02:00:00Z",
        last_event_at: "2026-12-26T03:45:00Z",
        ended_at: null,
      }),
    ).toBe("1:45:00");
    expect(
      formatWorkflowRunDuration({
        started_at: "2026-12-26T02:00:00Z",
        last_event_at: "2026-12-27T05:03:05Z",
        ended_at: null,
      }),
    ).toBe("27:03:05");
  });

  it("handles zero duration and returns null for negative or invalid timestamps", () => {
    expect(
      formatWorkflowRunDuration({
        started_at: "2026-12-26T02:00:00Z",
        last_event_at: "2026-12-26T02:00:00Z",
        ended_at: "2026-12-26T02:00:00Z",
      }),
    ).toBe("0ms");
    expect(
      formatWorkflowRunDuration({
        started_at: "2026-12-26T02:00:00Z",
        last_event_at: "2026-12-26T01:59:59Z",
        ended_at: null,
      }),
    ).toBeNull();
    expect(
      formatWorkflowRunDuration({
        started_at: "2026-12-26T02:00:00Z",
        last_event_at: "2026-12-26T03:00:00Z",
        ended_at: "2026-12-26T01:59:00Z",
      }),
    ).toBeNull();
    expect(
      formatWorkflowRunDuration({
        started_at: "not-a-date",
        last_event_at: "2026-12-26T03:00:00Z",
        ended_at: null,
      }),
    ).toBeNull();
    expect(
      formatWorkflowRunDuration({
        started_at: "2026-12-26T02:00:00Z",
        last_event_at: "invalid",
        ended_at: null,
      }),
    ).toBeNull();
  });
});

describe("workflow live metrics formatting", () => {
  const sample = {
    measured_sessions: 2,
    total_sessions: 2,
    measures: {
      model_calls: { value: 13, source: "live session steps", covered: 13, eligible: 13 },
      net_tokens: { value: 38500, source: "live session steps", covered: 10, eligible: 13 },
      cache_hit_rate: { value: 0.7, source: "live session steps", covered: 10, eligible: 13 },
      tool_calls: { value: 20, source: "live session steps", covered: 20, eligible: 20 },
      tool_errors: { value: 2, source: "live session steps", covered: 20, eligible: 20 },
    },
  };

  it("formats net tokens, cache hit rate, model calls, and tool calls/errors cleanly", () => {
    expect(formatWorkflowNetTokens(sample)).toBe("38,500");
    expect(formatWorkflowCacheHitRate(sample)).toBe("70%");
    expect(formatWorkflowModelCalls(sample)).toBe("13");
    expect(formatWorkflowToolsSummary(sample)).toBe("20 / 2");
    expect(formatWorkflowUsageCoverageTitle(sample, "net_tokens")).toBe(
      "Based on 10 usage records across 13 model calls",
    );
    expect(formatWorkflowToolErrorCoverageTitle(sample)).toBeUndefined();
    expect(formatWorkflowRunMetricParts(sample)).toEqual([
      { text: "38,500 net tokens", title: "Based on 10 usage records across 13 model calls" },
      { text: "70% cache hit", title: "Based on 10 usage records across 13 model calls" },
      { text: "13 model calls" },
      { text: "20 tools (2 errors)" },
    ]);
  });

  it("handles zero counts, singular labels, unknown Codex tool errors, partial coverage, and absent metrics", () => {
    expect(formatWorkflowNetTokens(null)).toBeNull();
    expect(formatWorkflowCacheHitRate(undefined)).toBeNull();
    expect(formatWorkflowModelCalls(null)).toBeNull();
    expect(formatWorkflowToolsSummary(null)).toBeNull();
    expect(formatWorkflowRunMetricParts(null)).toEqual([]);

    const zeroAndSingle = {
      measured_sessions: 1,
      total_sessions: 1,
      measures: {
        model_calls: { value: 1, source: "live session steps", covered: 1, eligible: 1 },
        net_tokens: { value: 0, source: "live session steps", covered: 1, eligible: 1 },
        cache_hit_rate: { value: 0, source: "live session steps", covered: 1, eligible: 1 },
        tool_calls: { value: 0, source: "live session steps", covered: 0, eligible: 0 },
        tool_errors: { value: 0, source: "live session steps", covered: 0, eligible: 0 },
      },
    };
    expect(formatWorkflowNetTokens(zeroAndSingle)).toBe("0");
    expect(formatWorkflowCacheHitRate(zeroAndSingle)).toBe("0%");
    expect(formatWorkflowToolsSummary(zeroAndSingle)).toBe("0");
    expect(formatWorkflowUsageCoverageTitle(zeroAndSingle, "net_tokens")).toBeUndefined();
    expect(formatWorkflowRunMetricParts(zeroAndSingle)).toEqual([
      { text: "0 net tokens" },
      { text: "0% cache hit" },
      { text: "1 model call" },
      { text: "0 tools" },
    ]);

    const codexUnknown = {
      measured_sessions: 1,
      total_sessions: 3,
      measures: {
        model_calls: { value: 4, source: "live session steps", covered: 4, eligible: 4 },
        net_tokens: { value: 1e20, source: "live session steps", covered: 4, eligible: 4 },
        cache_hit_rate: { value: null, source: "live session steps", covered: 0, eligible: 0 },
        tool_calls: { value: 15, source: "live session steps", covered: 15, eligible: 15 },
        tool_errors: { value: null, source: "live session steps", covered: 0, eligible: 15 },
      },
    };
    expect(formatWorkflowNetTokens(codexUnknown)).toBe((1e20).toLocaleString("en-US"));
    expect(formatWorkflowCacheHitRate(codexUnknown)).toBeNull();
    expect(formatWorkflowToolsSummary(codexUnknown)).toBe("15 / —");
    expect(formatWorkflowRunMetricParts(codexUnknown)).toEqual([
      { text: `${(1e20).toLocaleString("en-US")} net tokens` },
      { text: "4 model calls" },
      { text: "15 tools (errors —)" },
      { text: "1 of 3 sessions measured" },
    ]);

    const partialTools = {
      measured_sessions: 2,
      total_sessions: 2,
      measures: {
        model_calls: { value: 2, source: "live session steps", covered: 2, eligible: 2 },
        net_tokens: { value: 500, source: "live session steps", covered: 1, eligible: 2 },
        cache_hit_rate: { value: 0.753, source: "live session steps", covered: 1, eligible: 2 },
        tool_calls: { value: 10, source: "live session steps", covered: 10, eligible: 10 },
        tool_errors: { value: 1, source: "live session steps", covered: 6, eligible: 10 },
      },
    };
    expect(formatWorkflowCacheHitRate(partialTools)).toBe("75.3%");
    expect(formatWorkflowToolsSummary(partialTools)).toBe("10 / 1 (6/10)");
    expect(formatWorkflowUsageCoverageTitle(partialTools, "net_tokens")).toBe(
      "Based on 1 usage record across 2 model calls",
    );
    expect(formatWorkflowToolErrorCoverageTitle(partialTools)).toBe(
      "6 of 10 tool calls reported error status",
    );
    expect(formatWorkflowRunMetricParts(partialTools)).toEqual([
      { text: "500 net tokens", title: "Based on 1 usage record across 2 model calls" },
      { text: "75.3% cache hit", title: "Based on 1 usage record across 2 model calls" },
      { text: "2 model calls" },
      { text: "10 tools (1 error, 6/10 checked)", title: "6 of 10 tool calls reported error status" },
    ]);
  });
});

it("keeps cache-write and thinking coverage when sent, and adds neither when absent", () => {
  const sent = { known_cache_write_tokens: 0, cache_write_tokens_covered_trajectories: 8, known_reasoning_tokens: 12, reasoning_tokens_covered_trajectories: 3 };
  expect(retainedMetricsSchema.parse({ total_trajectories: 8, observed_trajectories: 8, ...sent })).toMatchObject(sent);
  expect(Object.keys(partial).filter((key) => /cache_write|reasoning/.test(key))).toEqual([]);
});
