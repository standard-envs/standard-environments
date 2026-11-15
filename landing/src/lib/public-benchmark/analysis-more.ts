// The charts See more opens under the Analysis tile, loaded on its first opening: each model group's cost or total tokens per
// round as the tile's bars, and its mean score against its cost per round. Every value goes in as text or escaped markup.
import { ScatterChart } from "echarts/charts";
import { use } from "echarts/core";
import { watchFrame } from "../data-table.ts";
import {
  analysisLayout, barFill, barOption, card, longestName, modelTable, namePen, nameRich, ROW_UNMEASURED, shortName, slotsBeside,
  stillMotion, tipFrame, tokens, type BarRow, type ChartModule, type MoreView, type PublicAnalysis, type Tokens,
} from "./analysis.ts";
import { button, el, redraw } from "./dom.ts";
import { costText, type LeaderboardRow } from "./leaderboard.ts";

// The tile's chart chunk registers bars and pies only; the scatter joins the same ECharts core here, so it loads with See more.
use([ScatterChart]);

// Three figures: measured at 390px on 2026-11-15, "$229.25" outran the tile's 40px least slot into its neighbour's value.
/** A cost in three figures, short enough to sit over a bar in the tile's least slot or under a scatter tick. */
const shortCost = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", notation: "compact", maximumSignificantDigits: 3 });
/** A token count in three figures, for the same 40px slot; the exact count stays in the hover card and table. */
const shortCount = new Intl.NumberFormat("en-US", { notation: "compact", maximumSignificantDigits: 3 });

/** The Per round switch's measures, Cost first: each a leaderboard field, its button, its words, how a bar prints it and how
 *  its hover card and table give the exact value. */
const MEASURES = [
  {
    field: "cost_per_round", button: "Cost", words: "Cost per round",
    print: /** *value* as a short cost. */ (value: number) => shortCost.format(value), exact: costText,
  },
  {
    field: "tokens_per_round", button: "Total tokens", words: "Total tokens per round",
    print: /** *value* as a short count. */ (value: number) => shortCount.format(value),
    exact: /** *value* as a whole number of tokens. */ (value: number) => `${Math.round(value).toLocaleString("en-US")} tokens`,
  },
] as const;
type Measure = (typeof MEASURES)[number];

/** The scatter's least height in px, and the px each point's name and its step up or down need, so a column of names fits. */
const SCATTER = { min: 360, perName: 32, frame: 64 } as const;
/** The px at the bottom of the canvas the cost ticks take; no name is placed there. */
const TICK_BAND = 28;
/** The px of the dot drawn for each model group. */
const DOT = 12;
/** The px kept between a dot and a name moved to its left, and between two names stacked apart. */
const NAME_GAP = 6;

/** A rectangle on the chart's canvas, in px. */
interface Box { x: number; y: number; width: number; height: number }

/** Whether box *a* clears box *b*, keeping 2px between them up and down. */
const clears = (a: Box, b: Box) => a.x + a.width <= b.x || b.x + b.width <= a.x
  || a.y + a.height + NAME_GAP / 3 <= b.y || b.y + b.height + NAME_GAP / 3 <= a.y;

/** A line from one point to another on the canvas, in px. */
interface Line { x1: number; y1: number; x2: number; y2: number }

/** Whether line *line* passes through box *box*, by clipping the line to the box's edges. */
function crosses(line: Line, box: Box): boolean {
  const [dx, dy] = [line.x2 - line.x1, line.y2 - line.y1];
  let [enter, leave] = [0, 1];
  for (const [p, q] of [[-dx, line.x1 - box.x], [dx, box.x + box.width - line.x1], [-dy, line.y1 - box.y], [dy, box.y + box.height - line.y1]]) {
    if (p === 0 && q < 0) return false;
    if (p !== 0) [enter, leave] = p < 0 ? [Math.max(enter, q / p), leave] : [enter, Math.min(leave, q / p)];
  }
  return enter < leave;
}

