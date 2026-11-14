import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { buildModel } from "./board-model";
import type { Built, View } from "./board-charts";
import { SectorBalanced, SectorGate, SectorGrid, SectorMarks, SectorMix, SectorRanks, SectorScores } from "./board-sectors";
import { CARDS } from "./board-cards";
import { SECTOR_HUES } from "./board-theme";
import stored from "./fixtures/stored-board.json";
import type { Board } from "@/data/analyze-board";

/** The props a chart stand-in is handed; a test calls its callbacks as a hover or click on the canvas would. */
interface ChartProps { label: string; built: { opt?: { series?: { data?: unknown[] }[] } }; onPick: (key: string) => void;
  onHover?: (key: string | null) => void; highlight?: number | null; configOf: (name: string | undefined, seriesId: string | undefined, cfg: string | undefined) => string | null }
// Every chart option the stand-in was handed, in render order, so a test can tell a rebuild from a reuse.
const handed = vi.hoisted(() => [] as unknown[]);
const echartProps = vi.hoisted(() => [] as ChartProps[]);
vi.mock("./echart", () => ({
  /** Charts draw on canvas, which jsdom lacks; the view's own logic is what is tested. */
  EChart: (props: ChartProps) => {
    handed.push(props.built);
    echartProps.push(props);
    return <div role="img" aria-label={props.label} data-rows={props.built.opt?.series?.[0]?.data?.length} />;
  },
}));

// The taxonomy registry the board reads definitions from, shaped as `fetchTaxonomyRegistry` returns it.
// One object across renders, as react-query returns its cached data.
const registry = vi.hoisted(() => ({ data: { version: "v1", axes: [
  { axis: "domain", maxSelections: 3, requiresPrimary: true, terms: [{ key: "s1", label: "First sector", definition: "What the first sector covers." },
    { key: "s2", label: "Second sector", definition: "What the second sector covers." }] },
  { axis: "capability", maxSelections: 5, requiresPrimary: true, terms: [{ key: "s1", label: "First sector", definition: "What the first capability covers." }] }] } }));
vi.mock("@/data/custom-benchmarks-hooks", () => ({ useTaxonomyRegistry: () => registry }));

afterEach(() => { cleanup(); handed.length = 0; echartProps.length = 0; });

/** The stored fixture with a sector section shaped as `analyze_sectors` writes it; *axes* false is a board past the
    gate where under half its tasks carry a domain or capability, so the build offers no axis but still writes pairs. */
function view({ axes = true } = {}): View {
  const base = stored as unknown as Board;
  const [a, b] = base.configurations.map((c) => c.key);
  /** One stored term of *tasks* tasks, thin under five, with the fields the build writes. */
  const term = (key: string, label: string, tasks: number) => ({ key, label, tasks, thin: tasks < 5, task_keys: [] });
  const axis = (name: string) => ({
    axis: name, primaries: true, unlabelled: 2, overall_order: [a, b],
    terms: [term("s1", "First sector", 20), term("s2", "Second sector", 8), term("s3", "Third sector", 3)],
    cells: [{ config: a, term: "s1", key: "reward", mean: 0.8, n_tasks: 20, sd: 0.1, lo: 0.75, hi: 0.85 }, { config: b, term: "s1", key: "reward", mean: 0.6, n_tasks: 20, sd: 0.1 },
      { config: a, term: "s2", key: "reward", mean: 0.3, n_tasks: 8, sd: 0.1 }, { config: b, term: "s2", key: "reward", mean: 0.7, n_tasks: 8, sd: 0.1 }],
    marks: [{ config: a, term: "s2", diff: -0.4, p: 0.001, q: 0.002, mark: "weak" as const, contrasts: 2 }, { config: a, term: "s1", diff: 0.1, p: 0.4, q: 0.4, mark: null, contrasts: 2 }],
    ranks: [{ term: "s1", order: [a, b], shared: 20, tau: 1, reversal: false }, { term: "s2", order: [b, a], shared: 8, tau: -1, reversal: true }],
    balanced: [{ config: a, micro: 0.67, macro: 0.55, sectors: 2 }, { config: b, micro: 0.63, macro: 0.65, sectors: 2 }],
  });
  const sectors = { gate: { ok: true, tasks: 33, labelled: 31, sectors: 2, min_tasks: 30, min_sectors: 3, thin: 5 }, axes: axes ? [axis("domain"), axis("capability")] : [],
    // Largest first as the build writes them; the first pair has no cell for the second run group.
    cross: [{ domain: "s1", capability: "s1", tasks: 6, cells: [{ config: a, mean: 0.9, n_tasks: 6 }] },
      { domain: "s2", capability: "s1", tasks: 5, cells: [{ config: a, mean: 0.4, n_tasks: 5 }, { config: b, mean: 0.7, n_tasks: 5 }] }] };
  const m = buildModel({ ...base, sectors });
  return { m, lineup: m.order, T: {} as View["T"], tau: "0.5", colorOf: () => "#3fa7d6" };
}

