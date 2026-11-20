import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { alone, MetricChips } from "./analyze-board";
import { buildModel, fmt, signed } from "./board-model";
import { timeTick, type View } from "./board-charts";
import { DuplicatePairs, JudgesCompared, TaskTable, ToolTable, WeakTasks } from "./board-tables";
import { CARDS, type Card } from "./board-cards";
import stored from "./fixtures/stored-board.json";
import type { Board } from "@/data/analyze-board";

afterEach(cleanup);

/** A view over the stored fixture with every run group in the lineup, optionally patched. */
function view(patch: Partial<Board> = {}): View {
  const m = buildModel({ ...(stored as unknown as Board), ...patch });
  return { m, lineup: m.order, T: {} as View["T"], tau: "0.5", colorOf: () => "#3fa7d6" };
}

it("prints a billion tokens as 1.0B, not 1000.0M", () => {
  expect(fmt("tokens", 1.2e9)).toBe("1.2B");
  expect(fmt("tokens", 327_537_969)).toBe("327.5M");
});

it("prints a gap that rounds to zero without a sign", () => {
  expect(signed(-0.001)).toBe("0.00");
  expect(signed(0.09)).toBe("+0.09");
});

it("prints plain values at one precision", () => {
  expect(fmt("plain", 1)).toBe("1.00");
  expect(fmt("plain", 2.365)).toBe("2.37");
});

it("ticks time in minutes and hours", () => {
  expect(timeTick(60)).toBe("1 min");
  expect(timeTick(3600)).toBe("1 h");
  expect(timeTick(216000)).toBe("60 h");
});

it("spans a half-width card that has no neighbour in its row", () => {
  const card = (id: string, wide = false) => ({ id, wide }) as Card;
  const cards = [card("a"), card("b"), card("c"), card("w", true), card("d")];
  expect(cards.map((_, i) => alone(cards, i))).toEqual([false, false, true, false, true]);
});

it("opens a task table on the task where the run groups differ most", () => {
  const v = view();
  const ids = v.m.order;
  const gap = (t: string) => { const xs = ids.flatMap((id) => v.m.cell("reward", id, t)?.mean ?? []); return Math.max(...xs) - Math.min(...xs); };
  const widest = [...v.m.tasks].filter((t) => ids.filter((id) => v.m.cell("reward", id, t)).length > 1).sort((a, b) => gap(b) - gap(a))[0];
  render(<TaskTable v={v} metric="reward" ids={ids} />);
  const [, first] = screen.getAllByRole("row");
  expect(within(first).getAllByRole("cell")[0].getAttribute("title")).toBe(v.m.taskName(widest));
});

it("ranks a task where one run group spent nothing by the difference, not a missing ratio", () => {
  // 13 cost cells on the 2026-11-04 production copy are $0: a ratio to zero would drop the task.
  const base = view();
  const target = "dev-contributor/t-af76ff";
  const cells = base.m.d.cells.map((c) => c.key === "cost_usd" && c.task === target ? { ...c, mean: c.config === "c0" ? 0 : 2 } : c);
  const v = view({ cells });
  render(<TaskTable v={v} metric="cost_usd" ids={v.m.order} />);
  const [, first] = screen.getAllByRole("row");
  const tds = within(first).getAllByRole("cell");
  expect(tds[0].getAttribute("title")).toBe(v.m.taskName(target));
  expect(tds[tds.length - 1].textContent).not.toBe("–");
});

it("falls back to the opening order when a new measure lacks the picked one", () => {
  const v = view();
  const { rerender } = render(<TaskTable v={v} metric="reward" ids={v.m.order} />);
  fireEvent.click(screen.getByRole("button", { name: "Lowest first" }));
  // cached_tokens has no better direction, so its table offers no "Lowest first".
  rerender(<TaskTable v={v} metric="cached_tokens" ids={v.m.order} />);
  const pressed = within(screen.getByRole("group", { name: "Order" })).getAllByRole("button").filter((b) => b.getAttribute("aria-pressed") === "true");
  expect(pressed.map((b) => b.textContent)).toEqual(["Where they differ most"]);
});

