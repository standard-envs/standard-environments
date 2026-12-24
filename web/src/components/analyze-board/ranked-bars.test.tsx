import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { Board } from "@/data/analyze-board";
import { metricRows, ranked } from "./board-charts";
import { buildModel, type Model } from "./board-model";
import { RankedBars } from "./board-sectors";
import type { Built, Fit, View } from "./chart-primitives";
import folds from "./fixtures/sector-folds.json";
import stored from "./fixtures/stored-board.json";
import { LaterValues } from "./later-values";

vi.mock("@/data/custom-benchmarks-hooks", () => ({ useTaxonomyRegistry: /** No definition loaded. */ () => ({}) }));
afterEach(cleanup);

type Sectors = NonNullable<Board["sectors"]>;
type Values = NonNullable<Board["task_values"]>;
const SECTORS = folds.sectors as unknown as Sectors, VALUES = folds.task_values as Values, GROUPS = Object.keys(VALUES);
const TTFT = "ttft_p50_ms";

/** The model of a board of the fixture's three run groups and 36 tasks: its first view alone, or with the task *values* too. */
function model(values?: Values, sectors: Sectors | undefined = SECTORS): Model {
  const [first] = stored.configurations, turns = stored.metrics.find((m) => m.key === "turns")!;
  /** Run group *config*'s stored row of *key*, over the tasks its values hold. */
  const row = (key: string, config: string, i: number) => {
    const n = (VALUES[config].mean[key] ?? []).filter((x) => x !== null).length, value = 100 * (i + 1);
    return { key, config, n, attempts: n, value, mean: value + 1, median: value, lo: 1, hi: 9, q1: 3, q3: 7, sd: 0, ci_low: value, ci_high: value };
  };
  return buildModel({ ...stored, cells: [], sectors, task_values: values, first_view: { cell_range: {} },
    metrics: [...stored.metrics, { ...turns, key: TTFT, label: "Time to first token (p50)", unit: "milliseconds", group: "Efficiency and cost", direction: "lower", config_aggregate: "median" }],
    tasks: VALUES.c0.tasks.map((task) => ({ task, org: "org", name: task.slice(4), case: null, dimensions: [] })),
    configurations: GROUPS.map((key, i) => ({ ...first, id: `sha256:${i}`, key, model: `model-${i}`, tasks: 36, task_count: 36 })),
    configs: ["reward", "wall_seconds", "turns", TTFT].flatMap((key) => GROUPS.map((config, i) => row(key, config, i))),
  } as unknown as Board);
}
/** A card's view of model *m*, every run group in its lineup. */
const viewOf = (m: Model): View => ({ m, lineup: m.order, tau: "0.5", colorOf: () => "#3fa7d6", T: { ink: "rgb(13,24,36)", muted: "rgb(91,107,122)", rule: "rgb(217,222,228)",
  panel: "rgb(252,253,254)", bg: "rgb(255,255,255)", grey: "rgba(91,107,122,0.4)", dot: "rgba(91,107,122,0.75)", font: "sans-serif", mono: "monospace" } });

/** Ranked over *metric* on a page that opened on *early* and now holds *values*; every chart it draws is kept in `drawn`. */
function page(metric: string, early: Model, values?: Model, error?: string) {
  const v = viewOf(early), drawn: Built[] = [], ask = vi.fn();
  /** The card's own bars, over the whole board. */
  const build = (fit: Fit) => ranked(v, metricRows(v, metric, "all"), metric, { upright: fit });
  /** Keep a chart in place of drawing it. */
  const draw = (built: Built) => { drawn.push(built); return null; };
  /** The card with *now* as the board's values. */
  const at = (now?: Model) => <LaterValues value={{ ask, error, values: now }}><RankedBars v={v} scope="all" metric={metric} build={build} draw={draw} /></LaterValues>;
  const { rerender } = render(at(values));
  return { drawn, ask, arrive: (now: Model) => rerender(at(now)) };
}
/** The sector chips shown on the axis open, without All. */
const chips = () => within(screen.getByRole("group", { name: "Domain" })).getAllByRole("button").map((b) => b.getAttribute("aria-label")).slice(1);
/** The bars of the last chart drawn, left to right. */
const bars = (drawn: Built[]) => (drawn.at(-1)!.opt.series as { data: { cfg: string; value: number }[] }[])[0].data;
/** The hover card of bar *i* of the last chart drawn. */
const hover = (drawn: Built[], i = 0) => (drawn.at(-1)!.opt.tooltip as { formatter: (p: unknown) => string }).formatter({ dataIndex: i, data: bars(drawn)[i] });

