import { hasTaskValues, type Board, type BoardConfiguration, type BoardMetric } from "@/data/analyze-board";
import { DEFAULT_EFFORT_LABEL, PROVIDER_DEFAULT } from "@/lib/effort-label";

type Cell = Board["cells"][number];
/** What the page draws of one task's cell. */
export type TaskValue = Pick<Cell, "task" | "mean" | "n">;
type ConfigRow = Board["configs"][number];
type UsageRound = NonNullable<Board["usage"]>["rounds"][number];

/** Standard's legacy rule for choosing compared run groups on pre-STA-867 boards. */
const STANDARD_RULE = ": the complete ones, or with fewer than three, the leading ones by tasks covered";

/** Whether *m* was built under complete-rounds-only Analyze eligibility (STA-867). */
export const isFullRounds = (m: Model): boolean => m.d.full_rounds === true;
/** Whether the board's gap intervals match the Holm p and its Rasch errors are against the group average. */
export const isMatched = (m: Model): boolean => m.d.matched_intervals === true;

/** Whether *n* covers at least half of the *of* tasks or attempts a run group was scored on, so its figure may stand for it; none of 0 does:
    on 2026-12-22 (STA-1218) RandomBench drew 0.67 precision for all 16 groups from 3 of their 362 tasks. */
export const coversHalf = (n: number, of: number): boolean => of > 0 && 2 * n >= of;

/** Compare harness identities, keeping an unknown runtime distinct from a known one. */
export function harnessesDiffer(harnesses: readonly (string | null | undefined)[]): boolean {
  return new Set(harnesses.map((harness) => harness || null)).size > 1;
}

/** Whether run groups or their seats differ in harness, including groups labeled `Mixed (…)`. */
export const mixesHarnesses = (m: Model): boolean =>
  harnessesDiffer(m.ids.flatMap((id) => {
    const c = m.cfg[id], clis = Object.values(c.team?.seats ?? {}).map((seat) => seat.cli);
    return clis.length ? clis : [c.harness];
  })) || m.ids.some((id) => m.cfg[id].harness.startsWith("Mixed ("));

/** Why each measure matters; the label only where no registry row names the measure. A
    grader's reward dimensions carry no entry: they show under the grader's names. */
