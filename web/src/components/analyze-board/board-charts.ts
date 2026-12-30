import type { CustomSeriesRenderItemAPI, CustomSeriesRenderItemParams } from "echarts";
import type { BoardJudge, ReferenceAgreement } from "@/data/analyze-board";
import { displayModelName } from "@/lib/self-hosted";
import { allEqual, bad, failedBy, fmt, fp, gapN, isMatched, meta, pIs, rawP, say, setName, signed, whatWhy } from "./board-model";
import { alpha, PALETTE, stackFills } from "./board-theme";
import { changedSeats, rosterLines } from "./team-comparison-chrome";
import {
  base, chartFmt, drawnText, empty, esc, hot, measurePen, richSpan, tellsApart, tooltip, uprightBarOption, uprightFormat,
  type Built, type Fit, type KeyItem, type Option, type Params, type View,
} from "./chart-primitives";

type Item = { value: number[]; cfg?: string; task?: string; n?: number; name?: string };
type Row = { config: string; value: number | null | undefined; low?: number | null; high?: number | null; extra?: [string, string][]; note?: string; thin?: string };

const DARK_LABEL = "#10202c";
/** The data item ECharts hands a formatter, as the chart built it. */
const item = (p: Params) => p.data as Item;
/** A chart's height for *n* run group rows, never under 160 px. */
const rowsHeight = (n: number) => Math.max(160, n * 26 + 70);
/** A vertical whisker cap of half-height *h* at (x, y). */
const cap = (x: number, y: number, h: number) => ({ type: "line", shape: { x1: x, y1: y - h, x2: x, y2: y + h } });
/** A horizontal whisker cap of half-width *w* at (x, y). */
const capH = (x: number, y: number, w: number) => ({ type: "line", shape: { x1: x - w, y1: y, x2: x + w, y2: y } });
/** The unit a measure is shown in. */
const unitOf = (v: View, key: string) => meta(v.m, key).unit;
/** Whether the lineup holds a single run group. */
const one = (v: View) => v.lineup.length === 1;
/** The lineup or every run group, as a card's All / Lineup switch says. */
export const scopeIds = (v: View, scope: string) => (scope === "lineup" ? [...v.lineup] : [...v.m.ids]);

/** How many task rows a task chart shows at once; RandomBench's 254 tasks drew a 7,780 px heatmap (2026-11-02). */
const TASK_WINDOW = 30;
/** A slider that pages a long category axis *TASK_WINDOW* rows at a time, or none when it fits. */
const taskSlider = (v: View, rows: number, axis: "x" | "y"): Option[] | undefined => (rows > TASK_WINDOW ? [{
  type: "slider", [`${axis}AxisIndex`]: 0, orient: axis === "y" ? "vertical" : "horizontal", [axis === "y" ? "right" : "bottom"]: 0, [axis === "y" ? "width" : "height"]: 14,
  startValue: 0, endValue: TASK_WINDOW - 1, showDetail: false, borderColor: v.T.rule, fillerColor: alpha(PALETTE[0], 0.12),
  handleStyle: { color: v.T.panel, borderColor: v.T.muted }, textStyle: { color: v.T.muted, fontSize: 10 },
}] : undefined);

/** Rich-text styles for horizontal run group names: each group's colour swatch, bold in the lineup. */
function richNames(v: View): Option {
  const rich: Option = {
    g: { width: 9, height: 9, borderRadius: 2, backgroundColor: v.T.grey }, n: { color: v.T.muted, padding: [0, 0, 0, 6], fontSize: 12 },
    b: { color: v.T.ink, fontWeight: 600, padding: [0, 0, 0, 6], fontSize: 12 },
  };
  PALETTE.forEach((c, i) => { rich[`s${i}`] = { width: 9, height: 9, borderRadius: 2, backgroundColor: c }; });
  return rich;
}
/** " (n/N tasks)" for a run group that ran only some of the tasks. */
const coverage = (v: View, id: string) => (v.m.cfg[id].complete ? "" : ` (${v.m.cfg[id].tasks}/${v.m.cfg[id].task_count} tasks)`);
/** The widest a run group's name prints beside a plot, in pixels; a longer one is cut and shown whole on hover. */
const NAME_WIDTH = 180;
/** About how wide one character of a 10.5 to 11.5 px chart label prints, in pixels. */
const CHAR_PX = 6.5;
/** A run group's horizontal axis label in `richNames` markup: its own colour swatch, bold in the lineup. */
function nameMarkup(v: View, id: string | undefined): string {
  if (!id) return "";
  const k = PALETTE.indexOf(v.colorOf(id) ?? ""), swatch = k < 0 ? "{g|}" : `{s${k}|}`, style = hot(v, id) ? "b" : "n";
  return `${swatch}${richSpan(style, v.m.label[id])}`;
}

/** The what/why note under a tooltip. */
export function tipNote(v: View, key: string | undefined): string {
  if (!key) return "";
  const w = whatWhy(v.m, key);
  return `<div style="margin-top:8px;padding-top:6px;border-top:1px solid ${v.T.rule};color:${v.T.muted};font-size:11.5px;line-height:1.45;white-space:normal">${w.what ? `<b style="color:${v.T.ink}">What:</b> ${esc(w.what)}<br>` : ""}${w.why ? `<b style="color:${v.T.ink}">Why:</b> ${esc(w.why)}` : ""}</div>`;
}
/** Run group *id*'s harness and version, with its tasks when it ran only some. */
const harnessOf = (v: View, id: string) => `${v.m.cfg[id].harness} ${v.m.cfg[id].harness_version ?? ""}${coverage(v, id)}`;
/** Escape each named tooltip value before including it in the HTML. */
const tipRows = (v: View, rows: [string, string][]) => rows.map(([label, value]) =>
  `<div style="display:flex;justify-content:space-between;gap:18px"><span style="color:${v.T.muted}">${esc(label)}</span><span style="font-family:${v.T.mono}">${esc(value)}</span></div>`).join("");

/** Tooltip HTML for one run group: name, harness, the given lines, and the measure's note. */
function tip(v: View, id: string, lines: [string, string][], key?: string): string {
  return `<div style="font-weight:600;margin-bottom:2px">${esc(v.m.label[id])}</div><div style="color:${v.T.muted};font-size:11.5px;margin-bottom:6px">${esc(harnessOf(v, id))}</div>`
    + tipRows(v, [...lines, ...rosterLines(v.m.cfg[id].team)]) + tipNote(v, key);
}
// Review finding (PR 4345, a figure drops the measure's What/Why) does not hold: the same card's heading (i) shows both
// for `card.info ?? metric`, and the figure would print that text a second time, always visible.
/** Run group *id*'s figure, which stands in for a chart of one bar or dot: the first *large* of its hover *lines* in large type. */
const figure = (v: View, id: string, lines: [string, string][], large = 1): Built => ({ h: 0, opt: {},
  figure: { config: id, name: v.m.label[id], under: harnessOf(v, id).trim(), color: v.colorOf(id), values: lines.slice(0, large), lines: lines.slice(large) } });
/** An axis of run group names: each cut at `NAME_WIDTH`, and named in full with its agent and coverage on hover. */
const groupNames = (v: View) => ({
  axisLabel: { width: NAME_WIDTH, overflow: "truncate" },
  tooltip: { show: true, formatter: (p: { value: string }) => tip(v, v.m.byLabel[p.value], []) },
});

interface AxisOpts { log?: boolean; min?: number | ((e: { min: number; max: number }) => number); max?: number | ((e: { min: number; max: number }) => number); scale?: boolean; unit?: string; fmt?: (x: number) => string; name?: string; nameEnd?: boolean; nameGap?: number; splitNumber?: number }
/** Units whose ticks print as plain numbers; the rest carry a sign or suffix (`$`, `s`, `k`, `×`). */
const PLAIN_TICKS = new Set(["fraction", "count", "plain", "reward"]);
/** An axis tick to three significant digits, so ticks at 0.010 and 0.015 no longer both print "0.01". */
export const tick = (n: number) => String(Number(n.toPrecision(3)));
/** A time tick in the unit a reader counts in: 1 min and 1 h, not 100 s printed as 1.7 min. */
export const timeTick = (n: number) => (n >= 3600 ? `${Number((n / 3600).toPrecision(2))} h` : n >= 60 ? `${Number((n / 60).toPrecision(2))} min` : `${Number(n.toPrecision(2))} s`);
/** A task axis's names cut at `NAME_WIDTH` as run group names are, each uncut on hover; RandomBench's
    longest task name left Task discrimination an 85 px plot (2026-11-02). */
const taskNames = { triggerEvent: true, tooltip: { show: true }, axisLabel: { width: NAME_WIDTH, overflow: "truncate" } };
/** A value axis labelled in *unit*, linear or log. */
function valueAxis(v: View, unit: string, x: AxisOpts = {}): Option {
  const u = x.unit ?? unit;
  return {
    // A log time axis steps by 60, so its ticks land on 1 s, 1 min and 1 h.
    type: x.log ? "log" : "value", logBase: x.log && u === "seconds" ? 60 : undefined, min: x.min, max: x.max, scale: x.scale,
    axisLabel: { color: v.T.muted, fontFamily: v.T.mono, fontSize: 11, hideOverlap: true,
      formatter: (n: number) => (x.fmt ? x.fmt(n) : PLAIN_TICKS.has(u) ? tick(n) : u === "percent" ? `${tick(n * 100)}%`
        : u === "usd" && !x.log ? `$${tick(n)}` : u === "seconds" ? timeTick(n) : fmt(u, n)) },
    splitLine: { lineStyle: { color: v.T.rule } }, axisLine: { show: false }, axisTick: { show: false }, splitNumber: x.splitNumber,
    name: x.name, nameLocation: x.nameEnd ? "end" : "middle", nameGap: x.nameEnd ? 10 : (x.nameGap ?? 28),
    nameTextStyle: { color: v.T.muted, fontSize: 11.5, align: x.nameEnd ? "left" : "center" },
  };
}
/** 1, 2 and 5 of each power of ten from the one at or under *lo* to the one at or over *hi*. */
function decades(lo: number, hi: number): number[] {
  const from = Math.floor(Math.log10(lo)), to = Math.ceil(Math.log10(hi));
  return Array.from({ length: to - from + 1 }, (_, i) => [1, 2, 5].map((n) => n * 10 ** (from + i))).flat();
}
/** The ticks a log axis in *unit* may print from *lo* to *hi*: `decades`, but in time 1, 2, 5, 10 and 30 of each second and
    minute between `decades` of a second below 1 s and of an hour from 1 h. */
