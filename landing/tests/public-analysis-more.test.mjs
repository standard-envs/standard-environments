// The public Benchmarks page's "See more" under the Analysis tile: Per round, Ranked, Wall time per trial and Score per $100
// bars, from the leaderboard and measures parts.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { parseHTML } from "linkedom";
import { analysisLayout, barOption, ROW_UNMEASURED, tokens } from "../src/lib/public-benchmark/analysis.ts";
import { costText, formatDuration, wholeTokens } from "../src/lib/public-benchmark/leaderboard.ts";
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

/** The page's parts with a leaderboard row per analysis model, each a copy of the stored row with *figures*(index) over it,
 *  and a `measures` row per model, the stored one's medians and round totals times index + 1 with *measured*(index) over it. */
function listing(figures = () => ({}), content = analysisContent(), measured = () => ({})) {
  const stored = fixture("public-benchmark-parts.json");
  const board = stored.find(/** Whether *part* is the leaderboard. */ part => part.part === "leaderboard").content;
  const [row] = board.rows;
  board.rows = content.models.map(/** The stored row as *model*'s, ranked *index* + 1. */ (model, index) => ({
    ...row, rank: index + 1, model: model.model, harness: model.harness, reasoning: model.reasoning,
    mean_score: 0.5 + index / 40, cost_per_round: 10 + 7 * index, tokens_per_round: 1000 * (20 - index), ...figures(index),
  }));
  const kept = fixture("public-measures-row.json");
  const rows = content.models.map(/** The stored measures row as *model*'s, its figures scaled by *index* + 1. */ (model, index) => ({
    ...kept, model: model.model, harness: model.harness, reasoning: model.reasoning, group: `g${index}`,
    measures: kept.measures.map(/** *each* scaled. */ each => ({ ...each, median: each.median === null ? null : each.median * (index + 1) })),
    rounds: kept.rounds.map(/** *each* scaled. */ each => ({ ...each, total: each.total * (index + 1) })), ...measured(index),
  }));
  return [...stored, { listingId: "l", part: "analysis", digest: "d", content }, { listingId: "l", part: "measures", digest: "m", content: { rows } }];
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
        box, options: [], merges: [], hiddenAtResize: [], disposed: false,
        /** Record *option* and whether it replaces the last one whole. */
        setOption(option, notMerge = false) {
          if (state.broken) throw new Error("chart cannot draw");
          this.options.push(option);
          this.merges.push(notMerge);
        },
        /** Do nothing; the tests read options. */
        dispatchAction() {},
        /** Note whether the box was hidden when measured, since a hidden box has no size to take. */
        resize() { this.hiddenAtResize.push(Boolean(this.box.closest("[hidden]"))); },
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
  const more = { loads: 0, asks: [], scrolls: [] };
  window.scrollBy = /** Keep each scroll the page asks for. */ options => more.scrolls.push(options);
  /** Count a load of See more's module, failing the first *failedLoads*. */
  const loadMore = () => {
    more.loads += 1;
    return more.loads <= failedLoads ? Promise.reject(new Error("chunk failed")) : import("../src/lib/public-benchmark/analysis-more.ts");
  };
  const view = mountPage(root, /** Ignore the runs parts asked for. */ () => {}, charts.load, loadMore,
    /** Keep each measure By task asks for. */ measure => more.asks.push(measure));
  return { root, view, charts, more, document, window };
}

/** Let pending loads finish. */
const settle = () => new Promise(resolve => setTimeout(resolve, 0));
/** The Analysis section. */
const section = root => root.querySelector(".analysisSection");
/** The "See more" button. */
const moreButton = root => section(root).querySelector(".moreButton");
/** The opened tile titled *title*. */
const tile = (root, title) => [...section(root).querySelectorAll(".moreTile")].find(node => node.querySelector("h3")?.firstChild?.textContent === title);
/** The bar chart drawn into *box*. */
const chartIn = (charts, box) => charts.made.find(made => made.box === box);
/** The See more tiles' titles, in page order. */
const TITLES = ["Per round", "Ranked", "Wall time per trial", "Score per $100"];
/** By task, hidden until its measure's part arrives. */
const BY_TASK = "By task";
/** The bar chart of the tile titled *title*. */
const barsOf = (root, charts, title) => chartIn(charts, tile(root, title).querySelector(".barChart"));
/** The Per round chart. */
const perRound = (root, charts) => barsOf(root, charts, "Per round");
/** The Score per $100 chart. */
const scoreBars = (root, charts) => barsOf(root, charts, "Score per $100");
/** The tile's own bar chart, the mean scores. */
const tileBars = (root, charts) => chartIn(charts, section(root).querySelector(".analysisTile .barChart"));
/** The switch button reading *text* in the tile titled *title*. */
const measure = (root, text, title = "Per round") => [...tile(root, title).querySelectorAll(".pairChip")].find(node => node.textContent === text);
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
  const host = section(root).querySelector(".analysisMore");
  assert.equal(button.previousElementSibling, host, "the control comes after what it opens");
  assert.equal(host.previousElementSibling.className, "analysisTile");
  assert.equal(button.querySelector("svg").getAttribute("aria-hidden"), "true", "its chevron is not read out");
  assert.equal(section(root).querySelectorAll(".moreTile").length, 0);
  assert.equal(more.loads, 0);
});