export const INFO: Record<string, [label: string | null, what: string | null, why: string]> = {
  total_tokens: ["Total tokens", "Input plus output tokens, cached input included, as the leaderboard counts them.", "One number for how much text a run group moved, to set against its cost."],
  reward: ["Mean reward","The grader's 0 to 1 score, averaged over attempts on a task and then over tasks.", "The headline: how much of each task the run group gets right."],
  agent_quality_metrics: ["Agent precision, recall and F1", "The verifier's selected native reward dimension, averaged over recorded attempts on each task and then over measured tasks. Recall may be weighted by the verifier. Missing dimensions are not inferred.", "Compare agents on the verifier's answer-quality measures, not agreement between judges. Hover a bar for recorded task and trial counts."],
  invented_claims: ["Model-judged hallucination (invented-claim) rate", "Of the scored attempts an SE Analyze report you can read assessed, the share its analyst model judged to assert something the recorded run contradicts or does not support. Each attempt counts once, by its newest assessment; attempts with none, or a null one, are left out.", "An analyst model's judgment on analyzed attempts only, not a rate over all agent trials. Hover a bar for its counts."],
  // Review finding (this text names exclusions the stored rate does not make) does not hold: the rate counts only failures stored as
  // `agent`, and `class_of_failure` (`board_inputs.py`) stores each of the named ones as `grader` or `system`.
  agent_failure: ["Agent failure rate", "Each task's share of counted trials the agent itself failed, averaged over tasks. Left out: failures while grading, failures the platform caused, and any where the agent never started or recorded 0 output tokens. The tooltip also gives the attempt-level rate, over every counted attempt.", "A run group that crashes or times out wastes the whole trial, whatever it would have scored."],
  tool_errors: [null, null, "Errors cost turns and tokens; a high count usually means the agent misuses its tools."],
  tool_error_rate: [null, null, "Errors relative to calls, so long and short runs compare fairly."],
  truncated_turns: [null, null, "Turns cut by an output or context limit lose work and often derail the run."],
  gateway_failed_requests: [null, null, "Provider-side failures that slow or break a run; separates flaky providers from weak agents."],
  cost_usd: [null, null, "What a run costs; read against reward to get cost per point of quality."],
  cost_per_tenth: ["Cost per 0.1 reward", "A run group's mean cost per trial divided by its mean reward in tenths, on the same tasks as Reward against cost.", "What a tenth of a point of quality costs, the figure to compare at a fixed budget."],
  input_tokens: [null, null, "Context the agent reads each turn; the main driver of price for long agentic runs."],
  cached_tokens: [null, null, "Cached input is billed at a fraction of the price; more caching means cheaper long runs."],
  output_tokens: [null, null, "What the model writes, reasoning included; output is the most expensive token class."],
  reasoning_tokens: [null, null, "Thinking spent before acting; shows how much of the output budget goes to reasoning."],
  cache_write_tokens: [null, null, "Tokens written to the provider's cache; priced apart from reads and only pays off when later turns reuse them."],
  uncached_input_tokens: [null, null, "Input processed at the full rate; lower can reflect shorter prompts or more caching (see Cache hit rate)."],
  thinking_share: [null, null, "Share of output tokens spent on reasoning rather than visible text or tool calls."],
  cache_hit_rate: [null, null, "Share of input tokens served from cache; higher means less input billed at the full rate."],
  wall_seconds: [null, null, "How long a person or pipeline waits for one trial."],
  agent_execution_seconds: [null, null, "The agent's own working time, without setup and grading."],
  setup_seconds: [null, null, "Platform overhead before the agent starts; it should be similar for every run group."],
  agent_setup_seconds: [null, null, "Time to install and start the agent; large gaps point at the agent's own setup, not the model."],
  verifier_seconds: [null, null, "Grading time; long grading slows every iteration of the eval loop."],
  turns: [null, null, "How many steps the agent takes; more turns cost more and can mean the agent is looping."],
  tool_calls: [null, null, "Amount of work done through tools; read with reward to see whether extra work pays off."],
  llm_calls: [null, null, "Model requests per trial; the unit providers rate-limit and bill."],
  commands: [null, null, "Shell programs run; shows how much the agent explores and tests."],
  read_edit_ratio: [null, null, "How much an agent reads before changing anything; very low values mean edits made blind."],
  share_read: [null, null, "Part of the tool mix: how much of the work is reading files."],
  share_search: [null, null, "Part of the tool mix; searching finds related code faster than reading file by file."],
  share_edit: [null, null, "Part of the tool mix: how much of the work changes files."],
  share_run: [null, null, "Part of the tool mix; running tests or code checks claims instead of guessing."],
  skill_calls: [null, null, "Use of packaged skills; shows whether an agent's skills are picked up."],
  mcp_calls: [null, null, "Use of MCP servers; shows whether external tools are used at all."],
  models_used: [null, null, "More than one means the agent routed turns to other models, which changes cost and behaviour."],
  pass1: ["Pass rate at the line", "Share of scored attempts per task at or above the chosen line, averaged over tasks; failed attempts are left out. One attempt per task gets an exact Clopper-Pearson interval; repeated attempts get a bootstrap over tasks.", "Turns a fractional score into the yes or no a team acts on, with an interval that is honest at ten tasks."],
  cover: ["Share of tasks at or above τ", "At the line τ picked, from 0 to 1, the share of tasks whose mean reward reaches τ.", "Moving τ up shows the whole distribution: a run group that stays high at a high line solves tasks fully, not just partly."],
  pass_at_k: ["pass@k and pass^k", "pass@k: chance that at least one of k attempts reaches the line (unbiased estimator). pass^k: chance that all k do.", "pass@k is the ceiling with retries; pass^k is what you can rely on every time. The gap between them is luck."],
  ability: ["Rasch ability", "Ability θ from a fractional-response Rasch model: P(score) = sigmoid(θ − difficulty), fitted over every run group and task. The bar is ±1.96 standard errors of a run group's distance from the average of all run groups; a board with one run group draws no bar. Whiskers can overlap for two run groups that differ; Gap on shared tasks compares a pair.", "Puts run groups on one scale that accounts for which tasks each one ran, so partial coverage compares fairly."],
  omnibus: ["Omnibus tests", `Friedman rank test and repeated-measures ANOVA across the compared run groups on the tasks they all share${STANDARD_RULE}. Kendall's W is the effect size.`, "One test of whether any run group differs, before any pairwise claim; it controls false positives across many models."],
  gap: ["Paired gap on shared tasks", "Mean per-task difference between two run groups, with a Holm-adjusted p (paired t, or the exact sign test when every difference is equal and not zero). The paired t interval is widened for the number of comparisons, so it excludes zero exactly when that p is below 0.05. The smallest gap a paired t test detects at 80% power (Miller 2024) is widened the same way. A pair outside the compared set keeps a 95% interval and its raw p. Equal non-zero differences have no interval.", "Pairing removes task difficulty; the adjusted p and the detectable gap say whether a difference is real or noise."],
  ranks: ["Rank intervals and tiers", "Each run group's rank in 4,000 bootstrap resamples of tasks (2.5th to 97.5th percentile), and tiers of run groups not significantly different from the tier leader after Holm adjustment.", "Ranks look precise but are not; the interval shows which places in a leaderboard are actually earned."],
  judge_dumbbell: ["Two graders, side by side", "Per run group: its mean reward from each of two graders, on the cases both graded, paired across this benchmark's groups by each task's case.", "Where two graders agree, either can stand in for the other; a long line marks a run group they score differently."],
  judge_stats: ["Grader agreement", "Pearson, Spearman and Kendall correlations between two graders' rewards, across run groups and across individual cases, and their mean absolute gap.", "Rank agreement says whether the two graders would order run groups the same way."],
  judge_cases: ["Two graders, case by case", "Each point is one run group on one case.", "Shows where one grader is more generous or harsher than the other."],
  judge_reference_agreement: ["Agreement with a reference judge", "ROC-AUC (unthresholded rank order with half credit for ties), precision and recall of each named candidate judge against the selected named reference judge at 0.50 inclusive, averaged per comparable run (same agent output, task version and scoring contract).", "Measures agreement with the chosen reference judge, not ground truth or judge accuracy; shared model biases and regrade selection can inflate agreement."],
  discrimination: ["Task discrimination", "Item-rest correlation: how well a task's scores across run groups agree with their scores on all other tasks. Saturated tasks (field mean ≥ 0.9 or ≤ 0.1, or almost no spread) and tasks every run group scored alike have none. Grey bars are not significant for this many run groups (Benjamini-Hochberg across tasks).", "Low-discrimination and saturated tasks add noise or nothing to a ranking."],
  difficulty: ["Task difficulty and discrimination", "Each task's field mean reward (lower is harder) against its discrimination. Only outliers are named.", "The best tasks are moderately hard and discriminating; the corners show tasks to fix or drop."],
  round_total: ["Per round", "Each task's mean usage over its counted attempts, summed over the tasks a run group covered: what one pass over the benchmark used. Retried attempts are left out.", "What one pass over the benchmark costs each run group, in money and in tokens."],
  retried_total: ["Retries and relaunches per round", "What earlier attempts spent before a counted run of the same task followed them, by a retry or a new launch, divided over each task's counted runs and summed over the tasks a run group covered: spend on top of Per round. It includes attempts lost to grading and account trouble, not only the model's own failures. Only the run groups that had one are drawn.", "Separates what replaced attempts cost from what the counted work cost."],
  cost_frontier: ["Reward against cost", "Each run group's mean reward against its mean cost per trial, on a log scale. The dashed step joins the complete run groups no cheaper one outscores, on the tasks every ranked run group has both for; a hollow point covered fewer tasks and is not ranked.", "Names the run groups worth considering at each budget; a point under the step is beaten on both."],
  time_frontier: ["Reward against waiting time", "Each run group's mean reward against its median task wall time, on a log scale. The dashed step joins the complete run groups no faster one outscores, on the tasks every ranked run group has both for; a hollow point covered fewer tasks and is not ranked.", "Names the run groups worth considering when waiting is the constraint."],
  time_split: ["Where the time goes, mean per trial", "Mean time per trial in environment setup, agent setup, the agent working and grading, drawn as shares of the first three; grading runs after the agent finishes, outside wall time, and is shown as its own span.", "Separates the agent's own working time from the platform's overhead."],
  trial_outcomes: ["Trial outcomes", "Counted attempts, including those a retry or a new launch replaced, by how they ended: scored, scored with no answer, failed by the agent, while grading or by the system, unscored, or void.", "A failed or void trial is wasted whatever it would have scored; who failed says whether to fix the agent, the grading or the platform."],
  tool_mix: ["Tool mix", "Each run group's tool calls split into reading, searching, editing, running and the rest, averaged per trial.", "Shows how a run group works: how much it reads before editing, and whether it runs code to check itself."],
  tools_called: ["Tools called", "Each tool and MCP server by mean calls per trial whose trace was read, each task's trials averaged first; calls written in a script count once each, however often a loop runs them.", "Names the tools behind the mix, so a run group's reads, searches and MCP calls can be told apart."],
  sector_marks: ["Strong and weak sectors", "Sectors where a run group's reward differs from its own other tasks by more than chance would explain: a shuffle test, Benjamini-Hochberg corrected over every run group and sector on the axis. A dash means no such sector.", "Says what a run group is good and bad at, beyond its overall score."],
  sector_ranks: ["Where the order changes", "Who leads each sector on the tasks every compared run group ran, lowest agreement with the overall order first. A Place changes column appears when every run group leading a sector is ahead of every one leading overall there by more than chance would explain (paired t test, or the exact sign test when every difference is equal and not zero; Benjamini-Hochberg corrected), and names those run groups' places. Other places are not tested, so they are not named.", "Finds the sectors where another run group really beats the overall leader."],
  sector_balanced: ["Balanced across sectors", "Each run group's task-weighted mean reward on shared tasks beside its mean over non-thin sectors run by every compared run group, so a large sector counts once.", "Shows how much a rank comes from the benchmark's sector mix."],
  judges_compared: ["Judges compared", "Every grade of these runs, counted and additional, by the judge its grading job named.", "Shows whether a score depends on which judge graded it, and how steady one judge is when it grades the same run again."],
  judge_missing: ["Not measurable yet", "Judge reliability checks this board cannot run yet and what each one needs.", "States what is missing so none of these checks is silently omitted."],
  snr: ["Signal-to-noise per task", "Spread of task means across run groups divided by the mean spread across reruns of that task.", "Below 1, reruns of one run group vary more than run groups differ: the task cannot rank them."],
};

