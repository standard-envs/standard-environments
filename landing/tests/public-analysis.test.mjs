// The public Benchmarks page's Analysis tile: the Domain / Capability switch, its chips and ring, and the picked term's scores, from the `analysis` part.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { parseHTML } from "linkedom";
import { analysisLayout } from "../src/lib/public-benchmark/analysis.ts";
import { mountPage } from "../src/lib/public-benchmark/render.ts";
import { ROW, addMeans, analysisPart, axisButton, biggest, chartOf, chip, chips, contrast, fakeCharts, fixture, outlinedSlices, page, parts, pressedChip, rows, section, sectorAt, sectorsIn, settle, termChips } from "./analysis-page.mjs";

test("with no analysis part the section is not on the page", async () => {
  const { root, view, charts } = page();
  view.setParts(parts(), true);
  await settle();
  assert.equal(section(root).hidden, true);
  assert.equal(charts.loads, 0);
  assert.ok(root.querySelector("table[aria-label='Leaderboard']"));
});

test("the section sits between the leaderboard and the tasks as one tile, the axis switch and chips above a row of the ring then the bars, with no caption or note", async () => {
  const { root, view } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  const headings = [...root.querySelectorAll(".benchmarkResults h2")].map(node => node.firstChild.textContent);
  assert.deepEqual(headings, ["Leaderboard", "Analysis", "Tasks"]);
  assert.equal(section(root).hidden, false);
  assert.equal(section(root).querySelector(".analysisCaption, .tileNote"), null);
  assert.doesNotMatch(section(root).textContent, /Charts update|Each task counts once|Each model's mean score/);
  assert.equal(section(root).querySelector("h2").nextElementSibling.className, "analysisTile");
  assert.equal(section(root).querySelectorAll(".analysisTile").length, 1);
  assert.equal(section(root).querySelectorAll("h3").length, 0);
  const tile = section(root).querySelector(".analysisTile");
  assert.deepEqual([...tile.children].slice(0, 2).map(node => node.className), ["pairChips axisSwitch", "pairChips"]);
  const row = tile.querySelector(".analysisRow");
  assert.deepEqual([...row.children].map(node => node.className), ["pieFrame", "barColumn"]);
  assert.equal(section(root).querySelector(".domainCard, .domainButton, .swatch"), null);
});

test("a screen-reader table lists each domain's tasks and share with its definition, in a hidden block and with no control in it", async () => {
  const { root, view } = page();
  view.setParts([...parts(), analysisPart()], true);
  const domains = rows(root, "Tasks by domain");
  assert.equal(domains.length, 12);
  assert.deepEqual(domains[0], ["Software & ComputingComputer science, programming, software systems, and information technology.", "57", "17%"]);
  assert.equal(domainTable(root).parentElement.classList.contains("srOnly"), true);
  assert.equal(domainTable(root).querySelectorAll("button").length, 0);
  assert.equal(section(root).querySelector(".unlabelledNote"), null);
});

test("the pie's centre counts the labelled tasks it draws, with no note about the unlabelled ones", /** Unlabelled tasks leave the pie with nothing printed about them. */ async () => {
  const content = fixture("public-analysis-part.json");
  content.unlabelled = 4;
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  assert.equal(section(root).querySelector(".pieTotal").textContent, "330labelled tasks");
  assert.equal(section(root).querySelector(".unlabelledNote"), null);
  assert.doesNotMatch(section(root).textContent, /no domain label|leaves (it|them) out/);
  assert.equal(chartOf(charts, "pie").last.series[0].data.length, 12);
});

test("picking the biggest domain draws its chip pressed, its slice outlined and its best mean first", async () => {
  const content = fixture("public-analysis-part.json");
  sectorAt(content, "domains", "mathematics").tasks = 60;
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  biggest(root);
  assert.equal(pressedChip(root), "Mathematics 60");
  assert.equal(termChips(root).filter(node => node.getAttribute("aria-pressed") === "false").length, content.domains.length);
  assert.deepEqual(outlinedSlices(charts), ["mathematics"]);
  assert.equal(chartOf(charts, "bar").last.series[0].data[0].value, 0.8719);
});

test("hovering or tapping a slice shows its domain's name, definition, tasks and share; each slice with room prints its share", async () => {
  const { view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  const pie = chartOf(charts, "pie").last;
  assert.equal(pie.tooltip.show, true);
  assert.equal(pie.tooltip.triggerOn, "mousemove|click");
  const slice = pie.series[0].data[1];
  assert.equal(pie.tooltip.formatter({ data: slice }),
    '<strong class="tipTitle">Mathematics</strong><span class="tipText">Pure and applied mathematics, statistics, logic, and quantitative methods.</span><span class="tipFigures">26 tasks · 7.9%</span>');
  const label = pie.series[0].label;
  assert.deepEqual([label.show, label.position], [true, "inside"]);
  assert.equal(label.formatter({ data: slice }), "7.9%");
  assert.equal(pie.series[0].labelLayout.hideOverlap, true);
  assert.ok(pie.series[0].minShowLabelAngle > 0, "a slice too narrow for its share prints none");
});

test("after All, every domain is a chip, biggest first, naming it and its tasks, none picked, one no model has a mean on too", async () => {
  const content = fixture("public-analysis-part.json");
  sectorAt(content, "domains", "social_sciences").tasks = 60;
  const unscored = sectorAt(content, "domains", "humanities_creative_arts");
  unscored.means = unscored.means.map(() => null);
  const { root, view } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  const names = chips(root).slice(1);
  assert.equal(names.length, content.domains.length);
  assert.deepEqual(names.slice(0, 3), ["Social Sciences 60", "Software & Computing 57", "Mathematics 26"]);
  assert.ok(names.includes("Humanities & Creative Arts 23"), "a domain no model has a mean on keeps its chip");
  const termButtons = termChips(root).slice(1);
  assert.deepEqual(termButtons.slice(0, 2).map(node => node.getAttribute("aria-pressed")), ["false", "false"]);
  assert.ok(termButtons.every(node => node.type === "button"));
  assert.equal(termButtons[0].getAttribute("aria-label"), "Social Sciences, 60 tasks");
  assert.equal(section(root).querySelector(".pairChips:not(.axisSwitch)").getAttribute("aria-label"), "Domain");
});

test("picking a chip of another domain draws its bars and outlines that domain's slice, on the same charts", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  chip(root, "Mathematics").click();
  assert.equal(pressedChip(root), "Mathematics 26");
  assert.equal(chartOf(charts, "bar").last.series[0].data[0].value, 0.8719);
  assert.deepEqual(outlinedSlices(charts), ["mathematics"]);
  assert.equal(charts.made.length, 2);
});

test("the ring is no control: it takes no click, keeps the default cursor, and the chips are the tile's only buttons", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  const pie = chartOf(charts, "pie");
  assert.equal(pie.handlers.click, undefined);
  assert.equal(pie.last.series[0].cursor, "default");
  const buttons = [...section(root).querySelectorAll(".analysisTile button")];
  assert.ok(buttons.length > 0);
  assert.ok(buttons.every(node => node.classList.contains("pairChip")));
});

test("an axis with no term scored keeps every term's chip, and a picked one outlines its slice over the tile's empty state", async () => {
  const content = fixture("public-analysis-part.json");
  for (const sector of content.domains) sector.means = sector.means.map(() => null);
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  assert.equal(chips(root).length, 13);
  chip(root, "Mathematics").click();
  assert.match(section(root).textContent, /No model has a score yet./);
  assert.equal(chartOf(charts, "pie").last.series[0].data.length, 12);
  assert.deepEqual(outlinedSlices(charts), ["mathematics"]);
});