function logTicks(unit: string, lo: number, hi: number): number[] {
  if (unit !== "seconds") return decades(lo, hi);
  return [...decades(Math.min(lo, 1), 1).filter((t) => t < 1), ...[1, 60].flatMap((u) => [1, 2, 5, 10, 30].map((n) => n * u)),
    ...decades(1, Math.max(hi / 3600, 1)).map((h) => h * 3600)];
}
/** A log axis over *values* with 15% to spare at each end, or out to the nearest ticks when fewer than two fall inside. */
function fittedLogAxis(v: View, unit: string, name: string, values: number[]): Option {
  const lo = Math.min(...values) / 1.15, hi = Math.max(...values) * 1.15, ticks = logTicks(unit, lo, hi);
  const holds = ticks.filter((t) => t >= lo && t <= hi).length > 1;
  const axis = valueAxis(v, unit, { log: true, name, nameGap: 30, min: holds ? lo : ticks.findLast((t) => t <= lo) ?? lo, max: holds ? hi : ticks.find((t) => t >= hi) ?? hi });
  // The grid lines follow the axis ticks, so the ticks take the same values though none is drawn.
  // Review finding (PR 4290, ECharts 6 ignores `customValues` here) does not hold: 6.1.0 reads it for labels and ticks
  // (`axisTickLabelBuilder.js`), and the tick tests in `scatter-names.test.ts` fail without it.
  return { ...axis, axisLabel: { ...(axis.axisLabel as Option), customValues: ticks }, axisTick: { show: false, customValues: ticks } };
}
/** A category axis of run groups, top to bottom, with coloured names. */
const configAxis = (v: View, ids: string[]): Option => ({
  type: "category", inverse: true, data: ids.map((id) => v.m.label[id]), triggerEvent: true, ...groupNames(v),
  axisLabel: { ...groupNames(v).axisLabel, formatter: (name: string) => nameMarkup(v, v.m.byLabel[name]), rich: richNames(v), margin: 10 },
  axisLine: { lineStyle: { color: v.T.rule } }, axisTick: { show: false },
});
/** A right-hand category axis that prints each row's value. */
const rightValues = (v: View, texts: string[]): Option => ({
  type: "category", inverse: true, position: "right", data: texts, axisLabel: { color: v.T.ink, fontFamily: v.T.mono, fontSize: 11 }, axisLine: { show: false }, axisTick: { show: false },
});
/** *rows* best first for the measure's direction. */
const sortBest = <T,>(rows: T[], dir: string, val: (r: T) => number) => [...rows].sort((a, b) => (dir === "lower" ? val(a) - val(b) : val(b) - val(a)));
/** Money, tokens and time span orders of magnitude, so they draw on a log axis; a count does when every
    drawn value is above 0 and the largest is ten or more times the smallest. */
// The 10x line's measured reason, kept beside it as repo rules ask of every threshold: RandomBench's
// all-runs board (2026-11-01) runs turns 11 to 1,411 per trial, while skills used, 0 to 3, stays linear.
export function logScale(v: View, key: string, values: (number | null | undefined)[]): boolean {
  const unit = unitOf(v, key);
  if (["usd", "tokens", "seconds"].includes(unit)) return true;
  const xs = values.filter((x): x is number => !bad(x));
  return unit === "count" && xs.length > 1 && xs.every((x) => x > 0) && Math.max(...xs) >= 10 * Math.min(...xs);
}

/** What a chart says when no run group in scope has a figure to draw, *thin* naming those recorded on too little to draw. */
const nothing = (thin: Record<string, string>) => (Object.keys(thin).length ? "Recorded on under half of what these run groups were scored on" : "No values recorded for these run groups");
/** The row of a run group recorded on too little for a bar, holding its count: *n* of the *of* tasks (or *what*) it was scored on.
    There is no row when nothing was recorded or scored. */
export const thinRow = (id: string, n: number | undefined, of: number, what = "tasks"): Row[] => (n && of ? [{ config: id, value: null, thin: `${n} of ${of} ${what}` }] : []);

/** A fraction's interval end held to 0 to 1, as the board shows it; a missing end stays missing. */
export const held = (n: number | null | undefined) => (bad(n) ? n : Math.min(1, Math.max(0, n)));

/** One value per run group: linear bars (upright when *upright* is given) or dots with intervals. *upright* stands the
    bars up at the fit it gives for their count, best first, each whole name hanging under its bar; dots stay as they are. */
export function ranked(v: View, input: Row[], key: string, o: { unit?: string; dir?: string; ci?: boolean; label?: string; max?: number; upright?: Fit } = {}): Built {
  const unit = o.unit ?? unitOf(v, key);
  const rows = sortBest(input.filter((r) => !bad(r.value)), o.dir ?? meta(v.m, key).direction, (r) => r.value!);
  const ids = rows.map((r) => r.config);
  const missing = v.lineup.filter((id) => !ids.includes(id));
  const thin = Object.fromEntries(input.flatMap((r) => (r.thin ? [[r.config, r.thin]] : [])));
  if (!rows.length) return { ...empty(v, nothing(thin)), missing, thin };
  // A mean of 0-1 values stays in 0-1: a fraction or reward measure (unit "reward" covers counts)
  // whose stored and drawn values all lie there. The registry carries no range for a grader's
  // dimension, so the values decide; on 2026-10-27 no count on any of production's 8 boards held
  // only 0-1 values, and every score did.
  const bounded = ["fraction", "reward"].includes(unit) && v.m.floor(key) >= 0 && v.m.peak(key) <= 1
    && rows.every((r) => r.value! >= 0 && r.value! <= 1);
  /** An interval end as shown: a bounded measure's whisker, printed interval and tooltip stop at 0 and 1. */
  const end = (n: number | null | undefined) => (bounded ? held(n) : n);
  /** A value in the ranking's unit, in one form across the chart's values and interval ends. */
  const fv = chartFmt(unit, rows.flatMap((r) => [r.value, ...(o.ci ? [end(r.low), end(r.high)] : [])]));
  /** A row's hover lines: its value, its interval when drawn, its note where none is printed beside it, and extra lines. */
  const linesOf = (r: Row): [string, string][] => [[o.label ?? whatWhy(v.m, key).label, fv(r.value)],
    ...(o.ci && !bad(r.low) ? [["95% interval", `${fv(end(r.low))} to ${fv(end(r.high))}`] as [string, string]] : []),
    ...((o.upright || rows.length === 1) && r.note ? [["Coverage", r.note] as [string, string]] : []),
    ...(r.extra ?? [])];
  if (rows.length === 1) return { ...figure(v, ids[0], linesOf(rows[0])), missing, thin };
  /** A row's tooltip. */
  const tipFor = (r: Row) => tip(v, r.config, linesOf(r), key);
  if (o.upright && !o.ci) {
    // Bars of a lower-is-better rate fit their values: at 0 to 1, failure rates of 0.004 to 0.073 read as nothing.
    const whole = bounded && (o.dir ?? meta(v.m, key).direction) !== "lower";
    return { ...uprightBarOption(v, rows.map((r) => ({ config: r.config, value: r.value! })), {
      unit, bounded: whole, fit: o.upright, missing, xAxisTooltip: groupNames(v).tooltip, tip: (i) => tipFor(rows[i]),
    }), thin };
  }
  const series: Option[] = [];
  if (o.ci) series.push({
    type: "custom", silent: true, z: 1, encode: { x: [0, 1], y: 2 }, data: rows.map((r, i) => [end(r.low) ?? null, end(r.high) ?? null, i]),
    renderItem: (p: CustomSeriesRenderItemParams, api: CustomSeriesRenderItemAPI) => {
      if (bad(api.value(0) as number)) return null;
      const a = api.coord([api.value(0), api.value(2)]), b = api.coord([api.value(1), api.value(2)]);
      const id = rows[p.dataIndex].config, st = { stroke: v.colorOf(id) ?? v.T.grey, lineWidth: hot(v, id) ? 2.4 : 1.6 };
      return { type: "group", children: [{ type: "line", shape: { x1: a[0], y1: a[1], x2: b[0], y2: b[1] }, style: st }, { ...cap(a[0], a[1], 4), style: st }, { ...cap(b[0], b[1], 4), style: st }] };
    },
  });
  if (o.ci) series.push({
    type: "scatter", z: 3, symbolSize: 11, emphasis: { scale: 1.4, itemStyle: { borderColor: v.T.ink } },
    data: rows.map((r, i) => ({
      value: [r.value, i], name: v.m.label[r.config], cfg: r.config, symbol: v.m.cfg[r.config].complete ? "circle" : "emptyCircle",
      itemStyle: { color: v.colorOf(r.config) ?? v.T.dot, borderColor: v.m.cfg[r.config].complete ? v.T.panel : (v.colorOf(r.config) ?? v.T.dot), borderWidth: 1.4 },
    })),
  });
  else series.push({
    type: "bar", barWidth: "62%", emphasis: { itemStyle: { borderColor: v.T.ink, borderWidth: 1.5 } },
    data: rows.map((r) => ({ value: r.value, name: v.m.label[r.config], cfg: r.config, itemStyle: { color: v.colorOf(r.config) ?? v.T.grey, borderRadius: [0, 3, 3, 0], opacity: v.m.cfg[r.config].complete ? 1 : 0.55 } })),
    label: { show: true, position: "right", color: v.T.ink, fontFamily: v.T.mono, fontSize: 11,
      formatter: (p: Params) => fv(p.value as number) + (rows[p.dataIndex].note ? ` · ${rows[p.dataIndex].note}` : "") },
  });
  const right = o.ci ? rightValues(v, rows.map((r) => fv(r.value) + (!bad(r.low) ? `   ${fv(end(r.low))}–${fv(end(r.high))}` : "") + (r.note ? ` · ${r.note}` : ""))) : null;
  // A fraction starts at zero unless a value or interval drawn falls below it (an ICC can).
  const below = rows.some((r) => r.value! < 0 || (o.ci && (end(r.low) ?? 0) < 0));
  return { h: rowsHeight(ids.length), missing, thin, opt: { ...base(v),
    // A bar's label sits past its end, outside what containLabel measures: 11 px mono is about 6.7 px a character.
    grid: { left: 18, right: right ? 8 : Math.max(40, Math.ceil(Math.max(0, ...rows.map((r) => (fv(r.value) + (r.note ? ` · ${r.note}` : "")).length)) * 6.7) + 8), top: 8, bottom: 28, containLabel: true },
    xAxis: valueAxis(v, unit, { unit, min: below ? undefined : ["fraction", "percent"].includes(unit) ? 0 : undefined, max: o.max }),
    yAxis: right ? [configAxis(v, ids), right] : configAxis(v, ids),
    tooltip: tooltip(v, { formatter: (p: Params) => tipFor(rows[Array.isArray(item(p)?.value) ? item(p).value[1] : p.dataIndex]) }),
    series } };
}

