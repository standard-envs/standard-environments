import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { boardSchema } from "@/data/analyze-board";
import { buildModel } from "./board-model";
import { CoverBars, PassBars, ReferenceJudgeBars, TaskBars } from "./board-bars";
import type { Built, View } from "./chart-primitives";
import stored from "./fixtures/stored-board.json";

const T = { ink: "#000", muted: "#666", rule: "#ccc", panel: "#fff", bg: "#fff", grey: "#999", dot: "#333", font: "sans-serif", mono: "monospace" };
// Every chart a picker handed the card's `draw`, in render order.
const drawn: Built[] = [];
/** The card's `draw` stand-in: it keeps the chart, since charts draw on canvas, which jsdom lacks. */
const draw = (built: Built) => { drawn.push(built); return null; };

afterEach(() => { cleanup(); drawn.length = 0; });

/** The stored board with *patch* applied, viewed with every configuration in the lineup. */
function patched(patch: Record<string, unknown> = {}): View {
  const m = buildModel(boardSchema.parse({ ...stored, ...patch }));
  return { m, lineup: [...m.ids], colorOf: () => "#3fa7d6", T, tau: "0.5" };
}

/** The last chart drawn, as run group and value per bar, left to right. */
const bars = () => ((drawn.at(-1)!.opt.series as { data: { cfg: string; value: number }[] }[])[0].data.map((d) => [d.cfg, d.value]));
/** The last figure drawn in place of one bar, as its name and printed value. */
const figure = () => { const { name, values } = drawn.at(-1)!.figure!; return [name, values[0][1]]; };
/** The stored mean reward of each run group on *task*, best first, as By task's bars draw it. */
const means = (task: string) => stored.cells.filter((c) => c.key === "reward" && c.task === task).map((c) => [c.config, c.mean]).sort((a, b) => (b[1] as number) - (a[1] as number));
/** The task select and its options' tasks, in order. */
const taskSelect = () => screen.getByRole("combobox", { name: "Task" }) as HTMLSelectElement;
const options = () => [...taskSelect().options].map((o) => o.value);
const [t0, t1, t2] = stored.tasks.map((t) => t.task);

it("opens By task's chart on the typical task, lists the widest gap first, and redraws the task picked", () => {
  // The board's first two tasks trade rewards, so its widest gap is on its second task.
  const swap = (c: (typeof stored.cells)[number]) => (c.key !== "reward" ? c : { ...c, task: ({ [t0]: t1, [t1]: t0 })[c.task] ?? c.task });
  render(<TaskBars v={patched({ cells: stored.cells.map(swap) })} metric="reward" draw={draw} />);
  // Rewards 1.0 and 0.4 differ by 0.6 there and by 0.2 on the others, which keep the board's task order.
  expect(options()).toEqual([t1, t0, t2]);
  // The groups' medians are 0.6 and 0.4, which the third task holds exactly.
  expect(taskSelect().value).toBe(t2);
  expect(bars()).toEqual(means(t2));
  fireEvent.change(taskSelect(), { target: { value: t1 } });
  expect(bars()).toEqual(means(t0));
});

it("narrows the task select to the search, picks its first match, and draws no bars when nothing matches", () => {
  render(<TaskBars v={patched()} metric="reward" draw={draw} />);
  const search = screen.getByRole("searchbox", { name: "Find a task" });
  expect(search).toHaveClass("input");
  expect(taskSelect()).toHaveClass("input");
  fireEvent.change(search, { target: { value: stored.tasks[1].name.slice(-4).toUpperCase() } });
  expect(options()).toEqual([t1]);
  expect(bars()).toEqual(means(t1));
  const before = drawn.length;
  fireEvent.change(search, { target: { value: "no such task" } });
  expect(screen.getByText("No task matches the search.")).toBeTruthy();
  expect(taskSelect().disabled).toBe(true);
  expect(drawn.length).toBe(before);
});

it("asks for a run group when the lineup is empty, rather than drawing an empty task", () => {
  render(<TaskBars v={{ ...patched(), lineup: [] }} metric="reward" draw={draw} />);
  expect(screen.getByText("Add a run group to see it task by task.")).toBeTruthy();
  expect(drawn).toEqual([]);
});

it("says no values are recorded when the board has the measure but no lineup run group does, rather than blaming the search", () => {
  // Only c0 has reward cells, and the lineup holds c1 alone.
  const v = patched({ cells: stored.cells.filter((c) => c.key !== "reward" || c.config === "c0") });
  render(<TaskBars v={{ ...v, lineup: ["c1"] }} metric="reward" draw={draw} />);
  expect(screen.getByText("No values recorded for this measure.")).toBeTruthy();
  expect(screen.queryByText("No task matches the search.")).toBeNull();
  expect(drawn).toEqual([]);
});

it("offers only tasks matching the current search outside the lineup", () => {
  const v = patched({ cells: stored.cells.filter((c) => c.key !== "reward" || c.config === "c0") });
  const { rerender } = render(<TaskBars v={{ ...v, lineup: ["c1"], showAll: () => undefined }} metric="reward" draw={draw} />);
  const search = screen.getByRole("searchbox");
  fireEvent.change(search, { target: { value: "no such task" } });
  expect(screen.queryByRole("button", { name: "Show all" })).toBeNull();
  fireEvent.change(search, { target: { value: v.m.taskName(t1) } });
  expect(screen.getByRole("button", { name: "Show all" })).toBeVisible();
  rerender(<TaskBars v={{ ...v, lineup: ["c1"], showAll: () => undefined }} metric="missing" draw={draw} />);
  expect(screen.queryByRole("button", { name: "Show all" })).toBeNull();
});