test("bars run best first, one per model with an entry, named by the part's own models", async () => {
  const content = fixture("public-analysis-part.json");
  sectorAt(content, "domains", "mathematics").means[0] = null;
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  chip(root, "Mathematics").click();
  const bar = chartOf(charts, "bar").last;
  const means = bar.series[0].data.map(point => point.value);
  assert.deepEqual(means, [0.8719, 0.8298, 0.8274, 0.78, 0.7739, 0.7578, 0.7542, 0.7456, 0.7229]);
  assert.equal(bar.series[0].data[0].model, "claude-opus-5-5");
  assert.equal(bar.series[0].data.some(point => point.model === "gemini-4-argon"), false);
  assert.deepEqual([bar.xAxis.type, bar.yAxis.type], ["category", "value"]);
  assert.equal(bar.xAxis.data.length, 9);
  assert.deepEqual(rows(root, "Mean score by model on Mathematics")[0], ["claude-opus-5-5claude-code / 2.1.323 · high", "0.87", "26 of 26"]);
});

test("a model scored on fewer tasks than the term holds gets no caveat on its bar, only its count on hover", /** Its label is the model and harness lines alone. */ async () => {
  const content = fixture("public-analysis-part.json");
  sectorAt(content, "domains", "mathematics").means[2] = { mean: 0.9, scored: 3 };
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  chip(root, "Mathematics").click();
  const bar = chartOf(charts, "bar").last;
  const label = bar.xAxis.axisLabel.formatter(bar.xAxis.data[0], 0);
  assert.equal(label, "{name|gemini-4-carbon}\n{meta|antigravity-cli / 1.5.5 · high}", "a model line and its harness line, nothing more");
  assert.match(bar.tooltip.formatter({ data: bar.series[0].data[0] }), /3 of 26 tasks scored/);
  assert.doesNotMatch(JSON.stringify(bar), /\bran\b/);
});

test("picking a chip redraws the bars for that term on the same chart", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  chip(root, "Mathematics").click();
  assert.equal(chip(root, "Mathematics").getAttribute("aria-pressed"), "true");
  assert.equal(chartOf(charts, "bar").last.series[0].data[0].value, 0.8719);
  assert.equal(charts.made.length, 2);
});

test("a second update moves the live charts through setOption, never a new chart, and keeps the picked term", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  chip(root, "Mathematics").click();
  const content = fixture("public-analysis-part.json");
  content.domains[0].tasks = 40;
  sectorAt(content, "domains", "mathematics").means[4] = { mean: 0.9, scored: 9 };
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  assert.equal(charts.made.length, 2);
  assert.equal(charts.loads, 1);
  assert.equal(chartOf(charts, "pie").last.series[0].data[0].value, 40);
  assert.deepEqual(outlinedSlices(charts), ["mathematics"]);
  assert.equal(chip(root, "Mathematics").getAttribute("aria-pressed"), "true");
  assert.equal(chartOf(charts, "bar").last.series[0].data[0].value, 0.9);
});

test("a rebuild that leaves the picked term with no mean keeps the pick, and one that drops the term falls back to All", async () => {
  const { root, view } = page();
  view.setParts([...parts(), analysisPart()], true);
  chip(root, "Mathematics").click();
  const content = fixture("public-analysis-part.json");
  const picked = sectorAt(content, "domains", "mathematics");
  picked.means = picked.means.map(() => null);
  view.setParts([...parts(), analysisPart(content)], true);
  assert.equal(pressedChip(root), "Mathematics 26");
  content.domains = content.domains.filter(sector => sector !== picked);
  view.setParts([...parts(), analysisPart(content)], true);
  assert.equal(pressedChip(root), "All 2");
});

test("the charts load only once the section nears the screen", async () => {
  const watched = [];
  globalThis.IntersectionObserver = class {
    /** Keep the callback the test fires. */
    constructor(callback) { this.callback = callback; }
    /** Record the target. */
    observe(target) { watched.push({ target, fire: this.callback }); }
    /** Stop watching. */
    disconnect() { this.done = true; }
  };
  try {
    const { root, view, charts } = page();
    view.setParts([...parts(), analysisPart()], true);
    await settle();
    assert.equal(charts.loads, 0);
    assert.equal(watched.at(-1).target, section(root));
    watched.at(-1).fire([{ isIntersecting: true }]);
    await settle();
    assert.equal(charts.loads, 1);
    assert.equal(charts.made.length, 2);
  } finally {
    delete globalThis.IntersectionObserver;
  }
});

test("a reader who asks for reduced motion gets charts that do not animate", async () => {
  const { document, window, HTMLElement } = parseHTML("<!doctype html><html><body><main></main></body></html>");
  window.getComputedStyle = () => ({ getPropertyValue: () => "" });
  window.matchMedia = query => ({ matches: query === "(prefers-reduced-motion: reduce)" });
  HTMLElement.prototype.focus = function () {};
  const charts = fakeCharts();
  const view = mountPage(document.querySelector("main"), () => {}, { loadCharts: charts.load });
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  assert.deepEqual(charts.made.map(made => made.last.animation), [false, false]);
});

test("a malformed analysis part hides the section, reports the error, and the leaderboard and tasks still draw", async t => {
  const reported = t.mock.method(console, "error", () => {});
  const { root, view } = page();
  view.setParts([...parts(), analysisPart({ terms: { domain: {}, capability: {} }, domains: [{ key: "x", tasks: 1 }], unlabelled: 0, models: [] })], true);
  await settle();
  assert.equal(section(root).hidden, true);
  assert.equal(reported.mock.callCount(), 1);
  assert.ok(root.querySelector("table[aria-label='Leaderboard'] tbody tr"));
  assert.ok(root.querySelector("table[aria-label='Benchmark tasks'] tbody tr"));
});

test("a domain or model name holding markup stays text", async () => {
  const content = fixture("public-analysis-part.json");
  content.terms.domain[content.domains[0].key].label = "<img src=x onerror=alert(1)>";
  content.models[2].model = "<b>model</b>";
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  assert.equal(section(root).querySelectorAll("img, b").length, 0);
  const pie = chartOf(charts, "pie").last;
  assert.match(pie.tooltip.formatter({ data: pie.series[0].data[0] }), /&lt;img src=x onerror=alert\(1\)&gt;/);
  const bar = chartOf(charts, "bar").last;
  assert.doesNotMatch(bar.tooltip.formatter({ data: bar.series[0].data[0] }), /<b>/);
});

test("the bars' screen-reader table is hidden by a block around it, since a table ignores the 1px clip and would widen a phone's page", async () => {
  const { root, view } = page();
  view.setParts([...parts(), analysisPart()], true);
  const table = section(root).querySelector("table[aria-label^='Mean score by model']");
  assert.equal(table.classList.contains("srOnly"), false);
  assert.equal(table.parentElement.tagName, "DIV");
  assert.equal(table.parentElement.classList.contains("srOnly"), true);
});