/** What the two interval cards say on a board stored before `matched_intervals`, until its rebuild. */
const UNMATCHED: Record<string, string> = {
  ability: "Ability θ from a fractional-response Rasch model: P(score) = sigmoid(θ − difficulty), fitted over every run group and task, ±1.96 standard errors. Whiskers can overlap for two run groups that differ; Gap on shared tasks compares a pair.",
  gap: "Mean per-task difference between two run groups, 95% paired t interval, Holm-adjusted p (paired t, or the exact sign test when every difference is equal), and the smallest gap a paired t test detects at 80% power (Miller 2024).",
};

/** Which way is better for statistics that are not registry metrics. */
const DIRECTION: Record<string, "higher" | "lower" | "neutral"> = { pass1: "higher", agent_failure: "lower", invented_claims: "lower", total_tokens: "lower" };

/** Reasoning efforts from least to most, for labels and for ordering a model's rows. */
export const EFFORTS = ["minimal", "low", "medium", "high", "xhigh", "max"];

/** A short model name for chart axes: vendor words dropped, version kept. */
export function modelShort(name: string): string {
  const base = name.includes("/") ? name.split("/").pop()! : name;
  const drop = new Set(["claude", "gpt", "gemini", "nvidia", "gguf", "a3b", "lightning"]);
  const toks = base.split("-").filter((t) => t && !drop.has(t.toLowerCase()));
  const nums = toks.filter((t) => /^\d/.test(t)), words = toks.filter((t) => !/^\d/.test(t));
  /** A word with its first letter capitalized. */
  const cap = (w: string) => w.charAt(0).toUpperCase() + w.slice(1);
  const version = nums.every((n) => /^\d+$/.test(n)) ? nums.join(".") : nums.join(" ");
  return [words.length ? cap(words[0]) : "", version, words.slice(1).join("-")].filter(Boolean).join(" ");
}

