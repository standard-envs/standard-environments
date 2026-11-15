// The leaderboard part's row and how a cost prints, read by the page renderer and by See more's lazy charts alike.
/** Two figures for a cost under a hundredth of a cent, which four places would print as $0.0000. */
const tinyCost = new Intl.NumberFormat("en-US", { maximumSignificantDigits: 2 });

/** A cost in dollars as the leaderboard prints it: cents, four places under a cent, two figures under a hundredth of a cent. */
export const costText = (cost: number) =>
  `$${cost >= 0.01 ? cost.toFixed(2) : cost > 0 && cost < 0.0001 ? tinyCost.format(cost) : cost.toFixed(4)}`;

export interface LeaderboardRow {
  rank: number | null; model: string; harness: string; reasoning: string; mean_score: number | null;
  rounds: number; covered_tasks: number; task_count: number; tokens_per_round: number | null;
  completion_seconds_per_round: number | null; cost_per_round: number | null; cost_estimated: boolean;
  pass_at_1: number | null; unfinished: boolean;
}
