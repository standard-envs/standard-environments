import { bad, fmt, say, type Model } from "./board-model";
import { darkest, inkOn, isDark, SECTOR_HUES, SECTOR_SECOND_STEPS, SECTOR_STEP_ORDER, type Theme } from "./board-theme";

/** A chart option; the library's own type is too narrow for custom series callbacks. */
export type Option = Record<string, unknown>;
/** One entry of the key under a chart: a mark its legend does not name, and what that mark means. */
export interface KeyItem { mark: "dashed" | "hollow"; text: string }
/** A drawn chart; `missing` lists lineup run groups it draws nothing for, which the card names with `thin`'s count for one recorded on too few
    tasks, `listed` a long list the card opens from a one-line count, and `w` the least width it needs, which a narrower card scrolls. */
export interface Built { h: number; w?: number; fit?: RowFit; opt: Option; skipped?: { config: string; value: number | null; why: string }[]; missing?: string[]; thin?: Record<string, string>; note?: string; empty?: string; outside?: boolean; listed?: { summary: string; items: string[] }; key?: KeyItem[]; figure?: FigureOf }
/** What a card shows in place of a chart with one bar or dot: whose it is, the values in large type, and the hover card's other lines. */
export interface FigureOf { config?: string; name: string; under?: string; color: string | null; values: [string, string][]; lines: [string, string][] }
/** What every chart reads: the indexed board, the lineup, the theme and the pass line. */
export interface View { m: Model; lineup: string[]; colorOf: (id: string) => string | null; T: Theme; tau: string; showAll?: () => void }

/** Use the same chart and picker settings to check All only when Lineup draws nothing. */
export function scopedChart(v: View, chart: Built, all: () => Built): Built {
  return v.showAll && chart.empty && !all().empty ? { ...chart, outside: true } : chart;
}

/** A card that treats All as a lineup draws the board's full ordered list. */
export const widened = (v: View): View => ({ ...v, lineup: v.m.order, showAll: undefined });

/** Whether run group *id* is in the lineup, which draws it heavier and labelled; colour alone does not say so. */
export const hot = (v: View, id: string) => v.lineup.includes(id);

export interface Params {
  dataIndex: number; data: unknown; value: unknown; seriesName?: string; seriesType?: string; seriesId?: string;
  marker?: string; axisValue?: string; componentType?: string;
}

/** Escape text for tooltip HTML, which ECharts inserts as markup, so a name users choose stays text. */
export const esc = (text: unknown) => String(text ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);

