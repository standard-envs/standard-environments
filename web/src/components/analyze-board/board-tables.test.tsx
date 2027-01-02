import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { alone } from "./analyze-board";
import { buildModel, fmt, signed } from "./board-model";
import { timeTick } from "./board-charts";
import type { View } from "./chart-primitives";
import { JudgesCompared, TaskTable, ToolTable, WeakTasks } from "./board-tables";
import { Table } from "./board-ui";
import type { Card } from "./board-cards";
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
  expect(screen.getByRole("textbox")).toHaveClass("input");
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

it("reports a search miss without claiming nothing was recorded after the scope narrows", () => {
  const base = view();
  const v = view({ cells: base.m.d.cells.filter((c) => c.config === "c1") });
  const { rerender } = render(<TaskTable v={v} metric="reward" ids={v.m.order} />);
  fireEvent.change(screen.getByLabelText("Search tasks"), { target: { value: "absent" } });
  rerender(<TaskTable v={{ ...v, lineup: ["c0"], showAll: () => undefined }} metric="reward" ids={["c0"]} />);
  expect(screen.getByText(/0 of 0 tasks match/)).toBeVisible();
  expect(screen.queryByText(/No values recorded/)).toBeNull();
  expect(screen.queryByRole("button", { name: "Show all" })).toBeNull();
});

