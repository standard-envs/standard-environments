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

/** A stand-in for the ECharts module whose first *fails* loads reject; it keeps every chart made with its options and handlers. */
function fakeCharts(fails = 0) {
  const made = [];
  const module = {
    /** A chart on *box* that records its options, the actions dispatched to it, and its event handlers. */
    init(box) {
      const chart = {
        box, options: [], merges: [], actions: [], handlers: {}, disposed: false,
        /** Record *option* and whether it replaces the last one whole. */
        setOption(option, notMerge = false) { this.options.push(option); this.merges.push(notMerge); },
        /** Record *action*. */
        dispatchAction(action) { this.actions.push(action); },
        /** Do nothing; the tests read options, not sizes. */
        resize() {},
        /** Keep *handler* for the chart event *name*. */
        on(name, handler) { (this.handlers[name] ??= []).push(handler); },
        /** Mark the chart thrown away. */
        dispose() { this.disposed = true; },
        /** Call each handler kept for *name* with *params*, as the chart would on that event. */
        fire(name, params) { for (const handler of this.handlers[name] ?? []) handler(params); },
        /** The option set last. */
        get last() { return this.options.at(-1); },
      };
      made.push(chart);
      return chart;
    },
  };
  let loads = 0;
  return { made, load: async () => { loads += 1; if (loads <= fails) throw new Error("chunk failed"); return module; }, get loads() { return loads; } };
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

test("the section sits between the leaderboard and the tasks, with no caption or tile notes", /** The tiles follow the heading directly. */ async () => {
  const { root, view } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  const headings = [...root.querySelectorAll(".benchmarkResults h2")].map(node => node.textContent);
  assert.deepEqual(headings, ["Leaderboard", "Analysis", "Tasks"]);
  assert.equal(section(root).hidden, false);
  assert.equal(section(root).querySelector(".analysisCaption, .tileNote"), null);
  assert.doesNotMatch(section(root).textContent, /Charts update|Each task counts once|Each model's mean score/);
  assert.equal(section(root).querySelector("h2").nextElementSibling.className, "analysisTiles");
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
  assert.equal(section(root).querySelector(".noPairs").textContent, "No capability in Mathematics has enough tasks to score, so there are no scores to show.");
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
  assert.deepEqual([bar.xAxis.type, bar.yAxis.type], ["category", "value"]);
  assert.equal(bar.xAxis.data.length, 9);
  assert.deepEqual(rows(root, "Mean score by model on General & Cross-domain · Knowledge & Question Answering")[0], ["model-2codex / 1.0.0 · high", "0.60", "10 of 10"]);
});

test("a model scored on fewer tasks than the pair holds gets no caveat on its bar, only its count on hover", /** Its label is the model and harness lines alone. */ async () => {
  const content = fixture("public-analysis-part.json");
  content.pairs[pairAt(content, "general_cross_domain", "knowledge_question_answering")].means[2] = { mean: 0.7, scored: 3 };
  const { view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  const bar = chartOf(charts, "bar").last;
  const label = bar.xAxis.axisLabel.formatter(bar.xAxis.data[0], 0);
  assert.equal(label, "{name|model-4}\n{meta|codex / 1.0.0 · high}", "a model line and its harness line, nothing more");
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

test("the bars replace their option whole, so an axis bound set for one pair never carries to the next", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  chip(root, "Analysis").click();
  assert.equal(chartOf(charts, "bar").merges.at(-1), true);
});

test("a closing brace in a model name stays inside its label's rich-text span", async () => {
  const content = fixture("public-analysis-part.json");
  content.models[2].model = "foo}bar";
  const { view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  const bar = chartOf(charts, "bar").last;
  const at = bar.series[0].data.findIndex(point => point.model === "foo}bar");
  assert.match(bar.xAxis.axisLabel.formatter(String(at), at).split("\n")[0], /^\{name\|[^}]*\}$/);
});

test("the card keeps the hovered domain when an update reorders the domains", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  chartOf(charts, "pie").fire("mouseover", { dataIndex: 3 });
  assert.equal(domainCard(root)[0], "Natural Sciences");
  const content = fixture("public-analysis-part.json");
  content.domains.reverse();
  view.setParts([...parts(), analysisPart(content)], true);
  assert.equal(domainCard(root)[0], "Natural Sciences");
});

test("no copy restates the writer's five-task threshold", async () => {
  const { root, view } = page();
  view.setParts([...parts(), analysisPart()], true);
  assert.doesNotMatch(section(root).textContent, /five/i);
});

test("every model's label shows under its bar at a slant, even for a model scored on fewer tasks", /** Each bar keeps its slanted label. */ async () => {
  const content = fixture("public-analysis-part.json");
  content.pairs[pairAt(content, "general_cross_domain", "knowledge_question_answering")].means[2] = { mean: 0.64, scored: 3 };
  const { view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  const bar = chartOf(charts, "bar").last;
  assert.equal(bar.xAxis.axisLabel.interval, 0);
  assert.equal(bar.xAxis.axisLabel.rotate, 60);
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
  const { view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  const bar = chartOf(charts, "bar").last;
  const at = bar.series[0].data.findIndex(point => point.model === "foo\nbar");
  assert.equal(bar.xAxis.axisLabel.formatter(String(at), at).split("\n").length, 2);
});

/** The app's sector hues for *mode* in `board-theme.ts`. */
const appHues = mode => readFileSync(new URL("../../web/src/components/analyze-board/board-theme.ts", import.meta.url), "utf8")
  .match(new RegExp(`${mode}: \\[([^\\]]+)\\]`))[1].match(/#[0-9a-f]{6}/gi);
/** The pressed chip's text. */
const pressedChip = root => section(root).querySelector(".pairChip[aria-pressed='true']")?.textContent;
/** The bars' screen-reader table. */
const scoreTable = root => section(root).querySelector("table[aria-label^='Mean score by model']");

test("the pie's hues are the app's sector hues in web/src/components/analyze-board/board-theme.ts", async () => {
  const { view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  const pie = chartOf(charts, "pie").last.series[0].data.slice(0, 8).map(slice => slice.itemStyle.color);
  assert.equal(pie.length, 8);
  assert.deepEqual(pie, appHues("light"));
});

test("the domain card shares no class with the benchmark list's cards, so neither one's rules restyle the other", async () => {
  const listing = readFileSync(new URL("../src/lib/public-benchmark/render.ts", import.meta.url), "utf8");
  const { root, view } = page();
  view.setParts([...parts(), analysisPart()], true);
  const card = section(root).querySelector(".domainCard");
  for (const name of [card, ...card.querySelectorAll("*")].flatMap(node => [...node.classList])) {
    assert.equal(listing.includes(`"${name}"`), false, name);
  }
});

test("the domain and pair on screen stay through an update that makes another domain largest or reorders the pairs", async () => {
  const { root, view } = page();
  view.setParts([...parts(), analysisPart()], true);
  const domain = pressedDomains(root);
  const pair = pressedChip(root);
  const content = fixture("public-analysis-part.json");
  content.domains.find(each => each.key === "mathematics").tasks = 1000;
  content.pairs.reverse();
  view.setParts([...parts(), analysisPart(content)], true);
  assert.deepEqual(pressedDomains(root), domain);
  assert.equal(pressedChip(root), pair);
  domainButton(root, "Mathematics").click();
  const first = pressedChip(root);
  view.setParts([...parts(), analysisPart()], true);
  assert.deepEqual(pressedDomains(root), ["Mathematics"]);
  assert.equal(pressedChip(root), first);
});

test("a resize fits the bars to their frame, and a frame narrower than the bars need scrolls them inside it", async () => {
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
    const frame = section(root).querySelector(".barFrame");
    Object.defineProperty(frame, "clientWidth", { value: 600, configurable: true });
    for (const callback of observers) callback([]);
    assert.equal(section(root).querySelector(".barChart").style.width, "600px");
    Object.defineProperty(frame, "clientWidth", { value: 300, configurable: true });
    for (const callback of observers) callback([]);
    assert.equal(section(root).querySelector(".barChart").style.width, `${chartOf(charts, "bar").last.series[0].data.length * 48}px`);
    assert.deepEqual(["tabindex", "role"].map(name => frame.getAttribute(name)), ["0", "group"]);
    assert.match(frame.getAttribute("aria-label"), /^Mean score by model on /);
    Object.defineProperty(frame, "clientWidth", { value: 2000, configurable: true });
    for (const callback of observers) callback([]);
    assert.equal(section(root).querySelector(".barChart").style.width, "2000px");
    for (const name of ["tabindex", "role", "aria-label"]) assert.equal(frame.hasAttribute(name), false, name);
  } finally {
    globalThis.ResizeObserver = kept;
  }
});

test("a chart module that fails to load shows the scores as a visible table in place of the charts, until the charts draw", async t => {
  t.mock.method(console, "error", () => {});
  const { root, view } = page(fakeCharts(1));
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  assert.equal(scoreTable(root).parentElement.classList.contains("srOnly"), false);
  assert.equal(section(root).querySelector(".barChart").hidden, true);
  assert.equal(section(root).querySelector(".pieFrame").hidden, true);
  const changed = fixture("public-analysis-part.json");
  changed.unlabelled += 1;
  view.setParts([...parts(), analysisPart(changed)], true);
  await settle();
  assert.equal(scoreTable(root).parentElement.classList.contains("srOnly"), true);
  assert.equal(section(root).querySelector(".barChart").hidden, false);
  assert.equal(section(root).querySelector(".pieFrame").hidden, false);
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
  const { view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  const bar = chartOf(charts, "bar").last;
  const at = bar.series[0].data.findIndex(point => point.model === "foo{meta|x}bar");
  assert.match(bar.xAxis.axisLabel.formatter(String(at), at).split("\n")[0], /^\{name\|[^{}]*\}$/);
});

test("a pair no model has a score on says so in place of empty bars", async () => {
  const content = fixture("public-analysis-part.json");
  for (const pair of content.pairs.filter(each => each.domain === "general_cross_domain")) pair.means = pair.means.map(() => null);
  const { root, view } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  assert.ok(pressedChip(root));
  assert.equal(section(root).querySelector(".barChart").hidden, true);
  assert.match(section(root).querySelector(".noPairs").textContent, /^No model has a score on /);
  assert.equal(scoreTable(root), null);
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
  content.pairs[pairAt(content, "general_cross_domain", "knowledge_question_answering")].means[2] = { mean: -0.4, scored: 10 };
  const { view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  const bar = chartOf(charts, "bar").last;
  assert.ok(bar.series[0].data.some(point => point.value === -0.4));
  assert.equal(bar.yAxis.min, undefined);
  assert.equal(bar.series[0].data.find(point => point.value === -0.4).label.position, "bottom");
  assert.equal(bar.xAxis.axisLine.onZero, false, "the slanted names sit under the plot, not over the negative bar");
});

test("a 0 to 1 score keeps its axis from 0 to 1", async () => {
  const { view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  const bar = chartOf(charts, "bar").last;
  assert.deepEqual([bar.yAxis.min, bar.yAxis.max, bar.yAxis.interval], [0, 1, 0.25]);
});

test("a domain button that keeps keyboard focus keeps its card and slice after the pointer leaves it", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  const pie = chartOf(charts, "pie");
  const control = section(root).querySelectorAll(".domainButton")[2];
  const { Event } = root.ownerDocument.defaultView;
  control.dispatchEvent(new Event("focus"));
  control.dispatchEvent(new Event("mouseenter"));
  control.dispatchEvent(new Event("mouseleave"));
  assert.equal(domainCard(root)[0], "Mathematics");
  assert.deepEqual(pie.actions.at(-1), { type: "highlight", seriesIndex: 0, dataIndex: 2 });
  control.dispatchEvent(new Event("blur"));
  assert.equal(domainCard(root)[0], "General & Cross-domain");
  assert.deepEqual(pie.actions.at(-1), { type: "downplay", seriesIndex: 0, dataIndex: 2 });
});

test("a focused domain that an update removes is let go, so leaving another button returns the card to the pick", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  const { Event } = root.ownerDocument.defaultView;
  section(root).querySelectorAll(".domainButton")[2].dispatchEvent(new Event("focus"));
  assert.equal(domainCard(root)[0], "Mathematics");
  const content = fixture("public-analysis-part.json");
  content.domains = content.domains.filter(domain => domain.key !== "mathematics");
  view.setParts([...parts(), analysisPart(content)], true);
  const other = domainButton(root, "Software & Computing");
  other.dispatchEvent(new Event("mouseenter"));
  other.dispatchEvent(new Event("mouseleave"));
  assert.equal(domainCard(root)[0], "General & Cross-domain");
  assert.equal(chartOf(charts, "pie").actions.at(-1).type, "downplay");
});

test("a part with no labelled domain leaves the section absent without reporting an error", async t => {
  const reported = t.mock.method(console, "error", () => {});
  const content = fixture("public-analysis-part.json");
  content.unlabelled += content.domains.reduce((count, domain) => count + domain.tasks, 0);
  content.domains = [];
  content.pairs = [];
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  assert.equal(section(root).hidden, true);
  assert.equal(reported.mock.callCount(), 0);
  assert.equal(charts.loads, 0);
});

test("an update that moves the focused domain to another slice highlights its new slice", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  const { Event } = root.ownerDocument.defaultView;
  domainButton(root, "Mathematics").dispatchEvent(new Event("focus"));
  const content = fixture("public-analysis-part.json");
  content.domains.reverse();
  const moved = content.domains.findIndex(domain => domain.key === "mathematics");
  view.setParts([...parts(), analysisPart(content)], true);
  assert.notEqual(moved, 2);
  assert.deepEqual(chartOf(charts, "pie").actions.at(-1), { type: "highlight", seriesIndex: 0, dataIndex: moved });
  assert.equal(domainCard(root)[0], "Mathematics");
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
  const { view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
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
  const before = fills(chartOf(charts, "bar").last);
  assert.equal(new Set(before.values()).size, before.size, "every row has its own fill");
  const moved = fixture("public-analysis-part.json");
  moved.models.reverse();
  for (const pair of moved.pairs) pair.means = pair.means.reverse().map(mean => mean && { ...mean, mean: Math.round((1 - mean.mean) * 100) / 100 });
  view.setParts([...parts(), analysisPart(moved)], true);
  await settle();
  const after = chartOf(charts, "bar").last;
  assert.notEqual(after.series[0].data[0].model, "model-2", "the ranks moved");
  for (const [row, fill] of fills(after)) assert.equal(fill, before.get(row), row);
  chip(root, "Analysis").click();
  for (const [row, fill] of fills(chartOf(charts, "bar").last)) assert.equal(fill, before.get(row), row);
});

test("two rows of one model on different harnesses get different bar fills", async () => {
  const content = fixture("public-analysis-part.json");
  content.models[1] = { ...content.models[1], model: content.models[2].model, harness: "antigravity-cli / 1.4.12" };
  const { view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  const same = chartOf(charts, "bar").last.series[0].data.filter(point => point.model === content.models[2].model);
  assert.equal(same.length, 2);
  assert.notEqual(JSON.stringify(same[0].itemStyle), JSON.stringify(same[1].itemStyle));
});

test("rows one to eight take the sector hues, nine to sixteen a solid second step of them, and the seventeenth starts the sixteen over", async () => {
  const content = fixture("public-analysis-part.json");
  const extra = Array.from({ length: 7 }, (_, n) => ({ ...content.models[0], model: `model-x${n}` }));
  content.models.push(...extra);
  for (const pair of content.pairs) pair.means.push(...extra.map((_, n) => ({ mean: 0.2 + n / 100, scored: pair.tasks })));
  const { view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  const bar = chartOf(charts, "bar").last;
  const of = model => bar.series[0].data.find(point => point.model === model).itemStyle;
  assert.equal(of("model-0").color, appHues("light")[0]);
  assert.equal(of("model-7").color, appHues("light")[7]);
  assert.equal(of("model-0").decal, undefined);
  assert.equal(of("model-8").color, "#184276");
  assert.equal(of("model-x5").color, "#ac011a");
  assert.equal(of("model-x0").color, "#956a25", "the steps take slots nine to sixteen in STEP_ORDER");
  for (const model of ["model-8", "model-9", "model-x0", "model-x5"]) assert.equal(of(model).decal, undefined, model);
  assert.equal(new Set(["model-0", "model-7", "model-8", "model-9", "model-x0", "model-x5"].map(model => of(model).color)).size, 6);
  assert.deepEqual(of("model-x6"), of("model-0"), "the seventeenth row takes the first row's solid fill, with no stripe");
  assert.equal(bar.series[0].label.color, bar.xAxis.axisLabel.rich.name.color);
  assert.ok(!appHues("light").includes(bar.series[0].label.color));
});

/** WCAG contrast of two hex colours. */
const contrast = (a, b) => {
  /** A hex colour's relative luminance. */
  const lum = hex => [1, 3, 5].map(at => parseInt(hex.slice(at, at + 2), 16) / 255)
    .map(c => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4)).reduce((sum, c, i) => sum + c * [0.2126, 0.7152, 0.0722][i], 0);
  const [hi, lo] = [lum(a), lum(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
};
/** The tile colour (`--raised`) for *mode* in `tokens.css`. */
const tile = mode => readFileSync(new URL("../src/styles/tokens.css", import.meta.url), "utf8")
  .match(/--raised:\s*(#[0-9a-f]{6})/gi)[mode === "dark" ? 1 : 0].match(/#[0-9a-f]{6}/i)[0];

test("every bar's edge, its outline or else its fill, holds 3:1 against the tile in both themes, for 24 rows", async () => {
  const content = fixture("public-analysis-part.json");
  const extra = Array.from({ length: 14 }, (_, n) => ({ ...content.models[0], model: `model-x${String(n).padStart(2, "0")}` }));
  content.models.push(...extra);
  for (const pair of content.pairs) pair.means.push(...extra.map((_, n) => ({ mean: 0.2 + n / 100, scored: pair.tasks })));
  const { document, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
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

test("the ring gives each slice its own solid colour, the sector hues and then the second steps, and its swatches match", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  const slices = chartOf(charts, "pie").last.series[0].data.map(slice => slice.itemStyle);
  assert.ok(slices.length >= 10, `${slices.length} slices`);
  for (const style of slices) assert.equal(style.decal, undefined);
  assert.equal(new Set(slices.map(style => style.color)).size, slices.length, "no slice repeats a fill");
  assert.deepEqual(slices.slice(0, 8).map(style => style.color), appHues("light"));
  assert.deepEqual(slices.slice(8, 12).map(style => style.color), ["#184276", "#812c04", "#956a25", "#b10463"]);
  assert.equal(section(root).querySelectorAll(".swatch.striped").length, 0);
  assert.deepEqual([...section(root).querySelectorAll(".swatch")].map(swatch => swatch.style.getPropertyValue("--swatch")), slices.map(style => style.color));
});

test("two rows that share a model, harness and reasoning, as two providers of one model would, still get different bar fills", async () => {
  const content = fixture("public-analysis-part.json");
  content.models.push({ ...content.models[0] });
  for (const pair of content.pairs) pair.means.push(pair.means[0] && { ...pair.means[0], mean: pair.means[0].mean / 2 });
  const { view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  const same = chartOf(charts, "bar").last.series[0].data.filter(point => point.model === content.models[0].model
    && point.harness === content.models[0].harness && point.reasoning === content.models[0].reasoning);
  assert.equal(same.length, 2);
  assert.notEqual(same[0].itemStyle.color, same[1].itemStyle.color);
});