/** Each item's name: its base, then each part in turn, added to the items whose names still
    collide unless they all share it, since a shared part tells none of them apart. */
export function distinguish<T>(items: readonly T[], base: (item: T) => string, parts: ((item: T) => string | null)[]): Map<T, string> {
  const name = new Map(items.map((item) => [item, base(item)]));
  for (const part of parts) {
    const seen = new Map<string, T[]>();
    for (const item of items) { const bucket = seen.get(name.get(item)!) ?? []; bucket.push(item); seen.set(name.get(item)!, bucket); }
    for (const same of seen.values()) {
      if (new Set(same.map(part)).size < 2) continue;
      for (const item of same) name.set(item, `${name.get(item)} · ${part(item) ?? "?"}`);
    }
  }
  return name;
}

/** Model and effort, the name a run group goes by on the board. */
export function labelFor(c: Pick<BoardConfiguration, "model" | "effort" | "effort_label" | "team">): string {
  return c.team?.lineup_label || [modelShort(c.model), effortName(c.effort, c.effort_label)].filter(Boolean).join(" ");
}

/** An effort as the board names it: a known level as is, a default by the level it ran at (`shown`, else the shared label), any other as thinking. */
function effortName(effort: string | null, shown?: string | null): string {
  if (!effort) return "";
  if (EFFORTS.includes(effort)) return effort;
  if (effort === PROVIDER_DEFAULT) return shown ?? DEFAULT_EFFORT_LABEL;
  return `thinking ${effort.replaceAll("_", " ")}`;
}

/** Who an outcome row's failure falls to, or null when the row did not fail. */
export function failedBy(row: Board["outcomes"][number]): "agent" | "grader" | "system" | null {
  if (row.outcome_class !== "failed") return null;
  return row.fclass === "system" || row.fclass === "grader" ? row.fclass : "agent";
}

