// The public Benchmarks page's "See more" under the Analysis tile: Per round bars and Score against cost, from the leaderboard.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { parseHTML } from "linkedom";
import { analysisLayout, ROW_UNMEASURED } from "../src/lib/public-benchmark/analysis.ts";
import { mountPage } from "../src/lib/public-benchmark/render.ts";

/** Every resize watch made, so a test can report a resize to all of them. */
const watches = [];
globalThis.ResizeObserver = class {
  /** Keep *callback* for `resizeAll`. */
  constructor(callback) { watches.push(callback); }
  /** Keep nothing; `resizeAll` reports a resize to every watch. */
  observe() {}
};
/** Report a resize to every watch, as a browser does when a box changes size. */
const resizeAll = () => { for (const callback of watches) callback([]); };
/** Node has no frames, so a deferred callback runs at once. */
globalThis.requestAnimationFrame = callback => { callback(0); return 0; };

/** A stored document read from this folder's fixtures. */
const fixture = name => JSON.parse(readFileSync(new URL(`./fixtures/${name}`, import.meta.url), "utf8"));
/** The `analysis` part a real build wrote. */
const analysisContent = () => fixture("public-analysis-part.json");

/** The page's parts with a leaderboard row per analysis model, each a copy of the stored row with *figures*(index) over it. */
function listing(figures = () => ({}), content = analysisContent()) {
  const stored = fixture("public-benchmark-parts.json");
  const board = stored.find(part => part.part === "leaderboard").content;
  const [row] = board.rows;
  board.rows = content.models.map((model, index) => ({
    ...row, rank: index + 1, model: model.model, harness: model.harness, reasoning: model.reasoning,
    mean_score: 0.5 + index / 40, cost_per_round: 10 + 7 * index, tokens_per_round: 1000 * (20 - index), ...figures(index),
  }));
  return [...stored, { listingId: "l", part: "analysis", digest: "d", content }];
}

/** A stand-in for the ECharts module that keeps every chart made with its options; *breaks* lists which `init` calls,
 *  counted from 0, throw, and `state.broken` makes every chart's draw throw while it is true. */
function fakeCharts(breaks = []) {
  const made = [];
  const state = { broken: false, inits: 0 };
  const module = {
    /** A chart on *box* that records its options. */
    init(box) {
      if (breaks.includes(state.inits++)) throw new Error("chart cannot start");
      const chart = {
        box, options: [], merges: [], disposed: false,
        /** Record *option* and whether it replaces the last one whole. */
        setOption(option, notMerge = false) {
          if (state.broken) throw new Error("chart cannot draw");
          this.options.push(option);
          this.merges.push(notMerge);
        },
        /** Do nothing; the tests read options. */
        dispatchAction() {},
        /** Do nothing; the tests read options, not sizes. */
        resize() {},
        /** A point's px on a 10px-per-dollar, 400px-per-score canvas. */
        convertToPixel(_finder, [x, y]) { return [x * 10, 400 - y * 400]; },
        /** Mark the chart thrown away. */
        dispose() { this.disposed = true; },
        /** The option set last. */
        get last() { return this.options.at(-1); },
      };
      made.push(chart);
      return chart;
    },
  };
  return { made, state, load: async () => module };
}

/** A page whose charts come from a stand-in, *breaks* as `fakeCharts` takes it, and whose "See more" module load is
 *  counted, the first *failedLoads* of them failing. */
function page({ breaks = [], failedLoads = 0 } = {}) {
  const { document, window } = parseHTML("<!doctype html><html><body><main></main></body></html>");
  window.getComputedStyle = () => ({ getPropertyValue: name => `var(${name})` });
  const root = document.querySelector("main");
  const charts = fakeCharts(breaks);
  const more = { loads: 0 };
  /** Count a load of See more's module, failing the first *failedLoads*. */
  const loadMore = () => {
    more.loads += 1;
    return more.loads <= failedLoads ? Promise.reject(new Error("chunk failed")) : import("../src/lib/public-benchmark/analysis-more.ts");
  };
  const view = mountPage(root, () => {}, charts.load, loadMore);
  return { root, view, charts, more, document, window };
}

