// The public Benchmarks page's "See more" under the Analysis tile: Per round bars and Score against cost, from the leaderboard.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { parseHTML } from "linkedom";
import { analysisLayout, barOption, ROW_UNMEASURED, tokens } from "../src/lib/public-benchmark/analysis.ts";
import { costText } from "../src/lib/public-benchmark/leaderboard.ts";
import { mountPage, usageCells } from "../src/lib/public-benchmark/render.ts";

/** Every resize watch made, so a test can report a resize to all of them. */
const watches = [];
/** A stand-in for the browser's ResizeObserver that only records each watch's callback. */
globalThis.ResizeObserver = class {
  /** Keep *callback* for `resizeAll`. */
  constructor(callback) { watches.push(callback); }
  /** Keep nothing; `resizeAll` reports a resize to every watch. */
  observe() {}
};
/** Report a resize to every watch made since the *from*th, as a browser does when a box changes size. */
const resizeAll = (from = 0) => { for (const callback of watches.slice(from)) callback([]); };
/** Node has no frames, so a deferred callback runs at once. */
globalThis.requestAnimationFrame = /** Run *callback* now. */ callback => { callback(0); return 0; };

/** A stored document read from this folder's fixtures. */
const fixture = name => JSON.parse(readFileSync(new URL(`./fixtures/${name}`, import.meta.url), "utf8"));
/** The `analysis` part a real build wrote. */
const analysisContent = () => fixture("public-analysis-part.json");

/** The page's parts with a leaderboard row per analysis model, each a copy of the stored row with *figures*(index) over it. */
function listing(figures = () => ({}), content = analysisContent()) {
  const stored = fixture("public-benchmark-parts.json");
  const board = stored.find(/** Whether *part* is the leaderboard. */ part => part.part === "leaderboard").content;
  const [row] = board.rows;
  board.rows = content.models.map(/** The stored row as *model*'s, ranked *index* + 1. */ (model, index) => ({
    ...row, rank: index + 1, model: model.model, harness: model.harness, reasoning: model.reasoning,
    mean_score: 0.5 + index / 40, cost_per_round: 10 + 7 * index, tokens_per_round: 1000 * (20 - index), ...figures(index),
  }));
  return [...stored, { listingId: "l", part: "analysis", digest: "d", content }];
}

/** A stand-in for the ECharts module that keeps every chart made with its options; *breaks* lists which `init` calls,
 *  counted from 0, throw, and `state.broken` makes every chart's draw throw while it is true. */