/** Every lookup the charts make, as indexes over the stored document's rows. */
export interface Model {
  d: Board;
  ids: string[];
  cfg: Record<string, BoardConfiguration>;
  complete: string[];
  /** The run groups the field statistics compare (`compared_set`): the complete ones on a board stored before it. */
  compared: string[];
  /** How many tasks the compared run groups all share, when the board stores it. */
  shared: number | null;
  tasks: string[];
  label: Record<string, string>;
  /** Precomputed two-line upright bar labels (`[model, harness · reasoning · tie-breakers]`) per run group. */
  uprightLabel: Record<string, readonly [string, string]>;
  byLabel: Record<string, string>;
  reg: Record<string, BoardMetric>;
  /** Whether each task's values are here: a board opened from its first view has none until a card asks for them. */
  hasValues: boolean;
  cell: (key: string, id: string, task: string) => TaskValue | undefined;
  cells: (key: string, id: string) => TaskValue[];
  /** A run group's stored figure for a measure recorded on at least half of its scored tasks (`coversHalf`), which cards draw. */
  row: (key: string, id: string) => ConfigRow | undefined;
  /** The same figure however few tasks recorded it, for the counts a card names. */
  stored: (key: string, id: string) => ConfigRow | undefined;
  /** A run group's one-round usage of a measure, when it sums at least half of its scored tasks. */
  round: (key: string, id: string) => UsageRound | undefined;
  taskField: (key: string, task: string) => Board["task_field"][number] | undefined;
  metricField: (key: string) => Board["metric_field"][number] | undefined;
  /** The highest value any run group's cell holds for a metric, complete or not. */
  peak: (key: string) => number;
  /** The lowest value any run group's cell holds for a metric, complete or not. */
  floor: (key: string) => number;
  /** Whether a metric has two or more cells and every one holds one value, so it says nothing a run group or task
      differs on; a model group's lone row counts too. */
  flat: (key: string) => boolean;
  pair: (key: string, a: string, b: string) => Board["pairs"][number] | undefined;
  frontier: (id: string) => Board["frontier"][number] | undefined;
  statPair: (a: string, b: string) => Board["stats"]["pairs"][number] | undefined;
  /** A task's name as an axis prints it: the parts every task shares left out. */
  taskShort: (task: string) => string;
  /** A task's full name, as a tooltip or a sentence prints it. */
  taskName: (task: string) => string;
  has: (key: string) => boolean;
  /** Run groups by mean reward, then the rest in stored order. */
  order: string[];
}

/** The start every name shares, cut back to its last `-`, `_` or `.`, so each keeps a word of its own;
    empty for fewer than two names or none shared. */
function sharedStart(names: readonly string[]): string {
  if (names.length < 2) return "";
  let start = names[0];
  for (const name of names) while (!name.startsWith(start)) start = start.slice(0, -1);
  return start.slice(0, Math.max(start.lastIndexOf("-"), start.lastIndexOf("_"), start.lastIndexOf(".")) + 1);
}

/** A board's text with its rows' noun: a model board's rows are model groups where Standard's are run groups. */
export function say(m: Model, text: string): string {
  return m.d.group.kind === "model" ? text.replace(/\b([Rr])un group/g, (_, r: string) => `${r === "R" ? "M" : "m"}odel group`) : text;
}

/** Precompute each run group's two-line upright bar label (`[model, meta]`) in linear time over *ids*. */
function buildUprightLabels(ids: readonly string[], cfg: Record<string, BoardConfiguration>): Record<string, readonly [string, string]> {
  const shortModels = new Map<string, Set<string>>();
  for (const id of ids) {
    const short = cfg[id].team?.lineup_label || modelShort(cfg[id].model);
    const set = shortModels.get(short) ?? new Set<string>();
    set.add(cfg[id].model);
    shortModels.set(short, set);
  }
  const line1 = new Map(ids.map((id) => {
    const { model, team } = cfg[id], short = team?.lineup_label || modelShort(model);
    return [id, team?.lineup_label || ((shortModels.get(short)?.size ?? 0) > 1 ? model : short)] as const;
  }));
  const meta = new Map(ids.map((id) => [id, cfg[id].team ? [] : [cfg[id].harness, effortName(cfg[id].effort, cfg[id].effort_label)].filter(Boolean)]));
  let buckets = new Map<string, string[]>();
  for (const id of ids) {
    const key = `${line1.get(id)}\0${meta.get(id)!.join(" · ")}`;
    const group = buckets.get(key) ?? [];
    group.push(id);
    buckets.set(key, group);
  }
  const parts: ((id: string) => string | null | undefined)[] = [
    (id) => cfg[id].provider, (id) => cfg[id].harness_version, (id) => cfg[id].name ?? null,
    (id) => (cfg[id].effort === PROVIDER_DEFAULT ? "not requested" : "requested"), (id) => id,
  ];
  for (const part of parts) {
    const next = new Map<string, string[]>();
    for (const [key, same] of buckets) {
      if (same.length < 2) continue;
      if (new Set(same.map(part)).size < 2) { next.set(key, same); continue; }
      for (const id of same) {
        const val = part(id);
        if (val) meta.get(id)!.push(val);
        const nextKey = `${key}\0${val ?? ""}`;
        const group = next.get(nextKey) ?? [];
        group.push(id);
        next.set(nextKey, group);
      }
    }
    buckets = next;
    if (!buckets.size) break;
  }
  return Object.fromEntries(ids.map((id) => [id, [line1.get(id)!, meta.get(id)!.join(" · ")] as const]));
}

