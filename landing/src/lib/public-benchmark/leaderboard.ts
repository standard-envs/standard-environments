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

/** A duration as the app shows one: `850ms`, `1.2s`, `2:03` or `1:02:03`. */
export function formatDuration(ms: number): string {
  if (Math.round(ms) < 1000) return `${Math.round(ms)}ms`;
  if (ms < 59_950) return `${(ms / 1000).toFixed(1)}s`;
  const total = Math.round(ms / 1000);
  /** A clock field padded to two digits. */
  const two = (n: number) => String(n).padStart(2, "0");
  const hours = Math.floor(total / 3600), minutes = Math.floor(total / 60) % 60;
  return hours ? `${hours}:${two(minutes)}:${two(total % 60)}` : `${minutes}:${two(total % 60)}`;
}

/** A `measures` part row: a leaderboard group by its public `group` key, each measure's registry aggregate, its median over
 *  task means and the tasks it was recorded on (all null and 0 with none), and its one-round usage totals. */
export interface PublicMeasureRow {
  model: string; harness: string; reasoning: string; unfinished: boolean; group: string; scored: number;
  measures: { key: string; value: number | null; tasks: number; median: number | null }[];
  rounds: { key: string; total: number; tasks: number }[];
}

/** A `bytask:<key>` part: the public group keys, and each member task by org and name with each group's mean and trial
 *  count at the same index of `groups` (null and 0 where the group never ran it). */
export interface PublicByTaskPart {
  groups: string[];
  tasks: { org: string; name: string; means: (number | null)[]; n: number[] }[];
}

/** The names more than one org in *tasks* uses; only those tasks show their org, as the app's Analyze board does. */
export function sharedNames(tasks: readonly { org: string; name: string }[]): Set<string> {
  const orgs = new Map<string, Set<string>>();
  for (const task of tasks) orgs.set(task.name, (orgs.get(task.name) ?? new Set<string>()).add(task.org));
  const shared = new Set<string>();
  for (const [name, owners] of orgs) if (owners.size > 1) shared.add(name);
  return shared;
}

/** A task as the page names it: its name, after its org only where another org uses the same name. */
export const taskLabel = (task: { org: string; name: string }, shared: Set<string>) => (shared.has(task.name) ? `${task.org}/${task.name}` : task.name);

export interface LeaderboardRow {
  rank: number | null; model: string; harness: string; reasoning: string; mean_score: number | null;
  rounds: number; covered_tasks: number; task_count: number; tokens_per_round: number | null;
  // Optional: a part stored before these fields existed lacks them until the API's start-up pass adds them.
  input_tokens_per_round?: number | null; cached_tokens_per_round?: number | null; output_tokens_per_round?: number | null;
  completion_seconds_per_round: number | null; cost_per_round: number | null; cost_estimated: boolean;
  pass_at_1: number | null; unfinished: boolean;
}
