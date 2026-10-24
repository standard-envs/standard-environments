import type { ReactNode } from "react";
import type { Board, BoardJudge } from "@/data/analyze-board";
import {
  curveLine, curves, frontierScatter, headToHead, judgeCases, judgeDumbbell, lengthBias, linesByTask, logUnit, metricRows, outcomes,
  rankChart, ranked, rerun, scopeIds, spread, stacked, taskCorr, taskDifficulty, taskGrid, taskQuality, type Built, type View,
} from "./board-charts";
import { DIRECTION, fmt, fp, meta, signed, whatWhy } from "./board-model";
import { PALETTE } from "./board-theme";

/** A card's own settings: rows shown, chosen metric, and the board's pass line. */
export interface CardState { scope: string; metric: string; tau: string }
/** One chart or table on the board, and the sector it belongs to. */
export interface Card {
  sector: string; id: string; title: string; why: [string, string]; wide?: boolean; scope?: boolean; taus?: boolean; info?: string;
  list?: (v: View, judge: BoardJudge | null) => string[];
  sub: (v: View, metric: string, tau: string) => string;
  show?: (v: View, judge: BoardJudge | null) => boolean;
  build?: (v: View, c: CardState, judge: BoardJudge | null) => Built;
  table?: (v: View, c: CardState, judge: BoardJudge | null) => ReactNode;
}

/** A ranked card's subtitle: the measure per trial, then how the registry combines its tasks. */
const perTrial = (v: View, k: string) => `${whatWhy(v.m, k).label}, per trial, ${v.m.reg[k]?.config_aggregate ?? "mean"} over tasks.${bySize(v, k)}`;
/** A ranking's note for a measure with no better direction: its order is by size alone. */
const bySize = (v: View, k: string) => (meta(v.m, k).direction === "neutral" ? " Neither direction is better, so the order is by size alone." : "");

/** The stored registry rows of one group, in registry order; `seconds` splits time from cost. */
const registry = (v: View, group: string, seconds?: boolean) =>
  v.m.d.metrics.filter((r) => r.group === group && (seconds === undefined || (r.unit === "seconds") === seconds)).map((r) => r.key);
/** Every key the board stores a configuration value for; rubric criteria and reward dimensions are in no registry row. */
const stored = (v: View) => [...new Set(v.m.d.configs.map((r) => r.key))];
/** Known issues first, then alphabetical: the order judge criteria are listed in. */
const knownFirst = (a: string, b: string) => (a === "judge:known_issues" ? -1 : b === "judge:known_issues" ? 1 : a.localeCompare(b));
/** Outcome measures: reward, the registry's Quality rows, then every stored judge criterion. */
const QUALITY = (v: View) => ["reward", ...registry(v, "Quality"), ...stored(v).filter((k) => k.startsWith("judge:")).sort(knownFirst)];
/** Failure signals: the agent failure rate and the registry's Reliability rows. */
const FAIL = (v: View) => ["agent_failure", ...registry(v, "Reliability")];
/** Cost and token measures: the registry's efficiency rows not in seconds. */
const COST = (v: View) => registry(v, "Efficiency and cost", false);
/** Time measures: the registry's efficiency rows in seconds. */
const TIME = (v: View) => registry(v, "Efficiency and cost", true);
/** Behaviour measures: the registry's Behaviour rows. */
const BEHAV = (v: View) => registry(v, "Behaviour");
type ConfigStats = Board["stats"]["config"][string];
// Typed against the schema, so a renamed stored field fails to compile instead of drawing blank.
const PER_LINE = ["retry_gain", "luck", "consistency", "mixed_share"] as const satisfies readonly (keyof ConfigStats["pass"][string])[];
const PER_CONFIG = ["stable_share", "run_sd", "best_minus_mean", "cvar20", "resource_consistency", "action_consistency", "icc", "effective_attempts"] as const satisfies readonly (keyof ConfigStats)[];
const RELIAB: string[] = [...PER_LINE, ...PER_CONFIG];
/** The team's specialist reviewers whose findings this board stores, from its value rows. */
const reviewers = (v: View) => stored(v).flatMap((k) => /^reward:([^/]+)\/findings$/.exec(k)?.[1] ?? []).sort();