/** Index one stored board document; duplicate labels gain the agent's name. */
export function buildModel(d: Board): Model {
  const cfg = Object.fromEntries(d.configurations.map((c) => [c.key, c]));
  const ids = d.configurations.map((c) => c.key);
  const cellIdx = new Map<string, Map<string, Cell>>();
  // Each measure's cell count and range, stored on a board that opens without its cells and counted from them on any other.
  const ranges = new Map(Object.entries(d.first_view?.cell_range ?? {}));
  for (const c of d.cells) {
    if (!d.first_view) {
      const { n, low, high } = ranges.get(c.key) ?? { n: 0, low: Infinity, high: -Infinity };
      ranges.set(c.key, { n: n + 1, low: Math.min(low, c.lo ?? c.mean), high: Math.max(high, c.hi ?? c.mean) });
    }
    const k = `${c.key}|${c.config}`;
    if (!cellIdx.has(k)) cellIdx.set(k, new Map());
    cellIdx.get(k)!.set(c.task, c);
  }
  /** Each run group's stored task values, with its tasks' places in them. */
  const values = new Map(Object.entries(d.task_values ?? {}).map(([id, part]) => [id, { ...part, at: new Map(part.tasks.map((t, i) => [t, i])) }]));
  /** Run group *id*'s mean and count of a measure on *task*, from its values part, or from its cell on a board read whole. */
  const cell = (key: string, id: string, task: string): TaskValue | undefined => {
    const part = values.get(id), at = part?.at.get(task);
    if (!part) return cellIdx.get(`${key}|${id}`)?.get(task);
    const mean = at === undefined ? undefined : part.mean[key]?.[at], n = at === undefined ? undefined : part.n[key]?.[at];
    return mean === null || mean === undefined || n === null || n === undefined ? undefined : { task, mean, n };
  };
  /** Rows by their key, for lookups. */
  const index = <T,>(rows: T[], key: (r: T) => string) => new Map(rows.map((r) => [key(r), r]));
  const cfgIdx = index(d.configs, (r) => `${r.key}|${r.config}`);
  const roundIdx = index(d.usage?.rounds ?? [], (r) => `${r.key}|${r.config}`);
  /** *row* when its *n* tasks cover half of those run group *id* was scored on. */
  const covered = <T,>(row: T | undefined, id: string, n: (row: T) => number) => (row && coversHalf(n(row), cfg[id].tasks) ? row : undefined);
  const tfIdx = index(d.task_field, (r) => `${r.key}|${r.task}`);
  const mfIdx = index(d.metric_field, (r) => r.key);
  const pairIdx = index(d.pairs, (r) => `${r.key}|${r.a}|${r.b}`);
  const frontierIdx = index(d.frontier, (r) => r.config);
  const spIdx = index(d.stats.pairs, (r) => `${r.a}|${r.b}`);
  // Every scored task, from the stored task list, so run groups outside the compared set have their
  // tasks too; each shows its name, or `org/name` where two orgs' tasks share one.
  // Review finding (a values part can name a task this list lacks), shown invalid: a build reads the list and the
  // cells from the same trials, and a task version is deleted only once its runs are gone (`task_deletion.py`).
  const tasks = [...new Set([...d.tasks.map((t) => t.task), ...d.cells.map((c) => c.task)])].sort();
  const sharing = new Map<string, number>();
  for (const t of d.tasks) sharing.set(t.name, (sharing.get(t.name) ?? 0) + 1);
  const nameOf = new Map(d.tasks.map((t) => [t.task, sharing.get(t.name)! > 1 ? t.task : t.name]));
  /** A task's full name: its bare name, or org/name where two orgs share it. */
  const full = (t: string) => nameOf.get(t) ?? t;
  // Twin names keep their orgs less the start every such org shares, since the 88 px axis would print only
  // that start (Writing Output Bench's `writing-article/x` and `writing-landing/x` all cut to `writing-ar…`).
  const twins = new Set(d.tasks.filter((t) => sharing.get(t.name)! > 1).map((t) => t.task));
  // Review finding (PR 1418, twins from unrelated org families keep their full org/name) does not hold:
  // of 18 stored boards (production, read-only, 2026-11-02) one has twins, and all 12 share `writing-`.
  const lead = sharedStart([...twins]);
  /** A task's name with the org start every twin shares left out. */
  const shown = (t: string) => (twins.has(t) ? full(t).slice(lead.length) : full(t));
  let suffix = shown(tasks[0] ?? "");
  for (const t of tasks) while (suffix && !shown(t).endsWith(suffix)) suffix = suffix.slice(1);
  suffix = suffix.startsWith("-") ? suffix : "";
  // Shared labels gain the agent, then the provider, the agent's version and the full model name, and
  // a model group's saved name last, so a model board's rows go by their model too.
  // Review finding (PR 1418, Standard rows lose their saved names) does not hold: only a model group's
  // row carries `name` (`_selection` in analyze_stats.py), so Standard rows read as they did before.
  const label: Record<string, string> = Object.fromEntries(distinguish(ids, (id) => labelFor(cfg[id]), [(id) => cfg[id].harness, (id) => cfg[id].provider, (id) => cfg[id].harness_version, (id) => cfg[id].model, (id) => cfg[id].name ?? null, (id) => (cfg[id].effort === PROVIDER_DEFAULT ? "not requested" : "requested"), (id) => id]));
  const uprightLabel = buildUprightLabels(ids, cfg);
  /** Run group *id*'s mean reward, or -1 when it has none, for sorting. */
  const reward = (id: string) => cfgIdx.get(`reward|${id}`)?.mean ?? -1;
  return {
    d, ids, cfg, tasks, label, uprightLabel,
    complete: ids.filter((id) => cfg[id].complete),
    compared: d.compared?.configs ?? ids.filter((id) => cfg[id].compared ?? cfg[id].complete),
    shared: d.compared?.tasks ?? null,
    byLabel: Object.fromEntries(ids.map((id) => [label[id], id])),
    reg: Object.fromEntries(d.metrics.map((m) => [m.key, m])),
    hasValues: hasTaskValues(d), cell,
    cells: (key, id) => values.get(id)?.tasks.flatMap((task) => cell(key, id, task) ?? []) ?? [...(cellIdx.get(`${key}|${id}`)?.values() ?? [])],
    row: (key, id) => covered(cfgIdx.get(`${key}|${id}`), id, (r) => r.n),
    stored: (key, id) => cfgIdx.get(`${key}|${id}`),
    round: (key, id) => covered(roundIdx.get(`${key}|${id}`), id, (r) => r.tasks),
    taskField: (key, task) => tfIdx.get(`${key}|${task}`),
    metricField: (key) => mfIdx.get(key),
    peak: (key) => ranges.get(key)?.high ?? 0,
    floor: (key) => ranges.get(key)?.low ?? 0,
    // Review finding (PR 1376, equal task means whose trials vary stay offered) does not hold: of 825
    // stored measures (production, 2026-11-01), none has one mean with varying trials, so trial range suffices.
    flat: (key) => { const range = ranges.get(key); return !!range && range.n >= 2 && range.low === range.high; },
    pair: (key, a, b) => pairIdx.get(`${key}|${a}|${b}`),
    frontier: (id) => frontierIdx.get(id),
    statPair: (a, b) => spIdx.get(`${a}|${b}`),
    taskShort: (t) => { const name = shown(t); return suffix && name.endsWith(suffix) ? name.slice(0, -suffix.length) : name; },
    taskName: full,
    has: (key) => ids.some((id) => cfgIdx.has(`${key}|${id}`)),
    order: [...ids].sort((a, b) => reward(b) - reward(a)),
  };
}

