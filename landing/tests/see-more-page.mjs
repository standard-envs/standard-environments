// See more's test page: stored parts scaled per model group, a stand-in chart module, and the queries its tests read.
import { readFileSync } from "node:fs";
import { parseHTML } from "linkedom";
import { mountPage } from "../src/lib/public-benchmark/render.ts";

/** Every resize watch made, so a test can report a resize to all of them. */
export const watches = [];
/** A stand-in for the browser's ResizeObserver that only records each watch's callback. */
globalThis.ResizeObserver = class {
  /** Keep *callback* for `resizeAll`. */
  constructor(callback) { watches.push(callback); }
  /** Keep nothing; `resizeAll` reports a resize to every watch. */
  observe() {}
};
/** Report a resize to every watch made since the *from*th, as a browser does when a box changes size. */
export const resizeAll = (from = 0) => { for (const callback of watches.slice(from)) callback([]); };
/** Node has no frames, so a deferred callback runs at once. */
globalThis.requestAnimationFrame = /** Run *callback* now. */ callback => { callback(0); return 0; };

/** A stored document read from this folder's fixtures. */
export const fixture = name => JSON.parse(readFileSync(new URL(`./fixtures/${name}`, import.meta.url), "utf8"));
/** The `analysis` part a real build wrote. */
export const analysisContent = () => fixture("public-analysis-part.json");

/** The page's parts with a leaderboard row per analysis model, each a copy of the stored row with *figures*(index) over it,
 *  and a `measures` row per model, the stored one's medians and round totals times index + 1 with *measured*(index) over it. */
export function listing(figures = () => ({}), content = analysisContent(), measured = () => ({})) {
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
export function fakeCharts(breaks = []) {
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
export function page({ breaks = [], failedLoads = 0 } = {}) {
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
  const view = mountPage(root, /** Ignore the runs parts asked for. */ () => {}, { loadCharts: charts.load, loadMore,
    showByTask: /** Keep each measure By task asks for. */ measure => more.asks.push(measure) });
  return { root, view, charts, more, document, window };
}

/** Let pending loads finish. */
export const settle = () => new Promise(resolve => setTimeout(resolve, 0));
/** The Analysis section. */
export const section = root => root.querySelector(".analysisSection");
/** The "See more" button. */
export const moreButton = root => section(root).querySelector(".moreButton");
/** The opened tile titled *title*. */
export const tile = (root, title) => [...section(root).querySelectorAll(".moreTile")].find(node => node.querySelector("h3")?.firstChild?.textContent === title);
/** The bar chart drawn into *box*. */
export const chartIn = (charts, box) => charts.made.find(made => made.box === box);
/** The See more tiles' titles, in page order. */
export const TITLES = ["Per round", "Ranked", "Median wall time per trial", "Score per $100"];
/** By task, hidden until its measure's part arrives. */
export const BY_TASK = "By task";
/** The bar chart of the tile titled *title*. */
export const barsOf = (root, charts, title) => chartIn(charts, tile(root, title).querySelector(".barChart"));
/** The Per round chart. */
export const perRound = (root, charts) => barsOf(root, charts, "Per round");
/** The Score per $100 chart. */
export const scoreBars = (root, charts) => barsOf(root, charts, "Score per $100");
/** The tile's own bar chart, the mean scores. */
export const tileBars = (root, charts) => chartIn(charts, section(root).querySelector(".analysisTile .barChart"));
/** The switch button reading *text* in the tile titled *title*. */
export const measure = (root, text, title = "Per round") => [...tile(root, title).querySelectorAll(".pairChip")].find(node => node.textContent === text);
/** Each bar's value in *data*. */
export const values = data => data.map(/** *bar*'s value. */ bar => bar.value);

/** Open "See more" on a page drawn from *parts*, made with *options* as `page` takes them. */
export async function opened(parts = listing(), options = {}) {
  const drawn = page(options);
  drawn.view.setParts(parts, true);
  await settle();
  moreButton(drawn.root).click();
  await settle();
  await settle();
  return drawn;
}
/** Ranked's buttons in the app card's order, each with the measures part's key it reads. */
export const RANKED_KEYS = [
  ["Input tokens", "input_tokens"], ["Output tokens", "output_tokens"], ["Cached tokens", "cached_tokens"], ["Reasoning tokens", "reasoning_tokens"],
  ["Cost", "cost_usd"],
];
/** The stored measures row's median of *key*. */
export const storedMedian = key => fixture("public-measures-row.json").measures.find(/** Whether *each* is *key*. */ each => each.key === key).median;

/** The measures rows' group keys, last row first, as a `bytask` part may order them. */
export const GROUPS = Array.from({ length: 10 }, /** The key of row 9 - *index*. */ (_, index) => `g${9 - index}`);
/** A `bytask` part as the build writes it, tasks in org-then-name order; each task's *mean*(row) and *n*(row) give the
 *  measures row's figures, laid out in the part's own group order. */
export function byTaskPart(tasks) {
  const row = /** The measures row *key* names. */ key => Number(key.slice(1));
  return {
    groups: GROUPS,
    tasks: tasks.map(/** *task* in the part's shape. */ ({ org, name, mean, n = () => 3 }) => ({
      org, name, means: GROUPS.map(/** Row *key*'s mean. */ key => mean(row(key))), n: GROUPS.map(/** Row *key*'s count. */ key => n(row(key))),
    })),
  };
}