/** Options every chart shares: animation, text and the tooltip frame. */
export function base(v: View): Option {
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
export const tooltip = (v: View, extra: Option) => ({ ...(base(v).tooltip as Option), ...extra });
/** A chart that only says why it has nothing to draw, in words `EChart` prints as page text. */
export const empty = (v: View, text: string, h = 160): Built => ({ h, empty: say(v.m, text), opt: {} });

/** *text* as a rich-text label draws it, and so as it is measured: braces, which would end its span, full width, and line breaks as spaces. */
export const drawnText = (text: string) => text.replaceAll("{", "\uFF5B").replaceAll("}", "\uFF5D").replaceAll("\n", " ");
/** *text* as an ECharts rich-text span in *style*. */
export const richSpan = (style: string, text: string) => `{${style}|${drawnText(text)}}`;
/** Rich-text styles for two-line upright labels: model name above muted harness and reasoning. */
function uprightRich(v: View): Option {
  return {
    name: { color: v.T.ink, fontFamily: v.T.font, fontSize: 12, fontWeight: 600, align: "right" },
    dim: { color: v.T.muted, fontFamily: v.T.font, fontSize: 12, fontWeight: 400, align: "right" },
    meta: { color: v.T.muted, fontFamily: v.T.font, fontSize: 10.5, align: "right" },
  };
}
/** Two-line ECharts rich-text markup for an upright bar's x-axis label. */
function uprightMarkup(v: View, id: string | undefined): string {
  if (!id) return "";
  const [line1, line2] = v.m.uprightLabel[id];
  const primary = !v.lineup.length || hot(v, id) ? "name" : "dim";
  return line2 ? `${richSpan(primary, line1)}\n${richSpan("meta", line2)}` : richSpan(primary, line1);
}
/** Compact costs and counts at 3, 2 and 1 significant figures, matching the public landing bars. */
const FIGURES = [3, 2, 1].map((digits) => ({
  cost: new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", notation: "compact", maximumSignificantDigits: digits }),
  count: new Intl.NumberFormat("en-US", { notation: "compact", maximumSignificantDigits: digits }),
}));
let cachedPen: { fn: unknown; ctx: CanvasRenderingContext2D | null } | undefined;
/** A shared 2D canvas context for measuring chart text, or null when canvas is unavailable. */
export function measurePen(): CanvasRenderingContext2D | null {
  if (typeof document === "undefined" || typeof HTMLCanvasElement === "undefined") return null;
  const fn = HTMLCanvasElement.prototype.getContext;
  if (cachedPen?.fn === fn) return cachedPen.ctx;
  let ctx: CanvasRenderingContext2D | null = null;
  try { ctx = document.createElement("canvas").getContext("2d"); } catch { ctx = null; }
  cachedPen = { fn, ctx };
  return ctx;
}
/** Pixel width of a two-line upright label in its rendered fonts (`600 12px` name, `400 10.5px` meta), or char estimate without canvas. */
function uprightWidthPx(line1: string, line2: string, font: string): number {
  const pen = measurePen();
  if (!pen) return Math.max(line1.length, Math.ceil(line2.length * 0.88)) * NAME_CHAR;
  pen.font = `600 12px ${font}`;
  const w1 = pen.measureText(drawnText(line1)).width;
  if (!line2) return w1;
  pen.font = `400 10.5px ${font}`;
  return Math.max(w1, pen.measureText(drawnText(line2)).width);
}
/** The units whose decimals `fmt` picks value by value, so one chart could read "0.00" beside "1.0". */
const SIZED = new Set(["count", "fraction", "percent", "reward"]);
// Review finding (a whole count should stay whole beside a fraction) does not hold: one chart prints one form (STA-1234),
// and no count card on RandomBench mixes values under 1 with values of 10 or more.
/** The decimals a chart of *values* in *unit* prints each in: those `fmt` gives its finest nonzero one, or a zero when all are. */
const sharedPlaces = (unit: string, values: number[]) => Math.max(0, ...(values.some(Boolean) ? values.filter(Boolean) : values)
  .map((x) => fmt(unit, x).match(/\.(\d+)/)?.[1].length ?? 0));
/** *value* to *places* decimals in a unit `SIZED` holds; one `fmt` writes with an exponent keeps that, so it never reads 0. */
const sized = (unit: string, value: number, places: number) => {
  const own = fmt(unit, value);
  return own.includes("e") ? own : unit === "percent" ? `${(value * 100).toFixed(places)}%` : value.toFixed(places);
};
/** *unit*'s formatter for one chart of *values*: every value in one form, a missing one as a dash. */
export function chartFmt(unit: string, values: (number | null | undefined)[]): (value: number | null | undefined) => string {
  if (!SIZED.has(unit)) return /** *value* as `fmt` prints it. */ (value) => fmt(unit, value);
  const places = sharedPlaces(unit, values.filter((x): x is number => !bad(x)));
  return /** *value* in the chart's one form. */ (value) => (bad(value) ? "–" : sized(unit, value!, places));
}
/** A chart narrower than this, in px, is laid out for a phone: a layout choice that limits no data. */
const NARROW = 480;
/** A narrow chart's row under a one-line name, a line of its text, and a line of its legend, in pixels. */
const ROW = 34, ROW_LINE = 14, LEGEND_LINE = 22;
/** The room beside a gap cell's widest line, and the matrix's name column on a narrow card, in pixels. */
const CELL_PAD = 12, MATRIX_NAMES = 100;
/** A narrow scatter's plot with its axes, the wide chart's least height, and a dot's size there, in and out of the lineup, in pixels. */
const NARROW_PLOT = 440, DOT = { lineup: 9, other: 7 };

/** The fields of an axis and of a series that `narrowed` reads; an option holds more, which it keeps. */
interface Axis {
  type?: string; inverse?: boolean; position?: string; name?: string; data?: string[];
  axisLabel?: Option & { formatter?: (name: string) => string; rich?: Option }; tooltip?: Option & { formatter?: unknown };
}
/** A series as `narrowed` reads it: its type, its data and the label that prints a row's figures. */
interface Series { type?: string; name?: string; yAxisIndex?: number; data?: unknown[]; labelLine?: unknown; symbolSize?: number;
  label?: { show?: boolean; position?: string; color?: string; fontFamily?: string; fontSize?: number; formatter?: (p: Option) => string } }
/** An option's one-or-many field as a list. */
const list = <X,>(x: unknown): X[] => (x === undefined ? [] : ([] as X[]).concat(x as X));

/** How wide *text* prints in *size* px *family* at *weight*, estimated where there is no canvas. */
function wide(text: string, size: number, family = "sans-serif", weight = 400): number {
  const pen = measurePen();
  if (pen) pen.font = `${weight} ${size}px ${family}`;
  return pen ? pen.measureText(text).width : text.length * NAME_CHAR;
}

/** *text* broken at its spaces into lines that each fit *room* px, a longer word keeping a line to itself. */
function wrapped(text: string, room: number, size: number, family: string, weight = 400): string[] {
  return text.split(" ").reduce<string[]>((lines, word) => {
    const joined = lines.length ? `${lines.at(-1)} ${word}` : word;
    return lines.length && wide(joined, size, family, weight) <= room ? [...lines.slice(0, -1), joined] : [...lines, word];
  }, []);
}

/** How many rows a legend of *names* in *font* takes in *width* px, each name after its swatch. */
function legendRows(names: string[], width: number, font: string): number {
  let used = 0, rows = names.length ? 1 : 0;
  for (const name of names) {
    const item = 25 + wide(name, 12, font);
    if (used && used + item > width - 10) { rows += 1; used = 0; }
    used += item;
  }
  return rows;
}

/** A row chart redrawn with each name above its row, the figures desktop prints beside it under the name, and a full-width plot. */
function narrowRows(built: Built, width: number, [names, right]: Axis[], x: Axis, series: Series[]): Built {
  const labels = names.data!;
  // A row's figures are found by its name, so where two rows share one they stay at their bars' ends.
  const unique = new Set(labels).size === labels.length;
  if (right && !unique) return built;
  const ends = unique ? series.filter((s) => s.label?.show && s.label.position === "right" && s.label.formatter) : [];
  const figures = labels.map((name, i) => right?.data![i] ?? ends.flatMap((s) => {
    const d = s.data![i], value = d && typeof d === "object" ? (d as { value?: unknown }).value : d;
    return value === null || value === undefined ? [] : s.label!.formatter!({ dataIndex: i, value, name }) || [];
  }).join("  "));
  const font = (built.opt.textStyle as { fontFamily: string }).fontFamily;
  const { color, fontFamily, fontSize } = (right?.axisLabel ?? ends[0]?.label ?? {}) as { color?: string; fontFamily?: string; fontSize?: number };
  // A figure wider than the card breaks at its gaps, since a label cuts what does not fit and a count must not be cut.
  const at = new Map(labels.map((name, i) => [name, figures[i] ? figures[i].split(wide(figures[i], fontSize ?? 11, fontFamily) > width - 24 ? / {2,}/ : "\n") : []]));
  const lines = 1 + Math.max(0, ...[...at.values()].map((under) => under.length)), row = ROW + (lines - 1) * ROW_LINE;
  // A legend that wraps takes a line from the top margin for each extra line.
  const legend = built.opt.legend as { data?: string[] } | undefined;
  const wraps = Math.max(0, legendRows(legend ? legend.data ?? series.flatMap((s) => s.name ?? []) : [], width, font) - 1);
  const grid = built.opt.grid as { top: number; bottom: number; right: number };
  const zoom = list<{ startValue: number; endValue: number }>(built.opt.dataZoom)[0];
  // ECharts never wraps an axis title and runs a long one off the canvas, so its lines are broken here.
  const title = x.name ? wrapped(x.name, width - 24, 11.5, font) : [];
  // The top margin grows by the part of the first name that the first row's upper half cannot hold.
  const top = grid.top + Math.max(0, lines * ROW_LINE + 8 - row / 2) + wraps * LEGEND_LINE, bottom = grid.bottom + Math.max(0, title.length - 1) * ROW_LINE;
  const own = names.axisLabel?.formatter ?? drawnText;
  // A names axis with no hover formatter shows the drawn label, markup and all, so it is given the name alone.
  const hover = names.tooltip && !names.tooltip.formatter ? { tooltip: { ...names.tooltip, formatter: (p: { value: string }) => esc(p.value) } } : {};
  return { ...built, h: top + bottom + 18 + (zoom ? Math.min(labels.length, zoom.endValue - zoom.startValue + 1) : labels.length) * row, opt: { ...built.opt,
    // This layout owns the top margin, which a builder's width rules would reset.
    media: undefined,
    grid: { ...grid, left: 8, right: zoom ? 28 : unique ? 12 : grid.right, top, bottom },
    xAxis: x.name ? { ...x, name: title.join("\n") } : x,
    // Names sit inside the plot's left edge, not on the zero line a gap chart crosses.
    yAxis: { ...names, ...hover, axisLine: { show: false, onZero: false }, axisLabel: { ...names.axisLabel, inside: true, margin: 2, interval: 0, align: "left",
      verticalAlign: "bottom", padding: [0, 0, 8, 0], lineHeight: ROW_LINE, width: width - 24, overflow: "truncate",
      rich: { ...names.axisLabel?.rich, figure: { color, fontFamily, fontSize, align: "left" } },
      formatter: (name: string) => [own(name), ...(unique ? at.get(name)!.map((line) => richSpan("figure", line)) : [])].join("\n") } },
    series: series.map((s) => ({ ...s, ...(s.type === "bar" ? { barWidth: 12 } : {}), ...(ends.includes(s) ? { label: { ...s.label, show: false } } : {}) })) } };
}

/** A scatter whose dots are named in a column, redrawn with those names in a legend under a full-width plot. A legend entry is
    its dot's series, so a tap on it picks the run group as a tap on the name did (`echart.tsx`). */
function namesUnder(built: Built, width: number, x: Axis, series: Series[]): Built {
  const font = (built.opt.textStyle as { fontFamily: string }).fontFamily, ink = (built.opt.textStyle as { color: string }).color;
  const names = series.flatMap((s) => (s.labelLine ? [s.name!] : []));
  // ECharts never wraps an axis title and runs a long one off the canvas, so its lines are broken here.
  const title = x.name ? wrapped(x.name, width - 24, 11.5, font) : [];
  const under = Math.max(0, title.length - 1) * ROW_LINE + legendRows(names, width, font) * LEGEND_LINE;
  const grid = built.opt.grid as { bottom: number };
  return { ...built, h: NARROW_PLOT + under, opt: { ...built.opt,
    grid: { ...grid, left: 8, right: 12, bottom: grid.bottom + under },
    xAxis: x.name ? { ...x, name: title.join("\n") } : x,
    legend: { data: names, left: 8, bottom: 0, itemWidth: 10, itemHeight: 10, textStyle: { color: ink, fontSize: 12, width: width - 45, overflow: "truncate" },
      tooltip: { show: true, formatter: (p: { name: string }) => esc(p.name) } },
    series: series.map((s) => (s.labelLine ? { ...s, label: { show: false }, labelLine: { show: false }, labelLayout: undefined,
      symbolSize: s.symbolSize! > 9 ? DOT.lineup : DOT.other } : s)) } };
}

/** The gap matrix with each cell as wide as the longest cell line, names wrapped and never cut; its card scrolls what does not fit. */
function narrowMatrix(built: Built, width: number, x: Axis, y: Axis, { data, label }: Series): Built {
  const lines = data!.flatMap((d) => label!.formatter!({ data: d }).split("\n"));
  const cell = Math.ceil(Math.max(...lines.map((line) => wide(line, label!.fontSize!, label!.fontFamily)))) + CELL_PAD;
  const w = MATRIX_NAMES + y.data!.length * cell + 24, wrap = { overflow: "break", interval: 0 };
  return { ...built, h: built.h + 40, w: w > width ? w : undefined, opt: { ...built.opt,
    grid: { ...(built.opt.grid as Option), left: 8, right: 8 },
    xAxis: { ...x, axisLabel: { ...x.axisLabel, ...wrap, rotate: 0, width: cell - 6 } },
    yAxis: { ...y, axisLabel: { ...y.axisLabel, ...wrap, width: MATRIX_NAMES } },
    visualMap: { ...(built.opt.visualMap as Option), left: 8 } } };
}

/** *built* as a chart *width* px wide draws it: itself at desktop widths, unmeasured, or of a shape not named here. */
export function narrowed(built: Built, width: number): Built {
  if (!width || width >= NARROW) return built;
  const [x, ...moreX] = list<Axis>(built.opt.xAxis), y = list<Axis>(built.opt.yAxis), series = list<Series>(built.opt.series);
  const [names, right] = y;
  if (!x || moreX.length) return built;
  // Only a scatter that names its dots in a column ties them with label lines.
  if (series.some((s) => s.type === "scatter" && s.labelLine)) return namesUnder(built, width, x, series);
  if (names?.type !== "category" || !names.inverse) return built;
  if (x.type === "category") return y.length === 1 && series.length === 1 && series[0].type === "heatmap" ? narrowMatrix(built, width, x, names, series[0]) : built;
  const rows = x.type === "value" && y.length <= 2 && (!right || (right.type === "category" && right.position === "right"))
    && series.every((s) => ["bar", "scatter", "custom"].includes(s.type!) && !s.yAxisIndex);
  return rows ? narrowRows(built, width, y, x, series) : built;
}

/** Candidate upright bar labels for *value*, most precise first; in a `SHARED` unit a position is one form on every bar. */
function uprightLabels(unit: string, value: number, places: number): string[] {
  const compact = () => FIGURES.map((f) => f.count.format(value));
  if (unit === "usd") return value === 0 ? ["$0"] : [...FIGURES.map((f) => f.cost.format(value)), ...(value > 0 && value < 0.01 ? ["<1¢"] : [])];
  if (unit === "tokens") return compact();
  if (SIZED.has(unit)) return [...Array.from({ length: places + 1 }, (_, i) => sized(unit, value, places - i)), ...(unit === "percent" ? [] : compact())];
  if (unit === "seconds") {
    // "2.0 min", then "2 min", then the figure over its unit, which a narrow slot holds.
    const full = fmt(unit, value), [figure, name] = full.split(" ");
    return [full, `${Number(figure)} ${name}`, `${figure}\n${name}`];
  }
  if (unit === "milliseconds") {
    // "1.05 s", then "1.05s", so two values the full form tells apart still read apart in the narrowest slot.
    const full = fmt(unit, value), close = full.replace(" ", ""), tight = value < 1000 ? close : `${Number((value / 1000).toFixed(1))}s`;
    return [full, close, tight, value < 1000 ? close : `${Math.round(value / 1000)}s`];
  }
  if (unit === "tokens_per_second") return [fmt(unit, value), fmt(unit, value).replace(" tok", ""), `${Math.round(value)}/s`, `${Math.round(value)}`, ...compact()];
  if (unit === "ratio") return [fmt(unit, value), `${Math.round(value)}×`, ...compact().map((s) => `${s}×`)];
  return [fmt(unit, value), ...compact()];
}
/** The units whose upright bars all take one form; money and token counts keep each bar's own significant digits. */
const SHARED = new Set([...SIZED, "seconds", "milliseconds"]);
/** Upright bar labels for a chart of *values*: a `SHARED` unit takes one form, preferring one that prints no nonzero value
    as zero: the most precise fitting *room* px on every bar, else the most compact; other units fit bar by bar. */
export function uprightFormat(unit: string, values: number[], room: number, font: string): (value: number) => string {
  const pen = measurePen();
  /** Put the label's font on the shared pen, which other charts set to their own. */
  const aim = () => { if (pen) pen.font = `600 12px ${font}`; };
  /** Whether every line of *label* fits the slot. */
  const fits = (label: string) => label.split("\n").every((line) => (pen ? pen.measureText(line).width : line.length * NAME_CHAR) <= room);
  if (!SHARED.has(unit)) return (value) => {
    /** *value*'s most precise label that fits the slot, else its most compact. */
    aim();
    const labels = uprightLabels(unit, value, 0);
    return labels.find(fits) ?? labels.at(-1)!;
  };
  const places = SIZED.has(unit) ? sharedPlaces(unit, values) : 0;
  aim();
  const bars = values.map((value) => uprightLabels(unit, value, places));
  const honest = (bars[0] ?? []).map((_, i) => i).filter((i) => bars.every((labels, k) => !values[k] || /[1-9]/.test(labels[i])));
  const pick = honest.find((i) => bars.every((labels) => fits(labels[i]))) ?? honest.at(-1) ?? 0;
  return /** *value* in the form picked for every bar. */ (value) => uprightLabels(unit, value, places)[pick];
}

/** What the upright bars of *values* in *unit* print with room to spare. */
export const printed = (v: View, unit: string, values: number[]): string[] => values.map(uprightFormat(unit, values, Infinity, v.T.mono));
/** Whether the bars of *values* print two or more different values; equal values are never formatted. */
export const tellsApart = (v: View, unit: string, values: number[]): boolean =>
  values.some((x) => x !== values[0]) && new Set(printed(v, unit, values)).size > 1;

/** The ring's largest size: a layout size that limits no data, keeping the composition card on one 1440x900 screen with the
    lineup collapsed. */
const RING_MAX = 472;
/** The ring's least size beside the bars: a layout size that limits no data. */
const RING_MIN = 320;
/** The ring's share of the row beside the bars at any run group count, as the public page's `RING_SHARE`. Measured live
    there on 2026-11-17, 13 models drew a 352 px ring in a 1254 px row; this share gives that row a 351 px ring as bars join. */
const RING_SHARE = 0.28;
/** The gap between the ring and the bars beside it, in pixels. */
export const ROW_GAP = 40;
/** The px bars beside a sector ring leave it past its size, for the names on both sides: a layout size. */
export const RING_NAMES = 120;
/** A run group's slot under upright bars, least and most: layout sizes that limit no data, since past the least the bars scroll.
    The least is 38 px, as at 40, 16 bars and their names' lean ran 10 px past a 1440 px card (2026-12-22). */
// Review finding (a canvas per run group grows past canvas limits at about a thousand) does not hold: no board has
// come near it, Code rule 12 allows no cap or window without a measured incident, and the ranked charts grow per run group
// the same way (46 px a row).
const SLOT_MIN = 38, SLOT_MAX = 64;
/** The upright plot's left and right sides together, in pixels. */
const BARS_PAD = 16;
/** Every upright plot's height under the means, in pixels, as the public page's `PLOT_MIN`: a layout size that limits no data,
    since a longer name makes the chart taller. The ring beside it is drawn at about 282 px or more. */
const PLOT_HEIGHT = 240;
/** How far each upright name leans off vertical, in degrees: it reads up and a little to the right, ending under its bar. */
const NAME_LEAN = 20;
/** About the px one character of a 12 px upright name takes. */
const NAME_CHAR = 7;
/** The px across each of an upright name's two printed lines. */
const NAME_ROW = 13;
/** The px between the axis and the names. */
const NAME_MARGIN = 10;
/** `NAME_LEAN` in radians. */
const LEAN = (NAME_LEAN * Math.PI) / 180;
/** How far a leaning two-line name of *chars* characters reaches left of its tick, which sits between its lines, in pixels. */
const nameReach = (chars: number) => Math.sin(LEAN) * chars * NAME_CHAR + Math.cos(LEAN) * NAME_ROW;
/** How far a leaning two-line name of *chars* characters drops under its row's top, in pixels. */
const nameDrop = (chars: number) => Math.cos(LEAN) * chars * NAME_CHAR + Math.sin(LEAN) * 2 * NAME_ROW;

/** How the composition card's row is laid out: ring beside the bars or over them, each slot's bar and gap, the px the names
    lean past the bars' left side, the bars' chart and frame widths, the ring's size, and whether the bars scroll. */
export interface RowFit { beside: boolean; slot: number; bar: number; gap: number; lean: number; chart: number; bars: number; ring: number; scrolls: boolean }
/** Fits upright bars of *n* run groups whose names are *chars* long. */
export type Fit = (n: number, chars: number[]) => RowFit;
/** The row for *n* bars named *chars* long, or a *notice*, in *width* px: a ring (when *ringed*) sits left of them if the row holds
    two least rings and the gap, else over them. Bars thin to fit and to leave it *spare* px for names, and scroll only if they must. */
export function rowFit(n: number, width: number, { ringed = true, chars = [], notice = false, spare = 0 }: { ringed?: boolean; chars?: number[]; notice?: boolean; spare?: number } = {}): RowFit {
  // With neither bars nor a notice the ring stands alone, as wide as the row allows, as on the public page.
  const beside = ringed && (n > 0 || notice) && width >= 2 * RING_MIN + ROW_GAP;
  // Review finding (the 320 px ring floor wants a dated incident under Code rule 12) does not hold: main's ring beside the
  // bars had the same floor, since its bars got the row less `RING_MIN` and the gap, and only a long name's lean took the
  // ring under it, to 280 px. It is a layout size that limits no data: the ring draws every slice at any size.
  const sized = Math.min(RING_MAX, Math.max(RING_MIN, Math.round(width * RING_SHARE)));
  const room = beside ? width - sized - ROW_GAP : width;
  /** How far the first names, a *slot* px slot apart, lean past the plot's left side. */
  const reach = (slot: number) => Math.max(0, Math.ceil(Math.max(0, ...chars.map((c, i) => nameReach(c) - slot * (i + 0.5))) - BARS_PAD / 2));
  /** The bars' width in *slot* px slots, the names' lean included, which comes out of the bars' room in every layout. */
  const chartOf = (slot: number) => n * slot + BARS_PAD + reach(slot);
  const aim = beside ? Math.min(room, Math.max(chartOf(SLOT_MIN), room - spare)) : room;
  // The widest slot whose bars fit, never under 38 px. A slot 1 px wider adds *n* px and saves at most *n* px of
  // lean, so the bars never narrow as slots widen, and the first fit, searching down, is the widest.
  let slot = SLOT_MAX;
  while (n && slot > SLOT_MIN && chartOf(slot) > aim) slot--;
  const lean = reach(slot);
  const bar = Math.round(slot * 0.75), chart = n ? n * slot + BARS_PAD + lean : 0, bars = Math.min(chart, room);
  const ring = !ringed ? 0 : beside ? sized : Math.min(RING_MAX, width);
  return { beside, slot, bar, gap: slot - bar, lean, chart, bars, ring, scrolls: chart > bars };
}

/** One ordered bar for an upright bar chart: its run group key and numeric value. */
export interface UprightBarRow { config: string; value: number }

/** Upright linear-from-0 bar chart option sized by *fit*, with rotated two-line labels and slot-fitted top values. */
export function uprightBarOption(
  v: View,
  rows: readonly UprightBarRow[],
  o: { unit: string; bounded: boolean; fit: Fit; missing?: string[]; xAxisTooltip: Option; tip: (index: number) => string },
): Built {
  const ids = rows.map((r) => r.config);
  const bars = {
    type: "bar", barWidth: "62%", emphasis: { itemStyle: { borderColor: v.T.ink, borderWidth: 1.5 } },
    // A negative bar hangs below the line with its lower corners rounded and its value under it.
    data: rows.map((r) => ({
      value: r.value, name: v.m.label[r.config], cfg: r.config,
      itemStyle: { color: v.colorOf(r.config) ?? v.T.grey, borderRadius: r.value < 0 ? [0, 0, 3, 3] : [3, 3, 0, 0], opacity: v.m.cfg[r.config].complete ? 1 : 0.55 },
      ...(r.value < 0 ? { label: { position: "bottom" } } : {}),
    })),
    label: { show: true, position: "top", distance: 4, color: v.T.ink, fontFamily: v.T.mono, fontSize: 12, fontWeight: 600 },
  };
  const chars = ids.map((id) => { const [a, b] = v.m.uprightLabel[id]; return uprightWidthPx(a, b, v.T.font) / NAME_CHAR; });
  const fit = o.fit(ids.length, chars);
  // The names take what the longest needs under the plot, whose height never changes.
  const names = NAME_MARGIN + nameDrop(Math.max(0, ...chars));
  const nonNegative = rows.every((r) => r.value >= 0);
  const format = uprightFormat(o.unit, rows.map((r) => r.value), fit.slot, v.T.mono);
  // A label on two lines needs a second line's room above the tallest bar.
  const top = rows.some((r) => format(r.value).includes("\n")) ? 40 : 26;
  return { h: Math.ceil(top + PLOT_HEIGHT + names), w: fit.chart, fit, missing: o.missing, opt: { ...base(v),
    // The plot starts past the names' lean, and the names stay inside the canvas: the bottom gives way to them.
    grid: { left: BARS_PAD / 2 + fit.lean, right: BARS_PAD / 2, top, bottom: 0, outerBoundsMode: "auto" },
    // Leaning to read up, each label prints model name above muted harness and reasoning.
    xAxis: { type: "category", data: ids.map((id) => v.m.label[id]), triggerEvent: true, tooltip: o.xAxisTooltip, axisTick: { show: false },
      axisLine: { onZero: false, lineStyle: { color: v.T.rule } },
      axisLabel: { interval: 0, rotate: 90 - NAME_LEAN, lineHeight: NAME_ROW, margin: NAME_MARGIN, overflow: "none", formatter: (name: string) => uprightMarkup(v, v.m.byLabel[name]), rich: uprightRich(v) } },
    // A 0 to 1 measure keeps its axis at 0 to 1 with a line every 0.25; any other non-negative measure starts linearly at 0.
    yAxis: { type: "value", min: o.bounded || nonNegative ? 0 : undefined, max: o.bounded ? 1 : undefined, interval: o.bounded ? 0.25 : undefined,
      axisLabel: { show: false }, axisLine: { show: false }, axisTick: { show: false }, splitLine: { lineStyle: { color: v.T.rule, type: "dotted" } } },
    // Unscrolled bars sit in a frame as narrow as they are, so their card takes its own width: beside the ring, against the
    // card's right edge, it opens left over the ring's side; stacked and centred in the row, it centres on the bars.
    tooltip: tooltip(v, { formatter: (p: Params) => o.tip(p.dataIndex), ...(fit.scrolls ? {} : { confine: false, extraCssText: `${(base(v).tooltip as Option).extraCssText}width:max-content;`,
      position: (pt: number[], _p: unknown, _d: unknown, _r: unknown, size: { contentSize: number[]; viewSize: number[] }) =>
        [fit.beside ? pt[0] - size.contentSize[0] - 12 : (size.viewSize[0] - size.contentSize[0]) / 2, pt[1] - size.contentSize[1] / 2] }) }),
    series: [{ ...bars, barWidth: fit.bar,
      label: { ...bars.label, lineHeight: 13, formatter: (p: Params) => format(p.value as number) } }] } };
}

/** One taxonomy axis of a board's sector section. */
export type SectorAxis = NonNullable<View["m"]["d"]["sectors"]>["axes"][number];
/** About the width in pixels of a share label such as "26%" at the ring's 11 px type; a slice's arc shorter than it hides its label. */
const RING_LABEL_PX = 28;
/** The ring's outer edge as a share of its height, least and most, and its hole as a share of that edge. */
const RING_EDGE = [0.225, 0.33] as const, RING_HOLE = 56 / 88;
/** The name column a ring makes room for on each side, and its leader line before the name, in px: layout sizes. */
const RING_NAME = 90, RING_LEAD = 10;

/** One slice of a sector ring: the sector, its primary tasks, its solid colour, and its registry definition. */
export interface SectorSlice { key: string; name: string; tasks: number; color: string; definition?: string }

/** Every sector of one axis as a ring slice in `axis.terms`' stored order (`analyze_sectors` writes most tasks first), then the
    unlabelled tasks in grey; each takes its registry definition from *definitions*, keyed `axis|key`, for the hover card. */
// The ring reads `axis.terms` unfiltered by the lineup, so its slices keep the stored most-tasks-first order.
export function sectorSlices(v: View, axis: SectorAxis, definitions?: ReadonlyMap<string, string>): SectorSlice[] {
  const theme = isDark(v.T) ? "dark" : "light";
  // Colour by place, not by sector: the hues pass only as neighbours in this order (palette checker, 2026-11-06), and the
  // second steps cover the 16 capabilities, the taxonomy's largest ring axis; a longer axis would repeat them by place.
  // Review finding (a 17th slice would meet the first in one hue) does not hold: a ring's terms are the taxonomy's,
  // at most 16 (`TAXONOMY_REGISTRY` has 13 domains and 16 capabilities, and no ring for environments).
  const colours = [...SECTOR_HUES[theme], ...SECTOR_STEP_ORDER.map((step) => SECTOR_SECOND_STEPS[theme][step])];
  return [
    ...axis.terms.map(/** *t*'s slice in the colour of its place. */ (t, i) => ({ key: t.key, name: t.label, tasks: t.tasks,
      color: colours[i % colours.length], definition: definitions?.get(`${axis.axis}|${t.key}`) })),
    ...(axis.unlabelled ? [{ key: "", name: "No label", tasks: axis.unlabelled, color: v.T.grey }] : []),
  ];
}

/** A ring of what one axis is made of, *size* px tall in a *width* px box: each sector a slice sized by its primary tasks,
    named beside it where the name fits and else with its share on it, and a hover card with its definition, tasks and share. */
export function sectorPie(v: View, axis: SectorAxis, size: number, definitions?: ReadonlyMap<string, string>, width = size): Built {
  const slices = sectorSlices(v, axis, definitions);
  const total = slices.reduce((sum, s) => sum + s.tasks, 0);
  if (!total) return empty(v, "No task on this axis carries a label.", size);
  /** *n* tasks as a percentage of the axis's tasks. */
  const share = (n: number) => fmt("percent", n / total);
  // The ring is sized by *size*, so it keeps one size at any group count; a narrow box shrinks it to leave its names room.
  const outer = Math.round(Math.max(size * RING_EDGE[0], Math.min(size * RING_EDGE[1], width / 2 - RING_NAME - RING_LEAD)));
  const inner = Math.round(outer * RING_HOLE), room = Math.floor(width / 2 - outer - RING_LEAD);
  /** Whether every word of *name*, in the form drawn, fits the column beside the ring, so none breaks. */
  const fits = (name: string) => name.split(" ").every((word) => wide(word, 11, v.T.font, 600) <= room);
  // The angle a share's width spans on the ring's middle circle; a narrower slice with no name beside it shows no label.
  const least = (RING_LABEL_PX / ((outer + inner) / 2)) * (180 / Math.PI);
  // A side takes names while their 12 px lines fit its height less 2 px: past that ECharts squeezes two together and hides one,
  // share and all. A shrunk ring also has no room along its curve, so there the names stand in a column at the box's edge.
  const narrow = width / 2 - RING_NAME - RING_LEAD < size * RING_EDGE[1], stacked = [0, 0];
  let passed = 0;
  // A share printed on its slice takes whichever of the text colour and the darker of the page and panel reads better
  // on it, as the landing ring does; the dark page is darker than its panel, the light page lighter.
  const data = slices.map(/** One slice: named beside the ring where the name fits its side, else with its share on it. */ (s) => {
    const side = passed + s.tasks / 2 < total / 2 ? 0 : 1, name = drawnText(s.name);
    const lines = wrapped(`${name} ${share(s.tasks)}`, room, 11, v.T.font, 600);
    passed += s.tasks;
    const slice = { name: s.name, value: s.tasks, definition: s.definition, itemStyle: { color: s.color } };
    if (fits(name) && stacked[side] + lines.length * 12 <= size - 2) {
      stacked[side] += lines.length * 12;
      // The lines go in broken and are left alone: zrender's wrap adds blank lines, and its default cuts one 1 px short of the room.
      return { ...slice, labelLine: { show: true },
        label: { position: "outside", ...(narrow ? { alignTo: "edge", edgeDistance: 0, bleedMargin: 0 } : {}), distanceToLabelLine: 2, color: v.T.ink, width: room, overflow: "none",
          formatter: () => lines.join("\n") } };
    }
    return { ...slice, label: { show: (s.tasks / total) * 360 >= least, color: inkOn(s.color, [darkest([v.T.panel, v.T.bg]), v.T.ink], v.T.panel) } };
  });
  /** A slice's hover card: the sector, what it means, then its tasks and share. */
  const card = (p: Params) => {
    const d = p.data as (typeof data)[number];
    const meaning = d.definition ? `<div style="color:${v.T.muted};margin:-2px 0 6px">${esc(d.definition)}</div>` : "";
    return `<div style="font-weight:600;margin-bottom:6px">${esc(d.name)}</div>${meaning}` + ([["Tasks", String(d.value)], ["Share", share(d.value)]] as const).map(([k, x]) =>
      `<div style="display:flex;justify-content:space-between;gap:18px"><span style="color:${v.T.muted}">${esc(k)}</span><span style="font-family:${v.T.mono}">${esc(x)}</span></div>`).join("");
  };
  return { h: size, opt: { ...base(v), tooltip: tooltip(v, { formatter: card }),
    series: [{ type: "pie", radius: [inner, outer], center: ["50%", "50%"], startAngle: 90, labelLayout: { hideOverlap: true },
      label: { show: true, position: "inside", formatter: (p: { value: number }) => share(p.value), fontSize: 11, lineHeight: 12, fontWeight: 600 },
      labelLine: { show: false, length: 4, length2: 4, lineStyle: { color: v.T.muted } }, itemStyle: { borderColor: v.T.panel, borderWidth: 2 },
      // The slice hovered or picked keeps its colour and grows; with no colour named here ECharts would lighten it.
      emphasis: { scale: true, scaleSize: 6, itemStyle: { color: "inherit" } }, data }] } };
}
