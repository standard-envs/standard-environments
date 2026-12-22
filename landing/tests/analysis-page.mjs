// The Analysis tile's test page: a page drawn from stored parts with stand-in charts, and the queries its tests read.
import { readFileSync } from "node:fs";
import { parseHTML } from "linkedom";
import { mountPage } from "../src/lib/public-benchmark/render.ts";

/** A stand-in for the browser's ResizeObserver, which Node lacks. */
globalThis.ResizeObserver = class {
  /** Keep nothing; no test resizes a chart. */
  observe() {}
};
/** Node has no frames, so a deferred callback runs at once. */
globalThis.requestAnimationFrame = callback => { callback(0); return 0; };

/** A stored document read from this folder's fixtures. */
export const fixture = name => JSON.parse(readFileSync(new URL(`./fixtures/${name}`, import.meta.url), "utf8"));
/** The page's other documents, as the real writer stored them, its one leaderboard row joined by a second model's so All draws bars. */
export const parts = () => fixture("public-benchmark-parts.json").map(part => (part.part !== "leaderboard" ? part
  : { ...part, content: { ...part.content, rows: [...part.content.rows, { ...part.content.rows[0], rank: 2, model: "model-b", mean_score: 0.5 }],
    // Its rank, name and score come second; every other figure ties, and a tie keeps the rank's order.
    orders: Object.fromEntries(Object.keys(part.content.orders).map(sort => [sort, ["rank:desc", "model:desc", "mean_score:asc"].includes(sort) ? [1, 0] : [0, 1]])) } }));
/** The `analysis` part a real build wrote, as Zero gives it. */
export const analysisPart = (content = fixture("public-analysis-part.json")) => ({ listingId: "l", part: "analysis", digest: "d", content });
/** The fixture's term *key* on *axis*, "domains" or "capabilities". */
export const sectorAt = (content, axis, key) => content[axis].find(sector => sector.key === key);
/** Every term of *content*, domains then capabilities. */
export const sectorsIn = content => [...content.domains, ...content.capabilities];
/** Give each term of *content* *count* more means, *mean*(n, term) for the nth; a term no model has a mean on stays unscored. */
export const addMeans = (content, count, mean) => {
  for (const sector of sectorsIn(content)) sector.means.push(...Array.from({ length: count }, (_, n) => (sector.means.some(Boolean) ? mean(n, sector) : null)));
};

/** A stand-in for the ECharts module whose first *fails* loads reject; it keeps every chart made with its options and handlers. */
export function fakeCharts(fails = 0) {
  const made = [];
  const module = {
    /** A chart on *box* that records its options, the actions dispatched to it, and its event handlers. */
    init(box) {
      const chart = {
        box, sizeAtInit: [box.style.width, box.style.height], options: [], merges: [], actions: [], handlers: {}, disposed: false,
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
export function page(charts = fakeCharts()) {
  const { document, window, HTMLElement } = parseHTML("<!doctype html><html><body><main></main></body></html>");
  HTMLElement.prototype.focus = function () { if (this.matches("button, a[href], input, select, textarea, [tabindex]")) this.ownerDocument.activeElement = this; };
  window.getComputedStyle = () => ({ getPropertyValue: name => `var(${name})` });
  const root = document.querySelector("main");
  const view = mountPage(root, () => {}, { loadCharts: charts.load });
  return { root, document, window, view, charts };
}

/** Let a pending chart load finish. */
export const settle = () => new Promise(resolve => setTimeout(resolve, 0));
/** The Analysis section. */
export const section = root => root.querySelector(".analysisSection");
/** The chips of the shown axis, All first. */
export const termChips = root => [...section(root).querySelectorAll(".pairChips:not(.axisSwitch) .pairChip")];
/** Each term chip's text, in order. */
export const chips = root => termChips(root).map(chip => chip.textContent);
/** The chip whose text starts with *text*. */
export const chip = (root, text) => termChips(root).find(node => node.textContent.startsWith(text));
/** The switch button reading *name*, Domain or Capability. */
export const axisButton = (root, name) => [...section(root).querySelectorAll(".axisSwitch .pairChip")].find(node => node.textContent === name);
/** The cell text of each body row of the table labelled *label*. */
export const rows = (root, label) => [...root.querySelector(`table[aria-label="${label}"]`).querySelectorAll("tbody tr")]
  .map(row => [...row.querySelectorAll("th, td")].map(cell => cell.textContent));
/** The chart of the two whose series is *type*. */
export const chartOf = (charts, type) => charts.made.find(made => made.last?.series[0].type === type);
/** Whether a pie slice carries the picked outline, drawn as its own style so no chart toggle can clear it. */
export const outlined = slice => slice.itemStyle.borderColor === "var(--fg)" && slice.selected === undefined;
/** The keys of the ring's outlined slices: the picked term. */
export const outlinedSlices = charts => chartOf(charts, "pie").last.series[0].data.filter(outlined).map(slice => slice.key);
/** The pressed term chip's text. */
export const pressedChip = root => termChips(root).find(node => node.getAttribute("aria-pressed") === "true")?.textContent;
/** Pick the biggest term, the chip after All, as a test of a term's bars does; an axis with no scored term has none to pick. */
export const biggest = root => termChips(root)[1]?.click();
/** The Analysis row's width at a 390, 1024 and 1440px wide page, as Chrome lays the page out. */
export const ROW = { 390: 316, 1024: 880, 1440: 1254 };
/** WCAG contrast of two hex colours. */
export const contrast = (a, b) => {
  /** A hex colour's relative luminance. */
  const lum = hex => [1, 3, 5].map(at => parseInt(hex.slice(at, at + 2), 16) / 255)
    .map(c => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4)).reduce((sum, c, i) => sum + c * [0.2126, 0.7152, 0.0722][i], 0);
  const [hi, lo] = [lum(a), lum(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
};
