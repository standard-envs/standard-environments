import type { ReactNode } from "react";
import type { Board, BoardJudge } from "@/data/analyze-board";
import type { DocsTargetKey } from "@/lib/docs-targets";
import {
  curveLine, curves, frontierScatter, headToHead, judgeCases, judgeDumbbell, lengthBias, linesByTask, logScale, metricRows, outcomes,
  pairName, rankChart, ranked, REBUILDING, rerun, retriedTotals, roundTotals, scopeIds, spread, stacked, taskCorr, taskDifficulty, taskGrid, taskQuality, type Built, type View,
} from "./board-charts";
import { bad, DIRECTION, failedBy, fewN, fmt, fp, gapN, meta, pIs, rawP, say, setName, signed, whatWhy, type Model } from "./board-model";
import { DuplicatePairs, JudgesCompared, TaskTable, ToolTable, WeakTasks } from "./board-tables";
import { TD, TH } from "./board-ui";
import { SectorBalanced, SectorGate, SectorGrid, SectorMarks, SectorMix, SectorRanks, SectorScores } from "./board-sectors";

/** A card's own settings: rows shown, chosen metric, and the board's pass line. */
export interface CardState { scope: string; metric: string; tau: string }
/** One chart or table on the board, and the sector it belongs to. */
export interface Card {
  sector: string; id: string; title: string; why: [string, string]; wide?: boolean; scope?: boolean; taus?: boolean; info?: string;
  /** A card that draws only the lineup; its All draws every run group as the lineup. */
  widens?: boolean;
  list?: (v: View, judge: BoardJudge | null) => string[];
  /** Measures the list leaves out because each holds one value everywhere; the card names them. */
  flat?: (v: View) => string[];
  sub: (v: View, metric: string, tau: string) => string;
  show?: (v: View, judge: BoardJudge | null) => boolean;
  build?: (v: View, c: CardState, judge: BoardJudge | null) => Built;
  /** A card of its own markup. *draw* puts a built chart in it, with the key and notes a chart card gets. */
  table?: (v: View, c: CardState, judge: BoardJudge | null, draw: (built: Built) => ReactNode) => ReactNode;
  /** A card with both: it opens on the table, and a switch draws the chart instead. */
  views?: boolean;
}

/** A ranked card's subtitle: the measure per trial, then how the registry combines its tasks. */
const perTrial = (v: View, k: string) => `${whatWhy(v.m, k).label}, per trial, ${v.m.reg[k]?.config_aggregate ?? "mean"} over tasks.${bySize(v, k)}`;
/** A by-task card's subtitle; the field's range and median order are named only where the board stores
    them (a group with no compared set has none, and one sharing some tasks has them there). */
const byTask = (v: View, k: string, single: string, many: string) => {
  const field = v.m.d.task_field.some((r) => r.key === k);
  const rest = field && partial(v, k, v.lineup) ? ", then the tasks with no field median by the lineup's own median" : "";
  return one(v) ? `${v.m.label[v.lineup[0]]}, tasks ${single}${field ? ", against the field's range" : ""}.`
    : `One line per run group, tasks ${field ? many + rest : "from the lowest median across them to the highest"}. Hover a task to compare.`;
};
/** Whether a task of *k* drawn for run groups *ids* has no field median: outside the compared set, or not measured there. */
const partial = (v: View, k: string, ids: readonly string[]) => v.m.tasks.some((t) => !v.m.taskField(k, t) && ids.some((id) => !bad(v.m.cell(k, id, t)?.mean)));
/** The set the field statistics compare, as a caption opens it; nothing below three run groups. A model
    board compares every group with attempts, so it never adds Standard's "those covering the most tasks". */
const overSet = (v: View) => (v.m.compared.length < 3 ? "" : `Over ${v.m.compared.length} ${setName(v.m, "run groups")} on ${v.m.shared ?? "their"} shared tasks${
  v.m.d.group.kind === "model" || v.m.compared.every((id) => v.m.cfg[id].complete) ? "" : ", those covering the most tasks, as fewer than three ran every task"}; the lineup does not change it. `);
/** A ranking's note for a measure with no better direction: its order is by size alone. */
const bySize = (v: View, k: string) => (meta(v.m, k).direction === "neutral" ? " Neither direction is better, so the order is by size alone." : "");

/** Units that measure time or speed, which the Time sector draws instead of Cost. */
const TIMED = new Set(["seconds", "tokens_per_second"]);
/** The stored registry rows of one group, in registry order; `timed` splits time and speed from cost. */
const registry = (v: View, group: string, timed?: boolean) =>
  v.m.d.metrics.filter((r) => r.group === group && (timed === undefined || TIMED.has(r.unit) === timed)).map((r) => r.key);
/** The stored judge criteria in name order; the board stores only ones that compare run groups across tasks. */
const judged = (v: View) => [...new Set(v.m.d.configs.filter((r) => r.key.startsWith("judge:")).map((r) => r.key))].sort();
/** Outcome measures: reward, the registry's Quality rows (each grader's reward dimensions), the judge
    criteria, then the Rubric rows that aggregate a grader's criteria. */
// The headline `reward` is the `reward` dimension itself, so its `reward:reward` row is not offered again.
const QUALITY = (v: View) => ["reward", ...registry(v, "Quality").filter((k) => k !== "reward:reward"), ...judged(v), ...registry(v, "Rubric")];
/** A per-task card's subtitle: the table first, then what the chart draws. */
const taskSub = (v: View, k: string, single: string, many: string) =>
  `${whatWhy(v.m, k).label} on each task, opening on the tasks where the ${setName(v.m, "run groups")} differ most. Chart: ${byTask(v, k, single, many)}`;
/** A per-task card's table: the lineup, or every run group when it is empty. */
const taskTable = (v: View, c: CardState) => <TaskTable v={v} metric={c.metric} ids={v.lineup.length ? v.lineup : v.m.order} />;
/** Failure signals: the agent failure rate and the registry's Reliability rows. */
const FAIL = (v: View) => ["agent_failure", ...registry(v, "Reliability")];
/** Cost and token measures: the registry's efficiency rows that are not time or speed. */
const COST = (v: View) => registry(v, "Efficiency and cost", false);
/** Time measures: the registry's efficiency rows in seconds or tokens per second. */
const TIME = (v: View) => registry(v, "Efficiency and cost", true);
/** Behaviour measures: the registry's Behaviour rows. */
const BEHAV = (v: View) => registry(v, "Behaviour");
type ConfigStats = Board["stats"]["config"][string];
// Typed against the schema, so a renamed stored field fails to compile instead of drawing blank.
const PER_LINE = ["retry_gain", "luck", "consistency", "mixed_share"] as const satisfies readonly (keyof ConfigStats["pass"][string])[];
const PER_CONFIG = ["stable_share", "run_sd", "best_minus_mean", "cvar20", "resource_consistency", "action_consistency", "icc", "effective_attempts"] as const satisfies readonly (keyof ConfigStats)[];
const RELIAB: string[] = [...PER_LINE, ...PER_CONFIG];

