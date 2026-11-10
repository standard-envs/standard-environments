import type { Board, BoardConfiguration, BoardMetric } from "@/data/analyze-board";
import { DEFAULT_EFFORT_LABEL, PROVIDER_DEFAULT } from "@/lib/effort-label";

type Cell = Board["cells"][number];
type ConfigRow = Board["configs"][number];

/** Standard's rule for choosing the run groups it compares, which a model board's help leaves out. */
const STANDARD_RULE = ": the complete ones, or with fewer than three, the leading ones by tasks covered";

/** Why each measure matters; the label only where no registry row names the measure. A
    grader's own dimensions and criteria carry no entry: they show under the grader's names. */
export const INFO: Record<string, [label: string | null, what: string | null, why: string]> = {
  total_tokens: ["Total tokens", "Input plus output tokens, cached input included, as the leaderboard counts them.", "One number for how much text a run group moved, to set against its cost."],
  reward: ["Mean reward","The grader's 0 to 1 score, averaged over attempts on a task and then over tasks.", "The headline: how much of each task the run group gets right."],
  criterion_pass_fraction: [null, null, "Partial credit across the task's criteria; separates near misses from complete failures."],
  criterion_all_pass: [null, null, "The strict bar: a task counts only when every criterion holds."],
  agent_failure: ["Agent failure rate", "Each task's share of counted trials that failed for a reason attributed to the agent, not the platform, averaged over tasks. The tooltip also gives the attempt-level rate, over every counted attempt.", "A run group that crashes or times out wastes the whole trial, whatever it would have scored."],
  tool_errors: [null, null, "Errors cost turns and tokens; a high count usually means the agent misuses its tools."],
  tool_error_rate: [null, null, "Errors relative to calls, so long and short runs compare fairly."],
  truncated_turns: [null, null, "Turns cut by an output or context limit lose work and often derail the run."],
  gateway_failed_requests: [null, null, "Provider-side failures that slow or break a run; separates flaky providers from weak agents."],
  cost_usd: [null, null, "What a run costs; read against reward to get cost per point of quality."],
  cost_per_tenth: ["Cost per 0.1 reward", "A run group's mean cost per trial divided by its mean reward in tenths, from the stored frontier row.", "What a tenth of a point of quality costs, the figure to compare at a fixed budget."],
  input_tokens: [null, null, "Context the agent reads each turn; the main driver of price for long agentic runs."],
  uncached_input_tokens: [null, null, "Uncached input is billed at full price; it explains most cost gaps between run groups with similar totals."],
  cached_tokens: [null, null, "Cached input is billed at a fraction of the price; more caching means cheaper long runs."],
  output_tokens: [null, null, "What the model writes, reasoning included; output is the most expensive token class."],
  reasoning_tokens: [null, null, "Thinking spent before acting; shows how much of the output budget goes to reasoning."],
  thinking_share: [null, null, "Whether a higher effort setting actually buys more thinking, and how much of the bill it is."],
  cache_hit_rate: [null, null, "High hit rates keep long runs affordable; a drop often means the agent rewrites its context."],
  cache_write_tokens: [null, null, "Writes are priced apart from reads; heavy writing with few reads wastes money."],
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
  pass1: ["Pass rate at the line", "Share of attempts per task scoring at or above the chosen line, averaged over tasks. One attempt per task gets an exact Clopper-Pearson interval; repeated attempts get a bootstrap over tasks.", "Turns a fractional score into the yes or no a team acts on, with an interval that is honest at ten tasks."],
  cover: ["Coverage curve (Cover@τ)", "For each line τ from 0 to 1, the share of tasks whose mean reward reaches τ.", "Shows the whole distribution at once: a curve that stays high to the right solves tasks fully, not just partly."],
  pass_at_k: ["pass@k and pass^k", "pass@k: chance that at least one of k attempts reaches the line (unbiased estimator). pass^k: chance that all k do.", "pass@k is the ceiling with retries; pass^k is what you can rely on every time. The gap between them is luck."],
  retry_gain: ["Retry gain", "pass@k minus pass@1 at the chosen line, k up to 5.", "How much rerunning a failed task helps; large gains mean results depend on retries."],
  luck: ["Luck dependence", "pass@1 minus pass^k: how much of the single-run score fails to hold on every run.", "A high value means a single run's score is partly luck."],
  consistency: ["Outcome consistency", "Mean over tasks of (2p − 1)², where p is the share of attempts passing the line. 1 means every task always passes or always fails. Blank where each task ran once.", "Teams need to know whether a run group behaves the same way twice."],
  mixed_share: ["Mixed-task share", "Share of tasks where some attempts pass the line and some fail.", "Tasks the run group only sometimes solves; reruns change their result."],
  stable_share: ["Stable solve share", "Share of tasks whose mean reward over all attempts is at least 0.85. Blank where each task ran once.", "Tasks the run group solves reliably, not just once."],
  run_sd: ["Run-to-run spread", "Mean standard deviation of reward across attempts on the same task.", "Noise in one run group's score; the floor below which differences are not real."],
  best_minus_mean: ["Best minus mean", "Mean over tasks of the best attempt's reward minus the mean attempt's.", "What a best-of-k pipeline could gain over a single run."],
  cvar20: ["Tail risk (CVaR 20%)", "Mean reward of the worst 20% of attempts.", "How bad the bad runs are; a high mean can hide a dangerous tail."],
  resource_consistency: ["Resource consistency", "exp(−mean coefficient of variation) of cost, wall time and tool calls across attempts on the same task. 1 means identical every time.", "Predictable cost and time matter for budgeting and pipelines."],
  action_consistency: ["Action-mix consistency", "1 minus the mean Jensen-Shannon divergence between the tool mixes (read, search, edit, run, other) of attempts on the same task.", "Whether the agent works the same way each time, even when the score matches."],
  icc: ["Intraclass correlation", "Share of reward variance explained by which task it is rather than by run-to-run noise (one-way random effects).", "High ICC means scores are driven by tasks, so more tasks beat more reruns."],
  effective_attempts: ["Effective attempts per task", "k / (1 + (k − 1)·ICC): how many independent attempts the reruns are worth.", "Tells you whether another rerun adds information or just repeats it."],
  ability: ["Rasch ability", "Ability θ from a fractional-response Rasch model: P(score) = sigmoid(θ − difficulty), fitted over every run group and task, ±1.96 standard errors.", "Puts run groups on one scale that accounts for which tasks each one ran, so partial coverage compares fairly."],
  omnibus: ["Omnibus tests", `Friedman rank test and repeated-measures ANOVA across the compared run groups on the tasks they all share${STANDARD_RULE}. Kendall's W is the effect size.`, "One test of whether any run group differs, before any pairwise claim; it controls false positives across many models."],
  gap: ["Paired gap on shared tasks", "Mean per-task difference between two run groups, 95% paired t interval, Holm-adjusted p (paired t, or the exact sign test when every difference is equal), and the smallest gap a paired t test detects at 80% power (Miller 2024).", "Pairing removes task difficulty; the adjusted p and the detectable gap say whether a difference is real or noise."],
  tests: ["Significance tests", "Paired t, Wilcoxon signed-rank, sign test, McNemar on passing the 0.5 line, paired t interval, Holm adjustment over all pairs of compared run groups, minimum detectable effect, normalized gain.", "Different tests make different assumptions; agreement across them is what makes a claim safe to publish."],
  ranks: ["Rank intervals and tiers", "Each run group's rank in 4,000 bootstrap resamples of tasks (2.5th to 97.5th percentile), and tiers of run groups not significantly different from the tier leader after Holm adjustment.", "Ranks look precise but are not; the interval shows which places in a leaderboard are actually earned."],
  judge_dumbbell: ["Two graders, side by side", "Per run group: its mean reward from each of two graders, on the cases both graded, paired across this benchmark's groups by each task's case.", "Where two graders agree, either can stand in for the other; a long line marks a run group they score differently."],
  judge_stats: ["Grader agreement", "Pearson, Spearman and Kendall correlations between two graders' rewards, across run groups and across individual cases, and their mean absolute gap.", "Rank agreement says whether the two graders would order run groups the same way."],
  judge_cases: ["Two graders, case by case", "Each point is one run group on one case.", "Shows where one grader is more generous or harsher than the other."],
  length_bias: ["Length bias", "Rank correlation, inside each task, between a trial's output tokens and its reward, in this group; the p-value treats each task as one cluster.", "Whether longer runs score higher or lower than shorter runs of the same task."],
  discrimination: ["Task discrimination", "Item-rest correlation: how well a task's scores across run groups agree with their scores on all other tasks. Saturated tasks (field mean ≥ 0.9 or ≤ 0.1, or almost no spread) and tasks every run group scored alike have none. Grey bars are not significant for this many run groups (Benjamini-Hochberg across tasks).", "Low-discrimination and saturated tasks add noise or nothing to a ranking."],
  difficulty: ["Task difficulty and discrimination", "Each task's field mean reward (lower is harder) against its discrimination. Only outliers are named.", "The best tasks are moderately hard and discriminating; the corners show tasks to fix or drop."],
  task_corr: ["Task correlation", "Pearson correlation of task scores across the compared run groups, one score per run group. Pairs at 0.9 or above are marked as possible duplicates only when significant for this many run groups; with few run groups, unrelated pairs reach that by chance, and the card says how many.", "Near-duplicate tasks count the same signal twice and overstate certainty."],
  round_total: ["Per round", "Each task's mean usage over its counted attempts, summed over the tasks a run group covered: what one pass over the benchmark used. Retried attempts are left out.", "What one pass over the benchmark costs each run group, in money and in tokens."],
  retried_total: ["Retries per round", "What the attempts a retry replaced spent, divided over each task's counted runs and summed over the tasks a run group covered: spend on top of Per round.", "Separates what replaced attempts cost from what the counted work cost."],
  shared_totals: ["Shared-task totals", "Two run groups' per-round usage of their counted attempts, summed over only the tasks both have a value on, with their difference and ratio.", "Compares cost and tokens on the same work, so a run group that covered more tasks is not charged for them."],
  cost_frontier: ["Reward against cost", "Each run group's mean reward against its mean cost per trial, on a log scale. The dashed step joins the complete run groups no cheaper complete run group outscores; a hollow point covered fewer tasks and is not ranked.", "Names the run groups worth considering at each budget; a point under the step is beaten on both."],
  time_frontier: ["Reward against waiting time", "Each run group's mean reward against its median task wall time, on a log scale. The dashed step joins the complete run groups no faster complete run group outscores; a hollow point covered fewer tasks and is not ranked.", "Names the run groups worth considering when waiting is the constraint."],
  token_split: ["Where the tokens go", "Tokens per trial split into uncached input, cached input and output, each the median across tasks, drawn as shares of their sum.", "Cached input is billed at a fraction of the price, so the split explains most price gaps between run groups with similar totals."],
  time_split: ["Where the time goes", "Mean time per trial in environment setup, agent setup, the agent working and grading, drawn as shares of the first three; grading runs after the agent finishes, outside wall time, and is shown as its own span.", "Separates the agent's own working time from the platform's overhead."],
  trial_outcomes: ["Trial outcomes", "Counted attempts, including those a retry replaced, by how they ended: scored, scored with no answer, failed by the agent or by the system, unscored, or void.", "A failed or void trial is wasted whatever it would have scored; who failed says whether to fix the agent or the platform."],
  tool_mix: ["Tool mix", "Each run group's tool calls split into reading, searching, editing, running and the rest, averaged per trial.", "Shows how a run group works: how much it reads before editing, and whether it runs code to check itself."],
  snr: ["Signal-to-noise per task", "Spread of task means across run groups divided by the mean spread across reruns of that task.", "Below 1, reruns of one run group vary more than run groups differ: the task cannot rank them."],
};