/** Let pending loads finish. */
const settle = () => new Promise(resolve => setTimeout(resolve, 0));
/** The Analysis section. */
const section = root => root.querySelector(".analysisSection");
/** The "See more" button. */
const moreButton = root => section(root).querySelector(".moreButton");
/** The opened tile titled *title*. */
const tile = (root, title) => [...section(root).querySelectorAll(".moreTile")].find(node => node.querySelector("h3")?.textContent === title);
/** The bar chart drawn into *box*. */
const chartIn = (charts, box) => charts.made.find(made => made.box === box);
/** The Per round chart. */
const perRound = (root, charts) => chartIn(charts, tile(root, "Per round").querySelector(".barChart"));
/** The Score against cost chart. */
const scatter = (root, charts) => chartIn(charts, tile(root, "Score against cost").querySelector(".scatterChart"));
/** The tile's own bar chart, the mean scores. */
const tileBars = (root, charts) => chartIn(charts, section(root).querySelector(".analysisTile .barChart"));
/** The switch button reading *text*. */
const measure = (root, text) => [...tile(root, "Per round").querySelectorAll(".pairChip")].find(node => node.textContent === text);

/** Open "See more" on a page drawn from *parts*, made with *options* as `page` takes them. */
async function opened(parts = listing(), options = {}) {
  const drawn = page(options);
  drawn.view.setParts(parts, true);
  await settle();
  moreButton(drawn.root).click();
  await settle();
  await settle();
  return drawn;
}

test("one See more button sits under the tile, closed, with no further chart and none of their code loaded", async () => {
  const { root, view, more } = page();
  view.setParts(listing(), true);
  await settle();
  const button = moreButton(root);
  assert.equal(button.tagName, "BUTTON");
  assert.equal(button.textContent, "See more");
  assert.equal(button.getAttribute("aria-expanded"), "false");
  assert.equal(button.previousElementSibling.className, "analysisTile");
  assert.equal(section(root).querySelectorAll(".moreTile").length, 0);
  assert.equal(more.loads, 0);
});

test("See more opens Per round then Score against cost under the tile, loads their code once, and closes again", async () => {
  const { root, more } = await opened();
  const button = moreButton(root);
  assert.equal(button.getAttribute("aria-expanded"), "true");
  assert.equal(button.textContent, "See less");
  const host = section(root).querySelector(".analysisMore");
  assert.equal(button.getAttribute("aria-controls"), host.id);
  assert.deepEqual([...host.querySelectorAll(".moreTile h3")].map(node => node.textContent), ["Per round", "Score against cost"]);
  button.click();
  assert.equal(host.hidden, true);
  assert.equal(button.getAttribute("aria-expanded"), "false");
  button.click();
  await settle();
  assert.equal(host.hidden, false);
  assert.equal(more.loads, 1);
});

test("the opened tiles carry no caption or note: only each title, the switch and the charts", async () => {
  const { root } = await opened();
  const host = section(root).querySelector(".analysisMore");
  const words = [...host.querySelectorAll(".moreTile")].map(node => [...node.querySelectorAll("h3, button")].map(each => each.textContent));
  assert.deepEqual(words, [["Per round", "Cost", "Total tokens"], ["Score against cost"]]);
  for (const node of host.querySelectorAll(".moreTile p, .moreTile figcaption")) assert.ok(node.closest(".srOnly"), node.textContent);
});