/** Whether lines *a* and *b* cross each other. */
function meets(a: Line, b: Line): boolean {
  /** Which side of line *l* point (*x*, *y*) lies on. */
  const side = (l: Line, x: number, y: number) => Math.sign((l.x2 - l.x1) * (y - l.y1) - (l.y2 - l.y1) * (x - l.x1));
  return side(a, b.x1, b.y1) * side(a, b.x2, b.y2) < 0 && side(b, a.x1, a.y1) * side(b, a.x2, a.y2) < 0;
}

/** A `labelLayout` callback putting each name right or left of its own dot, at most its own height up or down, on a *width*
 *  by *height* canvas, clear of names, *dots* and lines; a name with no such spot calls *missed* and is not placed. */
function namePlacer(width: number, height: number, dots: () => Box[], missed: () => void) {
  let names: Box[] = [];
  let marks: Box[] = [];
  let lines: Line[] = [];
  /** Place the name of point *dataIndex*, its dot at *rect* and its label measured at *labelRect*. */
  return ({ dataIndex, rect, labelRect }: { dataIndex: number; rect: Box; labelRect: Box }) => {
    // A label ECharts has not measured has NaN coordinates, so it stays where ECharts put it.
    if (![rect.x, rect.y, labelRect.x, labelRect.y, labelRect.width, labelRect.height].every(Number.isFinite)) return {};
    // Review note: ECharts calls this per label in data order on every full draw (probed on 6.1.0), and each draw here
    // is a `notMerge` one, so the first label starts a new layout.
    if (dataIndex === 0) [names, marks, lines] = [[], dots(), []];
    const own = { x: rect.x + rect.width / 2, y: rect.y + rect.height / 2 };
    const left = rect.x - NAME_GAP - labelRect.width;
    const xs = [...(labelRect.x + labelRect.width <= width ? [labelRect.x] : []), ...(left >= 0 ? [left] : [])];
    const h = labelRect.height;
    /** The line from the dot's centre to the near edge of a name at *spot*. */
    const lineTo = (spot: Box): Line => ({
      x1: own.x, y1: own.y, x2: spot.x > own.x ? spot.x : spot.x + spot.width, y2: Math.min(Math.max(own.y, spot.y), spot.y + h),
    });
    const others = marks.filter(/** Whether *mark* is another point's dot. */ mark => mark.x + mark.width / 2 !== own.x || mark.y + mark.height / 2 !== own.y);
    /** The name's spots *shift* px down, right of the dot then left. */
    const spotsAt = (shift: number) => xs.map(/** The name at *x*, *shift* px down. */ x => ({ ...labelRect, x, y: labelRect.y + shift }));
    /** Whether a name at *spot* stays on the canvas, off every name and dot, with a line crossing nothing. */
    const free = (spot: Box) => spot.y >= 0 && spot.y + h <= height
      && [...names, ...marks].every(/** Whether the name clears *other*. */ other => clears(spot, other))
      && [...names, ...others].every(/** Whether the line misses *other*. */ other => !crosses(lineTo(spot), other))
      && lines.every(/** Whether the line misses *line*. */ line => !meets(lineTo(spot), line));
    const box = [0, -h / 2, h / 2, -h, h].flatMap(spotsAt).find(free);
    if (!box) {
      missed();
      return {};
    }
    names.push(box);
    lines.push(lineTo(box));
    return { x: box.x, y: box.y + box.height / 2, align: "left", verticalAlign: "middle" };
  };
}

/** One point: a model group's cost per round across, its mean score up, in its tile colour. */
interface Point {
  value: [number, number]; model: string; harness: string; reasoning: string; figures: string;
  itemStyle: ReturnType<typeof barFill>;
}

/** The scatter on a *width* by *height* canvas: a dot per model group in its colour, cost from 0, the score fitted to the dots;
 *  *names* puts each name beside its dot, calling *missed* if one has no room. A hover card gives the figures. */
