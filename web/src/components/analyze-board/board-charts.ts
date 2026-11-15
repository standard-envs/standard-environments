import type { CustomSeriesRenderItemAPI, CustomSeriesRenderItemParams } from "echarts";
import type { BoardJudge } from "@/data/analyze-board";
import { allEqual, bad, failedBy, fmt, fp, gapN, meta, pIs, rawP, say, setName, signed, whatWhy, type Model } from "./board-model";
import { alpha, darkest, inkOn, isDark, PALETTE, SECTOR_HUES, SECTOR_SECOND_STEPS, SECTOR_STEP_ORDER, type Theme } from "./board-theme";

/** A chart option; the library's own type is too narrow for custom series callbacks. */
export type Option = Record<string, unknown>;
/** One entry of the key under a chart: a mark its legend does not name, and what that mark means. */
export interface KeyItem { mark: "dashed" | "hollow"; text: string }
/** A built chart: its height in pixels, its option, and anything left off a log axis. */
/** A drawn chart; `missing` lists lineup run groups it has no value for, which the card names, and
    `listed` a long list the card opens from a one-line count, and `w` the least width it needs, which a narrower card scrolls. */
export interface Built { h: number; w?: number; fit?: RowFit; opt: Option; skipped?: { config: string; value: number | null; why: string }[]; missing?: string[]; note?: string; empty?: string; listed?: { summary: string; items: string[] }; key?: KeyItem[] }
/** What every chart reads: the indexed board, the lineup, the theme and the pass line. */
export interface View { m: Model; lineup: string[]; colorOf: (id: string) => string | null; T: Theme; tau: string }

/** Whether run group *id* is in the lineup, which draws it heavier and labelled; colour alone does not say so. */
const hot = (v: View, id: string) => v.lineup.includes(id);

interface Params {
  dataIndex: number; data: unknown; value: unknown; seriesName?: string; seriesType?: string; seriesId?: string;
  marker?: string; axisValue?: string; componentType?: string;
}
type Item = { value: number[]; cfg?: string; task?: string; n?: number; name?: string };
type Row = { config: string; value: number | null | undefined; low?: number | null; high?: number | null; extra?: [string, string][]; note?: string };