it.each([["turns", "Turns, mean"], [TTFT, "Time to first token (p50), median"]])("draws a picked sector's %s from the task values, as the build would have stored it", (metric, label) => {
  const { drawn } = page(metric, model(), model(VALUES));
  fireEvent.click(screen.getByRole("button", { name: "Software & Computing, 12 tasks" }));
  const written = folds.folded.domain.filter((c) => c.key === metric && c.term === "software_computing" && 2 * c.n_tasks >= 12);
  expect(Object.fromEntries(bars(drawn).map((b) => [b.cfg, b.value.toFixed(9)]))).toEqual(Object.fromEntries(written.map((c) => [c.config, c.value.toFixed(9)])));
  expect(hover(drawn)).toContain(label);
  // c2 has turns on 4 of the 12 tasks it was scored on, so it is named and gets no bar.
  expect(drawn.at(-1)!.thin).toEqual(metric === "turns" ? { c2: "4 of 12 tasks" } : {});
});

/** The fixture's values with *edit* made to each run group's part. */
const edited = (edit: (part: Values[string]) => Values[string]) => Object.fromEntries(Object.entries(VALUES).map(([id, part]) => [id, edit(part)]));
/** *part* without *gone*, a task whose values the reader is not sent. */
const without = (part: Values[string], gone: string): Values[string] => {
  const kept = part.tasks.flatMap((task, i) => (task === gone ? [] : [i]));
  /** One measure's figures on the tasks kept. */
  const pick = (figures: Record<string, (number | null)[]>) => Object.fromEntries(Object.entries(figures).map(([key, xs]) => [key, kept.map((i) => xs[i])]));
  return { tasks: kept.map((i) => part.tasks[i]), mean: pick(part.mean), n: pick(part.n) };
};
const DOMAINS = ["General & Cross-domain, 12 tasks", "Software & Computing, 12 tasks", "Mathematics, 10 tasks", "Natural Sciences, 2 tasks"];

it("gives a sector no chip when any of its values is missing, and keeps every other sector's", () => {
  const [, software, , small] = SECTORS.axes[0].terms;
  page("turns", model(), model(VALUES));
  expect(chips()).toEqual(DOMAINS);
  cleanup();
  // The API drops the cells of a sector of under three tasks when one is hidden (`_trim_hidden_sectors`), and keeps its tasks' values.
  const trimmed = { ...SECTORS, axes: SECTORS.axes.map((axis) => ({ ...axis, cells: axis.cells.filter((c) => c.term !== small.key), marks: [] })) };
  page("turns", model(undefined, trimmed), model(VALUES, trimmed));
  expect(chips()).toEqual(DOMAINS.slice(0, 3));
  cleanup();
  page("turns", model(), model(edited((part) => without(part, software.task_keys[3]))));
  expect(chips()).toEqual([DOMAINS[0], DOMAINS[2], DOMAINS[3]]);
});

it("gives a sector of two ungraded tasks no chip once the API has dropped its cells, though the measure has values there", () => {
  const [domain] = SECTORS.axes, small = domain.terms[3];
  const trimmed = { ...SECTORS, axes: [{ ...domain, cells: domain.cells.filter((c) => c.term !== small.key), marks: [] }] };
  const values = edited((part) => ({ ...part, mean: { ...part.mean, reward: part.mean.reward.map((x, i) => (small.task_keys.includes(part.tasks[i]) ? null : x)) } }));
  /** *m* with each run group's stored reward over the graded tasks alone, as the build counts it. */
  const graded = (m: Model) => buildModel({ ...m.d, configs: m.d.configs.map((row) => (row.key === "reward" ? { ...row, n: row.n - small.tasks } : row)) });
  page("turns", graded(model(undefined, trimmed)), graded(model(values, trimmed)));
  expect(chips()).toEqual(DOMAINS.slice(0, 3));
});

