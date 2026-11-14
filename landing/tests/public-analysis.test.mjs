// The public Benchmarks page's Analysis section: tasks by domain, and the picked domain's scores by capability, from the `analysis` part.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { parseHTML } from "linkedom";
import { mountPage } from "../src/lib/public-benchmark/render.ts";

globalThis.ResizeObserver = class {
  /** Keep nothing; no test resizes a chart. */
  observe() {}
};
/** Node has no frames, so a deferred callback runs at once. */
globalThis.requestAnimationFrame = callback => { callback(0); return 0; };

/** A stored document read from this folder's fixtures. */
const fixture = name => JSON.parse(readFileSync(new URL(`./fixtures/${name}`, import.meta.url), "utf8"));
/** The page's other documents, as the real writer stored them. */
const parts = () => fixture("public-benchmark-parts.json");
/** The `analysis` part a real build wrote, as Zero gives it. */
const analysisPart = (content = fixture("public-analysis-part.json")) => ({ listingId: "l", part: "analysis", digest: "d", content });
/** The index of the fixture's pair of *domain* and *capability*. */
const pairAt = (content, domain, capability) => content.pairs.findIndex(pair => pair.domain === domain && pair.capability === capability);

/** A stand-in for the ECharts module: every chart it made, each with the options, actions and event handlers it was given. */
function fakeCharts() {
  const made = [];
  const module = {
    /** A chart on *box* that records its options, the actions dispatched to it, and its event handlers. */
    init(box) {
      const chart = { box, options: [], actions: [], handlers: {}, setOption(option) { this.options.push(option); }, dispatchAction(action) { this.actions.push(action); },
        resize() {}, on(name, handler) { (this.handlers[name] ??= []).push(handler); }, fire(name, params) { for (const handler of this.handlers[name] ?? []) handler(params); },
        get last() { return this.options.at(-1); } };
      made.push(chart);
      return chart;
    },
  };
  let loads = 0;
  return { made, load: async () => { loads += 1; return module; }, get loads() { return loads; } };
}

/** A page in a fresh document whose charts come from *charts*, once a tick has passed for their load. */
function page(charts = fakeCharts()) {
  const { document, window, HTMLElement } = parseHTML("<!doctype html><html><body><main></main></body></html>");
  HTMLElement.prototype.focus = function () { if (this.matches("button, a[href], input, select, textarea, [tabindex]")) this.ownerDocument.activeElement = this; };
  window.getComputedStyle = () => ({ getPropertyValue: name => `var(${name})` });
  const root = document.querySelector("main");
  const view = mountPage(root, () => {}, charts.load);
  return { root, document, window, view, charts };
}

/** Let a pending chart load finish. */
const settle = () => new Promise(resolve => setTimeout(resolve, 0));
/** The Analysis section. */
const section = root => root.querySelector(".analysisSection");
/** Each chip's text, in order. */
const chips = root => [...section(root).querySelectorAll(".pairChip")].map(chip => chip.textContent);
/** The chip whose text starts with *text*. */
const chip = (root, text) => [...section(root).querySelectorAll(".pairChip")].find(node => node.textContent.startsWith(text));
/** The domain table's button for the domain labelled *label*. */
const domainButton = (root, label) => [...section(root).querySelectorAll(".domainButton")].find(node => node.textContent === label);
/** The labels of the pressed domain buttons. */
const pressedDomains = root => [...section(root).querySelectorAll(".domainButton[aria-pressed='true']")].map(node => node.textContent);
/** The cell text of each body row of the table labelled *label*. */
const rows = (root, label) => [...root.querySelector(`table[aria-label="${label}"]`).querySelectorAll("tbody tr")]
  .map(row => [...row.querySelectorAll("th, td")].map(cell => cell.textContent));
/** The chart of the two whose series is *type*. */
const chartOf = (charts, type) => charts.made.find(made => made.last?.series[0].type === type);
/** Whether a pie slice carries the picked outline, drawn as its own style so no chart toggle can clear it. */
const outlined = slice => slice.itemStyle.borderColor === "var(--fg)" && slice.selected === undefined;
/** The domain card's title, text and figures. */
const domainCard = root => [...section(root).querySelectorAll(".domainCard > *")].map(node => node.textContent);

test("with no analysis part the section is not on the page", async () => {
  const { root, view, charts } = page();
  view.setParts(parts(), true);
  await settle();
  assert.equal(section(root).hidden, true);
  assert.equal(charts.loads, 0);
  assert.ok(root.querySelector("table[aria-label='Leaderboard']"));
});

test("the section sits between the leaderboard and the tasks, its caption under its heading, ahead of both tiles", async () => {
  const { root, view } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  const headings = [...root.querySelectorAll(".benchmarkResults h2")].map(node => node.textContent);
  assert.deepEqual(headings, ["Leaderboard", "Analysis", "Tasks"]);
  assert.equal(section(root).hidden, false);
  const caption = section(root).querySelector(".analysisCaption");
  assert.equal(caption.textContent, "Charts update when a run finishes.");
  assert.equal(caption.previousElementSibling.tagName, "H2");
  assert.deepEqual([...section(root).querySelectorAll("h3")].map(node => node.textContent), ["Tasks by domain", "Scores in General & Cross-domain"]);
});