test("a chart module that fails to load is reported once, leaves the tables, and is asked for again only when the part changes", async t => {
  const reported = t.mock.method(console, "error", () => {});
  const { root, view, charts } = page(fakeCharts(1));
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  assert.equal(reported.mock.callCount(), 1);
  assert.equal(charts.made.length, 0);
  assert.equal(section(root).hidden, false);
  assert.ok(rows(root, "Tasks by domain").length > 0);
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  assert.equal(charts.loads, 1);
  assert.equal(reported.mock.callCount(), 1);
  const changed = fixture("public-analysis-part.json");
  changed.unlabelled += 1;
  view.setParts([...parts(), analysisPart(changed)], true);
  await settle();
  assert.equal(charts.loads, 2);
  assert.equal(charts.made.length, 2);
});

test("an update that leaves the analysis part as it was redraws nothing", async () => {
  const { view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  const drawn = charts.made.map(made => made.options.length);
  view.setParts([...parts(), analysisPart()], true);
  assert.deepEqual(charts.made.map(made => made.options.length), drawn);
});

test("the bars replace their option whole, so an axis bound set for one term never carries to the next", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  chip(root, "General & Cross-domain").click();
  assert.equal(chartOf(charts, "bar").merges.at(-1), true);
});

test("a closing brace in a model name stays inside its label's rich-text span", async () => {
  const content = fixture("public-analysis-part.json");
  content.models[2].model = "foo}bar";
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  biggest(root);
  const bar = chartOf(charts, "bar").last;
  const at = bar.series[0].data.findIndex(point => point.model === "foo}bar");
  assert.match(bar.xAxis.axisLabel.formatter(String(at), at).split("\n")[0], /^\{name\|[^}]*\}$/);
});

test("no copy restates the writer's five-task threshold", async () => {
  const { root, view } = page();
  view.setParts([...parts(), analysisPart()], true);
  assert.doesNotMatch(section(root).textContent, /five/i);
});

test("every model's name leans 20 degrees off upright under its bar, both lines whole, even for a model scored on fewer tasks", async () => {
  const content = fixture("public-analysis-part.json");
  content.domains[0].means[2] = { mean: 0.64, scored: 3 };
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  biggest(root);
  const label = chartOf(charts, "bar").last.xAxis.axisLabel;
  assert.deepEqual([label.interval, label.rotate, label.lineHeight, label.margin], [0, 70, 13, 10]);
  assert.equal(label.overflow, undefined, "no name is cut");
  assert.equal(label.width, undefined);
});

test("a chart that fails after its module loaded is not built again on a later change", async t => {
  t.mock.method(console, "error", () => {});
  const charts = fakeCharts();
  const init = charts.load;
  let calls = 0;
  charts.load = async () => {
    const module = await init();
    return { init: box => { calls += 1; if (calls === 2) throw new Error("bar failed"); return module.init(box); } };
  };
  const { view } = page(charts);
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  const changed = fixture("public-analysis-part.json");
  changed.unlabelled += 1;
  view.setParts([...parts(), analysisPart(changed)], true);
  await settle();
  assert.equal(calls, 2);
});

test("a line break in a model name stays on the label's first line", async () => {
  const content = fixture("public-analysis-part.json");
  content.models[2].model = "foo\nbar";
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  biggest(root);
  const bar = chartOf(charts, "bar").last;
  const at = bar.series[0].data.findIndex(point => point.model === "foo\nbar");
  assert.equal(bar.xAxis.axisLabel.formatter(String(at), at).split("\n").length, 2);
});