/** What a run group's figure lacks: a measure recorded on fewer tasks than it was scored on
    (Grok's cost on 253 of 254, 2026-11-03; `tasks` is `covered_tasks`). */
const shortOf = (v: View, id: string, n: number) => {
  const { tasks } = v.m.cfg[id];
  return n < tasks ? `recorded on ${n} of ${tasks} tasks` : undefined;
};
/** Whether run groups' figures of *key* are medians of their task means, by the registry's aggregate. */
export const isMedian = (v: View, key: string) => v.m.reg[key]?.config_aggregate === "median";
/** *key*'s name on a bar's hover card, with whether the bar is a median or a mean. */
export const typicalLabel = (v: View, key: string) => `${whatWhy(v.m, key).label}, ${isMedian(v, key) ? "median" : "mean"}`;
/** A median's hover lines: the highest and lowest task means and the quartiles between them. */
const quartiles = (unit: string, r: NonNullable<ReturnType<View["m"]["row"]>>): [string, string][] =>
  [["Highest task", fmt(unit, r.hi)], ["Upper quartile", fmt(unit, r.q3)], ["Lower quartile", fmt(unit, r.q1)], ["Lowest task", fmt(unit, r.lo)]];
/** A stored metric's value per run group (by the registry's aggregate), with the t interval of a mean at five or more tasks; a value
    measured on fewer than every task prints how many beside it, and one on under half of them has its count alone. */
export const metricRows = (v: View, key: string, scope: string): Row[] => scopeIds(v, scope).flatMap((id) => {
  const r = v.m.row(key, id);
  return r ? [{ config: id, value: r.value, low: r.n >= 5 ? r.ci_low : null, high: r.n >= 5 ? r.ci_high : null,
    note: shortOf(v, id, r.n),
    extra: [["Tasks", String(r.n)], ["Trials", String(r.attempts)], ...(isMedian(v, key) ? quartiles(unitOf(v, key), r) : [])] }] : thinRow(id, v.m.stored(key, id)?.n, v.m.cfg[id].tasks);
});
/** Run group *id*'s row for a usage total summed on too few of its tasks to draw, or none when it has no total. */
const thinRound = (v: View, key: string, id: string) =>
  thinRow(id, v.m.d.usage?.rounds.find((r) => r.config === id && r.key === key)?.tasks, v.m.cfg[id].tasks);

/** What a usage card shows on a board stored before its current usage totals, until its rebuild adds them. */
const REBUILDING = "This board was stored before its current usage totals; it is being rebuilt with them.";

/** Each run group's usage for one round, its task means summed, as upright linear-from-0 bars with the tasks summed on hover. */
export function roundTotals(v: View, key: string, scope: string, fit: Fit): Built {
  const usage = v.m.d.usage;
  if (!usage) return empty(v, REBUILDING);
  const rows = scopeIds(v, scope).flatMap((id) => {
    const r = v.m.round(key, id), of = v.m.cfg[id].task_count;
    return r ? [{ config: id, value: r.total, extra: [["Tasks summed", `${r.tasks} of ${of}`]] as [string, string][] }] : thinRound(v, key, id);
  });
  return ranked(v, rows, key, { upright: fit, unit: key === "cost_usd" ? "usd" : "tokens", label: `${whatWhy(v.m, key).label}, one round` });
}

/** What the attempts a retry or a new launch replaced used in one round, which Per round leaves out: a bar per run group with one, a
    recorded $0 included, and the number without. */
export function retriedTotals(v: View, key: string, scope: string, fit: Fit): Built {
  const usage = v.m.d.usage;
  if (!usage) return empty(v, REBUILDING);
  const unit = key === "cost_usd" ? "usd" : "tokens";
  const none = scopeIds(v, scope).filter((id) => v.m.round(key, id)?.retried_tasks === 0);
  const rows = scopeIds(v, scope).filter((id) => !none.includes(id)).flatMap((id): Row[] => {
    const r = v.m.round(key, id);
    if (!r) return thinRound(v, key, id);
    // Review finding (PR 4345, a round with no `retried_tasks` reads as no retries) does not hold: the board's schema drops every
    // usage total when a round lacks `retried`, and a build writes both or neither (`data/analyze-board.ts`).
    const lost = r.retried ?? 0, n = r.retried_tasks ?? 0;
    return [{ config: id, value: lost,
      extra: [["Tasks retried or relaunched", `${n} of ${r.tasks}`], ["Per round, without them", fmt(unit, r.total)],
        ["Added to it", r.total > 0 ? `${((100 * lost) / r.total).toFixed(1)}%` : "-"]] as [string, string][] }];
  });
  if (none.length && !rows.length) return empty(v, "None of these run groups had a retry or relaunch");
  const built = ranked(v, rows, key, { upright: fit, unit, dir: "lower", label: `${whatWhy(v.m, key).label}, retries and relaunches, one round` });
  return { ...built, missing: built.missing?.filter((id) => !none.includes(id)), note: none.length ? `${none.length} run group${none.length === 1 ? "" : "s"} had no retry or relaunch.` : undefined };
}

/** A task is eligible when at least one displayed group has a measured mean, including zero. */
const measured = (v: View, key: string, ids: readonly string[], task: string) => ids.some((id) => !bad(v.m.cell(key, id, task)?.mean));

/** Would the same task search and measure return a row under All? */
export const hasTask = (v: View, key: string, query: string) => v.m.tasks.some((task) =>
  v.m.taskName(task).toLowerCase().includes(query) && measured(v, key, v.m.order, task));

/** How far run groups *ids* differ on each task they measured *key* on, in task order; one value has no gap. A measure
    spanning ten times or more compares by ratio, unless a value is 0 (a $0 run), which has no ratio. */
export function taskGaps(v: View, key: string, ids: readonly string[]) {
  const tasks = v.m.tasks.filter((t) => measured(v, key, ids, t));
  const shown = tasks.flatMap((t) => ids.map((id) => v.m.cell(key, id, t)?.mean));
  const ratio = logScale(v, key, shown) && shown.every((x) => bad(x) || x > 0);
  return { ratio, gaps: tasks.map((task) => {
    const values = ids.map((id) => v.m.cell(key, id, task)?.mean);
    const got = values.filter((x): x is number => !bad(x));
    const hi = Math.max(...got), lo = Math.min(...got);
    let gap: number | null = null;
    if (got.length >= 2) {
      if (!ratio) gap = hi - lo;
      else if (lo > 0) gap = hi / lo;
    }
    return { task, values, gap };
  }) };
}

/** How far *x* is from its group's own median *mid*, as a share of their sizes: 0 when equal, 1 when one of them is 0. */
const apart = (x: number, mid: number) => (x === mid ? 0 : Math.abs(x - mid) / (Math.abs(x) + Math.abs(mid)));

/** The task By task opens on: of the tasks whose bars tell run groups *ids* apart, or all when none does, those the most groups have
    a value of *key* on, then the one closest to each group's own median, relative to size (`apart`); none when no task has a value. */
// By plain differences, RandomBench's costliest group alone picked the cost task on 7 of 26 public terms, and on 4 this way: the
// groups' own median costs run from $0.005 to $0.72 (2026-12-22).
export function typicalTask(v: View, key: string, ids: readonly string[]): string | undefined {
  const middle = ids.map((id) => v.m.stored(key, id)?.median);
  const near = taskGaps(v, key, ids).gaps.map(({ task, values }) => ({ task, values, got: values.filter((x) => !bad(x)).length,
    off: values.reduce<number>((sum, x, i) => { const mid = middle[i]; return bad(x) || bad(mid) ? sum : sum + apart(x, mid); }, 0) }))
    .sort((a, b) => b.got - a.got || a.off - b.off);
  return (near.find(({ values }) => tellsApart(v, unitOf(v, key), values.filter((x): x is number => !bad(x)))) ?? near[0])?.task;
}

// Review finding (#3104 follow-up's local review, a log axis where a task's values span tenfold or more) does not hold: STA-109
// draws By task as the public page's By task tile does, bars from 0 on a linear axis, with each bar's value printed above it.
/** Each lineup run group's mean on *task* as upright bars sized by *fit*, linear from 0 as on the public page's By task;
    its trials there and the field's median and range on the task are on hover. */
export function taskBars(v: View, key: string, task: string, fit: Fit): Built {
  const unit = unitOf(v, key), f = v.m.taskField(key, task);
  const field: [string, string][] = f ? [["Field median · range", `${fmt(unit, f.median)} · ${fmt(unit, f.lo)}–${fmt(unit, f.hi)}`]] : [];
  const rows = v.lineup.flatMap((id) => {
    const c = v.m.cell(key, id, task);
    return c && !bad(c.mean) ? [{ config: id, value: c.mean, extra: [["Trials", String(c.n)], ...field] as [string, string][] }] : [];
  });
  return ranked(v, rows, key, { upright: fit });
}

/** The first legend row's height with its gap to the bars, and what each further row adds, in pixels. */
const LEGEND_TOP = 34, LEGEND_ROW = 20;
/** ECharts width rules that start the bars under every row a legend naming *labels* wraps to on a narrow card. */
function belowLegend(labels: string[]): Option[] {
  // A mark, its gap to the name and the gap to the next entry take 23 px beside the name.
  const widths = labels.map((l) => l.length * CHAR_PX + 23);
  /** How many rows the entries wrap to in *width* pixels. */
  const rows = (width: number) => widths.reduce(([n, x], w) => (x && x + w > width ? [n + 1, w] : [n, x + w]), [1, 0])[0];
  const widest = new Map<number, number>();
  for (let w = Math.ceil(widths.reduce((a, b) => a + b, 0)); w >= Math.max(...widths); w -= 1) if (rows(w) > 1 && !widest.has(rows(w))) widest.set(rows(w), w);
  return [{ option: { grid: { top: LEGEND_TOP } } }, ...[...widest].map(([n, maxWidth]) => ({ query: { maxWidth }, option: { grid: { top: LEGEND_TOP + (n - 1) * LEGEND_ROW } } }))];
}