test("Per round opens on Cost: the tile's upright bars, cheapest first, each printing its cost, on a linear axis from 0", async () => {
  const { root, charts } = await opened();
  assert.equal(measure(root, "Cost").getAttribute("aria-pressed"), "true");
  assert.equal(measure(root, "Total tokens").getAttribute("aria-pressed"), "false");
  const option = perRound(root, charts).last;
  const series = option.series[0];
  assert.equal(series.type, "bar");
  assert.deepEqual(series.data.map(bar => bar.value), [10, 17, 24, 31, 38, 45, 52, 59, 66, 73]);
  assert.deepEqual(series.data.map(bar => series.label.formatter({ value: bar.value })).slice(0, 2), ["$10", "$17"]);
  // Measured at 390px on 2026-11-15: "$229.25" outran the tile's 40px least slot and ran into its neighbour's value.
  assert.deepEqual([13.61, 735.17, 0.0042].map(value => series.label.formatter({ value })), ["$13.6", "$735", "$0.0042"],
    "each bar prints three figures, its exact cost staying in the hover card and table");
  assert.equal(option.yAxis.type, "value");
  assert.equal(option.yAxis.min, 0);
  assert.equal(option.xAxis.axisLabel.rotate, 70, "the names lean as the tile's do");
  const tileOption = tileBars(root, charts).last;
  assert.deepEqual(Object.keys(option.xAxis.axisLabel.rich), Object.keys(tileOption.xAxis.axisLabel.rich));
});

test("the switch moves Per round to total tokens on the same chart, each bar printing its compact count", async () => {
  const { root, charts } = await opened();
  const chart = perRound(root, charts);
  const made = charts.made.length;
  measure(root, "Total tokens").click();
  assert.equal(charts.made.length, made, "no new chart");
  assert.equal(measure(root, "Total tokens").getAttribute("aria-pressed"), "true");
  assert.equal(measure(root, "Cost").getAttribute("aria-pressed"), "false");
  const series = chart.last.series[0];
  assert.deepEqual(series.data.map(bar => bar.value), [11000, 12000, 13000, 14000, 15000, 16000, 17000, 18000, 19000, 20000]);
  assert.equal(series.label.formatter({ value: 11000 }), "11K");
  assert.equal(series.label.formatter({ value: 1_477_000_000 }), "1.48B");
  assert.match(chart.last.tooltip.formatter({ data: series.data[0] }), /11,000 tokens per round/, "the hover card keeps the exact count");
});

test("a closed See more draws nothing, and opening it again shows figures that changed while it was closed", async () => {
  const { root, view, charts } = await opened();
  const chart = perRound(root, charts);
  moreButton(root).click();
  const drawn = chart.options.length;
  view.setParts(listing(index => ({ cost_per_round: 100 + index })), true);
  await settle();
  // Measured at 1440px on 2026-11-15: drawing into the closed, zero-height boxes made ECharts warn once per chart.
  assert.equal(chart.options.length, drawn, "nothing is drawn into the closed tiles");
  moreButton(root).click();
  assert.deepEqual(chart.last.series[0].data.map(bar => bar.value).slice(0, 2), [100, 101]);
});

test("each model group keeps its tile colour in Per round and in Score against cost", async () => {
  const { root, charts } = await opened();
  /** Each bar's or point's colour by its model. */
  const colours = data => Object.fromEntries(data.map(item => [item.model, item.itemStyle.color]));
  const own = colours(tileBars(root, charts).last.series[0].data);
  const bars = colours(perRound(root, charts).last.series[0].data);
  const points = colours(scatter(root, charts).last.series[0].data);
  for (const [model, colour] of Object.entries(bars)) assert.equal(colour, own[model], model);
  for (const [model, colour] of Object.entries(points)) assert.equal(colour, own[model], model);
});

test("each model group keeps its tile colour when the leaderboard lists other groups than the tile", async () => {
  // Measured at 1024px on 2026-11-15: claude-opus-5-5 was orange in the tile and teal under See more.
  const parts = listing();
  const board = parts.find(part => part.part === "leaderboard").content;
  board.rows = board.rows.filter((_row, index) => index % 3 !== 0);
  board.rows.push({ ...board.rows[0], model: "aaa-only-on-the-board", mean_score: 0.4, cost_per_round: 5, tokens_per_round: 900 });
  const { root, charts } = await opened(parts);
  /** Each bar's or point's colour by its model, harness and reasoning. */
  const colours = data => new Map(data.map(item => [`${item.model}|${item.harness}|${item.reasoning}`, item.itemStyle.color]));
  const own = colours(tileBars(root, charts).last.series[0].data);
  const seen = [...colours(perRound(root, charts).last.series[0].data), ...colours(scatter(root, charts).last.series[0].data)];
  for (const [group, colour] of seen) if (own.has(group)) assert.equal(colour, own.get(group), group);
  const extra = seen.find(([group]) => group.startsWith("aaa-only-on-the-board"))[1];
  assert.ok(![...own.values()].includes(extra), "a group the tile lacks takes a colour no tile group has");
});