test("the domain table lists each domain's tasks and share, with its definition for a screen reader", async () => {
  const { root, view } = page();
  view.setParts([...parts(), analysisPart()], true);
  const domains = rows(root, "Tasks by domain");
  assert.equal(domains.length, 12);
  assert.deepEqual(domains[0], ["General & Cross-domainBroad, interdisciplinary, or everyday knowledge without one dominant field.", "28", "8.5%"]);
  assert.equal(section(root).querySelector(".unlabelledNote"), null);
});

test("the pie's centre counts the labelled tasks it draws, and unlabelled tasks are told apart from it", async () => {
  const content = fixture("public-analysis-part.json");
  content.unlabelled = 4;
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  assert.equal(section(root).querySelector(".pieTotal").textContent, "330labelled tasks");
  assert.equal(section(root).querySelector(".unlabelledNote").textContent, "4 more tasks have no domain label, so the pie leaves them out.");
  assert.equal(chartOf(charts, "pie").last.series[0].data.length, 12);
});

test("the largest domain is picked on load, its button pressed and its slice selected", async () => {
  const content = fixture("public-analysis-part.json");
  content.domains[2].tasks = 40;
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  assert.deepEqual(pressedDomains(root), ["Mathematics"]);
  assert.equal(section(root).querySelectorAll(".domainButton[aria-pressed='false']").length, 11);
  assert.deepEqual(chartOf(charts, "pie").last.series[0].data.filter(outlined).map(slice => slice.key), ["mathematics"]);
  assert.deepEqual(domainCard(root), ["Mathematics", "Pure and applied mathematics, statistics, logic, and quantitative methods.", "40 tasks · 12%"]);
});

test("the picked domain's card sits in the tile; hovering a slice or focusing a domain shows that domain, and leaving returns to the pick", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  const pie = chartOf(charts, "pie");
  assert.equal(pie.last.tooltip?.show, false);
  assert.deepEqual(domainCard(root), ["General & Cross-domain", "Broad, interdisciplinary, or everyday knowledge without one dominant field.", "28 tasks · 8.5%"]);
  const control = section(root).querySelectorAll(".domainButton")[2];
  control.dispatchEvent(new root.ownerDocument.defaultView.Event("focus"));
  assert.deepEqual(pie.actions.at(-1), { type: "highlight", seriesIndex: 0, dataIndex: 2 });
  assert.equal(domainCard(root)[0], "Mathematics");
  control.dispatchEvent(new root.ownerDocument.defaultView.Event("blur"));
  assert.deepEqual(pie.actions.at(-1), { type: "downplay", seriesIndex: 0, dataIndex: 2 });
  assert.equal(domainCard(root)[0], "General & Cross-domain");
  pie.fire("mouseover", { dataIndex: 3 });
  assert.equal(domainCard(root)[0], "Natural Sciences");
  pie.fire("mouseout", { dataIndex: 3 });
  assert.equal(domainCard(root)[0], "General & Cross-domain");
});

test("the picked domain's listed pairs are its chips, each naming its capability and tasks, the first picked", async () => {
  const { root, view } = page();
  view.setParts([...parts(), analysisPart()], true);
  assert.deepEqual(chips(root), ["Knowledge & Question Answering · 10 tasks", "Analysis & Reasoning · 9 tasks", "Research & Information Retrieval · 9 tasks"]);
  assert.deepEqual([...section(root).querySelectorAll(".pairChip")].map(node => node.getAttribute("aria-pressed")), ["true", "false", "false"]);
  assert.equal(section(root).querySelector(".pairChip").type, "button");
  assert.equal(section(root).querySelector(".pairChips").getAttribute("aria-label"), "Capabilities in General & Cross-domain");
  assert.equal(section(root).querySelector("table[aria-label='Domain and capability pairs']"), null);
});

test("clicking a domain's button picks it: its chips and bars replace the last domain's", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  domainButton(root, "Mathematics").click();
  assert.deepEqual(pressedDomains(root), ["Mathematics"]);
  assert.equal(section(root).querySelector(".barTile h3").textContent, "Scores in Mathematics");
  assert.equal(chip(root, "Knowledge").getAttribute("aria-pressed"), "true");
  assert.equal(chartOf(charts, "bar").last.series[0].data[0].value, 0.65);
  assert.deepEqual(chartOf(charts, "pie").last.series[0].data.filter(outlined).map(slice => slice.key), ["mathematics"]);
  assert.equal(charts.made.length, 2);
});

test("clicking a slice picks its domain as its button does", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  chartOf(charts, "pie").fire("click", { dataIndex: 2 });
  assert.deepEqual(pressedDomains(root), ["Mathematics"]);
  assert.equal(chartOf(charts, "bar").last.series[0].data[0].value, 0.65);
});