/** The measures of a list that have a stored value for some configuration. */
const avail = (v: View, keys: (v: View) => string[]) => keys(v).filter(v.m.has);
/** Whether the lineup holds a single configuration. */
const one = (v: View) => v.lineup.length === 1;
/** The judge pairing's criteria, known issues first. */
const criteria = (_v: View, judge: BoardJudge | null) => Object.keys(judge?.criteria ?? {}).sort(knownFirst);

/** A reliability measure for one configuration; the pass-line ones read the chosen line. */
function relValue(v: View, id: string, field: string, tau: string): number | null {
  const r = v.m.d.stats.config[id];
  if (!r) return null;
  const line = PER_LINE.find((f) => f === field);
  if (line) return r.pass[tau]?.[line] ?? null;
  const own = PER_CONFIG.find((f) => f === field);
  return own ? r[own] ?? null : null;
}

/** The board's sectors in reading order. */
export const SECTORS = [
  { id: "outcome", name: "Outcome and quality", blurb: "How well each configuration did the work, how evenly across tasks, and how sure we can be." },
  { id: "reliability", name: "Consistency and reruns", blurb: "Whether a configuration does the same thing twice, and how its trials end. The rerun measures need reruns of the same task and show only configurations that reran one." },
  { id: "significance", name: "Head to head and significance", blurb: "Which differences are real: one omnibus test, then Holm-adjusted paired comparisons, rank intervals and the smallest gap these tasks can detect." },
  { id: "cost", name: "Cost and tokens", blurb: "What each point of reward costs, and where the tokens go." },
  { id: "time", name: "Time", blurb: "How long a trial takes, and which phase the time goes to." },
  { id: "behaviour", name: "Behaviour", blurb: "How each configuration works: turns, tools, and the mix of reading, editing and running." },
  { id: "judge", name: "Judge validity", blurb: "Whether the LLM judge agrees with the answer key on the same review cases, paired across this benchmark's groups by each task's case." },
  { id: "tasks", name: "Tasks", blurb: "Which tasks separate configurations, which are saturated, and which duplicate each other." },
];