test("See more whose code fails to load closes again, and the next opening loads it", async () => {
  const { root, more } = await opened(listing(), { failedLoads: 1 });
  const button = moreButton(root);
  assert.equal(section(root).querySelector(".analysisMore").hidden, true, "no empty area is left open");
  assert.deepEqual([button.textContent, button.getAttribute("aria-expanded")], ["See more", "false"]);
  button.click();
  await settle();
  await settle();
  assert.equal(more.loads, 2);
  assert.ok(tile(root, "Per round"), "the second opening draws the tiles");
});

test("See more whose second chart cannot start throws the first away and closes again", async () => {
  // The tile makes charts 0 and 1; See more makes 2 and 3.
  const { root, charts } = await opened(listing(), { breaks: [3] });
  assert.equal(charts.made.length, 3);
  assert.equal(charts.made[2].disposed, true, "the chart already made is thrown away");
  assert.equal(section(root).querySelector(".analysisMore").hidden, true);
});

test("See more that cannot draw keeps its charts, and opening it again draws into them instead of making more", async () => {
  const drawn = page();
  drawn.view.setParts(listing(), true);
  await settle();
  drawn.charts.state.broken = true;
  moreButton(drawn.root).click();
  await settle();
  await settle();
  drawn.charts.state.broken = false;
  const made = drawn.charts.made.length;
  moreButton(drawn.root).click();
  moreButton(drawn.root).click();
  assert.equal(drawn.charts.made.length, made, "no further chart or resize watch is made");
  assert.ok(perRound(drawn.root, drawn.charts).last, "the kept chart draws on the next opening");
});

test("opening See more again draws each chart once, though its box resizes as it opens and as it is drawn", async () => {
  const { root, charts } = await opened();
  const chart = perRound(root, charts);
  moreButton(root).click();
  moreButton(root).click();
  const drawn = chart.options.length;
  resizeAll();
  resizeAll();
  assert.equal(chart.options.length, drawn, "a resize to the same width draws nothing new");
});

test("a theme switch that See more cannot draw is reported, and the tile still redraws", async () => {
  const { root, charts, document, window } = await opened();
  for (const chart of [perRound(root, charts), scatter(root, charts)]) chart.setOption = () => { throw new Error("chart cannot draw"); };
  const errors = [];
  const error = console.error;
  console.error = (...args) => errors.push(args[0]);
  try {
    const tileChart = tileBars(root, charts);
    const before = tileChart.options.length;
    window.getComputedStyle = () => ({ getPropertyValue: name => `var(${name}-dark)` });
    document.documentElement.dataset.theme = "dark";
    await settle();
    assert.ok(errors.some(message => /further charts/.test(message)), errors.join(" | "));
    assert.ok(tileChart.options.length > before, "the tile redrew");
  } finally {
    console.error = error;
  }
});

test("a name whose label box ECharts has not measured is left where ECharts put it", async () => {
  const { root, charts } = await opened();
  const [series] = scatter(root, charts).last.series;
  const nan = { x: Number.NaN, y: Number.NaN, width: Number.NaN, height: Number.NaN };
  assert.deepEqual(series.labelLayout({ dataIndex: 0, rect: nan, labelRect: nan }), {});
});

test("Score against cost puts one named point per model group at its cost and mean score, with no whiskers, every name kept", async () => {
  const { root, charts } = await opened();
  const option = scatter(root, charts).last;
  assert.deepEqual(option.series.map(series => series.type), ["scatter"]);
  const [series] = option.series;
  assert.equal(series.data.length, 10);
  const first = series.data.find(point => point.model === "model-6");
  assert.deepEqual(first.value, [10, 0.5]);
  assert.equal(series.label.show, true);
  assert.deepEqual(series.label.formatter({ data: first }).split("\n"), ["{name|model-6}", "{meta|codex / 1.0.0 · high}"], "named as the tile names its bars");
  assert.equal(typeof series.labelLayout, "function", "each name is placed beside its dot, clear of the others");
  assert.equal(option.xAxis.type, "value");
  assert.equal(option.xAxis.min, 0);
});