test("a domain with no listed pair says so in one line instead of chips and bars", async () => {
  const content = fixture("public-analysis-part.json");
  content.pairs = content.pairs.filter(pair => pair.domain !== "mathematics");
  const { root, view } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  domainButton(root, "Mathematics").click();
  assert.equal(section(root).querySelector(".noPairs").textContent, "No capability in Mathematics has five or more tasks, so there are no scores to show.");
  assert.equal(chips(root).length, 0);
  assert.equal(section(root).querySelector(".barChart").hidden, true);
  assert.equal(section(root).querySelector("table[aria-label^='Mean score by model']"), null);
  domainButton(root, "Engineering").click();
  assert.equal(section(root).querySelector(".noPairs"), null);
  assert.equal(section(root).querySelector(".barChart").hidden, false);
});

test("bars run best first, one per model with an entry, named by the part's own models", async () => {
  const content = fixture("public-analysis-part.json");
  content.pairs[pairAt(content, "general_cross_domain", "knowledge_question_answering")].means[0] = null;
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  const bar = chartOf(charts, "bar").last;
  const means = bar.series[0].data.map(point => point.value);
  assert.deepEqual(means, [0.6, 0.55, 0.53, 0.51, 0.49, 0.47, 0.38, 0.36, 0.34]);
  assert.equal(bar.series[0].data[0].model, "model-2");
  assert.equal(bar.series[0].data.some(point => point.model === "model-6"), false);
  assert.equal(bar.yAxis.data.length, 9);
  assert.deepEqual(rows(root, "Mean score by model on General & Cross-domain · Knowledge & Question Answering")[0], ["model-2codex / 1.0.0 · high", "0.60", "10 of 10"]);
});

test("a model scored on fewer tasks than the pair holds says so on its bar", async () => {
  const content = fixture("public-analysis-part.json");
  content.pairs[pairAt(content, "general_cross_domain", "knowledge_question_answering")].means[2] = { mean: 0.7, scored: 3 };
  const { view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  const bar = chartOf(charts, "bar").last;
  const label = bar.yAxis.axisLabel.formatter(bar.yAxis.data[0], 0);
  assert.match(label, /scored on 3 of 10 tasks/);
  assert.doesNotMatch(bar.yAxis.axisLabel.formatter(bar.yAxis.data[1], 1), /scored on/);
  assert.match(bar.tooltip.formatter({ data: bar.series[0].data[0] }), /3 of 10 tasks scored/);
  assert.doesNotMatch(JSON.stringify(bar), /\bran\b/);
});

test("picking a chip redraws the bars for that pair on the same chart", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  domainButton(root, "Mathematics").click();
  chip(root, "Analysis").click();
  assert.equal(chip(root, "Analysis").getAttribute("aria-pressed"), "true");
  assert.equal(chartOf(charts, "bar").last.series[0].data[0].value, 0.6778);
  assert.equal(charts.made.length, 2);
});

test("a second update moves the live charts through setOption, never a new chart, and keeps the picked domain and pair", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  domainButton(root, "Mathematics").click();
  chip(root, "Analysis").click();
  const content = fixture("public-analysis-part.json");
  content.domains[0].tasks = 40;
  content.pairs[pairAt(content, "mathematics", "analysis_reasoning")].means[4] = { mean: 0.9, scored: 9 };
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  assert.equal(charts.made.length, 2);
  assert.equal(charts.loads, 1);
  assert.equal(chartOf(charts, "pie").last.series[0].data[0].value, 40);
  assert.deepEqual(pressedDomains(root), ["Mathematics"]);
  assert.equal(chip(root, "Analysis").getAttribute("aria-pressed"), "true");
  assert.equal(chartOf(charts, "bar").last.series[0].data[0].value, 0.9);
});

test("a rebuild that drops the picked pair falls back to the domain's first, and one that drops the domain to the largest", async () => {
  const { root, view } = page();
  view.setParts([...parts(), analysisPart()], true);
  domainButton(root, "Mathematics").click();
  chip(root, "Analysis").click();
  const content = fixture("public-analysis-part.json");
  content.pairs.splice(pairAt(content, "mathematics", "analysis_reasoning"), 1);
  view.setParts([...parts(), analysisPart(content)], true);
  assert.deepEqual(pressedDomains(root), ["Mathematics"]);
  assert.equal(section(root).querySelector(".pairChip[aria-pressed='true']").textContent, "Knowledge & Question Answering · 10 tasks");
  content.domains = content.domains.filter(domain => domain.key !== "mathematics");
  view.setParts([...parts(), analysisPart(content)], true);
  assert.deepEqual(pressedDomains(root), ["General & Cross-domain"]);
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
  const view = mountPage(document.querySelector("main"), () => {}, charts.load);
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
  content.terms.domain.general_cross_domain.label = "<img src=x onerror=alert(1)>";
  content.models[2].model = "<b>model</b>";
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  assert.equal(section(root).querySelectorAll("img, b").length, 0);
  assert.equal(domainCard(root)[0], "<img src=x onerror=alert(1)>");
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