/** One segment of a stacked bar: a stored metric's mean, or values a caller supplies. */
export interface Part { key: string; label: string; color: string; get?: (id: string) => number | null }
/** Parts of a whole per run group; `share` draws each part as its share of the row's total, which prints at the bar's end. `after` is a span that follows the whole, outside it: named at the bar's end and in its tooltip, never in the shares. */
export function stacked(v: View, parts: Part[], o: { scope: string; sortKey?: string; unit: string; infoKey?: string; share?: boolean; after?: Part; xName?: string }): Built {
  /** A part's value for run group *id*: its own getter's, else the stored metric's mean, since medians do not add up. */
  const val = (p: Part, id: string) => (p.get ? p.get(id) : v.m.row(p.key, id)?.mean ?? null);
  /** Run group *id*'s total over the parts it has a value for. */
  const total = (id: string) => parts.reduce((s, p) => s + (val(p, id) ?? 0), 0);
  const ids = scopeIds(v, o.scope).filter((id) => parts.some((p) => !bad(val(p, id))) && (!o.share || total(id) > 0));
  if (o.sortKey) ids.sort((a, b) => (v.m.row(o.sortKey!, b)?.mean ?? -1) - (v.m.row(o.sortKey!, a)?.mean ?? -1));
  const missing = v.lineup.filter((id) => !ids.includes(id));
  /** How many of its tasks recorded part *p* for run group *id*, when that is too few to draw. */
  const few = (p: Part, id: string) => (p.get || v.m.row(p.key, id) ? undefined : thinRow(id, v.m.stored(p.key, id)?.n, v.m.cfg[id].tasks)[0]?.thin);
  const thin = Object.fromEntries(scopeIds(v, o.scope).flatMap((id) => {
    const count = ids.includes(id) ? undefined : parts.map((p) => few(p, id)).find(Boolean);
    return count ? [[id, count]] : [];
  }));
  if (!ids.length) return { ...empty(v, nothing(thin)), missing, thin };
  /** The last part run group *id* has a value for, whose end carries the total in share mode. */
  const last = (id: string) => parts.reduce((k, p, j) => (bad(val(p, id)) ? k : j), -1);
  /** Run group *id*'s span after the whole, as printed, or empty. */
  const later = (id: string) => (o.after && !bad(val(o.after, id)) ? fmt(o.unit, val(o.after, id)) : "");
  /** A share as a whole percent. */
  const pct = (x: number) => `${Math.round(x * 100)}%`;
  /** The axis's length in the parts' unit: 1 for shares, else the longest bar. */
  const span = o.share || o.unit === "fraction" ? 1 : Math.max(...ids.map(total));
  // A part a run group did not record is unknown, not zero, one recorded on under half of its tasks is not drawn, and one measured on
  // fewer tasks than the rest is another sample; all three are named.
  // Review finding (PR 4292, Tool mix drops a thin share unnamed) does not hold: each share is a trace's calls of one class over all
  // its calls (`_share` in metric_registry.py), so a run group has all five on the same tasks or none, and then `thin` names it.
  const gaps = new Map<string, string[]>(), light = new Map<string, string[]>(), short = new Map<string, string[]>();
  for (const id of o.share ? ids : []) {
    const lacks = parts.filter((p) => bad(val(p, id)) && !few(p, id)).map((p) => p.label).join(" and ");
    if (lacks) gaps.set(lacks, [...(gaps.get(lacks) ?? []), v.m.label[id]]);
    for (const p of parts) if (few(p, id)) light.set(p.label, [...(light.get(p.label) ?? []), `${v.m.label[id]} (${few(p, id)})`]);
    const tasks = parts.flatMap((p) => { const n = p.get || bad(val(p, id)) ? undefined : v.m.row(p.key, id)?.n; return n === undefined ? [] : [[p.label, n] as const]; });
    const most = Math.max(0, ...tasks.map(([, n]) => n));
    for (const [part, n] of tasks) if (n < most) short.set(part, [...(short.get(part) ?? []), `${v.m.label[id]} (${n} of ${most} tasks)`]);
  }
  /** Each part and the run groups it applies to, as a note lists them. */
  const listed = (by: Map<string, string[]>) => [...by].map(([part, names]) => `${part} for ${names.join(", ")}`).join("; ");
  const note = [gaps.size ? `Not recorded, so these bars share out the other parts: ${listed(gaps)}.` : "",
    light.size ? `Recorded on under half of the tasks, so these bars share out the other parts: ${listed(light)}.` : "",
    short.size ? `Measured on fewer tasks than the other parts, so its share mixes samples: ${listed(short)}.` : ""].filter(Boolean).join(" ");
  /** The label after a share bar: its total, then the grading that followed the run. */
  const endLabel = (id: string) => fmt(o.unit, total(id)) + (later(id) ? `  then ${later(id)} grading` : "");
  // The margin holds the longest end label: a fixed 150 px cut "10.6 min  then 75 s grading" (2026-11-03).
  const right = o.share ? Math.max(0, ...ids.map((id) => endLabel(id).length)) * CHAR_PX + 16 : 30;
  return { h: rowsHeight(ids.length) + (o.xName ? 26 : 20), missing, thin, note: note || undefined, opt: { ...base(v),
    grid: { left: 18, right, top: LEGEND_TOP, bottom: o.xName ? 34 : 28, containLabel: true },
    media: belowLegend(parts.map((p) => p.label)),
    legend: { top: 0, left: 0, itemWidth: 10, itemHeight: 10, icon: "roundRect", textStyle: { color: v.T.ink, fontSize: 12 } },
    // Quarter steps end on 100% or on 1; four automatic splits put 90% against it, or ticked 0.3, 0.6 and 0.9.
    xAxis: { ...(o.share ? { ...valueAxis(v, "fraction", { min: 0, max: 1, fmt: pct }), interval: 0.25 }
      : o.unit === "fraction" ? { ...valueAxis(v, o.unit, { min: 0, max: 1 }), interval: 0.25 } : valueAxis(v, o.unit, { min: 0, splitNumber: 4 })), name: o.xName },
    yAxis: configAxis(v, ids),
    tooltip: tooltip(v, { trigger: "axis", axisPointer: { type: "shadow", shadowStyle: { color: alpha(v.T.muted, 0.08) } },
      formatter: (ps: Params[]) => {
        const id = v.m.byLabel[ps[0].axisValue!];
        if (!o.share) return tip(v, id, ps.map((p) => [p.seriesName!, fmt(o.unit, p.value as number)]), o.infoKey);
        return tip(v, id, [...ps.map((p): [string, string] => {
          const part = parts.find((x) => x.label === p.seriesName)!;
          return [p.seriesName!, bad(p.value as number) ? few(part, id) ?? "not recorded" : `${fmt(o.unit, val(part, id))} · ${pct(p.value as number)}`];
        }), ["Mean total", fmt(o.unit, total(id))], ...(later(id) ? [[`${o.after!.label} (after the run)`, later(id)] as [string, string]] : [])], o.infoKey);
      } }),
    series: parts.map((p, j) => ({
      type: "bar", stack: "s", name: p.label, barWidth: "62%", itemStyle: { color: p.color }, emphasis: { focus: "series" },
      data: ids.map((id) => { const x = val(p, id), value = o.share && !bad(x) ? x / total(id) : x;
        // A panel-colour line parts the segments, dimmed ones too; one under 1% of the axis takes none, which would paint it out.
        return { value, name: v.m.label[id], cfg: id, itemStyle: { opacity: hot(v, id) || !v.lineup.length ? 1 : 0.65,
          borderColor: v.T.panel, borderWidth: (value ?? 0) < span / 100 ? 0 : 1, borderRadius: j === parts.length - 1 ? [0, 3, 3, 0] : 0 } }; }),
      label: o.share ? { show: true, position: "right", color: v.T.ink, fontFamily: v.T.mono, fontSize: 11,
        formatter: (q: Params) => (last(ids[q.dataIndex]) === j ? endLabel(ids[q.dataIndex]) : "") } : undefined,
    })) } };
}

/** The scatters' name column in pixels: a name's line, its swatch with the gap after it, and the space its guide line crosses. */
const NAME_LINE = 15, NAME_SWATCH = 15, NAME_LEAD = 22;
/** How wide each of *ids*' names prints in a scatter's column, in pixels, before any cut. */
function nameWidths(v: View, ids: string[]): number[] {
  const pen = measurePen();
  if (pen) pen.font = `600 12px ${v.T.font}`;
  // Review finding (PR 4290, the estimate can undercount wide glyphs) does not apply to the page: it draws with ECharts'
  // canvas renderer (`echart.tsx`), so where there is no canvas to measure on, no chart is drawn either.
  return ids.map((id) => drawnText(v.m.label[id])).map((name) => (pen ? pen.measureText(name).width : name.length * CHAR_PX));
}

/** The point a frontier card draws for run group *id*, null when it is left out; a board stored before points gives its own means. */
function frontierPoint(v: View, id: string, field: "cost" | "wall") {
  const r = v.m.frontier(id), q = v.m.row("reward", id);
  if (r?.points) return r.points[field];
  return !r || bad(r[field]) || bad(r.reward) ? null : { value: r[field], reward: r.reward, ci_low: q?.ci_low ?? null, ci_high: q?.ci_high ?? null, tasks: q?.n ?? 0, shared: undefined };
}
/** The hover line saying how many tasks a frontier point rests on; none on a board stored before points. */
function restsOn(v: View, id: string, p: ReturnType<typeof frontierPoint>): [string, string][] {
  // Review finding (PR 4309, count own tasks out of the group's scored ones) does not hold: every dot counts out of the board's
  // tasks. A hollow dot's "100 of 362" matches its "covered 100/362 tasks" line; "100 of 100" would read as complete.
  return p?.shared === undefined ? [] : [[p.shared ? "Shared tasks" : "Own tasks", `${p.tasks} of ${v.m.cfg[id].task_count}`]];
}

/** How many of run group *id*'s scored tasks have a card's measure, and how many it has: the count it is left out on. */
function scoredWith(v: View, id: string, field: "cost" | "wall"): [n: number, of: number] {
  const counted = v.m.d.first_view?.frontier_tasks[id];
  if (counted) return [counted[field], counted.reward];
  const has = new Set(v.m.cells(field === "cost" ? "cost_usd" : "wall_seconds", id).map((c) => c.task)), scored = v.m.cells("reward", id);
  return [scored.filter((c) => has.has(c.task)).length, scored.length];
}