test("Score against cost moves every name clear of the others and keeps it on the chart, even when all of them start on one spot", async () => {
  // Measured at 1440px on 2026-11-15: ECharts 6.1.0's moveOverlap shiftY moved no scatter name, so the names overlapped.
  const { root, charts } = await opened();
  const chart = scatter(root, charts);
  const height = parseFloat(tile(root, "Score against cost").querySelector(".scatterChart").style.height);
  const [series] = chart.last.series;
  const boxes = series.data.map((_point, dataIndex) => {
    const placed = series.labelLayout({ dataIndex, rect: { x: 300, y: 200, width: 12, height: 12 }, labelRect: { x: 318, y: 192, width: 140, height: 28 } });
    assert.equal(placed.align, "left");
    assert.equal(placed.verticalAlign, "middle");
    return { x: placed.x, y: placed.y - 14, width: 140, height: 28 };
  });
  for (const [index, box] of boxes.entries()) {
    assert.ok(box.x >= 0 && box.y >= 0 && box.y + box.height <= height - 28, `name ${index} stays on the chart, above the cost ticks`);
    for (const other of boxes.slice(index + 1)) {
      assert.ok(box.x + box.width <= other.x || other.x + other.width <= box.x || box.y + box.height <= other.y || other.y + other.height <= box.y,
        `names ${index} and ${boxes.indexOf(other)} do not overlap`);
    }
  }
  // Measured at 390px on 2026-11-15: one column of 11 names ran past the canvas and grok-4.7's name was cut off.
  const column = series.data.map((_point, dataIndex) => series.labelLayout({
    dataIndex, rect: { x: 182, y: 200, width: 12, height: 12 }, labelRect: { x: 200, y: 192, width: 180, height: 28 } }));
  for (const [index, placed] of column.entries()) {
    assert.ok(placed.x >= 0, `name ${index} stays across`);
    assert.ok(placed.y - 14 >= 0 && placed.y + 14 <= height - 28, `name ${index} stays above the cost ticks in one column`);
  }
  const alone = series.labelLayout({ dataIndex: 0, rect: { x: 300, y: 200, width: 12, height: 12 }, labelRect: { x: 318, y: 192, width: 140, height: 28 } });
  assert.deepEqual([alone.x, alone.y], [318, 206], "a name with room keeps its place right of its dot, the layout restarting at the first label");
  // An unmeasured box is laid out at ROW_UNMEASURED wide, as the tile's own rows are.
  const edge = series.labelLayout({ dataIndex: 0, rect: { x: ROW_UNMEASURED - 20, y: 200, width: 12, height: 12 }, labelRect: { x: ROW_UNMEASURED - 2, y: 192, width: 140, height: 28 } });
  assert.ok(edge.x >= 0 && edge.x + 140 <= ROW_UNMEASURED, "a name with no room right of its dot moves left onto the chart");
  const middle = series.labelLayout({ dataIndex: 0, rect: { x: 150, y: 200, width: 12, height: 12 }, labelRect: { x: 168, y: 192, width: ROW_UNMEASURED - 100, height: 28 } });
  assert.ok(middle.x >= 0 && middle.x + ROW_UNMEASURED - 100 <= ROW_UNMEASURED, "a name too wide for either side slides inward to fit");
});

