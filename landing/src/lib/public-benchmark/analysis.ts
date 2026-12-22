// The Analysis section of one benchmark's results as one tile: a Domain / Capability switch, a chip per term of that axis,
// its tasks as a ring, and each model's mean score on the picked term as bars. Every value goes in as text or escaped markup.
import { markEdges, watchFrame } from "../data-table.ts";
import { aboutInfo } from "./about.ts";
import { button, el, redraw } from "./dom.ts";
import type { LeaderboardRow, PublicByTaskPart, PublicMeasureRow } from "./leaderboard.ts";

interface AnalysisTerm { label: string; definition: string; }
interface AnalysisMean { mean: number; scored: number; }
/** One term of an axis: its tasks and, once the writer scores them, each model's mean on them, null under five tasks;
 *  `task_keys` names each task it counts by `org/name`, absent from parts stored before them. */
interface AnalysisSector { key: string; tasks: number; task_keys?: string[]; thin?: boolean; means?: (AnalysisMean | null)[]; }
interface AnalysisModel { model: string; harness: string; reasoning: string; unfinished: boolean; }
// The worker's `PublicAnalysis` writes this part and the tests' fixture is one it built, so this shape is the stored one.
// The tile picks one axis at a time, so it leaves the part's `pairs` field unread and the type leaves it out.
/** The `analysis` part as `PublicAnalysis` in `public_benchmark_schemas.py` writes it; `means[i]` belongs to `models[i]`. */
export interface PublicAnalysis {
  terms: { domain: Record<string, AnalysisTerm>; capability: Record<string, AnalysisTerm> };
  domains: AnalysisSector[];
  capabilities?: AnalysisSector[];
  unlabelled: number;
  models: AnalysisModel[];
}
/** The axis the tile breaks tasks down by. */
type Axis = "domain" | "capability";
/** The `org/name` of each task the picked term counts, which the task list lights; null while All is pressed. */
type TermPick = readonly string[] | null;
/** The switch's two buttons, Domain first since the tile opens on it. */
const AXES: { axis: Axis; name: string }[] = [{ axis: "domain", name: "Domain" }, { axis: "capability", name: "Capability" }];
/** *analysis*'s terms on *axis*, most tasks first as the writer lists them; a part written before capabilities has none. */
const sectorsOf = (analysis: PublicAnalysis, axis: Axis) => (axis === "domain" ? analysis.domains : analysis.capabilities ?? []);

/** The calls the section makes on a live chart. */
interface Chart {
  /** Draw *option*, merged into the last one or, with *notMerge*, in its place. */
  setOption(option: object, notMerge?: boolean): void;
  /** Fit the chart to its box. */
  resize(): void;
  /** Run *action*, such as opening or closing a hover card. */
  dispatchAction(action: object): void;
  /** Free the chart and its canvas. */
  dispose(): void;
}

/** What `analysis-charts.ts` exports: ECharts' `init`, with only the pie, bar and hover card registered. */
export interface ChartModule { init(box: HTMLElement): Chart; }
/** Loads the chart module once the section nears the screen. */
export type ChartLoader = () => Promise<ChartModule>;
/** The page's loader: `analysis-charts.ts` as its own chunk, fetched on first call. */
export const loadECharts: ChartLoader = () => import("./analysis-charts.ts");

/** The charts See more opens under the tile, drawn into their host: told each new set of leaderboard rows, and to redraw
 *  when the theme switches. */
export interface MoreView {
  /** Take the leaderboard's *rows*, the *tile*'s groups, whose colours they keep, the measures part's rows, the `bytask`
   *  parts received and the term picked, and redraw. */
  set(rows: LeaderboardRow[], tile: PublicAnalysis["models"], measured?: PublicMeasureRow[], byTasks?: ByTasks, term?: MoreTerm | null): void;
  /** Draw again, as when the theme switches. */
  redraw(): void;
}
/** The `bytask` parts received, by the measure each was asked for; a part is null when the listing has none, and absent until it arrives. */
export type ByTasks = Readonly<Record<string, PublicByTaskPart | null>>;
/** The term picked in the tile, which See more's figures narrow to: the `org/name` of each task it counts, and the tile's
 *  mean on them, `means[i]` belonging to the tile's `models[i]`, or why a thin term has no figures; null while All is pressed. */
export interface MoreTerm { tasks: readonly string[]; means: (AnalysisMean | null)[]; few?: string; }
/** What `analysis-more.ts` exports. */
export interface MoreModule {
  /** Build See more's tiles in *host* of *doc*, drawing with *charts*; By task calls *ask* with the measure it shows. */
  mountMore(doc: Document, host: HTMLElement, charts: ChartModule, ask?: (measure: string) => void): MoreView;
}
/** Loads See more's charts on its first opening. */
export type MoreLoader = () => Promise<MoreModule>;
/** The page's loader: `analysis-more.ts` as its own chunk, fetched when See more first opens. */
export const loadMoreCharts: MoreLoader = () => import("./analysis-more.ts");

/** The model bars' hues, checked as neighbours in this order; the first eight bar rows take them. */
const BAR_HUES = {
  light: ["#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4", "#008300", "#6250d6", "#e34948"],
  dark: ["#3987e5", "#d95926", "#199e70", "#c98500", "#d55181", "#008300", "#9085e9", "#e66767"],
};
/** A second lightness step of each bar hue, for bar rows nine to sixteen: each holds 3:1 against the tile and, by the dataviz
 *  validator, sits at least ΔE 15 (OKLab ×100) from its own hue, and 9.6 under simulated colour blindness, in each theme. */
const SECOND_STEPS = {
  light: ["#184276", "#812c04", "#006745", "#956a25", "#b10463", "#005200", "#8d85ff", "#ac011a"],
  dark: ["#92c1fd", "#feb094", "#20f3ad", "#8a5d17", "#fc8caf", "#3cc637", "#6a49de", "#a24c4b"],
};
/** The order the second steps take slots nine to sixteen, so neighbouring steps stay apart. */
const STEP_ORDER = [1, 3, 4, 5, 0, 2, 6, 7];
// A copy, as the favicon copies the brand mark: `landing/` builds and deploys alone with no shared package, and a change
// to `board-theme.ts` runs landing's tests (`NODE_PACKAGE_INPUTS`), where the shade test fails on any drift.
/** The ring's three neutral greys per theme, the app's `RING_SHADES`: no model bar wears them. */
const RING_SHADES = {
  light: ["#3b3f44", "#5f6368", "#878b90"],
  dark: ["#8b9096", "#b0b4b9", "#d5d8db"],
};
/** The bar hues under 3:1 against the tile, by place; a bar in one is outlined in its second step, which holds 3:1. */
const FAINT_HUES = { light: [2, 3, 4], dark: [] as number[] };
// The row's sizes are layout sizes that limit no data: bars past the frame scroll inside it, and the ring holds every slice.
/** The narrowest and widest bar slot in px, the bar and the gap beside it; with no ring in the row, the widest is *alone*'s.
 *  `alone`: measured at 1440px on 2026-11-15, 64px slots filled 55% of a ring-less tile and left 45% of it empty. */