/** Whether a measure holds one value everywhere and is left out; the headline reward is always offered, so its card stays. */
const dropped = (v: View, k: string) => k !== "reward" && v.m.flat(k);
/** An agent-failure row with the attempt-level rate beside its task-averaged one: failed attempts over every counted attempt, retried ones included. */
function withAttemptRate(v: View, row: ReturnType<typeof metricRows>[number]): ReturnType<typeof metricRows>[number] {
  // Counted as the stored measure counts them (analyze_queries.py): void and system failures are out.
  const mine = v.m.d.outcomes.filter((o) => o.config === row.config && ["scored", "failed"].includes(o.outcome_class) && failedBy(o) !== "system");
  const all = mine.reduce((s, o) => s + o.trials, 0);
  const failed = mine.filter((o) => failedBy(o) === "agent").reduce((s, o) => s + o.trials, 0);
  return all ? { ...row, extra: [...(row.extra ?? []), ["Attempt-level rate", `${fmt("percent", failed / all)} (${failed} of ${all} attempts)`]] } : row;
}
/** Whether every run group's tail risk prints as 0.00: the worst fifth of tasks scores 0 for each (RandomBench, 2026-11-04). */
const tailNearZero = (v: View, tau: string) => {
  const xs = v.m.ids.map((id) => relValue(v, id, "cvar20", tau)).filter((x): x is number => !bad(x));
  return xs.length > 0 && xs.every((x) => Math.abs(x) < 0.005);
};
/** The measures of a list that some run group has a stored value for, less those holding one value everywhere. */
const avail = (v: View, keys: (v: View) => string[]) => keys(v).filter((k) => v.m.has(k) && !dropped(v, k));
/** The measures of a list that hold one value in every cell, which a card names instead of offering. */
const flatOf = (v: View, keys: (v: View) => string[]) => keys(v).filter((k) => v.m.has(k) && dropped(v, k));
/** The usage measures the board totals per round and per pair, in reading order. */
const USAGE = ["cost_usd", "total_tokens", "input_tokens", "cached_tokens", "output_tokens", "reasoning_tokens"];
/** The usage measures this board has totals for; one stored before them lists cost alone, so its cards say it is rebuilding. */
// Review finding (PR 1371, keep the cards when no usage measure has a value) does not hold: the board
// hides every list card with no measured key (`cards` in analyze-board.tsx), Ranked and By task cost too.
const usageKeys = (v: View) => (v.m.d.usage ? USAGE.filter((k) => v.m.d.usage!.rounds.some((r) => r.key === k)) : ["cost_usd"]);
/** Whether the lineup holds a single run group. */
const one = (v: View) => v.lineup.length === 1;
/** Whether some run group on the board ran a task more than once (`every`: ran every task more than once). */
const reran = (v: View, every = false) => v.m.ids.some((id) => (v.m.d.stats.config[id]?.[every ? "k_min" : "k_max"] ?? 0) > 1);
/** The stored pairs of graders, each as `a vs b`. */
const pairs = (_v: View, judge: BoardJudge | null) => (judge?.pairs ?? []).map(pairName);

/** A reliability measure for one run group; the pass-line ones read the chosen line. */
function relValue(v: View, id: string, field: string, tau: string): number | null {
  const r = v.m.d.stats.config[id];
  if (!r) return null;
  const line = PER_LINE.find((f) => f === field);
  if (line) return r.pass[tau]?.[line] ?? null;
  const own = PER_CONFIG.find((f) => f === field);
  return own ? r[own] ?? null : null;
}

/** The board's sectors in reading order. Each sets `docsTarget`, the anchor the docs reader reveals for its guide section. */
export const SECTORS: { id: string; name: string; blurb: string; docsTarget?: DocsTargetKey }[] = [
  { id: "cost", name: "Cost and tokens", docsTarget: "analyze-cost", blurb: "What each point of reward costs, and where the tokens go." },
  { id: "time", name: "Time and speed", docsTarget: "analyze-time", blurb: "How long a trial takes, which phase the time goes to, and how fast the agent writes." },
  { id: "outcome", name: "Outcome and quality", docsTarget: "analyze-outcome", blurb: "How well each run group did the work, how evenly across tasks, and how sure we can be." },
  { id: "reliability", name: "Consistency and reruns", docsTarget: "analyze-reliability", blurb: "Whether a run group does the same thing twice, and how its trials end. The rerun measures need reruns of the same task and show only run groups that reran one." },
  { id: "significance", name: "Head to head and significance", docsTarget: "analyze-significance", blurb: "Which differences are real: one omnibus test, then Holm-adjusted paired comparisons, rank intervals and the smallest gap these tasks can detect." },
  { id: "behaviour", name: "Behaviour", docsTarget: "analyze-behaviour", blurb: "How each run group works: turns, tools, and the mix of reading, editing and running." },
  { id: "judge", name: "Grader agreement", docsTarget: "analyze-judge", blurb: "Whether two graders of the same cases agree, paired across this benchmark's groups by each task's case." },
  { id: "tasks", name: "Tasks", docsTarget: "analyze-tasks", blurb: "Which tasks separate run groups, which are saturated, and which duplicate each other." },
  { id: "sectors", name: "Sector", docsTarget: "analyze-sectors", blurb: "What the benchmark is made of by each task's taxonomy sector, and where each run group is strong, weak or out of order." },
];

