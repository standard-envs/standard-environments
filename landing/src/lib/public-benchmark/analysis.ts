// The Analysis section of one benchmark's results, drawn from the listing's `analysis` part: its tasks by domain as a pie,
// and each model's mean score on one capability of the picked domain as bars. Every value goes in as text or escaped markup.
import { watchFrame } from "../data-table.ts";
import { button, el, redraw } from "./dom.ts";

interface AnalysisTerm { label: string; definition: string; }
interface AnalysisMean { mean: number; scored: number; }
interface AnalysisPair { domain: string; capability: string; tasks: number; means: (AnalysisMean | null)[]; }
interface AnalysisModel { model: string; harness: string; reasoning: string; unfinished: boolean; }
// The worker's `PublicAnalysis` writes this part and the tests' fixture is one it built, so this shape is the stored one.
/** The `analysis` part as `PublicAnalysis` in `public_benchmark_schemas.py` writes it; `means[i]` belongs to `models[i]`. */
export interface PublicAnalysis {
  terms: { domain: Record<string, AnalysisTerm>; capability: Record<string, AnalysisTerm> };
  domains: { key: string; tasks: number }[];
  unlabelled: number;
  pairs: AnalysisPair[];
  models: AnalysisModel[];
}

/** The calls the section makes on a live chart. */
interface Chart {
  /** Draw *option*, merged into the last one or, with *notMerge*, in its place. */
  setOption(option: object, notMerge?: boolean): void;
  /** Highlight or downplay a slice, as a hover would. */
  dispatchAction(action: object): void;
  /** Fit the chart to its box. */
  resize(): void;
  /** Free the chart and its canvas. */
  dispose(): void;
  /** Call *handler* on the series mouse event *event*. */
  on(event: "click" | "mouseover" | "mouseout", handler: (point: unknown) => void): void;
}
/** The slice index ECharts puts on a series mouse event, whose handler arguments it types as `unknown`. */
const sliceOf = (point: unknown): number => (point as { dataIndex: number }).dataIndex;

/** What `analysis-charts.ts` exports: ECharts' `init`, with only the pie, bar and hover card registered. */
export interface ChartModule { init(box: HTMLElement): Chart; }
/** Loads the chart module once the section nears the screen. */
export type ChartLoader = () => Promise<ChartModule>;
/** The page's loader: `analysis-charts.ts` as its own chunk, fetched on first call. */
export const loadECharts: ChartLoader = () => import("./analysis-charts.ts");

// A copy, as the favicon copies the brand mark: `landing/` builds and deploys alone with no shared package, and a change
// to `board-theme.ts` runs landing's tests (`NODE_PACKAGE_INPUTS`), where the hue test fails on any drift.
/** The app's sector hues (`SECTOR_HUES` in `web/src/components/analyze-board/board-theme.ts`), checked as neighbours in this
 *  order; they colour the first eight slices and bar rows. */
const SECTOR_HUES = {
  light: ["#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4", "#008300", "#6250d6", "#e34948"],
  dark: ["#3987e5", "#d95926", "#199e70", "#c98500", "#d55181", "#008300", "#9085e9", "#e66767"],
};
/** A second lightness step of each sector hue, for slices and bar rows nine to sixteen: each holds 3:1 against the tile and, by the dataviz
 *  validator, sits at least ΔE 15 (OKLab ×100) from its own hue, and 9.6 under simulated colour blindness, in each theme. */
const SECOND_STEPS = {
  light: ["#184276", "#812c04", "#006745", "#956a25", "#b10463", "#005200", "#8d85ff", "#ac011a"],
  dark: ["#92c1fd", "#feb094", "#20f3ad", "#8a5d17", "#fc8caf", "#3cc637", "#6a49de", "#a24c4b"],
};
/** The order the second steps take slots nine to sixteen, so neighbouring slices on a ring of up to twelve, the taxonomy's
 *  domain count, stay at least ΔE 15 apart, and 8.4 under simulated colour blindness, in each theme. */
