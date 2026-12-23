import { BarChart, CustomChart, HeatmapChart, LineChart, PieChart, ScatterChart } from "echarts/charts";
import { AriaComponent, DataZoomComponent, GridComponent, LegendComponent, MarkLineComponent, TooltipComponent, VisualMapComponent } from "echarts/components";
import * as echarts from "echarts/core";
import { LabelLayout } from "echarts/features";
import { SVGRenderer } from "echarts/renderers";
import { beforeEach, expect, it, vi } from "vitest";
import { boardSchema } from "@/data/analyze-board";
import { CARDS } from "./board-cards";
import { buildModel } from "./board-model";
import { PALETTE } from "./board-theme";
import { narrowed, rowFit, sectorPie, type Built, type View } from "./chart-primitives";
import stored from "./fixtures/stored-board.json";

echarts.use([BarChart, CustomChart, HeatmapChart, LineChart, PieChart, ScatterChart, AriaComponent, DataZoomComponent, GridComponent, LegendComponent,
  MarkLineComponent, TooltipComponent, VisualMapComponent, LabelLayout, SVGRenderer]);

const T = { ink: "#000", muted: "#666", rule: "#ccc", panel: "#fff", bg: "#fff", grey: "#999", dot: "#333", font: "sans-serif", mono: "Menlo" };
/** A phone card's chart and a desktop half card's, in pixels, as measured on 2026-12-22. */
const PHONE = 324, DESKTOP = 662;
/** Sixteen model groups named as RandomBench's are. */
const MODELS = ["fable-5-2", "neon-4", "sol-6-2", "opus-5-5", "astra-6-2", "argon-4", "flash-3-8", "astra-6", "sol-6-1", "grok-4-7",
  "hydrogen-4", "sonnet-5-5", "carbon-4", "terra-6-1", "haiku-5-5", "luna-6"];
const TASKS = stored.tasks.slice(0, 3).map((t) => t.task);

/** The stored board with sixteen groups holding every figure the row charts draw, the first *lineup* of them in the lineup;
    *without* drops one group's metric, as a run group that never recorded it has none. */
function view(lineup = 16, without?: { config: number; key: string }): View {
  const reward = stored.configs.find((c) => c.key === "reward")!;
  /** *fn* of every group, by its place and key. */
  const each = <X,>(fn: (i: number, id: string) => X) => MODELS.map((_, i) => fn(i, `g${i}`));
  /** *fn* of every group, keyed by group. */
  const byId = <X,>(fn: (i: number) => X) => Object.fromEntries(each((i, id) => [id, fn(i)]));
  /** A stored config row of *key* for every group, holding *value*. */
  const rows = (key: string, value: (i: number) => number) => each((i, id) => ({ ...reward, key, config: id, n: 3, mean: value(i), median: value(i), value: value(i) }));
  const configs = [
    ...rows("reward", (i) => 0.7 - i / 100), ...rows("setup_seconds", () => 40), ...rows("agent_setup_seconds", () => 20),
    ...rows("agent_execution_seconds", (i) => 600 - i * 20), ...rows("verifier_seconds", () => 110), ...rows("wall_seconds", (i) => 660 - i * 20),
    ...["share_read", "share_search", "share_edit", "share_run", "share_other"].flatMap((key) => rows(key, () => 0.2)),
  ].filter((r) => !(without && r.config === `g${without.config}` && r.key === without.key));
  const m = buildModel(boardSchema.parse({
    ...stored, cells: [], configs,
    configurations: each((i, id) => ({ ...stored.configurations[0], id: `id-${i}`, key: id, rank: i + 1, model: MODELS[i] })),
    outcomes: each((_, id) => ({ ...stored.outcomes[0], config: id })),
    stats: {
      ...stored.stats,
      config: byId((i) => ({ ...stored.stats.config.c0, pass: { "0.5": { pass1: 0.7 - i / 100, ci_low: 0.6 - i / 100, ci_high: 0.8 - i / 100, ci_method: "bootstrap" } } })),
      irt_ability: byId((i) => ({ ability: 1 - i / 10, se: 0.2, tasks: 3 })),
      ranks: byId((i) => ({ point: i + 1, low: 1, high: 16, p_first: 0.1 })),
      tiers: byId(() => 1),
      pairs: each((i, id) => ({ ...stored.stats.pairs[0], a: "g0", b: id, delta: i / 100, ci_low: i / 100 - 0.1, ci_high: i / 100 + 0.1 })).slice(1)
        .concat(each((i, id) => each((j, other) => ({ ...stored.stats.pairs[0], a: id, b: other, delta: (j - i) / 100 }))).flat().filter((p) => p.a !== "g0" && p.a !== p.b)),
      tasks: TASKS.map((task, i) => ({ task, field_mean: 0.5, spread: 0.2, discrimination: [-0.4, 0.3, 0.9][i], saturated: i === 2 })),
    },
  }));
  return { m, lineup: m.ids.slice(0, lineup), colorOf: (id) => PALETTE[m.ids.indexOf(id) % PALETTE.length], T, tau: "0.5" };
}

