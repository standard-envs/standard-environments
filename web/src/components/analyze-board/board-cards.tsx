import type { ReactNode } from "react";
import type { BoardJudge } from "@/data/analyze-board";
import type { DocsTargetKey } from "@/lib/docs-targets";
import {
  frontierScatter, headToHead, isMedian, judgeCases, judgeDumbbell, metricRows, outcomes,
  pairName, rankChart, ranked, retriedTotals, roundTotals, scopeIds, stacked, taskDifficulty, taskQuality, undrawnTasks, tenthRow, thinRow, typicalLabel,
} from "./board-charts";
import { chartColor, stackFills } from "./board-theme";
import { printed, tellsApart, type Built, type Fit, type View } from "./chart-primitives";
import { CoverBars, PassBars, ReferenceJudgeBars, TaskBars } from "./board-bars";
import { bad, barUnit, coversHalf, failedBy, failSignals, fewN, fmt, INFO, isFullRounds, isMatched, meta, mixesHarnesses, pIs, say, setName, type Model } from "./board-model";
import { JudgesCompared, TaskTable, ToolTable, WeakTasks } from "./board-tables";
import { TD, TH } from "./board-ui";
import { cellCovers, storesAggregates } from "./board-sector-charts";
import { markedAxes, mixAxes, SectorBalanced, SectorGate, SectorMarks, SectorRanks, SectorMix } from "./board-sectors";

/** A card's own settings: rows shown, chosen metric, and the board's pass line. */
export interface CardState { scope: string; metric: string; tau: string }
/** One chart or table on the board, and the sector it belongs to. */
export interface Card {
  /** Card metadata and display flags; explanations live in `(i)` via `info` and `detail`, never on the card face. */
  sector: string; id: string; title: string; wide?: boolean; scope?: boolean; taus?: boolean; info?: string;
  /** Folded under the board's "Show detailed statistics" toggle when true. */
  detailed?: boolean;
  /** What it draws from a board's later parts, as its loading line names them; it draws nothing of itself before they are in. */
  later?: string;
  /** A card that draws only the lineup; its All draws every run group as the lineup. */
  widens?: boolean;
  /** The measures it offers for the rows *scope* draws; without one, for every run group. */
  list?: (v: View, judge: BoardJudge | null, scope?: string) => string[];
  /** Name the chosen metric on a chip even when only one is recorded. */
  showSingleMetric?: boolean;
  /** Measures the list leaves out because the run groups drawn do not differ on them, each with its value; the card names them. */
  flat?: (v: View, scope?: string) => [key: string, value: string][];
  /** Measures the list leaves out because no run group covers half of its scored tasks with one, each with its best count; the card names them. */
  thin?: (v: View) => [key: string, count: string][];
  /** Dynamic board-specific note appended inside the card's `(i)` tooltip, never on the card face. */
  detail?: (v: View, metric: string, tau: string) => string | undefined;
  show?: (v: View, judge: BoardJudge | null) => boolean;
  build?: (v: View, c: CardState, judge: BoardJudge | null) => Built;
  /** An upright bar chart sized to its row width through `BarsRow`. */
  upright?: (v: View, c: CardState, fit: Fit) => Built;
  /** Its upright bars narrow to a sector picked from chips, on a board with sectors (`RankedBars`). */
  sectored?: boolean;
  /** A chart of its own markup, a picker over bars, drawn where `build`'s chart would be; *draw* draws the bars. */
  chart?: (v: View, c: CardState, judge: BoardJudge | null, draw: (built: Built) => ReactNode) => ReactNode;
  /** A card of its own markup. *draw* puts a built chart in it, with the key and notes a chart card gets. */
  table?: (v: View, c: CardState, judge: BoardJudge | null, draw: (built: Built) => ReactNode) => ReactNode;
  /** A card with both: it opens on the chart, and a switch draws the table instead. */
  views?: boolean;
}

/** The set the field statistics compare, as a tooltip opens it; nothing below three run groups. */
const overSet = (v: View) => (v.m.compared.length < 3 ? "" : `Over ${v.m.compared.length} ${setName(v.m, "run groups")} on ${v.m.shared ?? "their"} shared tasks${
  isFullRounds(v.m) || v.m.d.group.kind === "model" || v.m.compared.every((id) => v.m.cfg[id].complete) ? "" : ", those covering the most tasks, as fewer than three ran every task"}; the lineup does not change it.`);
/** A ranking's note for a measure with no better direction: its order is by size alone. */
const bySize = (v: View, k: string) => (meta(v.m, k).direction === "neutral" ? "Neither direction is better, so the order is by size alone." : undefined);

