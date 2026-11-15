// The leaderboard part's row and how a cost and an exact token count print, read by the page renderer and by See more's lazy charts alike.
/** Two figures for a cost under a hundredth of a cent, which four places would print as $0.0000. */
const tinyCost = new Intl.NumberFormat("en-US", { maximumSignificantDigits: 2 });

/** A cost in dollars as the leaderboard prints it: cents, four places under a cent, two figures under a hundredth of a cent. */
export function costText(cost: number): string {
  if (cost >= 0.01) return `$${cost.toFixed(2)}`;
  if (cost > 0 && cost < 0.0001) return `$${tinyCost.format(cost)}`;
  return `$${cost.toFixed(4)}`;
}

/** A token count as the leaderboard's exact figure prints it: rounded to a whole token, with thousands separators. */
export const wholeTokens = (tokens: number): string => Math.round(tokens).toLocaleString("en-US");

export interface LeaderboardRow {
  rank: number | null; model: string; harness: string; reasoning: string; mean_score: number | null;
  rounds: number; covered_tasks: number; task_count: number; tokens_per_round: number | null;
  // Optional: a part stored before #1925 lacks them until the API's start-up pass adds them.
  input_tokens_per_round?: number | null; cached_tokens_per_round?: number | null; output_tokens_per_round?: number | null;
  completion_seconds_per_round: number | null; cost_per_round: number | null; cost_estimated: boolean;
  pass_at_1: number | null; unfinished: boolean;
}