function scatterOption(points: Point[], t: Tokens, width: number, height: number, dots: () => Box[], animate: boolean,
  names: { missed: () => void } | null) {
  const bounded = points.every(/** Whether *point*'s score lies from 0 to 1. */ point => point.value[1] >= 0 && point.value[1] <= 1);
  /** An axis's labels and dotted gridlines in the tile's muted ink. */
  const axis = (print: (value: number) => string) => ({
    axisLabel: { color: t.muted, fontFamily: t.font, fontSize: 11, formatter: print, hideOverlap: true },
    axisLine: { lineStyle: { color: t.rule } }, axisTick: { show: false }, splitLine: { lineStyle: { color: t.grid, type: "dotted" } },
  });
  return {
    animation: animate,
    grid: { left: 8, right: 16, top: 20, bottom: 8, containLabel: true },
    xAxis: { type: "value", min: 0, ...axis(/** Cost tick *value* as a short cost. */ value => shortCost.format(value)) },
    // A tenth past the lowest and highest score, as the app's Score against cost card fits its axis, so close scores spread out.
    yAxis: {
      type: "value", ...axis(/** Score tick *value* to two places. */ value => value.toFixed(2)),
      ...(bounded ? {
        min: /** A tenth below the lowest score, rounded down, never under 0. */ (extent: { min: number }) => Math.max(0, (Math.floor(extent.min * 10) - 1) / 10),
        max: /** A tenth above the highest score, rounded up, never over 1. */ (extent: { max: number }) => Math.min(1, (Math.ceil(extent.max * 10) + 1) / 10),
      } : { scale: true }),
    },
    tooltip: {
      ...tipFrame(t), trigger: "item",
      formatter: /** The hover card for dot *point*. */ (point: { data: Point }) => card(point.data.model, `${point.data.harness} · ${point.data.reasoning}`, point.data.figures),
    },
    series: [{
      type: "scatter", id: "points", symbolSize: DOT, itemStyle: { borderColor: t.raised, borderWidth: 2 },
      label: {
        show: !!names, position: "right", distance: 6, lineHeight: 14, rich: nameRich(t, "left"),
        formatter: /** The name beside dot *point*. */ (point: { data: Point }) => shortName(point.data, points),
      },
      ...(names ? { labelLayout: namePlacer(width, height - TICK_BAND, dots, names.missed) } : {}), labelLine: { show: !!names, lineStyle: { color: t.rule } },
      data: points,
    }],
  };
}

/** Draw See more's two tiles into *host* with charts from *charts*: Per round with its Cost and Total tokens switch, then
 *  Score against cost, each redrawn in place by `set` and `redraw`. */