/** Units that measure time or speed, which the Time sector draws instead of Cost. */
const TIMED = new Set(["seconds", "milliseconds", "tokens_per_second"]);
/** The stored registry rows of one group, in registry order; `timed` splits time and speed from cost. */
const registry = (v: View, group: string, timed?: boolean) =>
  v.m.d.metrics.filter((r) => r.group === group && (timed === undefined || TIMED.has(r.unit) === timed)).map((r) => r.key);
/** A per-task card's chart: a task picker over each run group's bar on the task. */
const taskChart = (v: View, c: CardState, _judge: BoardJudge | null, draw: (built: Built) => ReactNode) => <TaskBars v={v} metric={c.metric} draw={draw} />;
/** A per-task table uses the same scoped rows as its chart. */
const taskTable = (v: View, c: CardState) => <TaskTable v={v} metric={c.metric} ids={v.lineup} />;
/** Failure signals, as a card reads its measures. */
const FAIL = (v: View) => failSignals(v.m);
/** The native answer-quality dimensions this board actually carries, including ties and zeros. */
const agentMetrics = (v: View) => ["reward:precision", "reward:recall", "reward:f1"].filter((key) => v.m.has(key));
/** Whether a run group's invented-claim rate rests on at least half of its scored attempts. */
const claimsCovered = (r: { assessed: number; unknown: number }) => coversHalf(r.assessed, r.assessed + r.unknown);
/** Each run group's invented-claim rate from the viewer's status read, its counts in the tooltip; null rates go missing. */
const claimRows = (v: View, scope: string) => {
  const counted = new Map((v.m.d.stats.invented_claims?.configs ?? []).map((r) => [r.config, r]));
  return scopeIds(v, scope).flatMap((id) => {
    const r = counted.get(id);
    if (r && !claimsCovered(r)) return thinRow(id, r.assessed, r.assessed + r.unknown, "attempts");
    return r ? [{ config: id, value: r.rate, extra: [["Invented / assessed", `${r.invented} of ${r.assessed}`], ["Without a usable assessment", `${r.unknown}`]] as [string, string][] }] : [];
  });
};
/** Time and speed measures from the efficiency registry. */
const TIME = (v: View) => registry(v, "Efficiency and cost", true);
const FIRST_TOKEN = new Set(["ttft_p50_ms", "ttft_p90_ms"]);
/** Time and speed's ranking: every measure but the first-token ones, which have their own card. */
const PACE = (v: View) => TIME(v).filter((key) => !FIRST_TOKEN.has(key));
/** Only offer percentiles measured for at least one configuration on this board. */
const firstToken = (v: View) => TIME(v).filter((key) => FIRST_TOKEN.has(key) && v.m.ids.some((id) => !bad(v.m.stored(key, id)?.value)));
const TASK_PERCENTILE = "Each task mean averages the selected percentile across measured trials for that task and configuration.";
/** The measures built on shell reads, which no rule tells from other commands alike in every harness (STA-1232). */
const SHELL_READS = new Set(["share_read", "share_search", "share_run", "read_edit_ratio"]);
/** Behaviour measures: the registry's Behaviour rows, less those on shell reads where the board mixes harnesses. */
const BEHAV = (v: View) => registry(v, "Behaviour").filter((key) => !SHELL_READS.has(key) || !mixesHarnesses(v.m));

/** Whether a measure holds one value everywhere and is left out. */
const dropped = (v: View, k: string) => v.m.flat(k);
/** An agent-failure row with the attempt-level rate beside its task-averaged one: failed attempts over every counted attempt, retried ones included. */
function withAttemptRate(v: View, row: ReturnType<typeof metricRows>[number]): ReturnType<typeof metricRows>[number] {
  // Counted as the stored measure counts them (analyze_queries.py): void, grading and system failures are out.
  const mine = v.m.d.outcomes.filter((o) => o.config === row.config && (o.outcome_class === "scored" || failedBy(o) === "agent"));
  const all = mine.reduce((s, o) => s + o.trials, 0);
  const failed = mine.filter((o) => failedBy(o) === "agent").reduce((s, o) => s + o.trials, 0);
  return all ? { ...row, extra: [...(row.extra ?? []), ["Attempt-level rate", `${fmt("percent", failed / all)} (${failed} of ${all} attempts)`]] } : row;
}
/** The measures of a list that some run group has a stored value for, less those holding one value everywhere. */
const avail = (v: View, keys: (v: View) => string[]) => keys(v).filter((k) => v.m.has(k) && !dropped(v, k));
/** Whether some run group recorded a measure on at least half of its scored tasks, so a ranking may offer it. */
const covered = (v: View, k: string) => v.m.ids.some((id) => v.m.row(k, id));
/** The best cover any run group reached of its own scored tasks, as "10 of 166 tasks"; *count* gives the tasks a run group recorded. */
function bestCount(v: View, count: (id: string) => number | undefined): string {
  /** The share of run group *id*'s scored tasks its figure covers. */
  const share = (id: string) => (v.m.cfg[id].tasks ? (count(id) ?? 0) / v.m.cfg[id].tasks : 0);
  const best = v.m.ids.reduce((a, b) => (share(b) > share(a) ? b : a));
  return `${count(best) ?? 0} of ${v.m.cfg[best].tasks} tasks`;
}
/** The measures of a list no run group covers half of its scored tasks with, each with its best count. */
const thinOf = (v: View, keys: (v: View) => string[]) =>
  keys(v).filter((k) => v.m.has(k) && !covered(v, k)).map((k): [string, string] => [k, bestCount(v, (id) => v.m.stored(k, id)?.n)]);