/** Every card on the board. */
export const CARDS: Card[] = [
  { sector: "outcome", id: "q-rank", wide: true, scope: true, list: (v) => avail(v, QUALITY), flat: (v) => flatOf(v, QUALITY), title: "Ranked, with 95% intervals",
    sub: (v, k) => `${whatWhy(v.m, k).label}: mean over tasks, 95% Student t interval across tasks (shown at five or more tasks). Hollow marks covered fewer tasks.${bySize(v, k)}`,
    why: ["Dot and interval, ranked.", "The order is the leaderboard; overlapping intervals say when neighbours are not really apart."],
    build: (v, c) => ranked(v, metricRows(v, c.metric, c.scope), c.metric, { ci: true }) },
  { sector: "outcome", id: "q-task", wide: true, scope: true, widens: true, views: true, table: taskTable, list: (v) => avail(v, QUALITY), flat: (v) => flatOf(v, QUALITY), title: "By task",
    sub: (v, k) => taskSub(v, k, "from its lowest to its highest value", "from the lowest field median to the highest"),
    why: ["Table, or an interaction plot.", "The table names the tasks that separate run groups; the chart shows where their lines cross."],
    build: (v, c) => linesByTask(v, c.metric) },
  { sector: "outcome", id: "q-pass", scope: true, taus: true, info: "pass1", title: "Pass rate at the line",
    sub: (_v, _k, tau) => `Share of attempts per task scoring at least ${tau}, averaged over tasks, with an exact (Clopper-Pearson) or bootstrap 95% interval.`,
    why: ["Dot and exact interval.", "On few tasks a normal-theory interval is wrong; the exact interval holds at any count."],
    build: (v, c) => ranked(v, scopeIds(v, c.scope).filter((id) => v.m.d.stats.config[id]).map((id) => {
      const p = v.m.d.stats.config[id].pass[c.tau];
      return { config: id, value: p?.pass1, low: p?.ci_low, high: p?.ci_high, extra: [["Interval", p?.ci_method ?? "–"]] as [string, string][] };
    }), "pass1", { ci: true, unit: "fraction" }) },
  { sector: "outcome", id: "q-cover", scope: true, widens: true, info: "cover", title: "Coverage curve (Cover@τ)",
    sub: () => "Share of tasks whose mean reward reaches each line τ. Curves further up and to the right solve more tasks fully.",
    why: ["Line over a continuous threshold.", "One curve shows the whole distribution instead of one cut-off."],
    build: (v) => curves(v, (id) => {
      const s = v.m.d.stats.config[id];
      return s ? [curveLine(v, id, v.m.label[id], Object.entries(s.cover).map(([t, x]) => [Number(t), x]).sort((a, b) => a[0]! - b[0]!))] : null;
    }, { xName: "Line τ", yName: "Share of tasks", xMin: 0, xMax: 1, xFmt: (x) => x.toFixed(1), infoKey: "cover", emptyText: "Add a run group to see its curve" }) },
  { sector: "outcome", id: "q-spread", scope: true, info: "reward", title: "How even across tasks",
    sub: () => "Box: the middle half of the task means. Whiskers: the lowest and highest task. Dots: each task.",
    why: ["Box plot with the points.", "Two run groups with the same mean can differ in how often they collapse."],
    build: (v, c) => spread(v, "reward", c.scope) },
  { sector: "outcome", id: "q-irt", scope: true, info: "ability", title: "Rasch ability",
    sub: () => "Ability on one scale fitted over every run group and task, ±1.96 standard errors. Accounts for run groups that ran only some tasks.",
    why: ["Dot and interval, ranked.", "The same reading as the leaderboard, on a scale that adjusts for task difficulty."],
    build: (v, c) => ranked(v, scopeIds(v, c.scope).flatMap((id) => {
      const a = v.m.d.stats.irt_ability[id];
      return a && a.ability !== null && a.se !== null ? [{ config: id, value: a.ability, low: a.ability - 1.96 * a.se, high: a.ability + 1.96 * a.se, note: fewN(a.tasks).trim() || undefined }] : [];
    }), "ability", { ci: true, unit: "plain", dir: "higher", label: "Ability θ" }) },

  { sector: "reliability", id: "r-passk", scope: true, widens: true, taus: true, info: "pass_at_k", title: "pass@k and pass^k", show: (v) => reran(v, true),
    sub: (_v, _k, tau) => `Solid: chance at least one of k attempts reaches ${tau}. Dashed: chance all k do. Only run groups that reran every task are drawn.`,
    why: ["Lines over k.", "The gap between the two lines is how much a single run's score depends on luck."],
    build: (v, c) => curves(v, (id) => {
      const p = v.m.d.stats.config[id]?.pass[c.tau];
      if (!p?.pass_at_k || !p.pass_hat_k) return null;
      /** Chart points, k against its rate, from a stored map of k to rate. */
      const pts = (r: Record<string, number | null>) => Object.entries(r).map(([k, x]) => [Number(k), x]);
      return [curveLine(v, id, `${v.m.label[id]} pass@k`, pts(p.pass_at_k)), curveLine(v, id, `${v.m.label[id]} pass^k`, pts(p.pass_hat_k), true)];
    }, { xName: "Attempts k", yName: "Probability", xMin: 1, xMinInterval: 1, xFmt: (x) => String(Math.round(x)), infoKey: "pass_at_k",
      emptyText: `None of these run groups reran every task. Run groups that did: ${v.m.ids.filter((id) => (v.m.d.stats.config[id]?.k_min ?? 0) > 1).map((id) => v.m.label[id]).join(", ") || "none"}` }) },
  { sector: "reliability", id: "r-measures", scope: true, taus: true, title: "Reliability measures",
    list: (v) => RELIAB.filter((k) => v.m.ids.some((id) => relValue(v, id, k, v.tau) !== null)),
    sub: (v, k, tau) => {
      const lacking = v.m.ids.filter((id) => v.m.d.stats.config[id]?.k_min === 1 && relValue(v, id, k, tau) === null);
      return `${whatWhy(v.m, k).label}.${bySize(v, k)}` + (!lacking.length ? "" : lacking.every((id) => v.m.d.stats.config[id].k_max === 1)
        ? " Run groups that ran each task once have no value here." : " Run groups that did not rerun every task have no value here.")
        + (k === "cvar20" && tailNearZero(v, tau) ? " The worst fifth of tasks scores about 0 for every run group, so this tail does not tell them apart; the axis runs 0 to 1." : "");
    },
    why: ["Sorted bar.", "One number per run group; switch the measure above."],
    build: (v, c) => ranked(v, scopeIds(v, c.scope).map((id) => {
      const s = v.m.d.stats.config[id];
      const value = relValue(v, id, c.metric, c.tau);
      // A tail of one value is named, not read as a measure of how bad the bad runs are.
      const note = c.metric === "cvar20" && s?.cvar20_flat ? `worst 20% all equal (${fmt("fraction", value)})` : undefined;
      return { config: id, value, note, extra: [["Attempts per task", s ? `${s.k_min}–${s.k_max}` : "–"]] as [string, string][] };
    }), c.metric, { unit: c.metric === "effective_attempts" ? "count" : "fraction", dir: DIRECTION[c.metric], max: c.metric === "cvar20" && tailNearZero(v, c.tau) ? 1 : undefined }) },
  { sector: "reliability", id: "r-rerun", info: "run_sd", title: "Same task, rerun", show: (v) => reran(v),
    sub: (v) => (one(v) ? `The tasks ${v.m.label[v.lineup[0]]} ran more than once: band from its lowest to highest run, dot at the mean.` : "Mean spread (SD) of reward across reruns of the same task. Lower is steadier."),
    why: ["Range band or ranked bar.", "Shows how much of a score is luck."],
    build: (v) => rerun(v, "reward") },
  { sector: "reliability", id: "r-outcomes", scope: true, info: "trial_outcomes", title: "Trial outcomes",
    sub: (v) => (v.m.d.outcomes.every((o) => o.outcome_class === "scored" && !o.no_answer) ? "Counted attempts, including those a retry replaced, by outcome. Every counted attempt in this group scored." : "Counted attempts, including those a retry replaced, by outcome."),
    why: ["Stacked count.", "Failures and voids show up as coloured segments next to the scored ones."],
    build: (v, c) => outcomes(v, c.scope) },
  { sector: "reliability", id: "r-fail", scope: true, list: (v) => avail(v, FAIL), flat: (v) => flatOf(v, FAIL), title: "Failure signals",
    sub: (v, k) => `${whatWhy(v.m, k).label}${k === "agent_failure" ? ": each task's share of attempts the agent failed, averaged over tasks; system failures are left out, which Trial outcomes counts, and the tooltip gives the rate over attempts" : ""}. Recorded for ${v.m.ids.filter((id) => v.m.row(k, id)).length} of ${v.m.ids.length} run groups.`,
    why: ["Sorted bar with coverage.", "Rare events; the count of run groups that record them is stated."],
    build: (v, c) => { const rows = metricRows(v, c.metric, c.scope).map((r) => (c.metric === "agent_failure" ? withAttemptRate(v, r) : r)); return ranked(v, rows, c.metric, { log: logScale(v, c.metric, rows.map((r) => r.value)), unit: meta(v.m, c.metric).unit === "fraction" ? "percent" : undefined }); } },

  { sector: "significance", id: "s-omnibus", wide: true, info: "omnibus", title: "Is any run group different?",
    sub: (v) => `${overSet(v)}Run before any pairwise claim (Reyes 2026, following Demšar 2006).`,
    why: ["Two tests, read together.", "The rank-based Friedman test does not assume normal scores; the ANOVA does. The verdict says when they disagree and which pairs hold."], table: (v) => <Omnibus v={v} /> },
  { sector: "significance", id: "s-gap", wide: true, scope: true, widens: true, info: "gap", title: "Gap on shared tasks",
    sub: (v) => (one(v) ? `${v.m.label[v.lineup[0]]} minus each run group. Whisker: 95% paired t interval. Grey band: smaller gaps than these tasks can detect at 80% power. Filled dot: Holm p < 0.05.`
      : "Row minus column on shared tasks, with the Holm-adjusted p (* marks a raw p for a pair outside the compared set)."),
    why: ["Forest of gaps for one, matrix for several.", "A gap whose Holm p is 0.05 or more cannot be told apart from noise with these tasks."],
    build: (v) => headToHead(v) },
  { sector: "significance", id: "s-tests", wide: true, scope: true, widens: true, info: "tests", title: "Every paired test",
    sub: (v) => (one(v) ? `${v.m.label[v.lineup[0]]} against every other run group.` : "Each pair of these run groups, larger mean first."),
    why: ["Table.", "Exact values belong in a table; agreement across tests is what makes a claim safe."], table: (v) => <Tests v={v} /> },
  { sector: "significance", id: "s-ranks", wide: true, info: "ranks", title: "Rank intervals and tiers",
    sub: (v) => `${overSet(v)}Point: rank on the shared tasks. Bar: 95% interval of the rank over 4,000 resamples of tasks. Tier: not significantly worse than the tier's leader (Holm).`,
    why: ["Range bars on a rank axis.", "Shows which leaderboard places are earned and which are a coin toss."], build: (v) => rankChart(v) },

  { sector: "cost", id: "c-round", scope: true, list: usageKeys, info: "round_total", title: "Per round",
    sub: (v, k) => `${whatWhy(v.m, k).label} for one round: each task's mean over its counted attempts, summed over the tasks the run group covered; retried attempts are in Retries per round. Log scale; hover for how many tasks it summed.`,
    why: ["Ranked dots on a log scale.", "What one pass over the benchmark costs each run group, in money and in tokens."],
    build: (v, c) => roundTotals(v, c.metric, c.scope) },
  { sector: "cost", id: "c-retried", scope: true, list: usageKeys, info: "retried_total", title: "Retries per round",
    // Shown where any task had a retry, one that recorded no usage too: its bar is $0 and its tooltip
    // names the task (16 of 84 earlier attempts on production, 2026-11-02).
    show: (v) => !!v.m.d.usage?.rounds.some((r) => (r.retried_tasks ?? 0) > 0),
    sub: (v, k) => `${whatWhy(v.m, k).label} spent on attempts that a retry replaced, over one round of the run group's tasks. Hover for how many tasks had a retry.`,
    why: ["Sorted bar.", "Shows what each run group loses to attempts a retry replaced, apart from what its counted work cost."],
    build: (v, c) => retriedTotals(v, c.metric, c.scope) },
  { sector: "cost", id: "c-shared", scope: true, widens: true, list: usageKeys, info: "shared_totals", title: "Shared-task totals",
    sub: (v, k) => `${whatWhy(v.m, k).label} of the counted attempts, summed over only the tasks both run groups have a value on, so a run group that covered more tasks is not charged for them.`,
    why: ["Table.", "The net difference in cost and tokens between two run groups, on the same work."],
    table: (v, c) => <SharedTotals v={v} metric={c.metric} /> },
  { sector: "cost", id: "c-frontier", wide: true, scope: true, info: "cost_frontier", title: "Reward against cost",
    sub: () => `Mean reward against mean cost per trial, log scale. Dashed step: the frontier, where no cheaper complete run group scores higher. Whiskers: 95% intervals.`,
    why: ["Scatter with a frontier.", "Names the run groups worth considering at each budget."],
    build: (v, c) => frontierScatter(v, "cost", "cost_frontier", { scope: c.scope, unit: "usd", xName: "Mean cost per trial (log)" }) },
  { sector: "cost", id: "c-rank", scope: true, list: (v) => avail(v, COST), flat: (v) => flatOf(v, COST), title: "Ranked",
    sub: (v, k) => perTrial(v, k),
    why: ["Sorted bar, or dots on a log scale.", "Bar length means nothing on a log axis, so log metrics get dots."],
    build: (v, c) => { const rows = metricRows(v, c.metric, c.scope); return ranked(v, rows, c.metric, { log: logScale(v, c.metric, rows.map((r) => r.value)) }); } },
  { sector: "cost", id: "c-tenth", scope: true, info: "cost_per_tenth", title: "Cost per 0.1 reward",
    sub: () => "Mean cost per trial divided by mean reward in tenths. Log scale; lower is better.",
    why: ["Ranked dots on a log scale.", "The column that matters for a budget."],
    // Review finding (PR 1175, a zero-reward run group drops out here) does not apply: no stored
    // frontier row has a cost and a reward of exactly 0 (2026-10-26).
    build: (v, c) => ranked(v, scopeIds(v, c.scope).map((id) => ({ config: id, value: v.m.frontier(id)?.cost_per_tenth ?? null })), "cost_per_tenth", { log: true, unit: "usd", dir: "lower", label: "Cost per 0.1 reward" }) },
  { sector: "cost", id: "c-task", wide: true, scope: true, widens: true, views: true, table: taskTable, list: (v) => avail(v, COST), flat: (v) => flatOf(v, COST), title: "By task",
    sub: (v, k) => taskSub(v, k, "from its lowest to its highest value", "from the lowest field median to the highest"),
    why: ["Table, or an interaction plot.", "Shows whether a measure is spread evenly or driven by a few tasks, and names those tasks."], build: (v, c) => linesByTask(v, c.metric) },
  { sector: "cost", id: "c-tokens", scope: true, info: "token_split", title: "Where the tokens go",
    sub: () => "Share of tokens per trial: uncached input, cached input and output, each its median across tasks. The sum of those medians ends each bar.",
    why: ["Stacked share.", "Every bar is the same length, so run groups of any size compare on how their tokens split."],
    build: (v, c) => stacked(v, [{ key: "uncached_input_tokens", label: "Uncached input", color: "#3fa7d6" }, { key: "cached_tokens", label: "Cached input", color: "#a9d8ee" },
      { key: "output_tokens", label: "Output", color: "#ef9a5f" }], { scope: c.scope, sortKey: "input_tokens", unit: "tokens", infoKey: "token_split", share: true }) },

  { sector: "time", id: "t-frontier", wide: true, scope: true, info: "time_frontier", title: "Reward against waiting time",
    sub: () => `Mean reward against wall time, the median across tasks of each task's mean, log scale. Dashed step: the frontier, where no faster complete run group scores higher.`,
    why: ["Scatter with a frontier.", "The cost trade-off, for teams where waiting is the constraint."],
    build: (v, c) => frontierScatter(v, "wall", "time_frontier", { scope: c.scope, unit: "seconds", xName: "Median task wall time (log)" }) },
  { sector: "time", id: "t-spread", scope: true, info: "wall_seconds", title: "Wall time per trial",
    sub: () => "Across tasks, on a log scale: box for the middle half, whiskers for the fastest and slowest task, a dot per task.",
    why: ["Box plot with the points.", "Times are skewed; the median and the slow tail matter more than the mean."], build: (v, c) => spread(v, "wall_seconds", c.scope) },
  { sector: "time", id: "t-split", scope: true, info: "time_split", title: "Where the time goes",
    sub: () => "Environment setup, agent setup and the agent working, each as a share out of the three together; the label adds the three parts up (the tooltip names mean or median), where By task's legend gives a run group's median wall time. Grading runs after the agent finishes: it follows each bar as its own span.",
    why: ["Stacked share.", "Separates the agent's own working time from overhead, however long a trial runs."],
    build: (v, c) => stacked(v, [{ key: "setup_seconds", label: "Environment setup", color: "#d7dce2" }, { key: "agent_setup_seconds", label: "Agent setup", color: "#a9b4c2" },
      { key: "agent_execution_seconds", label: "Agent working", color: "#3fa7d6" }], { scope: c.scope, sortKey: "wall_seconds", unit: "seconds", infoKey: "time_split", share: true,
      after: { key: "verifier_seconds", label: "Grading", color: "#8f7be0" } }) },
  { sector: "time", id: "t-task", wide: true, scope: true, widens: true, views: true, table: taskTable, list: (v) => avail(v, TIME), flat: (v) => flatOf(v, TIME), title: "By task",
    sub: (v, k) => taskSub(v, k, "from fastest to slowest", "from the fastest field median to the slowest"),
    why: ["Table, or an interaction plot.", "Names the tasks where a run group stalls."], build: (v, c) => linesByTask(v, c.metric) },

  { sector: "behaviour", id: "b-rank", scope: true, list: (v) => avail(v, BEHAV), flat: (v) => flatOf(v, BEHAV), title: "Ranked",
    sub: (v, k) => perTrial(v, k),
    why: ["Sorted bar, or dots on a log scale.", "Switch the measure above; a count spanning ten times or more draws as dots on a log scale."],
    build: (v, c) => { const rows = metricRows(v, c.metric, c.scope); return ranked(v, rows, c.metric, { log: logScale(v, c.metric, rows.map((r) => r.value)) }); } },
  { sector: "behaviour", id: "b-mix", scope: true, info: "tool_mix", title: "Tool mix",
    sub: () => "Share of tool calls that read, search, edit, run, or do something else.",
    why: ["Stacked share.", "Parts of a whole; every bar is the same length, so the mix is what you compare."],
    build: (v, c) => stacked(v, [{ key: "share_read", label: "Read", color: "#3fa7d6" }, { key: "share_search", label: "Search", color: "#a9d8ee" }, { key: "share_edit", label: "Edit", color: "#ef9a5f" },
      { key: "share_run", label: "Run", color: "#8f7be0" }, { key: "share_other", label: "Other", color: "#d7dce2" }], { scope: c.scope, sortKey: "share_read", unit: "fraction", infoKey: "tool_mix" }) },
  { sector: "behaviour", id: "b-tools", wide: true, scope: true, info: "tool_mix", title: "Tools called",
    sub: () => "Each tool and MCP server by mean calls per trial whose trace was read; calls inside a code-mode script count as the script's own calls (Codex counts call sites, so a call in a loop counts once). Hover a value for how many traces called it.",
    why: ["Table.", "Names the tools behind the mix, so a run group's reads, searches and MCP calls can be told apart."],
    table: (v, c) => <ToolTable v={v} ids={c.scope === "lineup" && v.lineup.length ? v.lineup : v.m.order} /> },
  { sector: "behaviour", id: "b-task", wide: true, scope: true, widens: true, views: true, table: taskTable, list: (v) => avail(v, BEHAV), flat: (v) => flatOf(v, BEHAV), title: "By task",
    sub: (v, k) => taskSub(v, k, "from its lowest to its highest value", "from the lowest field median to the highest"),
    why: ["Table, or an interaction plot.", "Names the tasks that make an agent loop or explore."], build: (v, c) => linesByTask(v, c.metric) },

  { sector: "sectors", id: "sec-gate", wide: true, title: "Sectors", show: (v) => !v.m.d.sectors?.gate.ok, sub: () => "Why this board shows no sector figures.",
    why: ["Note.", "A sector figure on a few tasks is noise, so the section needs enough labelled tasks."], table: (v) => <SectorGate v={v} /> },
  { sector: "sectors", id: "sec-mix", wide: true, title: "What the benchmark is made of", show: (v) => !!v.m.d.sectors?.gate.ok,
    sub: () => "Tasks per sector on the chosen axis, from each task's primary taxonomy label.",
    why: ["Table with shares, or a pie.", "Shows which sectors carry enough tasks to say anything."], table: (v) => <SectorMix v={v} /> },
  { sector: "sectors", id: "sec-scores", wide: true, title: "Scores by domain and capability", info: "reward", scope: true, show: (v) => !!v.m.d.sectors?.gate.ok,
    sub: () => "Mean reward per run group; only pairs of five or more tasks are drawn.",
    why: ["Bars for one pair at a time.", "Shows where a run group scores high or low across domains and capabilities, which its mean over every task cannot show."],
    table: (v, c, _judge, draw) => <SectorScores v={v} scope={c.scope} draw={draw} /> },
  { sector: "sectors", id: "sec-grid", wide: true, title: "Each run group in each sector", show: (v) => !!v.m.d.sectors?.gate.ok,
    // The measures the build stored sector cells for (`analyze_sectors.KEYS`), in its order.
    list: (v) => [...new Set(v.m.d.sectors?.axes.flatMap((a) => a.cells.map((c) => c.key)) ?? [])],
    sub: (v, k) => `${whatWhy(v.m, k).label} by sector: a run group's mean over the sector's tasks, the best in each row in bold.`,
    why: ["Table.", "Where each run group gains or loses, measure by measure."], table: (v, c) => <SectorGrid v={v} metric={c.metric} /> },
  { sector: "sectors", id: "sec-marks", wide: true, title: "Strong and weak sectors", show: (v) => !!v.m.d.sectors?.gate.ok,
    sub: () => "Sectors where a run group's reward differs from its own other tasks, past a Benjamini-Hochberg correction over the sectors it was tested on.",
    why: ["Table.", "Says what a run group is good and bad at, beyond its overall score."], table: (v) => <SectorMarks v={v} /> },
  { sector: "sectors", id: "sec-ranks", wide: true, title: "Where the order changes", show: (v) => !!v.m.d.sectors?.gate.ok,
    sub: () => "The compared run groups ordered by reward inside each sector, against their order overall.",
    why: ["Table.", "Finds the sectors where the overall winner is not the best."], table: (v) => <SectorRanks v={v} /> },
  { sector: "sectors", id: "sec-balanced", wide: true, title: "Balanced across sectors", show: (v) => !!v.m.d.sectors?.gate.ok,
    sub: () => "Each run group's task-weighted reward beside the mean of its sector means, so a large sector counts once.",
    why: ["Table.", "Shows how much a rank comes from the benchmark's sector mix."], table: (v) => <SectorBalanced v={v} /> },
  { sector: "judge", id: "j-dumbbell", wide: true, info: "judge_dumbbell", title: "Two graders, side by side", list: pairs, show: (_v, j) => !!j?.pairs.length,
    sub: () => "Blue dot: the first grader, green dot: the second, each run group's mean reward on the cases both graded; the line between takes the run group's colour, and a short one means agreement.",
    why: ["Dumbbell.", "Two measures of one quantity per run group; the line length is the disagreement."], build: (v, c, j) => judgeDumbbell(v, j!, c.metric) },
  { sector: "judge", id: "j-stats", wide: true, info: "judge_stats", title: "Agreement", show: (_v, j) => !!j?.pairs.length,
    sub: () => "Correlations across run groups and across individual cases, for every two graders of a case.",
    why: ["Table.", "Rank correlation answers the question that matters: would the judge order run groups the same way?"], table: (v, _c, j) => <JudgeStats m={v.m} judge={j!} /> },
  { sector: "judge", id: "j-cases", info: "judge_cases", title: "Case by case", list: pairs, show: (_v, j) => !!j?.pairs.length,
    sub: () => "Each point is one run group on one case. Dashed: perfect agreement.",
    why: ["Scatter with the identity line.", "Points above the line are where the second grader is more generous than the first."], build: (v, c, j) => judgeCases(v, j!, c.metric) },
  { sector: "judge", id: "j-length", info: "length_bias", title: "Length bias", sub: () => "Reward against output tokens over the trials a judge graded (a deterministic grader's trials are left out), one colour per run group.",
    why: ["Scatter with its within-task rank correlation.", "Compares runs of the same task, so a hard task's long, low-scoring runs do not read as length being punished."], build: (v) => lengthBias(v) },
  { sector: "judge", id: "j-judges", wide: true, info: "judge_stats", title: "Judges compared", show: (v) => !!v.m.d.stats.judging?.judges.length,
    sub: () => "Every grade of these runs, counted and additional, by the judge its grading job named.",
    why: ["Tables.", "Shows whether a score depends on which judge graded it, and how steady one judge is when it grades the same run again."],
    table: (v) => <JudgesCompared v={v} /> },
  { sector: "judge", id: "j-missing", wide: true, info: "judge_stats", title: "Not measurable yet", sub: () => "What the remaining judge checks need.",
    why: ["List.", "Stated, not hidden."], table: (v) => <Missing v={v} /> },

  { sector: "tasks", id: "k-grid", wide: true, info: "reward", title: "Every task, every run group", views: true,
    table: (v) => <TaskTable v={v} metric="reward" ids={v.m.order} />,
    sub: (v) => `Mean reward per task and run group. Run groups from highest mean reward to lowest; ${v.m.d.task_field.some((r) => r.key === "reward")
      ? `tasks from highest field mean to lowest${partial(v, "reward", v.m.order) ? ", then the tasks outside the compared set by their mean across the run groups that ran them" : ""}`
      : "tasks from the highest mean across the run groups that ran them, since no compared set gives a field mean"}.`,
    why: ["Table, or a heatmap.", "The table opens on the tasks that separate run groups; the heatmap is the full matrix."], build: (v) => taskGrid(v, "reward") },
  { sector: "tasks", id: "k-disc", wide: true, info: "discrimination", title: "Task discrimination", views: true, table: (v) => <WeakTasks v={v} />,
    sub: (v) => `${overSet(v)}How well each task agrees with the rest at ranking run groups. Amber: saturated. Orange: below 0.2.`,
    why: ["Table, or a sorted bar.", "The weakest tasks come first, where they are easy to act on."], build: (v) => taskQuality(v) },
  { sector: "tasks", id: "k-diff", info: "difficulty", title: "Difficulty against discrimination",
    sub: (v) => `${overSet(v)}Each task's discrimination across the compared run groups against its field mean reward; only outliers are named, and grey dots are not significant.${
      v.m.d.stats.tasks.some((t) => !bad(t.discrimination)) && v.m.d.stats.tasks.every((t) => bad(t.discrimination) || t.discrimination_significant === false)
        ? ` With ${v.m.d.stats.omnibus?.configs ?? v.m.compared.length} ${setName(v.m, "run groups")} no task is significant, so every dot is grey; hover one for its name.` : ""}`, why: ["Scatter.", "Good tasks sit in the upper middle; the corners need fixing."], build: (v) => taskDifficulty(v) },
  { sector: "tasks", id: "k-corr", wide: true, info: "task_corr", title: "Task correlation", views: true, table: (v) => <DuplicatePairs v={v} />,
    sub: (v) => `${overSet(v)}Correlation of each two tasks' scores across these ${setName(v.m, "run groups")}, one score per run group. Pairs at 0.9 or above may duplicate each other; with few run groups, unrelated pairs reach that by chance.`,
    why: ["Table, or a correlation heatmap.", "Duplicate tasks count the same signal twice; the heatmap draws only the tasks in a pair at the line."], build: (v) => taskCorr(v) },
];