/** Run group *id*'s Cost per 0.1 reward, or the count it is left out on; a board stored before points gives no count. */
export function tenthRow(v: View, id: string): Row[] {
  const r = v.m.frontier(id), p = frontierPoint(v, id, "cost");
  return p ? [{ config: id, value: r?.cost_per_tenth, extra: restsOn(v, id, p) }] : r?.points ? thinRow(id, ...scoredWith(v, id, "cost")) : [];
}

/** Reward against a cost on a log axis, with the frontier of run groups nothing beats. */
export function frontierScatter(v: View, field: "cost" | "wall", flag: "cost_frontier" | "time_frontier", o: { scope: string; unit: string; xName: string }): Built {
  const all = scopeIds(v, o.scope).flatMap((id) => { const r = v.m.frontier(id); return r ? [{ config: id, own: r[field], on: r[flag], p: frontierPoint(v, id, field) }] : []; });
  const rows = all.flatMap((r) => (r.p && r.p.value > 0 ? [{ config: r.config, on: r.on, p: r.p }] : []));
  // Review finding (PR 1175, a zero wall time labelled "$0, self-hosted") does not apply: no stored
  // frontier row has a zero wall time (2026-10-26), so a zero here is a $0 cost.
  const skipped = all.filter((r) => !((r.p?.value ?? 0) > 0)).map((r) => ({ config: r.config, value: r.own,
    why: r.p ? "$0, self-hosted" : bad(r.own) ? "no value" : `${scoredWith(v, r.config, field).join(" of ")} tasks` }));
  const missing = v.lineup.filter((id) => !rows.some((r) => r.config === id) && !skipped.some((s) => s.config === id));
  // A ranked group a log axis cannot place (a self-hosted $0 cost) is in the list above this note, so the note points there.
  const offAxis = all.some((r) => r.on && !rows.some((d) => d.config === r.config)) ? "A run group on the frontier is listed above as not drawn, since a log axis needs a value above zero." : undefined;
  const [both, step] = field === "cost" ? ["cost", "costs more"] : ["waiting time", "waits longer"];
  if (!rows.length) return { ...empty(v, all.some((r) => !r.p && !bad(r.own)) ? `No run group here has a ${both} above zero on at least half of its scored tasks`
    : all.length ? "No run group here has a value above zero, which a log axis needs"
    : o.scope === "lineup" ? "Add a run group to compare it" : "No values recorded for these run groups"), skipped, missing, note: offAxis };
  /** Row *r*'s hover lines, its two plotted values first. */
  // Review finding (PR 4345, count coverage out of the board's tasks) does not hold: the board lists only tasks with a trial, so a
  // task no group ran would leave the total, while `task_count` is the benchmark's size, as the lineup row prints it.
  const linesOf = ({ config, on, p }: (typeof rows)[number]): [string, string][] => {
    const { complete, tasks, task_count } = v.m.cfg[config];
    return [["Mean reward", fmt("fraction", p.reward)], [o.xName, fmt(o.unit, p.value)],
      ["95% interval", p.tasks >= 5 ? `${fmt("fraction", held(p.ci_low))} to ${fmt("fraction", held(p.ci_high))}` : "too few tasks"],
      ...restsOn(v, config, p), ["On the frontier", on ? "yes" : complete ? "no" : `no, covered ${tasks}/${task_count} tasks`]];
  };
  const front = rows.filter((r) => r.on).sort((a, b) => a.p.value - b.p.value);
  // The key under the chart names the dashed step and a hollow dot, which the legend does not (principal, 2026-11-06).
  const key: KeyItem[] = [
    // One frontier point draws no line (`symbol: "none"`), so the dashed entry waits for a step.
    ...(front.length > 1 ? [{ mark: "dashed" as const, text: `Frontier: the complete run groups nothing beats on both ${both} and reward; each step right ${step} and scores higher.` }] : []),
    ...(rows.some((r) => !v.m.cfg[r.config].complete) ? [{ mark: "hollow" as const, text: "Hollow: covered fewer tasks, so not ranked on the frontier." }] : [])];
  // Only complete run groups are ranked (2026-11-06), on the tasks they share (STA-1223): with none in scope, or too few shared
  // tasks to rank any on, there is no step, and the chart says why.
  const complete = all.filter((r) => v.m.cfg[r.config].complete);
  const note = offAxis ?? (front.length ? undefined
    : !complete.length ? (o.scope === "lineup" ? "No frontier: no complete run group in the lineup to rank." : "No frontier yet: no complete run group to rank.")
    : complete.some((r) => r.p?.shared === false) ? `No frontier: the run groups share a ${both} on under half of the tasks.` : undefined);
  if (rows.length === 1) return { ...figure(v, rows[0].config, linesOf(rows[0]).map(([k, x]) => [k.replace(" (log)", ""), x]), 2), skipped, missing, note };
  const widths = nameWidths(v, rows.map((r) => r.config)), room = Math.ceil(Math.min(NAME_WIDTH, Math.max(...widths))) + NAME_SWATCH;
  const series: Option[] = rows.map((r, i) => ({
    // A label layout is a series option; on the chart option ECharts ignores it. It moves names apart only when it also sets
    // their x or y, so every name stands in one column at the right, by reward, with a line to its dot.
    labelLayout: { x: "100%", dx: -room, align: "left", verticalAlign: "middle", moveOverlap: "shiftY" },
    // Review finding (PR 4290, scatter series draw no `labelLine`) does not hold: ECharts 6.1.0 draws it for any series' data
    // labels (`LabelManager.js`), and the test that ties each name to its dot fails without it.
    labelLine: { show: true, length2: 8, lineStyle: { color: v.colorOf(r.config) ?? v.T.grey, width: 1, opacity: 0.7 } },
    type: "scatter", id: r.config, name: v.m.label[r.config], z: 3, symbol: v.m.cfg[r.config].complete ? "circle" : "emptyCircle", symbolSize: hot(v, r.config) ? 13 : 9,
    itemStyle: { color: v.colorOf(r.config) ?? v.T.dot, borderColor: v.T.panel, borderWidth: 1.4 }, emphasis: { scale: 1.4, itemStyle: { borderColor: v.T.ink } },
    label: { show: true, position: "right", lineHeight: NAME_LINE, formatter: () => nameMarkup(v, r.config), rich: richNames(v),
      ...(widths[i] > NAME_WIDTH ? { width: NAME_WIDTH + NAME_SWATCH, overflow: "truncate" } : {}) },
    data: [{ value: [r.p.value, r.p.reward], name: v.m.label[r.config], cfg: r.config }],
  }));
  series.unshift({
    type: "custom", silent: true, z: 1, encode: { x: 0, y: [1, 2] },
    // Review finding (PR 1175, clamped frontier interval) stands: rewards run from 0 to 1, so the
    // whisker and the tooltip's interval stop where a mean can go.
    data: rows.map(({ p }) => [p.value, p.tasks >= 5 ? held(p.ci_low) ?? null : null, p.tasks >= 5 ? held(p.ci_high) ?? null : null]),
    renderItem: (p: CustomSeriesRenderItemParams, api: CustomSeriesRenderItemAPI) => {
      if (bad(api.value(1) as number)) return null;
      const id = rows[p.dataIndex].config, col = v.colorOf(id) ?? v.T.grey;
      const a = api.coord([api.value(0), api.value(1)]), b = api.coord([api.value(0), api.value(2)]);
      return { type: "group", children: [{ type: "line", shape: { x1: a[0], y1: a[1], x2: b[0], y2: b[1] }, style: { stroke: col, lineWidth: hot(v, id) ? 2 : 1.2 } },
        { ...capH(a[0], a[1], 3), style: { stroke: col, lineWidth: 1.2 } }, { ...capH(b[0], b[1], 3), style: { stroke: col, lineWidth: 1.2 } }] };
    },
  });
  series.push({ type: "line", name: "Frontier", silent: true, z: 2, step: "end", symbol: "none", lineStyle: { color: v.T.ink, width: 1.6, type: [6, 4] }, data: front.map((r) => [r.p.value, r.p.reward]) });
  return { h: Math.max(440, (rows.length + 1) * NAME_LINE), skipped, missing, key, note, opt: { ...base(v),
    grid: { left: 20, right: room + NAME_LEAD, top: 34, bottom: 36, containLabel: true },
    // The reward axis fits the dots and their intervals out to the next 0.05, a hundredth clear so no dot sits on an end.
    xAxis: fittedLogAxis(v, o.unit, o.xName, rows.map((r) => r.p.value)), yAxis: valueAxis(v, "fraction", { min: (e) => Math.max(0, Math.floor((e.min - 0.01) * 20) / 20),
      max: (e) => Math.min(1, Math.ceil((e.max + 0.01) * 20) / 20), name: "Mean reward", nameEnd: true }),
    tooltip: tooltip(v, { formatter: (p: Params) => {
      const cfg = item(p)?.cfg; if (!cfg) return "";
      return tip(v, cfg, linesOf(rows.find((r) => r.config === cfg)!), field === "cost" ? "cost_frontier" : "time_frontier");
    } }),
    series } };
}

/** Each lineup run group's stored share of tasks whose mean reward reaches line *tau*, as upright bars sized by *fit*. */
export function coverBars(v: View, tau: string, fit: Fit): Built {
  if (!v.lineup.length) return empty(v, "Add a run group to see its share of tasks");
  const rows = v.lineup.flatMap((id) => {
    const x = v.m.d.stats.config[id]?.cover[tau];
    return bad(x) ? [] : [{ config: id, value: x }];
  });
  return ranked(v, rows, "cover", { upright: fit, unit: "fraction", dir: "higher", label: `Share of tasks at or above ${Number(tau).toFixed(2)}` });
}

/** Each lineup run group's stored pass@k, or pass^k with *hat*, at line *tau* and *k* attempts, as upright bars sized by
    *fit*; only a run group that reran every task stores them. */