const DARK_LABEL = "#10202c";
/** Escape text for tooltip HTML, which ECharts inserts as markup, so a name users choose stays text. */
export const esc = (text: unknown) => String(text ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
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

/** Options every chart shares: animation, text and the tooltip frame. */
function base(v: View): Option {
  return {
    animationDuration: 300, animationDurationUpdate: 300, textStyle: { fontFamily: v.T.font, color: v.T.ink, fontSize: 12 },
    tooltip: {
      trigger: "item", confine: true, backgroundColor: v.T.panel, borderColor: v.T.rule, borderWidth: 1, padding: [8, 10],
      textStyle: { color: v.T.ink, fontSize: 12, fontFamily: v.T.font },
      extraCssText: "box-shadow:0 6px 20px rgba(0,0,0,.25);border-radius:8px;max-width:340px;white-space:normal;",
    },
  };
}
/** The shared tooltip frame with a chart's own settings on top. */
const tooltip = (v: View, extra: Option) => ({ ...(base(v).tooltip as Option), ...extra });
/** A chart that only says why it has nothing to draw. */
const empty = (v: View, text: string, h = 160): Built => {
  const said = say(v.m, text);
  return { h, empty: said, opt: { ...base(v), graphic: { type: "text", left: "center", top: "middle", style: { text: said, fill: v.T.muted, fontSize: 13, fontFamily: v.T.font, width: 520, overflow: "break", align: "center" } } } };
};
/** How many task rows a task chart shows at once; RandomBench's 254 tasks drew a 7,780 px heatmap (2026-11-02). */
const TASK_WINDOW = 30;
/** A slider that pages a long category axis *TASK_WINDOW* rows at a time, or none when it fits. */
const taskSlider = (v: View, rows: number, axis: "x" | "y"): Option[] | undefined => (rows > TASK_WINDOW ? [{
  type: "slider", [`${axis}AxisIndex`]: 0, orient: axis === "y" ? "vertical" : "horizontal", [axis === "y" ? "right" : "bottom"]: 0, [axis === "y" ? "width" : "height"]: 14,
  startValue: 0, endValue: TASK_WINDOW - 1, showDetail: false, borderColor: v.T.rule, fillerColor: alpha(PALETTE[0], 0.12),
  handleStyle: { color: v.T.panel, borderColor: v.T.muted }, textStyle: { color: v.T.muted, fontSize: 10 },
}] : undefined);

/** Rich-text styles for run group names: the run group's own colour swatch, and bold text for the lineup. */
function richNames(v: View): Option {
  const rich: Option = {
    g: { width: 9, height: 9, borderRadius: 2, backgroundColor: v.T.grey }, n: { color: v.T.muted, padding: [0, 0, 0, 6], fontSize: 12 },
    b: { color: v.T.ink, fontWeight: 600, padding: [0, 0, 0, 6], fontSize: 12 },
    // An upright name comes before its swatch, so its gap to the swatch is on its right.
    nu: { color: v.T.muted, padding: [0, 6, 0, 0], fontSize: 12 }, bu: { color: v.T.ink, fontWeight: 600, padding: [0, 6, 0, 0], fontSize: 12 },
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
/** A run group's axis label in `richNames` markup: its own colour swatch, bold when it is in the lineup. *upward* puts
    the swatch after the name, for a name turned to read up so that every swatch sits at the axis. */
function nameMarkup(v: View, id: string | undefined, upward = false): string {
  if (!id) return "";
  const k = PALETTE.indexOf(v.colorOf(id) ?? ""), swatch = k < 0 ? "{g|}" : `{s${k}|}`, style = hot(v, id) ? "b" : "n";
  return upward ? `{${style}u|${v.m.label[id]}}${swatch}` : `${swatch}{${style}|${v.m.label[id]}}`;
}

/** The what/why note under a tooltip. */
export function tipNote(v: View, key: string | undefined): string {
  if (!key) return "";
  const w = whatWhy(v.m, key);
  return `<div style="margin-top:8px;padding-top:6px;border-top:1px solid ${v.T.rule};color:${v.T.muted};font-size:11.5px;line-height:1.45;white-space:normal">${w.what ? `<b style="color:${v.T.ink}">What:</b> ${esc(w.what)}<br>` : ""}${w.why ? `<b style="color:${v.T.ink}">Why:</b> ${esc(w.why)}` : ""}</div>`;
}
/** Tooltip HTML for one run group: name, harness, the given lines, and the measure's note. */
function tip(v: View, id: string, lines: [string, string][], key?: string): string {
  const c = v.m.cfg[id];
  return `<div style="font-weight:600;margin-bottom:2px">${esc(v.m.label[id])}</div><div style="color:${v.T.muted};font-size:11.5px;margin-bottom:6px">${esc(`${c.harness} ${c.harness_version ?? ""}${coverage(v, id)}`)}</div>`
    + lines.map(([k, x]) => `<div style="display:flex;justify-content:space-between;gap:18px"><span style="color:${v.T.muted}">${esc(k)}</span><span style="font-family:${v.T.mono}">${esc(x)}</span></div>`).join("") + tipNote(v, key);
}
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
      formatter: (n: number) => (x.fmt ? x.fmt(n) : PLAIN_TICKS.has(u) ? tick(n) : u === "seconds" ? timeTick(n) : fmt(u, n)) },
    splitLine: { lineStyle: { color: v.T.rule } }, axisLine: { show: false }, axisTick: { show: false }, splitNumber: x.splitNumber,
    name: x.name, nameLocation: x.nameEnd ? "end" : "middle", nameGap: x.nameEnd ? 10 : (x.nameGap ?? 28),
    nameTextStyle: { color: v.T.muted, fontSize: 11.5, align: x.nameEnd ? "left" : "center" },
  };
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
/** The median of *xs*, or null when there are none. */
const median = (xs: number[]) => {
  if (!xs.length) return null;
  const s = [...xs].sort((a, b) => a - b), k = s.length >> 1;
  return s.length % 2 ? s[k] : (s[k - 1] + s[k]) / 2;
};

/** A fraction's interval end held to 0 to 1, as the board shows it; a missing end stays missing. */
const held = (n: number | null | undefined) => (bad(n) ? n : Math.min(1, Math.max(0, n)));

/** The composition card's row height, its bars' chart and its ring's largest size: a layout size that limits no data,
    keeping the card on one 1440x900 screen with the lineup collapsed. */
const UPRIGHT_HEIGHT = 472;
/** The ring's least size beside the bars: a layout size that limits no data. */
const RING_MIN = 320;
/** The least ring the names' lean may leave beside the bars: a layout size that limits no data. The Axis labels' text needs
    a 270 px ring to stay inside the hole (measured on RandomBench, 2026-11-14), so 280 keeps them clear of the slices. */
const RING_FLOOR = 280;
/** The gap between the ring and the bars beside it, in pixels. */
export const ROW_GAP = 40;
/** A run group's slot under upright bars, least and most: layout sizes that limit no data, since past the least the bars
    scroll sideways in their own frame. */
// Review finding (a canvas per run group grows past canvas limits at about a thousand) does not hold: no board has
// come near it, Code rule 12 allows no cap or window without a measured incident, and the ranked charts grow per run group
// the same way (46 px a row).
const SLOT_MIN = 40, SLOT_MAX = 64;
/** The upright plot's left and right sides together, in pixels. */
const BARS_PAD = 16;
/** The upright plot's least height under the means, in pixels: a layout size that limits no data, since a longer name
    makes the chart taller instead. */
const PLOT_MIN = 200;
/** How far each upright name leans off vertical, in degrees: it reads up and a little to the right, ending at its swatch. */
const NAME_LEAN = 20;
/** About the px one character of a 12 px upright name takes, the px its gap and swatch add, and its line's px across. */
const NAME_CHAR = 7, NAME_PAD = 6 + 9, NAME_LINE = 14;
/** The px between the axis and the row of swatches. */
const NAME_MARGIN = 10;
/** How far a leaning name of *chars* characters reaches left of its tick and down from its swatch, in pixels. */
function nameReach(chars: number) {
  const lean = (NAME_LEAN * Math.PI) / 180, len = chars * NAME_CHAR + NAME_PAD;
  return { left: Math.sin(lean) * len + Math.cos(lean) * NAME_LINE / 2, down: Math.cos(lean) * len + Math.sin(lean) * NAME_LINE / 2 };
}

/** How the composition card's row is laid out: ring beside the bars or over them, each slot's bar and gap, the px the names
    lean past the bars' left side, the bars' chart and frame widths, the ring's size, and whether the bars scroll. */
export interface RowFit { beside: boolean; slot: number; bar: number; gap: number; lean: number; chart: number; bars: number; ring: number; scrolls: boolean }
/** The row for *n* bars named *chars* long in *width* px: the bars as wide as they need at the right edge, a ring (when *ringed*) left of
    them once the row holds twice its least size and the gap, else stacked, as it is when the names' lean leaves the ring under `RING_FLOOR`. */
export function rowFit(n: number, width: number, ringed = true, chars: number[] = []): RowFit {
  const side = place(n, width, ringed, chars, ringed && width >= 2 * RING_MIN + ROW_GAP);
  // The names' lean comes out of the ring's room beside the bars; once it would take the ring under its floor, the row stacks.
  // Review finding (a hard switch at the floor wants hysteresis) does not hold: the layout is a function of the row's width
  // and names alone, so a board always lays out the same way; hysteresis would make it depend on what was drawn before.
  return side.beside && side.ring < RING_FLOOR ? place(n, width, ringed, chars, false) : side;
}
/** The row for *n* bars named *chars* long in *width* px, with the ring *beside* them or over them. */
function place(n: number, width: number, ringed: boolean, chars: number[], beside: boolean): RowFit {
  const room = beside ? width - RING_MIN - ROW_GAP : width;
  const slot = n ? Math.min(SLOT_MAX, Math.max(SLOT_MIN, Math.floor((room - BARS_PAD) / n))) : SLOT_MAX;
  // A leaning name reaches left of its tick; what the first names reach past the plot's side widens the bars, beside a ring
  // out of the ring's room rather than out of the slots.
  const lean = Math.max(0, Math.ceil(Math.max(0, ...chars.map((c, i) => nameReach(c).left - slot * (i + 0.5))) - BARS_PAD / 2));
  const bar = Math.round(slot * 0.75), chart = n ? n * slot + BARS_PAD + lean : 0, bars = Math.min(chart, beside ? room + lean : room);
  const ring = !ringed ? 0 : Math.min(UPRIGHT_HEIGHT, beside && bars ? width - ROW_GAP - bars : width);
  return { beside, slot, bar, gap: slot - bar, lean, chart, bars, ring, scrolls: chart > bars };
}

/** One value per run group: bars on a linear scale, dots on a log scale or with intervals. *upright* stands the bars up at
    the fit it gives for their count, best first, each whole name hanging under its bar; dots stay as they are. */
export function ranked(v: View, input: Row[], key: string, o: { log?: boolean; unit?: string; dir?: string; ci?: boolean; label?: string; max?: number; upright?: (n: number, chars: number[]) => RowFit } = {}): Built {
  const unit = o.unit ?? unitOf(v, key);
  const rows = sortBest(input.filter((r) => !bad(r.value) && (!o.log || r.value! > 0)), o.dir ?? meta(v.m, key).direction, (r) => r.value!);
  // A recorded zero (a self-hosted $0) has no place on a log axis; the card names it instead.
  const skipped = o.log ? input.filter((r) => !bad(r.value) && r.value! <= 0).map((r) => ({ config: r.config, value: r.value!, why: unit === "usd" ? "$0, self-hosted" : fmt(unit, r.value) })) : [];
  const ids = rows.map((r) => r.config);
  const missing = v.lineup.filter((id) => !ids.includes(id) && !skipped.some((s) => s.config === id));
  if (!rows.length) return { ...empty(v, skipped.length ? "Every recorded value is zero, which a log axis cannot draw" : "No values recorded for these run groups"), skipped, missing };
  /** A value in the ranking's unit. */
  const fv = (n: number | null | undefined) => fmt(unit, n);
  // A mean of 0-1 values stays in 0-1: a fraction or reward measure (unit "reward" covers counts)
  // whose stored and drawn values all lie there. The registry carries no range for a grader's
  // dimension, so the values decide; on 2026-10-27 no count on any of production's 8 boards held
  // only 0-1 values, and every score did.
  const bounded = ["fraction", "reward"].includes(unit) && v.m.floor(key) >= 0 && v.m.peak(key) <= 1
    && rows.every((r) => r.value! >= 0 && r.value! <= 1);
  /** An interval end as shown: a bounded measure's whisker, printed interval and tooltip stop at 0 and 1. */
  const end = (n: number | null | undefined) => (bounded ? held(n) : n);
  /** A row's tooltip: its value, its interval when drawn, and any extra lines. */
  const tipFor = (r: Row) => tip(v, r.config, [[o.label ?? whatWhy(v.m, key).label, fv(r.value)],
    ...(o.ci && !bad(r.low) ? [["95% interval", `${fv(end(r.low))} to ${fv(end(r.high))}`] as [string, string]] : []), ...(r.extra ?? [])], key);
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
  if (o.log || o.ci) series.push({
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
  if (o.upright && !o.log && !o.ci) {
    const [bars] = series as { label: Option; data: { value: number; itemStyle: Option }[] }[];
    // A negative bar hangs below the line with its lower corners rounded and its value under it.
    bars.data = bars.data.map((d) => ({ ...d, itemStyle: { ...d.itemStyle, borderRadius: d.value < 0 ? [0, 0, 3, 3] : [3, 3, 0, 0] },
      ...(d.value < 0 ? { label: { position: "bottom" } } : {}) }));
    const chars = ids.map((id) => v.m.label[id].length), fit = o.upright(ids.length, chars);
    // The row's height, or taller when the longest name would leave the plot under its least height.
    const names = NAME_MARGIN + nameReach(Math.max(0, ...chars)).down;
    return { h: Math.max(UPRIGHT_HEIGHT, Math.ceil(26 + PLOT_MIN + names)), w: fit.chart, fit, skipped, missing, opt: { ...base(v),
      // The plot starts past the names' lean, and the names stay inside the canvas: the bottom gives way to them.
      grid: { left: BARS_PAD / 2 + fit.lean, right: BARS_PAD / 2, top: 26, bottom: 0, outerBoundsMode: "auto" },
      // Leaning to read up, every name ends at its swatch, so the swatches make one row under the axis.
      xAxis: { type: "category", data: ids.map((id) => v.m.label[id]), triggerEvent: true, ...groupNames(v), axisTick: { show: false }, axisLine: { lineStyle: { color: v.T.rule } },
        axisLabel: { interval: 0, rotate: 90 - NAME_LEAN, margin: NAME_MARGIN, overflow: "none", formatter: (name: string) => nameMarkup(v, v.m.byLabel[name], true), rich: richNames(v) } },
      // A 0 to 1 measure keeps its axis at 0 to 1 with a line every 0.25; any other leaves both ends to the chart.
      yAxis: { type: "value", min: bounded ? 0 : undefined, max: bounded ? 1 : undefined, interval: bounded ? 0.25 : undefined,
        axisLabel: { show: false }, axisLine: { show: false }, axisTick: { show: false }, splitLine: { lineStyle: { color: v.T.rule, type: "dotted" } } },
      // Unscrolled bars sit in a frame as narrow as they are, so their card takes its own width: beside the ring, against the
      // card's right edge, it opens left over the ring's side; stacked and centred in the row, it centres on the bars.
      tooltip: tooltip(v, { formatter: (p: Params) => tipFor(rows[p.dataIndex]), ...(fit.scrolls ? {} : { confine: false, extraCssText: `${(base(v).tooltip as Option).extraCssText}width:max-content;`,
        position: (pt: number[], _p: unknown, _d: unknown, _r: unknown, size: { contentSize: number[]; viewSize: number[] }) =>
          [fit.beside ? pt[0] - size.contentSize[0] - 12 : (size.viewSize[0] - size.contentSize[0]) / 2, pt[1] - size.contentSize[1] / 2] }) }),
      series: [{ ...bars, barWidth: fit.bar,
        label: { ...bars.label, position: "top", distance: 4, fontSize: 12, fontWeight: 600 } }] } };
  }
  const right = o.log || o.ci ? rightValues(v, rows.map((r) => fv(r.value) + (o.ci && !bad(r.low) ? `   ${fv(end(r.low))}–${fv(end(r.high))}` : "") + (r.note ? ` · ${r.note}` : ""))) : null;
  // A fraction starts at zero unless a value or interval drawn falls below it (an ICC can).
  const below = rows.some((r) => r.value! < 0 || (o.ci && (end(r.low) ?? 0) < 0));
  return { h: rowsHeight(ids.length), skipped, missing, opt: { ...base(v),
    // A bar's label sits past its end, outside what containLabel measures: 11 px mono is about 6.7 px a character.
    grid: { left: 18, right: right ? 8 : Math.max(40, Math.ceil(Math.max(0, ...rows.map((r) => (fv(r.value) + (r.note ? ` · ${r.note}` : "")).length)) * 6.7) + 8), top: 8, bottom: 28, containLabel: true },
    xAxis: valueAxis(v, unit, { log: o.log, unit, min: o.log || below ? undefined : ["fraction", "percent"].includes(unit) ? 0 : undefined, max: o.max }),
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
/** A stored metric's value per run group (by the registry's aggregate), with the t interval of a mean at five
    or more tasks; a value measured on fewer than every task prints how many beside it. */
export const metricRows = (v: View, key: string, scope: string): Row[] => scopeIds(v, scope).flatMap((id) => {
  const r = v.m.row(key, id);
  return r ? [{ config: id, value: r.value, low: r.n >= 5 ? r.ci_low : null, high: r.n >= 5 ? r.ci_high : null,
    note: shortOf(v, id, r.n),
    extra: [["Tasks", String(r.n)], ["Trials", String(r.attempts)]] as [string, string][] }] : [];
});

/** What a usage card shows on a board stored before its current usage totals, until its rebuild adds them. */
export const REBUILDING = "This board was stored before its current usage totals; it is being rebuilt with them.";

/** Each run group's usage for one round, its task means summed, ranked on a log axis with the tasks it summed on hover. */
export function roundTotals(v: View, key: string, scope: string): Built {
  const usage = v.m.d.usage;
  if (!usage) return empty(v, REBUILDING);
  const rows = scopeIds(v, scope).flatMap((id) => {
    const r = usage.rounds.find((x) => x.config === id && x.key === key), of = v.m.cfg[id].task_count;
    return r ? [{ config: id, value: r.total, extra: [["Tasks summed", `${r.tasks} of ${of}`]] as [string, string][] }] : [];
  });
  return ranked(v, rows, key, { log: true, unit: key === "cost_usd" ? "usd" : "tokens", dir: v.m.reg[key]?.direction ?? "lower", label: `${whatWhy(v.m, key).label}, one round` });
}

/** Each run group's retried attempts' usage for one round, which Per round leaves out, ranked on a linear axis. */
export function retriedTotals(v: View, key: string, scope: string): Built {
  const usage = v.m.d.usage;
  if (!usage) return empty(v, REBUILDING);
  const unit = key === "cost_usd" ? "usd" : "tokens";
  const rows = scopeIds(v, scope).flatMap((id) => {
    const r = usage.rounds.find((x) => x.config === id && x.key === key);
    if (!r) return [];
    const lost = r.retried ?? 0, n = r.retried_tasks ?? 0;
    return [{ config: id, value: lost, note: n ? `${n} task${n === 1 ? "" : "s"}` : undefined,
      extra: [["Tasks with a retry", `${n} of ${r.tasks}`], ["Per round, without them", fmt(unit, r.total)],
        ["Added to it", r.total > 0 ? `${((100 * lost) / r.total).toFixed(1)}%` : "-"]] as [string, string][] }];
  });
  return ranked(v, rows, key, { unit, dir: "lower", label: `${whatWhy(v.m, key).label}, retried attempts, one round` });
}

/** Every metric by task: one line per lineup run group over the field's band, tasks by field median or else the
    lineup's own median; a lone run group runs by its own values, its unmeasured tasks last. */
export function linesByTask(v: View, key: string): Built {
  // The field's bands share the axis, so their span counts as the lines' does.
  const bands = v.m.d.task_field.filter((r) => r.key === key).flatMap((r) => [r.lo, r.hi]);
  const log = logScale(v, key, [...v.lineup.flatMap((id) => v.m.cells(key, id).map((c) => c.mean)), ...bands]), unit = unitOf(v, key);
  const tasks = v.m.tasks.filter((t) => v.m.taskField(key, t) || v.m.ids.some((id) => v.m.cell(key, id, t)));
  if (!tasks.length) return { ...empty(v, "No values recorded for this metric", 200), missing: v.lineup };
  if (!v.lineup.length) return empty(v, "Add a run group to see it task by task", 300);
  /** The field's stored spread on task *t* for this metric. */
  const field = (t: string) => v.m.taskField(key, t);
  /** A value the chart can draw: none when missing, or not positive on a log axis. */
  const fin = (n: number | null | undefined) => (bad(n) ? null : log && n <= 0 ? null : n);
  // Recorded zeros a log axis cannot draw are named under the chart, as the rankings do.
  const skipped = log ? v.lineup.flatMap((id) => {
    const zeros = tasks.filter((t) => { const x = v.m.cell(key, id, t)?.mean; return !bad(x) && x <= 0; }).length;
    return zeros ? [{ config: id, value: 0, why: `${fmt(unit, 0)} on ${zeros} task${zeros === 1 ? "" : "s"}` }] : [];
  }) : [];
  const missing = v.lineup.filter((id) => tasks.every((t) => bad(v.m.cell(key, id, t)?.mean)));
  if (missing.length === v.lineup.length) return empty(v, `No value recorded for ${missing.map((id) => v.m.label[id]).join(", ")} on this measure`, 300);
  const only = one(v) ? v.lineup[0] : null;
  /** The median of the lineup's own values on task *t*, which orders the tasks where no field is stored. */
  const own = (t: string) => median(v.lineup.flatMap((id) => { const x = v.m.cell(key, id, t)?.mean; return bad(x) ? [] : [x]; }));
  /** Where task *t* sits: the field's median where the compared set stores one, else the lineup's own median. */
  const at = (t: string) => field(t)?.median ?? own(t);
  // Name order zigzags across hundreds of tasks; a task neither the field nor the lineup measured draws nothing.
  const drawn = tasks.filter((t) => !bad(at(t)));
  const order = only && drawn.some(field) ? drawn.sort((a, b) => (v.m.cell(key, only, a)?.mean ?? Infinity) - (v.m.cell(key, only, b)?.mean ?? Infinity))
    : drawn.sort((a, b) => at(a)! - at(b)!);
  /** The field's band on each task, from *lo* to *hi* of its stored spread. */
  const band = (lo: "lo" | "q1", hi: "hi" | "q3", fill: string): Option => ({
    type: "custom", silent: true, z: 1, encode: { x: [0, 3], y: [1, 2, 4, 5] },
    data: order.slice(0, -1).map((t, i) => [i, fin(field(t)?.[lo]), fin(field(t)?.[hi]), i + 1, fin(field(order[i + 1])?.[lo]), fin(field(order[i + 1])?.[hi])]),
    renderItem: (_p: CustomSeriesRenderItemParams, api: CustomSeriesRenderItemAPI) => {
      if ([1, 2, 4, 5].some((k) => bad(api.value(k) as number))) return null;
      const pts = [api.coord([api.value(0), api.value(1)]), api.coord([api.value(3), api.value(4)]), api.coord([api.value(3), api.value(5)]), api.coord([api.value(0), api.value(2)])];
      return { type: "polygon", shape: { points: pts }, style: { fill } };
    },
  });
  const many = v.lineup.length > 8, zoom = order.length > 12;
  /** A line's legend entry: its name, then its stored median and, only when short, how many of its tasks it measured. */
  const entry = (id: string) => {
    const r = v.m.row(key, id), ran = v.m.cfg[id].tasks;
    const detail = [r && !bad(r.median) ? `median ${fmt(unit, r.median)}` : null, r && r.n < ran ? `${r.n}/${ran} measured` : null].filter(Boolean).join(" · ");
    return detail ? `{name|${v.m.label[id]}}\n{detail|${detail}}` : `{name|${v.m.label[id]}}`;
  };
  const series = [band("lo", "hi", alpha(v.T.muted, 0.12)), band("q1", "q3", alpha(v.T.muted, 0.18)),
    { type: "line", name: "Field median", z: 2, silent: true, symbol: "none", lineStyle: { color: v.T.muted, width: 1.2, type: [4, 4] }, data: order.map((t) => fin(field(t)?.median)) },
    ...v.lineup.map((id) => ({
      type: "line", id, name: v.m.label[id], z: 3, connectNulls: false, symbol: "circle", symbolSize: many ? 4 : 7,
      data: order.map((t) => fin(v.m.cell(key, id, t)?.mean)), itemStyle: { color: v.colorOf(id) }, lineStyle: { color: v.colorOf(id), width: many ? 1.6 : 2.4 },
      emphasis: { focus: "series", lineStyle: { width: 3.6 } }, blur: { lineStyle: { opacity: 0.12 }, itemStyle: { opacity: 0.12 } },
    }))];
  return { h: 380, skipped, missing, opt: { ...base(v),
    grid: { left: 18, right: 190, top: 18, bottom: zoom ? 64 : 34, containLabel: true },
    // Names sit in a legend in the grid's 190px right margin: an end label lands at a line's last task, mid-plot
    // for a run group that ran only some, and collides with its neighbours there.
    legend: { type: "scroll", orient: "vertical", right: 0, top: 18, bottom: zoom ? 64 : 34, icon: "roundRect", itemWidth: 10, itemHeight: 10,
      data: v.lineup.map((id) => v.m.label[id]), formatter: (name: string) => entry(v.m.byLabel[name]),
      textStyle: { width: 160, overflow: "truncate", rich: { name: { color: v.T.ink, fontSize: 11, fontWeight: 600 }, detail: { color: v.T.muted, fontSize: 10.5, fontFamily: v.T.mono } } },
      pageTextStyle: { color: v.T.muted } },
    // Task names lie flat and are cut, so the plot keeps its height; ones that would overlap
    // hide until the zoom window leaves them room, and the tooltip names the task uncut.
    xAxis: { type: "category", boundaryGap: false, data: order.map(v.m.taskShort), axisLabel: { color: v.T.muted, fontFamily: v.T.mono, fontSize: 11, rotate: 0, width: 88, overflow: "truncate", hideOverlap: true },
      axisLine: { lineStyle: { color: v.T.rule } }, axisTick: { show: false }, axisPointer: { type: "line", lineStyle: { color: v.T.muted, type: [3, 3] } } },
    // Review finding (PR 1175, by-task axis clips negative values) does not apply: rewards
    // here run from 0 to 1, so the axis starts at 0.
    yAxis: valueAxis(v, unit, { log, min: log ? undefined : 0, max: unit === "fraction" && (v.m.metricField(key)?.hi ?? 0) <= 1 ? 1 : undefined }),
    dataZoom: zoom ? [{ type: "inside", xAxisIndex: 0 }, { type: "slider", xAxisIndex: 0, height: 16, bottom: 8, borderColor: v.T.rule, fillerColor: alpha(PALETTE[0], 0.12),
      handleStyle: { color: v.T.panel, borderColor: v.T.muted }, textStyle: { color: v.T.muted, fontSize: 10 } }] : undefined,
    tooltip: tooltip(v, { trigger: "axis", formatter: (ps: Params[]) => {
      const t = order[ps[0].dataIndex], f = field(t);
      const lines = ps.filter((p) => p.seriesType === "line" && p.seriesName !== "Field median" && !bad(p.value as number)).sort((a, b) => (b.value as number) - (a.value as number));
      return `<div style="font-weight:600;font-family:${v.T.mono}">${esc(v.m.taskName(t))}</div><div style="color:${v.T.muted};font-size:11.5px;margin-bottom:6px">${esc(whatWhy(v.m, key).label)}</div>`
        + lines.map((p) => `<div style="display:flex;justify-content:space-between;gap:18px"><span>${p.marker}${esc(p.seriesName)}</span><span style="font-family:${v.T.mono}">${fmt(unit, p.value as number)}</span></div>`).join("")
        + (f ? `<div style="display:flex;justify-content:space-between;gap:18px;color:${v.T.muted}"><span>Field median · range</span><span style="font-family:${v.T.mono}">${fmt(unit, f.median)} · ${fmt(unit, f.lo)}–${fmt(unit, f.hi)}</span></div>` : "") + tipNote(v, key);
    } }),
    series } };
}

/** Distribution across tasks: a box for the middle half, whiskers to the extremes, a dot per task. */
export function spread(v: View, key: string, scope: string): Built {
  const unit = unitOf(v, key);
  const rows = sortBest(scopeIds(v, scope).flatMap((id) => v.m.row(key, id) ?? []), meta(v.m, key).direction, (r) => r.median ?? 0);
  const ids = rows.map((r) => r.config), missing = v.lineup.filter((id) => !ids.includes(id));
  if (!rows.length) return { ...empty(v, "No values recorded for these run groups"), missing };
  const dots = ids.flatMap((id, i) => v.m.cells(key, id).map((c) => ({ value: [c.mean, i], cfg: id, name: v.m.label[id], task: c.task, itemStyle: { color: v.colorOf(id) ?? v.T.dot, opacity: 0.85 } })));
  // Skewed times draw on a log axis, which only a set with no zero can.
  const log = logScale(v, key, dots.map((d) => d.value[0])) && dots.every((d) => d.value[0] > 0);
  return { h: rowsHeight(ids.length), missing, opt: { ...base(v),
    grid: { left: 18, right: 24, top: 8, bottom: 30, containLabel: true },
    xAxis: valueAxis(v, unit, log ? { log } : { min: 0, max: unit === "fraction" ? 1 : undefined }), yAxis: configAxis(v, ids),
    tooltip: tooltip(v, { formatter: (p: Params) => {
      if (p.seriesType === "boxplot") {
        const r = rows[p.dataIndex];
        return tip(v, r.config, [["Highest task", fmt(unit, r.hi)], ["Upper quartile", fmt(unit, r.q3)], ["Median", fmt(unit, r.median)], ["Lower quartile", fmt(unit, r.q1)], ["Lowest task", fmt(unit, r.lo)]], key);
      }
      const d = item(p);
      return tip(v, d.cfg!, [["Task", v.m.taskName(d.task!)], [whatWhy(v.m, key).label, fmt(unit, d.value[0])]], key);
    } }),
    series: [
      { type: "boxplot", layout: "horizontal", boxWidth: [8, 16], data: rows.map((r) => ({ value: [r.lo, r.q1, r.median, r.q3, r.hi], name: v.m.label[r.config], cfg: r.config,
        itemStyle: { color: alpha(v.colorOf(r.config) ?? v.T.muted, hot(v, r.config) ? 0.25 : 0.14), borderColor: v.colorOf(r.config) ?? v.T.dot, borderWidth: hot(v, r.config) ? 1.8 : 1.2 } })) },
      { type: "scatter", z: 4, symbolSize: 5, data: dots },
    ] } };
}

/** One segment of a stacked bar: a stored metric, or values a caller supplies. */
export interface Part { key: string; label: string; color: string; get?: (id: string) => number | null }
/** Parts of a whole per run group; `share` draws each part as its share of the row's total, which prints at the bar's end. `after` is a span that follows the whole, outside it: named at the bar's end and in its tooltip, never in the shares. */
export function stacked(v: View, parts: Part[], o: { scope: string; sortKey?: string; unit: string; infoKey?: string; share?: boolean; after?: Part }): Built {
  /** A part's value for run group *id*: its own getter's, else the stored metric's. */
  const val = (p: Part, id: string) => (p.get ? p.get(id) : v.m.row(p.key, id)?.value ?? null);
  /** Run group *id*'s total over the parts it has a value for. */
  const total = (id: string) => parts.reduce((s, p) => s + (val(p, id) ?? 0), 0);
  const ids = scopeIds(v, o.scope).filter((id) => parts.some((p) => !bad(val(p, id))) && (!o.share || total(id) > 0));
  if (o.sortKey) ids.sort((a, b) => (v.m.row(o.sortKey!, b)?.value ?? -1) - (v.m.row(o.sortKey!, a)?.value ?? -1));
  const missing = v.lineup.filter((id) => !ids.includes(id));
  if (!ids.length) return { ...empty(v, "No values recorded for these run groups"), missing };
  /** The last part run group *id* has a value for, whose end carries the total in share mode. */
  const last = (id: string) => parts.reduce((k, p, j) => (bad(val(p, id)) ? k : j), -1);
  /** Run group *id*'s span after the whole, as printed, or empty. */
  const later = (id: string) => (o.after && !bad(val(o.after, id)) ? fmt(o.unit, val(o.after, id)) : "");
  /** A share as a whole percent. */
  const pct = (x: number) => `${Math.round(x * 100)}%`;
  // Medians do not add up to a median total, so a sum of median parts is named for what it is.
  const sumName = parts.some((p) => !p.get && v.m.reg[p.key]?.config_aggregate === "median") ? "Sum of medians" : "Total";
  // A part a run group did not record is unknown, not zero, and one measured on fewer tasks is another sample; both are named.
  const gaps = new Map<string, string[]>(), short = new Map<string, string[]>();
  for (const id of o.share ? ids : []) {
    const lacks = parts.filter((p) => bad(val(p, id))).map((p) => p.label).join(" and ");
    if (lacks) gaps.set(lacks, [...(gaps.get(lacks) ?? []), v.m.label[id]]);
    const tasks = parts.flatMap((p) => { const n = p.get || bad(val(p, id)) ? undefined : v.m.row(p.key, id)?.n; return n === undefined ? [] : [[p.label, n] as const]; });
    const most = Math.max(0, ...tasks.map(([, n]) => n));
    for (const [part, n] of tasks) if (n < most) short.set(part, [...(short.get(part) ?? []), `${v.m.label[id]} (${n} of ${most} tasks)`]);
  }
  /** Each part and the run groups it applies to, as a note lists them. */
  const listed = (by: Map<string, string[]>) => [...by].map(([part, names]) => `${part} for ${names.join(", ")}`).join("; ");
  const note = [gaps.size ? `Not recorded, so these bars share out the other parts: ${listed(gaps)}.` : "",
    short.size ? `Measured on fewer tasks than the other parts, so its share mixes samples: ${listed(short)}.` : ""].filter(Boolean).join(" ");
  /** The label after a share bar: its total, then the grading that followed the run. */
  const endLabel = (id: string) => fmt(o.unit, total(id)) + (later(id) ? `  then ${later(id)} grading` : "");
  // The margin holds the longest end label: a fixed 150 px cut "10.6 min  then 75 s grading" (2026-11-03).
  const right = o.share ? Math.max(0, ...ids.map((id) => endLabel(id).length)) * CHAR_PX + 16 : 30;
  return { h: rowsHeight(ids.length) + 20, missing, note: note || undefined, opt: { ...base(v),
    grid: { left: 18, right, top: 34, bottom: 28, containLabel: true },
    legend: { top: 0, left: 0, itemWidth: 10, itemHeight: 10, icon: "roundRect", textStyle: { color: v.T.ink, fontSize: 12 } },
    // Quarter steps end on 100%; four automatic splits put 90% against it.
    xAxis: o.share ? { ...valueAxis(v, "fraction", { min: 0, max: 1, fmt: pct }), interval: 0.25 } : valueAxis(v, o.unit, { min: 0, max: o.unit === "fraction" ? 1 : undefined, splitNumber: 4 }),
    yAxis: configAxis(v, ids),
    tooltip: tooltip(v, { trigger: "axis", axisPointer: { type: "shadow", shadowStyle: { color: alpha(v.T.muted, 0.08) } },
      formatter: (ps: Params[]) => {
        const id = v.m.byLabel[ps[0].axisValue!];
        if (!o.share) return tip(v, id, ps.map((p) => [p.seriesName!, fmt(o.unit, p.value as number)]), o.infoKey);
        return tip(v, id, [...ps.map((p): [string, string] => [p.seriesName!, bad(p.value as number) ? "not recorded"
          : `${fmt(o.unit, val(parts.find((x) => x.label === p.seriesName)!, id))} · ${pct(p.value as number)}`]), [sumName, fmt(o.unit, total(id))], ...(later(id) ? [[`${o.after!.label} (after the run)`, later(id)] as [string, string]] : [])], o.infoKey);
      } }),
    series: parts.map((p, j) => ({
      type: "bar", stack: "s", name: p.label, barWidth: "62%", itemStyle: { color: p.color }, emphasis: { focus: "series" },
      data: ids.map((id) => { const x = val(p, id);
        return { value: o.share && !bad(x) ? x / total(id) : x, name: v.m.label[id], cfg: id, itemStyle: { opacity: hot(v, id) || !v.lineup.length ? 1 : 0.42, borderRadius: j === parts.length - 1 ? [0, 3, 3, 0] : 0 } }; }),
      label: o.share ? { show: true, position: "right", color: v.T.ink, fontFamily: v.T.mono, fontSize: 11,
        formatter: (q: Params) => (last(ids[q.dataIndex]) === j ? endLabel(ids[q.dataIndex]) : "") } : undefined,
    })) } };
}

/** Reward against a cost on a log axis, with the frontier of run groups nothing beats. */
export function frontierScatter(v: View, field: "cost" | "wall", flag: "cost_frontier" | "time_frontier", o: { scope: string; unit: string; xName: string }): Built {
  const all = scopeIds(v, o.scope).flatMap((id) => v.m.frontier(id) ?? []);
  const rows = all.filter((r) => (r[field] ?? 0) > 0 && !bad(r.reward));
  // Review finding (PR 1175, a zero wall time labelled "$0, self-hosted") does not apply: no stored
  // frontier row has a zero wall time (2026-10-26), so a zero here is a $0 cost.
  const skipped = all.filter((r) => !((r[field] ?? 0) > 0)).map((r) => ({ config: r.config, value: r[field],
    why: bad(r[field]) ? "no value" : "$0, self-hosted" }));
  const missing = v.lineup.filter((id) => !rows.some((r) => r.config === id) && !skipped.some((s) => s.config === id));
  // A ranked group a log axis cannot place (a self-hosted $0 cost) is in the list above this note, so the note points there.
  const offAxis = all.some((r) => r[flag] && !rows.includes(r)) ? "A run group on the frontier is listed above as not on the log axis, which needs a value above zero." : undefined;
  if (!rows.length) return { ...empty(v, all.length ? "No run group here has a value above zero, which a log axis needs"
    : o.scope === "lineup" ? "Add a run group to compare it" : "No values recorded for these run groups"), skipped, missing, note: offAxis };
  const front = rows.filter((r) => r[flag]).sort((a, b) => a[field]! - b[field]!);
  // The key under the chart names the dashed step and a hollow dot, which the legend does not (principal, 2026-11-06).
  const [both, step] = field === "cost" ? ["cost", "costs more"] : ["waiting time", "waits longer"];
  const key: KeyItem[] = [
    // One frontier point draws no line (`symbol: "none"`), so the dashed entry waits for a step.
    ...(front.length > 1 ? [{ mark: "dashed" as const, text: `Frontier: the complete run groups nothing beats on both ${both} and reward; each step right ${step} and scores higher.` }] : []),
    ...(rows.some((r) => !v.m.cfg[r.config].complete) ? [{ mark: "hollow" as const, text: "Hollow: covered fewer tasks, so not ranked on the frontier." }] : [])];
  // Only complete run groups are ranked (2026-11-06): with none in scope there is no step, and the chart says why.
  const note = offAxis ?? (front.length || all.some((r) => v.m.cfg[r.config].complete) ? undefined
    : o.scope === "lineup" ? "No frontier: no complete run group in the lineup to rank." : "No frontier yet: no complete run group to rank.");
  /** Run group *id*'s stored reward row. */
  const rw = (id: string) => v.m.row("reward", id);
  const series: Option[] = rows.map((r) => ({
    // A label layout is a series option; on the chart option ECharts ignores it, and names overlapped.
    // Every point is named; only a name outside the lineup and off the frontier gives way where names collide.
    labelLayout: { hideOverlap: !(hot(v, r.config) || r[flag]), moveOverlap: "shiftY", dy: -11 },
    type: "scatter", id: r.config, name: v.m.label[r.config], z: 3, symbol: v.m.cfg[r.config].complete ? "circle" : "emptyCircle", symbolSize: hot(v, r.config) ? 13 : 9,
    itemStyle: { color: v.colorOf(r.config) ?? v.T.dot, borderColor: v.T.panel, borderWidth: 1.4 }, emphasis: { scale: 1.4, itemStyle: { borderColor: v.T.ink } },
    // The layout's `dy` lifts a name above its point's frontier step, overriding a label's own offset; a
    // panel-coloured backing keeps the dashed line out of the text.
    label: { show: true, position: "right", distance: 6, fontSize: hot(v, r.config) ? 11.5 : 10.5, fontWeight: hot(v, r.config) ? 600 : 400,
      color: hot(v, r.config) ? v.T.ink : v.T.muted, backgroundColor: v.T.panel, padding: [1, 3], borderRadius: 2,
      // ECharts judges overlap on a fixed width's box, so a short name given one hid its neighbour.
      ...(v.m.label[r.config].length * CHAR_PX > NAME_WIDTH ? { width: NAME_WIDTH, overflow: "truncate" } : {}), formatter: () => v.m.label[r.config] },
    data: [{ value: [r[field], r.reward], name: v.m.label[r.config], cfg: r.config }],
  }));
  series.unshift({
    type: "custom", silent: true, z: 1, encode: { x: 0, y: [1, 2] },
    // Review finding (PR 1175, clamped frontier interval) stands: rewards run from 0 to 1, so the
    // whisker and the tooltip's interval stop where a mean can go.
    data: rows.map((r) => { const q = rw(r.config); return [r[field], q && q.n >= 5 ? held(q.ci_low) ?? null : null, q && q.n >= 5 ? held(q.ci_high) ?? null : null]; }),
    renderItem: (p: CustomSeriesRenderItemParams, api: CustomSeriesRenderItemAPI) => {
      if (bad(api.value(1) as number)) return null;
      const id = rows[p.dataIndex].config, col = v.colorOf(id) ?? v.T.grey;
      const a = api.coord([api.value(0), api.value(1)]), b = api.coord([api.value(0), api.value(2)]);
      return { type: "group", children: [{ type: "line", shape: { x1: a[0], y1: a[1], x2: b[0], y2: b[1] }, style: { stroke: col, lineWidth: hot(v, id) ? 2 : 1.2 } },
        { ...capH(a[0], a[1], 3), style: { stroke: col, lineWidth: 1.2 } }, { ...capH(b[0], b[1], 3), style: { stroke: col, lineWidth: 1.2 } }] };
    },
  });
  series.push({ type: "line", name: "Frontier", silent: true, z: 2, step: "end", symbol: "none", lineStyle: { color: v.T.ink, width: 1.6, type: [6, 4] }, data: front.map((r) => [r[field], r.reward]) });
  return { h: 440, skipped, missing, key, note, opt: { ...base(v),
    grid: { left: 20, right: 40, top: 34, bottom: 36, containLabel: true },
    // The reward axis fits the points, a tenth past each, so five groups between 0.62 and 0.73 do not share one band.
    xAxis: valueAxis(v, o.unit, { log: true, name: o.xName, nameGap: 30 }), yAxis: valueAxis(v, "fraction", { min: (e) => Math.max(0, Math.floor(e.min * 10) / 10 - 0.1),
      max: (e) => Math.min(1, Math.ceil(e.max * 10) / 10 + 0.1), name: "Mean reward", nameEnd: true }),
    tooltip: tooltip(v, { formatter: (p: Params) => {
      const cfg = item(p)?.cfg; if (!cfg) return "";
      const r = v.m.frontier(cfg)!, q = rw(cfg);
      return tip(v, cfg, [["Mean reward", fmt("fraction", r.reward)], ["95% interval", q && q.n >= 5 ? `${fmt("fraction", held(q.ci_low))} to ${fmt("fraction", held(q.ci_high))}` : "too few tasks"],
        [o.xName, fmt(o.unit, r[field])], ["On the frontier", r[flag] ? "yes" : v.m.cfg[cfg].complete ? "no" : `no, covered ${v.m.cfg[cfg].tasks}/${v.m.cfg[cfg].task_count} tasks`]], field === "cost" ? "cost_frontier" : "time_frontier");
    } }),
    series } };
}

/** Lines over a numeric x: the coverage curve and pass@k. */
export function curves(v: View, build: (id: string) => Option[] | null, o: { xName: string; yName: string; xMin?: number; xMax?: number; xMinInterval?: number; xFmt: (x: number) => string; infoKey: string; emptyText: string }): Built {
  const built = v.lineup.map((id) => [id, build(id)] as const), ss = built.flatMap(([, s]) => s ?? []);
  const missing = built.filter(([, s]) => !s).map(([id]) => id);
  if (!ss.length) return { ...empty(v, o.emptyText, 220), missing };
  return { h: 340, missing, opt: { ...base(v),
    grid: { left: 20, right: 150, top: 30, bottom: 40, containLabel: true },
    xAxis: { ...valueAxis(v, "plain", { min: o.xMin, max: o.xMax, fmt: o.xFmt, name: o.xName, nameGap: 28 }), minInterval: o.xMinInterval },
    yAxis: valueAxis(v, "fraction", { min: 0, max: 1, name: o.yName, nameEnd: true }),
    tooltip: tooltip(v, { trigger: "axis", formatter: (ps: Params[]) => `<div style="font-weight:600">${esc(o.xName)} ${o.xFmt((ps[0].value as number[])[0])}</div>`
      + ps.filter((p) => !bad((p.value as number[])[1])).sort((a, b) => (b.value as number[])[1] - (a.value as number[])[1])
        .map((p) => `<div style="display:flex;justify-content:space-between;gap:18px"><span>${p.marker}${esc(p.seriesName)}</span><span style="font-family:${v.T.mono}">${(p.value as number[])[1].toFixed(2)}</span></div>`).join("") + tipNote(v, o.infoKey) }),
    series: ss } };
}
/** One run group's line on a curve chart; dashed for pass^k. */
export const curveLine = (v: View, id: string, name: string, data: (number | null)[][], dashed = false): Option => ({
  // Each point names its run group, as the dashed line's own series id cannot.
  type: "line", id: id + (dashed ? "-hat" : ""), name, data: data.map((value) => ({ value, cfg: id })), symbol: "circle", symbolSize: 6, itemStyle: { color: v.colorOf(id) },
  // The end label is cut to fit the `curves` grid's 150px right margin.
  lineStyle: { color: v.colorOf(id), width: 2.2, type: dashed ? [5, 4] : "solid" }, endLabel: { show: !dashed, formatter: v.m.label[id], color: v.T.ink, fontSize: 11, fontWeight: 600, width: 136, overflow: "truncate" },
  labelLayout: { moveOverlap: "shiftY" }, emphasis: { focus: "series" },
});

/** Paired gaps: one run group against each other as a forest, several as a matrix. */
export function headToHead(v: View): Built {
  if (!v.lineup.length) return empty(v, "Add a run group to compare it", 200);
  /** A Holm-adjusted p, or undefined when the pair is outside the Holm family. */
  const pHolm = (p: number | undefined | null) => (p === undefined || p === null ? undefined : p);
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
        return tip(v, r.b, [["Gap", gapN(r)], ["95% paired t interval", `${signed(r.ci_low)} to ${signed(r.ci_high)}`], ["Paired t p", rawP(r, fp)],
          ["Holm-adjusted p", pHolm(r.p_holm) !== undefined ? fp(r.p_holm) : "not in the family"], ["Smallest detectable gap", fmt("p", r.mde)],
          ["Shared tasks", String(r.n)], ["Won · tied · lost", w ? `${w.a_wins} · ${w.ties} · ${w.b_wins}` : "–"]], "gap");
      } }),
      series: [
        { type: "custom", silent: true, z: 0, encode: { x: [0, 1], y: 2 }, data: rows.map((r, i) => [-(r.mde ?? 0), r.mde ?? 0, i]),
          renderItem: (_p: CustomSeriesRenderItemParams, api: CustomSeriesRenderItemAPI) => {
            const a = api.coord([api.value(0), api.value(2)]), b = api.coord([api.value(1), api.value(2)]), h = (api.size!([0, 1]) as number[])[1] * 0.6;
            return { type: "rect", shape: { x: a[0], y: a[1] - h / 2, width: b[0] - a[0], height: h, r: 3 }, style: { fill: alpha(v.T.muted, 0.16) } };
          } },
        { type: "custom", silent: true, z: 1, encode: { x: [0, 1], y: 2 }, data: rows.map((r, i) => [r.ci_low, r.ci_high, i]),
          renderItem: (_p: CustomSeriesRenderItemParams, api: CustomSeriesRenderItemAPI) => {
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
      return `<b>${esc(v.m.label[r.a])}</b> minus <b>${esc(v.m.label[r.b])}</b><br>Gap ${gapN(r)} (paired t ${signed(r.ci_low)} to ${signed(r.ci_high)})<br>Holm ${pIs(r.p_holm)} · raw ${rawP(r)}<br>Smallest detectable gap ${fmt("p", r.mde)}` + tipNote(v, "gap"); } }),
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

/** Mean reward of every task under every run group. */
export function taskGrid(v: View, key: string): Built {
  const ids = v.m.order, unit = unitOf(v, key);
  /** Task *t*'s mean over the run groups that ran it, which orders the tasks where no field mean is stored. */
  const across = (t: string) => {
    const xs = ids.flatMap((id) => { const x = v.m.cell(key, id, t)?.mean; return bad(x) ? [] : [x]; });
    return xs.length ? xs.reduce((s, x) => s + x, 0) / xs.length : -1;
  };
  /** Where task *t* sits: the field mean where stored, else its mean across the run groups that ran it. */
  const place = (t: string) => v.m.taskField(key, t)?.mean ?? across(t);
  const tasks = [...v.m.tasks].sort((a, b) => place(b) - place(a));
  const data = ids.flatMap((id, i) => tasks.flatMap((t, j) => { const c = v.m.cell(key, id, t); return c ? [{ value: [i, j, c.mean], cfg: id, name: v.m.label[id], task: t, n: c.n }] : []; }));
  if (!data.length) return empty(v, "No graded trials in this group");
  return { h: Math.max(320, Math.min(tasks.length, TASK_WINDOW) * 30 + 160), opt: { ...base(v),
    // The top margin keeps the first tilted column name off the canvas edge.
    grid: { left: 18, right: tasks.length > TASK_WINDOW ? 30 : 8, top: 16, bottom: 8, containLabel: true }, dataZoom: taskSlider(v, tasks.length, "y"),
    // Run group names head the columns: at hundreds of tasks the grid runs thousands of pixels, and names under it are never seen.
    xAxis: { type: "category", position: "top", data: ids.map((id) => v.m.label[id]), triggerEvent: true, ...groupNames(v),
      axisLabel: { ...groupNames(v).axisLabel, interval: 0, rotate: 38, formatter: (name: string) => nameMarkup(v, v.m.byLabel[name]), rich: richNames(v) }, axisLine: { show: false }, axisTick: { show: false } },
    yAxis: { type: "category", data: tasks.map(v.m.taskShort), inverse: true, ...taskNames, axisLabel: { ...taskNames.axisLabel, color: v.T.muted, fontFamily: v.T.mono, fontSize: 11 }, axisLine: { show: false }, axisTick: { show: false } },
    visualMap: { min: 0, max: 1, dimension: 2, show: false, inRange: { color: ["#f5f8fa", "#d6ebf5", "#9fcfe8", "#5fb0db", "#2d86bb"] } },
    tooltip: tooltip(v, { formatter: (p: Params) => { const d = item(p); return tip(v, d.cfg!, [["Task", v.m.taskName(d.task!)], ["Mean reward", fmt(unit, d.value[2])], ["Attempts", String(d.n)]], key); } }),
    series: [{ type: "heatmap", data, itemStyle: { borderColor: v.T.panel, borderWidth: 2, borderRadius: 3 }, emphasis: { itemStyle: { borderColor: v.T.ink, borderWidth: 1.5 } },
      label: { show: tasks.length <= 24, fontFamily: v.T.mono, fontSize: 10.5, color: DARK_LABEL, formatter: (p: Params) => item(p).value[2].toFixed(2) } }] } };
}

/** The grey a result drawn but not significant for the board's group count is filled with. */
const NOT_SIGNIFICANT = "#b9c0c8";
/** Whether a task's discrimination is significant for this many run groups; a board stored before the test has none. */
const significant = (t: { discrimination_significant?: boolean }) => t.discrimination_significant !== false;

/** How well each task agrees with the rest at ranking run groups. */
export function taskQuality(v: View): Built {
  const rows = v.m.d.stats.tasks.filter((t) => !bad(t.discrimination)).sort((a, b) => a.discrimination! - b.discrimination!);
  // A task with no discrimination is named, not dropped: saturated, scored alike, or ranked against a flat rest.
  const noDiscrimination = v.m.d.stats.tasks.filter((t) => bad(t.discrimination)).map((t) => v.m.taskName(t.task));
  const groups = v.m.d.stats.omnibus?.configs ?? v.m.compared.length;
  if (!rows.length) return empty(v, noDiscrimination.length ? `Every task is saturated, scored alike by every ${setName(v.m, "compared run group", true)}, or ranked against other tasks that do not vary, so no task discriminates` : `Needs three or more ${setName(v.m, "run groups")} sharing two or more tasks`);
  return { h: rowsHeight(Math.min(rows.length, TASK_WINDOW)), listed: noDiscrimination.length ? { summary: `${noDiscrimination.length} task${noDiscrimination.length === 1 ? "" : "s"} with no discrimination: saturated, scored alike by every ${setName(v.m, "compared run group", true)}, or ranked against other tasks that do not vary`, items: noDiscrimination } : undefined, opt: { ...base(v),
    // The right margin holds a bar's "-0.75  saturated" label, about 106 px, and the slider beside it.
    grid: { left: 18, right: rows.length > TASK_WINDOW ? 130 : 110, top: 8, bottom: 30, containLabel: true }, dataZoom: taskSlider(v, rows.length, "y"),
    xAxis: valueAxis(v, "plain", { min: -1, max: 1, fmt: (n) => n.toFixed(1), name: rows.some((r) => !significant(r)) ? `Item-rest correlation (grey: not significant for ${groups} run groups)` : "Item-rest correlation", nameGap: 26 }),
    yAxis: { type: "category", inverse: true, data: rows.map((r) => v.m.taskShort(r.task)), ...taskNames, axisLabel: { ...taskNames.axisLabel, color: v.T.muted, fontFamily: v.T.mono, fontSize: 11 }, axisLine: { lineStyle: { color: v.T.rule } }, axisTick: { show: false } },
    tooltip: tooltip(v, { formatter: (p: Params) => { const r = rows[p.dataIndex];
      return `<b style="font-family:${v.T.mono}">${esc(v.m.taskName(r.task))}</b><br>Discrimination ${fmt("fraction", r.discrimination)}${significant(r) ? "" : ` · not significant for ${groups} run groups`}<br>Field mean ${fmt("fraction", r.field_mean)} · spread ${fmt("p", r.spread)}`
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

/** Each task's field mean reward against its discrimination; only the outliers are named. */
export function taskDifficulty(v: View): Built {
  const rows = v.m.d.stats.tasks.filter((t) => !bad(t.discrimination) && !bad(t.field_mean));
  if (!rows.length) return empty(v, `Needs three or more ${setName(v.m, "run groups")} sharing two or more tasks`);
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

/** Correlation of task scores across the compared run groups. */
export function taskCorr(v: View): Built {
  const s = v.m.d.stats, every = [...new Set(s.task_corr.map((r) => r.a))];
  if (!every.length) return empty(v, `Needs three or more ${setName(v.m, "run groups")} sharing two or more tasks`);
  if (s.task_corr.every((r) => bad(r.r))) return empty(v, `Every ${setName(v.m, "compared run group", true)} scored each task the same, so no correlation is defined`);
  // A pair at the duplicate line is marked dark when significant for the group count and grey when chance alone could give it.
  const marks = s.task_corr_marks, threshold = marks?.threshold ?? 0.9;
  const marked = new Set((marks?.marks ?? []).flatMap(([a, b]) => [`${a}|${b}`, `${b}|${a}`]));
  const high = s.task_corr.filter((r) => !bad(r.r) && r.a !== r.b && r.r! >= threshold);
  // Only the tasks in a pair at the line are drawn: RandomBench's 253 x 253 matrix could not be read (2026-11-03).
  const paired = new Set(high.flatMap((r) => [r.a, r.b]));
  const tasks = paired.size ? every.filter((t) => paired.has(t)) : every;
  const ix: Record<string, number> = Object.fromEntries(tasks.map((t, i) => [t, i]));
  const paged = tasks.length > TASK_WINDOW;
  const note = marks ? `${high.length / 2} task pairs correlate at ${threshold} or more; ${marks.marks.length} are significant for ${marks.groups} run groups (grey dots are not). Chance alone would give about ${Math.round(marks.chance ?? 0)} among ${marks.pairs}.` : undefined;
  return { h: Math.max(320, Math.min(tasks.length, TASK_WINDOW) * 26 + 100), note, opt: { ...base(v),
    grid: { left: 18, right: paged ? 30 : 8, top: 8, bottom: paged ? 84 : 60, containLabel: true },
    dataZoom: paged ? [...taskSlider(v, tasks.length, "x")!, ...taskSlider(v, tasks.length, "y")!] : undefined,
    xAxis: { type: "category", data: tasks.map(v.m.taskShort), ...taskNames, axisLabel: { ...taskNames.axisLabel, color: v.T.muted, fontFamily: v.T.mono, fontSize: 10.5, rotate: 40, interval: 0 }, axisLine: { show: false }, axisTick: { show: false } },
    yAxis: { type: "category", inverse: true, data: tasks.map(v.m.taskShort), ...taskNames, axisLabel: { ...taskNames.axisLabel, color: v.T.muted, fontFamily: v.T.mono, fontSize: 10.5 }, axisLine: { show: false }, axisTick: { show: false } },
    visualMap: { min: -1, max: 1, dimension: 2, show: false, inRange: { color: ["#ef9a5f", "#fbe3d2", "#ffffff", "#cfe8f4", "#2d86bb"] } },
    tooltip: tooltip(v, { formatter: (p: Params) => { const [x, y, r] = item(p).value;
      return `<span style="font-family:${v.T.mono}">${esc(v.m.taskName(tasks[y]))} · ${esc(v.m.taskName(tasks[x]))}</span><br>r = ${r.toFixed(2)} over ${s.omnibus?.configs ?? v.m.compared.length} ${esc(setName(v.m, "run groups"))}${x !== y && r >= threshold ? (marked.has(`${tasks[y]}|${tasks[x]}`) || !marks ? " · may duplicate" : " · not significant for this many run groups") : ""}` + tipNote(v, "task_corr"); } }),
    series: [{ type: "heatmap", data: s.task_corr.filter((r) => !bad(r.r) && r.a in ix && r.b in ix).map((r) => ({ value: [ix[r.b], ix[r.a], r.r] })), itemStyle: { borderColor: v.T.panel, borderWidth: 1.5, borderRadius: 2 },
      label: { show: tasks.length <= 14, fontFamily: v.T.mono, fontSize: 9.5, color: DARK_LABEL, formatter: (p: Params) => { const [x, y, r] = item(p).value; return x === y ? "" : r.toFixed(1); } } },
    { type: "scatter", name: "may duplicate", symbolSize: 6, z: 3, data: high.map((r) => ({ value: [ix[r.b], ix[r.a], r.r],
      itemStyle: { color: marked.has(`${r.a}|${r.b}`) || !marks ? v.T.ink : NOT_SIGNIFICANT, borderColor: v.T.panel, borderWidth: 1 } })) }] } };
}

/** One run group's reruns per task, or the mean rerun spread of every run group. */
export function rerun(v: View, key: string): Built {
  if (one(v)) {
    const id = v.lineup[0], col = v.colorOf(id)!;
    const cells = v.m.cells(key, id).filter((c) => c.n > 1).sort((a, b) => a.mean - b.mean);
    if (!cells.length) return empty(v, `${v.m.label[id]} ran each task once, so there is no rerun to compare`, 200);
    return { h: 300, opt: { ...base(v),
      grid: { left: 18, right: 16, top: 16, bottom: 8, containLabel: true },
      xAxis: { type: "category", data: cells.map((c) => v.m.taskShort(c.task)), axisLabel: { color: v.T.muted, fontFamily: v.T.mono, fontSize: 11, rotate: cells.length > 8 ? 30 : 0, hideOverlap: true }, axisLine: { lineStyle: { color: v.T.rule } }, axisTick: { show: false } },
      yAxis: valueAxis(v, "fraction", { min: 0, max: 1 }),
      tooltip: tooltip(v, { formatter: (p: Params) => { const c = cells[p.dataIndex];
        return tip(v, id, [["Task", v.m.taskName(c.task)], ["Mean", fmt("fraction", c.mean)], ["Lowest run", fmt("fraction", c.lo)], ["Highest run", fmt("fraction", c.hi)], ["Runs", String(c.n)]], "run_sd"); } }),
      series: [
        { type: "custom", silent: true, encode: { x: 0, y: [1, 2] }, data: cells.map((c, i) => [i, c.lo, c.hi]),
          renderItem: (_p: CustomSeriesRenderItemParams, api: CustomSeriesRenderItemAPI) => {
            const a = api.coord([api.value(0), api.value(1)]), b = api.coord([api.value(0), api.value(2)]), w = Math.min(16, (api.size!([1, 0]) as number[])[0] * 0.3);
            return { type: "rect", shape: { x: a[0] - w / 2, y: b[1], width: w, height: Math.max(2, a[1] - b[1]), r: 4 }, style: { fill: alpha(col, 0.3), stroke: col, lineWidth: 1 } };
          } },
        { type: "scatter", symbolSize: 9, z: 3, data: cells.map((c, i) => ({ value: [i, c.mean], cfg: id, name: v.m.label[id], itemStyle: { color: col, borderColor: v.T.panel, borderWidth: 1.2 } })) },
      ] } };
  }
  return ranked(v, v.m.ids.flatMap((id) => { const r = v.m.repeat(key, id);
    return r ? [{ config: id, value: r.mean_task_sd, extra: [["Tasks rerun", String(r.repeated_tasks)], ["Most runs of one task", String(r.max_attempts)]] as [string, string][] }] : []; }),
  "run_sd", { unit: "fraction", dir: "lower" });
}

/** Counted trials by outcome class per run group. */
export function outcomes(v: View, scope: string): Built {
  type O = (typeof v.m.d.outcomes)[number];
  const classes: { label: string; color: string; test: (o: O) => boolean }[] = [
    { label: "Scored", color: "#7cc3e4", test: (o) => o.outcome_class === "scored" && !o.no_answer },
    { label: "Scored, no answer", color: "#d6a53a", test: (o) => o.outcome_class === "scored" && o.no_answer },
    { label: "Failed (agent)", color: "#f68079", test: (o) => failedBy(o) === "agent" },
    { label: "Failed (system)", color: "#9aa4b0", test: (o) => failedBy(o) === "system" },
    { label: "Unscored", color: "#b9a7d6", test: (o) => o.outcome_class === "unscored" },
    { label: "Void", color: "#d7dce2", test: (o) => o.outcome_class === "void" },
  ];
  /** Run group *id*'s trials whose outcome passes *test*, or null when it has none. */
  const count = (id: string, test: (o: O) => boolean) => {
    const rows = v.m.d.outcomes.filter((o) => o.config === id && test(o));
    return rows.length ? rows.reduce((s, o) => s + o.trials, 0) : null;
  };
  const used = classes.filter((c) => v.m.ids.some((id) => count(id, c.test) !== null));
  return stacked(v, used.map((c) => ({ key: "trials", label: c.label, color: c.color, get: (id) => count(id, c.test) })), { scope, unit: "count", infoKey: "trial_outcomes" });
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
/** Reward against each trial's output tokens in this group, with their rank correlation. */
export function lengthBias(v: View): Built {
  const lb = v.m.d.stats.length_bias;
  if (!lb) return empty(v, "Needs output tokens and a reward on five or more trials");
  // Output tokens span orders of magnitude, and a log axis keeps the order Spearman ranks; a trial with no output tokens has no place on it.
  // Review finding (the statistic counts trials the plot drops) does not hold: ranks need no log axis, so the statistic keeps
  // every trial and the note names those not drawn; no stored board has a 0-token point (10 boards, 2026-11-02).
  const points = lb.points.filter(([x]) => !bad(x) && x > 0), zero = lb.points.length - points.length;
  // One series per run group, coloured as the lineup colours it; a board stored before points named their group draws one.
  const byGroup = new Map<string, number[][]>();
  // Review finding (#1458, the copy per point is quadratic) does not hold at real sizes: the largest stored
  // length-bias chart has 436 points (10 boards, 2026-11-04 production copy).
  for (const [x, y, c] of points) byGroup.set(c ?? "", [...(byGroup.get(c ?? "") ?? []), [x!, y!]]);
  return { h: 340, note: zero ? `Not on the log axis: ${zero} trial${zero === 1 ? "" : "s"} with no output tokens.` : undefined, opt: { ...base(v),
    grid: { left: 20, right: 30, top: 34, bottom: 40, containLabel: true },
    xAxis: valueAxis(v, "tokens", { log: true, name: "Output tokens (log)", nameGap: 26 }),
    yAxis: valueAxis(v, "fraction", { scale: true, name: lb.tasks === undefined ? `Reward · Spearman, pooled over tasks ${fmt("fraction", lb.spearman)} (${pIs(lb.p)}, ${lb.n} trials)` : `Reward · rank correlation within each task ${fmt("fraction", lb.rho)} (${pIs(lb.p)}, ${lb.n} trials in ${lb.tasks} tasks)`, nameEnd: true }),
    legend: byGroup.size > 1 ? { type: "scroll", top: 0, right: 0, itemWidth: 10, itemHeight: 10, textStyle: { color: v.T.ink, fontSize: 11 } } : undefined,
    tooltip: tooltip(v, { formatter: (p: Params) => { const [x, y] = p.data as number[]; return `${p.seriesName ? `<b>${esc(p.seriesName)}</b><br>` : ""}Output tokens ${fmt("tokens", x)} · reward ${fmt("fraction", y)}` + tipNote(v, "length_bias"); } }),
    series: [...byGroup].map(([c, data]) => ({ type: "scatter", name: c ? v.m.label[c] ?? c : "", symbolSize: 6,
      itemStyle: { color: alpha((c && v.colorOf(c)) || "#3fa7d6", 0.6) }, data })) } };
}

/** One taxonomy axis of a board's sector section. */
export type SectorAxis = NonNullable<View["m"]["d"]["sectors"]>["axes"][number];
/** About the width in pixels of a share label such as "26%" at the ring's 11 px type; a slice's arc shorter than it hides its label. */
const RING_LABEL_PX = 28;
/** The ring's hole and outer edge as percentages of half its box; the labels sit midway between them. */
const RING_RADIUS = [56, 88] as const;

/** One slice of a sector ring: the sector, its primary tasks, its solid colour, and its registry definition. */
export interface SectorSlice { key: string; name: string; tasks: number; color: string; definition?: string }

/** Every sector of one axis as a ring slice in `axis.terms`' stored order (`analyze_sectors` writes most tasks first), then the
    unlabelled tasks in grey; each takes its registry definition from *definitions*, keyed `axis|key`, for the hover card. */
// Review finding (the guide's "largest first" may not hold) does not hold: `analyze_sectors` sorts every board's terms by
// task count, and the ring reads them unfiltered by the lineup.
export function sectorSlices(v: View, axis: SectorAxis, definitions?: ReadonlyMap<string, string>): SectorSlice[] {
  const theme = isDark(v.T) ? "dark" : "light";
  // Colour by place, not by sector: the hues pass only as neighbours in this order (palette checker, 2026-11-06), and the
  // second steps cover the 16 capabilities, the taxonomy's largest ring axis; a longer axis would repeat them by place.
  const colours = [...SECTOR_HUES[theme], ...SECTOR_STEP_ORDER.map((step) => SECTOR_SECOND_STEPS[theme][step])];
  return [
    ...axis.terms.map((t, i) => ({ key: t.key, name: t.label, tasks: t.tasks,
      color: colours[i % colours.length], definition: definitions?.get(`${axis.axis}|${t.key}`) })),
    ...(axis.unlabelled ? [{ key: "", name: "No label", tasks: axis.unlabelled, color: v.T.grey }] : []),
  ];
}

/** A ring of what one axis is made of, *size* pixels square: each sector a slice sized by its primary tasks, coloured by
    `sectorSlices` with its share on it, and a hover card naming the sector with its definition, tasks and share. */
export function sectorPie(v: View, axis: SectorAxis, size: number, definitions?: ReadonlyMap<string, string>): Built {
  const slices = sectorSlices(v, axis, definitions);
  const total = slices.reduce((sum, s) => sum + s.tasks, 0);
  if (!total) return empty(v, "No task on this axis carries a label.", size);
  /** *n* tasks as a percentage of the axis's tasks. */
  const share = (n: number) => fmt("percent", n / total);
  // Each share takes whichever of the text colour and the darker of the page and panel reads better on its slice, as
  // the landing ring does; the dark page is darker than its panel, the light page lighter.
  const data = slices.map((s) => ({ name: s.name, value: s.tasks, definition: s.definition, itemStyle: { color: s.color },
    label: { color: inkOn(s.color, [darkest([v.T.panel, v.T.bg]), v.T.ink], v.T.panel) } }));
  /** A slice's hover card: the sector, what it means, then its tasks and share. */
  const card = (p: Params) => {
    const d = p.data as (typeof data)[number];
    const meaning = d.definition ? `<div style="color:${v.T.muted};margin:-2px 0 6px">${esc(d.definition)}</div>` : "";
    return `<div style="font-weight:600;margin-bottom:6px">${esc(d.name)}</div>${meaning}` + ([["Tasks", String(d.value)], ["Share", share(d.value)]] as const).map(([k, x]) =>
      `<div style="display:flex;justify-content:space-between;gap:18px"><span style="color:${v.T.muted}">${esc(k)}</span><span style="font-family:${v.T.mono}">${esc(x)}</span></div>`).join("");
  };
  // The angle a label's width spans on the ring's middle circle; ECharts hides the label of any slice narrower than it.
  const middle = (size / 2) * (RING_RADIUS[0] + RING_RADIUS[1]) / 200;
  return { h: size, opt: { ...base(v), tooltip: tooltip(v, { formatter: card }),
    series: [{ type: "pie", radius: RING_RADIUS.map((r) => `${r}%`), center: ["50%", "50%"], startAngle: 90,
      minShowLabelAngle: (RING_LABEL_PX / middle) * (180 / Math.PI), labelLayout: { hideOverlap: true },
      label: { show: true, position: "inside", formatter: (p: { value: number }) => share(p.value), fontSize: 11, fontWeight: 600 },
      labelLine: { show: false }, itemStyle: { borderColor: v.T.panel, borderWidth: 2 }, emphasis: { scale: true, scaleSize: 6 }, data }] } };
}

/** One term of a sector axis: its key, label, tasks and whether it is thin. */
export type SectorTerm = SectorAxis["terms"][number];

/** *term*'s mean reward per run group in *scope* (the lineup or all) as upright bars sized by *fit*, from *axis*'s reward
    cells, leaving out a run group with no cell; a cell averages the term's tasks its group was scored on, given on hover. */
export function termScores(v: View, axis: SectorAxis, term: SectorTerm, scope: string, fit: (n: number, chars: number[]) => RowFit): Built {
  const rows = scopeIds(v, scope).flatMap((id) => {
    const cell = axis.cells.find((c) => c.config === id && c.term === term.key && c.key === "reward");
    // Like every `scopeIds` card, All names a run group with no value only when it is in the lineup (`ranked`'s `missing`).
    return cell ? [{ config: id, value: cell.mean, extra: [["Scored tasks", `${cell.n_tasks} of ${term.tasks}`]] as [string, string][] }] : [];
  });
  const built = ranked(v, rows, "reward", { upright: fit });
  // A thin term's values print muted, as its row is greyed in the run group grid.
  const [bars] = (built.opt.series ?? []) as { label?: { color?: string } }[];
  if (term.thin && bars?.label) bars.label.color = v.T.muted;
  return built;
}

/** The All chip's bars: each run group's mean reward over the board in *scope*, the Outcome card's figure, drawn as a term's
    bars are, with its scored tasks of the board's on hover. */
export function overallScores(v: View, scope: string, fit: (n: number, chars: number[]) => RowFit): Built {
  // Review note ("N of undefined", no notice with no scored group): SectorMix draws All only beside a scored term, and
  // `gate` is required wherever `sectors` is, so `of` is a number; with no rows, `ranked` gives the same "No values
  // recorded" notice a term with no scores shows.
  const of = v.m.d.sectors?.gate.tasks;
  const rows = scopeIds(v, scope).flatMap((id) => {
    const r = v.m.row("reward", id);
    return r ? [{ config: id, value: r.value, extra: [["Scored tasks", `${r.n} of ${of}`]] as [string, string][] }] : [];
  });
  return ranked(v, rows, "reward", { upright: fit });
}