/** One labelled figure in a small bordered box. */
function Fact({ label, children }: { label: string; children: ReactNode }) {
  return <div className="rounded border border-border-soft px-3 py-2"><div className="text-xs text-muted">{label}</div><div className="font-mono text-sm">{children}</div></div>;
}

/** Whether a stored p clears 0.05, or null when the test was stored without one (the ANOVA with no residual variance). */
const said = (p: number | null | undefined) => (p === null || p === undefined ? null : p < 0.05);

/** The opening clause for what the rank test and the ANOVA found, each a difference, none, or not computed. */
function testsSay(ranks: boolean | null, means: boolean | null): string {
  if (ranks === null && means === null) return "Neither test could be computed on these scores";
  if (ranks === null) return `The ANOVA ${means ? "finds a difference" : "finds none"}, and the rank test could not be computed`;
  if (means === null) return `The rank test ${ranks ? "finds a difference" : "finds none"}, and the ANOVA could not be computed`;
  if (ranks && means) return "Both tests find a difference";
  if (ranks) return "The rank test finds a difference and the ANOVA does not";
  if (means) return "The ANOVA finds a difference and the rank test does not";
  return "Neither test finds a difference between the run groups";
}

/** What the two omnibus tests and the Holm-adjusted pairs say together, as one or two sentences. */
function verdict(v: View, o: NonNullable<View["m"]["d"]["stats"]["omnibus"]>) {
  const ranks = said(o.friedman_p), means = said(o.anova_p);
  const head = say(v.m, `${testsSay(ranks, means)} (Friedman ${pIs(o.friedman_p)}, ANOVA ${pIs(o.anova_p)}).`);
  // Review finding (PR 1220, a Holm-held pair hidden when both tests miss) does not apply: none of
  // the six stored omnibus boards has a held pair without a significant omnibus test (2026-10-26).
  if (!ranks && !means) return head;
  const done = v.m.compared;
  const held = done.flatMap((a, i) => done.slice(i + 1).flatMap((b) => {
    const r = v.m.statPair(a, b);
    return r && (r.p_holm ?? 1) < 0.05 ? [r.delta >= 0 ? r : v.m.statPair(b, a) ?? r] : [];
  })).sort((x, y) => (x.p_holm ?? 1) - (y.p_holm ?? 1));
  if (!held.length) return say(v.m, `${head} No pair of the ${o.holm_family} holds after the Holm adjustment, so these ${o.tasks} shared tasks cannot say which run group differs.`);
  const named = held.slice(0, 3).map((r) => `${v.m.label[r.a]} over ${v.m.label[r.b]}`).join("; ");
  return `${head} ${held.length} of the ${o.holm_family} pairs hold after the Holm adjustment: ${named}${held.length > 3 ? `; and ${held.length - 3} more` : ""}.`;
}