/** The figures a ranking draws bars of in *scope*, one per run group that has one. */
const drawn = (v: View, k: string, scope: string) => scopeIds(v, scope).flatMap((id) => { const x = v.m.row(k, id)?.value; return bad(x) ? [] : [x]; });
/** Whether two or more bars would all print one value, as RandomBench's 16 at 1.000 to 1.039 models used print 1.0 (2026-12-22). */
const alike = (v: View, k: string, scope: string) => { const values = drawn(v, k, scope); return values.length > 1 && !tellsApart(v, barUnit(v.m, k), values); };
// Review finding (PR 4379, one run group drawn should keep a measure flat on the whole board) does not hold: STA-1302 leaves a
// measure with one value in every trial out of all these cards at any lineup, as the guide says; `alike` spares one group.
/** A ranking card's measures: those it offers, those left out because every run group has one value or every bar drawn prints one
    (`flat`) and those left out for too few tasks (`thin`); one that is both is `thin` alone. */
const ranking = (keys: (v: View) => string[]): Pick<Card, "list" | "flat" | "thin"> => ({
  list: (v, _judge, scope = "all") => avail(v, keys).filter((k) => covered(v, k) && !alike(v, k, scope)),
  flat: (v, scope = "all") => keys(v).filter((k) => v.m.has(k) && covered(v, k) && (dropped(v, k) || alike(v, k, scope)))
    .map((k): [string, string] => { const values = drawn(v, k, scope); return [k, printed(v, barUnit(v.m, k), values.length ? values : [v.m.peak(k)])[0]]; }),
  thin: (v) => thinOf(v, keys) });
/** Which average a card's bars show, for its `(i)`. */
const typical = (v: View, k: string) => (isMedian(v, k) ? "Each bar is the median of the task means." : "Each bar is the mean of the task means.");
/** A ranking card over *keys*: its measures, and their bars over the whole board or on one sector. */
const sectorRanking = (keys: (v: View) => string[]): Pick<Card, "list" | "flat" | "thin" | "scope" | "sectored" | "upright"> => ({ ...ranking(keys), scope: true, sectored: true,
  upright: (v, c, fit) => ranked(v, metricRows(v, c.metric, c.scope), c.metric, { upright: fit, label: typicalLabel(v, c.metric) }) });
/** The lineup's task means of a measure on *task*, one per run group measured there. */
const onTask = (v: View, k: string, task: string) => v.lineup.flatMap((id) => { const x = v.m.cell(k, id, task)?.mean; return bad(x) ? [] : [x]; });
/** Whether some task draws two or more bars of a measure and no task's bars print two values. */
function alikeByTask(v: View, k: string): boolean {
  const { unit } = meta(v.m, k);
  let compared = false;
  for (const task of v.m.tasks) {
    const values = onTask(v, k, task);
    if (tellsApart(v, unit, values)) return false;
    compared ||= values.length > 1;
  }
  return compared;
}
/** The one value a measure By task leaves out prints on every task, or its lowest and highest across tasks. */
function taskRange(v: View, k: string): string {
  const values = v.m.tasks.flatMap((task) => onTask(v, k, task)), first = values[0] ?? v.m.peak(k);
  const [lo, hi] = printed(v, meta(v.m, k).unit, [values.reduce((a, b) => Math.min(a, b), first), values.reduce((a, b) => Math.max(a, b), first)]);
  return lo === hi ? lo : `${lo} to ${hi} across tasks`;
}
/** A By task card's measures: those it offers, and those left out because every cell holds one value or no task tells the lineup apart. */
const byTask = (keys: (v: View) => string[]): Pick<Card, "list" | "flat"> => ({
  list: (v) => avail(v, keys).filter((k) => !alikeByTask(v, k)),
  flat: (v) => keys(v).filter((k) => v.m.has(k) && (dropped(v, k) || alikeByTask(v, k))).map((k): [string, string] => [k, taskRange(v, k)]) });