const SLOT = { min: 38, max: 64, alone: 96 } as const;
/** The share of a slot its bar takes. */
const BAR_SHARE = 0.75;
/** The smallest and largest ring beside the bars, in px; the largest keeps the tile from towering over the page. */
const RING = { min: 320, max: 460 } as const;
/** The ring's share of the row beside the bars, at any bar count. Measured live on 2026-11-17, 13 models drew a
 *  352px ring in a 1254px row; this share gives that row a 351px ring as bars join. */
const RING_SHARE = 0.28;
/** The smallest plot in px, so a small ring never crushes the bars. */
const PLOT_MIN = 240;
/** The px between the ring's space and the bars frame. */
const ROW_GAP = 40;
/** The px the bars' grid keeps at each side. */
const BAR_SIDE = 8;
/** The row's width in px until it is measured. */
export const ROW_UNMEASURED = 1254;
/** The px above the plot, which the means printed over the bars use. */
const BAR_TOP = 26;
/** The degrees each name under the bars leans off upright, its top to the right, still ending under its bar. */
const NAME_LEAN = 20;
/** The px of each of a name's two lines across their run. */
const NAME_LINE = 13;
/** The px between the axis and the names. */
const NAME_GAP = 10;
/** About how many px one character of a name line (12px) and of its harness line (10.5px) runs, where no canvas measures it. */
export const NAME_CHAR = 7.2;
/** See `NAME_CHAR`. */
const META_CHAR = 6.2;
/** The ring's outer edge as a share of its height, least and most, and its hole as a share of that edge, as the app's ring has them. */
const RING_EDGE = [0.225, 0.33] as const, RING_HOLE = 56 / 88;
// Review finding (PR 4366, reserve 77px so the 316px box keeps a 71px ring) does not hold: there 316 / 2 - 90 - 10 = 58 is
// under the least ring, 316 * 0.225 = 71, so the radius is already 45 to 71 and each side 77, as the phone test asserts.
/** The name column a ring makes room for on each side, and its leader line before the name, in px: layout sizes. */
const RING_NAME = 90, RING_LEAD = 10;
/** The px bars beside the ring leave it past its size, for the names on both sides: a layout size. */
const RING_NAMES = 120;
/** The px a slice's printed share needs along the ring; ECharts prints no share on a slice narrower than that. */
const RING_LABEL_PX = 28;
/** The relative luminance above which a slice takes the darker ink for its share; below it, the lighter. */
const DARK_INK_ABOVE = 0.2;

/** The row at *width* px for *rows* bars with *longest* px names, or a *notice*: a ring sized by the width alone, bars right
 *  of it that thin as more join. Bars *alone* take the stacked form, their slots growing up to the *alone* size to fill the width. */
export function analysisLayout(width: number, rows: number, { notice = false, longest = 0, alone = false } = {}) {
  const narrow = alone || width < 2 * RING.min + ROW_GAP;
  const sized = Math.min(RING.max, Math.max(RING.min, Math.round(width * RING_SHARE)));
  const room = narrow ? width : width - sized - ROW_GAP;
  const lean = (NAME_LEAN * Math.PI) / 180;
  // A leaning name drops cos(lean) of its run and reaches sin(lean) of it left of its bar, plus its two lines' half depth.
  const names = longest ? NAME_GAP + Math.ceil(longest * Math.cos(lean) + NAME_LINE * Math.sin(lean)) : 0;
  const reach = longest ? longest * Math.sin(lean) + NAME_LINE * Math.cos(lean) : 0;
  /** The px the bars block keeps left of its first slot so the first name, leaning from a *slot* px slot, stays inside it. */
  const leftOf = (slot: number) => Math.max(BAR_SIDE, Math.ceil(reach - slot / 2));
  /** The bars block's width in *slot* px slots, the first name's lean included. */
  const blockOf = (slot: number) => rows * slot + BAR_SIDE + leftOf(slot);
  // Beside the ring the bars, or a notice, also leave its names room; bars never into scrolling.
  const aim = narrow ? room : Math.min(room, Math.max(blockOf(SLOT.min), room - RING_NAMES));
  // The widest slot whose block fits, never under 38px. A slot 1px wider adds *rows* px and saves at most 1px of
  // lean, so the block never narrows as slots widen, and the first fit, searching down, is the widest.
  let slot = alone ? SLOT.alone : SLOT.max;
  while (rows && slot > SLOT.min && blockOf(slot) > aim) slot--;
  const left = leftOf(slot);
  const barsWidth = blockOf(slot);
  const frameWidth = rows ? Math.min(barsWidth, room) : notice ? room - (narrow ? 0 : RING_NAMES) : 0;
  const stacked = narrow || !frameWidth;
  const ring = stacked ? Math.min(width, RING.max) : sized;
  const least = BAR_TOP + PLOT_MIN + names;
  const height = stacked ? least : Math.max(ring, least);
  // A ring shorter than the bars column is centred against all of it.
  const ringTop = stacked ? 0 : Math.floor((height - ring) / 2);
  return {
    // The ring's box: the row when stacked, else what the bars frame leaves.
    stacked, ring, box: stacked ? width : width - frameWidth - ROW_GAP, slot, bar: Math.round(slot * BAR_SHARE), left, barsWidth, frameWidth, scrolls: barsWidth > frameWidth,
    names, height, plot: height - BAR_TOP - names, ringTop,
  };
}
type Layout = ReturnType<typeof analysisLayout>;

/** Wraps *frame* in the leaderboard's fade host, which fades the right edge while bars sit past it, and marks its edges
 *  on each scroll. The code that sizes the bars calls `markFrame` after each layout. */
export function fadeFrame(doc: Document, frame: HTMLElement): HTMLDivElement {
  frame.addEventListener("scroll", /** Re-mark the frame's edges as it scrolls. */ () => markEdges(frame), { passive: true });
  return el(doc, "div", "tableFade barFade", frame);
}

/** Marks *frame*'s edges and gives its fade host `--bar`, the frame's classic horizontal scrollbar height, so the fade
 *  stops above that scrollbar as the leaderboard's does. The frame has no border, so `offsetHeight - clientHeight` is the scrollbar alone. */
export function markFrame(frame: HTMLElement): void {
  markEdges(frame);
  frame.parentElement?.style.setProperty("--bar", `${Math.max(0, frame.offsetHeight - frame.clientHeight)}px`);
}

/** A hex colour's relative luminance, as WCAG works it out. */
const luminance = (hex: string) => [1, 3, 5].map(at => parseInt(hex.slice(at, at + 2), 16) / 255)
  .map(c => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4)).reduce((sum, c, i) => sum + c * [0.2126, 0.7152, 0.0722][i], 0);