/** The omnibus tests across the compared run groups, or why they cannot run. */
function Omnibus({ v }: { v: View }) {
  const o = v.m.d.stats.omnibus;
  if (!o) return <p className="text-sm text-muted">Needs three or more {setName(v.m, "run groups")} sharing two or more tasks.</p>;
  return <div className="space-y-3">
    <p className="text-sm">{verdict(v, o)}</p>
    <div className="grid gap-2 sm:grid-cols-2">
      <Fact label={`Friedman χ² (df ${o.friedman_df})`}>χ² = {fmt("plain", o.friedman_chi2)}, {pIs(o.friedman_p)}</Fact>
      <Fact label="Kendall's W (agreement of ranks across tasks)">{fmt("fraction", o.kendall_w)}</Fact>
      <Fact label={`Repeated-measures ANOVA F(${o.anova_df[0]}, ${o.anova_df[1]})`}>{o.anova_p === null ? "not computed" : <>F = {fmt("plain", o.anova_f)}, {pIs(o.anova_p)}</>}</Fact>
      <Fact label={say(v.m, "Run groups × shared tasks")}>{o.configs} × {o.tasks}</Fact>
    </div>
  </div>;
}

/** Every paired test for the lineup, larger mean first. */
function Tests({ v }: { v: View }) {
  const pairs = one(v)
    ? v.m.ids.filter((id) => id !== v.lineup[0]).flatMap((id) => v.m.statPair(v.lineup[0], id) ?? [])
    : v.lineup.flatMap((a, i) => v.lineup.slice(i + 1).flatMap((b) => { const r = v.m.statPair(a, b); return r ? [r.delta >= 0 ? r : v.m.statPair(b, a)!] : []; }));
  if (!pairs.length) return <p className="text-sm text-muted">{say(v.m, "Add two run groups that share two or more tasks to test the difference between them.")}</p>;
  pairs.sort((a, b) => b.delta - a.delta);
  return <div className="overflow-x-auto"><table className="w-full text-sm">
    <thead><tr className="border-b border-border-soft">{["Pair (first minus second)", "Tasks", "Gap", "95% paired t interval", "Paired t p", "Holm p", "Wilcoxon p", "Sign test p", "McNemar only-first/only-second, p", "Smallest detectable gap", "Normalized gain"].map((h) => <th key={h} className={TH}>{h}</th>)}</tr></thead>
    <tbody>{pairs.map((r) => <tr key={`${r.a}|${r.b}`} className="border-b border-border-soft">
      <td className="px-2 py-1.5">{v.m.label[r.a]} vs {v.m.label[r.b]}</td><td className={TD}>{r.n}</td><td className={TD}>{gapN(r)}</td>
      <td className={TD}>{signed(r.ci_low)} to {signed(r.ci_high)}</td><td className={TD}>{rawP(r, fp)}</td><td className={TD}>{r.p_holm !== undefined ? fp(r.p_holm) : "–"}</td>
      <td className={TD}>{fp(r.p_wilcoxon)}</td><td className={TD}>{fp(r.p_sign)}</td><td className={TD}>{r.mcnemar_a_only}/{r.mcnemar_b_only}, {pIs(r.p_mcnemar)}</td>
      <td className={TD}>{fmt("p", r.mde)}</td><td className={TD}>{fmt("fraction", r.normalized_gain)}</td>
    </tr>)}</tbody>
  </table></div>;
}