/** Which way is better for statistics that are not registry metrics. */
export const DIRECTION: Record<string, "higher" | "lower" | "neutral"> = {
  pass1: "higher", retry_gain: "neutral", luck: "lower", consistency: "higher", mixed_share: "lower", stable_share: "higher",
  run_sd: "lower", best_minus_mean: "lower", cvar20: "higher", resource_consistency: "higher", action_consistency: "higher", icc: "higher",
  effective_attempts: "neutral", agent_failure: "lower",
};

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
export function labelFor(c: { model: string; effort: string | null; effort_label?: string | null }): string {
  return [modelShort(c.model), effortName(c.effort, c.effort_label)].filter(Boolean).join(" ");
}

/** An effort as the board names it: a known level as is, a default by the level it ran at (`shown`, else the shared label), any other as thinking. */
function effortName(effort: string | null, shown?: string | null): string {
  if (!effort) return "";
  if (EFFORTS.includes(effort)) return effort;
  if (effort === PROVIDER_DEFAULT) return shown ?? DEFAULT_EFFORT_LABEL;
  return `thinking ${effort.replaceAll("_", " ")}`;
}

/** Who an outcome row's failure falls to, or null when the row did not fail. */
export function failedBy(row: Board["outcomes"][number]): "agent" | "system" | null {
  if (row.outcome_class !== "failed") return null;
  return row.fclass === "system" ? "system" : "agent";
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
  byLabel: Record<string, string>;
  reg: Record<string, BoardMetric>;
  cell: (key: string, id: string, task: string) => Cell | undefined;
  cells: (key: string, id: string) => Cell[];
  row: (key: string, id: string) => ConfigRow | undefined;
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
  repeat: (key: string, id: string) => Board["repeats"][number] | undefined;
  statPair: (a: string, b: string) => Board["stats"]["pairs"][number] | undefined;
  /** A task's name as an axis prints it: the parts every task shares left out. */
  taskShort: (task: string) => string;
  /** A task's full name, as a tooltip or a sentence prints it. */
  taskName: (task: string) => string;
  has: (key: string) => boolean;
  /** How many of the board's tasks hold a value of a measure. */
  taskCount: (key: string) => number;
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

/** Index one stored board document; duplicate labels gain the agent's name. */
export function buildModel(d: Board): Model {
  const cfg = Object.fromEntries(d.configurations.map((c) => [c.key, c]));
  const ids = d.configurations.map((c) => c.key);
  const cellIdx = new Map<string, Map<string, Cell>>(), peaks = new Map<string, number>(), floors = new Map<string, number>();
  const counts = new Map<string, number>(), keyTasks = new Map<string, Set<string>>();
  for (const c of d.cells) {
    keyTasks.set(c.key, (keyTasks.get(c.key) ?? new Set()).add(c.task));
    peaks.set(c.key, Math.max(peaks.get(c.key) ?? -Infinity, c.hi ?? c.mean));
    floors.set(c.key, Math.min(floors.get(c.key) ?? Infinity, c.lo ?? c.mean));
    counts.set(c.key, (counts.get(c.key) ?? 0) + 1);
    const k = `${c.key}|${c.config}`;
    if (!cellIdx.has(k)) cellIdx.set(k, new Map());
    cellIdx.get(k)!.set(c.task, c);
  }
  /** Rows by their key, for lookups. */
  const index = <T,>(rows: T[], key: (r: T) => string) => new Map(rows.map((r) => [key(r), r]));
  const cfgIdx = index(d.configs, (r) => `${r.key}|${r.config}`);
  const tfIdx = index(d.task_field, (r) => `${r.key}|${r.task}`);
  const mfIdx = index(d.metric_field, (r) => r.key);
  const pairIdx = index(d.pairs, (r) => `${r.key}|${r.a}|${r.b}`);
  const frontierIdx = index(d.frontier, (r) => r.config);
  const repIdx = index(d.repeats, (r) => `${r.key}|${r.config}`);
  const spIdx = index(d.stats.pairs, (r) => `${r.a}|${r.b}`);
  // Every scored task, from the stored task list, so run groups outside the compared set have their
  // tasks too; each shows its name, or `org/name` where two orgs' tasks share one.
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
  /** Run group *id*'s mean reward, or -1 when it has none, for sorting. */
  const reward = (id: string) => cfgIdx.get(`reward|${id}`)?.mean ?? -1;
  return {
    d, ids, cfg, tasks, label,
    complete: ids.filter((id) => cfg[id].complete),
    compared: d.compared?.configs ?? ids.filter((id) => cfg[id].compared ?? cfg[id].complete),
    shared: d.compared?.tasks ?? null,
    byLabel: Object.fromEntries(ids.map((id) => [label[id], id])),
    reg: Object.fromEntries(d.metrics.map((m) => [m.key, m])),
    cell: (key, id, task) => cellIdx.get(`${key}|${id}`)?.get(task),
    cells: (key, id) => [...(cellIdx.get(`${key}|${id}`)?.values() ?? [])],
    row: (key, id) => cfgIdx.get(`${key}|${id}`),
    taskField: (key, task) => tfIdx.get(`${key}|${task}`),
    metricField: (key) => mfIdx.get(key),
    peak: (key) => peaks.get(key) ?? 0,
    floor: (key) => floors.get(key) ?? 0,
    // Review finding (PR 1376, equal task means whose trials vary stay offered) does not hold: of 825
    // stored measures (production, 2026-11-01), none has one mean with varying trials, so trial range suffices.
    flat: (key) => (counts.get(key) ?? 0) >= 2 && peaks.get(key) === floors.get(key),
    pair: (key, a, b) => pairIdx.get(`${key}|${a}|${b}`),
    frontier: (id) => frontierIdx.get(id),
    repeat: (key, id) => repIdx.get(`${key}|${id}`),
    statPair: (a, b) => spIdx.get(`${a}|${b}`),
    taskShort: (t) => { const name = shown(t); return suffix && name.endsWith(suffix) ? name.slice(0, -suffix.length) : name; },
    taskName: full,
    has: (key) => ids.some((id) => cfgIdx.has(`${key}|${id}`)),
    taskCount: (key) => keyTasks.get(key)?.size ?? 0,
    order: [...ids].sort((a, b) => reward(b) - reward(a)),
  };
}

/** A grader's key under the grader's own name: `reward:recall` is "recall", `judge:x/y` is "Judge: x y". */
export function graderName(key: string): string | null {
  const own = /^(reward|judge):(.+)$/.exec(key);
  return own ? `${own[1] === "judge" ? "Judge: " : ""}${own[2].replace(/[_/]/g, " ")}` : null;
}

/** A metric's label, unit and direction from the registry, or the board's own entry. A grader's
    key above 1 anywhere on the board is a count with no better direction, otherwise a score. */
export function meta(m: Model, key: string): { label: string; unit: string; direction: "higher" | "lower" | "neutral" } {
  const r = m.reg[key], i = INFO[key], own = graderName(key);
  if (r) return { label: r.label, unit: r.unit, direction: r.direction };
  // The field holds the compared run groups only, so the cells speak for a group with none.
  if (own) return Math.max(m.metricField(key)?.hi ?? 0, m.peak(key)) > 1 ? { label: own, unit: "count", direction: "neutral" } : { label: own, unit: "fraction", direction: "higher" };
  return { label: i?.[0] ?? key, unit: "fraction", direction: DIRECTION[key] ?? "higher" };
}

/** What a grader criterion (`judge:` key) is, since no registry row describes one. */
const JUDGE_INFO = ["A criterion the grader scored on each case, averaged per task and then over the run group's tasks.",
  "Shows which run groups the grader rates higher on this one criterion."] as const;

/** The label, method and reason shown in a chart's (i) and tooltip. */
export function whatWhy(m: Model, key: string): { label: string; what: string; why: string } {
  const i = INFO[key], r = m.reg[key];
  // A grader's criterion has no registry row; its cells and run-group rows are plain means.
  const j = key.startsWith("judge:") ? JUDGE_INFO : undefined;
  const text = r?.method || i?.[1] || j?.[0] || "";
  // A model board compares every group with attempts, so its help drops Standard's rule for choosing run groups.
  const what = m.d.group.kind === "model"
    ? text.replace(STANDARD_RULE, "").replaceAll("compared run groups", setName(m, "")) : text;
  return { label: meta(m, key).label, what: say(m, what), why: say(m, i?.[2] ?? j?.[1] ?? "") };
}

/** A board row's selection and Export id: a model group's key (two groups of one model share a
    configuration), else its run group's configuration. */
// Review finding (PR 1383, model boards stored before `name`) does not hold: model boards are first
// stored by #1382, whose builder writes each group's name, so every model board row carries one.
export const boardRowId = (c: BoardConfiguration) => (c.name ? `group:${c.key}` : `row:${c.id}`);

/** How a board's text names the run groups its field statistics compare: a model board's groups with
    attempts (`one` for a single member), else the Standard wording the caller gives. */
export const setName = (m: Model, standard: string, one = false) => (m.d.group.kind === "model"
  ? (one ? "model group with attempts" : "model groups with attempts") : standard);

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
  if (unit === "percent") return v === 0 ? "0%" : `${(v * 100).toFixed(Math.abs(v) < 0.1 ? 1 : 0)}%`;
  if (unit === "usd") return v === 0 ? "$0" : v < 0.1 ? `$${v.toFixed(3)}` : v < 100 ? `$${v.toFixed(2)}` : `$${v.toFixed(0)}`;
  if (unit === "seconds") return v < 90 ? `${v.toFixed(0)} s` : v < 5400 ? `${(v / 60).toFixed(1)} min` : `${(v / 3600).toFixed(1)} h`;
  if (unit === "tokens") return v >= 1e9 ? `${(v / 1e9).toFixed(1)}B` : v >= 1e6 ? `${(v / 1e6).toFixed(1)}M` : v >= 1e3 ? `${(v / 1e3).toFixed(0)}k` : v.toFixed(0);
  if (unit === "tokens_per_second") return `${v < 10 ? v.toFixed(1) : v.toFixed(0)} tok/s`;
  if (unit === "ratio") return `${v.toFixed(1)}×`;
  if (unit === "count") return v < 1 ? v.toFixed(2) : v < 10 ? v.toFixed(1) : v.toFixed(0);
  if (unit === "p") return v < 0.001 ? "<0.001" : v.toFixed(3);
  // One precision per value, so an interval reads 1.00 to 2.37, not 1 to 2.365.
  return Math.abs(v) < 100 ? v.toFixed(2) : String(Math.round(v));
}

/** A p-value. */
export const fp = (v: number | null | undefined) => fmt("p", v);
/** A p-value as it reads inline: `p = 0.031`, `p < 0.001` below the printed precision, `p –` when missing. */
export const pIs = (v: number | null | undefined) => { const s = fp(v); return s === "–" ? "p –" : s.startsWith("<") ? `p < ${s.slice(1)}` : `p = ${s}`; };
/** A signed gap to two decimals. */
export const signed = (v: number | null | undefined) => (v === null || v === undefined ? "–" : Math.abs(v) < 0.005 ? "0.00" : `${v >= 0 ? "+" : ""}${v.toFixed(2)}`);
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