/** The app's sector hues for *mode* in `board-theme.ts`. */
const appHues = mode => readFileSync(new URL("../../web/src/components/analyze-board/board-theme.ts", import.meta.url), "utf8")
  .match(new RegExp(`${mode}: \\[([^\\]]+)\\]`))[1].match(/#[0-9a-f]{6}/gi);
/** The bars' screen-reader table. */
const scoreTable = root => section(root).querySelector("table[aria-label^='Mean score by model']");
/** The domains' screen-reader table. */
const domainTable = root => section(root).querySelector("table[aria-label='Tasks by domain']");

test("the pie's hues are the app's sector hues in web/src/components/analyze-board/board-theme.ts", async () => {
  const { view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  const pie = chartOf(charts, "pie").last.series[0].data.slice(0, 8).map(slice => slice.itemStyle.color);
  assert.equal(pie.length, 8);
  assert.deepEqual(pie, appHues("light"));
});

test("the term on screen stays through an update that makes another term biggest or reorders the terms", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  biggest(root);
  const term = pressedChip(root);
  const content = fixture("public-analysis-part.json");
  sectorAt(content, "domains", "mathematics").tasks = 1000;
  content.domains.reverse();
  view.setParts([...parts(), analysisPart(content)], true);
  assert.equal(pressedChip(root), term);
  assert.deepEqual(outlinedSlices(charts), ["software_computing"]);
});

/** The longest name line among *bars*, as the tile estimates it with no canvas: 7.2px a model character, 6.2 a harness one. */
const longestOf = bars => Math.max(...bars.map(bar => Math.max(bar.model.length * 7.2, `${bar.harness} · ${bar.reasoning}`.length * 6.2)));

// A test's callback has no docstring of its own: the title passed with it says what it checks, as for every test here.
test("the row's sizing: every slot is 40 to 64px, a bar three-quarters of it, and the bars frame fits the row beside the ring", () => {
  for (const [page, width] of Object.entries(ROW)) {
    let last = null;
    for (const rows of [1, 5, 11, 13, 20, 30]) {
      const at = `${page}px, ${rows} rows`;
      const layout = analysisLayout(width, rows);
      assert.ok(layout.slot >= 40 && layout.slot <= 64, `${at}: slot ${layout.slot}`);
      assert.equal(layout.bar, Math.round(layout.slot * 0.75), at);
      assert.equal(layout.barsWidth, rows * layout.slot + 16, at);
      assert.equal(layout.frameWidth, Math.min(layout.barsWidth, layout.stacked ? width : width - 40 - layout.ring), at);
      assert.ok(layout.barsWidth <= layout.frameWidth || layout.slot === 40, `${at}: only bars at the 40px floor scroll`);
      if (layout.stacked) assert.equal(layout.ring, Math.min(width, 460), at);
      else assert.ok(layout.ring >= 300 && layout.ring <= 460, `${at}: ring ${layout.ring}`);
      if (last) {
        assert.ok(layout.slot <= last.slot, `${at}: more rows never widen a slot`);
        assert.equal(layout.ring, last.ring, `${at}: more rows never resize the ring`);
      }
      last = layout;
    }
  }
});

test("the ring beside the bars keeps one size at any number of bars, 28% of the row from 300 to 460px, and the bars thin instead", () => {
  for (const width of [700, 880, 1000, 1254, 1500, 1700, 2000]) {
    const rings = new Set([1, 2, 5, 11, 13, 20, 30, 60].map(/** The ring beside *rows* bars. */ rows => analysisLayout(width, rows).ring));
    assert.deepEqual([...rings], [Math.min(460, Math.max(300, Math.round(width * 0.28)))], `${width}px`);
  }
  // At the 1440px page's row, 13 bars get 64px slots, 20 thin to 42px, and 30 sit at the 40px floor and scroll.
  assert.deepEqual([13, 20, 30].map(/** *rows*' slot and whether they scroll. */ rows => {
    const { slot, scrolls } = analysisLayout(ROW[1440], rows);
    return [slot, scrolls];
  }), [[64, false], [42, false], [40, true]]);
});

test("the row's sizing at the page's widths: 20 rows fit a 1440px page with no scroll, a phone stacks and scrolls 11 rows", () => {
  /** The parts of a layout a reader sees. */
  const seen = (width, rows) => { const { stacked, ring, slot, bar, barsWidth, frameWidth } = analysisLayout(width, rows); return { stacked, ring, slot, bar, barsWidth, frameWidth }; };
  assert.deepEqual(seen(ROW[1440], 20), { stacked: false, ring: 351, slot: 42, bar: 32, barsWidth: 856, frameWidth: 856 });
  assert.deepEqual(seen(ROW[1440], 11), { stacked: false, ring: 351, slot: 64, bar: 48, barsWidth: 720, frameWidth: 720 });
  assert.deepEqual(seen(ROW[1440], 13), { stacked: false, ring: 351, slot: 64, bar: 48, barsWidth: 848, frameWidth: 848 });
  assert.deepEqual(seen(ROW[1440], 30), { stacked: false, ring: 351, slot: 40, bar: 30, barsWidth: 1216, frameWidth: 863 });
  assert.deepEqual(seen(ROW[1440], 1), { stacked: false, ring: 351, slot: 64, bar: 48, barsWidth: 80, frameWidth: 80 });
  assert.deepEqual(seen(ROW[1024], 13), { stacked: false, ring: 300, slot: 40, bar: 30, barsWidth: 536, frameWidth: 536 });
  assert.deepEqual(seen(ROW[1024], 20), { stacked: false, ring: 300, slot: 40, bar: 30, barsWidth: 816, frameWidth: 540 });
  assert.deepEqual(seen(ROW[390], 5), { stacked: true, ring: 316, slot: 60, bar: 45, barsWidth: 316, frameWidth: 316 });
  assert.deepEqual(seen(ROW[390], 11), { stacked: true, ring: 316, slot: 40, bar: 30, barsWidth: 456, frameWidth: 316 });
});

test("the bars take the widest slot whose bars and first name's lean fit their room, so they never stop a slot's worth short", /** Fails if a slot 1px wider would still fit. */ () => {
  let checked = 0;
  for (const width of [ROW[390], 700, 800, ROW[1024], ROW[1440], 1700]) for (const rows of [1, 3, 5, 8, 10, 12, 15, 20, 30]) for (const longest of [0, 150, 300, 450, 600]) for (const alone of [false, true]) {
    const { stacked, ring, slot, barsWidth, scrolls } = analysisLayout(width, rows, { longest, alone });
    if (scrolls || slot === (alone ? 96 : 64)) continue;
    // A slot 1px wider adds 1px per bar and saves at most 1px of lean, so the widest slot that fits leaves under 1px per bar.
    const room = stacked ? width : width - ring - 40;
    assert.ok(room - barsWidth < rows, `${width}px, ${rows} bars, ${longest}px names${alone ? ", alone" : ""}: ${room - barsWidth}px of ${room}px left`);
    checked++;
  }
  assert.ok(checked > 40, `${checked} layouts checked`);
});

test("the row's sizing with no bars: a notice takes the room the bars would have had, and with no notice the ring stands alone", () => {
  /** The parts of a layout the empty states change. */
  const seen = (width, notice) => { const { stacked, ring, frameWidth } = analysisLayout(width, 0, { notice }); return { stacked, ring, frameWidth }; };
  assert.deepEqual(seen(ROW[1440], true), { stacked: false, ring: 351, frameWidth: 863 });
  assert.deepEqual(seen(ROW[1440], false), { stacked: true, ring: 460, frameWidth: 0 });
  assert.deepEqual(seen(ROW[390], true), { stacked: true, ring: 316, frameWidth: 316 });
});

test("the tile lays its row out from the row's width: bars frame against the right edge, the ring centred left of it, the bars column as tall as the layout says", async () => {
  const observers = [];
  const kept = globalThis.ResizeObserver;
  globalThis.ResizeObserver = class {
    /** Keep the callback the test fires. */
    constructor(callback) { observers.push(callback); }
    /** Watch nothing; the test fires the callback itself. */
    observe() {}
  };
  try {
    const { root, view, charts } = page();
    view.setParts([...parts(), analysisPart()], true);
    await settle();
    biggest(root);
    const row = section(root).querySelector(".analysisRow");
    const ring = section(root).querySelector(".pieFrame");
    const frame = section(root).querySelector(".barFrame");
    const box = section(root).querySelector(".barChart");
    const rows = chartOf(charts, "bar").last.series[0].data.length;
    Object.defineProperty(row, "clientWidth", { value: ROW[1440], configurable: true });
    for (const callback of observers) callback([]);
    const names = longestOf(chartOf(charts, "bar").last.series[0].data);
    const wide = analysisLayout(ROW[1440], rows, { longest: names });
    assert.equal(row.style.gridTemplateColumns, `minmax(0, 1fr) ${wide.frameWidth}px`);
    assert.equal(ring.style.width, `${wide.ring}px`);
    assert.equal(box.style.width, `${wide.barsWidth}px`);
    assert.equal(box.style.height, `${wide.height}px`);
    assert.equal(chartOf(charts, "bar").last.series[0].barWidth, wide.bar);
    for (const name of ["tabindex", "role", "aria-label"]) assert.equal(frame.hasAttribute(name), false, name);
    Object.defineProperty(row, "clientWidth", { value: ROW[390], configurable: true });
    Object.defineProperty(frame, "clientWidth", { value: ROW[390], configurable: true });
    for (const callback of observers) callback([]);
    const phone = analysisLayout(ROW[390], rows, { longest: names });
    assert.equal(row.style.gridTemplateColumns, "minmax(0, 1fr)");
    assert.equal(ring.style.width, `${phone.ring}px`);
    assert.equal(box.style.width, `${phone.barsWidth}px`);
    assert.equal(box.style.height, `${phone.height}px`);
    assert.deepEqual(["tabindex", "role"].map(name => frame.getAttribute(name)), ["0", "group"]);
    assert.match(frame.getAttribute("aria-label"), /^Mean score by model on /);
  } finally {
    globalThis.ResizeObserver = kept;
  }
});

test("bars past the frame's right edge fade it there, as the leaderboard's columns do, until it is scrolled to the end", /** Fails if the bars frame has no fade host or its edge marks do not follow a scroll. */ async () => {
  const { root, window, view } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  const frame = section(root).querySelector(".barFrame");
  assert.deepEqual([...frame.parentElement.classList], ["tableFade", "barFade"]);
  Object.defineProperty(frame, "scrollWidth", { value: 900, configurable: true });
  Object.defineProperty(frame, "clientWidth", { value: 300, configurable: true });
  /** The frame's sideways edge marks after it scrolls to *left* px. */
  const scrolled = left => {
    Object.defineProperty(frame, "scrollLeft", { value: left, configurable: true });
    frame.dispatchEvent(new window.Event("scroll"));
    return ["scrollsX", "atRight"].map(/** Whether the frame carries *mark*. */ mark => frame.classList.contains(mark));
  };
  assert.deepEqual(scrolled(0), [true, false], "more bars sit past the right edge, so it fades");
  assert.deepEqual(scrolled(600), [true, true], "the last bar is in view, so the fade goes");
  // The frame gets a classic horizontal scrollbar 12px tall. The next layout hands that height to the fade host.
  Object.defineProperty(frame, "offsetHeight", { value: 437, configurable: true });
  Object.defineProperty(frame, "clientHeight", { value: 425, configurable: true });
  chip(root, termChips(root)[1].textContent).click();
  await settle();
  assert.equal(frame.parentElement.style.getPropertyValue("--bar"), "12px");
  const css = readFileSync(new URL("../src/styles/blog.css", import.meta.url), "utf8");
  assert.ok(css.includes(", > .barFrame.scrollsX:not(.atRight, [hidden]))::before {"), "the right-edge fade takes a shown bars frame");
  // The bars frame has no border or rounded corner, so its fade runs to the host's edges and stops at the scrollbar.
  assert.ok(css.includes(".tableFade:has(> .barFrame.scrollsX:not(.atRight, [hidden]))::before { inset: 0 0 var(--bar, 0px) auto; border-radius: 0; }"));
  assert.match(readFileSync(new URL("../src/styles/benchmarks.css", import.meta.url), "utf8"), /\.barFade \{ --fade-to: var\(--raised\); \}/);
});

test("the row's heights: the bars column is the ring's height, its plot never under 240px, and a shorter ring centred against it", () => {
  /** The heights of a layout at *width* with *rows* bars whose longest name line runs 153px, as the live part's does. */
  const seen = (width, rows) => { const { ring, height, plot, ringTop } = analysisLayout(width, rows, { longest: 153 }); return { ring, height, plot, ringTop }; };
  // A 1700px row's 460px ring is taller than the 425px column, which grows to it at any number of bars.
  assert.deepEqual(seen(1700, 11), { ring: 460, height: 460, plot: 275, ringTop: 0 });
  assert.deepEqual(seen(1700, 30), { ring: 460, height: 460, plot: 275, ringTop: 0 });
  assert.deepEqual(seen(ROW[1440], 11), { ring: 351, height: 425, plot: 240, ringTop: 37 });
  assert.deepEqual(seen(ROW[1440], 30), { ring: 351, height: 425, plot: 240, ringTop: 37 });
  assert.deepEqual(seen(ROW[390], 11), { ring: 316, height: 425, plot: 240, ringTop: 0 });
});

/** The names' lean off upright, in radians. */
const LEAN = 20 * Math.PI / 180;

test("a leaning name: its band is cos(20°) of the longest name, and the bars block keeps its sin(20°) reach on the left, inside the bars' room and never under the 40px slot", () => {
  const longest = 153;
  // The first name's far corner: its run's sin(20°) left of its bar, and half its two 13px lines across it.
  const reach = longest * Math.sin(LEAN) + 13 * Math.cos(LEAN);
  for (const [page, width] of Object.entries(ROW)) {
    for (const rows of [1, 5, 11, 13, 20, 30]) {
      const at = `${page}px, ${rows} rows`;
      const layout = analysisLayout(width, rows, { longest });
      assert.equal(layout.names, 10 + Math.ceil(longest * Math.cos(LEAN) + 13 * Math.sin(LEAN)), at);
      assert.ok(layout.slot >= 40 && layout.slot <= 64, `${at}: slot ${layout.slot}`);
      assert.ok(layout.left >= 8, at);
      assert.ok(layout.left + layout.slot / 2 >= reach, `${at}: the first name stays inside the bars block`);
      assert.equal(layout.barsWidth, rows * layout.slot + 8 + layout.left, at);
      assert.ok(layout.barsWidth <= layout.frameWidth || layout.slot === 40, `${at}: only bars at the 40px floor scroll`);
      if (!layout.stacked) assert.ok(layout.ring <= width - 40 - layout.frameWidth, `${at}: no name runs under the ring`);
      assert.ok(layout.slot * Math.cos(LEAN) > 2 * 13, `${at}: neighbouring names do not touch`);
      assert.ok(13 * Math.cos(LEAN) <= layout.bar / 2, `${at}: each name ends under its own bar`);
    }
  }
  /** The parts of a leaning layout a reader sees. */
  const seen = (width, rows) => {
    const { stacked, ring, slot, left, barsWidth, frameWidth, names, height, plot, ringTop } = analysisLayout(width, rows, { longest });
    return { stacked, ring, slot, left, barsWidth, frameWidth, names, height, plot, ringTop };
  };
  assert.deepEqual(seen(ROW[1440], 11), { stacked: false, ring: 351, slot: 64, left: 33, barsWidth: 745, frameWidth: 745, names: 159, height: 425, plot: 240, ringTop: 37 });
  assert.deepEqual(seen(ROW[1440], 20), { stacked: false, ring: 351, slot: 40, left: 45, barsWidth: 853, frameWidth: 853, names: 159, height: 425, plot: 240, ringTop: 37 });
  assert.deepEqual(seen(ROW[1024], 11), { stacked: false, ring: 300, slot: 44, left: 43, barsWidth: 535, frameWidth: 535, names: 159, height: 425, plot: 240, ringTop: 62 });
  assert.deepEqual(seen(ROW[1024], 20), { stacked: false, ring: 300, slot: 40, left: 45, barsWidth: 853, frameWidth: 540, names: 159, height: 425, plot: 240, ringTop: 62 });
  assert.deepEqual(seen(ROW[390], 11), { stacked: true, ring: 316, slot: 40, left: 45, barsWidth: 493, frameWidth: 316, names: 159, height: 425, plot: 240, ringTop: 0 });
});

test("the tile sizes the bars box, its plot and the ring's offset from the row's heights", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  const ring = section(root).querySelector(".pieFrame");
  const box = parseFloat(section(root).querySelector(".barChart").style.height);
  const { grid, series } = chartOf(charts, "bar").last;
  const layout = analysisLayout(1254, series[0].data.length, { longest: longestOf(series[0].data) });
  assert.equal(grid.containLabel, false);
  assert.equal(grid.top, 26);
  assert.deepEqual([grid.left, grid.bottom], [layout.left, layout.names]);
  assert.equal(box, layout.height);
  assert.equal(box - grid.top - grid.bottom, layout.plot);
  assert.equal(ring.style.width, `${layout.ring}px`);
  assert.equal(ring.style.marginTop, `${layout.ringTop}px`);
});