/** How every two graders of a case agree, across run groups and across single cases. */
function JudgeStats({ m, judge }: { m: Model; judge: BoardJudge }) {
  /** One level's row of a pair's agreement statistics. */
  const level = (name: string, label: string, a: NonNullable<BoardJudge["pairs"][number]["config_level"]>) =>
    <tr key={`${name}-${label}`} className="border-b border-border-soft"><td className="px-2 py-1.5">{name}</td><td className="px-2 py-1.5">{say(m, label)}</td>
      <td className={TD}>{a.n}</td><td className={TD}>{fmt("fraction", a.pearson)}</td><td className={TD}>{fmt("fraction", a.spearman)}</td>
      <td className={TD}>{fmt("fraction", a.kendall)} ({pIs(a.kendall_p)})</td><td className={TD}>{fmt("p", a.mean_abs_gap)}</td></tr>;
  return <div className="overflow-x-auto"><table className="w-full text-sm">
    <thead><tr className="border-b border-border-soft">{["Graders", "Level", "n", "Pearson", "Spearman", "Kendall τ", "Mean |gap|"].map((h) => <th key={h} className={TH}>{h}</th>)}</tr></thead>
    <tbody>{judge.pairs.flatMap((p) => {
      const name = pairName(p);
      if (!p.config_level && !p.case_level) return [<tr key={`${name}-few`} className="border-b border-border-soft"><td className="px-2 py-1.5">{name}</td>
        <td colSpan={6} className="px-2 py-1.5 text-text-muted">{say(m, `Too few pairs to estimate: ${p.configs.length} run group${p.configs.length === 1 ? "" : "s"} and ${p.cases.length} case${p.cases.length === 1 ? "" : "s"}; needs 3 run groups or 5 cases.`)}</td></tr>];
      /** A level too small to estimate, with its count and what it needs. */
      const few = (label: string, have: number, need: number) => <tr key={`${name}-${label}`} className="border-b border-border-soft"><td className="px-2 py-1.5">{name}</td>
        <td className="px-2 py-1.5">{say(m, label)}</td><td colSpan={5} className="px-2 py-1.5 text-text-muted">{say(m, `Too few to estimate: ${have} ${label}; needs ${need}.`)}</td></tr>;
      return [p.config_level ? level(name, "run groups", p.config_level) : few("run groups", p.configs.length, 3),
        p.case_level ? level(name, "cases", p.case_level) : few("cases", p.cases.length, 5)];
    })}</tbody>
  </table></div>;
}

