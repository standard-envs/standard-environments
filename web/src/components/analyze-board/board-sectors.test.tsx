import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { buildModel } from "./board-model";
import type { View } from "./board-charts";
import { SectorBalanced, SectorGate, SectorGrid, SectorMarks, SectorMix, SectorRanks } from "./board-sectors";
import { CARDS } from "./board-cards";
import stored from "./fixtures/stored-board.json";
import type { Board } from "@/data/analyze-board";

afterEach(cleanup);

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