test("Score against cost keeps every name off every dot where the chart has room", async () => {
  // Measured at 1024px on 2026-11-15: names cleared each other but covered other groups' dots ("gemini-4-hydro●gen").
  const { root, charts } = await opened();
  const chart = scatter(root, charts);
  const [series] = chart.last.series;
  const dots = series.data.map(point => {
    const [x, y] = chart.convertToPixel({ seriesIndex: 0 }, point.value);
    return { x: x - 6, y: y - 6, width: 12, height: 12 };
  });
  const names = series.data.map((_point, dataIndex) => {
    const dot = dots[dataIndex];
    const placed = series.labelLayout({ dataIndex, rect: dot, labelRect: { x: dot.x + 18, y: dot.y - 8, width: 140, height: 28 } });
    return { x: placed.x, y: placed.y - 14, width: 140, height: 28 };
  });
  /** Whether boxes *a* and *b* share any px. */
  const meet = (a, b) => a.x < b.x + b.width && b.x < a.x + a.width && a.y < b.y + b.height && b.y < a.y + a.height;
  for (const [index, name] of names.entries()) {
    for (const [other, dot] of dots.entries()) assert.ok(!meet(name, dot), `name ${index} keeps off dot ${other}`);
  }
});

test("Score against cost spends no width on a reserved name margin and prints short cost ticks that drop where they would collide", async () => {
  // Measured at 390px on 2026-11-15: a margin kept for the longest name left a 200px plot whose ticks ran together.
  const { root, charts } = await opened();
  const option = scatter(root, charts).last;
  assert.ok(option.grid.right <= 16, "names find room themselves, so the plot keeps the width");
  assert.deepEqual([0, 100, 1250, 0.05].map(option.xAxis.axisLabel.formatter), ["$0", "$100", "$1.25K", "$0.05"]);
  assert.equal(option.xAxis.axisLabel.hideOverlap, true, "a tick label that would collide is dropped; names never are");
});

test("a model group with no cost has no bar and no point, and one with no tokens has no tokens bar, as the tile skips a model with no mean", async () => {
  const content = analysisContent();
  const parts = listing(index => (index === 0 ? { cost_per_round: null } : index === 1 ? { tokens_per_round: null } : {}), content);
  const { root, charts } = await opened(parts);
  const [noCost, noTokens] = content.models.map(model => model.model);
  const bars = () => perRound(root, charts).last.series[0].data.map(bar => bar.model);
  assert.ok(!bars().includes(noCost));
  assert.ok(bars().includes(noTokens));
  assert.ok(!scatter(root, charts).last.series[0].data.some(point => point.model === noCost));
  measure(root, "Total tokens").click();
  assert.ok(!bars().includes(noTokens));
  assert.ok(bars().includes(noCost));
});

test("a live update redraws both charts in place with the new figures", async () => {
  const { root, view, charts } = await opened();
  const made = charts.made.length;
  view.setParts(listing(index => ({ cost_per_round: 100 + index })), true);
  await settle();
  assert.equal(charts.made.length, made, "no chart is rebuilt");
  assert.deepEqual(perRound(root, charts).last.series[0].data.map(bar => bar.value).slice(0, 3), [100, 101, 102]);
  assert.ok(scatter(root, charts).last.series[0].data.some(point => point.value[0] === 109));
});

test("screen readers get each chart's figures as a hidden table", async () => {
  const { root } = await opened();
  const costs = tile(root, "Per round").querySelector("table[aria-label='Cost per round by model']");
  assert.ok(costs.closest(".srOnly"));
  assert.equal(costs.querySelectorAll("tbody tr").length, 10);
  const points = tile(root, "Score against cost").querySelector("table[aria-label='Mean score and cost per round by model']");
  assert.ok(points.closest(".srOnly"));
  assert.deepEqual([...points.querySelectorAll("thead th")].map(cell => cell.textContent), ["Model", "Mean score", "Cost per round"]);
});

test("Per round lays its bars out with the tile's own sizing, in its stacked form since no ring shares its row", () => {
  // A row with no ring is the tile's stacked row: the bars take the whole width, slotted against it, the plot 240px.
  assert.deepEqual(
    (({ stacked, slot, bar, left, barsWidth, frameWidth, plot }) => ({ stacked, slot, bar, left, barsWidth, frameWidth, plot }))(analysisLayout(1254, 11, false, 0, true)),
    { stacked: true, slot: 64, bar: 48, left: 8, barsWidth: 720, frameWidth: 720, plot: 240 });
  assert.equal(analysisLayout(316, 11, false, 0, true).slot, analysisLayout(316, 11).slot, "at a phone's width it is the tile's own stacked row");
});