it("finds a task by name and shows every task on request", () => {
  const v = view();
  render(<TaskTable v={v} metric="reward" ids={v.m.order} />);
  const target = v.m.tasks[v.m.tasks.length - 1];
  fireEvent.change(screen.getByLabelText("Search tasks"), { target: { value: v.m.taskName(target) } });
  expect(screen.getAllByRole("row").slice(1).map((r) => within(r).getAllByRole("cell")[0].getAttribute("title"))).toContain(v.m.taskName(target));
});

it("says when no task's discrimination can be significant at this group count", () => {
  const v = view();
  const tasks = v.m.tasks.map((task) => ({ task, field_mean: 0.5, spread: 0.2, discrimination: 0.5, discrimination_significant: false, saturated: false }));
  const w = view({ stats: { ...v.m.d.stats, tasks } });
  render(<WeakTasks v={w} />);
  expect(screen.getByText(/None is significant/)).toBeTruthy();
});

it("counts the tasks that discriminate, and the saturated ones among those with none, once each", () => {
  const v = view();
  const [a, b, c] = v.m.tasks;
  const row = (task: string, discrimination: number | null, saturated: boolean) => ({ task, field_mean: 0.5, spread: 0.2, discrimination, saturated });
  const tasks = [row(a, 0.1, false), row(b, 0.6, false), row(c, null, true)];
  render(<WeakTasks v={view({ stats: { ...v.m.d.stats, tasks } })} />);
  expect(screen.getByText(/^2 of 3 tasks discriminate, 1 of them below 0\.2; 1 has none, saturated\./)).toBeTruthy();
});

it("lists task pairs at the duplicate line, strongest first", () => {
  const v = view();
  const [a, b, c] = v.m.tasks;
  const w = view({ stats: { ...v.m.d.stats, task_corr: [{ a, b, r: 0.91 }, { a, b: c, r: 0.97 }, { a: b, b: c, r: 0.2 }],
    task_corr_marks: { threshold: 0.9, groups: 5, pairs: 3, chance: 0.4, marks: [[a, c]] } } });
  render(<DuplicatePairs v={w} />);
  const rows = screen.getAllByRole("row").slice(1);
  expect(rows).toHaveLength(2);
  expect(within(rows[0]).getAllByRole("cell")[1].textContent).toBe("0.97");
  expect(within(rows[0]).getAllByRole("cell")[2].textContent).toBe("yes");
});

it("names each tool a run group called, busiest first, and its MCP servers apart", () => {
  const v = view();
  const [a, b] = v.m.order;
  const row = (config: string, kind: "tool" | "server", name: string, per: number) => ({ config, kind, name, class: kind === "tool" ? "run" : undefined, calls: per * 10, trials: 5, traced: 10, per_trial: per });
  const w = view({ tool_names: [row(a, "tool", "exec_command", 1.3), row(b, "tool", "exec_command", 4), row(a, "tool", "read_file", 2.7), row(a, "server", "enterprise_matter", 0.3)] });
  render(<ToolTable v={w} ids={[a, b]} />);
  const rows = screen.getAllByRole("row").slice(1).map((r) => within(r).getAllByRole("cell").map((c) => c.textContent));
  expect(rows).toEqual([["exec_command", "run", "1.3", "4.0"], ["read_file", "run", "2.7", "–"]]);
  fireEvent.click(screen.getByRole("button", { name: "MCP servers" }));
  expect(screen.getAllByRole("row").slice(1).map((r) => within(r).getAllByRole("cell")[0].textContent)).toEqual(["enterprise_matter"]);
});