it("keeps a task search editable when Lineup clears and offers All only for matching cells", () => {
  const v = view();
  const { rerender } = render(<TaskTable v={v} metric="reward" ids={v.m.order} />);
  fireEvent.change(screen.getByLabelText("Search tasks"), { target: { value: "absent" } });
  rerender(<TaskTable v={{ ...v, lineup: [], showAll: () => undefined }} metric="reward" ids={[]} />);
  expect(screen.queryByRole("button", { name: "Show all" })).toBeNull();
  fireEvent.change(screen.getByLabelText("Search tasks"), { target: { value: v.m.taskName(v.m.tasks[0]) } });
  expect(screen.getByRole("button", { name: "Show all" })).toBeVisible();
  expect(screen.queryByRole("table")).toBeNull();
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

it("names each tool a run group called, busiest first, and its MCP servers apart", () => {
  const v = view();
  const [a, b] = v.m.order;
  const row = (config: string, kind: "tool" | "server", name: string, per: number) => ({ config, kind, name, class: kind === "tool" ? "run" : undefined, calls: per * 10, trials: 5, traced: 10, per_trial: per });
  const w = view({ tool_names: [row(a, "tool", "exec_command", 1.3), row(b, "tool", "exec_command", 4), row(a, "tool", "read_file", 2.7), row(a, "server", "enterprise_matter", 0.3)] });
  render(<ToolTable v={w} ids={[a, b]} />);
  expect(firstCells()).toEqual(["enterprise_matter"]);
  fireEvent.click(screen.getByRole("button", { name: "Tools" }));
  const rows = screen.getAllByRole("row").slice(1).map((r) => within(r).getAllByRole("cell").map((c) => c.textContent));
  expect(rows).toEqual([["exec_command", "run", "1.3", "4.0"], ["read_file", "run", "2.7", "–"]]);
  fireEvent.click(screen.getByRole("button", { name: "MCP servers" }));
  expect(firstCells()).toEqual(["enterprise_matter"]);
});

/** The first cell of each row under the table's heading. */
const firstCells = () => screen.getAllByRole("row").slice(1).map((r) => within(r).getAllByRole("cell")[0].textContent);

/** The pressed state of Tools called's two kinds, Tools then MCP servers. */
const kinds = () => ["Tools", "MCP servers"].map((name) => screen.getByRole("button", { name }).getAttribute("aria-pressed") === "true");

/** A view whose first run group called a tool and whose second called a tool and, with *server*, an MCP server. */
function calls(server: boolean) {
  const [a, b] = view().m.order;
  /** One call of *name* by run group *config*, as the board stores it. */
  const row = (config: string, kind: "tool" | "server", name: string) => ({ config, kind, name, class: kind === "tool" ? "run" : undefined, calls: 3, trials: 1, traced: 3, per_trial: 1 });
  return { v: view({ tool_names: [row(a, "tool", "exec_command"), row(b, "tool", "browse"), ...(server ? [row(b, "server", "mail-app")] : [])] }), a, b };
}

it("opens Tools called on MCP servers only where a run group it draws called one, and keeps a press", () => {
  const none = calls(false);
  const { unmount } = render(<ToolTable v={none.v} ids={[none.a, none.b]} />);
  expect(kinds()).toEqual([true, false]);
  unmount();
  const { v, a, b } = calls(true);
  // The one server is outside the drawn run groups, so the card opens on their tools and not on an empty server table.
  const { rerender } = render(<ToolTable v={v} ids={[a]} />);
  expect([kinds(), firstCells()]).toEqual([[true, false], ["exec_command"]]);
  rerender(<ToolTable v={v} ids={[a, b]} />);
  expect([kinds(), firstCells()]).toEqual([[false, true], ["mail-app"]]);
  fireEvent.click(screen.getByRole("button", { name: "Tools" }));
  rerender(<ToolTable v={v} ids={[b]} />);
  expect([kinds(), firstCells()]).toEqual([[true, false], ["browse"]]);
});

it("opens Task discrimination's table on the clearest separating tasks, with the weakest a press away", () => {
  const v = view();
  const [a, b, c] = v.m.tasks;
  /** A stored task row with this discrimination, significant or not. */
  const row = (task: string, discrimination: number, significant: boolean) => ({ task, field_mean: 0.5, spread: 0.2, discrimination, discrimination_significant: significant, saturated: false });
  render(<WeakTasks v={view({ stats: { ...v.m.d.stats, tasks: [row(a, -0.7, true), row(b, 1, false), row(c, 0.8, true)] } })} />);
  /** The discrimination column as drawn, top to bottom. */
  const shown = () => screen.getAllByRole("row").slice(1).map((r) => within(r).getAllByRole("cell")[1].textContent);
  expect(shown()).toEqual(["0.80", "1.00", "-0.70"]);
  fireEvent.click(screen.getByRole("button", { name: "Weakest first" }));
  expect(shown()).toEqual(["-0.70", "0.80", "1.00"]);
});

it("orders tools on a model board by most model groups, not run groups", () => {
  const base = stored as unknown as Board;
  const w = view({ group: { ...base.group, kind: "model" }, tool_names: [{ config: view().m.order[0], kind: "tool", name: "read_file", class: "read", calls: 4, trials: 2, traced: 4, per_trial: 1 }] });
  render(<ToolTable v={w} ids={w.m.order} />);
  expect(within(screen.getByRole("group", { name: "Order" })).getAllByRole("button").map((b) => b.textContent)).toEqual(["Most calls per trial", "Most model groups"]);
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
  const shown = "claude-haiku-5-5 task_default medium";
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

it("never prints a rare rate or count as zero", () => {
  expect([fmt("percent", 0.0004), fmt("count", 0.003), fmt("count", 0), fmt("count", 0.4)]).toEqual(["0.04%", "0.003", "0.00", "0.40"]);
});

it("drops a run group with under half of its scored attempts' traces read from Tools called, and names it with its count", () => {
  const base = view(), [a, b] = base.m.order;
  const row = (config: string, name: string, traced: number) => ({ config, kind: "tool" as const, name, class: "run", calls: 9, trials: 3, traced, per_trial: 3 });
  /** The table over both run groups, each with 362 scored attempts, *b* with *traced* of them read. */
  const table = (traced: number, ids = [a, b]) => {
    const v = view({ configs: base.m.d.configs.map((r) => ({ ...r, attempts: 362 })), tool_names: [row(a, "exec_command", 360), row(b, "browse", traced)] });
    render(<ToolTable v={{ ...v, lineup: ids }} ids={ids} />);
    return screen.queryAllByRole("columnheader").map((h) => h.textContent);
  };
  expect(table(100)).toEqual(["Tool", "Class", base.m.label[a]]);
  // Class holds words, so its column reads from the left; the calls beside it from the right.
  for (const at of [screen.getAllByRole("columnheader"), within(screen.getAllByRole("row")[1]).getAllByRole("cell")])
    expect(at.map((c) => c.className.split(" ").includes("text-right"))).toEqual([false, false, true]);
  expect(screen.queryByText("browse")).toBeNull();
  expect(screen.getByText(`No value here for: ${base.m.label[b]} (100 of 362 traces read).`)).toBeVisible();
  cleanup();
  expect(table(181)).toEqual(["Tool", "Class", base.m.label[a], base.m.label[b]]);
  expect(screen.queryByText(/No value here for/)).toBeNull();
  cleanup();
  table(100, [b]);
  expect(screen.queryByText("No tool calls recorded.")).toBeNull();
  expect(screen.getByText(/under half of these run groups' scored attempts/)).toBeVisible();
});

it("reads a column from the left when its heading marks it as words, whatever the heading says", () => {
  render(<Table head={["Group", { words: "Anything" }, "Count"]} rows={[{ key: "a", cells: ["g", "w", 1] }]} />);
  expect(screen.getAllByRole("columnheader").map((h) => [h.textContent, h.className.split(" ").includes("text-right")]))
    .toEqual([["Group", false], ["Anything", false], ["Count", true]]);
});

it("reads word columns from the left and keeps figures on one line, in a table-scroll frame", () => {
  const tasks = view().m.tasks.map((task, i) => ({ task, field_mean: 0.5, spread: 0.1, discrimination: (i + 1) / 10, saturated: false }));
  render(<WeakTasks v={view({ stats: { ...(stored as unknown as Board).stats, tasks } })} />);
  const [task, discrimination, mean, flag, significant] = within(screen.getAllByRole("row")[1]).getAllByRole("cell");
  const heads = screen.getAllByRole("columnheader");
  for (const i of [3, 4]) expect(heads[i].className.split(" ")).not.toContain("text-right");
  for (const cell of [flag, significant]) expect(cell.className.split(" ")).toContain("text-left");
  for (const cell of [discrimination, mean]) expect(cell.className.split(" ")).toEqual(expect.arrayContaining(["text-right", "whitespace-nowrap"]));
  expect(task.className.split(" ")).toContain("truncate");
  expect(screen.getByRole("table").parentElement!.className.split(" ")).toContain("table-scroll");
});