/** Each body row's cells as text. */
const rows = () => screen.getAllByRole("row").slice(1).map((r) => within(r).getAllByRole("cell").map((c) => c.textContent));

it("shows each sector's tasks and share and marks the thin one", () => {
  const v = view();
  render(<SectorMix v={v} />);
  expect(rows().map((r) => r.slice(0, 2))).toEqual([["First sector", "20"], ["Second sector", "8"], ["Third sectorthin", "3"]]);
  expect(screen.getByText(/2 tasks carry no label/)).toBeTruthy();
});

it("no longer offers the capability-inside-each-domain table, which the scores card replaced", () => {
  render(<SectorMix v={view()} />);
  expect(screen.queryByRole("button", { name: "Capability inside each domain" })).toBeNull();
  expect(screen.queryByText(/only pairs of five or more tasks/)).toBeNull();
});

it("marks a weak sector in the run group grid and bolds each row's best", () => {
  const v = view();
  render(<SectorGrid v={v} metric="reward" />);
  const [first, second] = rows();
  expect(first.slice(1)).toEqual(["0.80", "0.60"]);
  expect(second[1]).toBe("▼ 0.30");
  fireEvent.click(screen.getByRole("button", { name: "Capability" }));
  expect(rows()[0][0]).toContain("First sector");
});

it("lists each run group's strong and weak sectors with the count tested", () => {
  const v = view();
  render(<SectorMarks v={v} />);
  const [a] = rows();
  expect(a.slice(1)).toEqual(["–", "Second sector -0.40", "2"]);
});

it("orders the sectors whose order disagrees with the overall first", () => {
  const v = view();
  render(<SectorRanks v={v} />);
  expect(rows().map((r) => [r[0], r[3], r[4]])).toEqual([["Second sector", "-1.00", "yes"], ["First sector", "1.00", ""]]);
});

it("puts the sector-balanced score beside the task-weighted one", () => {
  const v = view();
  render(<SectorBalanced v={v} />);
  expect(rows().map((r) => r.slice(1, 4))).toEqual([["0.63", "0.65", "+0.02"], ["0.67", "0.55", "-0.12"]]);
});

it("says why a small board shows no sectors", () => {
  const v = view();
  const gate = { ...v.m.d.sectors!.gate, ok: false, labelled: 12, tasks: 20, sectors: 1 };
  render(<SectorGate v={{ ...v, m: buildModel({ ...v.m.d, sectors: { gate, axes: [], cross: [] } }) }} />);
  expect(screen.getByText(/12 of 20 tasks labelled, in 1 such domains/)).toBeTruthy();
});

it("offers every measure the stored sector cells carry, in the order the build wrote them", () => {
  const v = view();
  const [axis] = v.m.d.sectors!.axes;
  axis.cells.push({ config: v.m.order[0], term: "s1", key: "input_tokens", mean: 1200, n_tasks: 20, sd: null });
  const card = CARDS.find((c) => c.id === "sec-grid")!;
  expect(card.list!(v, null)).toEqual(["reward", "input_tokens"]);
});

it("heads its run group columns plainly and says model group on a model board", () => {
  const base = view();
  const v = { ...base, m: buildModel({ ...base.m.d, group: { ...base.m.d.group, kind: "model" } } as Board) };
  render(<SectorBalanced v={v} />);
  expect(screen.getAllByRole("columnheader")[0].textContent).toBe("Model group");
  expect(screen.getByText(/run by every compared model group/)).toBeTruthy();
});

/** The card beside the ring, which names the hovered or picked sector. */
const card = () => screen.getByRole("group", { name: "Sector shown" });
/** The ring chart's stand-in props, as `SectorMix` last handed them. */
const ring = () => echartProps.at(-1)!;
/** The slices of the ring last built, as the stand-in was handed them. */
const slices = () => ((handed.at(-1) as Built).opt.series as { data: { cfg: string; itemStyle: { borderWidth?: number } }[] }[])[0].data;