/** *count* tasks in words. */
const tasksText = (count: number) => `${count} ${count === 1 ? "task" : "tasks"}`;
/** A share as the app shows one: one place under 10%, none above. */
const percent = (share: number) => (share === 0 ? "0%" : `${(share * 100).toFixed(share < 0.1 ? 1 : 0)}%`);
const ESCAPES: Record<string, string> = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
/** *text* safe inside a hover card's markup. */
const esc = (text: string) => text.replace(/[&<>"']/g, ch => ESCAPES[ch]);
/** *text* as a label draws it, and so as it is measured: braces, which would end a rich-text span, full width, and line breaks as spaces. */
const drawnText = (text: string) => text.replaceAll("{", "\uFF5B").replaceAll("}", "\uFF5D").replaceAll("\n", " ");
/** *text* as an ECharts rich-text span in *style*. */
const span = (style: string, text: string) => `{${style}|${drawnText(text)}}`;
/** A model group as a bar: its value, its colour slot and its hover card's figures. */
export interface BarRow { model: string; harness: string; reasoning: string; value: number; slot: number; figures: string; }
/** One bar's point: its row, its fill, and a label under a negative bar. */
interface Bar {
  value: number; model: string; harness: string; reasoning: string; figures: string;
  label?: { position: string }; itemStyle: ReturnType<typeof barFill> & { borderRadius: number[] };
}

/** The page's colours and type, read from its tokens so the charts follow the theme. */
export function tokens(section: HTMLElement) {
  const style = section.ownerDocument.defaultView!.getComputedStyle(section);
  /** One token's value. */
  const token = (name: string) => style.getPropertyValue(name).trim();
  const theme = section.ownerDocument.documentElement.dataset.theme === "dark" ? "dark" : "light";
  return {
    bg: token("--bg"), fg: token("--fg"), muted: token("--muted"), rule: token("--rule"), raised: token("--raised"), grid: token("--grid"),
    font: token("font-family"), dark: theme === "dark",
    hues: BAR_HUES[theme], steps: SECOND_STEPS[theme], faint: FAINT_HUES[theme], shades: RING_SHADES[theme],
  };
}
export type Tokens = ReturnType<typeof tokens>;

/** The solid colour of slot *index* among sixteen: a bar hue, then a second step in `STEP_ORDER`, starting over at the
 *  seventeenth. Every bar takes it, so no chart draws a stripe and no fill repeats within sixteen. */
const solid = (index: number, t: Tokens) => {
  const slot = index % (2 * t.hues.length);
  return slot < t.hues.length ? t.hues[slot] : t.steps[STEP_ORDER[slot - t.hues.length]];
};
/** A bar row's fill in slot *index*: its solid colour, and for a faint hue an outline in that hue's second step, so every
 *  bar's edge holds 3:1 against the tile. */
export const barFill = (index: number, t: Tokens) => {
  const slot = index % (2 * t.hues.length);
  return { color: solid(index, t), ...(t.faint.includes(slot) ? { borderColor: t.steps[slot], borderWidth: 2 } : {}) };
};
/** A row's identity: its model, harness and reasoning. */
export const rowKey = (row: { model: string; harness: string; reasoning: string }) => [row.model, row.harness, row.reasoning].join("\u0000");
/** Each row's colour slot by its place in *rows*, from its identity's place among the rows sorted, so a rank or a pick
 *  never moves it; rows with one identity, as two providers of one model have, take the next slots in *rows* order. */
// A row joining or leaving can shift the slots that sort after it. Distinct colours for every row need slots
// from the current rows, since a slot hashed from the identity alone can collide and give two rows one colour.
const rowSlots = (rows: { model: string; harness: string; reasoning: string }[]) => new Map(rows
  .map((row, index) => ({ key: rowKey(row), index }))
  .sort((a, b) => (a.key < b.key ? -1 : a.key > b.key ? 1 : a.index - b.index))
  .map(({ index }, slot) => [index, slot]));

/** The fills a slot can take before they start over, as `barFill` counts them: each bar hue, then its second step. */
const FILLS = BAR_HUES.light.length + SECOND_STEPS.light.length;
/** The colour slot of each of *rows*: the one `rowSlots` gives the same identity in *tile*, so a group keeps its tile colour; a row
 *  the tile lacks, or a further copy of an identity, takes the next slot past the tile's whose fill no row here wears yet. */
export function slotsBeside(tile: Parameters<typeof rowSlots>[0], rows: Parameters<typeof rowSlots>[0]): Map<number, number> {
  const tileSlots = rowSlots(tile);
  const taken = new Map<string, number[]>();
  for (let index = 0; index < tile.length; index += 1) {
    const key = rowKey(tile[index]);
    taken.set(key, [...(taken.get(key) ?? []), tileSlots.get(index)!]);
  }
  const order: number[] = [];
  for (const [index, slot] of rowSlots(rows)) order[slot] = index;
  const slots = new Map<number, number>();
  for (const index of order) {
    const slot = taken.get(rowKey(rows[index]))?.shift();
    if (slot !== undefined) slots.set(index, slot);
  }
  const worn = new Set([...slots.values()].map(/** *slot*'s fill. */ slot => slot % FILLS));
  let next = tile.length;
  for (const index of order.filter(/** Whether row *index* has no tile slot. */ index => !slots.has(index))) {
    // Once every fill is worn, as at a seventeenth group, the slots start over as the tile's own seventeenth row does.
    const free = Array.from({ length: FILLS }, /** The slot *step* past `next`. */ (_, step) => next + step)
      .find(/** Whether *slot*'s fill is unworn. */ slot => !worn.has(slot % FILLS)) ?? next;
    slots.set(index, free);
    worn.add(free % FILLS);
    next = free + 1;
  }
  return slots;
}

/** A hover card's frame in the page's raised panel. */
export function tipFrame(t: Tokens) {
  return {
    confine: true, backgroundColor: t.raised, borderColor: t.rule, borderWidth: 1, padding: [10, 12], className: "chartTip",
    textStyle: { color: t.fg, fontFamily: t.font, fontSize: 13 },
    extraCssText: "max-width: min(280px, 80vw); border-radius: 8px; box-shadow: 0 6px 20px rgb(10 26 44 / 14%);",
  };
}

/** A hover card: a title, a line of muted text, and its figures. */
export const card = (title: string, text: string, figures: string) =>
  `<strong class="tipTitle">${esc(title)}</strong><span class="tipText">${esc(text)}</span><span class="tipFigures">${esc(figures)}</span>`;

/** Whether the reader asked for less motion. */
export const stillMotion = (doc: Document) => doc.defaultView?.matchMedia?.("(prefers-reduced-motion: reduce)").matches === true;

/** A term's label on *axis*; the writer words every key it lists. */
const labelOf = (analysis: PublicAnalysis, axis: Axis, key: string) => analysis.terms[axis][key].label;
/** Each model with a mean on *sector*, best first; a model with none has no bar. */
const scores = (analysis: PublicAnalysis, sector: AnalysisSector) => analysis.models
  .flatMap((model, index) => (sector.means?.[index] ? [{ ...model, ...sector.means[index]!, index }] : []))
  .sort((a, b) => b.mean - a.mean);

/** A table named *label* in *doc* with *heads* over one row per model group, its name heading its *cells*: a chart's text
 *  for a screen reader. */
export function modelTable(doc: Document, label: string, heads: string[],
  rows: { model: string; harness: string; reasoning: string; cells: string[] }[]): HTMLTableElement {
  const table = el(doc, "table", "",
    el(doc, "thead", "", el(doc, "tr", "", ...heads.map(/** A header cell reading *text*. */ text => el(doc, "th", "", text)))),
    el(doc, "tbody", "", ...rows.map(/** *row* as a table row: its group as the row header, then its cells. */ row => {
      const head = el(doc, "th", "", row.model, el(doc, "span", "", `${row.harness} · ${row.reasoning}`));
      head.setAttribute("scope", "row");
      return el(doc, "tr", "", head, ...row.cells.map(/** A data cell reading *cell*. */ cell => el(doc, "td", "", cell)));
    })));
  table.setAttribute("aria-label", label);
  return table;
}

/** *shown*'s scores as a table in *doc*: the bars' text for a screen reader, and shown in their place when the charts fail. */
const scoreRows = (doc: Document, shown: Shown) =>
  modelTable(doc, shown.label, ["Model", "Mean score", "Scored tasks"],
    shown.rows.map(/** *row* with its mean and scored tasks as cells. */ row => ({ ...row, cells: [row.mean.toFixed(2), `${row.scored} of ${shown.tasks}`] })));

/** One slice of the ring: a term, its tasks, its colour and where its label goes. */
interface Slice { name: string; value: number; key: string; itemStyle: object; label: object; labelLine?: object; emphasis?: object; }

/** The ring, *size* px tall in a *width* px box: one slice per term of *axis* sized by its tasks, named beside it where the
 *  name fits and else with its share on it, the picked term *pick* outlined, and a hover or tap card with its definition. */
function pieOption(analysis: PublicAnalysis, axis: Axis, t: Tokens, pick: string | null, size: number, width: number,
  pen: CanvasRenderingContext2D | null, animate: boolean) {
  const sectors = sectorsOf(analysis, axis);
  const sum = sectors.reduce((count, sector) => count + sector.tasks, 0);
  /** *tasks* as a share of the ring. */
  const share = (tasks: number) => percent(sum ? tasks / sum : 0);
  // The ring is sized by *size*, so it keeps one size at any bar count; a narrow box shrinks it to leave its names room.
  const outer = Math.round(Math.max(size * RING_EDGE[0], Math.min(size * RING_EDGE[1], width / 2 - RING_NAME - RING_LEAD)));
  const inner = Math.round(outer * RING_HOLE), room = Math.floor(width / 2 - outer - RING_LEAD);
  if (pen) pen.font = `600 11px ${t.font}`;
  /** The px *text* prints in the names' face, estimated where there is no canvas. */
  const run = (text: string) => (pen ? pen.measureText(text).width : text.length * NAME_CHAR);
  /** Whether every word of *name*, in the form drawn, fits the column beside the ring, so none breaks. */
  const fits = (name: string) => name.split(" ").every(word => run(word) <= room);
  /** *text* broken at its spaces into lines that each fit that column. */
  const wrap = (text: string) => text.split(" ").reduce<string[]>(/** *done* with *word* on its last line, or a new one. */ (done, word) => {
    const joined = done.length ? `${done.at(-1)} ${word}` : word;
    return done.length && run(joined) <= room ? [...done.slice(0, -1), joined] : [...done, word];
  }, []);
  // The angle a share's width spans on the ring's middle circle; a narrower slice with no name beside it shows no label.
  const least = (RING_LABEL_PX / ((outer + inner) / 2)) * (180 / Math.PI);
  // A side takes names while their 12 px lines fit its height less 2 px: past that ECharts squeezes two together and hides one,
  // share and all. A shrunk ring also has no room along its curve, so there the names stand in a column at the box's edge, as in the app.
  const narrow = width / 2 - RING_NAME - RING_LEAD < size * RING_EDGE[1], stacked = [0, 0];
  let passed = 0;
  const data = sectors.map(/** One slice: named beside the ring where the name fits its side, else with its share on it. */ (sector, index): Slice => {
    // The pick is drawn as the slice's own outline, so it stays while another slice is hovered.
    const outline = sector.key === pick ? { borderColor: t.fg, borderWidth: 3 } : {};
    // Shades cycle by place; a last slice that would meet the first in one shade takes the second.
    const meets = index > 0 && index === sectors.length - 1 && index % t.shades.length === 0;
    const color = t.shades[meets ? 1 : index % t.shades.length];
    const name = labelOf(analysis, axis, sector.key), drawn = drawnText(name);
    const slice = { name, value: sector.tasks, key: sector.key, itemStyle: { color, ...outline } };
    const side = passed + sector.tasks / 2 < sum / 2 ? 0 : 1, lines = wrap(`${drawn} ${share(sector.tasks)}`);
    passed += sector.tasks;
    if (fits(drawn) && stacked[side] + lines.length * 12 <= size - 2) {
      stacked[side] += lines.length * 12;
      // The lines go in broken and are left alone: zrender's wrap adds blank lines, and its default cuts one 1 px short of the room.
      return { ...slice, labelLine: { show: true },
        label: { position: "outside", ...(narrow ? { alignTo: "edge", edgeDistance: 0, bleedMargin: 0 } : {}), distanceToLabelLine: 2, color: t.fg, width: room, overflow: "none",
          formatter: () => lines.join("\n") } };
    }
    // A share on its slice takes the theme's darkest or lightest token, whichever reads better on it.
    const [darker, lighter] = t.dark ? [t.bg, t.fg] : [t.fg, t.raised];
    const ink = luminance(color) > DARK_INK_ABOVE ? darker : lighter;
    return { ...slice, label: { show: sum > 0 && (sector.tasks / sum) * 360 >= least, color: ink }, emphasis: { label: { color: t.raised } } };
  });
  return {
    animation: animate,
    tooltip: {
      ...tipFrame(t), show: true, trigger: "item", triggerOn: "mousemove|click",
      formatter: (point: { data: Slice }) => {
        const term = analysis.terms[axis][point.data.key];
        return card(term.label, term.definition, `${tasksText(point.data.value)} · ${share(point.data.value)}`);
      },
    },
    series: [{
      type: "pie", id: "sectors", radius: [inner, outer], center: ["50%", "50%"], startAngle: 90, cursor: "default",
      labelLayout: { hideOverlap: true },
      label: { show: true, position: "inside", fontFamily: t.font, fontSize: 11, lineHeight: 12, fontWeight: 600, formatter: (point: { data: Slice }) => share(point.data.value) },
      labelLine: { show: false, length: 4, length2: 4, lineStyle: { color: t.muted } },
      itemStyle: { borderColor: t.raised, borderWidth: 2 },
      // The slice under the pointer takes the text colour, which no grey of the ring is, as in the app.
      emphasis: { scale: true, scaleSize: 5, itemStyle: { color: t.fg } }, data,
    }],
  };
}

/** The px the longest name line under *rows* runs in *font*, of each row's name and harness line, measured by *pen*. */
export function longestName(rows: { model: string; harness: string; reasoning: string }[], font: string, pen: CanvasRenderingContext2D | null) {
  /** The px *text* runs at *size* and *weight*, or its estimate where there is no canvas. */
  const run = (text: string, size: number, weight: number, perChar: number) => {
    if (!pen) return text.length * perChar;
    pen.font = `${weight} ${size}px ${font}`;
    return pen.measureText(drawnText(text)).width;
  };
  return Math.max(0, ...rows.map(row =>
    Math.max(run(row.model, 12, 600, NAME_CHAR), run(`${row.harness} · ${row.reasoning}`, 10.5, 400, META_CHAR))));
}

/** A canvas pen in *doc* to measure names in the page's own font; a page with none, as in tests, estimates them. */
export function namePen(doc: Document): CanvasRenderingContext2D | null {
  try {
    return doc.createElement("canvas").getContext("2d");
  } catch {
    return null;
  }
}

/** The two rich-text styles a model group's name takes, set to *align*: its model, then its harness and reasoning in `muted`. */
export const nameRich = (t: Tokens, align: string) => ({
  name: { color: t.fg, fontFamily: t.font, fontSize: 12, fontWeight: 600, align },
  meta: { color: t.muted, fontFamily: t.font, fontSize: 10.5, align },
});
/** A model group's name as its two rich-text lines. */
export const groupName = (row: { model: string; harness: string; reasoning: string }) =>
  [span("name", row.model), span("meta", `${row.harness} · ${row.reasoning}`)].join("\n");
/** *row*'s name as one rich-text line: its model, then its harness where another of *rows* shares the model, then its
 *  reasoning where another shares both. */
export function shortName(row: { model: string; harness: string; reasoning: string }, rows: typeof row[]): string {
  const models = rows.filter(/** Whether *other* has this model. */ other => other.model === row.model);
  const harnesses = models.filter(/** Whether *other* has this harness too. */ other => other.harness === row.harness);
  if (models.length < 2) return span("name", row.model);
  const extra = harnesses.length < 2 ? [row.harness] : [row.harness, row.reasoning];
  return [span("name", row.model), span("meta", extra.join(" · "))].join(" ");
}

/** The bars, upright in *rows*' order from the left: each in its slot's own fill, its value printed by *print* above it
 *  (below a negative one) and its model, harness and reasoning leaning up beneath, ending under it, on a value axis set by *axis*. */
export function barOption(rows: BarRow[], t: Tokens, size: { bar: number; left: number; names: number },
  { animate, print, axis }: { animate: boolean; print: (value: number) => string; axis: { min?: number; max?: number; interval?: number } }) {
  const { bar, left, names } = size;
  return {
    animation: animate,
    // The names get their own measured band, so the value-label band, plot and names fill the box `analysisLayout` sized.
    grid: { left, right: BAR_SIDE, top: BAR_TOP, bottom: names, containLabel: false },
    xAxis: {
      type: "category", data: rows.map((_, index) => String(index)), axisTick: { show: false }, axisLine: { onZero: false, lineStyle: { color: t.rule } },
      axisLabel: {
        interval: 0, rotate: 90 - NAME_LEAN, lineHeight: NAME_LINE, margin: NAME_GAP,
        formatter: /** The name under bar *index*. */ (_value: string, index: number) => groupName(rows[index]),
        rich: nameRich(t, "right"),
      },
    },
    yAxis: {
      type: "value", ...axis, axisLabel: { show: false }, axisLine: { show: false }, axisTick: { show: false },
      splitLine: { lineStyle: { color: t.grid, type: "dotted" } },
    },
    tooltip: {
      ...tipFrame(t), trigger: "item",
      formatter: /** The hover card for bar *point*. */ (point: { data: Bar }) => card(point.data.model, `${point.data.harness} · ${point.data.reasoning}`, point.data.figures),
    },
    series: [{
      type: "bar", id: "bars", barWidth: bar,
      label: { show: true, position: "top", distance: 4, color: t.fg, fontFamily: t.font, fontSize: 12, fontWeight: 600, formatter: /** Bar *point*'s value as printed above it. */ (point: { value: number }) => print(point.value) },
      data: rows.map((row): Bar => ({
        value: row.value, model: row.model, harness: row.harness, reasoning: row.reasoning, figures: row.figures,
        itemStyle: { ...barFill(row.slot, t), borderRadius: row.value < 0 ? [0, 0, 3, 3] : [3, 3, 0, 0] },
        ...(row.value < 0 ? { label: { position: "bottom" } } : {}),
      })),
    }],
  };
}

/** What the picked chip draws: the bars' table name, the tasks a score is out of, why it has no scores when its term is thin, and
 *  each scored group, best first, with its mean, its scored tasks and its tile colour slot. */
interface Shown { label: string; tasks: number; few?: string; rows: { model: string; harness: string; reasoning: string; mean: number; scored: number; slot: number }[] }

/** Why *sector* of *axis* draws no scores, when the build marked it thin. */
const fewTasks = (analysis: PublicAnalysis, axis: Axis, sector: AnalysisSector) =>
  (sector.thin ? `${labelOf(analysis, axis, sector.key)} has ${tasksText(sector.tasks)}, too few to compare models on.` : undefined);

/** The groups with a mean on *sector* of *axis*, best first, each in its tile colour; none on a thin one. */
function sectorShown(analysis: PublicAnalysis, axis: Axis, sector: AnalysisSector): Shown {
  const slots = rowSlots(analysis.models);
  return { label: `Mean score by model on ${labelOf(analysis, axis, sector.key)}`, tasks: sector.tasks, few: fewTasks(analysis, axis, sector),
    rows: sector.thin ? [] : scores(analysis, sector).map(/** *row* with its tile colour slot. */ row => ({ ...row, slot: slots.get(row.index)! })) };
}

/** The All chip: each leaderboard row with a mean score, the one the leaderboard prints, best first, in the colour its tile
 *  group wears, scored on its covered tasks of the benchmark's. */
function allShown(analysis: PublicAnalysis, board: LeaderboardRow[]): Shown {
  // All ranks as the leaderboard does, so it reads the rows' own means and covered tasks; every row's task_count is
  // the benchmark's (`_public_row`), and a rows change redraws All in `set`.
  const slots = slotsBeside(analysis.models, board);
  return { label: "Mean score by model", tasks: board[0]?.task_count ?? 0,
    rows: board.flatMap(/** Row *index* as a bar, or none without a mean score. */ (row, index) => (row.mean_score === null ? [] : [{
      model: row.model, harness: row.harness, reasoning: row.reasoning, mean: row.mean_score, scored: row.covered_tasks, slot: slots.get(index)!,
    }])).sort(/** Best first. */ (a, b) => b.mean - a.mean) };
}

/** *shown*'s bars: one per scored group, best mean first, each in its row's colour, on a 0 to 1 axis while every mean is a
 *  0 to 1 score. */
function meanOption(shown: Shown, t: Tokens, { size, animate }: { size: Layout; animate: boolean }) {
  const rows = shown.rows.map(/** *row* as a bar: its mean, its tile colour and its hover figures. */ (row): BarRow => ({
    ...row, value: row.mean, figures: `Mean score ${row.mean.toFixed(2)} · ${row.scored} of ${tasksText(shown.tasks)} scored`,
  }));
  // A 0 to 1 score keeps its axis from 0 to 1 with a gridline every 0.25. Any other score leaves both ends to the
  // chart, whose axis still holds 0, so a negative bar stays on the plot.
  const bounded = rows.every(/** Whether *row*'s mean lies from 0 to 1. */ row => row.value >= 0 && row.value <= 1);
  return barOption(rows, t, size, {
    animate, print: /** *value* to two places. */ value => value.toFixed(2), axis: bounded ? { min: 0, max: 1, interval: 0.25 } : {},
  });
}

/** *bar* as a figure, where a chart would hold it alone: *value* in large type, its model beside its bar's colour, and *facts*.
 *  The chart's table reads the same to a screen reader, so the figure is hidden from one. */
export function oneFigure(doc: Document, t: Tokens, bar: Omit<BarRow, "value" | "figures">, value: string, facts: string): HTMLDivElement {
  const swatch = el(doc, "i", ""), fill = barFill(bar.slot, t);
  swatch.style.background = fill.color;
  if (fill.borderColor) swatch.style.border = `${fill.borderWidth}px solid ${fill.borderColor}`;
  const node = el(doc, "div", "oneFigure", el(doc, "strong", "", value), el(doc, "p", "", swatch, bar.model), el(doc, "p", "figureFacts", `${bar.harness} · ${bar.reasoning}`),
    ...(facts ? [el(doc, "p", "figureFacts", facts)] : []));
  node.setAttribute("aria-hidden", "true");
  return node;
}


/** A down chevron in the page's one icon stroke, hidden from screen readers. */
function chevron(doc: Document): SVGSVGElement {
  const svg = doc.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 16 16");
  svg.setAttribute("aria-hidden", "true");
  const path = doc.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", "M4 6l4 4 4-4");
  svg.append(path);
  return svg;
}

/** The section, hidden until an `analysis` part arrives, with `set` taking each new one and the leaderboard's rows;
 *  *onPick* is told each new pick. */
export function mountAnalysis(doc: Document, loadCharts: ChartLoader, loadMore: MoreLoader = loadMoreCharts,
  askByTask: (measure: string) => void = () => {}, onPick: (pick: TermPick) => void = () => {}) {
  let data: PublicAnalysis | null = null;
  let byTasks: ByTasks = {};
  // The picked term as See more reads it, and its text, which tells whether it changed.
  let term: MoreTerm | null = null;
  let shownTerm: string | null = null;
  let axis: Axis = "domain";
  // The picked term on `axis`, or null for All.
  let picked: string | null = null;
  // The tasks `onPick` was last told, null for none.
  let told: TermPick = null;
  let shown: string | null = null;
  let board: LeaderboardRow[] = [];
  let measuredRows: PublicMeasureRow[] = [];
  let shownBoard: string | null = null;
  let shownMeasured: string | null = null;
  let more: MoreView | null = null;
  let opening = false;
  let reopened = false;
  let charts: { pie: Chart; bar: Chart } | null = null;
  let asked = false;
  let loaded = false;
  let failed = false;

  const total = el(doc, "strong", "");
  const pieBox = el(doc, "div", "pieChart");
  // The domain table reads the ring's figures, so the ring is hidden from screen readers.
  const pieFrame = el(doc, "div", "pieFrame", pieBox, el(doc, "div", "pieTotal", total, el(doc, "span", "", "labelled tasks")));
  pieFrame.setAttribute("aria-hidden", "true");
  const switcher = el(doc, "div", "pairChips axisSwitch");
  switcher.setAttribute("role", "group");
  switcher.setAttribute("aria-label", "Tasks by");
  const chips = el(doc, "div", "pairChips");
  chips.setAttribute("role", "group");
  const noPairs = el(doc, "div", "");
  const barBox = el(doc, "div", "barChart");
  barBox.setAttribute("aria-hidden", "true");
  // The frame scrolls the bars sideways when the row is narrower than their slots, so the page never does.
  const barFrame = el(doc, "div", "barFrame", barBox);
  // Each table sits in a block that carries `srOnly`: a table ignores the 1px clip and would widen a phone's page.
  const scoreTable = el(doc, "div", "srOnly");
  const domainTable = el(doc, "div", "srOnly");

  /** Every term on the shown axis, most tasks first, ties in the writer's order. */
  const ordered = (analysis: PublicAnalysis) => [...sectorsOf(analysis, axis)].sort((a, b) => b.tasks - a.tasks);
  /** What the tile shows from *analysis*: the axis's chips, the picked term (none for All, or for a pick a rebuild
   *  dropped), and the bars that chip draws; an axis with no scored term draws no chip and no bars. */
  const showing = (analysis: PublicAnalysis) => {
    // A part written before capabilities has only the domain axis, so a reader on Capability is moved back to Domain.
    if (!sectorsOf(analysis, axis).length) axis = "domain";
    const listed = ordered(analysis);
    const sector = listed.find(/** Whether *each* is the reader's pick. */ each => each.key === picked);
    return { listed, sector, shown: listed.length ? (sector ? sectorShown(analysis, axis, sector) : allShown(analysis, board)) : null };
  };
  const row = el(doc, "div", "analysisRow", pieFrame, el(doc, "div", "barColumn", noPairs, fadeFrame(doc, barFrame), scoreTable));
  // The gap `analysisLayout` subtracts is the one the row draws, so the columns always fit the row.
  row.style.columnGap = `${ROW_GAP}px`;
  const pen = namePen(doc);
  // See more's charts and their code arrive on its first opening; until then the host stays empty.
  const moreHost = el(doc, "div", "analysisMore");
  moreHost.id = "analysisMore";
  moreHost.hidden = true;
  // One control under the tiles: closed it sits under the tile, open under the last chart, its chevron turned by CSS.
  const moreLabel = el(doc, "span", "", "See more");
  const moreButton = button(doc, "moreButton", "", /** Open or close See more. */ () => toggleMore());
  moreButton.replaceChildren(moreLabel, chevron(doc));
  moreButton.setAttribute("aria-expanded", "false");
  moreButton.setAttribute("aria-controls", moreHost.id);
  // The tile's (i) is the app composition card's, whose key is reward.
  const heading = aboutInfo(doc);
  heading.show("reward", "Mean reward");
  const section = el(doc, "section", "analysisSection",
    el(doc, "h2", "", "Analysis", heading.node),
    el(doc, "div", "analysisTile", switcher, chips, row, domainTable), moreHost, moreButton);
  section.hidden = true;

  /** Show See more's host *open* or closed, its button saying which. */
  function showMore(open: boolean): void {
    moreHost.hidden = !open;
    moreLabel.textContent = open ? "See less" : "See more";
    moreButton.setAttribute("aria-expanded", String(open));
  }

  /** Open or close See more, loading its charts the first time it opens and redrawing them on each later opening. */
  function toggleMore(): void {
    const open = Boolean(moreHost.hidden);
    // Closing from the bottom pulls the button up past the charts; the page scrolls with it, so it stays in view.
    const before = moreButton.getBoundingClientRect().top;
    showMore(open);
    if (!open) doc.defaultView!.scrollBy({ top: moreButton.getBoundingClientRect().top - before, behavior: "instant" });
    if (open && !more) void openMore();
    else if (open) more?.redraw();
  }

  /** Load See more's module and the chart module, then draw its charts from the held rows; a failed load closes See more
   *  and loads again on the next opening, or as it fails if the visitor reopened See more during the load. */
  async function openMore(): Promise<void> {
    if (opening) {
      reopened = true;
      return;
    }
    opening = true;
    reopened = false;
    try {
      const [module, echarts] = await Promise.all([loadMore(), loadCharts()]);
      more = module.mountMore(doc, moreHost, echarts, askByTask);
    } catch (error) {
      console.error("The Analysis section cannot open its further charts", error);
      moreHost.replaceChildren();
    } finally {
      opening = false;
    }
    if (more) return more.set(board, data?.models ?? [], measuredRows, byTasks, term);
    if (reopened && !moreHost.hidden) return openMore();
    showMore(false);
  }

  /** The terms of the shown axis as a table: the ring's text for a screen reader, and shown in its place when the charts fail. */
  function sectorRows(analysis: PublicAnalysis, sum: number): HTMLTableElement {
    const name = AXES.find(each => each.axis === axis)!.name;
    const body = sectorsOf(analysis, axis).map(sector => {
      const term = analysis.terms[axis][sector.key];
      const head = el(doc, "th", "", term.label, el(doc, "span", "srOnly", term.definition));
      head.setAttribute("scope", "row");
      return el(doc, "tr", "", head, el(doc, "td", "num", String(sector.tasks)), el(doc, "td", "num", percent(sum ? sector.tasks / sum : 0)));
    });
    const table = el(doc, "table", "domainTable", el(doc, "thead", "", el(doc, "tr", "", ...[name, "Tasks", "Share"].map(text => {
      const cell = el(doc, "th", text === name ? "" : "num", text);
      cell.setAttribute("scope", "col");
      return cell;
    }))), el(doc, "tbody", "", ...body));
    table.setAttribute("aria-label", `Tasks by ${name.toLowerCase()}`);
    return table;
  }

  /** Tell `onPick` the tasks of the term on screen when they change: none while All is pressed or no part is drawn; See more
   *  is told the term and its means when either changes, and takes All's figures for a part that names no tasks. */
  function tell(): void {
    const sector = data && picked !== null ? sectorsOf(data, axis).find(/** Whether *each* is the pick. */ each => each.key === picked) : undefined;
    const moreTerm: MoreTerm | null = sector?.task_keys ? { tasks: sector.task_keys, means: sector.means ?? [], few: fewTasks(data!, axis, sector) } : null;
    const termText = JSON.stringify(moreTerm);
    if (termText !== shownTerm) {
      shownTerm = termText;
      term = moreTerm;
      more?.set(board, data?.models ?? [], measuredRows, byTasks, term);
    }
    const pick: TermPick = sector ? sector.task_keys ?? [] : null;
    const last = told;
    // Review (pre-push, an O(n) compare where identity would do) does not hold: Zero may hand `set` a fresh copy of an
    // unchanged part, so identity would redraw the task list on every leaderboard update; the compare reads a term's
    // keys once per draw, and a rebuild that reorders them costs one redraw.
    if (pick === last || (pick && last && pick.length === last.length && pick.every(/** Whether the last list told has *name* in the same place. */ (name, at) => name === last[at]))) return;
    told = pick;
    onPick(pick);
  }

  /** Draw the section from the current part: its switch, chips and tables now, its charts once they have loaded. */
  function render(): void {
    if (!data) return;
    const analysis = data;
    const { listed, sector, shown } = showing(analysis);
    const sum = sectorsOf(analysis, axis).reduce((count, each) => count + each.tasks, 0);
    // What is on screen becomes the pick, so an update that reorders or resizes terms leaves it in place.
    picked = sector?.key ?? null;
    tell();
    const scored = Boolean(shown?.rows.length);
    total.textContent = String(sum);
    redraw(domainTable, sectorRows(analysis, sum));
    // The switch shows only when the part has both axes; switching returns the chips to All.
    const axes = AXES.filter(each => sectorsOf(analysis, each.axis).length > 0);
    redraw(switcher, ...(axes.length > 1 ? axes : []).map(each => {
      const choice = button(doc, "pairChip", each.name, () => { axis = each.axis; picked = null; render(); });
      choice.setAttribute("aria-pressed", String(each.axis === axis));
      choice.dataset.focus = `axis:${each.axis}`;
      return choice;
    }));
    switcher.hidden = axes.length < 2;
    chips.setAttribute("aria-label", AXES.find(each => each.axis === axis)!.name);
    // All comes first, its count the benchmark's tasks once the leaderboard has come, then the axis's terms; All is no
    // term, so it has no slice of its own.
    const all = { key: null, name: "All", tasks: board[0]?.task_count, thin: false };
    const options = listed.length ? [all, ...listed.map(/** *each* as a chip. */ each =>
      ({ key: each.key as string | null, name: labelOf(analysis, axis, each.key), tasks: each.tasks, thin: Boolean(each.thin) }))] : [];
    redraw(chips, ...options.map(each => {
      // A term's chip, never All's, is marked `term` so its pressed state takes the pink of the rows it lights.
      const chip = button(doc, `pairChip${each.thin ? " thin" : ""}${each.key === null ? "" : " term"}`, each.name, () => { picked = each.key; render(); });
      if (each.tasks !== undefined) chip.append(" ", el(doc, "span", "pairCount", String(each.tasks)));
      chip.setAttribute("aria-label", each.tasks === undefined ? each.name : `${each.name}, ${tasksText(each.tasks)}`);
      chip.setAttribute("aria-pressed", String(each.key === picked));
      chip.dataset.focus = `term:${axis}:${each.key ?? "all"}`;
      // The ring's card opens only under a pointer, so a chip reached by keyboard opens its term's card instead.
      const slice = sectorsOf(analysis, axis).findIndex(/** Whether *term* is this chip's. */ term => term.key === each.key);
      chip.addEventListener("focus", () => {
        if (!charts || slice < 0 || !chip.matches(":focus-visible")) return;
        // A card on a ring off the screen cannot be read, so the ring comes into view first.
        const ring = pieFrame.getBoundingClientRect();
        if (ring.top < 0 || ring.bottom > doc.defaultView!.innerHeight) pieFrame.scrollIntoView({ block: "nearest" });
        charts.pie.dispatchAction({ type: "showTip", seriesIndex: 0, dataIndex: slice });
      });
      chip.addEventListener("blur", () => charts?.pie.dispatchAction({ type: "hideTip" }));
      return chip;
    }));
    const empty = shown && !scored ? shown.few ?? "No model has a score yet." : null;
    // Review finding (PR 4345, count a figure's coverage out of the group's own scored tasks) does not hold: that prints "4 of 4",
    // where "4 of 5 tasks scored" is the group's scored tasks out of the term's, as the bars' hover and the scores table say.
    const lone = shown?.rows.length === 1 && !failed ? shown.rows[0] : null;
    noPairs.replaceChildren(...(empty ? [el(doc, "p", "noPairs", empty)] : []),
      ...(lone ? [oneFigure(doc, tokens(section), lone, lone.mean.toFixed(2), `Mean score · ${lone.scored} of ${tasksText(shown!.tasks)} scored`)] : []));
    // Charts that cannot load or start leave the domains and scores as visible tables and the empty ring hidden.
    pieFrame.hidden = failed;
    barBox.hidden = !shown || shown.rows.length < 2 || failed;
    barFrame.hidden = barBox.hidden;
    domainTable.className = failed ? "domainTableWrap" : "srOnly";
    scoreTable.className = failed ? "scoreTable" : "srOnly";
    scoreTable.replaceChildren(...(shown && scored ? [scoreRows(doc, shown)] : []));
    // The row is laid out before the charts start, so ECharts never starts on a zero-height box.
    paint(analysis, sector, shown, place(shown));
  }

  /** Draw the ring at *layout*'s size with *sector* outlined, and *shown*'s bars, once the charts have loaded. */
  function paint(analysis: PublicAnalysis, sector: AnalysisSector | undefined, shown: Shown | null, layout: ReturnType<typeof place>): void {
    if (!charts) return;
    const t = tokens(section);
    charts.pie.resize();
    charts.pie.setOption(pieOption(analysis, axis, t, sector?.key ?? null, layout.ring, layout.box, pen, !stillMotion(doc)));
    if (shown && shown.rows.length > 1) drawBar(shown, t, layout);
  }

  /** Lay the row out for *shown*'s bars, or the notice or one figure in their place: the bars frame's column, the ring's size and offset,
   *  and the bar box a slot per bar wide and as tall as `analysisLayout` makes the column. */
  function place(shown: Shown | null) {
    const rows = shown && shown.rows.length > 1 ? shown.rows : [];
    const longest = rows.length ? longestName(rows, tokens(section).font, pen) : 0;
    const layout = analysisLayout(row.clientWidth || ROW_UNMEASURED, rows.length, { notice: noPairs.childElementCount > 0, longest });
    // Failed charts leave only the tables, which take the row's whole width.
    row.style.gridTemplateColumns = layout.stacked || failed ? "minmax(0, 1fr)" : `minmax(0, 1fr) ${layout.frameWidth}px`;
    pieFrame.style.width = `${layout.box}px`;
    pieFrame.style.height = `${layout.ring}px`;
    pieFrame.style.marginTop = `${layout.ringTop}px`;
    if (shown) {
      barBox.style.width = `${layout.barsWidth}px`;
      barBox.style.height = `${layout.height}px`;
    }
    // Review finding (markEdges and drawBar both write tabindex) does not hold: the frame is `frameWidth` wide and the bar
    // box `barsWidth`, so the frame overflows exactly when `layout.scrolls`, and both writers agree.
    markFrame(barFrame);
    return layout;
  }

  /** Draw *shown*'s bars in the bar chart at *layout*'s bar width. */
  function drawBar(shown: Shown, t: Tokens, layout: Layout): void {
    // A frame that scrolls takes keyboard focus so its arrows scroll it, and a focus stop needs a name. The chart inside
    // stays hidden from screen readers because the scores table, named the same, already reads them every score.
    if (layout.scrolls) {
      barFrame.tabIndex = 0;
      barFrame.setAttribute("role", "group");
      barFrame.setAttribute("aria-label", shown.label);
    } else {
      for (const name of ["tabindex", "role", "aria-label"]) barFrame.removeAttribute(name);
    }
    charts!.bar.resize();
    charts!.bar.setOption(meanOption(shown, t, { size: layout, animate: !stillMotion(doc) }), true);
  }

  /** Lay the row out again at its new width and fit both charts to it. */
  function fit(): void {
    if (!data) return;
    const { sector, shown } = showing(data);
    paint(data, sector, shown, place(shown));
  }

  /** Load the chart module and draw the charts into the section, once. */
  async function startCharts(): Promise<void> {
    const echarts = await loadCharts();
    loaded = true;
    const pie = echarts.init(pieBox);
    let bar: Chart;
    try {
      bar = echarts.init(barBox);
    } catch (error) {
      pie.dispose();
      throw error;
    }
    charts = { pie, bar };
    // A hidden row reads 0 wide, but watchFrame observes it, so its first layout as visible fires a resize and fit() lays it out.
    watchFrame(fit, row);
    failed = false;
    render();
  }

  /** Start the charts, reporting a failure and showing the scores as a table; a module that never loaded is asked for again on the next change. */
  async function drawCharts(): Promise<void> {
    try {
      await startCharts();
    } catch (error) {
      console.error("The Analysis charts cannot load or draw", error);
      charts?.pie.dispose();
      charts?.bar.dispose();
      charts = null;
      failed = true;
      if (!loaded) asked = false;
      render();
    }
  }

  /** Start the charts once the section nears the screen; with no IntersectionObserver, at once. */
  function askCharts(): void {
    if (asked) return;
    asked = true;
    if (typeof IntersectionObserver === "undefined") return void drawCharts();
    const near = new IntersectionObserver(entries => {
      if (!entries.some(entry => entry.isIntersecting)) return;
      near.disconnect();
      void drawCharts();
    }, { rootMargin: "300px 0px" });
    near.observe(section);
  }

  // The tile's redraw needs no catch or disconnect: `render` returns at once while no drawable part is held,
  // and the page mounts once per document. See more draws first, so a throw from the tile cannot leave it unthemed.
  new doc.defaultView!.MutationObserver(/** Redraw See more, then the tile, in the new theme. */ () => {
    more?.redraw();
    render();
  })
    .observe(doc.documentElement, { attributes: true, attributeFilter: ["data-theme"] });

  return {
    section,
    /** Take the listing's `analysis` part, or none, and its leaderboard *rows* for See more; a part the section cannot
     *  draw hides it and leaves the rest of the page drawn. */
    set(part: PublicAnalysis | null, rows: LeaderboardRow[], measured: PublicMeasureRow[] = []): void {
      // Zero may hand over a fresh copy of an unchanged part, so its text, not its identity, tells whether to
      // redraw and ask again; the part is a few KB.
      const text = JSON.stringify(part);
      // The rows are held before the tile draws, since All's bars are drawn from them.
      const rowsText = JSON.stringify([rows, part?.models ?? []]);
      const rowsChanged = rowsText !== shownBoard;
      if (rowsChanged) {
        shownBoard = rowsText;
        board = rows;
      }
      // The measures part's rows draw only in See more, so their change leaves the tile alone.
      const measuredText = JSON.stringify(measured);
      const measuredChanged = measuredText !== shownMeasured;
      if (measuredChanged) {
        shownMeasured = measuredText;
        measuredRows = measured;
      }
      // A rows-only change redraws All's bars under the same guard as a new part.
      if (text !== shown || rowsChanged) {
        shown = text;
        try {
          // A part whose tasks all lack a domain label has no slice to draw, so the section stays absent.
          data = part && part.domains.length > 0 ? part : null;
          render();
        } catch (error) {
          console.error("The Analysis section cannot draw this part", error);
          data = null;
        }
        // A part that goes keeps the charts and their resize watch rather than disposing them: `fit` and `render` return
        // at once while no part is held, a part that returns redraws into the same charts with `setOption`, and the
        // page mounts once per document, so the two charts and one observer never multiply.
        section.hidden = !data;
        // A part that goes, or one the section cannot draw, leaves no pick for the task list to light. Review (pre-push,
        // a throwing render lights the list for a moment) does not hold: `render`'s `tell` and this one run in one
        // synchronous pass, so nothing paints between them, and `render` returns before telling once the part goes.
        tell();
        if (data) askCharts();
      }
      // See more redraws in place only when its rows', the tile's groups' or the measures rows' text changes, as the tile does for its part;
      // it runs after the section's visibility is set, so a hidden section's charts draw nothing.
      if (rowsChanged || measuredChanged) more?.set(board, part?.models ?? [], measuredRows, byTasks, term);
    },
    /** Take the `bytask` part of *measure*, null when the listing has none, and redraw See more; the tile never reads it. */
    setByTask(measure: string, part: PublicByTaskPart | null): void {
      byTasks = { ...byTasks, [measure]: part };
      more?.set(board, data?.models ?? [], measuredRows, byTasks, term);
    },
  };
}
