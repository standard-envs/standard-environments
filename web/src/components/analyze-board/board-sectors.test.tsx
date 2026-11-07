import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { buildModel } from "./board-model";
import type { View } from "./board-charts";
import { SectorBalanced, SectorGate, SectorGrid, SectorMarks, SectorMix, SectorRanks } from "./board-sectors";
import { CARDS } from "./board-cards";
import stored from "./fixtures/stored-board.json";
import type { Board } from "@/data/analyze-board";

// Every chart option the stand-in was handed, in render order, so a test can tell a rebuild from a reuse.
const handed = vi.hoisted(() => [] as unknown[]);
vi.mock("./echart", () => ({
  /** Charts draw on canvas, which jsdom lacks; the view's own logic is what is tested. */
  EChart: ({ label, built }: { label: string; built: { opt?: { series?: { data?: unknown[] }[] } } }) => {
    handed.push(built);
    return <div role="img" aria-label={label} data-rows={built.opt?.series?.[0]?.data?.length} />;
  },
}));

// The taxonomy registry the board reads definitions from, shaped as `fetchTaxonomyRegistry` returns it.
// One object across renders, as react-query returns its cached data.
const registry = vi.hoisted(() => ({ data: { version: "v1", axes: [
  { axis: "domain", maxSelections: 3, requiresPrimary: true, terms: [{ key: "s1", label: "First sector", definition: "What the first sector covers." },
    { key: "s2", label: "Second sector", definition: "What the second sector covers." }] },
  { axis: "capability", maxSelections: 5, requiresPrimary: true, terms: [{ key: "s1", label: "First sector", definition: "What the first capability covers." }] }] } }));
vi.mock("@/data/custom-benchmarks-hooks", () => ({ useTaxonomyRegistry: () => registry }));

afterEach(() => { cleanup(); handed.length = 0; });

/** The stored fixture with a sector section shaped as `analyze_sectors` writes it. */
function view(): View {
  const base = stored as unknown as Board;
  const [a, b] = base.configurations.map((c) => c.key);
  const term = (key: string, label: string, tasks: number) => ({ key, label, tasks, thin: tasks < 5, task_keys: [], low_confidence: 1, also: 0 });
  const axis = (name: string) => ({
    axis: name, primaries: true, unlabelled: 2, overall_order: [a, b],
    terms: [term("s1", "First sector", 20), term("s2", "Second sector", 8), term("s3", "Third sector", 3)],
    cells: [{ config: a, term: "s1", key: "reward", mean: 0.8, n_tasks: 20, sd: 0.1, lo: 0.75, hi: 0.85 }, { config: b, term: "s1", key: "reward", mean: 0.6, n_tasks: 20, sd: 0.1 },
      { config: a, term: "s2", key: "reward", mean: 0.3, n_tasks: 8, sd: 0.1 }, { config: b, term: "s2", key: "reward", mean: 0.7, n_tasks: 8, sd: 0.1 }],
    marks: [{ config: a, term: "s2", diff: -0.4, p: 0.001, q: 0.002, mark: "weak" as const, contrasts: 2 }, { config: a, term: "s1", diff: 0.1, p: 0.4, q: 0.4, mark: null, contrasts: 2 }],
    ranks: [{ term: "s1", order: [a, b], shared: 20, tau: 1, reversal: false }, { term: "s2", order: [b, a], shared: 8, tau: -1, reversal: true }],
    balanced: [{ config: a, micro: 0.67, macro: 0.55, sectors: 2 }, { config: b, micro: 0.63, macro: 0.65, sectors: 2 }],
  });
  const sectors = { gate: { ok: true, tasks: 33, labelled: 31, sectors: 2, min_tasks: 30, min_sectors: 3, thin: 5 }, axes: [axis("domain"), axis("capability")],
    cross: [{ domain: "s1", capability: "s1", tasks: 6, cells: [{ config: a, mean: 0.9 }] }] };
  const m = buildModel({ ...base, sectors });
  return { m, lineup: m.order, T: {} as View["T"], tau: "0.5", colorOf: () => "#3fa7d6" };
}

/** Each body row's cells as text. */
const rows = () => screen.getAllByRole("row").slice(1).map((r) => within(r).getAllByRole("cell").map((c) => c.textContent));

