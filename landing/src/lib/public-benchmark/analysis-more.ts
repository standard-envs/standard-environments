// The charts See more opens under the Analysis tile, loaded on its first opening: each model group's cost or total tokens per
// round as the tile's bars, and its mean score against its cost per round. Every value goes in as text or escaped markup.
import { ScatterChart } from "echarts/charts";
import { use } from "echarts/core";
import { watchFrame } from "../data-table.ts";
import {
  analysisLayout, barFill, barOption, card, groupName, longestName, modelTable, namePen, nameRich, ROW_UNMEASURED, slotsBeside,
  stillMotion, tipFrame, tokens, type BarRow, type ChartModule, type MoreView, type PublicAnalysis, type Tokens,
} from "./analysis.ts";
import { button, el, redraw } from "./dom.ts";
import { costText, type LeaderboardRow } from "./render.ts";

// The tile's chart chunk registers bars and pies only; the scatter joins the same ECharts core here, so it loads with See more.
use([ScatterChart]);

/** A cost in three figures, short enough to sit over a bar in the tile's least slot or under a scatter tick. */
const shortCost = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", notation: "compact", maximumSignificantDigits: 3 });
/** A token count in three figures, for the same slot. */
const shortCount = new Intl.NumberFormat("en-US", { notation: "compact", maximumSignificantDigits: 3 });

/** The Per round switch's measures, Cost first: each a leaderboard field, its button, its words, how a bar prints it and how
 *  its hover card and table give the exact value. */
const MEASURES = [
  { field: "cost_per_round", button: "Cost", words: "Cost per round", print: (value: number) => shortCost.format(value), exact: costText },
  {
    field: "tokens_per_round", button: "Total tokens", words: "Total tokens per round", print: (value: number) => shortCount.format(value),
    exact: (value: number) => `${Math.round(value).toLocaleString("en-US")} tokens`,
  },
] as const;
type Measure = (typeof MEASURES)[number];

/** The scatter's least height in px, and the px each point's two-line name needs, so one column of names still fits. */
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

/** A `labelLayout` callback putting each name at the first spot beside its dot (right, left, else slid inward), stepping up
 *  and down, that clears earlier names and, where room allows, every dot from *dots* on a *width* by *height* canvas. */
function namePlacer(width: number, height: number, dots: () => Box[]) {
  let names: Box[] = [];
  let marks: Box[] = [];
  /** Place the name of point *dataIndex*, its dot at *rect* and its label measured at *labelRect*. */
  return ({ dataIndex, rect, labelRect }: { dataIndex: number; rect: Box; labelRect: Box }) => {
    // A label ECharts has not measured would step forever, so it stays where ECharts put it.
    if (![rect.x, rect.y, labelRect.x, labelRect.y, labelRect.width, labelRect.height].every(Number.isFinite)) return {};
    // Review note: ECharts calls this per label in data order on every full draw (probed on 6.1.0), and each draw here
    // is a `notMerge` one, so the first label starts a new layout.
    if (dataIndex === 0) [names, marks] = [[], dots()];
    const left = rect.x - NAME_GAP - labelRect.width;
    const inward = Math.max(0, Math.min(labelRect.x, width - labelRect.width));
    const xs = [...(labelRect.x + labelRect.width <= width ? [labelRect.x] : []), ...(left >= 0 ? [left] : []), inward];
    const step = labelRect.height + NAME_GAP / 3;
    /** The first spot inside the canvas clear of *others*; with *beyond*, the search goes on down past the canvas until one is clear. */
    const find = (others: Box[], beyond: boolean): Box | undefined => {
      for (let k = 0; ; k += 1) {
        const ys = k === 0 ? [labelRect.y] : [labelRect.y + k * step, labelRect.y - k * step];
        const inside = ys.filter(y => y >= 0 && y + labelRect.height <= height);
        const spent = labelRect.y - k * step < 0 && labelRect.y + k * step + labelRect.height > height;
        const box = (inside.length ? inside : spent && beyond ? [ys[0]] : [])
          .flatMap(y => xs.map(x => ({ ...labelRect, x, y }))).find(spot => others.every(other => clears(spot, other)));
        if (box || (spent && !beyond)) return box;
      }
    };
    // When no spot on the canvas clears the dots too, a name may cross a dot; it never overlaps another name.
    const box = find([...names, ...marks], false) ?? find(names, true)!;
    names.push(box);
    return { x: box.x, y: box.y + box.height / 2, align: "left", verticalAlign: "middle" };
  };
}

/** One point: a model group's cost per round across, its mean score up, in its tile colour. */
interface Point {
  value: [number, number]; model: string; harness: string; reasoning: string; figures: string;
  itemStyle: ReturnType<typeof barFill>;
}

/** The scatter on a *width* by *height* canvas: one named dot per model group in its own colour, on linear axes from 0, each
 *  name placed clear of the others and of the dots *dots* gives, none dropped; a hover card gives its mean score and cost. */