/** A token's hex in *mode*, read from `tokens.css`, for a value the test page gives as `var(--name)`. */
const hexOf = (value, mode) => {
  const name = value.match(/^var\((--[\w-]+)\)$/)?.[1];
  if (!name) return value;
  const found = [...readFileSync(new URL("../src/styles/tokens.css", import.meta.url), "utf8").matchAll(new RegExp(`${name}:\\s*(#[0-9a-f]{6})`, "gi"))];
  return found[mode === "dark" ? 1 : 0][1];
};

test("each slice prints its share in whichever ink, the theme's darkest or lightest token, reads best on that slice, in both themes", async () => {
  const { document, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  for (const mode of ["light", "dark"]) {
    document.documentElement.dataset.theme = mode;
    await settle();
    for (const slice of chartOf(charts, "pie").last.series[0].data) {
      const fill = slice.itemStyle.color;
      // The darker ink is the darkest token the theme has: the text in light, the page in dark.
      const inks = mode === "dark" ? ["var(--bg)", "var(--fg)"] : ["var(--fg)", "var(--raised)"];
      assert.ok(inks.includes(slice.label.color), `${mode} ${slice.key}: ${slice.label.color}`);
      const best = Math.max(...inks.map(ink => contrast(hexOf(ink, mode), fill)));
      const got = contrast(hexOf(slice.label.color, mode), fill);
      assert.equal(got, best, `${mode} ${slice.key} on ${fill}: ${got.toFixed(2)} of ${best.toFixed(2)}`);
      assert.ok(got >= 4.4, `${mode} ${slice.key} on ${fill}: ${got.toFixed(2)}:1`);
    }
  }
});

test("a chart module that fails to load shows the scores as a visible table in place of the charts, until the charts draw", async t => {
  t.mock.method(console, "error", () => {});
  const { root, view } = page(fakeCharts(1));
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  assert.equal(scoreTable(root).parentElement.classList.contains("srOnly"), false);
  assert.equal(domainTable(root).parentElement.classList.contains("srOnly"), false, "the domains show in place of the ring");
  assert.equal(section(root).querySelector(".barChart").hidden, true);
  assert.equal(section(root).querySelector(".pieFrame").hidden, true);
  const changed = fixture("public-analysis-part.json");
  changed.unlabelled += 1;
  view.setParts([...parts(), analysisPart(changed)], true);
  await settle();
  assert.equal(scoreTable(root).parentElement.classList.contains("srOnly"), true);
  assert.equal(domainTable(root).parentElement.classList.contains("srOnly"), true);
  assert.equal(section(root).querySelector(".barChart").hidden, false);
  assert.equal(section(root).querySelector(".pieFrame").hidden, false);
});

test("charts that fail leave the tables the row's whole width, and the bars' column comes back once the charts draw", async t => {
  t.mock.method(console, "error", () => {});
  const { root, view } = page(fakeCharts(1));
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  const row = section(root).querySelector(".analysisRow");
  assert.equal(row.style.gridTemplateColumns, "minmax(0, 1fr)");
  const changed = fixture("public-analysis-part.json");
  changed.unlabelled += 1;
  view.setParts([...parts(), analysisPart(changed)], true);
  await settle();
  assert.match(row.style.gridTemplateColumns, /^minmax\(0, 1fr\) \d+px$/);
});

test("a chip taking keyboard focus opens its term's card on the ring, and leaving it closes the card", async () => {
  const content = fixture("public-analysis-part.json");
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  const pie = chartOf(charts, "pie");
  const node = chip(root, "Mathematics");
  node.matches = selector => selector === ":focus-visible";
  node.dispatchEvent(new root.ownerDocument.defaultView.Event("focus"));
  const at = content.domains.findIndex(domain => domain.key === "mathematics");
  assert.ok(at > 0);
  assert.deepEqual(pie.actions.at(-1), { type: "showTip", seriesIndex: 0, dataIndex: at });
  node.dispatchEvent(new root.ownerDocument.defaultView.Event("blur"));
  assert.deepEqual(pie.actions.at(-1), { type: "hideTip" });
  const clicked = chip(root, "Software");
  clicked.matches = () => false;
  const before = pie.actions.length;
  clicked.dispatchEvent(new root.ownerDocument.defaultView.Event("focus"));
  assert.equal(pie.actions.length, before, "a pointer's focus leaves the card to the pointer");
});

test("a bar chart that fails to start throws away the pie made before it and shows the scores as a table", async t => {
  t.mock.method(console, "error", () => {});
  const charts = fakeCharts();
  const init = charts.load;
  let calls = 0;
  charts.load = async () => {
    const module = await init();
    return { init: box => { calls += 1; if (calls === 2) throw new Error("bar failed"); return module.init(box); } };
  };
  const { root, view } = page(charts);
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  assert.equal(charts.made[0].disposed, true);
  assert.equal(scoreTable(root).parentElement.classList.contains("srOnly"), false);
});

test("an opening brace in a model name stays inside its label's rich-text span", async () => {
  const content = fixture("public-analysis-part.json");
  content.models[2].model = "foo{meta|x}bar";
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  biggest(root);
  const bar = chartOf(charts, "bar").last;
  const at = bar.series[0].data.findIndex(point => point.model === "foo{meta|x}bar");
  assert.match(bar.xAxis.axisLabel.formatter(String(at), at).split("\n")[0], /^\{name\|[^{}]*\}$/);
});

test("switching the page to dark redraws the pie in the app's dark sector hues", async () => {
  const { document, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  document.documentElement.dataset.theme = "dark";
  await settle();
  const pie = chartOf(charts, "pie").last.series[0].data.slice(0, 8).map(slice => slice.itemStyle.color);
  assert.deepEqual(pie, appHues("dark"));
});

test("a negative mean keeps its bar on the plot: the axis floor is left to the chart once a score falls outside 0 to 1", async () => {
  const content = fixture("public-analysis-part.json");
  content.domains[0].means[2] = { mean: -0.4, scored: 10 };
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  biggest(root);
  const bar = chartOf(charts, "bar").last;
  assert.ok(bar.series[0].data.some(point => point.value === -0.4));
  assert.equal(bar.yAxis.min, undefined);
  assert.equal(bar.series[0].data.find(point => point.value === -0.4).label.position, "bottom");
  assert.equal(bar.xAxis.axisLine.onZero, false, "the names sit under the plot, not over the negative bar");
});

test("a 0 to 1 score keeps its axis from 0 to 1", async () => {
  const { view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  const bar = chartOf(charts, "bar").last;
  assert.deepEqual([bar.yAxis.min, bar.yAxis.max, bar.yAxis.interval], [0, 1, 0.25]);
});

test("a part with no labelled domain leaves the section absent without reporting an error", async t => {
  const reported = t.mock.method(console, "error", () => {});
  const content = fixture("public-analysis-part.json");
  content.unlabelled += content.domains.reduce((count, domain) => count + domain.tasks, 0);
  content.domains = [];
  content.capabilities = [];
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  assert.equal(section(root).hidden, true);
  assert.equal(reported.mock.callCount(), 0);
  assert.equal(charts.loads, 0);
});

test("charts kept while the part is gone draw nothing on a resize, and draw again in place when it returns", async () => {
  const observers = [];
  const kept = globalThis.ResizeObserver;
  globalThis.ResizeObserver = class {
    /** Keep the callback the test fires. */
    constructor(callback) { observers.push(callback); }
    /** Watch nothing; the test fires the callback itself. */
    observe() {}
  };
  try {
    const { root, view, charts } = page();
    view.setParts([...parts(), analysisPart()], true);
    await settle();
    view.setParts(parts(), true);
    const drawn = charts.made.map(chart => chart.options.length);
    for (const callback of observers) callback([]);
    assert.equal(section(root).hidden, true);
    assert.deepEqual(charts.made.map(chart => chart.options.length), drawn);
    view.setParts([...parts(), analysisPart()], true);
    await settle();
    assert.equal(section(root).hidden, false);
    assert.equal(charts.made.length, 2);
    assert.equal(charts.loads, 1);
    assert.ok(charts.made.every((chart, index) => chart.options.length > drawn[index]));
  } finally {
    globalThis.ResizeObserver = kept;
  }
});

for (const [name, domains] of [["missing", undefined], ["null", null]]) {
  test(`a part whose domains list is ${name} hides the section, reports it, and leaves the page drawn`, async t => {
    const reported = t.mock.method(console, "error", () => {});
    const content = fixture("public-analysis-part.json");
    content.domains = domains;
    const { root, view } = page();
    view.setParts([...parts(), analysisPart(content)], true);
    await settle();
    assert.equal(section(root).hidden, true);
    assert.equal(reported.mock.callCount(), 1);
    assert.ok(root.querySelector("table"));
  });
}

test("two rows of one model on different harnesses are told apart by the harness line under each bar", async () => {
  const content = fixture("public-analysis-part.json");
  content.models[1] = { ...content.models[1], model: content.models[2].model, harness: "antigravity-cli / 1.4.12" };
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  biggest(root);
  const bar = chartOf(charts, "bar").last;
  const same = bar.series[0].data.flatMap((point, index) => (point.model === content.models[2].model ? [index] : []));
  assert.equal(same.length, 2);
  const labels = same.map(index => bar.xAxis.axisLabel.formatter(String(index), index));
  assert.notEqual(labels[0], labels[1]);
  assert.ok(labels.some(label => label.split("\n")[1].includes("antigravity-cli / 1.4.12")));
});

test("each bar prints its mean above it, over dotted gridlines with no value-axis labels", async () => {
  const { view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  const bar = chartOf(charts, "bar").last;
  const label = bar.series[0].label;
  assert.deepEqual([label.show, label.position], [true, "top"]);
  assert.equal(label.formatter({ value: 0.6 }), "0.60");
  assert.equal(bar.yAxis.splitLine.lineStyle.type, "dotted");
  assert.equal(bar.yAxis.axisLabel.show, false);
});

/** Each bar's fill (colour and any outline) by its row's model, harness and reasoning. */
const fills = bar => new Map(bar.series[0].data.map(point => [`${point.model}|${point.harness}|${point.reasoning}`, JSON.stringify(point.itemStyle)]));

test("a row keeps its bar's fill when its rank, its place in the part's models or the picked chip changes", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  biggest(root);
  const before = fills(chartOf(charts, "bar").last);
  const leader = chartOf(charts, "bar").last.series[0].data[0].model;
  assert.equal(new Set(before.values()).size, before.size, "every row has its own fill");
  const moved = fixture("public-analysis-part.json");
  moved.models.reverse();
  for (const sector of sectorsIn(moved)) sector.means = sector.means.reverse().map(mean => mean && { ...mean, mean: Math.round((1 - mean.mean) * 100) / 100 });
  view.setParts([...parts(), analysisPart(moved)], true);
  await settle();
  const after = chartOf(charts, "bar").last;
  assert.notEqual(after.series[0].data[0].model, leader, "the ranks moved");
  for (const [row, fill] of fills(after)) assert.equal(fill, before.get(row), row);
  chip(root, "General & Cross-domain").click();
  for (const [row, fill] of fills(chartOf(charts, "bar").last)) assert.equal(fill, before.get(row), row);
});

test("two rows of one model on different harnesses get different bar fills", async () => {
  const content = fixture("public-analysis-part.json");
  content.models[1] = { ...content.models[1], model: content.models[2].model, harness: "antigravity-cli / 1.4.12" };
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  biggest(root);
  const same = chartOf(charts, "bar").last.series[0].data.filter(point => point.model === content.models[2].model);
  assert.equal(same.length, 2);
  assert.notEqual(JSON.stringify(same[0].itemStyle), JSON.stringify(same[1].itemStyle));
});

test("rows one to eight take the sector hues, nine to sixteen a solid second step of them, and the seventeenth starts the sixteen over", async () => {
  const content = fixture("public-analysis-part.json");
  const extra = Array.from({ length: 7 }, (_, n) => ({ ...content.models[0], model: `model-x${n}` }));
  content.models.push(...extra);
  addMeans(content, extra.length, (n, sector) => ({ mean: 0.2 + n / 100, scored: sector.tasks }));
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  biggest(root);
  const bar = chartOf(charts, "bar").last;
  const of = model => bar.series[0].data.find(point => point.model === model).itemStyle;
  assert.equal(of("claude-fable-5-2").color, appHues("light")[0]);
  assert.equal(of("gpt-6-astra").color, appHues("light")[7]);
  assert.equal(of("claude-fable-5-2").decal, undefined);
  assert.equal(of("gpt-6.1-terra").color, "#812c04");
  assert.equal(of("model-x5").color, "#ac011a");
  assert.equal(of("model-x0").color, "#b10463", "the steps take slots nine to sixteen in STEP_ORDER");
  for (const model of ["gpt-6.1-terra", "grok-4.7", "model-x0", "model-x5"]) assert.equal(of(model).decal, undefined, model);
  assert.equal(new Set(["claude-fable-5-2", "gpt-6-astra", "gpt-6.1-terra", "grok-4.7", "model-x0", "model-x5"].map(model => of(model).color)).size, 6);
  assert.deepEqual(of("model-x6"), of("claude-fable-5-2"), "the seventeenth row takes the first row's solid fill, with no stripe");
  assert.equal(bar.series[0].label.color, bar.xAxis.axisLabel.rich.name.color);
  assert.ok(!appHues("light").includes(bar.series[0].label.color));
});

/** The tile colour (`--raised`) for *mode* in `tokens.css`. */
const tile = mode => readFileSync(new URL("../src/styles/tokens.css", import.meta.url), "utf8")
  .match(/--raised:\s*(#[0-9a-f]{6})/gi)[mode === "dark" ? 1 : 0].match(/#[0-9a-f]{6}/i)[0];

test("every bar's edge, its outline or else its fill, holds 3:1 against the tile in both themes, for 24 rows", async () => {
  const content = fixture("public-analysis-part.json");
  const extra = Array.from({ length: 14 }, (_, n) => ({ ...content.models[0], model: `model-x${String(n).padStart(2, "0")}` }));
  content.models.push(...extra);
  addMeans(content, extra.length, (n, sector) => ({ mean: 0.2 + n / 100, scored: sector.tasks }));
  const { document, root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  biggest(root);
  for (const mode of ["light", "dark"]) {
    document.documentElement.dataset.theme = mode;
    await settle();
    const points = chartOf(charts, "bar").last.series[0].data;
    assert.equal(points.length, 24);
    for (const { model, itemStyle } of points) {
      const edge = itemStyle.borderColor ?? itemStyle.color;
      assert.ok(contrast(edge, tile(mode)) >= 3, `${mode} ${model}: ${edge} is ${contrast(edge, tile(mode)).toFixed(2)}:1`);
    }
  }
});

test("the ring gives each slice its own solid colour, the sector hues and then the second steps", async () => {
  const { view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  const slices = chartOf(charts, "pie").last.series[0].data.map(slice => slice.itemStyle);
  assert.ok(slices.length >= 10, `${slices.length} slices`);
  for (const style of slices) assert.equal(style.decal, undefined);
  assert.equal(new Set(slices.map(style => style.color)).size, slices.length, "no slice repeats a fill");
  assert.deepEqual(slices.slice(0, 8).map(style => style.color), appHues("light"));
  assert.deepEqual(slices.slice(8, 12).map(style => style.color), ["#812c04", "#956a25", "#b10463", "#005200"]);
});

test("two rows that share a model, harness and reasoning, as two providers of one model would, still get different bar fills", async () => {
  const content = fixture("public-analysis-part.json");
  content.models.push({ ...content.models[0] });
  for (const sector of sectorsIn(content)) sector.means.push(sector.means[0] && { ...sector.means[0], mean: sector.means[0].mean / 2 });
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  biggest(root);
  const same = chartOf(charts, "bar").last.series[0].data.filter(point => point.model === content.models[0].model
    && point.harness === content.models[0].harness && point.reasoning === content.models[0].reasoning);
  assert.equal(same.length, 2);
  assert.notEqual(same[0].itemStyle.color, same[1].itemStyle.color);
});

test("two rows that differ only in reasoning keep their own fills when the part reorders them", async () => {
  const content = fixture("public-analysis-part.json");
  const last = content.models.length;
  content.models[0] = { ...content.models[0], reasoning: "high" };
  content.models.push({ ...content.models[0], reasoning: "low" });
  for (const sector of sectorsIn(content)) sector.means.push(sector.means[0] && { ...sector.means[0], mean: sector.means[0].mean / 2 });
  /** Each of the two rows' bar fill, by reasoning, in *part* drawn on a fresh page. */
  const fills = async part => {
    const { root, view, charts } = page();
    view.setParts([...parts(), analysisPart(part)], true);
    await settle();
    biggest(root);
    return Object.fromEntries(chartOf(charts, "bar").last.series[0].data
      .filter(point => point.model === content.models[0].model && point.harness === content.models[0].harness)
      .map(point => [point.reasoning, point.itemStyle.color]));
  };
  const before = await fills(content);
  assert.deepEqual(Object.keys(before).sort(), ["high", "low"]);
  assert.notEqual(before.high, before.low);
  const swapped = structuredClone(content);
  [swapped.models[0], swapped.models[last]] = [swapped.models[last], swapped.models[0]];
  for (const sector of sectorsIn(swapped)) [sector.means[0], sector.means[last]] = [sector.means[last], sector.means[0]];
  assert.deepEqual(await fills(swapped), before);
});

test("a chip reached by keyboard brings an off-screen ring into view before its card opens, and a pointer's focus scrolls nothing", async () => {
  const { root, view, charts, window } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  window.innerHeight = 800;
  const ring = section(root).querySelector(".pieFrame");
  const pie = chartOf(charts, "pie");
  const order = [];
  ring.scrollIntoView = options => order.push(["scroll", options]);
  const record = pie.dispatchAction.bind(pie);
  pie.dispatchAction = action => { order.push([action.type]); record(action); };
  const [, keyed, pointed] = termChips(root);
  keyed.matches = selector => selector === ":focus-visible";
  pointed.matches = () => false;
  ring.getBoundingClientRect = () => ({ top: 904, bottom: 1364 });
  keyed.dispatchEvent(new window.Event("focus"));
  assert.deepEqual(order, [["scroll", { block: "nearest" }], ["showTip"]]);
  order.length = 0;
  keyed.dispatchEvent(new window.Event("blur"));
  ring.getBoundingClientRect = () => ({ top: 100, bottom: 560 });
  keyed.dispatchEvent(new window.Event("focus"));
  assert.deepEqual(order, [["hideTip"], ["showTip"]], "a ring already on screen is not scrolled to");
  order.length = 0;
  ring.getBoundingClientRect = () => ({ top: 904, bottom: 1364 });
  pointed.dispatchEvent(new window.Event("focus"));
  assert.deepEqual(order, []);
});

test("drawn through the real chart module, a ring with too many slices drops the shares that would overlap", async () => {
  const { use } = await import("echarts/core");
  const { SVGRenderer } = await import("echarts/renderers");
  use([SVGRenderer]);
  const { init } = await import("../src/lib/public-benchmark/analysis-charts.ts");
  const chart = init(null, null, { renderer: "svg", ssr: true, width: 300, height: 300 });
  const slices = Array.from({ length: 40 }, (_, index) => ({ name: `d${index}`, value: 1 }));
  chart.setOption({
    animation: false,
    series: [{ type: "pie", radius: ["55%", "85%"], label: { show: true, position: "inside", fontSize: 11, formatter: "2.5%" }, labelLayout: { hideOverlap: true }, data: slices }],
  });
  const shown = (chart.renderToSVGString().match(/>2\.5%</g) ?? []).length;
  chart.dispose();
  assert.ok(shown > 0 && shown < slices.length, `${shown} of ${slices.length} shares drawn`);
});

test("the row's column gap comes from the layout, not a second copy in the stylesheet", async () => {
  const { root, view } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  assert.equal(section(root).querySelector(".analysisRow").style.columnGap, "40px");
  const css = readFileSync(new URL("../src/styles/benchmarks.css", import.meta.url), "utf8");
  assert.doesNotMatch(css.match(/\.analysisRow \{[^}]*\}/)[0], /column-gap/);
});

/** The app's `board-theme.ts`, which holds the sector colours and the order of their second steps. */
const theme = () => readFileSync(new URL("../../web/src/components/analyze-board/board-theme.ts", import.meta.url), "utf8");
/** The app's second steps for *mode*. */
const appSteps = mode => theme().slice(theme().indexOf("SECTOR_SECOND_STEPS")).match(new RegExp(`${mode}: \\[([^\\]]+)\\]`))[1].match(/#[0-9a-f]{6}/gi);
/** The app's order for the second steps on slots nine to sixteen. */
const appOrder = () => JSON.parse(theme().match(/SECTOR_STEP_ORDER = (\[[^\]]+\])/)[1]);
/** *hex* in OKLab as seen with full colour vision, or under the Machado (2009) *kind* simulation at severity 1. */
const oklabOf = (hex, kind) => {
  const lin = [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16) / 255).map(c => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
  const M = { protan: [[0.152286, 1.052583, -0.204868], [0.114503, 0.786281, 0.099216], [-0.003882, -0.048116, 1.051998]],
    deutan: [[0.367322, 0.860646, -0.227968], [0.280085, 0.672501, 0.047413], [-0.01182, 0.04294, 0.968881]] }[kind];
  const [r, g, b] = M ? M.map(row => Math.min(1, Math.max(0, row[0] * lin[0] + row[1] * lin[1] + row[2] * lin[2]))) : lin;
  const [l, m, s] = [[0.4122214708, 0.5363325363, 0.0514459929], [0.2119034982, 0.6806995451, 0.1073969566], [0.0883024619, 0.2817188376, 0.6299787005]]
    .map(row => Math.cbrt(row[0] * r + row[1] * g + row[2] * b));
  return [[0.2104542553, 0.793617785, -0.0040720468], [1.9779984951, -2.428592205, 0.4505937099], [0.0259040371, 0.7827717662, -0.808675766]]
    .map(row => row[0] * l + row[1] * m + row[2] * s);
};
/** The OKLab distance ×100 between *a* and *b*, with full colour vision or under *kind*. */
const deltaE = (a, b, kind) => 100 * Math.hypot(...oklabOf(a, kind).map((value, i) => value - oklabOf(b, kind)[i]));

test("a sixteen-slice ring takes the app's step order, and every pair of neighbours stays ΔE 15 apart, 8 under colour blindness, in both themes", async () => {
  const { root, document, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  axisButton(root, "Capability").click();
  for (const mode of ["light", "dark"]) {
    document.documentElement.dataset.theme = mode;
    await settle();
    const ring = chartOf(charts, "pie").last.series[0].data.map(slice => slice.itemStyle.color);
    assert.deepEqual(ring, [...appHues(mode), ...appOrder().map(step => appSteps(mode)[step])], mode);
    ring.forEach((hex, i) => {
      const next = ring[(i + 1) % ring.length];
      assert.ok(deltaE(hex, next) >= 15, `${mode} ${hex}/${next} normal ${deltaE(hex, next).toFixed(1)}`);
      const cvd = Math.min(deltaE(hex, next, "protan"), deltaE(hex, next, "deutan"));
      assert.ok(cvd >= 8, `${mode} ${hex}/${next} cvd ${cvd.toFixed(1)}`);
    });
  }
});
