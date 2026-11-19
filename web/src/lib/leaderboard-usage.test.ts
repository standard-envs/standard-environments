import { expect, it } from "vitest";
import { leaderboardCostLabel, leaderboardCoveredUsageLine, leaderboardRoundUsageCells, type LeaderboardUsage } from "./leaderboard-usage";

/** One complete round where 248 of 254 attempts have known tokens, time and cost. */
const usage: LeaderboardUsage = {
  scored_attempts: 254, rounds: 1, retained_metrics: null,
  per_round: { input_tokens: 9000, output_tokens: 1000, cached_input_tokens: 4000, total_tokens: 10000, cost_usd: 12.5, completion_seconds: 3600 },
  input_tokens: 9000, input_covered_attempts: 248, output_tokens: 1000, output_covered_attempts: 248,
  cached_input_tokens: 4000, cached_input_covered_attempts: 248, total_tokens: 10000, total_tokens_covered_attempts: 248,
  cost_usd: 12.5, cost_covered_attempts: 254, cost_complete_attempts: 248, cost_is_estimated: true,
  average_agent_seconds: null, agent_duration_covered_attempts: 0,
  total_completion_seconds: 3600, average_completion_seconds: 14.2, completion_duration_covered_attempts: 250,
};

/** A row with no complete round that reached 252 of its 254 tasks, in the leaderboard row's shape. */
const partialRow = { completed_rounds: 0, covered_tasks: 252, task_count: 254 };

it("labels tokens, completion time and cost with no partial or estimated suffix while keeping pricing basis in the title", /** Coverage and pricing provenance stay in the hover title only. */ () => {
  const basis = "Frozen catalog token rates (observed 2026-10-01); context tiers and non-token fees excluded";
  const cells = leaderboardRoundUsageCells({ completed_rounds: 1 }, {
    ...usage,
    retained_metrics: {
      total_trajectories: 254, observed_trajectories: 254,
      known_prompt_tokens: 9000, prompt_tokens_covered_trajectories: 248,
      known_cached_tokens: 4000, cached_tokens_covered_trajectories: 248,
      known_completion_tokens: 1000, completion_tokens_covered_trajectories: 248,
      known_cost_usd: null, cost_usd_covered_trajectories: 0,
      estimated_cost_usd: 12.5, estimated_trajectories: 254, pricing_basis: basis,
    },
  });
  expect([cells.tokens, cells.duration, cells.cost]).toEqual(["10,000", "1:00:00", "$12.50"]);
  expect(cells.title).toContain("Input: 248/254 complete attempts");
  expect(cells.title).toContain(basis);
  expect(cells.title).toContain("divided by rounds");
  expect(cells.title).not.toMatch(/estimated/i);
  expect(leaderboardCostLabel(usage, usage.cost_usd)).toBe("$12.50");
  expect(leaderboardCostLabel({ ...usage, cost_is_estimated: false }, usage.cost_usd)).toBe("$12.50");
  expect(leaderboardCostLabel(usage, 0.005)).toBe("$0.0050");
});

it("fills an unfinished row's cells with its figures so far, with no coverage caveat", /** The Tasks column already shows 252/254. */ () => {
  const sofar = { ...usage, rounds: 0, scored_attempts: 252, cost_covered_attempts: 252 };
  const cells = leaderboardRoundUsageCells(partialRow, sofar);
  expect([cells.tokens, cells.duration, cells.cost]).toEqual(["10,000", "1:00:00", "$12.50"]);
  expect(cells.title).toBe("Input: 248/252 complete attempts; output: 248/252; cached input: 248/252. Total tokens = input + output. Cached input is included in input. Cost: 252/252 attempts with known cost; 248/252 complete. Agent execution: 0/252 attempts. Trial completion: 250/252. Completion time includes setup and grading; queue time and earlier retries are excluded.");
});

it("gives a row with nothing summed dashes and no coverage caveat", /** Its title explains the usage, not how many tasks lack an attempt. */ () => {
  const cells = leaderboardRoundUsageCells(partialRow, { ...usage, rounds: 0, per_round: null });
  expect([cells.tokens, cells.duration, cells.cost]).toEqual(["—", "—", "—"]);
  expect(cells.title).toBe("Input: 248/254 complete attempts; output: 248/254; cached input: 248/254. Total tokens = input + output. Cached input is included in input. Cost: 254/254 attempts with known cost; 248/254 complete. Agent execution: 0/254 attempts. Trial completion: 250/254. Completion time includes setup and grading; queue time and earlier retries are excluded.");
});

it("writes an in-progress row's usage line with no coverage or estimated suffix", /** The row's own line already shows 252/254 tasks, and estimated provenance stays in the title. */ () => {
  const line = leaderboardCoveredUsageLine(partialRow, { ...usage, rounds: 0 });
  expect(line).toBe("tokens 10,000 · completion 1:00:00 · cost $12.50");
});