// jsdom has no canvas, so ECharts and the chart both estimate a name's width.
beforeEach(() => { vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null); });

/** The chart card *id* builds for *v*, over every group. */
const card = (id: string, v: View) => CARDS.find((c) => c.id === id)!.build!(v, { scope: "all", metric: "", tau: "0.5" }, null);
/** The row charts a board draws, each with the lineup that draws it. */
const ROWS: [string, string, number][] = [["Where the time goes", "t-split", 16], ["Tool mix", "b-mix", 16], ["Trial outcomes", "r-outcomes", 16],
  ["Pass rate at the line", "q-pass", 16], ["Rasch ability", "q-irt", 16], ["Rank intervals and tiers", "s-ranks", 16],
  ["Gap on shared tasks, one group", "s-gap", 1], ["Task discrimination", "k-disc", 16]];

interface Text { text: string; x: number; y: number }
/** What ECharts draws of *built* in a frame *width* wide: its texts, its plot rectangle and each category row's middle. */
function drawn(built: Built, width: number) {
  const chart = echarts.init(null, null, { renderer: "svg", ssr: true, width: built.w ?? width, height: built.h });
  chart.setOption({ ...built.opt, animation: false } as never);
  const svg = new DOMParser().parseFromString(chart.renderToSVGString(), "image/svg+xml");
  const model = chart as unknown as { getModel(): { getComponent(n: string): { coordinateSystem: { getRect(): { x: number; y: number; width: number; height: number } } } } };
  const plot = model.getModel().getComponent("grid").coordinateSystem.getRect();
  const axis = ([] as { type?: string; data?: unknown[] }[]).concat(built.opt.yAxis as never)[0];
  const middles = axis?.type === "category" ? axis.data!.map((name) => chart.convertToPixel({ yAxisIndex: 0 }, name as string)) : [];
  chart.dispose();
  /** The numbers in one attribute of *el*. */
  const nums = (el: Element, name: string) => (el.getAttribute(name)?.match(/-?[\d.]+/g) ?? []).map(Number);
  const texts: Text[] = [...svg.querySelectorAll("text")].map((el) => { const at = nums(el, "transform"); return { text: el.textContent!,
    x: (at.at(-2) ?? 0) + (nums(el, "x")[0] ?? 0), y: (at.at(-1) ?? 0) + (nums(el, "y")[0] ?? 0) }; });
  return { texts, plot, middles, fills: [...svg.querySelectorAll("path")].map((el) => el.getAttribute("fill")) };
}
/** A row chart's category names, top to bottom. */
const names = (built: Built) => (([] as { data?: string[] }[]).concat(built.opt.yAxis as never)[0].data!);
/** The figures a desktop chart prints beside its rows: its right-hand column, else what its bars' end labels say. */
function figures(built: Built): string[] {
  const right = ([] as { data?: string[] }[]).concat(built.opt.yAxis as never)[1]?.data;
  if (right) return right;
  const series = built.opt.series as { label?: { show?: boolean; formatter?: (p: unknown) => string }; data: ({ value?: unknown } | number)[] }[];
  return series.flatMap((s) => (s.label?.show && s.label.formatter ? s.data.map((d, i) => {
    const value = typeof d === "object" ? d.value : d;
    return value === null || value === undefined ? "" : s.label!.formatter!({ dataIndex: i, value });
  }) : [])).filter(Boolean);
}