export function passBars(v: View, tau: string, k: string, hat: boolean, fit: Fit): Built {
  if (!v.lineup.some((id) => v.m.d.stats.config[id]?.pass[tau]?.pass_at_k)) {
    const did = v.m.ids.filter((id) => (v.m.d.stats.config[id]?.k_min ?? 0) > 1).map((id) => v.m.label[id]).join(", ") || "none";
    return { ...empty(v, `None of these run groups reran every task. Run groups that did: ${did}`), missing: v.lineup };
  }
  const rows = v.lineup.flatMap((id) => {
    const p = v.m.d.stats.config[id]?.pass[tau], x = (hat ? p?.pass_hat_k : p?.pass_at_k)?.[k];
    return bad(x) ? [] : [{ config: id, value: x }];
  });
  return ranked(v, rows, "pass_at_k", { upright: fit, unit: "fraction", dir: "higher", label: `${hat ? "pass^" : "pass@"}${k}` });
}

/** Paired gaps: one run group against each other as a forest, several as a matrix. */
export function headToHead(v: View): Built {
  if (v.m.ids.length < 2) return empty(v, "Needs two or more run groups", 200);
  if (!v.lineup.length) return empty(v, "Add a run group to compare it", 200);
  /** A Holm-adjusted p, or undefined when the pair is outside the Holm family. */
  const pHolm = (p: number | undefined | null) => (p === undefined || p === null ? undefined : p);
  /** A pair's interval as printed, to decimals that keep a nonzero end from reading 0.00; equal differences on a rebuilt board have none. */
  const interval = (r: { ci_low: number | null; ci_high: number | null }) => {
    if (bad(r.ci_low)) return "none";
    const ends = [r.ci_low, r.ci_high];
    // An end still zero at 6 decimals is rounding noise.
    const places = [2, 3, 4, 5].find(/** Whether *p* decimals keep each nonzero end from reading zero. */ (p) =>
      ends.every(/** Whether *x* is zero or survives rounding. */ (x) => !x || Math.abs(x) >= 0.5 * 10 ** -p)) ?? 6;
    return ends.map((x) => signed(x, places)).join(" to ");
  };
  /** What a pair's interval is called: only a Holm family pair's is widened, and equal differences have none to widen. */
  const kind = (r: { ci_low: number | null; p_holm?: number | null }) => (bad(r.ci_low) ? "Paired t" : isMatched(v.m) && pHolm(r.p_holm) !== undefined ? "Adjusted paired t" : "95% paired t");
  /** A lineup's seats with the lineup's label to distinguish the two sides of a pair. */
  const roster = (id: string): [string, string][] => rosterLines(v.m.cfg[id].team).map(([seat, runtime]) => [`${v.m.label[id]} · ${seat}`, runtime]);
  /** Use the stored match's seat, or compare the pair's displayed runtimes. */
  const changes = (a: string, b: string): [string, string][] => {
    const match = v.m.d.team_roles?.matched_substitutions?.find(({ config_a, config_b }) =>
      (config_a === a && config_b === b) || (config_a === b && config_b === a));
    const changed = match ? [match.seat_name] : changedSeats(v.m.cfg[a].team, v.m.cfg[b].team);
    return changed.length ? [["Changed seats", changed.join(", ")]] : [];
  };
  if (one(v)) {
    const s = v.lineup[0], col = v.colorOf(s)!;
    const rows = v.m.ids.filter((id) => id !== s).flatMap((id) => v.m.statPair(s, id) ?? []).sort((a, b) => b.delta - a.delta);
    if (!rows.length) return empty(v, `${v.m.label[s]} shares fewer than two tasks with every other run group`, 200);
    const ids = rows.map((r) => r.b);
    /** The stored reward pair for one row, read for its per-task wins, ties and losses. */
    const wtl = (r: (typeof rows)[number]) => v.m.pair("reward", r.a, r.b);
    return { h: rowsHeight(ids.length), opt: { ...base(v),
      grid: { left: 18, right: 8, top: 8, bottom: 34, containLabel: true },
      xAxis: valueAxis(v, "fraction", { name: say(v.m, `${v.m.label[s]} minus each run group, mean over shared tasks`), nameGap: 30 }),
      yAxis: [configAxis(v, ids), rightValues(v, rows.map((r) => `${gapN(r)}  ${pHolm(r.p_holm) !== undefined ? `${pIs(r.p_holm)} Holm` : `${rawP(r)} raw`}  W${wtl(r)?.a_wins ?? "–"} L${wtl(r)?.b_wins ?? "–"}`))],
      tooltip: tooltip(v, { formatter: (p: Params) => {
        const r = rows[Array.isArray(item(p)?.value) ? item(p).value[1] : p.dataIndex], w = wtl(r);
        // tip adds the named lineup's roster after the baseline roster supplied here.
        return tip(v, r.b, [...changes(r.a, r.b), ["Gap", gapN(r)], [`${kind(r)} interval`, interval(r)], ["Paired t p", rawP(r, fp)],
          ["Holm-adjusted p", pHolm(r.p_holm) !== undefined ? fp(r.p_holm) : "not in the family"], ["Smallest detectable gap", fmt("p", r.mde)],
          ["Shared tasks", String(r.n)], ["Won · tied · lost", w ? `${w.a_wins} · ${w.ties} · ${w.b_wins}` : "–"], ...roster(r.a)], "gap");
      } }),
      series: [
        { type: "custom", silent: true, z: 0, encode: { x: [0, 1], y: 2 }, data: rows.map((r, i) => [-(r.mde ?? 0), r.mde ?? 0, i]),
          renderItem: (_p: CustomSeriesRenderItemParams, api: CustomSeriesRenderItemAPI) => {
            const a = api.coord([api.value(0), api.value(2)]), b = api.coord([api.value(1), api.value(2)]), h = (api.size!([0, 1]) as number[])[1] * 0.6;
            return { type: "rect", shape: { x: a[0], y: a[1] - h / 2, width: b[0] - a[0], height: h, r: 3 }, style: { fill: alpha(v.T.muted, 0.16) } };
          } },
        { type: "custom", silent: true, z: 1, encode: { x: [0, 1], y: 2 }, data: rows.map((r, i) => [r.ci_low, r.ci_high, i]),
          renderItem: (_p: CustomSeriesRenderItemParams, api: CustomSeriesRenderItemAPI) => {
            if (bad(api.value(0) as number)) return null;
            const a = api.coord([api.value(0), api.value(2)]), b = api.coord([api.value(1), api.value(2)]), st = { stroke: col, lineWidth: 2 };
            return { type: "group", children: [{ type: "line", shape: { x1: a[0], y1: a[1], x2: b[0], y2: b[1] }, style: st }, { ...cap(a[0], a[1], 4), style: st }, { ...cap(b[0], b[1], 4), style: st }] };
          } },
        { type: "scatter", z: 3, markLine: { silent: true, symbol: "none", lineStyle: { color: v.T.ink, width: 1 }, label: { show: false }, data: [{ xAxis: 0 }] },
          data: rows.map((r, i) => { const sig = (r.p_holm ?? 1) < 0.05; return { value: [r.delta, i], name: v.m.label[r.b], cfg: r.b, symbolSize: sig ? 13 : 10, itemStyle: { color: sig ? col : v.T.panel, borderColor: col, borderWidth: 2 } }; }) },
      ] } };
  }
  const ids = [...v.lineup].sort((a, b) => (v.m.row("reward", b)?.value ?? -1) - (v.m.row("reward", a)?.value ?? -1));
  let span = 0;
  const cells = ids.flatMap((a, i) => ids.flatMap((b, j) => {
    const r = a === b ? undefined : v.m.statPair(a, b);
    if (!r) return [];
    span = Math.max(span, Math.abs(r.delta));
    return [{ value: [j, i, r.delta], r }];
  }));
  if (!cells.length) return empty(v, "Each of these run groups shares fewer than two tasks with every other one", 200);
  type Cell = (typeof cells)[number];
  return { h: Math.max(240, ids.length * 46 + 120), opt: { ...base(v),
    grid: { left: 18, right: 8, top: 8, bottom: 58, containLabel: true },
    xAxis: { type: "category", data: ids.map((id) => v.m.label[id]), position: "top", ...groupNames(v),
      axisLabel: { ...groupNames(v).axisLabel, color: v.T.ink, fontSize: 11.5, interval: 0, rotate: ids.length > 5 ? 25 : 0 }, axisLine: { show: false }, axisTick: { show: false } },
    yAxis: { ...configAxis(v, ids), axisLine: { show: false } },
    visualMap: { min: -span || -0.1, max: span || 0.1, dimension: 2, orient: "horizontal", left: "center", bottom: 0, itemWidth: 12, itemHeight: 160, text: ["row ahead", "row behind"],
      textStyle: { color: v.T.muted, fontSize: 11 }, inRange: { color: ["#ef9a5f", "#fbe3d2", "#ffffff", "#cfe8f4", "#3fa7d6"] } },
    tooltip: tooltip(v, { formatter: (p: Params) => { const r = (p.data as Cell).r;
      return `<b>${esc(v.m.label[r.a])}</b> minus <b>${esc(v.m.label[r.b])}</b><br>Gap ${gapN(r)} (${kind(r)} interval ${interval(r)})<br>Holm ${pIs(r.p_holm)} · raw ${rawP(r)}<br>Smallest detectable gap ${fmt("p", r.mde)}`
        + tipRows(v, [...changes(r.a, r.b), ...roster(r.a), ...roster(r.b)]) + tipNote(v, "gap"); } }),
    series: [{ type: "heatmap", data: cells, itemStyle: { borderColor: v.T.panel, borderWidth: 2, borderRadius: 4 },
      label: { show: true, color: DARK_LABEL, fontFamily: v.T.mono, fontSize: 11, lineHeight: 15,
        formatter: (p: Params) => { const r = (p.data as Cell).r; return `${gapN(r)}\n${r.p_holm !== undefined ? pIs(r.p_holm) : `${allEqual(r) ? "all equal" : pIs(r.p_t)}*`}`; } } }] } };
}