/** Every card on the board. */
export const CARDS: Card[] = [
  { sector: "outcome", id: "q-rank", wide: true, scope: true, list: (v) => avail(v, QUALITY), title: "Ranked, with 95% intervals",
    sub: (v, k) => `${whatWhy(v.m, k).label}: mean over tasks, 95% Student t interval across tasks (shown at five or more tasks). Hollow marks covered fewer tasks.${bySize(v, k)}`,
    why: ["Dot and interval, ranked.", "The order is the leaderboard; overlapping intervals say when neighbours are not really apart."],
    build: (v, c) => ranked(v, metricRows(v, c.metric, c.scope), c.metric, { ci: true }) },
  { sector: "outcome", id: "q-task", wide: true, list: (v) => avail(v, QUALITY), title: "By task",
    sub: (v) => (one(v) ? `${v.m.label[v.lineup[0]]}, tasks from its lowest to its highest value. Grey bands: the field's range and middle half; dashed: its median.`
      : "One line per configuration. Tasks run left to right from the lowest field median to the highest. Hover a task to compare every configuration on it."),
    why: ["Interaction plot.", "Lines across ordered tasks show where configurations cross; with categories on the axis, read the points, not the slopes."],
    build: (v, c) => linesByTask(v, c.metric) },
  { sector: "outcome", id: "q-pass", scope: true, taus: true, info: "pass1", title: "Pass rate at the line",
    sub: (_v, _k, tau) => `Share of attempts per task scoring at least ${tau}, averaged over tasks, with an exact (Clopper-Pearson) or bootstrap 95% interval.`,
    why: ["Dot and exact interval.", "At ten tasks a normal-theory interval is wrong; the exact interval is honest."],
    build: (v, c) => ranked(v, scopeIds(v, c.scope).filter((id) => v.m.d.stats.config[id]).map((id) => {
      const p = v.m.d.stats.config[id].pass[c.tau];
      return { config: id, value: p?.pass1, low: p?.ci_low, high: p?.ci_high, extra: [["Interval", p?.ci_method ?? "–"]] as [string, string][] };
    }), "pass1", { ci: true, unit: "fraction" }) },
  { sector: "outcome", id: "q-cover", info: "cover", title: "Coverage curve (Cover@τ)",
    sub: () => "Share of tasks whose mean reward reaches each line τ. Curves further up and to the right solve more tasks fully.",
    why: ["Line over a continuous threshold.", "One curve shows the whole distribution instead of one cut-off."],
    build: (v) => curves(v, (id) => {
      const s = v.m.d.stats.config[id];
      return s ? [curveLine(v, id, v.m.label[id], Object.entries(s.cover).map(([t, x]) => [Number(t), x]).sort((a, b) => a[0]! - b[0]!))] : null;
    }, { xName: "Line τ", yName: "Share of tasks", xMin: 0, xMax: 1, xFmt: (x) => x.toFixed(1), infoKey: "cover", emptyText: "Add a configuration to see its curve" }) },
  { sector: "outcome", id: "q-spread", scope: true, info: "reward", title: "How even across tasks",
    sub: () => "Box: the middle half of the task means. Whiskers: the lowest and highest task. Dots: each task.",
    why: ["Box plot with the points.", "Two configurations with the same mean can differ in how often they collapse."],
    build: (v, c) => spread(v, "reward", c.scope) },
  { sector: "outcome", id: "q-irt", scope: true, info: "ability", title: "Rasch ability",
    sub: () => "Ability on one scale fitted over every configuration and task, ±1.96 standard errors. Accounts for configurations that ran only some tasks.",
    why: ["Dot and interval, ranked.", "The same reading as the leaderboard, on a scale that adjusts for task difficulty."],
    build: (v, c) => ranked(v, scopeIds(v, c.scope).flatMap((id) => {
      const a = v.m.d.stats.irt_ability[id];
      return a && a.ability !== null && a.se !== null ? [{ config: id, value: a.ability, low: a.ability - 1.96 * a.se, high: a.ability + 1.96 * a.se }] : [];
    }), "ability", { ci: true, unit: "plain", dir: "higher", label: "Ability θ" }) },
  { sector: "outcome", id: "q-findings", scope: true, info: "submitted_findings", title: "Findings by reviewer", show: (v) => reviewers(v).length > 0,
    sub: () => "Mean findings per task that each specialist reviewer in the team submitted.",
    why: ["Stacked bar.", "The length is the total; the segments show which reviewer supplies it."],
    build: (v, c) => stacked(v, reviewers(v).map((r, i) => ({ key: `reward:${r}/findings`, label: r.replace("_", " "), color: PALETTE[i % PALETTE.length] })),
      { scope: c.scope, sortKey: "reward:findings", unit: "count", infoKey: "submitted_findings" }) },

  { sector: "reliability", id: "r-passk", taus: true, info: "pass_at_k", title: "pass@k and pass^k",
    sub: (_v, _k, tau) => `Solid: chance at least one of k attempts reaches ${tau}. Dashed: chance all k do. Only lineup configurations that reran every task.`,
    why: ["Lines over k.", "The gap between the two lines is how much a single run's score depends on luck."],
    build: (v, c) => curves(v, (id) => {
      const p = v.m.d.stats.config[id]?.pass[c.tau];
      if (!p?.pass_at_k || !p.pass_hat_k) return null;
      /** Chart points, k against its rate, from a stored map of k to rate. */
      const pts = (r: Record<string, number | null>) => Object.entries(r).map(([k, x]) => [Number(k), x]);
      return [curveLine(v, id, `${v.m.label[id]} pass@k`, pts(p.pass_at_k)), curveLine(v, id, `${v.m.label[id]} pass^k`, pts(p.pass_hat_k), true)];
    }, { xName: "Attempts k", yName: "Probability", xMin: 1, xMinInterval: 1, xFmt: (x) => String(Math.round(x)), infoKey: "pass_at_k",
      emptyText: `None of the lineup reran tasks. Configurations with reruns: ${v.m.ids.filter((id) => (v.m.d.stats.config[id]?.k_min ?? 0) > 1).map((id) => v.m.label[id]).join(", ") || "none"}` }) },
  { sector: "reliability", id: "r-measures", scope: true, taus: true, list: () => RELIAB, title: "Reliability measures",
    sub: (v, k, tau) => `${whatWhy(v.m, k).label}.` + (v.m.ids.some((id) => v.m.d.stats.config[id]?.k_min === 1 && relValue(v, id, k, tau) === null)
      ? " Configurations that ran each task once have no value here." : ""),
    why: ["Sorted bar.", "One number per configuration; switch the measure above."],
    build: (v, c) => ranked(v, scopeIds(v, c.scope).map((id) => {
      const s = v.m.d.stats.config[id];
      return { config: id, value: relValue(v, id, c.metric, c.tau), extra: [["Attempts per task", s ? `${s.k_min}–${s.k_max}` : "–"]] as [string, string][] };
    }), c.metric, { unit: c.metric === "effective_attempts" ? "count" : "fraction", dir: DIRECTION[c.metric] }) },
  { sector: "reliability", id: "r-rerun", info: "run_sd", title: "Same task, rerun",
    sub: (v) => (one(v) ? `The tasks ${v.m.label[v.lineup[0]]} ran more than once: band from its lowest to highest run, dot at the mean.` : "Mean spread (SD) of reward across reruns of the same task. Lower is steadier."),
    why: ["Range band or ranked bar.", "Shows how much of a score is luck."],
    build: (v) => rerun(v, "reward") },
  { sector: "reliability", id: "r-outcomes", scope: true, info: "agent_failure", title: "Trial outcomes",
    sub: (v) => (v.m.d.outcomes.every((o) => o.outcome_class === "scored" && !o.no_answer) ? "Counted trials by outcome. Every counted trial in this group scored." : "Counted trials by outcome."),
    why: ["Stacked count.", "Failures and voids show up as coloured segments next to the scored ones."],
    build: (v, c) => outcomes(v, c.scope) },
  { sector: "reliability", id: "r-fail", scope: true, list: (v) => avail(v, FAIL), title: "Failure signals",
    sub: (v, k) => `${whatWhy(v.m, k).label}. Recorded for ${v.m.metricField(k)?.n ?? 0} of ${v.m.complete.length} complete configurations.`,
    why: ["Sorted bar with coverage.", "Rare events; the count of configurations that record them is stated."],
    build: (v, c) => ranked(v, metricRows(v, c.metric, c.scope), c.metric) },

  { sector: "significance", id: "s-omnibus", wide: true, info: "omnibus", title: "Is any configuration different?",
    sub: () => "Run before any pairwise claim (Reyes 2026, following Demšar 2006).",
    why: ["Two tests, one answer.", "The rank-based Friedman test does not assume normal scores; the ANOVA does."], table: (v) => <Omnibus v={v} /> },
  { sector: "significance", id: "s-gap", wide: true, info: "gap", title: "Gap on shared tasks",
    sub: (v) => (one(v) ? `${v.m.label[v.lineup[0]]} minus each configuration. Whisker: 95% paired t interval. Grey band: smaller gaps than these tasks can detect at 80% power. Filled dot: Holm p < 0.05.`
      : "Row minus column on shared tasks, with the Holm-adjusted p (* marks a raw p for a pair outside the complete set)."),
    why: ["Forest of gaps for one, matrix for several.", "A gap inside the grey band cannot be told apart from noise with these tasks."],
    build: (v) => headToHead(v) },
  { sector: "significance", id: "s-tests", wide: true, info: "tests", title: "Every test, for the lineup",
    sub: (v) => (one(v) ? `${v.m.label[v.lineup[0]]} against every other configuration.` : "Each pair in the lineup, larger mean first."),
    why: ["Table.", "Exact values belong in a table; agreement across tests is what makes a claim safe."], table: (v) => <Tests v={v} /> },
  { sector: "significance", id: "s-ranks", wide: true, info: "ranks", title: "Rank intervals and tiers",
    sub: () => "Point: rank on the full task set. Bar: 95% interval of the rank over 4,000 resamples of tasks. Tier: not significantly worse than the tier's leader (Holm).",
    why: ["Range bars on a rank axis.", "Shows which leaderboard places are earned and which are a coin toss."], build: (v) => rankChart(v) },

  { sector: "cost", id: "c-frontier", wide: true, scope: true, info: "cost_usd", title: "Reward against cost",
    sub: () => "Mean reward against mean cost per trial, log scale. Dashed step: the frontier, where no cheaper configuration scores higher. Whiskers: 95% intervals.",
    why: ["Scatter with a frontier.", "Names the configurations worth considering at each budget."],
    build: (v, c) => frontierScatter(v, "cost", "cost_frontier", { scope: c.scope, unit: "usd", xName: "Mean cost per trial (log)" }) },
  { sector: "cost", id: "c-rank", scope: true, list: (v) => avail(v, COST), title: "Ranked",
    sub: (v, k) => perTrial(v, k),
    why: ["Sorted bar, or dots on a log scale.", "Bar length means nothing on a log axis, so log metrics get dots."],
    build: (v, c) => ranked(v, metricRows(v, c.metric, c.scope), c.metric, { log: logUnit(v, c.metric) }) },
  { sector: "cost", id: "c-tenth", scope: true, info: "cost_usd", title: "Cost per 0.1 reward",
    sub: () => "Mean cost per trial divided by mean reward in tenths. Log scale; lower is better.",
    why: ["Ranked dots on a log scale.", "The column that matters for a budget."],
    build: (v, c) => ranked(v, scopeIds(v, c.scope).map((id) => ({ config: id, value: v.m.frontier(id)?.cost_per_tenth ?? null })), "cost_usd", { log: true, dir: "lower", label: "Cost per 0.1 reward" }) },
  { sector: "cost", id: "c-task", wide: true, list: (v) => avail(v, COST), title: "By task",
    sub: (v) => (one(v) ? `${v.m.label[v.lineup[0]]}, tasks from its lowest to its highest value, against the field's range.` : "One line per configuration, tasks from the lowest field median to the highest. Hover a task to compare."),
    why: ["Interaction plot.", "Shows whether cost is spread evenly or driven by a few tasks."], build: (v, c) => linesByTask(v, c.metric) },
  { sector: "cost", id: "c-tokens", scope: true, info: "uncached_input_tokens", title: "Where the tokens go",
    sub: () => "Tokens per trial, the median across tasks: uncached input, cached input, output.",
    why: ["Stacked bar.", "The cached share explains most of the price gap between configurations with similar totals."],
    build: (v, c) => stacked(v, [{ key: "uncached_input_tokens", label: "Uncached input", color: "#3fa7d6" }, { key: "cached_tokens", label: "Cached input", color: "#a9d8ee" },
      { key: "output_tokens", label: "Output", color: "#ef9a5f" }], { scope: c.scope, sortKey: "input_tokens", unit: "tokens", infoKey: "uncached_input_tokens" }) },

  { sector: "time", id: "t-frontier", wide: true, scope: true, info: "wall_seconds", title: "Reward against waiting time",
    sub: () => "Mean reward against median wall time per trial, log scale. Dashed step: the frontier, where nothing faster scores higher.",
    why: ["Scatter with a frontier.", "The cost trade-off, for teams where waiting is the constraint."],
    build: (v, c) => frontierScatter(v, "wall", "time_frontier", { scope: c.scope, unit: "seconds", xName: "Median wall time per trial (log)" }) },
  { sector: "time", id: "t-spread", scope: true, info: "wall_seconds", title: "Wall time per trial",
    sub: () => "Across tasks: box for the middle half, whiskers for the fastest and slowest task, a dot per task.",
    why: ["Box plot with the points.", "Times are skewed; the median and the slow tail matter more than the mean."], build: (v, c) => spread(v, "wall_seconds", c.scope) },
  { sector: "time", id: "t-split", scope: true, info: "agent_execution_seconds", title: "Where the time goes",
    sub: () => "Mean time per trial in each phase: environment setup, agent setup, the agent working, and grading.",
    why: ["Stacked bar.", "Separates the agent's own speed from overhead."],
    build: (v, c) => stacked(v, [{ key: "setup_seconds", label: "Environment setup", color: "#d7dce2" }, { key: "agent_setup_seconds", label: "Agent setup", color: "#a9b4c2" },
      { key: "agent_execution_seconds", label: "Agent working", color: "#3fa7d6" }, { key: "verifier_seconds", label: "Grading", color: "#8f7be0" }], { scope: c.scope, sortKey: "wall_seconds", unit: "seconds", infoKey: "agent_execution_seconds" }) },
  { sector: "time", id: "t-task", wide: true, list: (v) => avail(v, TIME), title: "By task",
    sub: (v) => (one(v) ? `${v.m.label[v.lineup[0]]}, tasks from fastest to slowest, against the field's range.` : "One line per configuration, tasks from the fastest field median to the slowest."),
    why: ["Interaction plot.", "Finds the tasks where a configuration stalls."], build: (v, c) => linesByTask(v, c.metric) },

  { sector: "behaviour", id: "b-rank", scope: true, list: (v) => avail(v, BEHAV), title: "Ranked",
    sub: (v, k) => perTrial(v, k),
    why: ["Sorted bar.", "Switch the measure above; one value per configuration."], build: (v, c) => ranked(v, metricRows(v, c.metric, c.scope), c.metric) },
  { sector: "behaviour", id: "b-mix", scope: true, info: "share_read", title: "Tool mix",
    sub: () => "Share of tool calls that read, search, edit, run, or do something else.",
    why: ["Stacked share.", "Parts of a whole; every bar is the same length, so the mix is what you compare."],
    build: (v, c) => stacked(v, [{ key: "share_read", label: "Read", color: "#3fa7d6" }, { key: "share_search", label: "Search", color: "#a9d8ee" }, { key: "share_edit", label: "Edit", color: "#ef9a5f" },
      { key: "share_run", label: "Run", color: "#8f7be0" }, { key: "share_other", label: "Other", color: "#d7dce2" }], { scope: c.scope, sortKey: "share_read", unit: "fraction", infoKey: "share_read" }) },
  { sector: "behaviour", id: "b-task", wide: true, list: (v) => avail(v, BEHAV), title: "By task",
    sub: (v) => (one(v) ? `${v.m.label[v.lineup[0]]}, tasks from its lowest to its highest value, against the field's range.` : "One line per configuration, tasks from the lowest field median to the highest."),
    why: ["Interaction plot.", "Shows which tasks make an agent loop or explore."], build: (v, c) => linesByTask(v, c.metric) },

  { sector: "judge", id: "j-dumbbell", wide: true, info: "judge_dumbbell", title: "Judge against the answer key", list: criteria, show: (_v, j) => !!j,
    sub: () => "Blue: the judge's chosen criterion. Green: the answer key's recall. Same configurations, same review cases; a short line means agreement.",
    why: ["Dumbbell.", "Two measures of one quantity per configuration; the line length is the disagreement."], build: (v, c, j) => judgeDumbbell(v, j!, c.metric) },
  { sector: "judge", id: "j-stats", wide: true, info: "judge_stats", title: "Agreement", show: (_v, j) => !!j,
    sub: () => "Correlations across configurations and across individual cases, per judge criterion.",
    why: ["Table.", "Rank correlation answers the question that matters: would the judge order configurations the same way?"], table: (_v, _c, j) => <JudgeStats judge={j!} /> },
  { sector: "judge", id: "j-cases", info: "judge_cases", title: "Case by case", list: criteria, show: (_v, j) => !!j,
    sub: () => "Each point is one configuration on one case. Dashed: perfect agreement.",
    why: ["Scatter with the identity line.", "Points above the line are where the judge is more generous than the key."], build: (v, c, j) => judgeCases(v, j!, c.metric) },
  { sector: "judge", id: "j-length", info: "length_bias", title: "Length bias", sub: () => "Reward against the number of findings each trial submitted, in this group.",
    why: ["Scatter with its rank correlation.", "A grader more correlated with volume than with quality is rewarding length."], build: (v) => lengthBias(v) },
  { sector: "judge", id: "j-missing", wide: true, info: "judge_stats", title: "Not measurable yet", sub: () => "What the remaining judge checks need.",
    why: ["List.", "Stated, not hidden."], table: (v) => <Missing v={v} /> },

  { sector: "tasks", id: "k-grid", wide: true, info: "reward", title: "Every task, every configuration",
    sub: () => "Mean reward per task and configuration. Configurations from highest mean reward to lowest; tasks from highest field mean to lowest.",
    why: ["Heatmap with values.", "The full matrix at once."], build: (v) => taskGrid(v, "reward") },
  { sector: "tasks", id: "k-disc", info: "discrimination", title: "Task discrimination",
    sub: () => "How well each task agrees with the rest at ranking configurations. Amber: saturated. Orange: below 0.2.",
    why: ["Sorted bar.", "The weakest tasks sit at the top, where they are easy to act on."], build: (v) => taskQuality(v) },
  { sector: "tasks", id: "k-diff", info: "difficulty", title: "Difficulty against discrimination",
    sub: () => "Rasch difficulty of each task against its discrimination.", why: ["Scatter.", "Good tasks sit in the upper middle; the corners need fixing."], build: (v) => taskDifficulty(v) },
  { sector: "tasks", id: "k-corr", wide: true, info: "task_corr", title: "Task correlation",
    sub: () => "Correlation of task scores across complete configurations. Pairs at 0.9 or above behave like duplicates.",
    why: ["Correlation heatmap.", "Duplicate tasks count the same signal twice."], build: (v) => taskCorr(v) },
];