it("compares two judges and a judge against itself, and names the run groups that carry them", () => {
  const v = view();
  const [a] = v.m.order;
  const judging = { judges: [{ judge: "claude-code claude-haiku-5-5", grades: 200, runs: 200 }, { judge: "codex gpt-6-luna", grades: 175, runs: 39 }],
    pairs: [{ a: "claude-code claude-haiku-5-5", b: "codex gpt-6-luna", runs: 39, mean_diff: -0.0888, mae: 0.116, r: 0.656, rho: 0.566 }],
    retest: [{ judge: "codex gpt-6-luna", runs: 34, grades: 170, sd: 0.118, same: 0, r: 0.581, rho: 0.602 }], fleiss: null, groups: [{ config: a, runs: 9 }] };
  render(<JudgesCompared v={view({ stats: { ...v.m.d.stats, judging } })} />);
  const cells = screen.getAllByRole("row").map((r) => within(r).queryAllByRole("cell").map((c) => c.textContent));
  expect(cells).toContainEqual(["claude-code claude-haiku-5-5 · codex gpt-6-luna", "39", "-0.09", "0.12", "0.66", "0.57"]);
  expect(cells).toContainEqual(["codex gpt-6-luna", "34", "170", "0.12", "0%", "0.58"]);
  expect(screen.getByText(new RegExp(`${v.m.label[a]} \\(9\\)`))).toBeTruthy();
});

/** Hides the BYOK route in each judge table without changing the raw judge identities. */
function showsByokJudgeNamesWithoutRoutePrefix() {
  const v = view();
  const raw = "openai/byok/anthropic/claude-haiku-5-5 task_default medium";
  const shown = "anthropic/claude-haiku-5-5 task_default medium";
  const other = "codex gpt-6-luna";
  const judging = {
    judges: [{ judge: raw, grades: 2, runs: 1 }],
    pairs: [
      { a: raw, b: other, runs: 1, mean_diff: 0.1, mae: 0.1, r: 0.5, rho: 0.5 },
    ],
    retest: [{ judge: raw, runs: 1, grades: 2, sd: 0.1, same: 0.5, r: 0.5, rho: 0.5 }],
    fleiss: null,
    groups: [],
  };
  render(<JudgesCompared v={view({ stats: { ...v.m.d.stats, judging } })} />);
  const [judges, pairs, retests] = screen.getAllByRole("table");

  expect(within(judges).getByText(shown)).toBeTruthy();
  expect(within(pairs).getByText(`${shown} · ${other}`)).toBeTruthy();
  expect(within(retests).getByText(shown)).toBeTruthy();
  expect(screen.queryByText(raw)).toBeNull();
  expect([
    judging.judges[0].judge,
    judging.pairs[0].a,
    judging.retest[0].judge,
  ]).toEqual([raw, raw, raw]);
}

it("hides the OpenAI BYOK route in all judge tables", showsByokJudgeNamesWithoutRoutePrefix);

it("prints a rare-event rate as a percent", () => {
  expect(fmt("percent", 0.014)).toBe("1.4%");
  expect(fmt("percent", 0.25)).toBe("25%");
  expect(fmt("percent", 0)).toBe("0%");
});

it("says when the worst fifth of tasks scores about 0 for every run group", () => {
  const v = view();
  const card = CARDS.find((c) => c.id === "r-measures")!;
  const config = (x: number) => Object.fromEntries(Object.entries(v.m.d.stats.config).map(([id, r]) => [id, { ...r, cvar20: x }]));
  expect(card.sub!(view({ stats: { ...v.m.d.stats, config: config(0.004) } }), "cvar20", "0.5")).toMatch(/scores about 0 for every run group/);
  expect(card.sub!(view({ stats: { ...v.m.d.stats, config: config(0.3) } }), "cvar20", "0.5")).not.toMatch(/scores about 0/);
});

it("offers each grader's own measures apart, with how many tasks record them", () => {
  const v = view();
  const [a] = v.m.order;
  const [t0] = v.m.tasks;
  const cell = { ...v.m.d.cells.find((c) => c.key === "reward")!, config: a, task: t0, key: "reward:recall" };
  const w = view({ cells: [...v.m.d.cells, cell] });
  render(<MetricChips v={w} list={["reward", "reward:recall"]} metric="reward" choose={() => {}} />);
  expect(screen.getByRole("group", { name: "Grader measures" }).textContent).toContain(`1/${w.m.tasks.length}`);
  expect(screen.getByRole("group", { name: "Metric" }).textContent).not.toContain("recall");
});