/** A metric's label, unit and direction from the registry, or the board's own entry. */
export function meta(m: Model, key: string): { label: string; unit: string; direction: "higher" | "lower" | "neutral" } {
  const r = m.reg[key], i = INFO[key];
  if (r) return { label: r.label, unit: r.unit, direction: r.direction };
  return { label: i?.[0] ?? key, unit: "fraction", direction: DIRECTION[key] ?? "higher" };
}

/** Failure signals: the agent failure rate and the registry's Reliability rows. */
export const failSignals = (m: Model) => ["agent_failure", ...m.d.metrics.filter((r) => r.group === "Reliability").map((r) => r.key)];
/** The unit a ranking's bars print a measure in: its own, but a percent for a failure signal's fraction. */
export const barUnit = (m: Model, key: string) => (meta(m, key).unit === "fraction" && failSignals(m).includes(key) ? "percent" : meta(m, key).unit);

/** The label, method and reason shown in a chart's (i) and tooltip. */
export function whatWhy(m: Model, key: string): { label: string; what: string; why: string } {
  const i = INFO[key], r = m.reg[key];
  const text = r?.method || (isMatched(m) ? undefined : UNMATCHED[key]) || i?.[1] || "";
  const what = isFullRounds(m)
    ? text.replace(STANDARD_RULE, "").replaceAll("compared run groups", m.d.group.kind === "model" ? setName(m, "") : "complete run groups")
    : m.d.group.kind === "model"
      ? text.replace(STANDARD_RULE, "").replaceAll("compared run groups", setName(m, "")) : text;
  return { label: meta(m, key).label, what: say(m, what), why: say(m, i?.[2] ?? "") };
}

/** A board row's selection and Export id: a model group's key (two groups of one model share a
    configuration), else its run group's configuration. */
// Review finding (PR 1383, model boards stored before `name`) does not hold: model boards are first
// stored by #1382, whose builder writes each group's name, so every model board row carries one.
export const boardRowId = (c: BoardConfiguration) => (c.name ? `group:${c.key}` : `row:${c.id}`);

/** How a board's text names the run groups its field statistics compare: complete model groups on
    rebuilt model boards, model groups with attempts on legacy ones, else the Standard wording. */