const TH = "px-2 py-1.5 text-left font-medium text-muted";
const TD = "px-2 py-1.5 text-right font-mono tabular-nums";

/** One labelled figure in a small bordered box. */
function Fact({ label, children }: { label: string; children: ReactNode }) {
  return <div className="rounded border border-border-soft px-3 py-2"><div className="text-xs text-muted">{label}</div><div className="font-mono text-sm">{children}</div></div>;
}

/** The omnibus tests across complete configurations, or why they cannot run. */
function Omnibus({ v }: { v: View }) {
  const o = v.m.d.stats.omnibus;
  if (!o) return <p className="text-sm text-muted">Needs three or more complete configurations on two or more shared tasks.</p>;
  return <div className="space-y-3">
    <p className="text-sm">{(o.friedman_p ?? 1) < 0.05 ? "At least one configuration differs from the others" : "No configuration is shown to differ from the others"} (Friedman p {fp(o.friedman_p)}). Pairwise claims below are Holm-adjusted over all {o.holm_family} pairs of the {o.configs} complete configurations.</p>
    <div className="grid gap-2 sm:grid-cols-2">
      <Fact label={`Friedman χ² (df ${o.friedman_df})`}>{fmt("plain", o.friedman_chi2)} · p {fp(o.friedman_p)}</Fact>
      <Fact label="Kendall's W (agreement of ranks across tasks)">{fmt("fraction", o.kendall_w)}</Fact>
      <Fact label={`Repeated-measures ANOVA F(${o.anova_df[0]}, ${o.anova_df[1]})`}>{fmt("plain", o.anova_f)} · p {fp(o.anova_p)}</Fact>
      <Fact label="Configurations × shared tasks">{o.configs} × {o.tasks}</Fact>
    </div>
  </div>;
}