/** The usage measures the board totals per round, in reading order. */
const USAGE = ["cost_usd", "total_tokens", "input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens"];
/** The efficiency measures the Cost sector's Efficiency card ranks. */
const EFFICIENCY = () => ["cache_write_tokens", "uncached_input_tokens", "cache_hit_rate", "thinking_share"];
/** The usage measures this board has covered totals for; one stored before them lists cost alone, so its cards say it is rebuilding. */
// Review finding (PR 1371, keep the cards when no usage measure has a value) does not hold: the board
// hides every list card with no measured key (`cards` in analyze-board.tsx).
const usageKeys = (v: View) => (v.m.d.usage ? USAGE.filter((k) => v.m.ids.some((id) => v.m.round(k, id))) : ["cost_usd"]);
/** The usage measures no run group's total covers half of its scored tasks with, each with its best count. */
const thinUsage = (v: View) => {
  const rounds = v.m.d.usage?.rounds ?? [], offered = usageKeys(v);
  return USAGE.filter((k) => !offered.includes(k) && rounds.some((r) => r.key === k))
    .map((k): [string, string] => [k, bestCount(v, (id) => rounds.find((r) => r.key === k && r.config === id)?.tasks)]);
};
/** The measures the board stored sector cells for. */
const sectorKeys = (v: View) => [...new Set(v.m.d.sectors?.axes.flatMap((a) => a.cells.map((c) => c.key)) ?? [])];
/** Whether the sector card has a bar to draw for a measure: some run group's figure over the board, or on one term. */
const sectorCovered = (v: View, k: string) => covered(v, k) || mixAxes(v).some((a) => a.cells.some((c) => c.key === k && cellCovers(a, c)));
/** Whether the lineup holds a single run group. */
const one = (v: View) => v.lineup.length === 1;
/** Whether some run group on the board ran every task more than once. */
const reranEvery = (v: View) => v.m.ids.some((id) => (v.m.d.stats.config[id]?.k_min ?? 0) > 1);
/** The stored pairs of graders, each as `a vs b`. */
const pairs = (_v: View, judge: BoardJudge | null) => (judge?.pairs ?? []).map(pairName);

/** The board's sectors in reading order. Each sets `docsTarget`, the anchor the docs reader reveals for its guide section. */
export const SECTORS: { id: string; name: string; blurb: string; docsTarget: DocsTargetKey; detailed?: boolean }[] = [
  { id: "sectors", name: "Sector", docsTarget: "analyze-sectors", blurb: "What the benchmark is made of by each task's taxonomy sector, and where each run group is strong, weak or out of order." },
  { id: "cost", name: "Cost and tokens", docsTarget: "analyze-cost", blurb: "What one round costs each run group, and what each point of reward costs." },
  { id: "time", name: "Time and speed", docsTarget: "analyze-time", blurb: "How long a trial takes, which phase the time goes to, and how fast the agent writes." },
  { id: "outcome", name: "Outcome and quality", docsTarget: "analyze-outcome", blurb: "How well each run group did the work, and how sure we can be." },
  { id: "reliability", name: "Consistency and reruns", docsTarget: "analyze-reliability", blurb: "Whether a run group does the same thing twice, and how its trials end." },
  { id: "behaviour", name: "Behaviour", docsTarget: "analyze-behaviour", blurb: "How each run group works: turns, tools, and the mix of reading, editing and running." },
  { id: "significance", name: "Head to head and significance", docsTarget: "analyze-significance", detailed: true, blurb: "Which differences are real: one omnibus test, then Holm-adjusted paired comparisons, rank intervals and the smallest gap these tasks can detect." },
  { id: "judge", name: "Grader agreement", docsTarget: "analyze-judge", detailed: true, blurb: "Whether two graders of the same cases agree, paired across this benchmark's groups by each task's case." },
  { id: "tasks", name: "Tasks", docsTarget: "analyze-tasks", detailed: true, blurb: "Which tasks separate run groups, and which are saturated." },
];