/** Rank intervals from the task bootstrap, with Holm tiers. */
export function rankChart(v: View): Built {
  const s = v.m.d.stats;
  const rows = Object.entries(s.ranks).filter(([c]) => v.m.cfg[c]).map(([c, r]) => ({ config: c, ...r, tier: s.tiers[c] })).sort((a, b) => a.point - b.point);
  if (!rows.length) return empty(v, `Needs three or more ${setName(v.m, "run groups")} sharing two or more tasks`);
  const ids = rows.map((r) => r.config), k = rows.length;
  // Ranks are stored with ties at the lowest rank, so tied run groups share a place, and each one counts
  // a draw where it ties for first: three tied on Writing Output Bench each read "100% chance of first".
  /** How many other run groups share *r*'s rank. */
  const ties = (r: (typeof rows)[number]) => rows.filter((x) => x.point === r.point).length - 1;
  return { h: rowsHeight(k), opt: { ...base(v),
    grid: { left: 18, right: 8, top: 8, bottom: 34, containLabel: true },
    xAxis: valueAxis(v, "plain", { min: 1, max: k, fmt: (n) => String(Math.round(n)), name: "Rank (1 is best)", nameGap: 28 }),
    yAxis: [configAxis(v, ids), rightValues(v, rows.map((r) => `#${r.point}${ties(r) ? " tied" : ""}  ${r.low}–${r.high}  tier ${r.tier}`))],
    tooltip: tooltip(v, { formatter: (p: Params) => { const r = rows[Array.isArray(item(p)?.value) ? item(p).value[1] : p.dataIndex], n = ties(r);
      return tip(v, r.config, [["Rank on the shared tasks", `#${r.point}${n ? `, tied with ${n} other${n === 1 ? "" : "s"}` : ""}`], ["95% rank interval", `${r.low} to ${r.high}`],
        ["Chance of ranking first or tied for first", `${(r.p_first * 100).toFixed(0)}%`], ["Tier", String(r.tier)]], "ranks"); } }),
    series: [
      { type: "custom", silent: true, encode: { x: [0, 1], y: 2 }, data: rows.map((r, i) => [r.low, r.high, i]),
        renderItem: (p: CustomSeriesRenderItemParams, api: CustomSeriesRenderItemAPI) => {
          const a = api.coord([api.value(0), api.value(2)]), b = api.coord([api.value(1), api.value(2)]), h = 10;
          return { type: "rect", shape: { x: a[0] - 5, y: a[1] - h / 2, width: Math.max(10, b[0] - a[0] + 10), height: h, r: 5 }, style: { fill: alpha(v.colorOf(rows[p.dataIndex].config) ?? v.T.muted, 0.35) } };
        } },
      { type: "scatter", symbolSize: 11, z: 3, data: rows.map((r, i) => ({ value: [r.point, i], name: v.m.label[r.config], cfg: r.config, itemStyle: { color: v.colorOf(r.config) ?? v.T.dot, borderColor: v.T.panel, borderWidth: 1.4 } })) },
    ] } };
}

/** The grey a result drawn but not significant for the board's group count is filled with. */
const NOT_SIGNIFICANT = "#b9c0c8";
/** Whether a task's discrimination is significant for this many run groups; a board stored before the test has none. */
const significant = (t: { discrimination_significant?: boolean }) => t.discrimination_significant !== false;
/** A task's place in Task discrimination's opening order, higher first: significant and positive ones, then by value. */
export const clarity = (t: { discrimination?: number | null; discrimination_significant?: boolean }) =>
  t.discrimination! + (significant(t) && t.discrimination! > 0 ? 2 : 0);
/** Why a task has no discrimination. */
const undiscriminated = (v: View) => `saturated, scored alike by every ${setName(v.m, "compared run group", true)}, or ranked against other tasks that do not vary`;
/** What a task chart says with no task to draw. */
const noTask = (v: View) => empty(v, v.m.d.stats.tasks.some((t) => bad(t.discrimination)) ? `Every task is ${undiscriminated(v)}, so no task discriminates`
  : `Needs three or more ${setName(v.m, "run groups")} sharing two or more tasks`);

/** How well each task agrees with the rest at ranking run groups. */
export function taskQuality(v: View): Built {
  const rows = v.m.d.stats.tasks.filter((t) => !bad(t.discrimination)).sort((a, b) => clarity(b) - clarity(a));
  // A task with no discrimination is named, not dropped: saturated, scored alike, or ranked against a flat rest.
  const noDiscrimination = v.m.d.stats.tasks.filter((t) => bad(t.discrimination)).map((t) => v.m.taskName(t.task));
  const groups = `${v.m.d.stats.omnibus?.configs ?? v.m.compared.length} ${setName(v.m, "run groups")}`;
  if (!rows.length) return noTask(v);
  return { h: rowsHeight(Math.min(rows.length, TASK_WINDOW)), listed: noDiscrimination.length ? { summary: `${noDiscrimination.length} task${noDiscrimination.length === 1 ? "" : "s"} with no discrimination: ${undiscriminated(v)}`, items: noDiscrimination } : undefined, opt: { ...base(v),
    // The right margin holds a bar's "-0.75  saturated" label, about 106 px, and the slider beside it.
    grid: { left: 18, right: rows.length > TASK_WINDOW ? 130 : 110, top: 8, bottom: 30, containLabel: true }, dataZoom: taskSlider(v, rows.length, "y"),
    xAxis: valueAxis(v, "plain", { min: -1, max: 1, fmt: (n) => n.toFixed(1), name: rows.some((r) => !significant(r)) ? `Item-rest correlation (grey: not significant for ${groups})` : "Item-rest correlation", nameGap: 26 }),
    yAxis: { type: "category", inverse: true, data: rows.map((r) => v.m.taskShort(r.task)), ...taskNames, axisLabel: { ...taskNames.axisLabel, color: v.T.muted, fontFamily: v.T.mono, fontSize: 11 }, axisLine: { lineStyle: { color: v.T.rule } }, axisTick: { show: false } },
    tooltip: tooltip(v, { formatter: (p: Params) => { const r = rows[p.dataIndex];
      return `<b style="font-family:${v.T.mono}">${esc(v.m.taskName(r.task))}</b><br>Discrimination ${fmt("fraction", r.discrimination)}${significant(r) ? "" : ` · not significant for ${groups}`}<br>Field mean ${fmt("fraction", r.field_mean)} · spread ${fmt("p", r.spread)}`
        + (r.snr ? `<br>Signal-to-noise ${r.snr.toFixed(2)}` : "") + (r.saturated ? "<br><b>Saturated</b>" : "") + tipNote(v, "discrimination"); } }),
    series: [{ type: "bar", barWidth: "58%", data: rows.map((r) => ({ value: r.discrimination, itemStyle: { color: !significant(r) ? NOT_SIGNIFICANT : r.saturated ? "#d6a53a" : r.discrimination! < 0.2 ? "#ef9a5f" : "#3fa7d6", borderRadius: 3 } })),
      label: { show: true, position: "right", color: v.T.ink, fontFamily: v.T.mono, fontSize: 11, formatter: (p: Params) => (p.value as number).toFixed(2) + (rows[p.dataIndex].saturated ? "  saturated" : "") } }] } };
}

/** The values outside Tukey's fences (1.5 interquartile ranges past the quartiles), which a scatter names. */
export function outliers(values: number[]): Set<number> {
  const sorted = [...values].sort((a, b) => a - b);
  /** The *q* quantile of the sorted values, interpolated. */
  const at = (q: number) => { const i = (sorted.length - 1) * q, lo = Math.floor(i); return sorted[lo] + (sorted[Math.ceil(i)] - sorted[lo]) * (i - lo); };
  const [q1, q3] = [at(0.25), at(0.75)], reach = 1.5 * (q3 - q1);
  return new Set(values.filter((x) => x < q1 - reach || x > q3 + reach));
}

/** The tasks Difficulty against discrimination draws a dot for. */
const dotted = (v: View) => v.m.d.stats.tasks.filter((t) => !bad(t.discrimination) && !bad(t.field_mean));
/** How many tasks Difficulty against discrimination draws no dot for and why, for its (i); empty when it draws every one. */
export function undrawnTasks(v: View): string {
  const all = v.m.d.stats.tasks.length, out = all - dotted(v).length;
  return out ? `${out} of ${all} tasks ${out === 1 ? "is" : "are"} not drawn, having no discrimination: ${undiscriminated(v)}.` : "";
}

/** Each task's field mean reward against its discrimination; only the outliers are named. */
export function taskDifficulty(v: View): Built {
  const rows = dotted(v);
  if (!rows.length) return noTask(v);
  const named = outliers(rows.map((r) => r.discrimination!));
  return { h: 360, opt: { ...base(v),
    grid: { left: 20, right: 70, top: 30, bottom: 40, containLabel: true },
    xAxis: valueAxis(v, "plain", { fmt: (n) => n.toFixed(1), name: "Field mean reward (lower is harder)", nameGap: 28, min: 0, max: 1 }),
    yAxis: valueAxis(v, "plain", { min: -1, max: 1, fmt: (n) => n.toFixed(1), name: "Discrimination", nameEnd: true }),
    tooltip: tooltip(v, { formatter: (p: Params) => { const d = item(p); return `<b style="font-family:${v.T.mono}">${esc(v.m.taskName(d.task!))}</b><br>Field mean ${d.value[0].toFixed(2)} · discrimination ${d.value[1].toFixed(2)}` + tipNote(v, "difficulty"); } }),
    series: [{ type: "scatter", symbolSize: 11, labelLayout: { hideOverlap: true },
      data: rows.map((r) => ({ value: [r.field_mean, r.discrimination], task: r.task, label: { show: named.has(r.discrimination!) },
        itemStyle: { color: !significant(r) ? NOT_SIGNIFICANT : r.saturated ? "#d6a53a" : v.T.dot, borderColor: v.T.panel, borderWidth: 1.2 } })),
      label: { show: false, position: "right", color: v.T.ink, fontFamily: v.T.mono, fontSize: 10.5, formatter: (p: Params) => v.m.taskShort(item(p).task!) } }] } };
}

/** Counted trials by outcome class per run group. */
export function outcomes(v: View, scope: string): Built {
  type O = (typeof v.m.d.outcomes)[number];
  const classes: { label: string; color: string; test: (o: O) => boolean }[] = [
    { label: "Scored", color: "#7cc3e4", test: (o) => o.outcome_class === "scored" && !o.no_answer && !o.refusal },
    { label: "Scored, no answer", color: "#d6a53a", test: (o) => o.outcome_class === "scored" && o.no_answer },
    { label: "Scored, refusal", color: "#b0508a", test: (o) => o.outcome_class === "scored" && o.refusal },
    { label: "Failed (agent)", color: "#f68079", test: (o) => failedBy(o) === "agent" },
    { label: "Failed (grading)", color: "#7b61c4", test: (o) => failedBy(o) === "grader" },
    { label: "Failed (system)", color: "#9aa4b0", test: (o) => failedBy(o) === "system" },
    { label: "Unscored", color: "#b9a7d6", test: (o) => o.outcome_class === "unscored" },
    { label: "Void", color: stackFills(v.T).void, test: (o) => o.outcome_class === "void" },
  ];
  /** Run group *id*'s trials whose outcome passes *test*, or null when it has none. */
  const count = (id: string, test: (o: O) => boolean) => {
    const rows = v.m.d.outcomes.filter((o) => o.config === id && test(o));
    return rows.length ? rows.reduce((s, o) => s + o.trials, 0) : null;
  };
  const used = classes.filter((c) => v.m.ids.some((id) => count(id, c.test) !== null));
  return stacked(v, used.map((c) => ({ key: "trials", label: c.label, color: c.color, get: (id) => count(id, c.test) })), { scope, unit: "count", infoKey: "trial_outcomes", xName: "Attempts" });
}