it.each(ROWS)("on a phone, %s gives its plot the width and stands each name, with its figures, above its row", (_title, id, lineup) => {
  const desktop = card(id, view(lineup)), built = narrowed(desktop, PHONE);
  const { texts, plot, middles } = drawn(built, PHONE);
  expect(plot.width).toBeGreaterThanOrEqual(260);
  names(desktop).forEach((name, i) => {
    const printed = texts.find((t) => t.text === name)!;
    expect(printed, name).toBeDefined();
    expect(printed.x).toBeLessThan(plot.x + 40);
    expect(printed.y).toBeLessThan(middles[i] - 6);
    expect(printed.y).toBeGreaterThan(0);
  });
  for (const figure of figures(desktop)) expect(texts.map((t) => t.text)).toContain(figure);
  const rowText = texts.filter((t) => names(desktop).includes(t.text) || figures(desktop).includes(t.text)).sort((a, b) => a.y - b.y);
  rowText.slice(1).forEach((t, i) => expect(t.y - rowText[i].y, `${rowText[i].text} over ${t.text}`).toBeGreaterThanOrEqual(11));
});

it("keeps each name's colour swatch, its click value, the hover text and the data", () => {
  const desktop = card("q-pass", view()), built = narrowed(desktop, PHONE);
  const fills = drawn(built, PHONE).fills;
  for (const color of PALETTE.slice(0, 16)) expect(fills).toContain(color);
  const [was] = ([] as Record<string, unknown>[]).concat(desktop.opt.yAxis as never), [now] = ([] as Record<string, unknown>[]).concat(built.opt.yAxis as never);
  expect(now.data).toBe(was.data);
  expect(now.triggerEvent).toBe(true);
  expect(now.tooltip).toBe(was.tooltip);
  expect(built.opt.tooltip).toBe(desktop.opt.tooltip);
  expect((built.opt.series as { data: unknown }[]).map((s) => s.data)).toEqual((desktop.opt.series as { data: unknown }[]).map((s) => s.data));
});

it.each([...ROWS, ["Gap on shared tasks", "s-gap", 16] as [string, string, number]])("%s reads the same to a screen reader on a phone, with the same hover", (_title, id, lineup) => {
  /** The description ECharts writes on the chart's box for *built* in a frame *width* wide. */
  const spoken = (built: Built, width: number) => {
    const box = document.createElement("div");
    const chart = echarts.init(box, null, { renderer: "svg", width: built.w ?? width, height: built.h });
    chart.setOption({ ...built.opt, animation: false, aria: { enabled: true } } as never);
    const said = box.getAttribute("aria-label");
    chart.dispose();
    return said;
  };
  const desktop = card(id, view(lineup)), built = narrowed(desktop, PHONE);
  // The chart's hover formatter writes a row's "not recorded" and its count.
  expect(built.opt.tooltip).toBe(desktop.opt.tooltip);
  const said = spoken(desktop, DESKTOP);
  expect(said).toBeTruthy();
  expect(spoken(built, PHONE)).toBe(said);
});

it("names a task in full on hover, never the label's markup, which ECharts shows where an axis has no formatter", () => {
  const built = narrowed(card("k-disc", view()), PHONE), name = names(built)[0];
  const [axis] = ([] as { tooltip: { formatter?: (p: unknown) => string } }[]).concat(built.opt.yAxis as never);
  // ECharts hands the category as `value` and the drawn label as `name`.
  expect(axis.tooltip.formatter?.({ value: name, name: `${name}\n{figure|-0.40}` })).toBe(name);
});

it("keeps the figure of a row whose last bar part is missing", () => {
  const v = view(16, { config: 3, key: "agent_execution_seconds" }), desktop = card("t-split", v);
  const label = v.m.label.g3, at = names(desktop).indexOf(label);
  // Without agent working, the row's end label hangs on agent setup, the second part.
  const end = (desktop.opt.series as { label: { formatter: (p: unknown) => string } }[])[1].label.formatter({ dataIndex: at, value: 0 });
  expect(end).not.toBe("");
  const { texts, middles } = drawn(narrowed(desktop, PHONE), PHONE);
  expect(texts.filter((t) => t.y > middles[at] - 36 && t.y < middles[at] && t.text !== label).map((t) => t.text)).toEqual([end]);
});

it("breaks a figure wider than the card at its gaps, cutting none of it", () => {
  const desktop = card("s-gap", view(1)), drew = drawn(narrowed(desktop, 200), 200).texts.map((t) => t.text);
  for (const part of figures(desktop)[0].split(/ {2,}/)) expect(drew).toContain(part);
});

it("breaks a long axis title into lines the card holds, since ECharts runs it off the canvas", () => {
  const desktop = card("s-gap", view(1)), title = ([] as { name: string }[]).concat(desktop.opt.xAxis as never)[0].name;
  const { texts, plot } = drawn(narrowed(desktop, PHONE), PHONE);
  const lines = texts.filter((t) => t.y > plot.y + plot.height && t.text.includes(" ") && title.includes(t.text)).map((t) => t.text);
  expect(lines.join(" ")).toBe(title);
  // 7 px a character is what the chart wraps by where there is no canvas.
  for (const line of lines) expect(line.length * 7).toBeLessThanOrEqual(PHONE - 24);
});

