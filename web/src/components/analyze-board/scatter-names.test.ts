import { CustomChart, LineChart, ScatterChart } from "echarts/charts";
import { GridComponent, TooltipComponent } from "echarts/components";
import * as echarts from "echarts/core";
import { LabelLayout } from "echarts/features";
import { SVGRenderer } from "echarts/renderers";
import { beforeEach, expect, it, vi } from "vitest";
import { boardSchema } from "@/data/analyze-board";
import { alone } from "./analyze-board";
import { CARDS } from "./board-cards";
import { buildModel } from "./board-model";
import { PALETTE } from "./board-theme";
import type { Built, View } from "./chart-primitives";
import { moved } from "./fixtures/frontier-rows";
import stored from "./fixtures/stored-board.json";

echarts.use([ScatterChart, CustomChart, LineChart, GridComponent, TooltipComponent, LabelLayout, SVGRenderer]);

const T = { ink: "#000", muted: "#666", rule: "#ccc", panel: "#fff", bg: "#fff", grey: "#999", dot: "#333", font: "sans-serif", mono: "monospace" };
/** Sixteen complete model groups at the cost, wait and reward RandomBench's hold (2026-12-22): most within a tenth of reward. */
const GROUPS: [string, number, number, number][] = [["fable-5", 1.92, 162, 0.688], ["neon-4", 1.27, 299, 0.682], ["sol-6", 0.64, 186, 0.68], ["opus-5", 0.85, 134, 0.676],
  ["astra-7", 1.61, 157, 0.673], ["argon-4", 0.96, 357, 0.664], ["flash-3", 0.81, 332, 0.658], ["astra-6", 2.6, 145, 0.655], ["sol-5", 0.49, 176, 0.654], ["grok-4", 2.1, 459, 0.638],
  ["hydrogen-4", 0.7, 153, 0.636], ["sonnet-5", 0.29, 117, 0.635], ["carbon-4", 1.21, 620, 0.634], ["terra-6", 0.05, 118, 0.599], ["haiku-5", 0.12, 142, 0.564], ["luna-6", 0.012, 153, 0.539]];

/** The stored board holding *groups* alone, each at its cost, wait and reward, with the first *lineup* of them in the lineup. */
function view(groups = GROUPS, lineup = 0): View {
  const reward = stored.configs.find((c) => c.key === "reward")!;
  const m = buildModel(boardSchema.parse({ ...stored, cells: [], configurations: groups.map(([model], i) => ({ ...stored.configurations[0], id: `id-${i}`, key: `g${i}`, rank: i + 1, model, tasks: 362, task_count: 362 })),
    frontier: groups.map(([, cost, wall, mean], i) => moved(stored.frontier[0], { config: `g${i}`, cost, wall, reward: mean, cost_frontier: i < 2, time_frontier: i < 2 }, { reward: mean, ci_low: mean - 0.044, ci_high: mean + 0.044, tasks: 362 })),
    configs: groups.map(([, , , mean], i) => ({ ...reward, config: `g${i}`, n: 362, mean, value: mean, ci_low: mean - 0.044, ci_high: mean + 0.044 })) }));
  return { m, lineup: m.ids.slice(0, lineup), colorOf: (id) => PALETTE[m.ids.indexOf(id) % PALETTE.length], T, tau: "0.5" };
}

// jsdom has no canvas, so ECharts and the chart both estimate a name's width.
beforeEach(() => { vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null); });

/** Both scatter cards' charts, each as its card builds it. */
const SCATTERS = ["c-frontier", "t-frontier"].map((id) => CARDS.find((c) => c.id === id)!);
/** The scatter *card* draws for *v* over every group. */
const scatter = (card: (typeof SCATTERS)[number], v: View) => card.build!(v, { scope: "all", metric: "", tau: "0.5" }, null);
interface Place { text: string; x: number; y: number }

/** What ECharts draws of *built* at *width*: every text, dot and guide line, in pixels. */
function drawn(built: Built, width: number) {
  const chart = echarts.init(null, null, { renderer: "svg", ssr: true, width, height: built.h });
  chart.setOption({ ...built.opt, animation: false });
  const svg = new DOMParser().parseFromString(chart.renderToSVGString(), "image/svg+xml");
  chart.dispose();
  /** The numbers in one attribute of *el*. */
  const nums = (el: Element, name: string) => (el.getAttribute(name)?.match(/-?[\d.]+/g) ?? []).map(Number);
  const texts: Place[] = [...svg.querySelectorAll("text")].map((el) => { const [x, y] = nums(el, "transform"); return { text: el.textContent!, x: x + (nums(el, "x")[0] ?? 0), y: y + (nums(el, "y")[0] ?? 0) }; });
  // A dot is the one path scaled by a six-number matrix, whose last two are its centre.
  const dots = [...svg.querySelectorAll("path")].filter((el) => nums(el, "transform").length === 6).map((el) => ({ color: el.getAttribute("fill"), at: nums(el, "transform").slice(4) }));
  const lines = [...svg.querySelectorAll("polyline")].map((el) => ({ color: el.getAttribute("stroke"), points: nums(el, "points") }));
  return { texts, dots, lines };
}
/** The names among *texts*: those that are, or are cut from, one of *v*'s labels. */
const names = (v: View, texts: Place[]) => texts.filter((t) => Object.values(v.m.label).some((l) => l === t.text || (t.text.endsWith("...") && l.startsWith(t.text.slice(0, -3)))));
/** Every pair of *places* printed over each other, taking a name as at least 60 px long and 12 px tall. */
const collisions = (places: Place[]) => places.flatMap((a, i) => places.slice(i + 1).filter((b) => Math.abs(a.x - b.x) < 60 && Math.abs(a.y - b.y) < 12).map((b) => `${a.text} over ${b.text}`));