/** Every card on the board. */
export const CARDS: Card[] = [
  { sector: "outcome", id: "q-pass", scope: true, taus: true, info: "pass1", title: "Pass rate at the line",
    detail: (_v, _k, tau) => `At pass line ${tau}, with an exact (Clopper-Pearson) or bootstrap 95% interval.`,
    build: (v, c) => ranked(v, scopeIds(v, c.scope).filter((id) => v.m.d.stats.config[id]).map((id) => {
      const p = v.m.d.stats.config[id].pass[c.tau];
      return { config: id, value: p?.pass1, low: p?.ci_low, high: p?.ci_high, extra: [["Interval", p?.ci_method ?? "–"]] as [string, string][] };
    }), "pass1", { ci: true, unit: "fraction" }) },
  { sector: "outcome", id: "q-cover", scope: true, widens: true, info: "cover", title: "Share of tasks at or above τ",
    chart: (v, _c, _j, draw) => <CoverBars v={v} draw={draw} /> },
  { sector: "outcome", id: "q-irt", scope: true, info: "ability", title: "Rasch ability",
    build: (v, c) => ranked(v, scopeIds(v, c.scope).flatMap((id) => {
      const a = v.m.d.stats.irt_ability[id];
      return a && a.ability !== null ? [{ config: id, value: a.ability, low: a.se === null ? null : a.ability - 1.96 * a.se, high: a.se === null ? null : a.ability + 1.96 * a.se, note: fewN(a.tasks).trim() || undefined }] : [];
    }), "ability", { ci: true, unit: "plain", dir: "higher", label: "Ability θ" }) },

  { sector: "outcome", id: "q-agent-metrics", scope: true, showSingleMetric: true, info: "agent_quality_metrics", title: "Agent precision, recall and F1",
    list: (v) => agentMetrics(v).filter((k) => covered(v, k)), thin: (v) => thinOf(v, agentMetrics),
    detail: (v, k) => `Recorded for ${v.m.ids.filter((id) => v.m.stored(k, id)).length} of ${v.m.ids.length} run groups.`,
    upright: (v, c, fit) => ranked(v, metricRows(v, c.metric, c.scope), c.metric, { upright: fit }) },
  { sector: "outcome", id: "q-invented-claims", scope: true, info: "invented_claims", title: "Model-judged hallucination (invented-claim) rate",
    show: (v) => !!v.m.d.stats.invented_claims?.configs.some(claimsCovered),
    detail: (v) => {
      const t = v.m.d.stats.invented_claims?.total;
      return t ? `${t.invented} of ${t.assessed} assessed attempts on this board; ${t.unknown} scored attempts without a usable assessment.` : undefined;
    },
    upright: (v, c, fit) => ranked(v, claimRows(v, c.scope), "invented_claims", { upright: fit, unit: "percent", label: "Invented-claim rate" }) },

  { sector: "reliability", id: "r-passk", scope: true, widens: true, taus: true, info: "pass_at_k", title: "pass@k and pass^k", show: reranEvery,
    chart: (v, c, _j, draw) => <PassBars v={v} tau={c.tau} draw={draw} /> },
  { sector: "reliability", id: "r-outcomes", scope: true, info: "trial_outcomes", title: "Trial outcomes",
    detail: (v) => (v.m.d.outcomes.every((o) => o.outcome_class === "scored" && !o.no_answer) ? "Every counted attempt in this group scored." : undefined),
    build: (v, c) => outcomes(v, c.scope) },
  { sector: "reliability", id: "r-fail", scope: true, ...ranking(FAIL), title: "Failure signals",
    detail: (v, k) => `Recorded for ${v.m.ids.filter((id) => v.m.stored(k, id)).length} of ${v.m.ids.length} run groups.`,
    upright: (v, c, fit) => {
      const rows = metricRows(v, c.metric, c.scope).map((r) => (c.metric === "agent_failure" ? withAttemptRate(v, r) : r));
      return ranked(v, rows, c.metric, { upright: fit, unit: barUnit(v.m, c.metric) });
    } },

  { sector: "significance", id: "s-omnibus", wide: true, info: "omnibus", title: "Is any run group different?",
    detail: (v) => overSet(v) || undefined, table: (v) => <Omnibus v={v} /> },
  { sector: "significance", id: "s-gap", wide: true, scope: true, widens: true, info: "gap", title: "Gap on shared tasks",
    detail: (v) => (one(v) ? `${v.m.label[v.lineup[0]]} minus each run group. ${isMatched(v.m) ? "Whisker: paired t interval. Grey band: smallest detectable gap at 80% power." : "Whisker: 95% paired t interval. Grey band: smallest detectable gap at 80% power."} Filled dot: Holm p < 0.05.`
      : "Row minus column on shared tasks, with Holm-adjusted p (* marks a raw p for a pair outside the compared set)."),
    build: (v) => headToHead(v) },
  { sector: "significance", id: "s-ranks", wide: true, info: "ranks", title: "Rank intervals and tiers",
    detail: (v) => overSet(v) || undefined, build: (v) => rankChart(v) },

  { sector: "cost", id: "c-round", scope: true, list: usageKeys, thin: thinUsage, info: "round_total", title: "Per round",
    upright: (v, c, fit) => roundTotals(v, c.metric, c.scope, fit) },
  { sector: "cost", id: "c-retried", scope: true, list: usageKeys, thin: thinUsage, info: "retried_total", title: "Retries and relaunches per round",
    // Shown where any task had a retry or relaunch, one that recorded no usage too: its bar is $0 and its tooltip
    // names the task (16 of 84 earlier attempts on production, 2026-11-02).
    show: (v) => usageKeys(v).some((k) => v.m.ids.some((id) => (v.m.round(k, id)?.retried_tasks ?? 0) > 0)),
    upright: (v, c, fit) => retriedTotals(v, c.metric, c.scope, fit) },
  { sector: "cost", id: "c-frontier", scope: true, info: "cost_frontier", title: "Reward against cost",
    build: (v, c) => frontierScatter(v, "cost", "cost_frontier", { scope: c.scope, unit: "usd", xName: "Mean cost per trial (log)" }) },
  { sector: "cost", id: "c-tenth", scope: true, info: "cost_per_tenth", title: "Cost per 0.1 reward",
    // Review finding (PR 1175, a zero-reward run group drops out here) does not apply: no stored
    // frontier row has a cost and a reward of exactly 0 (2026-10-26).
    upright: (v, c, fit) => ranked(v, scopeIds(v, c.scope).flatMap((id) => tenthRow(v, id)), "cost_per_tenth", { upright: fit, unit: "usd", dir: "lower", label: "Cost per 0.1 reward" }) },
  { sector: "cost", id: "c-efficiency", wide: true, ...sectorRanking(EFFICIENCY), title: "Efficiency",
    detail: (v, k) => [typical(v, k), isMedian(v, k) ? "Hover a bar for the quartiles and the highest and lowest tasks, unless a sector is picked." : "", bySize(v, k)].filter(Boolean).join(" ") },

  { sector: "time", id: "t-rank", wide: true, ...sectorRanking(PACE), title: "Ranked",
    detail: (v, k) => `${typical(v, k)}${isMedian(v, k) ? " Hover a bar for the quartiles and the highest and lowest tasks, unless a sector is picked." : ""}` },
  { sector: "time", id: "t-frontier", scope: true, info: "time_frontier", title: "Reward against waiting time",
    build: (v, c) => frontierScatter(v, "wall", "time_frontier", { scope: c.scope, unit: "seconds", xName: "Median task wall time (log)" }) },
  { sector: "time", id: "t-split", scope: true, info: "time_split", title: "Where the time goes, mean per trial",
    build: (v, c) => stacked(v, [{ key: "setup_seconds", label: "Environment setup", color: stackFills(v.T).setup }, { key: "agent_setup_seconds", label: "Agent setup", color: stackFills(v.T).agentSetup },
      { key: "agent_execution_seconds", label: "Agent working", color: chartColor(v.T, 1) }], { scope: c.scope, sortKey: "wall_seconds", unit: "seconds", infoKey: "time_split", share: true,
      after: { key: "verifier_seconds", label: "Grading", color: chartColor(v.T, 6) } }) },
  { sector: "time", id: "t-first-token", wide: true, showSingleMetric: true, title: "Time to first token by configuration", ...sectorRanking(firstToken),
    detail: () => `Each bar shows the median of the task means for that configuration. ${TASK_PERCENTILE}` },
  { sector: "time", id: "t-task", wide: true, detailed: true, scope: true, widens: true, views: true, later: "task values", table: taskTable, ...byTask(TIME), title: "Time and speed by task",
    detail: (_v, k) => FIRST_TOKEN.has(k) ? TASK_PERCENTILE : undefined, chart: taskChart },

  { sector: "behaviour", id: "b-rank", wide: true, ...sectorRanking(BEHAV), title: "Ranked",
    detail: (v, k) => [typical(v, k), bySize(v, k)].filter(Boolean).join(" ") },
  { sector: "behaviour", id: "b-mix", scope: true, info: "tool_mix", title: "Tool mix",
    build: (v, c) => stacked(v, [{ key: "share_read", label: "Read", color: chartColor(v.T, 1) }, { key: "share_search", label: "Search", color: stackFills(v.T).search }, { key: "share_edit", label: "Edit", color: chartColor(v.T, 5) },
      { key: "share_run", label: "Run", color: chartColor(v.T, 6) }, { key: "share_other", label: "Other", color: stackFills(v.T).other }], { scope: c.scope, sortKey: mixesHarnesses(v.m) ? undefined : "share_read", unit: "fraction", infoKey: "tool_mix" }) },
  { sector: "behaviour", id: "b-tools", wide: true, detailed: true, scope: true, widens: true, later: "tool calls", info: "tools_called", title: "Tools called",
    table: (v) => <ToolTable v={v} ids={v.lineup} /> },
  { sector: "behaviour", id: "b-task", wide: true, detailed: true, scope: true, widens: true, views: true, later: "task values", table: taskTable, ...byTask(BEHAV), title: "Behaviour by task",
    chart: taskChart },

  { sector: "sectors", id: "sec-gate", wide: true, title: "Sectors", show: (v) => !v.m.d.sectors?.gate.ok, table: (v) => <SectorGate v={v} /> },
  { sector: "sectors", id: "sec-mix", wide: true, title: "What the benchmark is made of", scope: true, show: (v) => !!v.m.d.sectors?.gate.ok && mixAxes(v).length > 0,
    // The measures the build stored sector cells for, in the board's measure order (`INFO`), reward first: cells skip
    // a measure a run group lacks on a term, so their own order could open the switch on cost.
    list: (v) => {
      const order = Object.keys(INFO);
      /** A key's index in `INFO`; a key only the registry names sorts after every `INFO` key. */
      const at = (key: string) => (order.includes(key) ? order.indexOf(key) : order.length);
      const keys = sectorKeys(v).filter((k) => sectorCovered(v, k));
      // With no cell stored the card still opens on reward, so its ring stands alone instead of the card being dropped.
      return keys.length ? keys.sort((a, b) => at(a) - at(b)) : ["reward"];
    },
    thin: (v) => thinOf(v, (w) => sectorKeys(w).filter((k) => !sectorCovered(w, k))),
    detail: (v, k) => (isMedian(v, k) && storesAggregates(v) ? typical(v, k) : undefined),
    table: (v, c, _judge, draw) => <SectorMix v={v} scope={c.scope} metric={c.metric} draw={draw} /> },
  { sector: "sectors", id: "sec-marks", wide: true, detailed: true, info: "sector_marks", title: "Strong and weak sectors", show: (v) => !!v.m.d.sectors?.gate.ok && markedAxes(v).length > 0,
    table: (v) => <SectorMarks v={v} /> },
  { sector: "sectors", id: "sec-ranks", wide: true, detailed: true, info: "sector_ranks", title: "Where the order changes", show: (v) => !!v.m.d.sectors?.gate.ok,
    table: (v) => <SectorRanks v={v} /> },
  { sector: "sectors", id: "sec-balanced", wide: true, detailed: true, info: "sector_balanced", title: "Balanced across sectors", show: (v) => !!v.m.d.sectors?.gate.ok,
    table: (v) => <SectorBalanced v={v} /> },
  { sector: "judge", id: "j-dumbbell", wide: true, info: "judge_dumbbell", title: "Two graders, side by side", list: pairs, show: (_v, j) => !!j?.pairs.length,
    build: (v, c, j) => judgeDumbbell(v, j!, c.metric) },
  { sector: "judge", id: "j-stats", wide: true, info: "judge_stats", title: "Agreement", show: (_v, j) => !!j?.pairs.length,
    table: (v, _c, j) => <JudgeStats m={v.m} judge={j!} /> },
  { sector: "judge", id: "j-cases", info: "judge_cases", title: "Case by case", list: pairs, show: (_v, j) => !!j?.pairs.length,
    build: (v, c, j) => judgeCases(v, j!, c.metric) },
  { sector: "judge", id: "j-reference-agreement", wide: true, info: "judge_reference_agreement", title: "Agreement with a reference judge",
    show: (v) => !!v.m.d.stats.judging?.reference_agreement?.length,
    chart: (v, _c, _j, draw) => <ReferenceJudgeBars v={v} draw={draw} /> },
  { sector: "judge", id: "j-judges", wide: true, info: "judges_compared", title: "Judges compared", show: (v) => !!v.m.d.stats.judging?.judges.length,
    table: (v) => <JudgesCompared v={v} /> },
  { sector: "judge", id: "j-missing", wide: true, info: "judge_missing", title: "Not measurable yet",
    table: (v) => <Missing v={v} /> },

  { sector: "tasks", id: "k-disc", wide: true, info: "discrimination", title: "Task discrimination", views: true, table: (v) => <WeakTasks v={v} />,
    detail: (v) => overSet(v) || undefined, build: (v) => taskQuality(v) },
  { sector: "tasks", id: "k-diff", info: "difficulty", title: "Difficulty against discrimination",
    detail: (v) => [overSet(v), v.m.d.stats.tasks.some((t) => !bad(t.discrimination)) && v.m.d.stats.tasks.every((t) => bad(t.discrimination) || t.discrimination_significant === false)
      ? `With ${v.m.d.stats.omnibus?.configs ?? v.m.compared.length} ${setName(v.m, "run groups")} no task is significant, so every dot is grey; hover one for its name.` : "", undrawnTasks(v)].filter(Boolean).join(" ") || undefined,
    build: (v) => taskDifficulty(v) },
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

/** How every two graders of a case agree, across run groups and across single cases. */
function JudgeStats({ m, judge }: { m: Model; judge: BoardJudge }) {
  /** One level's row of a pair's agreement statistics. */
  const level = (name: string, label: string, a: NonNullable<BoardJudge["pairs"][number]["config_level"]>) =>
    <tr key={`${name}-${label}`} className="border-b border-border-soft"><td className="px-2 py-1.5">{name}</td><td className="px-2 py-1.5">{say(m, label)}</td>
      <td className={TD}>{a.n}</td><td className={TD}>{fmt("fraction", a.pearson)}</td><td className={TD}>{fmt("fraction", a.spearman)}</td>
      <td className={TD}>{fmt("fraction", a.kendall)} ({pIs(a.kendall_p)})</td><td className={TD}>{fmt("p", a.mean_abs_gap)}</td></tr>;
  return <div className="table-scroll overflow-x-auto"><table className="w-full text-sm">
    <thead><tr className="border-b border-border-soft">{["Graders", "Level", "n", "Pearson", "Spearman", "Kendall τ", "Mean |gap|"].map((h) => <th key={h} className={TH}>{h}</th>)}</tr></thead>
    <tbody>{judge.pairs.flatMap((p) => {
      const name = pairName(p);
      if (!p.config_level && !p.case_level) return [<tr key={`${name}-few`} className="border-b border-border-soft"><td className="px-2 py-1.5">{name}</td>
        <td colSpan={6} className="px-2 py-1.5 text-muted">{say(m, `Too few pairs to estimate: ${p.configs.length} run group${p.configs.length === 1 ? "" : "s"} and ${p.cases.length} case${p.cases.length === 1 ? "" : "s"}; needs 3 run groups or 5 cases.`)}</td></tr>];
      /** A level too small to estimate, with its count and what it needs. */
      const few = (label: string, have: number, need: number) => <tr key={`${name}-${label}`} className="border-b border-border-soft"><td className="px-2 py-1.5">{name}</td>
        <td className="px-2 py-1.5">{say(m, label)}</td><td colSpan={5} className="px-2 py-1.5 text-muted">{say(m, `Too few to estimate: ${have} ${label}; needs ${need}.`)}</td></tr>;
      return [p.config_level ? level(name, "run groups", p.config_level) : few("run groups", p.configs.length, 3),
        p.case_level ? level(name, "cases", p.case_level) : few("cases", p.cases.length, 5)];
    })}</tbody>
  </table></div>;
}

/** Judge checks this board cannot run yet, with what each needs. */
function Missing({ v }: { v: View }) {
  const r = v.m.d.stats.regrades, j = v.m.d.stats.judging;
  return <ul className="space-y-1.5 text-sm">
    {!j?.reference_agreement?.length ? <li>Agreement with a reference judge <span className="text-muted">· needs two named judges with comparable scored grades on the same run.</span></li> : null}
    {!j?.retest.length ? <li>Judge test-retest <span className="text-muted">· needs a judge to grade a run more than once; {r.regraded} of {r.graded} counted runs here have two or more grades, none twice by one judge.</span></li> : null}
    {!j?.fleiss ? <li>Fleiss&apos; κ <span className="text-muted">· needs three or more judges on one run.</span></li> : null}
    <li>Prediction-powered inference <span className="text-muted">· corrects a judge&apos;s mean with gold labels on a subset of its trials.</span></li>
    <li>Judge calibration (ECE, Brier) <span className="text-muted">· needs the judge to report a confidence per verdict; not recorded.</span></li>
    <li>Position bias and pairwise transitivity <span className="text-muted">· need a pairwise judge that compares two reviews in both orders.</span></li>
  </ul>;
}