export function mountMore(doc: Document, host: HTMLElement, charts: ChartModule): MoreView {
  let rows: LeaderboardRow[] = [];
  let tile: PublicAnalysis["models"] = [];
  let measure: Measure = MEASURES[0];
  let drawn: string | null = null;
  const pen = namePen(doc);

  const switches = el(doc, "div", "pairChips");
  switches.setAttribute("role", "group");
  switches.setAttribute("aria-label", "Per round measure");
  const noBars = el(doc, "div", "");
  const barBox = el(doc, "div", "barChart");
  barBox.setAttribute("aria-hidden", "true");
  // The frame scrolls the bars sideways when the tile is narrower than their slots, so the page never does.
  const barFrame = el(doc, "div", "barFrame", barBox);
  const barTable = el(doc, "div", "srOnly");
  const column = el(doc, "div", "barColumn", noBars, barFrame, barTable);
  const pointBox = el(doc, "div", "scatterChart");
  pointBox.setAttribute("aria-hidden", "true");
  const pointTable = el(doc, "div", "srOnly");
  // The hidden table already gives screen readers these figures, so the list is for the eye only.
  const legend = el(doc, "ol", "pointLegend");
  legend.setAttribute("aria-hidden", "true");
  legend.hidden = true;
  host.replaceChildren(
    el(doc, "div", "moreTile", el(doc, "h3", "", "Per round"), switches, column),
    el(doc, "div", "moreTile", el(doc, "h3", "", "Score against cost"), pointBox, legend, pointTable));

  /** The rows with a value of *measure*, fewest first, each as a bar in its tile colour. */
  function barRows(): BarRow[] {
    const slots = slotsBeside(tile, rows);
    return rows.flatMap(/** Row *index* as a bar, or none when it has no value. */ (row, index) => {
      const value = row[measure.field];
      return value === null ? [] : [{ ...row, value, slot: slots.get(index)!, figures: `${measure.exact(value)} per round` }];
    }).sort(/** Fewest first. */ (a, b) => a.value - b.value);
  }

  /** The rows with a mean score and a cost per round, cheapest first so names are placed left to right, each as a dot in its tile colour. */
  function points(t: Tokens): Point[] {
    const slots = slotsBeside(tile, rows);
    return rows.flatMap(/** Row *index* as a dot, or none without a mean score and a cost. */ (row, index) => (row.mean_score === null || row.cost_per_round === null ? [] : [{
      value: [row.cost_per_round, row.mean_score] as [number, number], model: row.model, harness: row.harness, reasoning: row.reasoning,
      figures: `Mean score ${row.mean_score.toFixed(2)} · ${costText(row.cost_per_round)} per round`, itemStyle: barFill(slots.get(index)!, t),
    }])).sort(/** Cheapest first. */ (a, b) => a.value[0] - b.value[0]);
  }

  /** Draw both tiles from the held rows: the switch, the tables, then the charts; charts that fail to draw leave the
   *  tables showing in their place, and the next draw tries them again. */
  function draw(): void {
    // A host that is closed, or under a hidden section, has no size to draw into; showing it again fires a resize.
    if (host.closest("[hidden]")) return;
    const t = tokens(host);
    // Opening fires `redraw` and a resize, and drawing resizes the host again; an unchanged scene is drawn only once.
    const scene = JSON.stringify([host.clientWidth, measure.field, t, rows, tile]);
    if (scene === drawn) return;
    redraw(switches, ...MEASURES.map(/** The switch's chip for *each* measure, pressed when it is shown. */ each => {
      const chip = button(doc, "pairChip", each.button, /** Show *each* and redraw. */ () => { measure = each; draw(); });
      chip.setAttribute("aria-pressed", String(each === measure));
      chip.dataset.focus = `measure:${each.field}`;
      return chip;
    }));
    const bars = barRows();
    // A measure no group has yet says so in one line, as the tile does for a pair no model has a score on.
    noBars.replaceChildren(...(bars.length ? [] : [el(doc, "p", "noPairs", `No model has a ${measure.words.toLowerCase()} yet.`)]));
    barTable.replaceChildren(modelTable(doc, `${measure.words} by model`, ["Model", measure.words],
      bars.map(/** *bar* with its exact value as its cell. */ bar => ({ ...bar, cells: [measure.exact(bar.value)] }))));
    const dots = points(t);
    pointTable.replaceChildren(modelTable(doc, "Mean score and cost per round by model", ["Model", "Mean score", "Cost per round"],
      dots.map(/** *dot* with its mean score and cost as cells. */ dot => ({ ...dot, cells: [dot.value[1].toFixed(2), costText(dot.value[0])] }))));
    // The charts show before `paint` measures them, since a hidden box has no size to take.
    barFrame.hidden = !bars.length;
    pointBox.hidden = false;
    let failed = false;
    try {
      paint(t, bars, dots);
      drawn = scene;
    } catch (error) {
      console.error("The Analysis section cannot draw its further charts", error);
      failed = true;
      drawn = null;
    }
    // As on the tile, charts that cannot draw are hidden and the screen-reader tables show in their place.
    if (failed) barFrame.hidden = pointBox.hidden = legend.hidden = true;
    for (const table of [barTable, pointTable]) table.className = failed ? "scoreTable" : "srOnly";
  }

  /** Draw *bars* and *dots* in tokens *t*: the bars laid out as the tile lays out its own, then the named scatter. */
  function paint(t: Tokens, bars: BarRow[], dots: Point[]): void {
    const animate = !stillMotion(doc);
    const layout = analysisLayout(column.clientWidth || ROW_UNMEASURED, bars.length, { longest: longestName(bars, t.font, pen), alone: true });
    barBox.style.width = `${layout.barsWidth}px`;
    barBox.style.height = `${layout.height}px`;
    // A frame that scrolls takes keyboard focus so its arrows scroll it, and a focus stop needs a name.
    if (layout.scrolls) {
      barFrame.tabIndex = 0;
      barFrame.setAttribute("role", "group");
      barFrame.setAttribute("aria-label", `${measure.words} by model`);
    } else {
      for (const name of ["tabindex", "role", "aria-label"]) barFrame.removeAttribute(name);
    }
    barChart.resize();
    barChart.setOption(barOption(bars, t, layout, { animate, print: measure.print, axis: { min: 0 } }), true);

    const height = Math.max(SCATTER.min, dots.length * SCATTER.perName + SCATTER.frame);
    pointBox.style.height = `${height}px`;
    pointChart.resize();
    /** Each dot's box on the canvas, read while ECharts places the names, after it has laid out the axes. */
    const dotBoxes = () => dots.map(/** *dot*'s centre on the canvas. */ dot => pointChart.convertToPixel({ seriesIndex: 0 }, dot.value))
      .filter(/** Whether the centre is on the canvas yet. */ ([x, y]) => Number.isFinite(x) && Number.isFinite(y))
      .map(/** The dot's box around its centre. */ ([x, y]) => ({ x: x - DOT / 2, y: y - DOT / 2, width: DOT, height: DOT }));
    const width = pointBox.clientWidth || ROW_UNMEASURED;
    let missed = false;
    pointChart.setOption(scatterOption(dots, t, width, height, dotBoxes, animate, { missed: /** Note that a name had no room by its dot. */ () => { missed = true; } }), true);
    // If any name has no room beside its own dot, the dots are redrawn unnamed and the list under the chart names every group, cheapest first.
    if (missed) pointChart.setOption(scatterOption(dots, t, width, height, dotBoxes, animate, null), true);
    legend.hidden = !missed;
    legend.replaceChildren(...(missed ? dots.map(/** *dot*'s list row: its colour, name, harness line and figures. */ dot => {
      const swatch = el(doc, "span", "pointSwatch");
      swatch.style.background = dot.itemStyle.color;
      return el(doc, "li", "", swatch, el(doc, "span", "pointName", dot.model, el(doc, "span", "", `${dot.harness} · ${dot.reasoning}`)),
        el(doc, "span", "pointFigures", dot.figures));
    }) : []));
  }

  // Both boxes get a size before their charts start, so ECharts never starts on a zero-height box.
  barBox.style.height = `${analysisLayout(ROW_UNMEASURED, 0, { alone: true }).height}px`;
  pointBox.style.height = `${SCATTER.min}px`;
  const barChart = charts.init(barBox);
  let pointChart: ReturnType<ChartModule["init"]>;
  try {
    pointChart = charts.init(pointBox);
  } catch (error) {
    barChart.dispose();
    throw error;
  }
  // A closed host reads 0 wide, but watchFrame observes it, so each opening lays the tiles out again at their width.
  watchFrame(draw, host);

  return {
    /** Take the leaderboard's rows and the tile's groups, whose colours they keep, and redraw both charts in place. */
    set(next: LeaderboardRow[], groups: PublicAnalysis["models"]): void {
      rows = next;
      tile = groups;
      draw();
    },
    /** Redraw both charts, as after a theme switch. */
    redraw: draw,
  };
}