/** Every paired test for the lineup, larger mean first. */
function Tests({ v }: { v: View }) {
  const pairs = one(v)
    ? v.m.ids.filter((id) => id !== v.lineup[0]).flatMap((id) => v.m.statPair(v.lineup[0], id) ?? [])
    : v.lineup.flatMap((a, i) => v.lineup.slice(i + 1).flatMap((b) => { const r = v.m.statPair(a, b); return r ? [r.delta >= 0 ? r : v.m.statPair(b, a)!] : []; }));
  if (!pairs.length) return <p className="text-sm text-muted">Add two configurations that share two or more tasks to test the difference between them.</p>;
  pairs.sort((a, b) => b.delta - a.delta);
  return <div className="overflow-x-auto"><table className="w-full text-sm">
    <thead><tr className="border-b border-border-soft">{["Pair (first minus second)", "Tasks", "Gap", "95% paired t interval", "Paired t p", "Holm p", "Wilcoxon p", "Sign test p", "McNemar only-first/only-second · p", "Smallest detectable gap", "Normalized gain"].map((h) => <th key={h} className={TH}>{h}</th>)}</tr></thead>
    <tbody>{pairs.map((r) => <tr key={`${r.a}|${r.b}`} className="border-b border-border-soft">
      <td className="px-2 py-1.5">{v.m.label[r.a]} vs {v.m.label[r.b]}</td><td className={TD}>{r.n}</td><td className={TD}>{signed(r.delta)}</td>
      <td className={TD}>{signed(r.ci_low)} to {signed(r.ci_high)}</td><td className={TD}>{fp(r.p_t)}</td><td className={TD}>{r.p_holm !== undefined ? fp(r.p_holm) : "–"}</td>
      <td className={TD}>{fp(r.p_wilcoxon)}</td><td className={TD}>{fp(r.p_sign)}</td><td className={TD}>{r.mcnemar_a_only}/{r.mcnemar_b_only} · {fp(r.p_mcnemar)}</td>
      <td className={TD}>{fmt("p", r.mde)}</td><td className={TD}>{fmt("fraction", r.normalized_gain)}</td>
    </tr>)}</tbody>
  </table></div>;
}