const STEP_ORDER = [0, 1, 3, 4, 2, 5, 6, 7];
/** The sector hues under 3:1 against the tile, by place; a bar in one is outlined in its second step, which holds 3:1. */
const FAINT_HUES = { light: [2, 3, 4], dark: [] as number[] };
/** The px each bar's slot needs so its two slanted label lines clear the next; a layout size that limits no data, so a
 *  tile narrower than the slots scrolls the plot sideways inside its frame. */
const BAR_SLOT = 48;

/** A pair's key in the chips and the pick. */
const pairKey = (pair: { domain: string; capability: string }) => `${pair.domain}|${pair.capability}`;
/** *count* tasks in words. */
const tasksText = (count: number) => `${count} ${count === 1 ? "task" : "tasks"}`;
/** A share as the app shows one: one place under 10%, none above. */
const percent = (share: number) => (share === 0 ? "0%" : `${(share * 100).toFixed(share < 0.1 ? 1 : 0)}%`);
const ESCAPES: Record<string, string> = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
/** *text* safe inside a hover card's markup. */
const esc = (text: string) => text.replace(/[&<>"']/g, ch => ESCAPES[ch]);
/** *text* as an ECharts rich-text span in *style*: rich text has no escape, so a brace shows full-width and a line break as a space. */
const span = (style: string, text: string) =>
  `{${style}|${text.replaceAll("{", "\uFF5B").replaceAll("}", "\uFF5D").replaceAll("\n", " ")}}`;
/** One bar's point: the model's mean on the pair, with its name, harness, reasoning and scored tasks. */
interface Bar {
  value: number; model: string; harness: string; reasoning: string; scored: number;
  label?: { position: string }; itemStyle: ReturnType<typeof barFill> & { borderRadius: number[] };
}

/** The page's colours and type, read from its tokens so the charts follow the theme. */
function tokens(section: HTMLElement) {
  const style = section.ownerDocument.defaultView!.getComputedStyle(section);
  /** One token's value. */
  const token = (name: string) => style.getPropertyValue(name).trim();
  const theme = section.ownerDocument.documentElement.dataset.theme === "dark" ? "dark" : "light";
  return {
    fg: token("--fg"), muted: token("--muted"), rule: token("--rule"), raised: token("--raised"), grid: token("--grid"),
    font: token("font-family"),
    hues: SECTOR_HUES[theme], steps: SECOND_STEPS[theme], faint: FAINT_HUES[theme],
  };
}
type Tokens = ReturnType<typeof tokens>;

/** The solid colour of slot *index* among sixteen: a sector hue, then a second step in `STEP_ORDER`, starting over at the
 *  seventeenth. The ring takes it for every slice, so no slice is striped or shares a fill with another of the sixteen. */
const solid = (index: number, t: Tokens) => {
  const slot = index % (2 * t.hues.length);
  return slot < t.hues.length ? t.hues[slot] : t.steps[STEP_ORDER[slot - t.hues.length]];
};
/** A bar row's fill in slot *index*: the sixteen solids, then a sector hue under a stripe; a faint hue's bar takes an outline
 *  in its own second step, so every bar's edge holds 3:1 against the tile. */
const barFill = (index: number, t: Tokens) => {
  const hue = index % t.hues.length;
  if (index >= t.hues.length && index < 2 * t.hues.length) return { color: solid(index, t) };
  return {
    color: t.hues[hue],
    ...(index >= 2 * t.hues.length ? { decal: { symbol: "rect", symbolSize: 1, dashArrayX: [1, 0], dashArrayY: [3, 5], rotation: Math.PI / 4, color: t.raised } } : {}),
    ...(t.faint.includes(hue) ? { borderColor: t.steps[hue], borderWidth: 2 } : {}),
  };
};
/** A row's identity: its model, harness and reasoning. */
const rowKey = (row: { model: string; harness: string; reasoning: string }) => [row.model, row.harness, row.reasoning].join("\u0000");
/** Each row's colour slot by its place in `models`, from its identity's place among the part's rows sorted, so a rank or a
 *  pick never moves it; rows with one identity, as two providers of one model have, take the next slots in `models` order. */
// A row joining or leaving the part can shift the slots that sort after it. Distinct colours for every row need slots
// from the current rows, since a slot hashed from the identity alone can collide and give two rows one colour.
const rowSlots = (analysis: PublicAnalysis) => new Map(analysis.models
  .map((row, index) => ({ key: rowKey(row), index }))
  .sort((a, b) => (a.key < b.key ? -1 : a.key > b.key ? 1 : a.index - b.index))
  .map(({ index }, slot) => [index, slot]));

/** A hover card's frame in the page's raised panel. */
function tipFrame(t: Tokens) {
  return {
    confine: true, backgroundColor: t.raised, borderColor: t.rule, borderWidth: 1, padding: [10, 12], className: "chartTip",
    textStyle: { color: t.fg, fontFamily: t.font, fontSize: 13 },
    extraCssText: "max-width: min(280px, 80vw); border-radius: 8px; box-shadow: 0 6px 20px rgb(10 26 44 / 14%);",
  };
}

/** A hover card: a title, a line of muted text, and its figures. */
const card = (title: string, text: string, figures: string) =>
  `<strong class="tipTitle">${esc(title)}</strong><span class="tipText">${esc(text)}</span><span class="tipFigures">${esc(figures)}</span>`;

/** Whether the reader asked for less motion. */
const stillMotion = (doc: Document) => doc.defaultView?.matchMedia?.("(prefers-reduced-motion: reduce)").matches === true;

/** A term's label on *axis*; the writer words every key it lists. */
const labelOf = (analysis: PublicAnalysis, axis: "domain" | "capability", key: string) => analysis.terms[axis][key].label;
/** A pair's name: its domain and capability labels. */
const pairName = (analysis: PublicAnalysis, pair: AnalysisPair) => `${labelOf(analysis, "domain", pair.domain)} · ${labelOf(analysis, "capability", pair.capability)}`;
/** Each model with an entry on *pair*, best mean first; a model with no entry has no bar. */
const scores = (analysis: PublicAnalysis, pair: AnalysisPair) => analysis.models
  .flatMap((model, index) => (pair.means[index] ? [{ ...model, ...pair.means[index]!, index }] : []))
  .sort((a, b) => b.mean - a.mean);

/** *pair*'s scores as a table in *doc*: the bars' text for a screen reader, and shown in their place when the charts fail. */
function scoreRows(doc: Document, analysis: PublicAnalysis, pair: AnalysisPair): HTMLTableElement {
  const table = el(doc, "table", "",
    el(doc, "thead", "", el(doc, "tr", "", ...["Model", "Mean score", "Scored tasks"].map(text => el(doc, "th", "", text)))),
    el(doc, "tbody", "", ...scores(analysis, pair).map(row => {
      const head = el(doc, "th", "", row.model, el(doc, "span", "", `${row.harness} · ${row.reasoning}`));
      head.setAttribute("scope", "row");
      return el(doc, "tr", "", head, el(doc, "td", "", row.mean.toFixed(2)), el(doc, "td", "", `${row.scored} of ${pair.tasks}`));
    })));
  table.setAttribute("aria-label", `Mean score by model on ${pairName(analysis, pair)}`);
  return table;
}

/** The pie: one slice per domain sized by its tasks, the domain *pick* outlined; the card beside it names the domain. */
function pieOption(analysis: PublicAnalysis, t: Tokens, pick: string, animate: boolean) {
  const data = analysis.domains.map((domain, index) => {
    // The pick is drawn as the slice's own outline, since ECharts' select mode would toggle it again on the same click.
    const outline = domain.key === pick ? { borderColor: t.fg, borderWidth: 3 } : {};
    return { name: labelOf(analysis, "domain", domain.key), value: domain.tasks, key: domain.key, itemStyle: { color: solid(index, t), ...outline } };
  });
  return {
    animation: animate,
    tooltip: { show: false },
    series: [{
      type: "pie", id: "domains", radius: ["56%", "88%"], center: ["50%", "50%"], startAngle: 90, label: { show: false }, labelLine: { show: false },
      itemStyle: { borderColor: t.raised, borderWidth: 2 }, emphasis: { scale: true, scaleSize: 5 }, data,
    }],
  };
}

/** The bars, upright and best first from the left: one per model with an entry on *pair* in its row's own fill, its
 *  mean above it (below a negative one) and its model, harness and reasoning slanted beneath. */
function barOption(analysis: PublicAnalysis, pair: AnalysisPair, t: Tokens, animate: boolean) {
  const rows = scores(analysis, pair);
  const slots = rowSlots(analysis);
  const bounded = rows.every(row => row.mean >= 0 && row.mean <= 1);
  return {
    animation: animate,
    grid: { left: 8, right: 8, top: 26, bottom: 0, containLabel: true },
    xAxis: {
      type: "category", data: rows.map((_, index) => String(index)), axisTick: { show: false }, axisLine: { onZero: false, lineStyle: { color: t.rule } },
      // 190px is a layout size that limits no data: a cut label keeps its full name in the hover card and the score table.
      axisLabel: {
        interval: 0, rotate: 60, width: 190, overflow: "truncate", lineHeight: 13, margin: 10,
        formatter: (_value: string, index: number) =>
          [span("name", rows[index].model), span("meta", `${rows[index].harness} · ${rows[index].reasoning}`)].join("\n"),
        rich: {
          name: { color: t.fg, fontFamily: t.font, fontSize: 12, fontWeight: 600, align: "right" },
          meta: { color: t.muted, fontFamily: t.font, fontSize: 10.5, align: "right" },
        },
      },
    },
    yAxis: {
      // A 0 to 1 score keeps its axis from 0 to 1 with a gridline every 0.25. Any other score leaves both ends to the
      // chart, whose axis still holds 0, so a negative bar stays on the plot.
      type: "value", min: bounded ? 0 : undefined, max: bounded ? 1 : undefined, interval: bounded ? 0.25 : undefined,
      axisLabel: { show: false }, axisLine: { show: false }, axisTick: { show: false },
      splitLine: { lineStyle: { color: t.grid, type: "dotted" } },
    },
    tooltip: {
      ...tipFrame(t), trigger: "item",
      formatter: (point: { data: Bar }) => card(point.data.model, `${point.data.harness} · ${point.data.reasoning}`,
        `Mean score ${point.data.value.toFixed(2)} · ${point.data.scored} of ${tasksText(pair.tasks)} scored`),
    },
    series: [{
      // 34px is a layout size that limits no data: a bar's height carries its score at any width (Code rule 12 is for data caps).
      type: "bar", id: "means", barMaxWidth: 34, barCategoryGap: "30%",
      label: { show: true, position: "top", distance: 4, color: t.fg, fontFamily: t.font, fontSize: 12, fontWeight: 600, formatter: (point: { value: number }) => point.value.toFixed(2) },
      data: rows.map((row): Bar => ({
        value: row.mean, model: row.model, harness: row.harness, reasoning: row.reasoning, scored: row.scored,
        itemStyle: { ...barFill(slots.get(row.index)!, t), borderRadius: row.mean < 0 ? [0, 0, 3, 3] : [3, 3, 0, 0] },
        ...(row.mean < 0 ? { label: { position: "bottom" } } : {}),
      })),
    }],
  };
}


/** The section, hidden until an `analysis` part arrives, with `set` taking each new one. */
export function mountAnalysis(doc: Document, loadCharts: ChartLoader) {
  let data: PublicAnalysis | null = null;
  let chosen: string | null = null;
  let picked: string | null = null;
  let hovered: string | null = null;
  let shown: string | null = null;
  let charts: { pie: Chart; bar: Chart } | null = null;
  let asked = false;
  let loaded = false;
  let failed = false;

  const total = el(doc, "strong", "");
  const pieBox = el(doc, "div", "pieChart");
  const pieFrame = el(doc, "div", "pieFrame", pieBox, el(doc, "div", "pieTotal", total, el(doc, "span", "", "labelled tasks")));
  pieFrame.setAttribute("aria-hidden", "true");
  // The card's classes are its own: the benchmark list's cards style `cardTitle` for their name and chip.
  const cardTitle = el(doc, "strong", "domainTitle");
  const cardText = el(doc, "span", "domainText");
  const cardFigures = el(doc, "span", "domainFigures");
  // The domain table carries the same words for a screen reader, so the card is hidden from screen readers.
  const domainCard = el(doc, "div", "domainCard", cardTitle, cardText, cardFigures);
  domainCard.setAttribute("aria-hidden", "true");
  const domainTable = el(doc, "div", "domainTableWrap");
  const barTitle = el(doc, "h3", "");
  const chips = el(doc, "div", "pairChips");
  chips.setAttribute("role", "group");
  const noPairs = el(doc, "div", "");
  const barBox = el(doc, "div", "barChart");
  barBox.setAttribute("aria-hidden", "true");
  // The frame scrolls the bars sideways when the tile is narrower than their slots, so the page never does.
  const barFrame = el(doc, "div", "barFrame", barBox);
  // The block, not the table, carries `srOnly`: a table ignores the 1px clip and would widen a phone's page.
  const scoreTable = el(doc, "div", "srOnly");
  const section = el(doc, "section", "analysisSection",
    el(doc, "h2", "", "Analysis"),
    el(doc, "div", "analysisTiles",
      el(doc, "div", "analysisTile pieTile", el(doc, "h3", "", "Tasks by domain"),
        el(doc, "div", "pieLayout", el(doc, "div", "pieSide", pieFrame, domainCard), domainTable)),
      el(doc, "div", "analysisTile barTile", barTitle, chips, noPairs, barFrame, scoreTable)));
  section.hidden = true;

  /** The picked domain: the reader's, else the one with the most tasks; a rebuild that drops the reader's falls back to that. */
  const domainOf = (analysis: PublicAnalysis) => analysis.domains.find(domain => domain.key === chosen)
    ?? analysis.domains.reduce((best, domain) => (domain.tasks > best.tasks ? domain : best));
  /** The picked pair among *listed*: the reader's, else the first. */
  // One pick serves every domain: a newly picked domain starts on its first chip, so a domain left and come back to does too.
  const pairOf = (listed: AnalysisPair[]) => listed.find(pair => pairKey(pair) === picked) ?? listed[0];

  /** Pick the domain *key*: its button pressed, its slice outlined, its pairs in the bar tile. */
  const choose = (key: string) => { chosen = key; render(); };
  /** Fill the card with the hovered or focused domain, else the picked one. */
  function fillCard(analysis: PublicAnalysis): void {
    const sum = analysis.domains.reduce((count, domain) => count + domain.tasks, 0);
    const domain = analysis.domains.find(each => each.key === hovered) ?? domainOf(analysis);
    const term = analysis.terms.domain[domain.key];
    cardTitle.textContent = term.label;
    cardText.textContent = term.definition;
    cardFigures.textContent = `${tasksText(domain.tasks)} · ${percent(sum ? domain.tasks / sum : 0)}`;
  }
  /** Show domain *index* in the card while it is hovered or focused, or go back to the picked one; kept by key across updates. */
  const hover = (index: number | null) => {
    hovered = index === null || !data ? null : data.domains[index].key;
    if (data) fillCard(data);
  };
  // The pointer and keyboard focus are tracked apart and by domain key, so leaving a button that still has focus
  // keeps it lit, and a domain an update removed lets go of either.
  let pointed: string | null = null;
  let focused: string | null = null;
  let lit: number | null = null;
  /** Highlight the pointed domain's slice, else the focused one's, at its index in the current part; return that index. */
  function mark(): number | null {
    const domains = data?.domains ?? [];
    if (!domains.some(each => each.key === pointed)) pointed = null;
    if (!domains.some(each => each.key === focused)) focused = null;
    const key = pointed ?? focused;
    const next = key === null ? null : domains.findIndex(each => each.key === key);
    if (lit !== null && lit !== next) charts?.pie.dispatchAction({ type: "downplay", seriesIndex: 0, dataIndex: lit });
    if (next !== null) charts?.pie.dispatchAction({ type: "highlight", seriesIndex: 0, dataIndex: next });
    lit = next;
    return next;
  }
  /** Light the pointed domain, else the focused one: its slice highlighted and its card shown; with neither, the pick. */
  const light = () => hover(mark());

  /** The domain table, the visible key to the pie's colours and its text for a screen reader; a domain's button picks it. */
  function domainRows(analysis: PublicAnalysis, t: Tokens, sum: number, pick: string): HTMLTableElement {
    const body = analysis.domains.map((domain, index) => {
      const term = analysis.terms.domain[domain.key];
      const swatch = el(doc, "i", "swatch");
      swatch.style.setProperty("--swatch", solid(index, t));
      const control = button(doc, "domainButton", "", () => choose(domain.key));
      control.append(swatch, term.label);
      control.setAttribute("aria-pressed", String(domain.key === pick));
      control.dataset.focus = `domain:${domain.key}`;
      control.addEventListener("focus", () => { focused = domain.key; light(); });
      control.addEventListener("blur", () => { if (focused === domain.key) focused = null; light(); });
      control.addEventListener("mouseenter", () => { pointed = domain.key; light(); });
      control.addEventListener("mouseleave", () => { if (pointed === domain.key) pointed = null; light(); });
      const head = el(doc, "th", "", control, el(doc, "span", "srOnly", term.definition));
      head.setAttribute("scope", "row");
      return el(doc, "tr", "", head, el(doc, "td", "num", String(domain.tasks)), el(doc, "td", "num", percent(sum ? domain.tasks / sum : 0)));
    });
    const table = el(doc, "table", "domainTable", el(doc, "thead", "", el(doc, "tr", "", ...["Domain", "Tasks", "Share"].map(text => {
      const cell = el(doc, "th", text === "Domain" ? "" : "num", text);
      cell.setAttribute("scope", "col");
      return cell;
    }))), el(doc, "tbody", "", ...body));
    table.setAttribute("aria-label", "Tasks by domain");
    return table;
  }

  /** Draw the section from the current part: its tables, card and chips now, its charts once they have loaded. */
  function render(): void {
    if (!data) return;
    const analysis = data;
    const t = tokens(section);
    const sum = analysis.domains.reduce((count, domain) => count + domain.tasks, 0);
    const domain = domainOf(analysis);
    const label = labelOf(analysis, "domain", domain.key);
    const listed = analysis.pairs.filter(pair => pair.domain === domain.key);
    const pair = pairOf(listed);
    // What is on screen becomes the pick, so an update that reorders or resizes domains leaves it in place.
    chosen = domain.key;
    picked = pair ? pairKey(pair) : picked;
    const scored = pair ? scores(analysis, pair).length > 0 : false;
    total.textContent = String(sum);
    redraw(domainTable, domainRows(analysis, t, sum, domain.key));
    fillCard(analysis);
    barTitle.textContent = `Scores in ${label}`;
    chips.setAttribute("aria-label", `Capabilities in ${label}`);
    redraw(chips, ...listed.map(each => {
      const chip = button(doc, "pairChip", `${labelOf(analysis, "capability", each.capability)} · ${tasksText(each.tasks)}`, () => { picked = pairKey(each); render(); });
      chip.setAttribute("aria-pressed", String(each === pair));
      chip.dataset.focus = `pair:${pairKey(each)}`;
      return chip;
    }));
    const empty = !pair ? `No capability in ${label} has enough tasks to score, so there are no scores to show.`
      : !scored ? `No model has a score on ${labelOf(analysis, "capability", pair.capability)} in ${label} yet.` : null;
    noPairs.replaceChildren(...(empty ? [el(doc, "p", "noPairs", empty)] : []));
    // Charts that cannot load or start leave the scores as a visible table and the pie's empty ring hidden.
    pieFrame.hidden = failed;
    barBox.hidden = !scored || failed;
    barFrame.hidden = barBox.hidden;
    scoreTable.className = failed ? "scoreTable" : "srOnly";
    scoreTable.replaceChildren(...(pair && scored ? [scoreRows(doc, analysis, pair)] : []));
    if (!charts) return;
    charts.pie.setOption(pieOption(analysis, t, domain.key, !stillMotion(doc)));
    // An update can move the lit domain to another slice, so its highlight follows the key, not the old index.
    mark();
    if (pair && scored) drawBar(analysis, pair, t);
  }

  /** Size the bar chart to its frame's width, or to a slot per bar when that is wider, and draw *pair*'s bars in it. */
  function drawBar(analysis: PublicAnalysis, pair: AnalysisPair, t: Tokens): void {
    const needed = scores(analysis, pair).length * BAR_SLOT;
    // A hidden frame reads 0 wide here, but watchFrame observes it, so its first layout as visible fires a resize and fit()
    // redraws at the real width.
    barBox.style.width = `${Math.max(barFrame.clientWidth, needed)}px`;
    // A frame that scrolls takes keyboard focus so its arrows scroll it, and a focus stop needs a name. The chart inside
    // stays hidden from screen readers because the scores table, named the same, already reads them every score.
    if (needed > barFrame.clientWidth) {
      barFrame.tabIndex = 0;
      barFrame.setAttribute("role", "group");
      barFrame.setAttribute("aria-label", `Mean score by model on ${pairName(analysis, pair)}`);
    } else {
      for (const name of ["tabindex", "role", "aria-label"]) barFrame.removeAttribute(name);
    }
    charts!.bar.resize();
    charts!.bar.setOption(barOption(analysis, pair, t, !stillMotion(doc)), true);
  }

  /** Fit both charts to their boxes; the bars are drawn again, since their width and the frame's scrolling follow the frame's width. */
  function fit(): void {
    if (!charts || !data) return;
    charts.pie.resize();
    const pair = pairOf(data.pairs.filter(each => each.domain === domainOf(data!).key));
    if (pair && scores(data, pair).length) drawBar(data, pair, tokens(section));
  }

  /** Load the chart module and draw the charts into the section, once. */
  async function startCharts(): Promise<void> {
    const echarts = await loadCharts();
    loaded = true;
    const pie = echarts.init(pieBox);
    let bar: Chart;
    try {
      bar = echarts.init(barBox);
    } catch (error) {
      pie.dispose();
      throw error;
    }
    charts = { pie, bar };
    charts.pie.on("click", point => { if (data) choose(data.domains[sliceOf(point)].key); });
    charts.pie.on("mouseover", point => hover(sliceOf(point)));
    charts.pie.on("mouseout", () => hover(null));
    watchFrame(fit, pieBox, barFrame);
    failed = false;
    render();
  }

  /** Start the charts, reporting a failure and showing the scores as a table; a module that never loaded is asked for again on the next change. */
  async function drawCharts(): Promise<void> {
    try {
      await startCharts();
    } catch (error) {
      console.error("The Analysis charts cannot load or draw", error);
      charts?.pie.dispose();
      charts?.bar.dispose();
      charts = null;
      failed = true;
      if (!loaded) asked = false;
      render();
    }
  }

  /** Start the charts once the section nears the screen; with no IntersectionObserver, at once. */
  function askCharts(): void {
    if (asked) return;
    asked = true;
    if (typeof IntersectionObserver === "undefined") return void drawCharts();
    const near = new IntersectionObserver(entries => {
      if (!entries.some(entry => entry.isIntersecting)) return;
      near.disconnect();
      void drawCharts();
    }, { rootMargin: "300px 0px" });
    near.observe(section);
  }

  // This redraw needs no catch or disconnect: `render` returns at once while no drawable part is held,
  // and the page mounts once per document.
  new doc.defaultView!.MutationObserver(() => render())
    .observe(doc.documentElement, { attributes: true, attributeFilter: ["data-theme"] });

  return {
    section,
    /** Take the listing's `analysis` part, or none; a part the section cannot draw hides it and leaves the rest of the page drawn. */
    set(part: PublicAnalysis | null): void {
      // Zero may hand over a fresh copy of an unchanged part, so its text, not its identity, tells whether to
      // redraw and ask again; the part is a few KB.
      const text = JSON.stringify(part);
      if (text !== shown) {
        shown = text;
        try {
          // A part whose tasks all lack a domain label has no slice to draw, so the section stays absent.
          data = part && part.domains.length > 0 ? part : null;
          render();
        } catch (error) {
          console.error("The Analysis section cannot draw this part", error);
          data = null;
        }
        // A part that goes keeps the charts and their resize watch rather than disposing them: `fit` and `render` return
        // at once while no part is held, a part that returns redraws into the same charts with `setOption`, and the
        // page mounts once per document, so the two charts and one observer never multiply.
        section.hidden = !data;
        if (data) askCharts();
      }
    },
  };
}