export const setName = (m: Model, standard: string, one = false) => (m.d.group.kind === "model"
  ? (isFullRounds(m)
    ? (one ? "complete model group" : "complete model groups")
    : (one ? "model group with attempts" : "model groups with attempts"))
  : standard);

/** A value in its unit: money, durations, token counts, fractions and p-values. */
export function fmt(unit: string, v: number | null | undefined): string {
  if (v === null || v === undefined || Number.isNaN(v)) return "–";
  // A rate under 0.1 keeps a third decimal (failure rates of 0.0121 and 0.0144 both read 0.01), and one under
  // 0.001 (an edit share of 0.0006) a significant digit, so none prints as zero or rounds up to 0.001.
  if (unit === "fraction") {
    if (v !== 0 && Math.abs(v) < 0.001) return v.toPrecision(1);
    return v !== 0 && Math.abs(v) < 0.1 ? v.toFixed(3) : Math.abs(v) < 10 ? v.toFixed(2) : v.toFixed(0);
  }
  // A rate of rare events reads as a percent: 1.4% of attempts, where 0.014 read as a score.
  if (unit === "percent" && v !== 0 && Math.abs(v) < 0.0005) return `${(v * 100).toPrecision(1)}%`;
  if (unit === "percent") return v === 0 ? "0%" : `${(v * 100).toFixed(Math.abs(v) < 0.1 ? 1 : 0)}%`;
  if (unit === "usd") return v === 0 ? "$0" : v < 0.1 ? `$${v.toFixed(3)}` : v < 100 ? `$${v.toFixed(2)}` : `$${v.toFixed(0)}`;
  if (unit === "seconds") return v < 90 ? `${v.toFixed(0)} s` : v < 5400 ? `${(v / 60).toFixed(1)} min` : `${(v / 3600).toFixed(1)} h`;
  // Keep the rounded millisecond display below a second until the value reaches it.
  if (unit === "milliseconds") return v < 1000 ? `${Math.min(Math.round(v), 999)} ms` : `${(v / 1000).toFixed(v < 10000 ? 2 : 1)} s`;
  if (unit === "tokens") return v >= 1e9 ? `${(v / 1e9).toFixed(1)}B` : v >= 1e6 ? `${(v / 1e6).toFixed(1)}M` : v >= 1e3 ? `${(v / 1e3).toFixed(0)}k` : v.toFixed(0);
  if (unit === "tokens_per_second") return `${v < 10 ? v.toFixed(1) : v.toFixed(0)} tok/s`;
  if (unit === "ratio") return `${v.toFixed(1)}×`;
  // Skill calls ran 0.003 per trial on RandomBench, which two decimals print as zero.
  if (unit === "count") return v !== 0 && Math.abs(v) < 0.005 ? v.toPrecision(1) : v < 1 ? v.toFixed(2) : v < 10 ? v.toFixed(1) : v.toFixed(0);
  if (unit === "p") return v < 0.001 ? "<0.001" : v.toFixed(3);
  // One precision per value, so an interval reads 1.00 to 2.37, not 1 to 2.365.
  return Math.abs(v) < 100 ? v.toFixed(2) : String(Math.round(v));
}

/** A p-value. */
export const fp = (v: number | null | undefined) => fmt("p", v);
/** A p-value as it reads inline: `p = 0.031`, `p < 0.001` below the printed precision, `p –` when missing. */
export const pIs = (v: number | null | undefined) => { const s = fp(v); return s === "–" ? "p –" : s.startsWith("<") ? `p < ${s.slice(1)}` : `p = ${s}`; };
/** A signed gap to *places* decimals, two unless told. */
export const signed = (v: number | null | undefined, places = 2) => (v === null || v === undefined ? "–"
  : Math.abs(v) < 0.5 * 10 ** -places ? (0).toFixed(places) : `${v >= 0 ? "+" : ""}${v.toFixed(places)}`);
/** What a paired test with identical differences shows in place of a p-value. */
export const ALL_EQUAL = "all differences equal";
/** Whether every difference of a pair is equal and not zero, which leaves its t statistic undefined. */
export const allEqual = (r: { p_t: number | null; delta: number }) => r.p_t === null && r.delta !== 0;
/** A paired test's raw p as shown, through *show*: none when every difference is equal and not zero. */
export const rawP = (r: { p_t: number | null; delta: number }, show = pIs) => (allEqual(r) ? ALL_EQUAL : show(r.p_t));
/** " (n = k)" when fewer than five tasks back a figure, else nothing: a pair's gap and a group's ability use it. */
export const fewN = (n: number | undefined) => (n !== undefined && n < 5 ? ` (n = ${n})` : "");
/** A gap with the task count beside it when fewer than five tasks back it. */
export const gapN = (r: { delta: number; n: number }) => `${signed(r.delta)}${fewN(r.n)}`;
/** A missing or non-numeric value. */
export const bad = (v: number | null | undefined): v is null | undefined => v === null || v === undefined || Number.isNaN(v);