function scatterOption(points: Point[], t: Tokens, width: number, height: number, dots: () => Box[], animate: boolean) {
  const bounded = points.every(point => point.value[1] >= 0 && point.value[1] <= 1);
  /** An axis's labels and dotted gridlines in the tile's muted ink. */
  const axis = (print: (value: number) => string) => ({
    axisLabel: { color: t.muted, fontFamily: t.font, fontSize: 11, formatter: print, hideOverlap: true },
    axisLine: { lineStyle: { color: t.rule } }, axisTick: { show: false }, splitLine: { lineStyle: { color: t.grid, type: "dotted" } },
  });
  return {
    animation: animate,
    grid: { left: 8, right: 16, top: 20, bottom: 8, containLabel: true },
    xAxis: { type: "value", min: 0, ...axis(value => shortCost.format(value)) },
    yAxis: { type: "value", ...(bounded ? { min: 0, max: 1, interval: 0.25 } : {}), ...axis(value => value.toFixed(2)) },
    tooltip: {
      ...tipFrame(t), trigger: "item",
      formatter: (point: { data: Point }) => card(point.data.model, `${point.data.harness} · ${point.data.reasoning}`, point.data.figures),
    },
    series: [{
      type: "scatter", id: "points", symbolSize: DOT, itemStyle: { borderColor: t.raised, borderWidth: 2 },
      label: { show: true, position: "right", distance: 6, lineHeight: 14, formatter: (point: { data: Point }) => groupName(point.data), rich: nameRich(t, "left") },
      labelLayout: namePlacer(width, height - TICK_BAND, dots), labelLine: { show: true, lineStyle: { color: t.rule } },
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
  host.replaceChildren(
    el(doc, "div", "moreTile", el(doc, "h3", "", "Per round"), switches, column),
    el(doc, "div", "moreTile", el(doc, "h3", "", "Score against cost"), pointBox, pointTable));

  /** The rows with a value of *measure*, fewest first, each as a bar in its tile colour. */
  function barRows(): BarRow[] {
    const slots = slotsBeside(tile, rows);
    return rows.flatMap((row, index) => {
      const value = row[measure.field];
      return value === null ? [] : [{ ...row, value, slot: slots.get(index)!, figures: `${measure.exact(value)} per round` }];
    }).sort((a, b) => a.value - b.value);
  }

  /** The rows with a mean score and a cost per round, cheapest first so names are placed left to right, each as a dot in its tile colour. */
  function points(t: Tokens): Point[] {
    const slots = slotsBeside(tile, rows);
    return rows.flatMap((row, index) => (row.mean_score === null || row.cost_per_round === null ? [] : [{
      value: [row.cost_per_round, row.mean_score] as [number, number], model: row.model, harness: row.harness, reasoning: row.reasoning,
      figures: `Mean score ${row.mean_score.toFixed(2)} · ${costText(row.cost_per_round)} per round`, itemStyle: barFill(slots.get(index)!, t),
    }])).sort((a, b) => a.value[0] - b.value[0]);
  }

  /** Draw both tiles from the held rows: the switch, the bars laid out as the tile lays out its own, the scatter and the tables. */
  function draw(): void {
    // A closed host has no size to draw into; opening it again calls `redraw`.
    if (host.hidden) return;
    const t = tokens(host);
    // Opening fires `redraw` and a resize, and drawing resizes the host again; an unchanged scene is drawn only once.
    const scene = JSON.stringify([host.clientWidth, measure.field, t, rows, tile]);
    if (scene === drawn) return;
    const animate = !stillMotion(doc);
    redraw(switches, ...MEASURES.map(each => {
      const chip = button(doc, "pairChip", each.button, () => { measure = each; draw(); });
      chip.setAttribute("aria-pressed", String(each === measure));
      chip.dataset.focus = `measure:${each.field}`;
      return chip;
    }));
    const bars = barRows();
    // A measure no group has yet says so in one line, as the tile does for a pair no model has a score on.
    noBars.replaceChildren(...(bars.length ? [] : [el(doc, "p", "noPairs", `No model has a ${measure.words.toLowerCase()} yet.`)]));
    barFrame.hidden = !bars.length;
    const layout = analysisLayout(column.clientWidth || ROW_UNMEASURED, bars.length, false, longestName(bars, t.font, pen), true);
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
    barTable.replaceChildren(modelTable(doc, `${measure.words} by model`, ["Model", measure.words],
      bars.map(bar => ({ ...bar, cells: [measure.exact(bar.value)] }))));
    barChart.resize();
    barChart.setOption(barOption(bars, t, layout, animate, measure.print, { min: 0 }), true);

    const dots = points(t);
    const height = Math.max(SCATTER.min, dots.length * SCATTER.perName + SCATTER.frame);
    pointBox.style.height = `${height}px`;
    pointTable.replaceChildren(modelTable(doc, "Mean score and cost per round by model", ["Model", "Mean score", "Cost per round"],
      dots.map(dot => ({ ...dot, cells: [dot.value[1].toFixed(2), costText(dot.value[0])] }))));
    pointChart.resize();
    /** Each dot's box on the canvas, read while ECharts places the names, after it has laid out the axes. */
    const dotBoxes = () => dots.map(dot => pointChart.convertToPixel({ seriesIndex: 0 }, dot.value))
      .filter(([x, y]) => Number.isFinite(x) && Number.isFinite(y))
      .map(([x, y]) => ({ x: x - DOT / 2, y: y - DOT / 2, width: DOT, height: DOT }));
    pointChart.setOption(scatterOption(dots, t, pointBox.clientWidth || ROW_UNMEASURED, height, dotBoxes, animate), true);
    drawn = scene;
  }

  // Both boxes get a size before their charts start, so ECharts never starts on a zero-height box.
  barBox.style.height = `${analysisLayout(ROW_UNMEASURED, 0, false, 0, true).height}px`;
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