it("opens Coverage at the line 0.50 in a select of every stored line, and redraws the shares at the line picked", () => {
  render(<CoverBars v={patched()} draw={draw} />);
  const select = screen.getByRole("combobox", { name: "Line τ" }) as HTMLSelectElement;
  expect(select.options).toHaveLength(21);
  expect(select.selectedOptions[0].textContent).toBe("0.50");
  /** Each run group's stored share at line *tau*, best first. */
  const shares = (tau: string) => Object.entries(stored.stats.config).map(([id, s]) => [id, (s.cover as Record<string, number>)[tau]]).sort((a, b) => (b[1] as number) - (a[1] as number));
  expect(bars()).toEqual(shares("0.5"));
  fireEvent.change(select, { target: { value: "1.0" } });
  expect(bars()).toEqual(shares("1.0"));
});

/** The stored board where c0 reran every task three times and c1 twice, with their rates at the line 0.5. */
function rerun(): View {
  const config = stored.stats.config as Record<string, (typeof stored.stats.config)["c0"]>;
  /** *id*'s stored stats with pass@k rates *at* and pass^k rates *hat* at the line 0.5. */
  const withRates = (id: string, at: Record<string, number>, hat: Record<string, number>) =>
    ({ ...config[id], k_min: Object.keys(at).length, pass: { ...config[id].pass, "0.5": { ...config[id].pass["0.5"], k: Object.keys(at).length, pass_at_k: at, pass_hat_k: hat } } });
  return patched({ stats: { ...stored.stats, config: { c0: withRates("c0", { 1: 0.5, 2: 0.7, 3: 0.8 }, { 1: 0.5, 2: 0.3, 3: 0.2 }), c1: withRates("c1", { 1: 0.4, 2: 0.6 }, { 1: 0.4, 2: 0.25 }) } } });
}

it("opens pass@k on the largest k every reran run group stores, and redraws on the pass^k switch and the k picked", () => {
  render(<PassBars v={rerun()} tau="0.5" draw={draw} />);
  const ks = () => within(screen.getByRole("group", { name: "Attempts k" })).getAllByRole("button").map((b) => [b.textContent, b.getAttribute("aria-pressed")]);
  expect(ks()).toEqual([["1", "false"], ["2", "true"], ["3", "false"]]);
  expect(bars()).toEqual([["c0", 0.7], ["c1", 0.6]]);
  fireEvent.click(screen.getByRole("button", { name: "pass^k" }));
  expect(bars()).toEqual([["c0", 0.3], ["c1", 0.25]]);
  fireEvent.click(screen.getByRole("button", { name: "3" }));
  expect(drawn.at(-1)!.figure!.config).toBe("c0");
  expect(figure()[1]).toBe("0.20");
});

it("lets the viewer pick a named reference judge and switch between ROC-AUC, Precision and Recall", () => {
  const judging = {
    judges: [{ judge: "codex gpt-6-luna", grades: 5, runs: 5 }, { judge: "claude-code claude-haiku-5-5", grades: 5, runs: 5 }],
    pairs: [],
    retest: [],
    fleiss: null,
    groups: [],
    reference_agreement: [
      {
        reference: "claude-code claude-haiku-5-5",
        threshold: 0.5,
        candidates: [{ judge: "codex gpt-6-luna", runs: 5, reference_positive: 3, reference_negative: 2, roc_auc: 0.5, precision: 0.67, recall: 0.67 }],
      },
      {
        reference: "codex gpt-6-luna",
        threshold: 0.5,
        candidates: [{ judge: "claude-code claude-haiku-5-5", runs: 5, reference_positive: 3, reference_negative: 2, roc_auc: 0.75, precision: null, recall: 0.0 }],
      },
    ],
  };
  render(<ReferenceJudgeBars v={patched({ stats: { ...stored.stats, judging } })} draw={draw} />);
  const select = screen.getByRole("combobox", { name: "Reference judge" }) as HTMLSelectElement;
  expect([...select.options].map((o) => o.value)).toEqual(["claude-code claude-haiku-5-5", "codex gpt-6-luna"]);
  expect(figure()).toEqual(["codex gpt-6-luna", "0.50"]);

  fireEvent.click(screen.getByRole("button", { name: "Precision" }));
  expect(figure()).toEqual(["codex gpt-6-luna", "0.67"]);

  fireEvent.change(select, { target: { value: "codex gpt-6-luna" } });
  expect(drawn.at(-1)!.empty).toContain("Precision is unavailable");
  fireEvent.click(screen.getByRole("button", { name: "ROC-AUC" }));
  expect(figure()).toEqual(["claude-code claude-haiku-5-5", "0.75"]);
  expect(screen.getByText("Ref ≥ 0.50")).toBeTruthy();
  expect(screen.getByText("Ref < 0.50")).toBeTruthy();
  expect(screen.getByText("–")).toBeTruthy();
});