/** Each lineup pair's totals of one usage measure over the tasks both ran, their difference and their ratio;
    a lineup of one is paired with every other run group. */
function SharedTotals({ v, metric }: { v: View; metric: string }) {
  const usage = v.m.d.usage;
  if (!usage) return <p className="text-sm text-muted">{REBUILDING}</p>;
  const pairs = one(v) ? v.m.ids.filter((id) => id !== v.lineup[0]).map((id) => [v.lineup[0], id])
    : v.lineup.flatMap((a, i) => v.lineup.slice(i + 1).map((b) => [a, b]));
  // Review finding (PR 1371, the lone-lineup scan is cubic) stands as built: production's largest board
  // has 14 run groups (2026-11-01), so a render scans at most 13 pairs against 546 stored rows.
  const rows = pairs.flatMap(([a, b]) => {
    const r = usage.shared.find((x) => x.key === metric && ((x.a === a && x.b === b) || (x.a === b && x.b === a)));
    return r ? [{ a, b, tasks: r.tasks, x: r.a === a ? r.a_total : r.b_total, y: r.a === a ? r.b_total : r.a_total }] : [];
  });
  // A pair the stored sums hold no row for has no task both ran with a value, so the card names it.
  const unmatched = pairs.filter(([a, b]) => !rows.some((r) => r.a === a && r.b === b)).map(([a, b]) => `${v.m.label[a]} vs ${v.m.label[b]}`);
  // Many pairs at a large lineup (28 at 8 run groups), so the list opens from a one-line count.
  const none = unmatched.length ? <details className="mt-2 text-sm text-muted"><summary>{`${unmatched.length} pair${unmatched.length === 1 ? " has" : "s have"} no task both ran with a value`}</summary>
    <p>{`No task both ran has a value for: ${unmatched.join("; ")}.`}</p></details> : null;
  if (!rows.length) return none ?? <p className="text-sm text-muted">{say(v.m, "Add two run groups to compare their totals.")}</p>;
  const unit = metric === "cost_usd" ? "usd" : "tokens";
  // Every pair of a large board is many rows (91 at 14 run groups), so the table scrolls in place.
  return <div className="max-h-96 overflow-auto"><table className="w-full text-sm">
    <thead><tr className="border-b border-border-soft">{["Pair (first against second)", "Tasks both measured", "First", "Second", "Difference", "Ratio"].map((h) => <th key={h} className={TH}>{h}</th>)}</tr></thead>
    <tbody>{rows.map((r) => <tr key={`${r.a}|${r.b}`} className="border-b border-border-soft">
      <td className="px-2 py-1.5">{v.m.label[r.a]} vs {v.m.label[r.b]}</td><td className={TD}>{r.tasks}</td>
      <td className={TD}>{fmt(unit, r.x)}</td><td className={TD}>{fmt(unit, r.y)}</td>
      <td className={TD}>{`${r.x >= r.y ? "+" : "−"}${fmt(unit, Math.abs(r.x - r.y))}`}</td>
      <td className={TD}>{r.y ? `${(r.x / r.y).toFixed(2)}×` : "not computable"}</td>
    </tr>)}</tbody>
  </table>{none}</div>;
}

/** Judge checks this board cannot run yet, with what each needs. */
function Missing({ v }: { v: View }) {
  const r = v.m.d.stats.regrades, j = v.m.d.stats.judging;
  return <ul className="space-y-1.5 text-sm">
    {!j?.retest.length ? <li>Judge test-retest <span className="text-muted">· needs a judge to grade a run more than once; {r.regraded} of {r.graded} counted runs here have two or more grades, none twice by one judge.</span></li> : null}
    {!j?.fleiss ? <li>Fleiss&apos; κ <span className="text-muted">· needs three or more judges on one run.</span></li> : null}
    <li>Prediction-powered inference <span className="text-muted">· corrects a judge&apos;s mean with gold labels on a subset of its trials.</span></li>
    <li>Judge calibration (ECE, Brier) <span className="text-muted">· needs the judge to report a confidence per verdict; not recorded.</span></li>
    <li>Position bias and pairwise transitivity <span className="text-muted">· need a pairwise judge that compares two reviews in both orders.</span></li>
  </ul>;
}