it("shows each sector's tasks and share, marks the thin one, and drills into capability", () => {
  const v = view();
  render(<SectorMix v={v} />);
  expect(rows().map((r) => r.slice(0, 2))).toEqual([["First sector", "20"], ["Second sector", "8"], ["Third sectorthin", "3"]]);
  expect(screen.getByText(/2 tasks carry no label/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Capability inside each domain" }));
  expect(rows()[0].slice(0, 3)).toEqual(["First sector · First sector", "6", "0.90"]);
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

it("draws each share bar against the largest sector", () => {
  const v = view();
  const { container } = render(<SectorMix v={v} />);
  const widths = [...container.querySelectorAll("i.bg-accent")].map((i) => (i as HTMLElement).style.width);
  expect(widths).toEqual(["120px", "48px", "18px"]);
});


it("swaps the composition table for a pie of every sector and the unlabelled, and back", () => {
  render(<SectorMix v={view()} />);
  fireEvent.click(screen.getByRole("button", { name: "Pie chart" }));
  expect(screen.getByRole("img", { name: "What the benchmark is made of, by domain" }).getAttribute("data-rows")).toBe("4");
  const legend = within(screen.getByRole("list", { name: "Sectors in the pie" })).getAllByRole("listitem").map((li) => li.textContent);
  expect(legend).toEqual(["First sector61%", "Second sector24%", "Third sector9.1%", "No label6.1%"]);
  expect(screen.queryByRole("table")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Capability inside each domain" }));
  expect(screen.queryByRole("img")).toBeNull();
  expect(screen.getByRole("button", { name: "Pie chart" }).getAttribute("aria-pressed")).toBe("false");
  fireEvent.click(screen.getByRole("button", { name: "Pie chart" }));
  fireEvent.click(screen.getByRole("button", { name: "Pie chart" }));
  expect(screen.getByRole("table")).toBeTruthy();
});

it("keeps the built pie when the board re-renders with the same data, so an open hover card stays", () => {
  const v = view();
  const { rerender } = render(<SectorMix v={v} />);
  fireEvent.click(screen.getByRole("button", { name: "Pie chart" }));
  const first = handed.at(-1);
  expect(first).toMatchObject({ h: expect.any(Number) });
  const before = handed.length;
  rerender(<SectorMix v={v} />);
  expect(handed.length).toBeGreaterThan(before);
  expect(handed.at(-1)).toBe(first);
});

it("keeps the built pie when only the lineup or pass line changes, which the pie does not read", () => {
  const v = view();
  const { rerender } = render(<SectorMix v={v} />);
  fireEvent.click(screen.getByRole("button", { name: "Pie chart" }));
  const first = handed.at(-1);
  expect(first).toMatchObject({ h: expect.any(Number) });
  const before = handed.length;
  rerender(<SectorMix v={{ ...v, lineup: v.lineup.slice(0, 1), tau: "0.8" }} />);
  expect(handed.length).toBeGreaterThan(before);
  expect(handed.at(-1)).toBe(first);
});

it("says unlabelled tasks form the pie's No label slice, and are left out of the sector figures elsewhere", () => {
  render(<SectorMix v={view()} />);
  expect(screen.getByText(/2 tasks carry no label and are left out of every sector figure/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Pie chart" }));
  expect(screen.getByText(/2 tasks carry no label and form the grey "No label" slice/)).toBeTruthy();
  expect(screen.queryByText(/left out of every sector figure/)).toBeNull();
});

it("says what a sector means on hover of its name, in the table and in the pie's legend", () => {
  render(<SectorMix v={view()} />);
  expect(screen.getByTitle("What the first sector covers.").textContent).toContain("First sector");
  fireEvent.click(screen.getByRole("button", { name: "Pie chart" }));
  const legend = within(screen.getByRole("list", { name: "Sectors in the pie" }));
  expect(legend.getByTitle("What the first sector covers.").textContent).toContain("First sector");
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
  fireEvent.click(screen.getByRole("button", { name: "Capability inside each domain" }));
  expect(screen.getByTitle("What the first sector covers.").textContent).toBe("First sector");
  expect(screen.getByTitle("What the first capability covers.").textContent).toBe("First sector");
});

it("offers no pie on an axis without primaries, whose tasks count in several sectors", () => {
  const v = view();
  v.m.d.sectors!.axes[0].primaries = false;
  render(<SectorMix v={v} />);
  expect(screen.queryByRole("button", { name: "Pie chart" })).toBeNull();
  expect(screen.getByRole("table")).toBeTruthy();
});

it("names the label columns plainly and says what each counts", () => {
  render(<SectorMix v={view()} />);
  // Each header holds its "?" card, so its text starts with the column's name.
  const heads = screen.getAllByRole("columnheader").map((h) => h.textContent ?? "");
  expect(heads[3].startsWith("Unsure labels")).toBe(true);
  expect(heads[4].startsWith("Also tagged here")).toBe(true);
  expect(screen.getByRole("button", { name: "About Unsure labels" })).toBeTruthy();
  expect(screen.getAllByRole("tooltip")[0].textContent).toContain("under 75% confidence");
});