function fakeCharts(breaks = []) {
  const made = [];
  const state = { broken: false, inits: 0, labelWidth: 50, unmeasured: [] };
  const module = {
    /** A chart on *box* that records its options. */
    init(box) {
      if (breaks.includes(state.inits++)) throw new Error("chart cannot start");
      const chart = {
        box, options: [], merges: [], hiddenAtResize: [], disposed: false,
        /** Record *option* and whether it replaces the last one whole, and place its names as ECharts does while drawing. */
        setOption(option, notMerge = false) {
          if (state.broken) throw new Error("chart cannot draw");
          this.options.push(option);
          this.merges.push(notMerge);
          for (const series of option.series ?? []) {
            series.data?.forEach(/** Lay out point *dataIndex*'s name, *state.labelWidth* px wide, right of its dot, or NaN if listed in *state.unmeasured*. */ (point, dataIndex) => {
              if (series.type !== "scatter" || !series.labelLayout) return;
              const [x, y] = state.unmeasured.includes(dataIndex) ? [Number.NaN, Number.NaN] : this.convertToPixel({ seriesIndex: 0 }, point.value);
              series.labelLayout({ dataIndex, rect: { x: x - 6, y: y - 6, width: 12, height: 12 }, labelRect: { x: x + 12, y: y - 14, width: state.labelWidth, height: 28 } });
            });
          }
        },
        /** Do nothing; the tests read options. */
        dispatchAction() {},
        /** Note whether the box was hidden when measured, since a hidden box has no size to take. */
        resize() { this.hiddenAtResize.push(Boolean(this.box.closest("[hidden]"))); },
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
  return { made, state, load: /** The stand-in module. */ async () => module };
}

/** A page whose charts come from a stand-in, *breaks* as `fakeCharts` takes it, and whose "See more" module load is
 *  counted, the first *failedLoads* of them failing. */
function page({ breaks = [], failedLoads = 0 } = {}) {
  const { document, window } = parseHTML("<!doctype html><html><body><main></main></body></html>");
  window.getComputedStyle = /** Styles whose every token reads `var(name)`. */ () => ({ getPropertyValue: /** `var(name)`. */ name => `var(${name})` });
  const root = document.querySelector("main");
  const charts = fakeCharts(breaks);
  const more = { loads: 0 };
  /** Count a load of See more's module, failing the first *failedLoads*. */
  const loadMore = () => {
    more.loads += 1;
    return more.loads <= failedLoads ? Promise.reject(new Error("chunk failed")) : import("../src/lib/public-benchmark/analysis-more.ts");
  };
  const view = mountPage(root, /** Ignore the runs parts asked for. */ () => {}, charts.load, loadMore);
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
/** Each bar's value in *data*. */
const values = data => data.map(/** *bar*'s value. */ bar => bar.value);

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

test("one See more button sits under the tile, closed, with no further chart and none of their code loaded", /** Fails if the charts' code loads with the page instead of on the first opening. */ async () => {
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

test("See more opens Per round then Score against cost under the tile, loads their code once, and closes again", /** Fails if the button loses its expanded state or its link to the area it opens. */ async () => {
  const { root, more } = await opened();
  const button = moreButton(root);
  assert.equal(button.getAttribute("aria-expanded"), "true");
  assert.equal(button.textContent, "See less");
  const host = section(root).querySelector(".analysisMore");
  assert.equal(button.getAttribute("aria-controls"), host.id);
  assert.deepEqual([...host.querySelectorAll(".moreTile h3")].map(/** *node*'s title. */ node => node.textContent), ["Per round", "Score against cost"]);
  button.click();
  assert.equal(host.hidden, true);
  assert.equal(button.getAttribute("aria-expanded"), "false");
  button.click();
  await settle();
  assert.equal(host.hidden, false);
  assert.equal(more.loads, 1);
});

test("the opened tiles carry no caption or note: only each title, the switch and the charts", /** Fails if any visible text beyond a title or a switch button is added to either tile. */ async () => {
  const { root } = await opened();
  const host = section(root).querySelector(".analysisMore");
  const words = [...host.querySelectorAll(".moreTile")].map(
    /** The titles and buttons *node* shows. */ node => [...node.querySelectorAll("h3, button")].map(/** *each*'s text. */ each => each.textContent));
  assert.deepEqual(words, [["Per round", "Cost", "Total tokens", "Input tokens", "Cached tokens", "Output tokens"], ["Score against cost"]]);
  for (const node of host.querySelectorAll(".moreTile p, .moreTile figcaption")) assert.ok(node.closest(".srOnly"), node.textContent);
});

test("Per round opens on Cost: the tile's upright bars, cheapest first, each printing its cost, on a linear axis from 0", /** Fails if a bar's printed cost outgrows three figures or the names stop leaning as the tile's do. */ async () => {
  const { root, charts } = await opened();
  assert.equal(measure(root, "Cost").getAttribute("aria-pressed"), "true");
  assert.equal(measure(root, "Total tokens").getAttribute("aria-pressed"), "false");
  const option = perRound(root, charts).last;
  const series = option.series[0];
  assert.equal(series.type, "bar");
  assert.deepEqual(values(series.data), [10, 17, 24, 31, 38, 45, 52, 59, 66, 73]);
  assert.deepEqual(series.data.map(/** *bar*'s printed value. */ bar => series.label.formatter({ value: bar.value })).slice(0, 2), ["$10", "$17"]);
  // Measured at 390px on 2026-11-15: "$229.25" outran the tile's 40px least slot and ran into its neighbour's value.
  assert.deepEqual([13.61, 735.17, 0.0042].map(/** *value* as a bar prints it. */ value => series.label.formatter({ value })), ["$13.6", "$735", "$0.0042"],
    "each bar prints three figures, its exact cost staying in the hover card and table");
  assert.equal(option.yAxis.type, "value");
  assert.equal(option.yAxis.min, 0);
  assert.equal(option.xAxis.axisLabel.rotate, 70, "the names lean as the tile's do");
  const tileOption = tileBars(root, charts).last;
  assert.deepEqual(Object.keys(option.xAxis.axisLabel.rich), Object.keys(tileOption.xAxis.axisLabel.rich));
});

test("Input, Cached and Output tokens each draw their own leaderboard field as bars, fewest first, named in the table", /** Fails if a token measure is missing from the switch or reads another field. */ async () => {
  const fields = { "Input tokens": "input_tokens_per_round", "Cached tokens": "cached_tokens_per_round", "Output tokens": "output_tokens_per_round" };
  const { root, charts } = await opened(listing(/** Each field its own figures, so a bar shows which it read. */ index => ({
    input_tokens_per_round: 5000 + 100 * index, cached_tokens_per_round: 3000 - 100 * index, output_tokens_per_round: 700 + index,
  })));
  for (const [button, field] of Object.entries(fields)) {
    measure(root, button).click();
    assert.equal(measure(root, button).getAttribute("aria-pressed"), "true", button);
    const series = perRound(root, charts).last.series[0];
    const expected = { input_tokens_per_round: [5000, 5100, 5200], cached_tokens_per_round: [2100, 2200, 2300], output_tokens_per_round: [700, 701, 702] }[field];
    assert.deepEqual(values(series.data).slice(0, 3), expected, button);
    assert.ok(tile(root, "Per round").querySelector(`table[aria-label='${button} per round by model']`), `${button}'s table`);
  }
});

test("a zero is a value: a group with 0 cached tokens keeps a zero-height bar that prints 0", /** Fails if a zero drops out like a missing value. */ async () => {
  const { root, charts } = await opened(listing(/** The first group caches nothing; the second has no count. */ index =>
    ({ cached_tokens_per_round: index === 0 ? 0 : index === 1 ? null : 400 + index })));
  measure(root, "Cached tokens").click();
  const series = perRound(root, charts).last.series[0];
  assert.equal(series.data[0].value, 0);
  assert.equal(series.label.formatter({ value: 0 }), "0");
  assert.equal(series.data.length, analysisContent().models.length - 1, "only the group with no count is left out");
});

test("a stored row written before a token field existed has no bar for it, and the other measures still draw", /** Fails if a missing field draws as a bar or breaks the chart. */ async () => {
  const parts = listing();
  const board = parts.find(/** Whether *part* is the leaderboard. */ part => part.part === "leaderboard").content;
  delete board.rows[0].input_tokens_per_round;
  const { root, charts } = await opened(parts);
  measure(root, "Input tokens").click();
  const series = perRound(root, charts).last.series[0];
  assert.equal(series.data.length, board.rows.length - 1, "the row without the field is left out");
  assert.ok(series.data.every(/** Whether *bar* has a number. */ bar => Number.isFinite(bar.value)));
  measure(root, "Cost").click();
  assert.equal(perRound(root, charts).last.series[0].data.length, board.rows.length, "Cost still draws every group");
});

test("a token measure no group has says so in one line, and one where every group is 0 draws zero-height bars", /** Fails if the new measures stop sharing the empty notice or drop zeros. */ async () => {
  const { root } = await opened(listing(/** No cached count anywhere. */ () => ({ cached_tokens_per_round: null })));
  measure(root, "Cached tokens").click();
  assert.equal(tile(root, "Per round").querySelector(".noPairs")?.textContent, "No model has a cached tokens per round yet.");
  const zeros = await opened(listing(/** Every group outputs nothing. */ () => ({ output_tokens_per_round: 0 })));
  measure(zeros.root, "Output tokens").click();
  const series = perRound(zeros.root, zeros.charts).last.series[0];
  assert.deepEqual(values(series.data), Array(analysisContent().models.length).fill(0));
  assert.equal(series.label.formatter({ value: 0 }), "0");
});

test("each bar prints as many of three figures as fit its slot, so at a phone's width no cost outruns it, from under a cent to millions", /** Fails if a bar's printed value can be wider than its slot at any magnitude. */ async () => {
  // Measured at 390px on 2026-11-15: "$229.25" (47px) outran the 40px least slot; "$0.0000123" would take 69px.
  const mine = watches.length;
  const costs = [0.0000123, 0.4271, 1_234_567];
  const { root, charts } = await opened(listing(/** The three costs first, then plain ones. */ index => ({ cost_per_round: costs[index] ?? 2 + index })));
  const host = section(root).querySelector(".analysisMore");
  /** Set See more's and the bars column's width to *px*, then report the resize. */
  const widen = px => {
    for (const box of [host, tile(root, "Per round").querySelector(".barColumn")]) Object.defineProperty(box, "clientWidth", { value: px, configurable: true });
    resizeAll(mine);
  };
  /** How each bar prints *values* now. */
  const printed = values => values.map(/** *value* as a bar prints it. */ value => perRound(root, charts).last.series[0].label.formatter({ value }));
  widen(316);
  assert.deepEqual(printed(costs), ["<1¢", "$0.43", "$1.2M"]);
  // 7.2px a character is the module's estimate for 12px semibold text where no canvas measures it (`NAME_CHAR`).
  for (const text of printed(values(perRound(root, charts).last.series[0].data))) assert.ok(text.length * 7.2 <= 40, `${text} fits the 40px least slot`);
  widen(0);
  assert.deepEqual(printed(costs), ["$0.0000123", "$0.427", "$1.23M"], "with the tile's full width, each keeps three figures");
});

test("where the page has a canvas, a bar's printed value is measured with it rather than estimated", /** Fails if the measured branch is skipped, so a value the canvas fits is shortened by the estimate. */ async () => {
  const mine = watches.length;
  const drawn = page();
  const make = drawn.document.createElement.bind(drawn.document);
  // A canvas that measures every character 4px wide, under the 7.2px estimate, so "$0.427" (24px) fits a 40px slot.
  const pen = { font: "", measureText: /** *text* at 4px a character. */ text => ({ width: text.length * 4 }) };
  drawn.document.createElement = /** *tag*, a canvas carrying the measuring pen. */ tag => (tag === "canvas" ? Object.assign(make(tag), { getContext: /** The pen. */ () => pen }) : make(tag));
  drawn.view.setParts(listing(/** The first cost, then plain ones. */ index => ({ cost_per_round: index === 0 ? 0.4271 : 2 + index })), true);
  await settle();
  moreButton(drawn.root).click();
  await settle();
  await settle();
  for (const box of [section(drawn.root).querySelector(".analysisMore"), tile(drawn.root, "Per round").querySelector(".barColumn")]) Object.defineProperty(box, "clientWidth", { value: 316, configurable: true });
  resizeAll(mine);
  const label = perRound(drawn.root, drawn.charts).last.series[0].label;
  assert.equal(label.formatter({ value: 0.4271 }), "$0.427", "the measured three figures fit, where the estimate would print $0.43");
  assert.match(pen.font, /^600 12px /, "measured in the value's own font");
});

test("a reader who asks for reduced motion gets See more's charts unanimated", /** Fails if See more animates its charts for a reader who asked for reduced motion. */ async () => {
  const drawn = page();
  drawn.window.matchMedia = /** Reduced motion asked for. */ query => ({ matches: query === "(prefers-reduced-motion: reduce)" });
  drawn.view.setParts(listing(), true);
  await settle();
  moreButton(drawn.root).click();
  await settle();
  await settle();
  assert.equal(perRound(drawn.root, drawn.charts).last.animation, false);
  assert.equal(scatter(drawn.root, drawn.charts).last.animation, false);
});

test("Per round's frame takes focus and a name only while its bars scroll", /** Fails if a scrolling frame has no focus stop or name, or a frame that fits keeps them. */ async () => {
  const mine = watches.length;
  const { root } = await opened();
  const frame = tile(root, "Per round").querySelector(".barFrame");
  /** Set See more's and the bars column's width to *px*, then report the resize. */
  const widen = px => {
    for (const box of [section(root).querySelector(".analysisMore"), tile(root, "Per round").querySelector(".barColumn")]) Object.defineProperty(box, "clientWidth", { value: px, configurable: true });
    resizeAll(mine);
  };
  /** The frame's focus and name attributes. */
  const marks = () => ["tabindex", "role", "aria-label"].map(/** *name*'s value. */ name => frame.getAttribute(name));
  widen(316);
  assert.deepEqual(marks(), ["0", "group", "Cost per round by model"], "ten bars at their least slot scroll at a phone's width");
  measure(root, "Total tokens").click();
  assert.equal(frame.getAttribute("aria-label"), "Total tokens per round by model", "the name follows the switch");
  widen(0);
  assert.deepEqual(marks(), [null, null, null], "with the tile's full width the bars fit and the frame is no focus stop");
});

test("Per round's exact cost reaches each bar's hover card and the table, whatever the bar prints", /** Fails if the short printer replaces the exact cost in the hover card or table, or either drops it. */ async () => {
  const costs = [0.0000123, 13.6149];
  const { root, charts } = await opened(listing(/** The two costs first, then plain ones. */ index => ({ cost_per_round: costs[index] ?? 20 + index })));
  const option = perRound(root, charts).last;
  /** The hover card of the bar for *value*. */
  const hover = value => option.tooltip.formatter({ data: option.series[0].data.find(/** Whether *bar* is *value*'s. */ bar => bar.value === value) });
  assert.match(hover(0.0000123), /\$0\.000012 per round/);
  assert.match(hover(13.6149), /\$13\.61 per round/);
  const cells = [...tile(root, "Per round").querySelectorAll("table[aria-label='Cost per round by model'] tbody td")].map(/** *cell*'s text. */ cell => cell.textContent);
  assert.ok(cells.includes("$0.000012") && cells.includes("$13.61"), "the table gives both exact costs");
});

test("the switch moves Per round to total tokens on the same chart, each bar printing its compact count", /** Fails if the switch makes a new chart or the hover card drops the exact count. */ async () => {
  const { root, charts } = await opened();
  const chart = perRound(root, charts);
  const made = charts.made.length;
  measure(root, "Total tokens").click();
  assert.equal(charts.made.length, made, "no new chart");
  assert.equal(measure(root, "Total tokens").getAttribute("aria-pressed"), "true");
  assert.equal(measure(root, "Cost").getAttribute("aria-pressed"), "false");
  const series = chart.last.series[0];
  assert.deepEqual(values(series.data), [11000, 12000, 13000, 14000, 15000, 16000, 17000, 18000, 19000, 20000]);
  assert.equal(series.label.formatter({ value: 11000 }), "11K");
  assert.equal(series.label.formatter({ value: 1_477_000_000 }), "1.48B");
  assert.match(chart.last.tooltip.formatter({ data: series.data[0] }), /11,000 tokens per round/, "the hover card keeps the exact count");
});

test("a fractional token count reads in the hover card and table as the leaderboard prints it for the same row", /** Fails if See more prints tokens per round other than as the leaderboard's whole-token figure. */ async () => {
  const parts = listing(/** The first group with a fractional token count. */ index => (index === 0 ? { tokens_per_round: 1234.6 } : {}));
  const row = parts.find(/** Whether *part* is the leaderboard. */ part => part.part === "leaderboard").content.rows[0];
  const printed = `${usageCells(row).exactTokens} tokens`;
  const { root, charts } = await opened(parts);
  measure(root, "Total tokens").click();
  const option = perRound(root, charts).last;
  const bar = option.series[0].data.find(/** Whether *each* is the row's bar. */ each => each.model === row.model);
  assert.equal(bar.figures, `${printed} per round`, "the hover card shows the leaderboard's figure");
  const cells = [...tile(root, "Per round").querySelectorAll("table[aria-label='Total tokens per round by model'] tbody td")].map(/** *cell*'s text. */ cell => cell.textContent);
  assert.ok(cells.includes(printed), "the table shows the leaderboard's figure");
});

test("a closed See more draws nothing, and opening it again shows figures that changed while it was closed", /** Fails if a live update draws into the hidden, zero-height tiles. */ async () => {
  const { root, view, charts } = await opened();
  const chart = perRound(root, charts);
  moreButton(root).click();
  const drawn = chart.options.length;
  view.setParts(listing(/** Costs from 100 up. */ index => ({ cost_per_round: 100 + index })), true);
  await settle();
  // Measured at 1440px on 2026-11-15: drawing into the closed, zero-height boxes made ECharts warn once per chart.
  assert.equal(chart.options.length, drawn, "nothing is drawn into the closed tiles");
  moreButton(root).click();
  assert.deepEqual(values(chart.last.series[0].data).slice(0, 2), [100, 101]);
});

test("each model group keeps its tile colour in Per round and in Score against cost", /** Fails if either chart colours its groups by their own order instead of the tile's. */ async () => {
  const { root, charts } = await opened();
  /** Each bar's or point's colour by its model. */
  const colours = data => Object.fromEntries(data.map(/** *item*'s model and colour. */ item => [item.model, item.itemStyle.color]));
  const own = colours(tileBars(root, charts).last.series[0].data);
  const bars = colours(perRound(root, charts).last.series[0].data);
  const points = colours(scatter(root, charts).last.series[0].data);
  for (const [model, colour] of Object.entries(bars)) assert.equal(colour, own[model], model);
  for (const [model, colour] of Object.entries(points)) assert.equal(colour, own[model], model);
});

test("each model group keeps its tile colour when the leaderboard lists other groups than the tile", /** Fails if colours follow row position, or a group the tile lacks reuses a tile group's colour. */ async () => {
  // Measured at 1024px on 2026-11-15: claude-opus-5-5 was orange in the tile and teal under See more.
  const parts = listing();
  const board = parts.find(/** Whether *part* is the leaderboard. */ part => part.part === "leaderboard").content;
  board.rows = board.rows.filter(/** Drop every third row. */ (_row, index) => index % 3 !== 0);
  board.rows.push({ ...board.rows[0], model: "aaa-only-on-the-board", mean_score: 0.4, cost_per_round: 5, tokens_per_round: 900 });
  const { root, charts } = await opened(parts);
  /** Each bar's or point's colour by its model, harness and reasoning. */
  const colours = data => new Map(data.map(/** *item*'s group and colour. */ item => [`${item.model}|${item.harness}|${item.reasoning}`, item.itemStyle.color]));
  // The tile's own groups are a pair's: All draws the leaderboard's rows, the board-only group among them.
  section(root).querySelectorAll(".analysisTile .pairChip")[1].click();
  const own = colours(tileBars(root, charts).last.series[0].data);
  const seen = [...colours(perRound(root, charts).last.series[0].data), ...colours(scatter(root, charts).last.series[0].data)];
  for (const [group, colour] of seen) if (own.has(group)) assert.equal(colour, own.get(group), group);
  const extra = seen.find(/** Whether this is the board-only group. */ ([group]) => group.startsWith("aaa-only-on-the-board"))[1];
  assert.ok(![...own.values()].includes(extra), "a group the tile lacks takes a colour no tile group has");
});

test("See more whose code fails to load closes again, and the next opening loads it", /** Fails if a failed load leaves an empty area open or is never retried. */ async () => {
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

test("See more whose second chart cannot start throws the first away and closes again", /** Fails if a half-made pair of charts leaks the first one. */ async () => {
  // The tile makes charts 0 and 1; See more makes 2 and 3.
  const { root, charts } = await opened(listing(), { breaks: [3] });
  assert.equal(charts.made.length, 3);
  assert.equal(charts.made[2].disposed, true, "the chart already made is thrown away");
  assert.equal(section(root).querySelector(".analysisMore").hidden, true);
});

test("See more that cannot draw keeps its charts, and opening it again draws into them instead of making more", /** Fails if every failed draw adds another pair of charts and resize watches. */ async () => {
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

test("opening See more again draws each chart once, though its box resizes as it opens and as it is drawn", /** Fails if a resize to an unchanged width redraws the same scene. */ async () => {
  const mine = watches.length;
  const { root, charts } = await opened();
  const chart = perRound(root, charts);
  moreButton(root).click();
  moreButton(root).click();
  const drawn = chart.options.length;
  resizeAll(mine);
  resizeAll(mine);
  assert.equal(chart.options.length, drawn, "a resize to the same width draws nothing new");
});

test("a theme switch that See more cannot draw is reported, and the tile still redraws", /** Fails if See more's throw is swallowed or stops the tile's own redraw. */ async () => {
  const { root, charts, document, window } = await opened();
  for (const chart of [perRound(root, charts), scatter(root, charts)]) chart.setOption = /** Fail to draw. */ () => { throw new Error("chart cannot draw"); };
  const errors = [];
  const error = console.error;
  console.error = /** Keep the message logged. */ (...args) => errors.push(args[0]);
  try {
    const tileChart = tileBars(root, charts);
    const before = tileChart.options.length;
    window.getComputedStyle = /** Dark styles. */ () => ({ getPropertyValue: /** `var(name-dark)`. */ name => `var(${name}-dark)` });
    document.documentElement.dataset.theme = "dark";
    await settle();
    assert.ok(errors.some(/** Whether *message* reports See more. */ message => /further charts/.test(message)), errors.join(" | "));
    assert.ok(tileChart.options.length > before, "the tile redrew");
  } finally {
    console.error = error;
  }
});

test("a name whose label box ECharts has not measured is left where ECharts put it", /** Fails if an unmeasured label is placed at NaN or sends the search looping. */ async () => {
  const { root, charts } = await opened();
  const [series] = scatter(root, charts).last.series;
  const nan = { x: Number.NaN, y: Number.NaN, width: Number.NaN, height: Number.NaN };
  assert.deepEqual(series.labelLayout({ dataIndex: 0, rect: nan, labelRect: nan }), {});
});

test("a first name ECharts has not measured still starts a new layout and sends Score against cost to its list", /** Fails if an unmeasured first label returns before the layout resets or without calling `missed`. */ async () => {
  const { root, view, charts } = page();
  charts.state.unmeasured = [0];
  view.setParts(listing(), true);
  await settle();
  moreButton(root).click();
  await settle();
  await settle();
  assert.equal(scatter(root, charts).last.series[0].label.show, false, "the dots drop their names");
  assert.equal(tile(root, "Score against cost").querySelector(".pointLegend").hidden, false, "the list names every group");
});

test("with no group holding both a mean score and a cost, Score against cost hides, and shows again once one does", /** Fails if an empty scatter draws a blank chart. */ async () => {
  const { root, view } = await opened(listing(/** No group has a mean score. */ () => ({ mean_score: null })));
  assert.equal(tile(root, "Score against cost").hidden, true, "nothing to plot, no tile");
  assert.equal(tile(root, "Per round").hidden, false, "the bars still show");
  view.setParts(listing(), true);
  await settle();
  assert.equal(tile(root, "Score against cost").hidden, false);
});

test("a row with no complete round draws a bar and a dot at the summed cost its leaderboard row prints", /** Fails if See more drops, relabels or recomputes a zero-round row, so the charts and the table disagree. */ async () => {
  const parts = listing(/** The first group with no complete round but a summed cost. */ index => (index === 0 ? { rounds: 0, cost_per_round: 12.3456 } : {}));
  const row = parts.find(/** Whether *part* is the leaderboard. */ part => part.part === "leaderboard").content.rows[0];
  const printed = usageCells(row).cost;
  const { root, charts } = await opened(parts);
  const bar = perRound(root, charts).last.series[0].data.find(/** Whether *each* is the row's bar. */ each => each.model === row.model);
  assert.equal(bar.figures, `${printed} per round`, "the bar's hover card shows the leaderboard's figure");
  const dot = scatter(root, charts).last.series[0].data.find(/** Whether *each* is the row's dot. */ each => each.model === row.model);
  assert.ok(dot.figures.endsWith(`${printed} per round`), "the dot's hover card shows the leaderboard's figure");
});

test("a name never covers a connector placed before it", /** Fails if a candidate name is checked against earlier names and dots but not earlier lines. */ async () => {
  const { root, charts } = await opened();
  const [series] = scatter(root, charts).last.series;
  // Clear of every dot: the first name sits right of its dot, its connector along y = 50 from x 300 to 318.
  const first = series.labelLayout({ dataIndex: 0, rect: { x: 294, y: 44, width: 12, height: 12 }, labelRect: { x: 318, y: 36, width: 50, height: 28 } });
  assert.equal(first.x, 318);
  // Right of its dot, the second name would sit at x 307 to 317, y 40 to 60, over that connector.
  const second = series.labelLayout({ dataIndex: 1, rect: { x: 305, y: 74, width: 12, height: 12 }, labelRect: { x: 307, y: 40, width: 10, height: 20 } });
  const box = { x: second.x, y: second.y - 10, width: 10, height: 20 };
  assert.ok(box.x + box.width <= 300 || box.x >= 318 || box.y + box.height < 50 || box.y > 50, `the second name keeps off the first connector (${box.x}, ${box.y})`);
});

test("a mean score outside 0 to 1 gives Score against cost a score axis that fits every point", /** Fails if the 0-to-1 bounds clip an out-of-range score. */ async () => {
  const { root, charts } = await opened(listing(/** The first group scoring 1.2. */ index => (index === 0 ? { mean_score: 1.2 } : {})));
  const { yAxis } = scatter(root, charts).last;
  assert.equal(yAxis.scale, true, "the axis fits the points");
  assert.equal(yAxis.min, undefined);
  assert.equal(yAxis.max, undefined);
});

test("Score against cost puts one named point per model group at its cost and mean score, with no whiskers, every name kept", /** Fails if a second series such as error bars appears, or the names stop matching the tile's. */ async () => {
  const { root, charts } = await opened();
  const option = scatter(root, charts).last;
  assert.deepEqual(option.series.map(/** *series*'s type. */ series => series.type), ["scatter"]);
  const [series] = option.series;
  assert.equal(series.data.length, 10);
  const first = series.data.find(/** Whether *point* is model-6's. */ point => point.model === "model-6");
  assert.deepEqual(first.value, [10, 0.5]);
  assert.equal(series.label.show, true);
  assert.equal(series.label.formatter({ data: first }), "{name|model-6}", "one line, the model alone, since no other group shares it");
  assert.equal(typeof series.labelLayout, "function", "each name is placed beside its dot, clear of the others");
  assert.equal(option.xAxis.type, "value");
  assert.equal(option.xAxis.min, 0);
});

test("with room, Score against cost names each dot beside itself, off every other dot and name, with no line crossing", /** Fails if a name strays more than its own height from its dot, or lands on a dot, a name or a line. */ async () => {
  // Measured at 390px on 2026-11-15: names stepped a chart-height away and their lines crossed other dots.
  const { root, charts } = await opened();
  const chart = scatter(root, charts);
  const [series] = chart.last.series;
  assert.equal(series.label.show, true, "every name fits beside its own dot, so the dots keep their names");
  const dots = series.data.map(/** *point*'s dot box. */ point => {
    const [x, y] = chart.convertToPixel({ seriesIndex: 0 }, point.value);
    return { x: x - 6, y: y - 6, width: 12, height: 12 };
  });
  const names = dots.map(/** The box the placer gives dot *dataIndex*'s name. */ (dot, dataIndex) => {
    const placed = series.labelLayout({ dataIndex, rect: dot, labelRect: { x: dot.x + 18, y: dot.y - 8, width: 50, height: 28 } });
    return { x: placed.x, y: placed.y - 14, width: 50, height: 28 };
  });
  /** Whether boxes *a* and *b* share any px. */
  const meet = (a, b) => a.x < b.x + b.width && b.x < a.x + a.width && a.y < b.y + b.height && b.y < a.y + a.height;
  for (const [index, name] of names.entries()) {
    const dot = dots[index];
    assert.ok(Math.abs(name.y + 14 - (dot.y + 6)) <= 28, `name ${index} sits within its own height of its dot`);
    assert.ok(name.x >= dot.x + 12 || name.x + 50 <= dot.x, `name ${index} sits beside its dot, not over it`);
    for (const [other, box] of dots.entries()) assert.ok(!meet(name, box), `name ${index} keeps off dot ${other}`);
    for (const other of names.slice(index + 1)) assert.ok(!meet(name, other), `name ${index} keeps off name ${names.indexOf(other)}`);
  }
});

test("a name with no room beside its own dot, or one wider than the chart, makes Score against cost list the groups instead", /** Fails if a name is forced away from its dot, slid inward or cut off rather than handed to the legend. */ async () => {
  // Measured at 390px on 2026-11-15: three names ran past the right edge and grok-4.7's sat on the cost axis.
  const { root, charts } = await opened();
  const series = scatter(root, charts).last.series[0];
  const placed = series.labelLayout({ dataIndex: 0, rect: { x: 100, y: 200, width: 12, height: 12 }, labelRect: { x: 118, y: 192, width: ROW_UNMEASURED, height: 28 } });
  assert.deepEqual(placed, {}, "a name wider than the chart is not placed at all");
  const crowd = [0, 1, 2, 3].map(/** Place name *dataIndex* on the shared spot. */ dataIndex => series.labelLayout({ dataIndex, rect: { x: 300, y: 200, width: 12, height: 12 }, labelRect: { x: 318, y: 192, width: 140, height: 28 } }));
  assert.deepEqual(crowd.at(-1), {}, "names stacked on one spot run out of room beside it");
});

test("below the width where every name fits beside its dot, Score against cost drops the names and lists the groups under the chart, cheapest first", /** Fails if the narrow chart keeps its names, or the list loses a group, its colour, its order or its figures. */ async () => {
  const mine = watches.length;
  const { root, charts } = await opened();
  const scatterTile = tile(root, "Score against cost");
  /** The list under the chart. */
  const legend = () => scatterTile.querySelector(".pointLegend");
  assert.ok(!legend() || legend().hidden, "with room the dots carry their names and no list shows");
  const host = section(root).querySelector(".analysisMore");
  for (const box of [host, scatterTile.querySelector(".scatterChart")]) Object.defineProperty(box, "clientWidth", { value: 200, configurable: true });
  charts.state.labelWidth = 140;
  resizeAll(mine);
  const chart = scatter(root, charts);
  const [series] = chart.last.series;
  assert.equal(series.label.show, false, "the dots drop their names");
  assert.equal(series.labelLayout, undefined);
  assert.equal(legend().hidden, false);
  const items = [...legend().querySelectorAll("li")];
  assert.equal(items.length, series.data.length, "one row per model group");
  for (const [index, item] of items.entries()) {
    const point = series.data[index];
    assert.equal(item.querySelector(".pointSwatch").style.background, point.itemStyle.color, `row ${index} wears its dot's colour`);
    assert.match(item.textContent, new RegExp(`${point.model}.*${point.harness}.*${point.value[1].toFixed(2)}`));
  }
  const costs = series.data.map(/** *point*'s cost. */ point => point.value[0]);
  assert.deepEqual(costs, [...costs].sort(/** Cheapest first. */ (a, b) => a - b), "cheapest first");
  for (const box of [host, scatterTile.querySelector(".scatterChart")]) Object.defineProperty(box, "clientWidth", { value: 0, configurable: true });
  charts.state.labelWidth = 50;
  resizeAll(mine);
  assert.equal(scatter(root, charts).last.series[0].label.show, true, "wide again, the names come back");
  assert.equal(legend().hidden, true);
});

test("Score against cost fits its score axis to the points, a tenth past each, as the app's card does", /** Fails if the axis spans 0 to 1 again, so points between 0.59 and 0.73 share one band. */ async () => {
  // Measured at 1440px on 2026-11-15: an axis from 0 to 1.00 left every point between 0.59 and 0.73 and two thirds of the tile blank.
  const { root, charts } = await opened();
  const { yAxis } = scatter(root, charts).last;
  assert.deepEqual([yAxis.min({ min: 0.59, max: 0.73 }), yAxis.max({ min: 0.59, max: 0.73 })], [0.4, 0.9]);
  assert.deepEqual([yAxis.min({ min: 0.05, max: 0.97 }), yAxis.max({ min: 0.05, max: 0.97 })], [0, 1], "never past 0 or 1");
});

test("Score against cost spends no width on a reserved name margin and prints short cost ticks that drop where they would collide", /** Fails if a right margin is kept for names or cost ticks print in full. */ async () => {
  // Measured at 390px on 2026-11-15: a margin kept for the longest name left a 200px plot whose ticks ran together.
  const { root, charts } = await opened();
  const option = scatter(root, charts).last;
  assert.ok(option.grid.right <= 16, "names find room themselves, so the plot keeps the width");
  assert.deepEqual([0, 100, 1250, 0.05].map(option.xAxis.axisLabel.formatter), ["$0", "$100", "$1.25K", "$0.05"]);
  assert.equal(option.xAxis.axisLabel.hideOverlap, true, "a tick label that would collide is dropped; names never are");
});

test("a model group with no cost has no bar and no point, and one with no tokens has no tokens bar, as the tile skips a model with no mean", /** Fails if a missing value draws as a zero bar or point, or hides the group on the other measure. */ async () => {
  const content = analysisContent();
  const parts = listing(/** No cost for the first group, no tokens for the second. */ index => [{ cost_per_round: null }, { tokens_per_round: null }][index] ?? {}, content);
  const { root, charts } = await opened(parts);
  const [noCost, noTokens] = content.models.map(/** *model*'s name. */ model => model.model);
  /** The models Per round shows bars for. */
  const bars = () => perRound(root, charts).last.series[0].data.map(/** *bar*'s model. */ bar => bar.model);
  assert.ok(!bars().includes(noCost));
  assert.ok(bars().includes(noTokens));
  assert.ok(!scatter(root, charts).last.series[0].data.some(/** Whether *point* is the costless group's. */ point => point.model === noCost));
  measure(root, "Total tokens").click();
  assert.ok(!bars().includes(noTokens));
  assert.ok(bars().includes(noCost));
});

test("a live update redraws both charts in place with the new figures", /** Fails if a live update rebuilds the charts or leaves either one on the old figures. */ async () => {
  const { root, view, charts } = await opened();
  const made = charts.made.length;
  view.setParts(listing(/** Costs from 100 up. */ index => ({ cost_per_round: 100 + index })), true);
  await settle();
  assert.equal(charts.made.length, made, "no chart is rebuilt");
  assert.deepEqual(values(perRound(root, charts).last.series[0].data).slice(0, 3), [100, 101, 102]);
  assert.ok(scatter(root, charts).last.series[0].data.some(/** Whether *point* has the new top cost. */ point => point.value[0] === 109));
});

test("screen readers get each chart's figures as a hidden table", /** Fails if either table shows on screen, loses a row or renames its columns. */ async () => {
  const { root } = await opened();
  const costs = tile(root, "Per round").querySelector("table[aria-label='Cost per round by model']");
  assert.ok(costs.closest(".srOnly"));
  assert.equal(costs.querySelectorAll("tbody tr").length, 10);
  const points = tile(root, "Score against cost").querySelector("table[aria-label='Mean score and cost per round by model']");
  assert.ok(points.closest(".srOnly"));
  assert.deepEqual([...points.querySelectorAll("thead th")].map(/** *cell*'s text. */ cell => cell.textContent), ["Model", "Mean score", "Cost per round"]);
});

test("Per round lays its bars out with the tile's own sizing, in its stacked form since no ring shares its row", /** Fails if a ring-less row keeps the ring row's 64px slot, or a phone row differs from the tile's. */ () => {
  // Measured at 1440px on 2026-11-15: held to the ring row's 64px slot, the bars filled 55% of the tile and left the rest empty.
  /** The layout fields this test checks. */
  const sizes = ({ stacked, slot, bar, left, barsWidth, frameWidth, plot }) => ({ stacked, slot, bar, left, barsWidth, frameWidth, plot });
  assert.deepEqual(sizes(analysisLayout(1254, 11, { alone: true })),
    { stacked: true, slot: 96, bar: 72, left: 8, barsWidth: 1072, frameWidth: 1072, plot: 240 });
  assert.ok(analysisLayout(1254, 11).slot <= 64, "a row beside the ring keeps the ring row's slot");
  const mid = analysisLayout(880, 11, { alone: true });
  assert.ok(mid.slot > 64 && mid.barsWidth <= 880 && mid.barsWidth > 880 - 11, "short of the widest bar, the slots grow until the bars fill the tile");
  assert.equal(analysisLayout(316, 11, { alone: true }).slot, analysisLayout(316, 11).slot, "at a phone's width it is the tile's own stacked row");
});

test("the bar builder takes its motion, value text and axis by name, so a caller cannot swap them", /** Fails if `barOption` goes back to positional flags. */ () => {
  const { document } = page();
  const t = tokens(document.body);
  const option = barOption([], t, { bar: 30, left: 8, names: 40 }, { animate: false, print: String, axis: { min: 0 } });
  assert.equal(option.animation, false);
  assert.equal(option.yAxis.min, 0);
});

test("the rich-text span helper stays inside the Analysis module, its one user", /** Fails if `span` is exported with no module importing it. */ async () => {
  assert.equal("span" in await import("../src/lib/public-benchmark/analysis.ts"), false);
});

test("See more's module reads the row shape and cost text from a leaf module, never back from the page renderer", /** Fails if the lazy chunk imports `render.ts`, closing a loop through the page. */ () => {
  const source = readFileSync(new URL("../src/lib/public-benchmark/analysis-more.ts", import.meta.url), "utf8");
  assert.doesNotMatch(source, /from "\.\/render\.ts"/);
});

test("the whole-token count is formatted once, in the leaf module, for the leaderboard cell and See more alike", /** Fails if the page renderer or See more formats whole tokens on its own again, so the two can drift. */ async () => {
  assert.equal((await import("../src/lib/public-benchmark/leaderboard.ts")).wholeTokens(1234.6), "1,235");
  for (const file of ["render.ts", "analysis-more.ts"]) {
    const source = readFileSync(new URL(`../src/lib/public-benchmark/${file}`, import.meta.url), "utf8");
    assert.doesNotMatch(source, /toLocaleString/, `${file} uses the shared formatter`);
  }
});

test("a cost under a hundredth of a cent keeps two figures, so a nonzero cost never reads as $0.0000", /** Fails if a tiny per-round cost rounds to zero in the hover card or table. */ () => {
  assert.equal(costText(0.0000123), "$0.000012");
  assert.deepEqual([12.345, 0.0042, 0].map(costText), ["$12.35", "$0.0042", "$0.0000"], "larger costs print as before");
  const row = { rounds: 1, tokens_per_round: null, completion_seconds_per_round: null, cost_per_round: 0.0000123 };
  assert.equal(usageCells(row).cost, "$0.000012", "the leaderboard cell prints the same two figures");
});

test("Score against cost gives a tiny cost two figures in its hover card, its table and the list under it", /** Fails if any scatter surface prints a tiny nonzero cost as $0.0000. */ async () => {
  const { root, view, charts } = page();
  charts.state.unmeasured = [0];
  view.setParts(listing(/** A tiny cost for the first group. */ index => (index === 0 ? { cost_per_round: 0.0000123 } : {})), true);
  await settle();
  moreButton(root).click();
  await settle();
  await settle();
  const option = scatter(root, charts).last;
  const dot = option.series[0].data.find(/** Whether *point* has the tiny cost. */ point => point.value[0] === 0.0000123);
  assert.match(option.tooltip.formatter({ data: dot }), /\$0\.000012 per round/);
  const pointTile = tile(root, "Score against cost");
  const cells = [...pointTile.querySelectorAll("tbody td")].map(/** *cell*'s text. */ cell => cell.textContent);
  assert.ok(cells.includes("$0.000012"), "the table gives the exact cost");
  assert.match(pointTile.querySelector(".pointLegend").textContent, /\$0\.000012 per round/, "the list gives it too");
});

test("charts with nothing to draw are neither resized nor drawn while hidden, and draw once their tile shows again", /** Fails if a leaderboard update resizes or redraws a chart whose box is hidden. */ async () => {
  /** Rows with no mean score and no cost, the total tokens set to *tokens*. */
  const empty = tokens => listing(/** No score or cost, *tokens* tokens. */ () => ({ mean_score: null, cost_per_round: null, tokens_per_round: tokens }));
  const { root, view, charts } = await opened(empty(500));
  view.setParts(empty(600), true);
  await settle();
  const both = () => [perRound(root, charts), scatter(root, charts)];
  assert.deepEqual(both().map(/** *chart*'s resizes. */ chart => chart.hiddenAtResize), [[], []], "no resize while hidden");
  assert.deepEqual(both().map(/** *chart*'s draws. */ chart => chart.options.length), [0, 0], "no draw while hidden");
  view.setParts(listing(), true);
  await settle();
  assert.deepEqual(both().map(/** *chart*'s resizes. */ chart => chart.hiddenAtResize), [[false], [false]], "each is sized once it shows");
  assert.deepEqual(both().map(/** *chart*'s points. */ chart => chart.last.series[0].data.length), [10, 10]);
});

test("a dot's name is one line, its model, gaining the harness only where another group on the chart has the same model", /** Fails if the names go back to two lines or two claude-opus-5-5 groups read alike. */ async () => {
  const content = analysisContent();
  Object.assign(content.models[0], { model: "claude-opus-5-5", harness: "claude-code / 2.1.0" });
  Object.assign(content.models[1], { model: "claude-opus-5-5", harness: "antigravity-cli / 1.4.12" });
  const { root, charts } = await opened(listing(undefined, content));
  const [series] = scatter(root, charts).last.series;
  const names = series.data.map(/** *point*'s name. */ point => series.label.formatter({ data: point }));
  assert.ok(names.every(/** Whether *name* is one line. */ name => !name.includes("\n")), names.join(" | "));
  assert.ok(names.includes("{name|claude-opus-5-5} {meta|claude-code / 2.1.0}"));
  assert.ok(names.includes("{name|claude-opus-5-5} {meta|antigravity-cli / 1.4.12}"));
  assert.ok(names.includes("{name|model-4}"), "a model no other group has keeps its bare name");
});

test("two groups sharing model and harness name their reasoning too, so their dots read apart", /** Fails if groups differing only in reasoning get the same name. */ async () => {
  const content = analysisContent();
  Object.assign(content.models[0], { model: "claude-opus-5-5", harness: "claude-code / 2.1.0", reasoning: "high" });
  Object.assign(content.models[1], { model: "claude-opus-5-5", harness: "claude-code / 2.1.0", reasoning: "medium" });
  const { root, charts } = await opened(listing(undefined, content));
  const [series] = scatter(root, charts).last.series;
  const names = series.data.map(/** *point*'s name. */ point => series.label.formatter({ data: point }));
  assert.ok(names.includes("{name|claude-opus-5-5} {meta|claude-code / 2.1.0 · high}"), names.join(" | "));
  assert.ok(names.includes("{name|claude-opus-5-5} {meta|claude-code / 2.1.0 · medium}"), names.join(" | "));
});

test("two groups sharing model, harness and reasoning take the tile colour in leaderboard order, until the API publishes a group key", /** Fails if today's identity match changes without the group key that replaces it. */ async () => {
  const parts = listing();
  const board = parts.find(/** Whether *part* is the leaderboard. */ part => part.part === "leaderboard").content;
  const original = board.rows.find(/** Whether *row* is model-3's. */ row => row.model === "model-3");
  board.rows.push({ ...original, cost_per_round: 999 });
  const { root, charts } = await opened(parts);
  const tileColour = tileBars(root, charts).last.series[0].data.find(/** Whether *bar* is model-3's. */ bar => bar.model === "model-3").itemStyle.color;
  const twins = perRound(root, charts).last.series[0].data.filter(/** Whether *bar* is a model-3 group. */ bar => bar.model === "model-3");
  assert.equal(twins.find(/** The first row's bar. */ bar => bar.value === original.cost_per_round).itemStyle.color, tileColour);
  assert.notEqual(twins.find(/** The copy's bar. */ bar => bar.value === 999).itemStyle.color, tileColour);
});

test("groups the tile lacks never share a colour with a group on the chart while the palette has one free", /** Fails if a board-only group wraps onto a shown tile group's colour with fewer than 17 groups drawn. */ async () => {
  const content = analysisContent();
  const extra = ["model-x0", "model-x1"].map(/** A twelfth-group copy named *model*. */ model => ({ ...content.models[0], model }));
  content.models.push(...extra);
  for (const pair of content.pairs) pair.means.push(...extra.map(/** A mean for the added group. */ () => ({ mean: 0.3, scored: pair.tasks })));
  const parts = listing(undefined, content);
  const board = parts.find(/** Whether *part* is the leaderboard. */ part => part.part === "leaderboard").content;
  board.rows = board.rows.filter(/** Keep model-0 and five others. */ row => ["model-0", "model-1", "model-2", "model-3", "model-4", "model-5"].includes(row.model));
  board.rows.push(...[0, 1, 2, 3, 4].map(/** Board-only group *n*. */ n => ({ ...board.rows[0], model: `zz-new-${n}`, cost_per_round: 50 + n })));
  const { root, charts } = await opened(parts);
  const colours = perRound(root, charts).last.series[0].data.map(/** *bar*'s colour. */ bar => bar.itemStyle.color);
  assert.equal(colours.length, 11);
  assert.equal(new Set(colours).size, 11, "eleven groups, eleven colours");
});

test("once the tile's sixteen groups wear every colour, a group the tile lacks starts the palette over as a seventeenth row does", /** Fails if a board-only group past the palette takes any fill but the first, unlike the tile's own seventeenth row. */ async () => {
  const content = analysisContent();
  const extra = [0, 1, 2, 3, 4, 5].map(/** A further tile group *n*. */ n => ({ ...content.models[0], model: `model-x${n}` }));
  content.models.push(...extra);
  for (const pair of content.pairs) pair.means.push(...extra.map(/** A mean for the added group. */ () => ({ mean: 0.3, scored: pair.tasks })));
  const parts = listing(undefined, content);
  const board = parts.find(/** Whether *part* is the leaderboard. */ part => part.part === "leaderboard").content;
  board.rows.push({ ...board.rows[0], model: "zz-new", cost_per_round: 500 });
  const { root, charts } = await opened(parts);
  /** The colour of *model*'s bar. */
  const colour = model => perRound(root, charts).last.series[0].data.find(/** Whether *bar* is *model*'s. */ bar => bar.model === model).itemStyle.color;
  assert.equal(new Set(content.models.map(/** *group*'s colour. */ group => colour(group.model))).size, 16, "sixteen tile groups, sixteen colours");
  assert.equal(colour("zz-new"), colour("model-0"), "the seventeenth group takes the first fill");
});

test("an analysis part that goes while See more's charts load leaves the page whole, and See more draws when it returns", /** Fails if See more's load, finishing after the part went, throws instead of handing over no tile groups. */ async () => {
  const failures = [];
  /** Keep a promise rejection nobody handled. */
  const keep = reason => failures.push(reason);
  process.on("unhandledRejection", keep);
  try {
    const { root, view, charts } = page();
    view.setParts(listing(), true);
    await settle();
    moreButton(root).click();
    view.setParts(listing().filter(/** Whether *part* is not the analysis part. */ part => part.part !== "analysis"), true);
    await settle();
    await settle();
    assert.equal(section(root).hidden, true, "with no part the section hides");
    view.setParts(listing(), true);
    await settle();
    assert.equal(section(root).hidden, false);
    assert.equal(perRound(root, charts).last.series[0].data.length, 10, "See more draws every group once the part returns");
    assert.deepEqual(failures, [], "nothing threw while no part was held");
  } finally {
    process.off("unhandledRejection", keep);
  }
});

test("a model group with a cost but no mean score keeps its cost bar and has no dot", /** Fails if a missing mean reaches the scatter as a point. */ async () => {
  const content = analysisContent();
  const { root, charts } = await opened(listing(/** No mean for the first group. */ index => (index === 0 ? { mean_score: null } : {}), content));
  const [noMean] = content.models.map(/** *model*'s name. */ model => model.model);
  assert.ok(perRound(root, charts).last.series[0].data.some(/** Whether *bar* is the meanless group's. */ bar => bar.model === noMean));
  assert.ok(!scatter(root, charts).last.series[0].data.some(/** Whether *point* is the meanless group's. */ point => point.model === noMean));
});

test("a measure no group has yet says so in one line in place of the bars", /** Fails if an empty measure draws an empty chart or loses its notice. */ async () => {
  const { root } = await opened(listing(/** No cost on any group. */ () => ({ cost_per_round: null })));
  const perRoundTile = tile(root, "Per round");
  assert.equal(perRoundTile.querySelector(".noPairs").textContent, "No model has a cost per round yet.");
  assert.equal(perRoundTile.querySelector(".barFrame").hidden, true);
  measure(root, "Total tokens").click();
  assert.equal(perRoundTile.querySelector(".noPairs"), null, "the tokens measure has values, so its bars return");
  assert.equal(perRoundTile.querySelector(".barFrame").hidden, false);
});

test("See more that cannot draw shows both tables in place of its charts, the switch and a resize included", /** Fails if a draw error escapes a click or leaves sighted visitors blank charts and hidden figures. */ async () => {
  const drawn = page();
  drawn.view.setParts(listing(), true);
  await settle();
  drawn.charts.state.broken = true;
  const mine = watches.length;
  const error = console.error;
  console.error = /** Keep the expected report quiet. */ () => {};
  try {
    moreButton(drawn.root).click();
    await settle();
    await settle();
    const perRoundTile = tile(drawn.root, "Per round");
    const costs = perRoundTile.querySelector("table[aria-label='Cost per round by model']");
    assert.equal(costs.closest(".srOnly"), null, "the figures show as a table");
    assert.equal(perRoundTile.querySelector(".barFrame").hidden, true);
    assert.equal(tile(drawn.root, "Score against cost").querySelector("table").closest(".srOnly"), null);
    assert.equal(tile(drawn.root, "Score against cost").querySelector(".scatterChart").hidden, true);
    assert.doesNotThrow(/** Switch to total tokens. */ () => measure(drawn.root, "Total tokens").click());
    assert.ok(perRoundTile.querySelector("table[aria-label='Total tokens per round by model']"), "the switch still moves the table");
    assert.doesNotThrow(/** Report a resize to this page's watches. */ () => resizeAll(mine), "See more's own resize watch reports instead of throwing");
  } finally {
    console.error = error;
  }
  drawn.charts.state.broken = false;
  measure(drawn.root, "Cost").click();
  assert.ok(tile(drawn.root, "Per round").querySelector("table").closest(".srOnly"), "a draw that works hides the table again");
  assert.equal(tile(drawn.root, "Per round").querySelector(".barFrame").hidden, false);
});

test("a failed draw is drawn again on switching back to the view that last drew", /** Fails if the last good scene stays cached through a failed draw, so the switch and charts stay stuck. */ async () => {
  const drawn = page();
  drawn.view.setParts(listing(), true);
  await settle();
  moreButton(drawn.root).click();
  await settle();
  await settle();
  drawn.charts.state.broken = true;
  const error = console.error;
  console.error = /** Keep the expected report quiet. */ () => {};
  try {
    measure(drawn.root, "Total tokens").click();
  } finally {
    console.error = error;
  }
  drawn.charts.state.broken = false;
  measure(drawn.root, "Cost").click();
  assert.equal(measure(drawn.root, "Cost").getAttribute("aria-pressed"), "true", "the switch shows Cost again");
  assert.equal(tile(drawn.root, "Per round").querySelector(".barFrame").hidden, false, "the bars show again");
  assert.ok(tile(drawn.root, "Per round").querySelector("table[aria-label='Cost per round by model']").closest(".srOnly"));
});

test("charts recovering from a failed draw are shown before they are measured", /** Fails if a retry sizes the charts while their boxes are still hidden, leaving them sized to nothing. */ async () => {
  const drawn = page();
  drawn.view.setParts(listing(), true);
  await settle();
  drawn.charts.state.broken = true;
  const mine = watches.length;
  const error = console.error;
  console.error = /** Keep the expected report quiet. */ () => {};
  try {
    moreButton(drawn.root).click();
    await settle();
    await settle();
  } finally {
    console.error = error;
  }
  const charts = drawn.charts.made.filter(/** See more's two charts. */ chart => chart.box.closest(".analysisMore"));
  const from = charts.map(/** Resizes so far. */ chart => chart.hiddenAtResize.length);
  drawn.charts.state.broken = false;
  resizeAll(mine);
  const later = charts.flatMap(/** Whether each resize after recovery found its box hidden. */ (chart, index) => chart.hiddenAtResize.slice(from[index]));
  assert.ok(later.length >= 2, "both charts were measured again");
  assert.deepEqual([...new Set(later)], [false], "each chart was visible when measured");
});

test("See more opened again while its first load is failing loads again instead of closing", /** Fails if a visitor's latest opening is lost to the earlier load's failure. */ async () => {
  const { root, view, more } = page({ failedLoads: 1 });
  view.setParts(listing(), true);
  await settle();
  const button = moreButton(root);
  button.click();
  button.click();
  button.click();
  await settle();
  await settle();
  await settle();
  assert.equal(more.loads, 2);
  assert.equal(section(root).querySelector(".analysisMore").hidden, false);
  assert.ok(tile(root, "Per round"), "the latest opening draws the tiles");
});

test("See more under a hidden section draws nothing, and draws the latest figures when the section returns", /** Fails if a live update draws into charts whose section is hidden. */ async () => {
  const { root, view, charts } = await opened();
  const chart = perRound(root, charts);
  /** The page's parts without the analysis part, costs from *from* up. */
  const withoutTile = from => listing(/** Costs from *from*. */ index => ({ cost_per_round: from + index })).filter(/** Drop the tile's part. */ part => part.part !== "analysis");
  view.setParts(withoutTile(100), true);
  await settle();
  assert.equal(section(root).hidden, true);
  const drawn = chart.options.length;
  view.setParts(withoutTile(200), true);
  await settle();
  assert.equal(chart.options.length, drawn, "nothing is drawn under the hidden section");
  view.setParts(listing(/** Costs from 300. */ index => ({ cost_per_round: 300 + index })), true);
  await settle();
  assert.deepEqual(values(chart.last.series[0].data).slice(0, 2), [300, 301]);
});

test("two model groups with the same cost and score make Score against cost list the groups, since no name can sit by a dot of its own", /** Fails if both names are placed around one overdrawn dot. */ async () => {
  const { root, charts } = await opened(listing(/** The second group at the first one's cost and score. */ index => (index === 1 ? { cost_per_round: 10, mean_score: 0.5 } : {})));
  assert.equal(scatter(root, charts).last.series[0].label.show, false, "the dots drop their names");
  assert.equal(tile(root, "Score against cost").querySelector(".pointLegend").hidden, false, "the list names every group");
});

test("a connector that would touch another one, end to end along one line, counts as crossing it, so the name goes to the dot's other side", /** Fails if touching or collinear connectors pass the line check. */ async () => {
  const { root, charts } = await opened();
  const [series] = scatter(root, charts).last.series;
  // Clear of every dot: the first name sits right of its dot, its connector along y = 300 from x 506 to 518.
  const first = series.labelLayout({ dataIndex: 0, rect: { x: 500, y: 294, width: 12, height: 12 }, labelRect: { x: 518, y: 286, width: 50, height: 28 } });
  assert.equal(first.x, 518);
  // Right of its own dot, the second name's connector would run along y = 300 from x 494 to 506 and touch the first one's start.
  const second = series.labelLayout({ dataIndex: 1, rect: { x: 488, y: 294, width: 12, height: 12 }, labelRect: { x: 506, y: 286, width: 10, height: 28 } });
  assert.ok(second.x + 10 <= 488, `the second name goes left of its dot, not right (${second.x})`);
});

test("a connector that would run along the edge of another dot or another name counts as crossing it, so the name moves", /** Fails if a line only touching a box passes the placer's line check. */ async () => {
  const { root, charts } = await opened();
  const chart = scatter(root, charts);
  const [series] = chart.last.series;
  // A dot with no other dot within 40px to its left or right, so only its own top edge lies under the connector below.
  const centres = series.data.map(/** *point*'s dot centre. */ point => chart.convertToPixel({ seriesIndex: 0 }, point.value));
  const [cx, cy] = centres.find(/** Whether *c* has room on both sides. */ ([x, y]) => centres.every(/** Whether *o* is clear. */ ([ox, oy]) => (ox === x && oy === y) || Math.abs(ox - x) > 40 || Math.abs(oy - y) > 20));
  // A dot 30px left of the found one's top edge; right of it, its connector runs along that edge to x cx + 12.
  const near = series.labelLayout({ dataIndex: 0, rect: { x: cx - 36, y: cy - 12, width: 12, height: 12 }, labelRect: { x: cx + 12, y: cy - 20, width: 10, height: 28 } });
  assert.notDeepEqual([near.x, near.y], [cx + 12, cy - 6], "the connector touching the other dot's top edge is refused");
  // A name at x 518 to 568, y 286 to 314; a dot left of it whose connector would run along that name's top edge.
  series.labelLayout({ dataIndex: 0, rect: { x: 500, y: 294, width: 12, height: 12 }, labelRect: { x: 518, y: 286, width: 50, height: 28 } });
  const touching = series.labelLayout({ dataIndex: 1, rect: { x: 474, y: 280, width: 12, height: 12 }, labelRect: { x: 575, y: 272, width: 10, height: 28 } });
  assert.notDeepEqual([touching.x, touching.y], [575, 286], "the connector touching the other name's top edge is refused");
});

test("each name's connector line misses every other dot, every name and every other line",/** Fails if the placer's line checks regress, so a connector crosses a dot, a name or another connector. */ async () => {
  const { root, charts } = await opened();
  const chart = scatter(root, charts);
  const [series] = chart.last.series;
  const dots = series.data.map(/** *point*'s dot box. */ point => {
    const [x, y] = chart.convertToPixel({ seriesIndex: 0 }, point.value);
    return { x: x - 6, y: y - 6, width: 12, height: 12 };
  });
  const placed = dots.map(/** The name box and connector the placer gives dot *dataIndex*. */ (dot, dataIndex) => {
    const at = series.labelLayout({ dataIndex, rect: dot, labelRect: { x: dot.x + 18, y: dot.y - 8, width: 50, height: 28 } });
    const name = { x: at.x, y: at.y - 14, width: 50, height: 28 };
    const [cx, cy] = [dot.x + 6, dot.y + 6];
    const end = [name.x > cx ? name.x : name.x + name.width, Math.min(Math.max(cy, name.y), name.y + name.height)];
    return { name, line: [[cx, cy], end] };
  });
  /** The points every px along *line*, both ends included. */
  const along = ([[x1, y1], [x2, y2]]) => {
    const steps = Math.max(1, Math.ceil(Math.hypot(x2 - x1, y2 - y1)));
    return Array.from({ length: steps + 1 }, /** Point *n*. */ (_, n) => [x1 + ((x2 - x1) * n) / steps, y1 + ((y2 - y1) * n) / steps]);
  };
  /** Whether point *p* lies inside *box* or on its edge, since a connector touching a dot or name counts as crossing it. */
  const inside = ([x, y], box) => x >= box.x && x <= box.x + box.width && y >= box.y && y <= box.y + box.height;
  /** Which side of line *l* point *p* is on. */
  const side = ([[x1, y1], [x2, y2]], [x, y]) => Math.sign((x2 - x1) * (y - y1) - (y2 - y1) * (x - x1));
  for (const [index, { line }] of placed.entries()) {
    for (const [other, dot] of dots.entries()) if (other !== index) assert.ok(!along(line).some(/** Inside *dot*. */ p => inside(p, dot)), `line ${index} misses dot ${other}`);
    for (const [other, { name }] of placed.entries()) if (other !== index) assert.ok(!along(line).some(/** Inside *name*. */ p => inside(p, name)), `line ${index} misses name ${other}`);
    for (const { line: next } of placed.slice(index + 1)) {
      const crossing = side(line, next[0]) * side(line, next[1]) < 0 && side(next, line[0]) * side(next, line[1]) < 0;
      assert.ok(!crossing, `line ${index} misses line ${placed.findIndex(/** The other line. */ entry => entry.line === next)}`);
    }
  }
});

test("drawn through the real chart module, Score against cost prints every group's name with a connector to its dot", /** Fails if ECharts drops the scatter, its names or their label lines. */ async () => {
  const { use } = await import("echarts/core");
  const { SVGRenderer } = await import("echarts/renderers");
  use([SVGRenderer]);
  const { init } = await import("../src/lib/public-benchmark/analysis-charts.ts");
  const { mountMore } = await import("../src/lib/public-benchmark/analysis-more.ts");
  const parts = listing();
  const { rows } = parts.find(/** Whether *part* is the leaderboard. */ part => part.part === "leaderboard").content;
  const { models } = parts.find(/** Whether *part* is the analysis. */ part => part.part === "analysis").content;
  const { document, window } = parseHTML("<!doctype html><html><body><div></div></body></html>");
  window.getComputedStyle = /** Styles whose every token reads `var(name)`. */ () => ({ getPropertyValue: /** `var(name)`. */ name => `var(${name})` });
  const made = [];
  const size = { width: ROW_UNMEASURED, height: Math.max(360, rows.length * 32 + 64) };
  /** A server-side SVG chart as wide as an unmeasured row and as tall as See more draws its scatter; with no box to read, a resize keeps that size. */
  const ssr = () => {
    const chart = init(null, null, { renderer: "svg", ssr: true, ...size });
    const resize = chart.resize.bind(chart);
    chart.resize = /** Resize to *size*. */ () => resize(size);
    made.push(chart);
    return chart;
  };
  mountMore(document, document.querySelector("div"), { init: ssr }).set(rows, models);
  const svg = made[1].renderToSVGString();
  made.forEach(/** Throw *chart* away. */ chart => chart.dispose());
  for (const row of rows) assert.ok(svg.includes(`>${row.model}</text>`), `${row.model} is named`);
  assert.equal((svg.match(/<polyline [^>]*stroke="var\(--rule\)"/g) ?? []).length, rows.length, "one label line per named dot");
});