test("See more opens Per round, Ranked, Wall time per trial and Score per $100 under the tile, loads their code once, and closes again", /** Fails if the button loses its expanded state or its link to the area it opens. */ async () => {
  const { root, more } = await opened();
  const button = moreButton(root);
  assert.equal(button.getAttribute("aria-expanded"), "true");
  assert.equal(button.textContent, "See less");
  const host = section(root).querySelector(".analysisMore");
  assert.equal(button.getAttribute("aria-controls"), host.id);
  assert.deepEqual([...host.querySelectorAll(".moreTile h3")].map(/** *node*'s title. */ node => node.firstChild.textContent), [...TITLES, BY_TASK]);
  button.click();
  assert.equal(host.hidden, true);
  assert.equal(button.getAttribute("aria-expanded"), "false");
  button.click();
  await settle();
  assert.equal(host.hidden, false);
  assert.equal(more.loads, 1);
});

test("the opened tiles carry no caption or note: only each title, the switch and the charts", /** Fails if any visible text beyond a title or a switch button is added to either tile. */ async () => {
  const { root, view } = await opened();
  view.setByTask("input_tokens", byTaskPart(TASKS));
  const host = section(root).querySelector(".analysisMore");
  const words = [...host.querySelectorAll(".moreTile")].map(
    /** The titles and buttons *node* shows. */ node => [...node.querySelectorAll("h3, button:not(.aboutButton)")].map(/** *each*'s text. */ each => (each.matches("h3") ? each.firstChild : each).textContent));
  assert.deepEqual(words, [
    ["Per round", "Cost", "Total tokens", "Input tokens", "Cached tokens", "Output tokens", "Reasoning tokens"],
    ["Ranked", "Input tokens", "Output tokens", "Cached tokens", "Reasoning tokens", "Cache write tokens", "Uncached input tokens", "Thinking share", "Cache hit rate", "Cost"],
    ["Wall time per trial"], ["Score per $100"], [BY_TASK, ...RANKED_KEYS.map(/** The button. */ ([name]) => name)],
  ]);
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
  for (const title of TITLES) assert.equal(barsOf(drawn.root, drawn.charts, title).last.animation, false, title);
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

test("each model group keeps its tile colour in every See more chart", /** Fails if any chart colours its groups by their own order instead of the tile's. */ async () => {
  const { root, charts } = await opened();
  /** Each bar's colour by its model. */
  const colours = data => Object.fromEntries(data.map(/** *item*'s model and colour. */ item => [item.model, item.itemStyle.color]));
  const own = colours(tileBars(root, charts).last.series[0].data);
  for (const title of TITLES) {
    for (const [model, colour] of Object.entries(colours(barsOf(root, charts, title).last.series[0].data))) assert.equal(colour, own[model], `${title}: ${model}`);
  }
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
  // The tile's own groups are its biggest domain's: All draws the leaderboard's rows, the board-only group among them.
  section(root).querySelectorAll(".analysisTile .pairChips:not(.axisSwitch) .pairChip")[1].click();
  const own = colours(tileBars(root, charts).last.series[0].data);
  const seen = [...colours(perRound(root, charts).last.series[0].data), ...colours(scoreBars(root, charts).last.series[0].data)];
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
  for (const title of TITLES) barsOf(root, charts, title).setOption = /** Fail to draw. */ () => { throw new Error("chart cannot draw"); };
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

test("a row with no complete round draws a Per round bar at the summed cost its leaderboard row prints, and its score per $100 from it", /** Fails if See more drops, relabels or recomputes a zero-round row, so the charts and the table disagree. */ async () => {
  const parts = listing(/** The first group with no complete round but a summed cost. */ index => (index === 0 ? { rounds: 0, cost_per_round: 12.3456 } : {}));
  const row = parts.find(/** Whether *part* is the leaderboard. */ part => part.part === "leaderboard").content.rows[0];
  const printed = usageCells(row).cost;
  const { root, charts } = await opened(parts);
  const bar = perRound(root, charts).last.series[0].data.find(/** Whether *each* is the row's bar. */ each => each.model === row.model);
  assert.equal(bar.figures, `${printed} per round`, "the bar's hover card shows the leaderboard's figure");
  const score = scoreBars(root, charts).last.series[0].data.find(/** Whether *each* is the row's bar. */ each => each.model === row.model);
  assert.equal(score.value, (row.mean_score / 12.3456) * 100, "the score per $100 divides by the cost the row prints");
});

test("a model group with no cost, or a $0 cost, has no cost bar and no score per $100, and one with no tokens has no tokens bar, as the tile skips a model with no mean", /** Fails if a missing value draws as a zero bar, a $0 cost divides, or a gap hides the group on the other measure. */ async () => {
  const content = analysisContent();
  const parts = listing(/** No cost for the first group, no tokens for the second, $0 for the third. */ index => [{ cost_per_round: null }, { tokens_per_round: null }, { cost_per_round: 0 }][index] ?? {}, content);
  const { root, charts } = await opened(parts);
  const [noCost, noTokens, free] = content.models.map(/** *model*'s name. */ model => model.model);
  /** The models Per round shows bars for. */
  const bars = () => perRound(root, charts).last.series[0].data.map(/** *bar*'s model. */ bar => bar.model);
  assert.ok(!bars().includes(noCost));
  assert.ok(bars().includes(noTokens));
  const scored = scoreBars(root, charts).last.series[0].data.map(/** *bar*'s model. */ bar => bar.model);
  assert.ok(!scored.includes(noCost) && !scored.includes(free), "no cost and a $0 cost both give no score per $100");
  assert.ok(scored.includes(noTokens));
  measure(root, "Total tokens").click();
  assert.ok(!bars().includes(noTokens));
  assert.ok(bars().includes(noCost));
});

test("a live update redraws every chart in place with the new figures, the measures part's as well as the leaderboard's", /** Fails if a live update rebuilds the charts or leaves any one on the old figures. */ async () => {
  const { root, view, charts } = await opened();
  const made = charts.made.length;
  /** A measures row whose wall-time median is 60 seconds times *index* + 1. */
  const wall = index => ({ measures: fixture("public-measures-row.json").measures.map(/** *each*, the wall time replaced. */ each => (each.key === "wall_seconds" ? { ...each, median: 60 * (index + 1) } : each)) });
  view.setParts(listing(/** Costs from 100 up. */ index => ({ cost_per_round: 100 + index }), analysisContent(), wall), true);
  await settle();
  assert.equal(charts.made.length, made, "no chart is rebuilt");
  assert.deepEqual(values(perRound(root, charts).last.series[0].data).slice(0, 3), [100, 101, 102]);
  assert.ok(scoreBars(root, charts).last.series[0].data.some(/** Whether *bar* divides by the new top cost. */ bar => bar.value === (0.5 + 9 / 40) / 109 * 100));
  assert.deepEqual(values(barsOf(root, charts, "Wall time per trial").last.series[0].data).slice(0, 2), [60, 120]);
});

test("screen readers get each chart's figures as a hidden table", /** Fails if either table shows on screen, loses a row or renames its columns. */ async () => {
  const { root } = await opened();
  const words = ["Cost per round", "Input tokens per trial", "Wall time per trial", "Score per $100"];
  TITLES.forEach(/** Tile *title*'s table, named by its first measure's *words*. */ (title, index) => {
    const table = tile(root, title).querySelector(`table[aria-label='${words[index]} by model']`);
    assert.ok(table.closest(".srOnly"), title);
    assert.equal(table.querySelectorAll("tbody tr").length, 10, title);
    assert.deepEqual([...table.querySelectorAll("thead th")].map(/** *cell*'s text. */ cell => cell.textContent), ["Model", words[index]], title);
  });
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

test("charts with nothing to draw are neither resized nor drawn while hidden, and draw once their tile shows again", /** Fails if a leaderboard update resizes or redraws a chart whose box is hidden. */ async () => {
  /** Rows with no mean score and no cost, the total tokens set to *tokens*. */
  const empty = tokens => listing(/** No score or cost, *tokens* tokens. */ () => ({ mean_score: null, cost_per_round: null, tokens_per_round: tokens }));
  const { root, view, charts } = await opened(empty(500));
  view.setParts(empty(600), true);
  await settle();
  const both = () => [perRound(root, charts), scoreBars(root, charts)];
  assert.deepEqual(both().map(/** *chart*'s resizes. */ chart => chart.hiddenAtResize), [[], []], "no resize while hidden");
  assert.deepEqual(both().map(/** *chart*'s draws. */ chart => chart.options.length), [0, 0], "no draw while hidden");
  view.setParts(listing(), true);
  await settle();
  assert.deepEqual(both().map(/** *chart*'s resizes. */ chart => chart.hiddenAtResize), [[false], [false]], "each is sized once it shows");
  assert.deepEqual(both().map(/** *chart*'s points. */ chart => chart.last.series[0].data.length), [10, 10]);
});

test("two groups sharing model, harness and reasoning take the tile colour in leaderboard order, until the API publishes a group key", /** Fails if today's identity match changes without the group key that replaces it. */ async () => {
  const parts = listing();
  const board = parts.find(/** Whether *part* is the leaderboard. */ part => part.part === "leaderboard").content;
  const original = board.rows.find(/** Whether *row* is gemini-4-hydrogen's. */ row => row.model === "gemini-4-hydrogen");
  board.rows.push({ ...original, cost_per_round: 999 });
  const { root, charts } = await opened(parts);
  const tileColour = tileBars(root, charts).last.series[0].data.find(/** Whether *bar* is gemini-4-hydrogen's. */ bar => bar.model === "gemini-4-hydrogen").itemStyle.color;
  const twins = perRound(root, charts).last.series[0].data.filter(/** Whether *bar* is a gemini-4-hydrogen group. */ bar => bar.model === "gemini-4-hydrogen");
  assert.equal(twins.find(/** The first row's bar. */ bar => bar.value === original.cost_per_round).itemStyle.color, tileColour);
  assert.notEqual(twins.find(/** The copy's bar. */ bar => bar.value === 999).itemStyle.color, tileColour);
});

test("groups the tile lacks never share a colour with a group on the chart while the palette has one free", /** Fails if a board-only group wraps onto a shown tile group's colour with fewer than 17 groups drawn. */ async () => {
  const content = analysisContent();
  const extra = ["model-x0", "model-x1"].map(/** A twelfth-group copy named *model*. */ model => ({ ...content.models[0], model }));
  content.models.push(...extra);
  for (const sector of [...content.domains, ...content.capabilities]) sector.means.push(...extra.map(/** A mean for the added group. */ () => ({ mean: 0.3, scored: sector.tasks })));
  const parts = listing(undefined, content);
  const board = parts.find(/** Whether *part* is the leaderboard. */ part => part.part === "leaderboard").content;
  const kept = content.models.slice(0, 6).map(/** *group*'s model. */ group => group.model);
  board.rows = board.rows.filter(/** Keep the first six groups. */ row => kept.includes(row.model));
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
  for (const sector of [...content.domains, ...content.capabilities]) sector.means.push(...extra.map(/** A mean for the added group. */ () => ({ mean: 0.3, scored: sector.tasks })));
  const parts = listing(undefined, content);
  const board = parts.find(/** Whether *part* is the leaderboard. */ part => part.part === "leaderboard").content;
  board.rows.push({ ...board.rows[0], model: "zz-new", cost_per_round: 500 });
  const { root, charts } = await opened(parts);
  /** The colour of *model*'s bar. */
  const colour = model => perRound(root, charts).last.series[0].data.find(/** Whether *bar* is *model*'s. */ bar => bar.model === model).itemStyle.color;
  assert.equal(new Set(content.models.map(/** *group*'s colour. */ group => colour(group.model))).size, 16, "sixteen tile groups, sixteen colours");
  // Slot 0, the first fill, is the group whose model sorts first.
  const first = content.models.map(/** *group*'s model. */ group => group.model).sort()[0];
  assert.equal(colour("zz-new"), colour(first), "the seventeenth group takes the first fill");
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

/** Ranked's buttons in the app card's order, each with the measures part's key it reads. */
const RANKED_KEYS = [
  ["Input tokens", "input_tokens"], ["Output tokens", "output_tokens"], ["Cached tokens", "cached_tokens"], ["Reasoning tokens", "reasoning_tokens"],
  ["Cache write tokens", "cache_write_tokens"], ["Uncached input tokens", "uncached_input_tokens"], ["Thinking share", "thinking_share"],
  ["Cache hit rate", "cache_hit_rate"], ["Cost", "cost_usd"],
];
/** The stored measures row's median of *key*. */
const storedMedian = key => fixture("public-measures-row.json").measures.find(/** Whether *each* is *key*. */ each => each.key === key).median;

test("Ranked's nine buttons each draw the measures part's stored median per trial, fewest first, its exact figure in the hover card and table", /** Fails if a button reads another key, the median is recomputed, or the order or exact text drifts. */ async () => {
  const { root, charts } = await opened();
  const chart = barsOf(root, charts, "Ranked");
  for (const [name, key] of RANKED_KEYS) {
    measure(root, name, "Ranked").click();
    const data = chart.last.series[0].data;
    assert.deepEqual(values(data), Array.from({ length: 10 }, /** Group *index*'s scaled median. */ (_, index) => storedMedian(key) * (index + 1)), name);
    const words = ["thinking_share", "cache_hit_rate"].includes(key) ? name : `${name} per trial`;
    assert.ok(tile(root, "Ranked").querySelector(`table[aria-label='${words} by model']`), name);
  }
  measure(root, "Input tokens", "Ranked").click();
  assert.equal(chart.last.series[0].data[0].figures, `${wholeTokens(storedMedian("input_tokens"))} tokens per trial`);
  measure(root, "Thinking share", "Ranked").click();
  assert.equal(chart.last.series[0].data[0].figures, `${(storedMedian("thinking_share") * 100).toFixed(1)}%`, "a share prints as a percentage, with no per");
  measure(root, "Cost", "Ranked").click();
  assert.equal(chart.last.series[0].data[0].figures, `${costText(storedMedian("cost_usd"))} per trial`);
});

test("Ranked matches the measures rows to the tile's groups by model group, not by their position", /** Fails if a measures row is joined to a group by its index, so a reordered part paints one group's figure in another's colour. */ async () => {
  const parts = listing();
  parts.find(/** Whether *part* is the measures part. */ part => part.part === "measures").content.rows.reverse();
  const { root, charts } = await opened(parts);
  const own = new Map(tileBars(root, charts).last.series[0].data.map(/** *bar*'s model and colour. */ bar => [bar.model, bar.itemStyle.color]));
  const first = analysisContent().models[0].model;
  const bar = barsOf(root, charts, "Ranked").last.series[0].data.find(/** Whether *each* is the first group's. */ each => each.model === first);
  assert.equal(bar.value, storedMedian("input_tokens"), "the first group keeps its own median");
  assert.equal(bar.itemStyle.color, own.get(first), "and its tile colour");
});

test("Reasoning tokens per round reads the measures part's round total, and a group that recorded none has no bar there or in Ranked", /** Fails if a group with no reasoning round draws a zero bar, or Per round reads a median instead of the round total. */ async () => {
  const kept = fixture("public-measures-row.json");
  /** The first group as a model with no reasoning: no reasoning round, no reasoning or thinking-share median. */
  const none = index => (index === 0 ? {
    rounds: kept.rounds.filter(/** Whether *each* is not the reasoning round. */ each => each.key !== "reasoning_tokens"),
    measures: kept.measures.map(/** *each*, emptied for reasoning. */ each => (["reasoning_tokens", "thinking_share"].includes(each.key) ? { ...each, value: null, tasks: 0, median: null } : each)),
  } : {});
  const { root, charts } = await opened(listing(undefined, analysisContent(), none));
  const first = analysisContent().models[0].model;
  measure(root, "Reasoning tokens").click();
  const data = perRound(root, charts).last.series[0].data;
  const total = kept.rounds.find(/** Whether *each* is the reasoning round. */ each => each.key === "reasoning_tokens").total;
  assert.ok(!data.some(/** Whether *bar* is the first group's. */ bar => bar.model === first), "no bar for a group with no reasoning round");
  assert.equal(data[0].value, total * 2, "the next group's bar is its round total");
  assert.equal(data[0].figures, `${wholeTokens(total * 2)} tokens per round`);
  measure(root, "Reasoning tokens", "Ranked").click();
  assert.ok(!barsOf(root, charts, "Ranked").last.series[0].data.some(/** Whether *bar* is the first group's. */ bar => bar.model === first), "nor in Ranked");
});

test("Wall time per trial draws each group's stored median as the app prints a duration, on a tile with no switch", /** Fails if wall time prints as a bare number, is read from another key, or the tile grows a one-button switch. */ async () => {
  const { root, charts } = await opened();
  const wallTile = tile(root, "Wall time per trial");
  assert.equal(wallTile.querySelector(".pairChips"), null, "one measure, no switch");
  const series = barsOf(root, charts, "Wall time per trial").last.series[0];
  const seconds = storedMedian("wall_seconds");
  assert.deepEqual(values(series.data).slice(0, 2), [seconds, seconds * 2]);
  assert.equal(series.data[0].figures, `${formatDuration(seconds * 1000)} per trial`);
  assert.equal(series.label.formatter({ value: seconds }), formatDuration(seconds * 1000), "the bar prints the duration");
});

test("Score per $100 draws each group's mean score over its cost per round, best first, in three figures", /** Fails if the ratio, its unit, or the best-first order changes. */ async () => {
  const { root, charts } = await opened();
  const series = scoreBars(root, charts).last.series[0];
  /** Group *index*'s mean score per $100, from `listing`'s scores and costs. */
  const ratio = index => ((0.5 + index / 40) / (10 + 7 * index)) * 100;
  assert.deepEqual(values(series.data), Array.from({ length: 10 }, /** Group *index*'s ratio. */ (_, index) => ratio(index)), "the cheapest group scores most per $100 here");
  assert.equal(series.data[0].figures, "5 per $100");
  const cells = [...tile(root, "Score per $100").querySelectorAll("tbody td")].map(/** *cell*'s text. */ cell => cell.textContent);
  assert.ok(cells.includes("5") && cells.includes("0.993"), "the table gives three figures");
});

test("a listing with no measures part yet hides Ranked and Wall time, and Per round's Reasoning tokens says so in one line", /** Fails if a listing stored before the measures part draws empty tiles or breaks Per round. */ async () => {
  const { root, charts } = await opened(listing().filter(/** Whether *part* is not the measures part. */ part => part.part !== "measures"));
  assert.deepEqual(TITLES.map(/** Whether *title*'s tile shows. */ title => !tile(root, title).hidden), [true, false, false, true]);
  assert.equal(perRound(root, charts).last.series[0].data.length, 10, "Per round still draws the leaderboard's cost");
  measure(root, "Reasoning tokens").click();
  assert.equal(tile(root, "Per round").querySelector(".noPairs").textContent, "No model has a reasoning tokens per round yet.");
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

test("See more that cannot draw shows every tile's table in place of its chart, the switch and a resize included", /** Fails if a draw error escapes a click or leaves sighted visitors blank charts and hidden figures. */ async () => {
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
    for (const title of TITLES.slice(1)) {
      assert.equal(tile(drawn.root, title).querySelector("table").closest(".srOnly"), null, title);
      assert.equal(tile(drawn.root, title).querySelector(".barFrame").hidden, true, title);
    }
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

/** The measures rows' group keys, last row first, as a `bytask` part may order them. */
const GROUPS = Array.from({ length: 10 }, /** The key of row 9 - *index*. */ (_, index) => `g${9 - index}`);
/** A `bytask` part as the build writes it, tasks in org-then-name order; each task's *mean*(row) and *n*(row) give the
 *  measures row's figures, laid out in the part's own group order. */
function byTaskPart(tasks) {
  const row = /** The measures row *key* names. */ key => Number(key.slice(1));
  return {
    groups: GROUPS,
    tasks: tasks.map(/** *task* in the part's shape. */ ({ org, name, mean, n = () => 3 }) => ({
      org, name, means: GROUPS.map(/** Row *key*'s mean. */ key => mean(row(key))), n: GROUPS.map(/** Row *key*'s count. */ key => n(row(key))),
    })),
  };
}
/** Three tasks: acme/wide spreads its groups 900 apart and leaves row 3 untried, acme/narrow 9 apart, zeta/narrow not at all. */
const TASKS = [
  { org: "acme", name: "narrow", mean: /** 100 up by one. */ index => 100 + index },
  { org: "acme", name: "wide", mean: /** 100 per row, none for row 3. */ index => (index === 3 ? null : 100 * (index + 1)), n: /** No trial for row 3. */ index => (index === 3 ? 0 : 3) },
  { org: "zeta", name: "narrow", mean: /** The same for every row. */ () => 50 },
];
/** The By task picker's search box and select. */
const picker = root => ({ search: tile(root, BY_TASK).querySelector(".taskSearch"), select: tile(root, BY_TASK).querySelector(".taskSelect") });
/** The picked option's key in *select*. */
const pickedTask = select => select.querySelector("option[selected]")?.value;
/** Each option's label in *select*. */
const optionLabels = select => [...select.querySelectorAll("option")].map(/** *option*'s label. */ option => option.textContent);
/** Pick task *key* in *select* as a visitor does; linkedom's select has no `value`, so it becomes a plain property here. */
function pickTask(window, select, key) {
  Object.defineProperty(select, "value", { value: key, writable: true, configurable: true });
  select.dispatchEvent(new window.Event("change"));
}

test("By task asks for nothing until See more opens, then for Input tokens' part, and stays hidden until it arrives", /** Fails if the part is asked for with the page, for another measure, or the tile shows before it arrives. */ async () => {
  const { root, view, more } = page();
  view.setParts(listing(), true);
  await settle();
  assert.deepEqual(more.asks, []);
  moreButton(root).click();
  await settle();
  await settle();
  assert.ok(more.asks.length > 0, "opening asks");
  assert.deepEqual(new Set(more.asks), new Set(["input_tokens"]));
  assert.equal(tile(root, BY_TASK).hidden, true);
  view.setByTask("input_tokens", byTaskPart(TASKS));
  assert.equal(tile(root, BY_TASK).hidden, false);
});

test("By task opens on the widest spread and draws each group's mean there, joined by group key, with no bar for a group with no trial", /** Fails if the opening task, the key join, or the n 0 gap changes. */ async () => {
  const { root, view, charts } = await opened();
  view.setByTask("input_tokens", byTaskPart(TASKS));
  assert.deepEqual(optionLabels(picker(root).select), ["wide", "acme/narrow", "zeta/narrow"], "widest spread first; a name two orgs share shows its org");
  assert.equal(pickedTask(picker(root).select), "acme/wide");
  const data = barsOf(root, charts, BY_TASK).last.series[0].data;
  assert.deepEqual(values(data), [100, 200, 300, 500, 600, 700, 800, 900, 1000], "row 3 had no trial, so it has no bar");
  const models = analysisContent().models;
  assert.equal(data[0].model, models[0].model, "the first row keeps its own mean though the part lists it last");
  const own = new Map(tileBars(root, charts).last.series[0].data.map(/** *bar*'s model and colour. */ bar => [bar.model, bar.itemStyle.color]));
  assert.equal(data[0].itemStyle.color, own.get(models[0].model), "and its tile colour");
  assert.ok(tile(root, BY_TASK).querySelector("table[aria-label='Input tokens per trial by model']"));
});

test("By task's switch asks for the next measure's part, shows no empty notice before it arrives, and keeps the picked task", /** Fails if a switch reads the last measure's part, says no model has the figure while it loads, or drops the pick. */ async () => {
  const { root, view, charts, more, window } = await opened();
  view.setByTask("input_tokens", byTaskPart(TASKS));
  pickTask(window, picker(root).select, "acme/narrow");
  const chart = barsOf(root, charts, BY_TASK);
  assert.deepEqual(values(chart.last.series[0].data), Array.from({ length: 10 }, /** 100 up by one. */ (_, index) => 100 + index));
  measure(root, "Output tokens", BY_TASK).click();
  assert.equal(more.asks.at(-1), "output_tokens");
  assert.equal(tile(root, BY_TASK).querySelector(".noPairs"), null, "no notice while the part loads");
  assert.equal(tile(root, BY_TASK).querySelector(".barFrame").hidden, true);
  view.setByTask("output_tokens", byTaskPart(TASKS.map(/** *task* with ten times its means. */ task => ({ ...task, mean: /** Ten times the first part's mean. */ index => (task.mean(index) === null ? null : task.mean(index) * 10) }))));
  assert.equal(pickedTask(picker(root).select), "acme/narrow");
  assert.deepEqual(values(chart.last.series[0].data), Array.from({ length: 10 }, /** 1000 up by ten. */ (_, index) => 1000 + 10 * index));
});

test("By task's search narrows the tasks listed, and the bars follow its first match", /** Fails if the search stops filtering by label or keeps a pick it hides. */ async () => {
  const { root, view, charts, window } = await opened();
  view.setByTask("input_tokens", byTaskPart(TASKS));
  const { search, select } = picker(root);
  search.value = "NARROW";
  search.dispatchEvent(new window.Event("input"));
  assert.deepEqual(optionLabels(select), ["acme/narrow", "zeta/narrow"]);
  assert.equal(pickedTask(select), "acme/narrow");
  assert.deepEqual(values(barsOf(root, charts, BY_TASK).last.series[0].data), Array.from({ length: 10 }, /** 100 up by one. */ (_, index) => 100 + index));
});

test("By task switched to a measure no group has keeps its buttons and says so, so the visitor can switch back", /** Fails if an empty measure hides the tile with its switch. */ async () => {
  const { root, view } = await opened();
  view.setByTask("input_tokens", byTaskPart(TASKS));
  measure(root, "Reasoning tokens", BY_TASK).click();
  view.setByTask("reasoning_tokens", byTaskPart(TASKS.map(/** *task* with no trial on any group. */ task => ({ ...task, mean: () => null, n: () => 0 }))));
  assert.equal(tile(root, BY_TASK).hidden, false);
  assert.equal(tile(root, BY_TASK).querySelector(".noPairs").textContent, "No model has a reasoning tokens per trial yet.");
  measure(root, "Input tokens", BY_TASK).click();
  view.setByTask("input_tokens", byTaskPart(TASKS));
  assert.equal(tile(root, BY_TASK).querySelector(".barFrame").hidden, false, "switching back draws its bars");
});

test("By task's search with no match picks no task and draws no bars", /** Fails if a search that lists nothing keeps the last task's bars. */ async () => {
  const { root, view, window } = await opened();
  view.setByTask("input_tokens", byTaskPart(TASKS));
  const { search, select } = picker(root);
  search.value = "nothing like it";
  search.dispatchEvent(new window.Event("input"));
  assert.deepEqual(optionLabels(select), []);
  assert.equal(tile(root, BY_TASK).querySelector(".barFrame").hidden, true);
});

test("Score per $100 draws a group with a negative mean score below the line, as the tile draws a negative mean", /** Fails if the axis is held at 0 and a negative ratio falls off the plot. */ async () => {
  const { root, charts } = await opened(listing(/** Group 0 scores below zero. */ index => (index === 0 ? { mean_score: -0.5 } : {})));
  const option = scoreBars(root, charts).last;
  assert.ok(option.series[0].data.some(/** Whether *bar* is negative. */ bar => bar.value < 0));
  assert.notEqual(option.yAxis.min, 0, "the axis leaves its low end to the chart, which holds the negative bar");
});

test("By task stays hidden for a listing with no bytask part for the measure", /** Fails if an absent part draws an empty tile. */ async () => {
  const { root, view } = await opened();
  view.setByTask("input_tokens", null);
  assert.equal(tile(root, BY_TASK).hidden, true);
});

test("a measures change redraws See more in place and leaves the tile's chart alone", /** Fails if the measures part redraws the tile or never reaches See more. */ async () => {
  const { root, view, charts } = await opened();
  const tileChart = tileBars(root, charts);
  const drawn = tileChart.options.length;
  const doubled = () => ({ measures: fixture("public-measures-row.json").measures.map(/** *each* doubled. */ each => ({ ...each, median: each.median === null ? null : each.median * 2 })) });
  view.setParts(listing(undefined, analysisContent(), doubled), true);
  assert.equal(tileChart.options.length, drawn, "the tile is not redrawn");
  assert.deepEqual(values(barsOf(root, charts, "Ranked").last.series[0].data), Array(10).fill(storedMedian("input_tokens") * 2));
});

test("closing See more from the bottom scrolls the page with the control, so it stays where the visitor was", /** Fails if closing leaves the control scrolled out of view above the visitor, or opening scrolls. */ async () => {
  const { root, more } = await opened();
  const button = moreButton(root);
  const host = section(root).querySelector(".analysisMore");
  assert.deepEqual(more.scrolls, [], "opening keeps the page still");
  button.getBoundingClientRect = /** The control 900px down with the charts open, 200px once they close. */ () => ({ top: host.hidden ? 200 : 900 });
  button.click();
  assert.deepEqual(more.scrolls, [{ top: -700, behavior: "instant" }]);
});

test("at two to a row every tile takes half a row, By task too, so it sits in the left half of the third row", /** Fails if a tile spans the row. */ () => {
  const css = readFileSync(new URL("../src/styles/benchmarks.css", import.meta.url), "utf8");
  const wide = css.slice(css.indexOf("@container analysis (min-width: 960px)"));
  assert.match(wide, /\.analysisMore \{ grid-template-columns: repeat\(2, minmax\(0, 1fr\)\); \}/);
  assert.doesNotMatch(css, /moreTile[^{]*\{[^}]*grid-column/);
});

/** The app's files the (i) text comes from: the metric registry's methods and the board's INFO rows. */
const appSource = path => readFileSync(new URL(`../../${path}`, import.meta.url), "utf8");
/** The app's (i) text for *key* on a model board: the registry's method, else INFO's what, then INFO's why, each worded by `say`. */
function appAbout(key) {
  const py = appSource("services/api/src/ge_api/services/metric_registry.py");
  const row = py.match(new RegExp(`_row\\(\\s*"${key}",\\s*"[^"]*",\\s*"[^"]*",\\s*"[^"]*",\\s*\\w+,\\s*((?:"(?:[^"\\\\]|\\\\.)*"\\s*)+)`));
  const method = row ? [...row[1].matchAll(/"((?:[^"\\]|\\.)*)"/g)].map(part => part[1]).join("") : null;
  const info = JSON.parse(appSource("web/src/components/analyze-board/board-model.ts").match(new RegExp(`^  ${key}: (\\[.*\\]),$`, "m"))?.[1] ?? "[null, null, null]");
  /** *text* as the app's `say` words it on a model board. */
  const say = text => text?.replace(/\b([Rr])un group/g, (_, r) => `${r === "R" ? "M" : "m"}odel group`) || undefined;
  return { what: say(method || info[1]), why: say(info[2]) };
}

test("each (i)'s text is the app card's for its key, word for word as a model board words it", async () => {
  const { ABOUT } = await import("../src/lib/public-benchmark/about.ts");
  const keys = ["reward", "round_total", "wall_seconds", "input_tokens", "output_tokens", "cached_tokens", "reasoning_tokens",
    "cache_write_tokens", "uncached_input_tokens", "thinking_share", "cache_hit_rate", "cost_usd"];
  assert.deepEqual(Object.keys(ABOUT).sort(), [...keys, "score_per_100"].sort());
  for (const key of keys) assert.deepEqual(ABOUT[key], appAbout(key), key);
  assert.match(ABOUT.round_total.what, /summed over the tasks a model group covered/);
});

/** The text of the (i) card after *heading*: each bold heading and its text, in order. */
const aboutText = heading => [...heading.querySelectorAll(".aboutCard > *")].map(node => node.textContent);

test("each tile's title carries an (i) that opens on focus or hover and closes on Escape or blur, for the key the app's card uses", async () => {
  const { ABOUT } = await import("../src/lib/public-benchmark/about.ts");
  const { root } = await opened();
  /** The (i) text of the tile titled *title*. */
  const of = title => aboutText(tile(root, title).querySelector("h3"));
  assert.deepEqual(aboutText(section(root).querySelector("h2")), ["What it is", ABOUT.reward.what, "Why it matters", ABOUT.reward.why]);
  assert.deepEqual(of("Per round"), ["What it is", ABOUT.round_total.what, "Why it matters", ABOUT.round_total.why]);
  assert.deepEqual(of("Ranked"), ["What it is", ABOUT.input_tokens.what, "Why it matters", ABOUT.input_tokens.why]);
  measure(root, "Cache hit rate", "Ranked").click();
  assert.deepEqual(of("Ranked"), ["What it is", ABOUT.cache_hit_rate.what, "Why it matters", ABOUT.cache_hit_rate.why]);
  assert.deepEqual(of("Wall time per trial")[1], ABOUT.wall_seconds.what);
  assert.deepEqual(of("Score per $100"), ["What it is", ABOUT.score_per_100.what]);
  const info = tile(root, "Per round").querySelector(".aboutButton");
  const card = tile(root, "Per round").querySelector(".aboutCard");
  assert.equal([info.tagName, info.type, info.textContent, info.getAttribute("aria-label")].join("|"), "BUTTON|button|i|About Per round");
  assert.equal(info.getAttribute("aria-describedby"), card.id);
  assert.equal(card.getAttribute("role"), "tooltip");
  assert.equal(card.hidden, true);
  info.dispatchEvent(new root.ownerDocument.defaultView.Event("focus"));
  assert.equal(card.hidden, false);
  info.dispatchEvent(Object.assign(new root.ownerDocument.defaultView.Event("keydown"), { key: "Escape" }));
  assert.equal(card.hidden, true);
  info.parentElement.dispatchEvent(new root.ownerDocument.defaultView.Event("pointerenter"));
  assert.equal(card.hidden, false);
  info.dispatchEvent(new root.ownerDocument.defaultView.Event("blur"));
  assert.equal(card.hidden, true);
  info.click();
  assert.equal(card.hidden, false, "a tap opens it");
});

test("an (i) opened by hover closes when the pointer leaves, and one whose button holds focus stays open", /** Fails if leaving keeps a hover card open or closes a focused one. */ async () => {
  const { root } = await opened();
  const window = root.ownerDocument.defaultView;
  const info = tile(root, "Per round").querySelector(".aboutButton");
  const card = tile(root, "Per round").querySelector(".aboutCard");
  info.parentElement.dispatchEvent(new window.Event("pointerenter"));
  info.parentElement.dispatchEvent(new window.Event("pointerleave"));
  assert.equal(card.hidden, true, "leaving closes a hover card");
  // linkedom moves no focus, so the button is made the document's active element as a browser's focus would.
  Object.defineProperty(root.ownerDocument, "activeElement", { get: () => info, configurable: true });
  info.dispatchEvent(new window.Event("focus"));
  info.parentElement.dispatchEvent(new window.Event("pointerenter"));
  info.parentElement.dispatchEvent(new window.Event("pointerleave"));
  assert.equal(card.hidden, false, "a focused button keeps its card");
});
