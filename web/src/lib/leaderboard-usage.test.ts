import { expect, it } from "vitest";
import { leaderboardCostLabel, leaderboardRoundUsageCells, type LeaderboardUsage } from "./leaderboard-usage";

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

it("labels tokens, completion time and cost with no partial suffix when some attempts are uncovered", /** Coverage stays in the hover title only. */ () => {
  const cells = leaderboardRoundUsageCells({ completed_rounds: 1, covered_tasks: 254, task_count: 254 }, usage);
  expect([cells.tokens, cells.duration, cells.cost]).toEqual(["10,000", "1:00:00", "$12.50 estimated"]);
  expect(cells.title).toContain("Input: 248/254 complete attempts");
  expect(cells.title).toContain("divided by rounds");
  expect(leaderboardCostLabel(usage, usage.cost_usd)).toBe("$12.50 estimated");
});

it("fills an unfinished row's cells with its figures so far", /** A row with attempts but no complete round shows what it has, explained in its title. */ () => {
  const sofar = { ...usage, rounds: 0, scored_attempts: 252 };
  const cells = leaderboardRoundUsageCells({ completed_rounds: 0, covered_tasks: 252, task_count: 254 }, sofar);
  expect([cells.tokens, cells.duration, cells.cost]).toEqual([
    "10,000 · over 252 of 254 tasks", "1:00:00 · over 252 of 254 tasks", "$12.50 estimated · over 252 of 254 tasks",
  ]);
  expect(cells.title).toMatch(/^No complete round: tokens, completion time and cost sum the means of the 252 covered tasks; 2 of 254 tasks have no counted attempt\./);
  expect(cells.title).not.toContain("divided by rounds");
  expect(cells.title).toContain("Completion time includes setup and grading; queue time and earlier retries are excluded.");
});