/** Agreement of each judge criterion with the answer key, by configuration and by case. */
function JudgeStats({ judge }: { judge: BoardJudge }) {
  const rows = Object.entries(judge.criteria);
  /** How many configurations the pairing holds a value of criterion *name* for. */
  const configs = (name: string) => judge.configs.filter((c) => c.judge[name] != null).length;
  return <div className="overflow-x-auto"><table className="w-full text-sm">
    <thead><tr className="border-b border-border-soft">{["Judge criterion against key recall", "Level", "n", "Pearson", "Spearman", "Kendall τ (p)", "Mean |judge − key|", "ROC-AUC (key ≥ 0.5)"].map((h) => <th key={h} className={TH}>{h}</th>)}</tr></thead>
    <tbody>{rows.flatMap(([name, c]) => [
      c.config_level ? <tr key={`${name}-c`} className="border-b border-border-soft"><td className="px-2 py-1.5">{name.replace("judge:", "").replace(/_/g, " ")}</td><td className="px-2 py-1.5">configurations</td>
        <td className={TD}>{c.config_level.n}</td><td className={TD}>{fmt("fraction", c.config_level.pearson)}</td><td className={TD}>{fmt("fraction", c.config_level.spearman)}</td>
        <td className={TD}>{fmt("fraction", c.config_level.kendall)} ({fp(c.config_level.kendall_p)})</td><td className={TD}>{fmt("p", c.config_level.mean_abs_gap)}</td><td className={TD}>–</td></tr> : null,
      c.case_level ? <tr key={`${name}-k`} className="border-b border-border-soft"><td className="px-2 py-1.5">{name.replace("judge:", "").replace(/_/g, " ")}</td><td className="px-2 py-1.5">cases</td>
        <td className={TD}>{c.case_level.n}</td><td className={TD}>{fmt("fraction", c.case_level.pearson)}</td><td className={TD}>{fmt("fraction", c.case_level.spearman)}</td>
        <td className={TD}>–</td><td className={TD}>–</td><td className={TD}>{c.case_level.auc === null ? "–" : `${fmt("fraction", c.case_level.auc)} (${c.case_level.auc_positives} of ${c.case_level.n})`}</td></tr> : null,
      !c.config_level && !c.case_level ? <tr key={`${name}-few`} className="border-b border-border-soft"><td className="px-2 py-1.5">{name.replace("judge:", "").replace(/_/g, " ")}</td>
        <td colSpan={7} className="px-2 py-1.5 text-text-muted">{`Too few pairs to estimate: ${configs(name)} configuration${configs(name) === 1 ? "" : "s"} and ${c.cases.length} case${c.cases.length === 1 ? "" : "s"}; needs 3 configurations or 5 cases.`}</td></tr> : null,
    ])}</tbody>
  </table></div>;
}

/** Judge checks this board cannot run yet, with what each needs. */
function Missing({ v }: { v: View }) {
  const r = v.m.d.stats.regrades;
  return <ul className="space-y-1.5 text-sm">
    <li>Judge test-retest and Fleiss&apos; κ <span className="text-muted">· needs trials graded more than once ({r.regraded} of {r.graded} regraded here) or three or more judges per trial.</span></li>
    <li>Prediction-powered inference <span className="text-muted">· corrects a judge&apos;s mean with gold labels on a subset; where the answer key covers every case, the key&apos;s own mean is used directly.</span></li>
    <li>Judge calibration (ECE, Brier) <span className="text-muted">· needs the judge to report a confidence per verdict; not recorded.</span></li>
    <li>Position bias and pairwise transitivity <span className="text-muted">· need a pairwise judge that compares two reviews in both orders.</span></li>
  </ul>;
}