// Review finding (PR 1175, a grader name holding " vs " makes two pairs collide) does not apply:
// none of production's 1,145 reward dimensions contains " vs " (2026-10-26).
/** A stored pair of graders under the name a card lists it by. */
export const pairName = (p: BoardJudge["pairs"][number]) => `${p.a} vs ${p.b}`;
/** The pair a card's choice names. */
const pairOf = (judge: BoardJudge, name: string) => judge.pairs.find((p) => pairName(p) === name);

/** Per run group on this board, its mean from each of two graders on the cases both graded. */
export function judgeDumbbell(v: View, judge: BoardJudge, name: string): Built {
  const pair = pairOf(judge, name);
  // The pairing spans the benchmark's groups; only this board's rows have a name and a colour here.
  const byId = new Map(v.m.ids.map((k) => [v.m.cfg[k].id, k]));
  const rows = (pair?.configs ?? []).filter((c) => byId.has(c.config) && !bad(c.a) && !bad(c.b)).sort((x, y) => y.a! - x.a!);
  if (!pair || !rows.length) return empty(v, "No run group on this board was graded by both");
  /** The board key of a pairing row. */
  const own = (c: (typeof rows)[number]) => byId.get(c.config)!;
  /** A row's run group colour. */
  const colour = (c: (typeof rows)[number]) => v.colorOf(own(c));
  const names = rows.map((r) => v.m.label[own(r)]);
  const away = pair.configs.length - rows.length;
  return { h: rowsHeight(rows.length), note: away ? `${rows.length} of the ${pair.configs.length} run groups both graders scored are on this board; the agreement figures count all ${pair.configs.length}.` : undefined, opt: { ...base(v),
    grid: { left: 18, right: 30, top: 30, bottom: 30, containLabel: true },
    legend: { top: 0, left: 0, itemWidth: 10, itemHeight: 10, data: [pair.a, pair.b], textStyle: { color: v.T.ink, fontSize: 12 } },
    xAxis: valueAxis(v, "fraction", { min: 0, max: 1 }),
    yAxis: { type: "category", inverse: true, data: names, triggerEvent: true, ...groupNames(v), axisLabel: { ...groupNames(v).axisLabel, color: v.T.ink },
      axisLine: { lineStyle: { color: v.T.rule } }, axisTick: { show: false } },
    tooltip: tooltip(v, { formatter: (p: Params) => { const r = rows[Array.isArray(item(p)?.value) ? item(p).value[1] : p.dataIndex];
      return `<b>${esc(v.m.label[own(r)])}</b><br>${esc(pair.a)} ${fmt("fraction", r.a)}<br>${esc(pair.b)} ${fmt("fraction", r.b)}<br>Gap ${signed(r.b! - r.a!)}` + tipNote(v, "judge_dumbbell"); } }),
    series: [
      { type: "custom", silent: true, encode: { x: [0, 1], y: 2 }, data: rows.map((r, i) => [r.a, r.b, i]),
        renderItem: (p: CustomSeriesRenderItemParams, api: CustomSeriesRenderItemAPI) => {
          const a = api.coord([api.value(0), api.value(2)]), b = api.coord([api.value(1), api.value(2)]), stroke = colour(rows[p.dataIndex]);
          return { type: "line", shape: { x1: a[0], y1: a[1], x2: b[0], y2: b[1] }, style: { stroke: stroke ?? v.T.grey, lineWidth: hot(v, own(rows[p.dataIndex])) ? 2.4 : 1.6 } };
        } },
      { type: "scatter", name: pair.a, symbolSize: 11, itemStyle: { color: "#3fa7d6", borderColor: v.T.panel, borderWidth: 1.2 }, data: rows.map((r, i) => ({ value: [r.a, i], cfg: own(r) })) },
      { type: "scatter", name: pair.b, symbolSize: 11, itemStyle: { color: "#7cbf4e", borderColor: v.T.panel, borderWidth: 1.2 }, data: rows.map((r, i) => ({ value: [r.b, i], cfg: own(r) })) },
    ] } };
}
/** Each case two graders both graded, one grader on each axis. */
export function judgeCases(v: View, judge: BoardJudge, name: string): Built {
  const pair = pairOf(judge, name);
  const points = pair?.cases.filter(([x, y]) => !bad(x) && !bad(y)) ?? [];
  if (!pair || !points.length) return empty(v, "No case was graded by both");
  return { h: 360, opt: { ...base(v),
    grid: { left: 20, right: 30, top: 30, bottom: 40, containLabel: true },
    xAxis: valueAxis(v, "fraction", { min: 0, max: 1, name: pair.a, nameGap: 28 }),
    yAxis: valueAxis(v, "fraction", { min: 0, max: 1, name: pair.b, nameEnd: true }),
    tooltip: tooltip(v, { formatter: (p: Params) => { const [x, y] = p.data as number[]; return `${esc(pair.a)} ${fmt("fraction", x)} · ${esc(pair.b)} ${fmt("fraction", y)}` + tipNote(v, "judge_cases"); } }),
    series: [{ type: "scatter", symbolSize: 7, itemStyle: { color: alpha("#3fa7d6", 0.6) }, data: points },
      { type: "line", silent: true, symbol: "none", lineStyle: { color: v.T.muted, type: [4, 4], width: 1 }, data: [[0, 0], [1, 1]] }] } };
}

/** Which agreement metric against a reference judge the upright bar chart draws. */
export type ReferenceMetric = "roc_auc" | "precision" | "recall";

const REFERENCE_METRIC_LABEL: Record<ReferenceMetric, string> = {
  roc_auc: "ROC-AUC",
  precision: "Precision",
  recall: "Recall",
};

/** Upright 0-to-1 bars ranking candidate judges by *metric* against one named *reference* judge. */
export function referenceJudgeBars(v: View, entry: ReferenceAgreement, metric: ReferenceMetric, fit: Fit): Built {
  const rows = [...entry.candidates].filter((c) => !bad(c[metric])).sort((a, b) => b[metric]! - a[metric]!);
  const refName = displayModelName(entry.reference);
  const label = REFERENCE_METRIC_LABEL[metric];
  if (!rows.length) return empty(v, `${label} is unavailable for ${refName} at ${entry.threshold.toFixed(2)}`);
  const names = rows.map((r) => displayModelName(r.judge));
  const layout = fit(rows.length, names.map((n) => n.length));
  const colorIndex = new Map(entry.candidates.map((c, i) => [c.judge, i]));
  /** Format a nullable agreement figure to two decimals, or a dash. */
  const f = (x: number | null) => (bad(x) ? "–" : fmt("fraction", x));
  /** One candidate judge's hover lines against the named reference judge. */
  const linesOf = (r: (typeof rows)[number]): [string, string][] => [
    ["Reference judge", refName],
    ["Threshold", entry.threshold.toFixed(2)],
    ["Pairs", String(r.runs)],
    [`Reference ≥ ${entry.threshold.toFixed(2)}`, String(r.reference_positive)],
    [`Reference < ${entry.threshold.toFixed(2)}`, String(r.reference_negative)],
    ["ROC-AUC", f(r.roc_auc)],
    ["Precision", f(r.precision)],
    ["Recall", f(r.recall)],
  ];
  if (rows.length === 1) return { h: 0, opt: {}, figure: { name: names[0], color: PALETTE[colorIndex.get(rows[0].judge)! % PALETTE.length],
    values: [[label, f(rows[0][metric])]], lines: linesOf(rows[0]).filter(([k]) => k !== label) } };
  /** Tooltip HTML for one candidate judge bar. */
  const tipFor = (idx: number) => {
    return `<div style="font-weight:600;margin-bottom:4px">${esc(names[idx])}</div>`
      + linesOf(rows[idx]).map(([k, x]) => `<div style="display:flex;justify-content:space-between;gap:18px"><span style="color:${v.T.muted}">${esc(k)}</span><span style="font-family:${v.T.mono}">${esc(x)}</span></div>`).join("")
      + tipNote(v, "judge_reference_agreement");
  };
  const h = Math.max(320, Math.ceil(26 + 180 + Math.max(...names.map((n) => n.length)) * 6.5));
  const format = uprightFormat("fraction", rows.map((r) => r[metric]!), layout.slot, v.T.mono);
  return {
    h, w: layout.chart, fit: layout,
    opt: {
      ...base(v),
      grid: { left: 8 + layout.lean, right: 8, top: 26, bottom: 0, outerBoundsMode: "auto" },
      xAxis: {
        type: "category", data: names, axisTick: { show: false },
        axisLine: { onZero: false, lineStyle: { color: v.T.rule } },
        axisLabel: { interval: 0, rotate: 70, margin: 10, color: v.T.ink, fontSize: 11.5, overflow: "none" },
      },
      yAxis: {
        type: "value", min: 0, max: 1, interval: 0.25,
        axisLabel: { show: false }, axisLine: { show: false }, axisTick: { show: false },
        splitLine: { lineStyle: { color: v.T.rule, type: "dotted" } },
      },
      tooltip: tooltip(v, { formatter: (p: Params) => tipFor(p.dataIndex) }),
      series: [{
        type: "bar", barWidth: layout.bar,
        emphasis: { itemStyle: { borderColor: v.T.ink, borderWidth: 1.5 } },
        data: rows.map((r, i) => ({
          value: r[metric]!, name: names[i],
          itemStyle: { color: PALETTE[(colorIndex.get(r.judge) ?? 0) % PALETTE.length], borderRadius: [3, 3, 0, 0] },
        })),
        label: {
          show: true, position: "top", distance: 4, color: v.T.ink, fontFamily: v.T.mono, fontSize: 12, fontWeight: 600,
          formatter: (p: Params) => format(p.value as number),
        },
      }],
    },
  };
}