it("keys each sector's row by its ring colour, in the table's order", () => {
  const { container } = render(<SectorMix v={view()} />);
  const swatches = [...container.querySelectorAll("tbody i")].map((i) => (i as HTMLElement).style.backgroundColor);
  // The view's theme is light; jsdom reports a hex colour as rgb.
  expect(swatches).toEqual(SECTOR_HUES.light.slice(0, 3).map((h) => `rgb(${parseInt(h.slice(1, 3), 16)}, ${parseInt(h.slice(3, 5), 16)}, ${parseInt(h.slice(5, 7), 16)})`));
  expect(container.querySelector("i.bg-accent")).toBeNull();
});

it("draws the ring of every sector and the unlabelled beside the table at once, the task total in its middle", () => {
  render(<SectorMix v={view()} />);
  expect(screen.getByRole("img", { name: "What the benchmark is made of, by domain" }).getAttribute("data-rows")).toBe("4");
  expect(screen.getByRole("table")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Pie chart" })).toBeNull();
  // 20 + 8 + 3 sector tasks and 2 unlabelled.
  expect(screen.getByText("33").nextSibling?.textContent).toBe("tasks");
});

it("names the largest sector beside the ring until another is picked, with its meaning, tasks and share", () => {
  render(<SectorMix v={view()} />);
  expect(card().textContent).toBe("First sectorWhat the first sector covers.20 tasks · 61%");
  expect(slices().map((s) => s.itemStyle.borderWidth ?? 0)).toEqual([3, 0, 0, 0]);
  fireEvent.click(screen.getByRole("button", { name: "Second sector" }));
  expect(screen.getByRole("button", { name: "Second sector" }).getAttribute("aria-pressed")).toBe("true");
  expect(screen.getByRole("button", { name: "First sector" }).getAttribute("aria-pressed")).toBe("false");
  expect(card().textContent).toBe("Second sectorWhat the second sector covers.8 tasks · 24%");
  expect(slices().map((s) => s.itemStyle.borderWidth ?? 0)).toEqual([0, 3, 0, 0]);
});

it("names a sector beside the ring while its row is hovered or focused, then goes back to the pick", () => {
  render(<SectorMix v={view()} />);
  const third = screen.getByRole("button", { name: "Third sector" });
  fireEvent.mouseEnter(third);
  expect(card().textContent).toContain("Third sector3 tasks · 9.1%");
  fireEvent.mouseLeave(third);
  expect(card().textContent).toContain("First sector");
  fireEvent.focus(third);
  expect(card().textContent).toContain("Third sector");
  fireEvent.blur(third);
  expect(card().textContent).toContain("First sector");
});

it("names a slice's sector beside the ring while it is hovered, and picks it on a click", () => {
  render(<SectorMix v={view()} />);
  // A slice's event carries its sector key as `cfg`, which the ring resolves to the sector.
  expect(ring().configOf(undefined, undefined, "s2")).toBe("s2");
  act(() => ring().onHover!("s2"));
  expect(card().textContent).toContain("Second sector");
  act(() => ring().onHover!(null));
  expect(card().textContent).toContain("First sector");
  act(() => ring().onPick("s3"));
  expect(card().textContent).toContain("Third sector");
  expect(screen.getByRole("button", { name: "Third sector" }).getAttribute("aria-pressed")).toBe("true");
});

it("names a row's sector once it is focused, though a tap left a slice hovered, since a touch sends no mouseout", () => {
  render(<SectorMix v={view()} />);
  act(() => ring().onHover!("s2"));
  fireEvent.focus(screen.getByRole("button", { name: "Third sector" }));
  expect(card().textContent).toContain("Third sector");
  fireEvent.click(screen.getByRole("button", { name: "Third sector" }));
  fireEvent.blur(screen.getByRole("button", { name: "Third sector" }));
  expect(card().textContent).toContain("Third sector");
});

it("hands the ring the slice of the row hovered or focused to highlight, and none once it is left", () => {
  render(<SectorMix v={view()} />);
  expect(ring().highlight).toBeNull();
  fireEvent.mouseEnter(screen.getByRole("button", { name: "Third sector" }));
  expect(ring().highlight).toBe(2);
  fireEvent.mouseLeave(screen.getByRole("button", { name: "Third sector" }));
  expect(ring().highlight).toBeNull();
});

it("keeps the built ring when the board re-renders with the same data, so a hovered slice stays lit", () => {
  const v = view();
  const { rerender } = render(<SectorMix v={v} />);
  const first = handed.at(-1);
  expect(first).toMatchObject({ h: expect.any(Number) });
  const before = handed.length;
  rerender(<SectorMix v={v} />);
  expect(handed.length).toBeGreaterThan(before);
  expect(handed.at(-1)).toBe(first);
});

it("keeps the built ring when only the lineup or pass line changes, which the ring does not read", () => {
  const v = view();
  const { rerender } = render(<SectorMix v={v} />);
  const first = handed.at(-1);
  expect(first).toMatchObject({ h: expect.any(Number) });
  const before = handed.length;
  rerender(<SectorMix v={{ ...v, lineup: v.lineup.slice(0, 1), tau: "0.8" }} />);
  expect(handed.length).toBeGreaterThan(before);
  expect(handed.at(-1)).toBe(first);
});

it("says unlabelled tasks form the ring's No label slice, and are left out of the sector figures on an axis with no ring", () => {
  const v = view();
  const { rerender } = render(<SectorMix v={v} />);
  expect(screen.getByText(/2 tasks carry no label and form the grey "No label" slice/)).toBeTruthy();
  v.m.d.sectors!.axes[0].primaries = false;
  rerender(<SectorMix v={{ ...v }} />);
  expect(screen.getByText(/2 tasks carry no label and are left out of every sector figure/)).toBeTruthy();
});

it("says what a sector means on hover of its name in the table", () => {
  render(<SectorMix v={view()} />);
  expect(screen.getByTitle("What the first sector covers.").textContent).toContain("First sector");
});

it("says what a sector means on hover of its name in every card that names sectors", () => {
  const v = view();
  render(<SectorGrid v={v} metric="reward" />);
  expect(screen.getByTitle("What the first sector covers.").textContent).toBe("First sector");
  cleanup();
  render(<SectorMarks v={v} />);
  expect(screen.getByTitle("What the second sector covers.").textContent).toBe("Second sector");
  cleanup();
  render(<SectorRanks v={v} />);
  expect(screen.getAllByTitle(/What the (first|second) sector covers\./).map((e) => e.textContent)).toEqual(["Second sector", "First sector"]);
  cleanup();
  render(<SectorMix v={v} />);
  expect(screen.getByTitle("What the first sector covers.").textContent).toBe("First sector");
});

it("offers no ring on an axis without primaries, whose tasks count in several sectors", () => {
  const v = view();
  v.m.d.sectors!.axes[0].primaries = false;
  render(<SectorMix v={v} />);
  expect(screen.queryByRole("img")).toBeNull();
  expect(screen.queryByRole("group", { name: "Sector shown" })).toBeNull();
  expect(screen.getByRole("table")).toBeTruthy();
});

it("has no label columns: the table stops at the sector's tasks and share", () => {
  render(<SectorMix v={view()} />);
  expect(screen.getAllByRole("columnheader").map((h) => h.textContent)).toEqual(["Sector", "Tasks", "Share"]);
  expect(rows()[0]).toHaveLength(3);
  expect(screen.queryByText(/Unsure labels|Also tagged here/)).toBeNull();
  expect(screen.queryByRole("button", { name: /About/ })).toBeNull();
});

/** What a table card is handed to draw a chart with; the stand-in records the chart and says only its row count. */
const draw = (built: Built) => { handed.push(built); return <div role="img" aria-label="Bars" data-rows={(built.opt.series as { data: unknown[] }[])[0].data.length} />; };
/** The bars last drawn, as run group and value, best first. */
const bars = () => ((handed.at(-1) as Built).opt.series as { data: { cfg: string; value: number }[] }[])[0].data.map((d) => [d.cfg, d.value]);
/** The pair chips, in order. */
const chips = () => within(screen.getByRole("group", { name: "Domain and capability" })).getAllByRole("button");

it("offers a chip per domain and capability pair with its tasks, starts on the largest and draws its bars", () => {
  const v = view();
  render(<SectorScores v={v} scope="all" draw={draw} />);
  expect(chips().map((c) => [c.textContent, c.getAttribute("aria-pressed")])).toEqual([["First sector · First sector6", "true"], ["Second sector · First sector5", "false"]]);
  expect(bars()).toEqual([[v.m.order[0], 0.9]]);
  // The count is a word apart in the chip's name, so a screen reader never runs it into the capability.
  expect(screen.getByRole("button", { name: "Second sector · First sector, 5 tasks" })).toBe(chips()[1]);
});

it("describes each pair chip by both terms' definitions, which a title nested in a button never exposes", () => {
  render(<SectorScores v={view()} scope="lineup" draw={() => null} />);
  expect(screen.getByRole("button", { name: "Second sector · First sector, 5 tasks",
    description: "What the second sector covers. What the first capability covers." })).toBeTruthy();
});

it("names a pair's terms by the registry's labels when the board offers no axis for them", () => {
  render(<SectorScores v={view({ axes: false })} scope="lineup" draw={() => null} />);
  expect(screen.getByRole("button", { name: "Second sector · First sector, 5 tasks" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: /^s\d · s\d/ })).toBeNull();
});

it("redraws the bars for the pair clicked, best first, and leaves out a run group with no cell for the pair", () => {
  const v = view();
  const [a, b] = v.m.order;
  render(<SectorScores v={v} scope="all" draw={draw} />);
  expect(bars().map(([id]) => id)).not.toContain(b);
  fireEvent.click(chips()[1]);
  expect(chips().map((c) => c.getAttribute("aria-pressed"))).toEqual(["false", "true"]);
  expect(bars()).toEqual([[b, 0.7], [a, 0.4]]);
});

it("keeps the chosen pair when only the lineup or the pass line changes", () => {
  const v = view();
  const [a, b] = v.m.order;
  const { rerender } = render(<SectorScores v={v} scope="all" draw={draw} />);
  fireEvent.click(chips()[1]);
  rerender(<SectorScores v={{ ...v, lineup: [a], tau: "0.8" }} scope="all" draw={draw} />);
  expect(chips()[1].getAttribute("aria-pressed")).toBe("true");
  expect(bars()).toEqual([[b, 0.7], [a, 0.4]]);
});

it("follows the lineup as every ranked chart does: only its run groups under Lineup, every run group under All", () => {
  const v = view();
  const [a, b] = v.m.order;
  const only = { ...v, lineup: [b] };
  const { rerender } = render(<SectorScores v={v} scope="all" draw={draw} />);
  fireEvent.click(chips()[1]);
  rerender(<SectorScores v={only} scope="lineup" draw={draw} />);
  expect(bars()).toEqual([[b, 0.7]]);
  rerender(<SectorScores v={only} scope="all" draw={draw} />);
  expect(bars()).toEqual([[b, 0.7], [a, 0.4]]);
});

it("falls back to the first pair when the chosen one is gone after a rebuild", () => {
  const v = view();
  const { rerender } = render(<SectorScores v={v} scope="all" draw={draw} />);
  fireEvent.click(chips()[1]);
  const [first] = v.m.d.sectors!.cross;
  rerender(<SectorScores v={{ ...v, m: buildModel({ ...v.m.d, sectors: { ...v.m.d.sectors!, cross: [first] } } as Board) }} scope="all" draw={draw} />);
  expect(chips().map((c) => [c.textContent, c.getAttribute("aria-pressed")])).toEqual([["First sector · First sector6", "true"]]);
  expect(bars()).toEqual([[v.m.order[0], 0.9]]);
});

it("says what each half of a pair means on hover of its name", () => {
  render(<SectorScores v={view()} scope="all" draw={draw} />);
  const [first] = chips();
  expect(within(first).getByTitle("What the first sector covers.").textContent).toBe("First sector");
  expect(within(first).getByTitle("What the first capability covers.").textContent).toBe("First sector");
});

it("says no pair reaches five tasks, and draws nothing, when the board has none", () => {
  const v = view();
  render(<SectorScores v={{ ...v, m: buildModel({ ...v.m.d, sectors: { ...v.m.d.sectors!, cross: [] } } as Board) }} scope="all" draw={draw} />);
  expect(screen.getByText("No pair of a domain and a capability has five or more tasks on this board.")).toBeTruthy();
  expect(screen.queryByRole("button")).toBeNull();
  expect(screen.queryByRole("img")).toBeNull();
});

it("registers the scores card right after the composition card, shown only past the sector gate, and draws through the board's chart", () => {
  const v = view();
  const ids = CARDS.map((c) => c.id);
  expect(ids[ids.indexOf("sec-mix") + 1]).toBe("sec-scores");
  const card = CARDS.find((c) => c.id === "sec-scores")!;
  expect(card.title).toBe("Scores by domain and capability");
  expect(card.scope).toBe(true);
  expect(card.sub(v, "", "0.5")).toBe("Mean reward per run group; only pairs of five or more tasks are drawn.");
  expect(card.show!(v, null)).toBe(true);
  const closed = buildModel({ ...v.m.d, sectors: { ...v.m.d.sectors!, gate: { ...v.m.d.sectors!.gate, ok: false } } } as Board);
  expect(card.show!({ ...v, m: closed }, null)).toBe(false);
  render(<>{card.table!(v, { scope: "all", metric: "", tau: "0.5" }, null, draw)}</>);
  expect(chips()).toHaveLength(2);
  expect(screen.getByRole("img", { name: "Bars" }).getAttribute("data-rows")).toBe("1");
});