it("gives no sector a chip when one measure's value alone is missing, since nothing names the sector it was in", () => {
  /** c0's turns on its first task taken away, its reward there left. */
  const values = edited((part) => (part === VALUES.c0 ? { ...part, mean: { ...part.mean, turns: part.mean.turns.map((x, i) => (i ? x : null)) } } : part));
  page("turns", model(), model(values));
  expect(screen.queryByRole("group", { name: "Domain" })).toBeNull();
  cleanup();
  page(TTFT, model(), model(values));
  expect(chips()).toEqual(DOMAINS);
});

it("says a sector of under five tasks is too small, in place of bars", () => {
  const { drawn } = page("turns", model(), model(VALUES));
  fireEvent.click(screen.getByRole("button", { name: DOMAINS[3] }));
  expect(drawn.at(-1)!.empty).toBe("Only 2 tasks; a sector's scores need 5");
});

it("draws the whole board's bars before the task values are in, asks for them once, and draws no bar again when they arrive", () => {
  const { drawn, ask, arrive } = page("turns", model());
  expect(bars(drawn).map((b) => [b.cfg, b.value])).toEqual([["c1", 200], ["c0", 100]]);
  expect(screen.getByRole("status")).toHaveTextContent("Loading sector figures…");
  expect(screen.queryByRole("group")).toBeNull();
  expect(ask).toHaveBeenCalledTimes(1);
  arrive(model(VALUES));
  expect(screen.queryByRole("status")).toBeNull();
  expect(chips()).toEqual(DOMAINS);
  expect(new Set(drawn).size).toBe(1);
});

it("keeps the whole board's bars and says why when the task values cannot be read", () => {
  const { drawn } = page("turns", model(), undefined, "The board could not be read");
  expect(screen.getByRole("alert")).toHaveTextContent("Could not load the sector figures: The board could not be read");
  expect(bars(drawn)).toHaveLength(2);
});

it("reads a measure the build stored sector figures for from them, and asks for nothing", () => {
  const { drawn, ask } = page("wall_seconds", model());
  fireEvent.click(screen.getByRole("button", { name: DOMAINS[2] }));
  const written = SECTORS.axes[0].cells.filter((c) => c.key === "wall_seconds" && c.term === "mathematics");
  expect(Object.fromEntries(bars(drawn).map((b) => [b.cfg, b.value]))).toEqual(Object.fromEntries(written.map((c) => [c.config, c.value])));
  expect(ask).not.toHaveBeenCalled();
});

it("shows the stored chips of one axis, and asks for nothing, when the measure has no figure on the other", () => {
  const partial = { ...SECTORS, axes: SECTORS.axes.map((axis, i) => (i ? { ...axis, cells: axis.cells.filter((c) => c.key !== "wall_seconds") } : axis)) };
  const { ask } = page("wall_seconds", model(undefined, partial));
  expect(screen.queryByRole("status")).toBeNull();
  expect(chips()).toEqual(DOMAINS);
  fireEvent.click(screen.getByRole("button", { name: "Capability" }));
  expect(screen.queryByRole("group", { name: "Capability" })).toBeNull();
  expect(ask).not.toHaveBeenCalled();
});

it("works out a stored measure's sector median too on a board whose cells hold only means", () => {
  const means = { ...SECTORS, axes: SECTORS.axes.map((axis) => ({ ...axis, cells: axis.cells.map((c) => ({ ...c, value: undefined })) })) };
  const { drawn } = page("wall_seconds", model(undefined, means), model(VALUES, means));
  fireEvent.click(screen.getByRole("button", { name: DOMAINS[2] }));
  const written = SECTORS.axes[0].cells.filter((c) => c.key === "wall_seconds" && c.term === "mathematics");
  expect(Object.fromEntries(bars(drawn).map((b) => [b.cfg, b.value]))).toEqual(Object.fromEntries(written.map((c) => [c.config, c.value])));
});

it.each([["stored before sectors", undefined], ["with too few labelled tasks", { ...SECTORS, axes: [], cross: [] }]])("shows no chip and asks for nothing on a board %s", (_name, sectors) => {
  const early = buildModel({ ...model().d, sectors }), { drawn, ask } = page("turns", early);
  expect(screen.queryByRole("group")).toBeNull();
  expect(screen.queryByRole("status")).toBeNull();
  expect(ask).not.toHaveBeenCalled();
  expect(bars(drawn)).toHaveLength(2);
});