it("starts a wrapped legend's rows above the first name", () => {
  const v = view(), one = v.m.d.outcomes[0];
  // Every fixture trial scored, a one-entry legend that cannot wrap, so the other outcome classes join it.
  v.m.d.outcomes.push(...[{ no_answer: true }, { refusal: true }, ...["agent", "grader", "system"].map((fclass) => ({ outcome_class: "failed", fclass })),
    { outcome_class: "unscored" }, { outcome_class: "void" }].map((kind) => ({ ...one, ...kind })));
  const desktop = card("r-outcomes", v), entries = (desktop.opt.series as { name: string }[]).map((s) => s.name);
  const { texts } = drawn(narrowed(desktop, 200), 200), legend = texts.filter((t) => entries.includes(t.text));
  expect(legend).toHaveLength(8);
  // Three rows at least: a second row still fits in the margin a one-row legend is given.
  expect(new Set(legend.map((t) => t.y)).size).toBeGreaterThanOrEqual(3);
  expect(Math.max(...legend.map((t) => t.y))).toBeLessThan(Math.min(...texts.filter((t) => names(desktop).includes(t.text)).map((t) => t.y)) - 10);
});

it("draws the gap matrix in cells wide enough to read, scrolling in its card, with no name cut", () => {
  const v = view(), desktop = card("s-gap", v), built = narrowed(desktop, PHONE);
  expect(built.w).toBeGreaterThan(PHONE);
  const { plot, texts } = drawn(built, PHONE);
  // A cell holds its widest line, at the 6.6 px a character of 11 px monospace: "+0.14 (n = 3)" needs 86.
  const [{ data, label }] = desktop.opt.series as { data: unknown[]; label: { formatter: (p: unknown) => string } }[];
  const longest = Math.max(...data.flatMap((d) => label.formatter({ data: d }).split("\n")).map((line) => line.length));
  expect(plot.width / 16).toBeGreaterThanOrEqual(longest * 6.6);
  expect(texts.filter((t) => t.text.endsWith("..."))).toEqual([]);
  expect((built.opt.visualMap as { left: unknown }).left).toBe(8);
  // Three groups need 433 px (names 100, three cells of 103, 24 of margins): a narrower card scrolls, a wider one has nothing to.
  expect(narrowed(card("s-gap", view(3)), 420).w).toBeGreaterThan(420);
  expect(narrowed(card("s-gap", view(3)), 440).w).toBeUndefined();
});

it.each(["t-split", "b-mix", "r-outcomes"])("%s draws a phone's rows the same height with or without the desktop chart's width rules", (id) => {
  const desktop = card(id, view()), bare = { ...desktop, opt: { ...desktop.opt, media: undefined } };
  // The rules are what this checks, so the desktop chart must carry some.
  expect((desktop.opt as { media?: unknown[] }).media!.length).toBeGreaterThan(0);
  for (const width of [PHONE, 200]) expect(drawn(narrowed(desktop, width), width).plot.height).toBe(drawn(narrowed(bare, width), width).plot.height);
});

it("returns the very chart it was given on a desktop card, before the card is measured and after a phone turns back", () => {
  for (const [, id, lineup] of [...ROWS, ["Gap", "s-gap", 16]] as [string, string, number][]) {
    const built = card(id, view(lineup));
    narrowed(built, PHONE);
    for (const width of [0, 480, DESKTOP, 1340]) expect(narrowed(built, width)).toBe(built);
  }
});

it("leaves a chart whose shape it does not know as it is", () => {
  const v = view();
  const upright = CARDS.find((c) => c.id === "t-rank")!.upright!(v, { scope: "all", metric: "wall_seconds", tau: "0.5" }, (n, chars) => rowFit(n, PHONE, { ringed: false, chars }));
  const ring = sectorPie(v, { axis: "domain", primaries: true, unlabelled: 0, terms: [{ key: "a", label: "A", tasks: 3, thin: false }], cells: [], marks: [], ranks: [], balanced: [] } as never, PHONE);
  for (const built of [upright, ring, card("c-frontier", v), card("k-diff", v), { h: 100, opt: {} }]) expect(narrowed(built, PHONE)).toBe(built);
});