it.each([["half a 1440 px page", 647], ["a phone", 311]])("names all 16 groups on %s, none over another, each in a column right of the plot", (_where, width) => {
  for (const card of SCATTERS) for (const lineup of [0, 16]) {
    const v = view(GROUPS, lineup), { texts, dots } = drawn(scatter(card, v), width), named = names(v, texts);
    expect(named.map((t) => t.text).sort()).toEqual(Object.values(v.m.label).sort());
    expect(collisions(named)).toEqual([]);
    expect(dots).toHaveLength(16);
    expect(Math.min(...named.map((t) => t.x))).toBeGreaterThan(Math.max(...dots.map((d) => d.at[0])));
  }
});

it("ties each name to its own dot with a line in the group's colour", () => {
  for (const card of SCATTERS) {
    const v = view(), { texts, dots, lines } = drawn(scatter(card, v), 647);
    for (const id of v.m.ids) {
      const color = v.colorOf(id)!, name = texts.find((t) => t.text === v.m.label[id])!, dot = dots.find((d) => d.color === color)!;
      const [line] = lines.filter((l) => l.color === color), ends = [line.points.slice(0, 2), line.points.slice(-2)];
      expect(Math.min(...ends.map(([x, y]) => Math.hypot(x - dot.at[0], y - dot.at[1])))).toBeLessThan(8);
      expect(Math.min(...ends.map(([, y]) => Math.abs(y - name.y)))).toBeLessThan(3);
    }
  }
});

it("prints a name holding braces whole, since the column is drawn as rich text", () => {
  const v = view([["{odd}-4", 1.2, 200, 0.6], ...GROUPS.slice(0, 2)]), { texts } = drawn(scatter(SCATTERS[0], v), 647);
  expect(texts.map((t) => t.text)).toContain("｛odd｝ 4 high");
});

it("prints names whole on a phone, since groups of one model differ only at the end, and cuts one only past 180 px", () => {
  const v = view(GROUPS.map(([name, ...at]) => [`${name}-preview-b`, ...at])), long = view(GROUPS.map(([name, ...at]) => [`${name}-with-a-release-name-past-the-cut`, ...at]));
  for (const card of SCATTERS) for (const width of [647, 311]) {
    const whole = names(v, drawn(scatter(card, v), width).texts), { texts, dots } = drawn(scatter(card, long), width), cut = names(long, texts);
    expect(whole.map((t) => t.text).sort()).toEqual(Object.values(v.m.label).sort());
    expect(collisions(whole)).toEqual([]);
    expect(cut.filter((t) => t.text.endsWith("..."))).toHaveLength(16);
    expect(Math.min(...cut.map((t) => t.x))).toBeGreaterThan(Math.max(...dots.map((d) => d.at[0])));
  }
});

it("grows past its height only when the names need it, so 40 groups still print apart", () => {
  const many = Array.from({ length: 40 }, (_, i): (typeof GROUPS)[number] => [`model-${i}`, 0.1 + i / 10, 60 + i * 9, 0.6 + (i % 5) / 100]);
  for (const card of SCATTERS) {
    expect(scatter(card, view()).h).toBe(440);
    const v = view(many), built = scatter(card, v), named = names(v, drawn(built, 647).texts);
    expect(named).toHaveLength(40);
    expect(collisions(named)).toEqual([]);
    expect(named.every((t) => t.y > 0 && t.y < built.h)).toBe(true);
  }
});

it("fits the cost and time axes to their points, with ticks a reader counts in", () => {
  const [cost, time] = SCATTERS.map((card) => drawn(scatter(card, view()), 1374));
  expect(cost.texts.map((t) => t.text).filter((t) => t.startsWith("$"))).toEqual(["$0.020", "$0.050", "$0.10", "$0.20", "$0.50", "$1.00", "$2.00"]);
  expect(time.texts.map((t) => t.text).filter((t) => / (s|min|h)$/.test(t))).toEqual(["2 min", "5 min", "10 min"]);
});

it.each([[0.2, 0.5], [0.004, 0.007], [40 * 3600, 50 * 3600], [30 * 3600, 900 * 3600]])("marks at least two different times around waits of %d to %d seconds", (low, high) => {
  const v = view([["quick", 1, low, 0.6], ["slow", 2, high, 0.7]]), built = scatter(SCATTERS[1], v);
  const { min, max } = built.opt.xAxis as { min: number; max: number }, marks = drawn(built, 647).texts.map((t) => t.text).filter((t) => / (s|min|h)$/.test(t));
  expect(min).toBeLessThan(low);
  expect(max).toBeGreaterThan(high);
  expect(new Set(marks).size).toBeGreaterThan(1);
  expect(new Set(marks).size).toBe(marks.length);
});

it("gives the axis of points at one cost and one wait a tick on each side of them", () => {
  const [fable] = GROUPS, [cost, time] = SCATTERS.map((card) => drawn(scatter(card, view([fable, ["neon-4", fable[1], fable[2], 0.4]])), 647));
  expect(cost.texts.map((t) => t.text).filter((t) => t.startsWith("$"))).toEqual(["$1.00", "$2.00", "$5.00"]);
  expect(time.texts.map((t) => t.text).filter((t) => / (s|min|h)$/.test(t))).toEqual(["2 min", "5 min"]);
});

it("pairs every half-width Cost and Time card on a board that draws them all", () => {
  for (const sector of ["cost", "time"]) {
    const cards = CARDS.filter((c) => c.sector === sector);
    expect(cards.filter((c) => c.id.endsWith("-frontier")).map((c) => !!c.wide)).toEqual([false]);
    expect(cards.filter((_, i) => alone(cards, i)).map((c) => c.id)).toEqual([]);
  }
});
