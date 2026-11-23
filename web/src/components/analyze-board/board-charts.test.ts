import { render, screen } from "@testing-library/react";
import { createElement, Fragment } from "react";
import { expect, it } from "vitest";
import { boardSchema } from "@/data/analyze-board";
import { buildModel, fmt, gapN, graderName, labelFor, meta, pIs, rawP, say, whatWhy } from "./board-model";
import { CARDS, SECTORS } from "./board-cards";
import { curveLine, curves, frontierScatter, outliers, spread, taskDifficulty, stacked, headToHead, judgeCases, judgeDumbbell, lengthBias, linesByTask, metricRows, outcomes, rankChart, ranked, taskCorr, taskGrid, taskQuality, tick, type Option, type View, rowFit } from "./board-charts";
import { overallScores, sectorPie, termScores, type SectorAxis } from "./board-sector-charts";
import { contrast, PALETTE, SECTOR_HUES, SECTOR_SECOND_STEPS } from "./board-theme";
import stored from "./fixtures/stored-board.json";

const ATTACK = `<img src=x onerror="alert(1)">`;
const T = { ink: "#000", muted: "#666", rule: "#ccc", panel: "#fff", bg: "#fff", grey: "#999", dot: "#333", font: "sans-serif", mono: "monospace" };
/** The `draw` a table card is handed, for the cards that draw no chart. */
const noDraw = () => null;

/** The stored board with a model and a task named as markup, as a user could name them. */
function view(): View {
  const [task] = stored.tasks;
  /** A stored value with the first task's name replaced by markup throughout. */
  const swap = (s: unknown) => JSON.parse(JSON.stringify(s).replaceAll(`"${task.name}"`, JSON.stringify(ATTACK)));
  const d = boardSchema.parse({ ...swap(stored), configurations: stored.configurations.map((c, i) => (i ? c : { ...c, model: ATTACK, harness_version: ATTACK })) });
  const m = buildModel(d);
  return { m, lineup: [...m.ids], colorOf: () => "#3fa7d6", T, tau: "0.5" };
}

/** What a chart's tooltip renders as HTML, over every point of its first series. */
function tooltipHtml(opt: Option): string {
  const formatter = (opt.tooltip as { formatter: (p: unknown) => string }).formatter;
  const [series] = opt.series as { data: unknown[] }[];
  return series.data.map((data, dataIndex) => formatter({ dataIndex, data, value: (data as { value?: unknown })?.value ?? data, seriesName: ATTACK, marker: "" })).join("");
}

it("escapes model, version and task names in tooltip HTML", () => {
  const v = view();
  const rows = v.m.ids.map((config) => ({ config, value: 0.5 }));
  for (const html of [tooltipHtml(ranked(v, rows, "reward").opt), tooltipHtml(taskGrid(v, "reward").opt)]) {
    const page = new DOMParser().parseFromString(html, "text/html");
    expect(page.querySelector("img")).toBeNull();
    expect(page.body.textContent).toContain(ATTACK);
  }
});

/** The stored board with *patch* applied, viewed with every configuration in the lineup. */
function patched(patch: Record<string, unknown>): View {
  const m = buildModel(boardSchema.parse({ ...stored, ...patch }));
  return { m, lineup: [...m.ids], colorOf: () => "#3fa7d6", T, tau: "0.5" };
}

it("lists every stored task when no run group is complete, so the task field is empty", () => {
  const { m } = patched({ task_field: [] });
  expect(m.tasks).toEqual(stored.tasks.map((t) => t.task).sort());
});

it("shows a task's name, and org/name only where two orgs' tasks share the name", () => {
  const [a, b, c] = stored.tasks;
  const twin = { ...b, org: "other-org", name: a.name, task: `other-org/${a.name}` };
  const { m } = patched({ tasks: [a, twin, c] });
  expect([a, twin, c].map((t) => m.taskShort(t.task))).toEqual([a.task, twin.task, c.name]);
});

it("names a recorded $0 a log ranking cannot draw instead of dropping it", () => {
  const v = patched({});
  const [zero, ...rest] = v.m.ids;
  const built = ranked(v, [{ config: zero, value: 0 }, ...rest.map((config) => ({ config, value: 1.5 }))], "cost_usd", { log: true, unit: "usd" });
  expect(built.skipped).toEqual([{ config: zero, value: 0, why: "$0, self-hosted" }]);
  const none = ranked(v, v.m.ids.map((config) => ({ config, value: 0 })), "cost_usd", { log: true, unit: "usd" });
  expect(none.skipped?.map((r) => r.config)).toEqual(v.m.ids);
});

it("ranks a median-aggregated metric by its stored value, with no interval", () => {
  const [first] = stored.configurations;
  const v = patched({ configs: stored.configs.map((r) => (r.config === first.key && r.key === "input_tokens" ? { ...r, mean: 34000, value: 1000 } : r)) });
  const [row] = metricRows(v, "input_tokens", "all").filter((r) => r.config === first.key);
  expect([row.value, row.low, row.high]).toEqual([1000, null, null]);
});

it("draws a group of incomplete run groups task by task, without the field's bands", () => {
  const v = patched({ task_field: [] });
  const axis = linesByTask(v, "reward").opt.xAxis as { data: string[] };
  expect(axis.data).toHaveLength(stored.tasks.length);
});

it("names a by-task log chart's recorded zeros instead of dropping them", () => {
  const [first] = stored.configurations;
  const [task] = stored.tasks;
  const v = patched({ cells: stored.cells.map((c) => (c.config === first.key && c.key === "cost_usd" && c.task === task.task ? { ...c, mean: 0 } : c)) });
  expect(linesByTask(v, "cost_usd").skipped).toEqual([{ config: first.key, value: 0, why: "$0 on 1 task" }]);
});

it("says no task correlation is defined when every stored correlation is blank", () => {
  const tasks = stored.tasks.map((t) => t.task);
  const v = patched({ stats: { ...stored.stats, task_corr: tasks.flatMap((a) => tasks.map((b) => ({ a, b, r: null }))) } });
  const { graphic } = taskCorr(v).opt as { graphic?: { style: { text: string } } };
  expect(graphic?.style.text).toContain("no correlation is defined");
});

it("leaves room on a bar chart for the longest value and note it prints at a bar's end", () => {
  const v = patched({});
  const [first, ...rest] = v.m.ids;
  const note = "recorded on 252 of 254 tasks";
  const built = ranked(v, [{ config: first, value: 54, note }, ...rest.map((config) => ({ config, value: 19 }))], "n_turns", { unit: "count" });
  // 11 px monospace runs about 6.7 px a character; the label is "54 · recorded on 252 of 254 tasks".
  expect((built.opt.grid as { right: number }).right).toBeGreaterThanOrEqual(Math.ceil(`54 · ${note}`.length * 6.7));
});

it("lets a negative fraction, such as an ICC below zero, reach past the axis origin", () => {
  const v = patched({});
  const [first, ...rest] = v.m.ids;
  const built = ranked(v, [{ config: first, value: -0.3 }, ...rest.map((config) => ({ config, value: 0.4 }))], "reward", { unit: "fraction" });
  expect((built.opt.xAxis as { min?: number }).min ?? -Infinity).toBeLessThanOrEqual(-0.3);
});

it("stops a mean reward's interval at 0 on the Ranked card: whisker, printed interval and tooltip", () => {
  const v = patched({});
  const [first, ...rest] = v.m.ids;
  const rows = [{ config: first, value: 0.1, low: -0.04, high: 0.24 }, ...rest.map((config) => ({ config, value: 0.5, low: 0.3, high: 0.7 }))];
  const built = ranked(v, rows, "reward", { ci: true });
  const [whiskers, dots] = built.opt.series as { data: unknown[] }[];
  expect(Math.min(...whiskers.data.map((d) => (d as number[])[0]))).toBe(0);
  expect((built.opt.xAxis as { min?: number }).min).toBe(0);
  const [, right] = built.opt.yAxis as { data: string[] }[];
  expect(right.data.join(" ")).not.toContain("-0.04");
  const at = dots.data.findIndex((d) => (d as { cfg: string }).cfg === first);
  const tip = (built.opt.tooltip as { formatter: (p: unknown) => string }).formatter({ dataIndex: at, data: dots.data[at] });
  expect(tip).toContain("0.00 to 0.24");
  expect(tip).not.toContain("-0.04");
});

it("holds a reward dimension's interval to 0 to 1 when its stored values are, and leaves a count's alone", () => {
  // The registry gives every recorded reward dimension the unit "reward" (_reward_row), counts included.
  const [c0, c1] = stored.configurations.map((c) => c.key);
  const [task] = stored.tasks.map((t) => t.task);
  /** A registry row for reward dimension *key*, as `_reward_row` writes it. */
  const row = (key: string) => ({ key, unit: "reward", group: "Quality", label: key, method: "The trial's scored reward.", direction: "higher", config_aggregate: "mean" });
  /** One task cell of *key* for run group *config*, holding a single value. */
  const cell = (key: string, config: string, mean: number) => ({ key, config, task, n: 1, mean, lo: mean, hi: mean, sd: null });
  const v = patched({
    metrics: [...stored.metrics, row("reward:security"), row("reward:findings")],
    cells: [...stored.cells, cell("reward:security", c0, 0.1), cell("reward:security", c1, 0.6), cell("reward:findings", c0, 4), cell("reward:findings", c1, 0)],
  });
  /** The lower whisker ends the Ranked card draws for *key* over *rows*. */
  const whiskers = (key: string, rows: { config: string; value: number; low: number; high: number }[]) =>
    ((ranked(v, rows, key, { ci: true }).opt.series as { data: number[][] }[])[0].data.map((d) => d[0]));
  expect(Math.min(...whiskers("reward:security", [{ config: c0, value: 0.1, low: -0.04, high: 0.24 }, { config: c1, value: 0.6, low: 0.4, high: 0.8 }]))).toBe(0);
  expect(Math.min(...whiskers("reward:findings", [{ config: c0, value: 2, low: -0.5, high: 4.5 }, { config: c1, value: 0, low: 0, high: 0 }]))).toBe(-0.5);
});

it("keeps a negative fraction's computed interval, such as an ICC below zero, around its own point", () => {
  const v = patched({});
  const [first, ...rest] = v.m.ids;
  const rows = [{ config: first, value: -0.3, low: -0.6, high: -0.1 }, ...rest.map((config) => ({ config, value: 0.4, low: 0.2, high: 0.6 }))];
  const [whiskers] = ranked(v, rows, "icc", { ci: true }).opt.series as { data: number[][] }[];
  expect(Math.min(...whiskers.data.map((d) => d[0]))).toBe(-0.6);
});

it("shows the frontier tooltip's reward interval within 0 to 1, as its whisker is drawn", () => {
  // The stored fixture's c0 reward row has a t interval of -0.39 to 1.59; five tasks draw it.
  const v = patched({ configs: stored.configs.map((c) => (c.key === "reward" && c.config === "c0" ? { ...c, n: 5 } : c)) });
  const built = frontierScatter(v, "cost", "cost_frontier", { scope: "all", unit: "usd", xName: "Cost" });
  const tip = (built.opt.tooltip as { formatter: (p: unknown) => string }).formatter({ data: { cfg: "c0" } });
  expect(tip).toContain("0.00 to 1.00");
  expect(tip).not.toContain("-0.39");
});

it("keys the dashed frontier under the chart, and the hollow dot of a run group short of every task as unranked", () => {
  const two = patched({ frontier: STEPPED });
  expect(frontierScatter(two, "cost", "cost_frontier", { scope: "all", unit: "usd", xName: "Cost" }).key).toEqual([{ mark: "dashed",
    text: "Frontier: the complete run groups nothing beats on both cost and reward; each step right costs more and scores higher." }]);
  expect(frontierScatter(two, "wall", "time_frontier", { scope: "all", unit: "seconds", xName: "Time" }).key?.map((k) => k.text)).toEqual([
    "Frontier: the complete run groups nothing beats on both waiting time and reward; each step right waits longer and scores higher."]);
  // c1 short of every task, as Opus 5.5 high was at 91 of RandomBench's 275 (2026-11-06): unranked, so c0 alone is the frontier.
  const running = stored.configurations.map((c) => (c.key === "c1" ? { ...c, complete: false } : c));
  const built = frontierScatter(patched({ configurations: running }), "wall", "time_frontier", { scope: "all", unit: "seconds", xName: "Time" });
  expect(built.key?.map((k) => k.text)).toEqual(["Hollow: covered fewer tasks, so not ranked on the frontier."]);
  const c1 = stored.configurations.find((c) => c.key === "c1")!;
  const tip = (built.opt.tooltip as { formatter: (p: unknown) => string }).formatter({ data: { cfg: "c1" } });
  expect(tip).toContain(`no, covered ${c1.tasks}/${c1.task_count} tasks`);
});

/** The fixture's frontier with c1 cheaper and faster, so both complete groups form a two-point step. */
const STEPPED = stored.frontier.map((r) => (r.config === "c1" ? { ...r, cost: 0.1, wall: 30, cost_frontier: true, time_frontier: true } : r));

it("keys no dashed step when the frontier is one point, which draws no line", () => {
  // Five stored boards had one complete group on 2026-11-06, so their frontier was a single point.
  const one = stored.frontier.map((r) => ({ ...r, cost_frontier: r.config === "c0" }));
  const built = frontierScatter(patched({ frontier: one }), "cost", "cost_frontier", { scope: "all", unit: "usd", xName: "Cost" });
  expect(built.key).toEqual([]);
  expect(built.note).toBeUndefined();
});

it("says a $0 run group on the frontier is off the log axis instead of claiming no group is complete", () => {
  // Self-hosted groups record $0 (Nemotron GGUF, 2026-11-06): one with a full round is ranked but cannot be drawn.
  const running = stored.configurations.map((c) => (c.key === "c1" ? { ...c, complete: false } : c));
  const frontier = stored.frontier.map((r) => (r.config === "c0" ? { ...r, cost: 0, cost_frontier: true } : { ...r, cost_frontier: false }));
  const built = frontierScatter(patched({ configurations: running, frontier }), "cost", "cost_frontier", { scope: "all", unit: "usd", xName: "Cost" });
  expect(built.note).toBe("A run group on the frontier is listed above as not on the log axis, which needs a value above zero.");
  expect(built.skipped?.map((s) => s.config)).toEqual(["c0"]);
});

it("keeps the off-axis frontier note when no scoped run group is on the log axis at all", () => {
  // A lineup of complete self-hosted groups only: every point is off the axis, so the card is the empty state.
  const frontier = stored.frontier.map((r) => ({ ...r, cost: 0, cost_frontier: r.config === "c0" }));
  const built = frontierScatter(patched({ frontier }), "cost", "cost_frontier", { scope: "all", unit: "usd", xName: "Cost" });
  expect(built.empty).toBe("No run group here has a value above zero, which a log axis needs");
  expect(built.note).toBe("A run group on the frontier is listed above as not on the log axis, which needs a value above zero.");
});

it("says under the chart why no frontier is drawn when no drawn run group is complete", () => {
  const none = stored.configurations.map((c) => ({ ...c, complete: false }));
  const frontier = stored.frontier.map((r) => ({ ...r, cost_frontier: false, time_frontier: false }));
  const v = patched({ configurations: none, frontier });
  expect(frontierScatter(v, "cost", "cost_frontier", { scope: "all", unit: "usd", xName: "Cost" }).note).toBe("No frontier yet: no complete run group to rank.");
  expect(frontierScatter(v, "cost", "cost_frontier", { scope: "lineup", unit: "usd", xName: "Cost" }).note).toBe("No frontier: no complete run group in the lineup to rank.");
  expect(frontierScatter(patched({}), "cost", "cost_frontier", { scope: "all", unit: "usd", xName: "Cost" }).note).toBeUndefined();
});

it("captions the frontier without a shared-task caveat, since it ranks the means it draws", () => {
  const running = stored.configurations.map((c) => (c.key === "c1" ? { ...c, complete: false } : c));
  const v = patched({ configurations: [...running, { ...stored.configurations[1], id: "sha256:third", key: "c2", model: "model-c" }],
    compared: { configs: ["c0", "c1", "c2"], tasks: 2 } });
  for (const id of ["c-frontier", "t-frontier"]) expect(CARDS.find((c) => c.id === id)!.sub!(v, "", "0.5")).not.toContain("judged on");
  // A hollow point may sit cheaper and higher than the step, so the caption names complete groups only.
  expect(CARDS.find((c) => c.id === "c-frontier")!.sub!(v, "", "0.5")).toContain("where no cheaper complete run group scores higher");
  expect(CARDS.find((c) => c.id === "t-frontier")!.sub!(v, "", "0.5")).toContain("where no faster complete run group scores higher");
});

it("leaves the coverage curve's thresholds their fractional ticks", () => {
  const card = CARDS.find((c) => c.id === "q-cover")!;
  const axis = card.build!(patched({}), { scope: "all", metric: "", tau: "0.5" }, null).opt.xAxis as { minInterval?: number };
  expect(axis.minInterval).toBeUndefined();
});

it("names the saturated tasks no discrimination is defined for, opened from a count instead of listed in the card", () => {
  const [a, b] = stored.tasks.map((t) => t.task);
  const rows = [{ task: a, field_mean: 0.5, spread: 0.1, discrimination: 0.4, saturated: false }, { task: b, field_mean: 1, spread: 0, discrimination: null, saturated: true }];
  const v = patched({ stats: { ...stored.stats, tasks: rows } });
  expect(taskQuality(v).note).toBeUndefined();
  expect(taskQuality(v).listed).toEqual({ summary: "1 task with no discrimination: saturated, scored alike by every compared run group, or ranked against other tasks that do not vary", items: [v.m.taskName(b)] });
  const { graphic } = taskQuality(patched({ stats: { ...stored.stats, tasks: [rows[1]] } })).opt as { graphic?: { style: { text: string } } };
  expect(graphic?.style.text).toContain("no task discriminates");
});

it("ranks every judge criterion graded on two or more tasks, not only the known ones", () => {
  const [first] = stored.configurations;
  const config = stored.configs.find((c) => c.config === first.key)!;
  const v = patched({ configs: [...stored.configs, { ...config, key: "judge:custom_rubric", value: 0.7, n: 2 }] });
  expect(CARDS.find((c) => c.id === "q-rank")!.list!(v, null)).toContain("judge:custom_rubric");
});

it("ranks every judge criterion the board stored, as a one-task board stores its one task's", () => {
  const [first] = stored.configurations;
  const config = stored.configs.find((c) => c.config === first.key)!;
  const v = patched({ configs: [...stored.configs, { ...config, key: "judge:style_rubric", value: 1, n: 1 }] });
  for (const id of ["q-rank", "q-task"]) {
    expect(CARDS.find((c) => c.id === id)!.list!(v, null)).toContain("judge:style_rubric");
  }
});

it("lists the rubric aggregates after every other quality measure", () => {
  const [first] = stored.configurations;
  const config = stored.configs.find((c) => c.config === first.key)!;
  const added = ["judge:custom_rubric", "criterion_all_pass"].map(/** A two-task row of *key* for the first run group. */ (key) => ({ ...config, key, value: 0.7, n: 2 }));
  const list = CARDS.find((c) => c.id === "q-rank")!.list!(patched({ configs: [...stored.configs, ...added] }), null);
  expect(list.at(-1)).toBe("criterion_all_pass");
  expect(list.indexOf("judge:custom_rubric")).toBeLessThan(list.indexOf("criterion_all_pass"));
});

it("draws the weakest discriminating task at the top", () => {
  const rows = stored.tasks.map((t, i) => ({ task: t.task, field_mean: 0.5, spread: 0.1, discrimination: i / 10, saturated: false }));
  const axis = taskQuality(patched({ stats: { ...stored.stats, tasks: rows } })).opt.yAxis as { data: string[]; inverse?: boolean };
  expect(axis.inverse).toBe(true);
});

it("says a reliability measure needs reruns only when a single-attempt run group lacks it", () => {
  const card = CARDS.find((c) => c.id === "r-measures")!;
  expect(card.sub!(patched({}), "cvar20", "0.5")).not.toMatch(/no value/);
  expect(card.sub!(patched({}), "stable_share", "0.5")).toMatch(/no value/);
});

it("says a reliability measure with no better direction is ordered by size alone", () => {
  const card = CARDS.find((c) => c.id === "r-measures")!;
  expect(card.sub!(patched({}), "retry_gain", "0.5")).toMatch(/order is by size alone/);
  expect(card.sub!(patched({}), "consistency", "0.5")).not.toMatch(/order is by size alone/);
});

it("names its run group on every point of a curve, the dashed pass^k line included", () => {
  const v = patched({});
  const [id] = v.m.ids;
  for (const dashed of [false, true]) {
    const { data } = curveLine(v, id, "label", [[1, 0.5], [2, 0.75]], dashed) as { data: { cfg?: string }[] };
    expect(data.map((point) => point.cfg)).toEqual([id, id]);
  }
});

it("says why a lineup of several run groups has no head-to-head gaps", () => {
  const v = patched({ stats: { ...stored.stats, pairs: [] } });
  expect(v.lineup.length).toBeGreaterThan(1);
  const { graphic } = headToHead(v).opt as { graphic?: { style: { text: string } } };
  expect(graphic?.style.text).toContain("shares fewer than two tasks");
});


it("says one run group's rerun range covers only the tasks it ran more than once", () => {
  const card = CARDS.find((c) => c.id === "r-rerun")!;
  const all = patched({});
  const sub = (card.sub as (v: View) => string)({ ...all, lineup: [all.m.ids[0]] });
  expect(sub).toMatch(/^The tasks .+ ran more than once/);
});

it("names two models that shorten alike apart by their full names, not their keys", () => {
  const [a, b] = stored.configurations;
  const v = patched({ configurations: [{ ...a, model: "gpt-4o", effort: "high" }, { ...b, model: "claude-4o", effort: "high", provider: a.provider, harness: a.harness, harness_version: a.harness_version }] });
  const [x, y] = v.m.ids;
  expect(v.m.label[x]).toContain("gpt-4o");
  expect(v.m.label[y]).toContain("claude-4o");
});

it("says a ranking of a measure with no better direction orders by size alone", () => {
  const v = patched({});
  for (const id of ["q-rank", "c-rank", "b-rank"]) {
    const card = CARDS.find((c) => c.id === id)!;
    expect(card.sub!(v, "turns", "0.5")).toContain("Neither direction is better");
    expect(card.sub!(v, "reward", "0.5")).not.toContain("Neither direction is better");
  }
});

it("says reruns limit only the rerun measures of the consistency sector", () => {
  const blurb = SECTORS.find((s) => s.id === "reliability")!.blurb;
  expect(blurb).toContain("The rerun measures");
  expect(blurb).not.toContain("only configurations that reran tasks appear");
});

it("draws an empty state, not a blank heatmap, for a group with no graded trials", () => {
  const built = taskGrid(patched({ configurations: [], cells: [], tasks: [], task_field: [] }), "reward");
  expect(JSON.stringify(built.opt.graphic ?? null)).toContain("No graded trials");
});

/** A scored refusal fills its own outcome segment and leaves the generic Scored one alone. */
it("counts a scored refusal as its own outcome segment", () => {
  const [first] = stored.configurations;
  /** The generic Scored segment's first value. */
  const scored = (view: View) =>
    ((outcomes(view, "all").opt.series as { name: string; data: { value: number }[] }[])
      .find((s) => s.name === "Scored")!.data[0].value);
  const before = scored(patched({}));
  const v = patched({ outcomes: [...stored.outcomes, { config: first.key, outcome_class: "scored", fclass: "", no_answer: false, refusal: true, trials: 2, tasks: 1 }] });
  const series = outcomes(v, "all").opt.series as { name: string; data: { value: number }[] }[];
  expect(series.find((s) => s.name === "Scored, refusal")!.data[0].value).toBe(2);
  expect(scored(v)).toBe(before);
});

it("counts an unscored attempt in the outcome stack as its own segment", () => {
  const [first] = stored.configurations;
  const v = patched({ outcomes: [...stored.outcomes, { config: first.key, outcome_class: "unscored", fclass: "", no_answer: false, trials: 2, tasks: 1 }] });
  const series = outcomes(v, "all").opt.series as { name: string; data: (number | null | { value: number | null })[] }[];
  const unscored = series.find((s) => s.name === "Unscored");
  expect(unscored).toBeDefined();
});

/** A stored pairing of two graders, `recall` and `review`, over the given row ids and cases. */
const pairing = (configs: { config: string; a: number; b: number }[], cases: [number, number][] = []) =>
  ({ pairs: [{ a: "recall", b: "review", configs, cases, config_level: null, case_level: null }] });
/** A dumbbell's row names, top to bottom. */
const rowNames = (b: ReturnType<typeof judgeDumbbell>) => (b.opt.yAxis as { data: string[] }).data;

it("names each judged run group by its label on this board, keyed by the row id", () => {
  const v = patched({});
  const [x, y] = v.m.ids;
  const judge = pairing([{ config: v.m.cfg[x].id, a: 0.6, b: 0.5 }, { config: v.m.cfg[y].id, a: 0.4, b: 0.3 }]);
  expect(rowNames(judgeDumbbell(v, judge, "recall vs review"))).toEqual([v.m.label[x], v.m.label[y]]);
});

it("draws only this board's run groups from a pairing that spans the benchmark", () => {
  const v = patched({});
  const [x] = v.m.ids;
  const judge = pairing([{ config: v.m.cfg[x].id, a: 0.6, b: 0.5 }, { config: "sha256:a-row-on-another-board", a: 0.9, b: 0.9 }]);
  expect(rowNames(judgeDumbbell(v, judge, "recall vs review"))).toEqual([v.m.label[x]]);
});

it("lets a judge pairing's dots select the board run group they belong to", () => {
  const [first] = stored.configurations;
  const series = judgeDumbbell(patched({}), pairing([{ config: first.id, a: 0.6, b: 0.5 }]), "recall vs review").opt.series as { data: { cfg?: string }[] }[];
  expect(series.slice(1).map((s) => s.data[0].cfg)).toEqual([first.key, first.key]);
});

it("colours a judged run group by its own colour, and draws it heavier only in the lineup", () => {
  const [first] = stored.configurations;
  /** The judge connector's style for the first run group, under *lineup*, with the board's colour rule. */
  const style = (lineup: string[]) => {
    const v = { ...patched({}), lineup, colorOf: (id: string) => (id === "c0" ? "#3fa7d6" : "#7cbf4e") };
    const [connector] = judgeDumbbell(v, pairing([{ config: first.id, a: 0.6, b: 0.5 }]), "recall vs review").opt.series as { renderItem: (p: unknown, api: unknown) => { style: { stroke: string; lineWidth: number } } }[];
    return connector.renderItem({ dataIndex: 0 }, { value: () => 0, coord: () => [0, 0], size: () => [0, 10] }).style;
  };
  expect(style(["c1"])).toEqual({ stroke: "#3fa7d6", lineWidth: 1.6 });
  expect(style(["c0"])).toEqual({ stroke: "#3fa7d6", lineWidth: 2.4 });
});

it("plots a pair's own cases, one grader on each axis", () => {
  const opt = judgeCases(patched({}), pairing([], [[0.2, 0.3], [0.8, 0.7]]), "recall vs review").opt;
  expect([(opt.xAxis as { name: string }).name, (opt.yAxis as { name: string }).name]).toEqual(["recall", "review"]);
  expect((opt.series as { data: unknown[] }[])[0].data).toEqual([[0.2, 0.3], [0.8, 0.7]]);
});

it("names a judge criterion by the grader's own names, with no list of known criteria", () => {
  expect(graderName("judge:validator/recall/pr-540-g01")).toBe("Judge: validator recall pr-540-g01");
  expect(meta(patched({}).m, "judge:style_rubric")).toEqual({ label: "Judge: style rubric", unit: "fraction", direction: "higher" });
});

it("puts each line's median by its name, and a measured count only where it falls short", () => {
  const base = patched({});
  const [x, y] = base.m.ids;
  const configs = stored.configs.map((r) => (r.key !== "wall_seconds" ? r : r.config === x ? { ...r, median: 60, n: base.m.cfg[x].tasks }
    : r.config === y ? { ...r, median: 600, n: base.m.cfg[y].tasks - 1 } : r));
  const legend = linesByTask(patched({ configs }), "wall_seconds").opt.legend as { formatter: (name: string) => string };
  /** The legend entry of run group *id*'s line. */
  const label = (id: string) => legend.formatter(base.m.label[id]);
  expect(label(x)).toContain("median 60 s");
  expect(label(x)).not.toContain("measured");
  expect(label(y)).toContain(`median 10.0 min · ${base.m.cfg[y].tasks - 1}/${base.m.cfg[y].tasks} measured`);
});

it("names the field's range and order on a by-task card only where the board stores them", () => {
  const card = CARDS.find((c) => c.id === "q-task")!;
  expect(card.sub!(patched({}), "reward", "0.5")).toMatch(/field/);
  expect(card.sub!(patched({ task_field: [] }), "reward", "0.5")).not.toMatch(/field/);
});

it("describes the agent failure rate as the per-task average the board stores", () => {
  expect(whatWhy(patched({}).m, "agent_failure").what).toMatch(/averaged over tasks/);
});

it("orders the task heatmap by field mean only where the board stores one, and says so", () => {
  const card = CARDS.find((c) => c.id === "k-grid")!;
  expect(card.sub!(patched({}), "reward", "0.5")).toMatch(/highest field mean/);
  expect(card.sub!(patched({ task_field: [] }), "reward", "0.5")).toMatch(/highest mean across the run groups that ran them/);
});

it("reads a judge criterion above 1 as a count from any run group's cells, complete or not", () => {
  const v = patched({ metric_field: [] });
  const [id] = v.m.ids;
  const m = buildModel(boardSchema.parse({ ...stored, metric_field: [],
    cells: [...stored.cells, { config: id, task: stored.tasks[0].task, key: "judge:findings/count", mean: 3, n: 1, lo: 3, hi: 3, sd: null }] }));
  expect(meta(m, "judge:findings/count")).toMatchObject({ unit: "count", direction: "neutral" });
});

it("offers the headline reward once, not again as its own reward:reward dimension", () => {
  // The registry row and values production stores beside the headline `reward` (8 of 9 boards, 2026-10-26).
  const row = { key: "reward:reward", unit: "reward", group: "Quality", label: "reward", method: "The trial's scored reward reward.", direction: "higher", config_aggregate: "mean" };
  const v = patched({ metrics: [...stored.metrics, row], configs: [...stored.configs, ...stored.configs.filter((r) => r.key === "reward").map((r) => ({ ...r, key: "reward:reward" }))] });
  const list = CARDS.find((c) => c.id === "q-rank")!.list!(v, null);
  expect(list).toContain("reward");
  expect(list).not.toContain("reward:reward");
});

it("explains a stored judge criterion in its (i), not with an empty popover", () => {
  // A criterion key production stores on 53 run groups (2026-10-26); no registry row describes it.
  const w = whatWhy(patched({}).m, "judge:validator/review/finding_validity");
  expect(w.what).toMatch(/criterion the grader scored/);
  expect(w.why).not.toBe("");
});

it("says what to do when the frontier's lineup is empty, instead of drawing bare axes", () => {
  const v = { ...patched({}), lineup: [] };
  const built = frontierScatter(v, "cost", "cost_frontier", { scope: "lineup", unit: "usd", xName: "Cost" });
  expect(built.empty).toBe("Add a run group to compare it");
});

it("names the waiting-time frontier's x value as the median task's mean, which the stored row holds", () => {
  // FRONTIER stores wall as the median over tasks of each task's mean trial time (analyze_queries.py).
  const card = CARDS.find((c) => c.id === "t-frontier")!;
  expect(card.sub!(patched({}), "", "0.5")).toMatch(/median across tasks of each task's mean/);
});

/** The stored board with a third complete run group, a copy of the second, as `c2`; production states an omnibus only from three. */
function threeGroups(omnibus: Record<string, unknown>, held: number): View {
  /** *rows* plus a `c2` copy of each `c1` row. */
  const copy = <T extends { config: string }>(rows: T[]) => [...rows, ...rows.filter((r) => r.config === "c1").map((r) => ({ ...r, config: "c2" }))];
  const [c0c1, c1c0] = stored.stats.pairs;
  /** The stored pair *from*, renamed to run groups *a* and *b*, with Holm p *p*. */
  const pair = (a: string, b: string, from: typeof c0c1, p: number) => ({ ...from, a, b, p_holm: p });
  // c0 beats both others on the stored gap; *held* of those two pairs survive the Holm adjustment.
  const pairs = [pair("c0", "c1", c0c1, held > 0 ? 0.01 : 0.2), pair("c1", "c0", c1c0, held > 0 ? 0.01 : 0.2), pair("c0", "c2", c0c1, held > 1 ? 0.02 : 0.2),
    pair("c2", "c0", c1c0, held > 1 ? 0.02 : 0.2), { ...c0c1, a: "c1", b: "c2", delta: 0, p_holm: 1 }, { ...c1c0, a: "c2", b: "c1", delta: 0, p_holm: 1 }];
  return patched({ configurations: [...stored.configurations, { ...stored.configurations[1], id: "sha256:third", key: "c2", model: "model-c" }],
    configs: copy(stored.configs), cells: copy(stored.cells), frontier: copy(stored.frontier), outcomes: copy(stored.outcomes),
    stats: { ...stored.stats, omnibus, pairs, config: { ...stored.stats.config, c2: stored.stats.config.c1 } } });
}

it("says the rank test and the ANOVA disagree, and that no pair holds, instead of one answer", () => {
  // The omnibus p-values production stores for V9 Latest (2026-10-26), over three run groups on three tasks.
  const omnibus = { tasks: 3, configs: 3, holm_family: 3, friedman_chi2: 13.72, friedman_df: 2, friedman_p: 0.0329, kendall_w: 0.457, anova_f: 2.09, anova_df: [2, 4], anova_p: 0.092 };
  const card = CARDS.find((c) => c.id === "s-omnibus")!;
  /** Render the omnibus card for *v*. */
  const show = (v: View) => render(createElement(Fragment, null, card.table!(v, {} as never, null, noDraw)));
  const none = show(threeGroups(omnibus, 0));
  expect(screen.getByText(/rank test finds a difference and the ANOVA does not/)).toBeTruthy();
  expect(screen.getByText(/No pair of the 3 holds after the Holm adjustment/)).toBeTruthy();
  none.unmount();
  const v = threeGroups(omnibus, 2);
  show(v);
  expect(screen.getByText((text) => text.includes(`2 of the 3 pairs hold after the Holm adjustment: ${v.m.label.c0} over ${v.m.label.c1}; ${v.m.label.c0} over ${v.m.label.c2}.`))).toBeTruthy();
});

it("writes each omnibus statistic and its p as `stat = x, p = y`, never joined by a dot read as times", () => {
  const omnibus = { tasks: 3, configs: 3, holm_family: 3, friedman_chi2: 13.72, friedman_df: 2, friedman_p: 0.0329, kendall_w: 0.457, anova_f: 2.09, anova_df: [2, 4], anova_p: 0.092 };
  render(createElement(Fragment, null, CARDS.find((c) => c.id === "s-omnibus")!.table!(threeGroups(omnibus, 0), {} as never, null, noDraw)));
  expect(screen.getByText(/^χ² = 13\.72\d*, p = 0\.033$/)).toBeTruthy();
  expect(screen.getByText(/^F = 2\.09\d*, p = 0\.092$/)).toBeTruthy();
  expect(screen.getByText(/\(Friedman p = 0\.033, ANOVA p = 0\.092\)/)).toBeTruthy();
});

it("writes a p below 0.001 as `p < 0.001`, not `p = <0.001`", () => {
  const omnibus = { tasks: 3, configs: 3, holm_family: 3, friedman_chi2: 13.72, friedman_df: 2, friedman_p: 0.0004, kendall_w: 0.457, anova_f: 2.09, anova_df: [2, 4], anova_p: 0.092 };
  render(createElement(Fragment, null, CARDS.find((c) => c.id === "s-omnibus")!.table!(threeGroups(omnibus, 0), {} as never, null, noDraw)));
  expect(screen.getByText(/^χ² = 13\.72\d*, p < 0\.001$/)).toBeTruthy();
  expect(screen.getByText(/\(Friedman p < 0\.001, ANOVA p = 0\.092\)/)).toBeTruthy();
});

it("says the ANOVA could not be computed when the stored record has no ANOVA p, instead of calling it a disagreement", () => {
  // analyze_statistics stores anova_p null when no residual variance is left (sse 0).
  const omnibus = { tasks: 3, configs: 3, holm_family: 3, friedman_chi2: 6, friedman_df: 2, friedman_p: 0.0498, kendall_w: 1, anova_f: null, anova_df: [2, 4], anova_p: null };
  render(createElement(Fragment, null, CARDS.find((c) => c.id === "s-omnibus")!.table!(threeGroups(omnibus, 0), {} as never, null, noDraw)));
  expect(screen.getByText(/The rank test finds a difference, and the ANOVA could not be computed/)).toBeTruthy();
  expect(screen.queryByText(/ANOVA does not/)).toBeNull();
  // An uncomputed ANOVA says so in its fact, not `F = –, p = –`.
  expect(screen.getByText("not computed")).toBeTruthy();
});

it("writes a missing p as `p –`, never an equality", () => {
  expect([pIs(null), pIs(undefined), pIs(0.0315)]).toEqual(["p –", "p –", "p = 0.032"]);
});

it("gives each axis name its run group's own colour swatch, and bolds only the lineup", () => {
  // The board's colour rule: every run group's colour comes from its place on the board.
  const base = patched({}), colorOf = (id: string) => PALETTE[base.m.ids.indexOf(id)];
  const v = { ...base, lineup: ["c1"], colorOf };
  const rows = v.m.ids.map((config) => ({ config, value: 0.5 }));
  const axis = ranked(v, rows, "reward").opt.yAxis as { axisLabel: { formatter: (name: string) => string } };
  /** The rendered axis-label markup for run group *id*. */
  const label = (id: string) => axis.axisLabel.formatter(v.m.label[id]);
  expect(label("c0")).toMatch(/^\{s0\|\}\{n\|/);
  expect(label("c1")).toMatch(/^\{s1\|\}\{b\|/);
});

it("draws a lineup member's task-spread box heavier than the rest, which keep their colour", () => {
  const base = patched({}), v = { ...base, lineup: ["c1"], colorOf: (id: string) => PALETTE[base.m.ids.indexOf(id)] };
  const [box] = spread(v, "reward", "all").opt.series as { data: { cfg: string; itemStyle: { borderWidth: number; borderColor: string } }[] }[];
  /** The box style drawn for run group *id*. */
  const style = (id: string) => box.data.find((d) => d.cfg === id)!.itemStyle;
  expect(style("c1").borderWidth).toBeGreaterThan(style("c0").borderWidth);
  expect(style("c0").borderColor).toBe(PALETTE[0]);
});

it("opens on cost and tokens, then time and speed, then outcome and quality, and ends on sector", () => {
  expect(SECTORS.map((s) => s.name)).toEqual(["Cost and tokens", "Time and speed", "Outcome and quality", "Consistency and reruns",
    "Head to head and significance", "Behaviour", "Grader agreement", "Tasks", "Sector"]);
});

it("tells same-named run groups apart only by the parts that differ among them", () => {
  const [a, b] = stored.configurations;
  const other = { ...a, id: "sha256:other", key: "c2", harness: "claude-code" };
  const { m } = patched({ configurations: [a, { ...b, model: a.model }, other] });
  expect(["c0", "c1", "c2"].map((key) => m.label[key])).toEqual(["Model a high · codex · c0", "Model a high · codex · c1", "Model a high · claude-code"]);
});

/** The run-group axis of a built chart: the first category axis of its y axes. */
const groupAxis = (opt: Option) => ([] as Option[]).concat(opt.yAxis as Option)[0] as { axisLabel: Option };

it("caps a run group's axis name so a long label leaves the plot its room, and keeps coverage for the tooltip", () => {
  const long = "Terra 6.1 xhigh · codex · openai · 0.165.0 · gpt-6.1-terra · c0347cd33";
  const v = patched({ configurations: stored.configurations.map((c) => ({ ...c, complete: false, harness_version: long })) });
  const opt = ranked(v, v.m.ids.map((config) => ({ config, value: 0.5 })), "reward").opt;
  const label = groupAxis(opt).axisLabel;
  expect(label.overflow).toBe("truncate");
  expect(label.width).toBeLessThanOrEqual(180);
  const id = v.m.ids[0], cfg = v.m.cfg[id];
  expect((label.formatter as (n: string) => string)(v.m.label[id])).not.toContain("tasks)");
  expect(tooltipHtml(opt)).toContain(`(${cfg.tasks}/${cfg.task_count} tasks)`);
});

it("keeps the by-task plot its height: task names lie flat and are cut, never rotated", () => {
  const v = patched({});
  const axis = (linesByTask(v, "reward").opt.xAxis as { axisLabel: Option }).axisLabel;
  expect(axis.rotate).toBe(0);
  expect(axis.overflow).toBe("truncate");
  expect(axis.hideOverlap).toBe(true);
});

it("names a lineup run group the spread, stacked, frontier and curve cards have no value for", () => {
  const [, absent] = patched({}).m.ids;
  /** The stored board with *absent*'s stored rows for *keys* removed. */
  const without = (keys: string[]) => patched({ configs: stored.configs.filter((c) => !(c.config === absent && keys.includes(c.key))) });
  expect(spread(without(["reward"]), "reward", "all").missing).toEqual([absent]);
  const parts = [{ key: "uncached_input_tokens", label: "Uncached input", color: "#3fa7d6" }, { key: "cached_tokens", label: "Cached input", color: "#a9d8ee" }];
  expect(stacked(without(["uncached_input_tokens", "cached_tokens"]), parts, { scope: "all", unit: "tokens" }).missing).toEqual([absent]);
  const front = patched({ frontier: stored.frontier.filter((r) => r.config !== absent) });
  expect(frontierScatter(front, "cost", "cost_frontier", { scope: "all", unit: "usd", xName: "Cost" }).missing).toEqual([absent]);
  /** One-point curve series for run group *id*, and none for *absent*. */
  const line = (id: string) => (id === absent ? null : [{ type: "line", id, data: [[1, 0.5]] }]);
  const curve = curves(patched({}), line, { xName: "k", yName: "pass@k", xFmt: String, infoKey: "reward", emptyText: "none" });
  expect(curve.missing).toEqual([absent]);
});

it("names the lineup run groups a ranking, frontier or curve card draws nothing for", () => {
  const v = patched({}), [zero, ...rest] = v.lineup;
  const built = ranked(v, [{ config: zero, value: 0 }], "cost_usd", { log: true });
  expect(built.skipped?.map((s) => s.config)).toEqual([zero]);
  expect(built.missing).toEqual(rest);
  const front = patched({ frontier: stored.frontier.filter((r) => r.config === zero).map((r) => ({ ...r, cost: 0 })) });
  expect(frontierScatter(front, "cost", "cost_frontier", { scope: "all", unit: "usd", xName: "Cost" }).missing).toEqual(rest);
  const curve = curves(v, () => null, { xName: "k", yName: "pass@k", xFmt: String, infoKey: "reward", emptyText: "none" });
  expect(curve.missing).toEqual(v.lineup);
});

it("names the lineup run groups a spread, stacked or by-task card draws nothing for", () => {
  const keys = ["uncached_input_tokens", "cached_tokens", "cost_usd", "reward"];
  const v = patched({ configs: stored.configs.filter((c) => !keys.includes(c.key)), cells: stored.cells.filter((c) => !keys.includes(c.key)),
    task_field: stored.task_field.filter((r) => !keys.includes(r.key)) });
  expect(spread(v, "reward", "all").missing).toEqual(v.lineup);
  const parts = [{ key: "uncached_input_tokens", label: "Uncached input", color: "#3fa7d6" }, { key: "cached_tokens", label: "Cached input", color: "#a9d8ee" }];
  expect(stacked(v, parts, { scope: "all", unit: "tokens" }).missing).toEqual(v.lineup);
  expect(linesByTask(v, "cost_usd").missing).toEqual(v.lineup);
});

it("cuts a run group's name on the grader dumbbell's axis, and names it in full on hover", () => {
  const v = patched({}), [x] = v.m.ids;
  const opt = judgeDumbbell(v, pairing([{ config: v.m.cfg[x].id, a: 0.6, b: 0.5 }]), "recall vs review").opt;
  const axis = groupAxis(opt) as { axisLabel: Option; tooltip?: { formatter: (p: { value: string }) => string } };
  expect(axis.axisLabel.overflow).toBe("truncate");
  expect(axis.axisLabel.width).toBeLessThanOrEqual(180);
  expect(axis.tooltip?.formatter({ value: v.m.label[x] })).toContain(v.m.label[x]);
});

it("names a lineup run group the ranking has no value for, and draws the rest", () => {
  const v = patched({}), [drawn, absent] = v.m.ids;
  const built = ranked(v, [{ config: drawn, value: 0.5 }], "reward");
  expect(built.missing).toEqual([absent]);
  expect((built.opt.series as { data: unknown[] }[])[0].data).toHaveLength(1);
});

it("names a lineup run group with no values by task, and says so instead of an empty plot when it is the only one", () => {
  const base = patched({}), [absent, drawn] = base.m.ids;
  const v = patched({ cells: stored.cells.filter((c) => !(c.config === absent && c.key === "cost_usd")) });
  expect(linesByTask(v, "cost_usd").missing).toEqual([absent]);
  const alone = linesByTask({ ...v, lineup: [absent] }, "cost_usd");
  expect(alone.empty).toContain(v.m.label[absent]);
  expect(linesByTask({ ...v, lineup: [drawn] }, "cost_usd").missing ?? []).toEqual([]);
});

/** A stored usage section: c0 and c1's one-round totals with c0's retries beside its, and their sums over the tasks both ran. */
const usage = (b: number) => ({
  rounds: [{ config: "c0", key: "cost_usd", total: 3, tasks: 3, retried: 0.6, retried_tasks: 2 },
    { config: "c1", key: "cost_usd", total: 1.5, tasks: 2, retried: 0, retried_tasks: 0 }],
  shared: [{ a: "c0", b: "c1", key: "cost_usd", tasks: 2, a_total: 2, b_total: b }],
});
/** A card's table rendered to the page, for the view *v*. */
const table = (id: string, v: View) => render(createElement(Fragment, null, CARDS.find((c) => c.id === id)!.table!(v, { scope: "all", metric: "cost_usd", tau: "0.5" }, null, noDraw)));

it("ranks each run group's one-round cost from the stored usage, with the tasks it summed on hover only", /** Bar labels print the totals alone. */ () => {
  const v = patched({ usage: usage(1) });
  const built = CARDS.find((c) => c.id === "c-round")!.build!(v, { scope: "all", metric: "cost_usd", tau: "0.5" }, null);
  const points = (built.opt.series as { data: { value: number[]; cfg: string }[] }[]).at(-1)!.data;
  expect(points.map((p) => [p.cfg, p.value[0]])).toEqual([["c1", 1.5], ["c0", 3]]);
  expect(tooltipHtml(built.opt)).toContain("2 of");
  const printed = (built.opt.yAxis as { data: string[] }[])[1].data;
  expect(printed).toEqual(["$1.50", "$3.00"]);
});

it("compares a lineup pair's totals on the tasks both ran, and calls a ratio over zero not computable", () => {
  table("c-shared", patched({ usage: usage(1) }));
  expect(screen.getByText("2.00×")).toBeTruthy();
  table("c-shared", patched({ usage: usage(0) }));
  expect(screen.getByText("not computable")).toBeTruthy();
  expect(screen.getAllByText("Tasks both measured")).toHaveLength(2);
});

it("pairs a lone lineup run group with every other, and names a pair with no task both measured", () => {
  const [a, b] = stored.configurations;
  const third = { ...b, id: "sha256:third", key: "c2", model: "model-c" };
  const all = patched({ configurations: [a, b, third], usage: usage(1) });
  const v = { ...all, lineup: ["c1"] };
  table("c-shared", v);
  // c0 and c1 are stored as c0 against c1; c1 leads here, so its total comes first.
  expect(screen.getByText("0.50×")).toBeTruthy();
  expect(screen.getByText(`No task both ran has a value for: ${v.m.label.c1} vs ${v.m.label.c2}.`)).toBeTruthy();
  expect(screen.getByText("1 pair has no task both ran with a value")).toBeTruthy();
});

it("ranks each run group's retried attempts for one round apart from its Per round total", () => {
  const v = patched({ usage: usage(1) });
  const card = CARDS.find((c) => c.id === "c-retried")!;
  expect(card.show!(v, null)).toBe(true);
  const built = card.build!(v, { scope: "all", metric: "cost_usd", tau: "0.5" }, null);
  const bars = (built.opt.series as { data: { value: number; cfg: string }[] }[]).at(-1)!.data;
  expect(bars.map((p) => [p.cfg, p.value])).toEqual([["c1", 0], ["c0", 0.6]]);
  // c0's $0.60 of retries on 2 of its 3 tasks adds 20% to its $3.00 round.
  expect(tooltipHtml(built.opt)).toContain("2 of 3");
  expect(tooltipHtml(built.opt)).toContain("20.0%");
  const none = usage(1);
  none.rounds[0] = { ...none.rounds[0], retried: 0, retried_tasks: 0 };
  expect(card.show!(patched({ usage: none }), null)).toBe(false);
});

it("shows Retries per round where the only retry recorded no usage, at $0 with its task named", () => {
  // As the API stores it for an earlier attempt whose agent started but recorded nothing.
  const bare = usage(1);
  bare.rounds = bare.rounds.map((r) => ({ ...r, retried: 0, retried_tasks: 0 }));
  bare.rounds[0] = { ...bare.rounds[0], retried_tasks: 1 };
  const v = patched({ usage: bare });
  const card = CARDS.find((c) => c.id === "c-retried")!;
  expect(card.show!(v, null)).toBe(true);
  const built = card.build!(v, { scope: "all", metric: bare.rounds[0].key, tau: "0.5" }, null);
  expect(tooltipHtml(built.opt)).toContain("1 of 3");
});

it("says a board stored before usage totals, or with retries inside them, is being rebuilt", () => {
  const ask = { scope: "all", metric: "cost_usd", tau: "0.5" };
  const old = usage(1);
  // Stored before `retried`: its totals summed retries in, so they are not drawn as counted ones.
  const summed = { ...old, rounds: old.rounds.map(({ config, key, total, tasks }) => ({ config, key, total, tasks })) };
  for (const v of [patched({}), patched({ usage: summed })]) {
    expect(CARDS.find((c) => c.id === "c-round")!.build!(v, ask, null).empty).toMatch(/rebuilt/);
    expect(CARDS.find((c) => c.id === "c-retried")!.build!(v, ask, null).empty).toMatch(/rebuilt/);
    table("c-shared", v);
    expect(screen.getAllByText(/rebuilt/).length).toBeGreaterThan(0);
  }
});

/** A stored run-group row of *key* for run group *config*, every statistic at *value*. */
const configRow = (key: string, config: string, value: number, n = 3) =>
  ({ key, config, n, attempts: n, value, mean: value, median: value, lo: value, hi: value, q1: value, q3: value, sd: 0, ci_low: value, ci_high: value });
/** One task cell of *key* for run group *config* on *task*, holding a single value. */
const taskCell = (key: string, config: string, task: string, mean: number) => ({ key, config, task, n: 1, mean, lo: mean, hi: mean, sd: null });
/** The stored board's tasks in the order the model lists them. */
const modelTasks = () => patched({}).m.tasks;
/** The board with every reward cell replaced: run groups c0 and c1 both at *means[i]* on the model's task i. */
const rewards = (means: number[], patch: Record<string, unknown> = {}) => patched({ ...patch,
  cells: [...stored.cells.filter((c) => c.key !== "reward"), ...modelTasks().flatMap((t, i) => ["c0", "c1"].map((c) => taskCell("reward", c, t, means[i])))] });
/** Three run groups' rewards per task whose medians, means and lowest values each order the tasks differently. */
const SPLIT = [[0, 0.6, 0.6], [0.5, 0.5, 0.5], [0.1, 0.2, 0.3]];
/** The board with a third run group c2 and every reward cell from `SPLIT`, with no field stored. */
const split = () => {
  const [, b] = stored.configurations;
  return patched({ task_field: [], configurations: [...stored.configurations, { ...b, id: "sha256:third", key: "c2", model: "model-c" }],
    cells: [...stored.cells.filter((c) => c.key !== "reward"), ...modelTasks().flatMap((t, i) => ["c0", "c1", "c2"].map((c, j) => taskCell("reward", c, t, SPLIT[i][j])))] });
};

it("draws a count spanning ten times or more on a log axis, and one that does not, or holds a zero, linear", () => {
  const card = CARDS.find((c) => c.id === "b-rank")!;
  /** The x axis type the behaviour ranking draws for *key* with run groups at *a* and *b*. */
  const axis = (key: string, a: number, b: number) => (card.build!(patched({ configs: [...stored.configs, configRow(key, "c0", a), configRow(key, "c1", b)] }),
    { scope: "all", metric: key, tau: "0.5" }, null).opt.xAxis as { type: string }).type;
  expect(axis("turns", 11, 1411)).toBe("log");
  expect(axis("skills_used", 1, 3)).toBe("value");
  expect(axis("mcp_calls", 0, 66)).toBe("value");
});

it("draws By task on a log axis where the field's bands span ten times or more, though the lineup's lines do not", () => {
  // 48 stored run group lines of a count (turns, on fd5d16ae) span under 10x against a field of 10x or more (production, 2026-11-02).
  const [t0, t1, t2] = modelTasks();
  /** A turns field row on *task* from *lo* to *hi*. */
  const row = (task: string, lo: number, hi: number) => ({ key: "turns", task, n: 3, mean: lo, sd: null, lo, q1: lo, median: lo, q3: hi, hi });
  const v = patched({ cells: [...stored.cells, ...[[t0, 4], [t1, 8], [t2, 12]].map(([t, x]) => taskCell("turns", "c0", t as string, x as number))],
    task_field: [row(t0, 2, 5), row(t1, 6, 20), row(t2, 9, 40)] });
  expect((linesByTask({ ...v, lineup: ["c0"] }, "turns").opt.yAxis as { type: string }).type).toBe("log");
});

it("draws a failure count spanning ten times or more on a log axis, as the other rankings do", () => {
  const card = CARDS.find((c) => c.id === "r-fail")!;
  const v = patched({ configs: [...stored.configs, configRow("tool_errors", "c0", 1), configRow("tool_errors", "c1", 50)] });
  expect((card.build!(v, { scope: "all", metric: "tool_errors", tau: "0.5" }, null).opt.xAxis as { type: string }).type).toBe("log");
});

it("draws wall time per trial on a log axis, as times are skewed", () => {
  expect((spread(patched({}), "wall_seconds", "all").opt.xAxis as { type: string }).type).toBe("log");
});

it("draws where the tokens go as each part's share, with the total per trial at the bar's end", () => {
  const parts = ["uncached_input_tokens", "cached_tokens", "output_tokens"];
  const configs = [...stored.configs.filter((r) => !parts.includes(r.key)), ...[1e3, 2.89e8, 1e6].map((x, i) => configRow(parts[i], "c0", x)),
    ...[1e4, 1e5, 1e4].map((x, i) => configRow(parts[i], "c1", x))];
  const built = CARDS.find((c) => c.id === "c-tokens")!.build!(patched({ configs }), { scope: "all", metric: "", tau: "0.5" }, null);
  const series = built.opt.series as { data: { value: number; cfg: string }[]; label?: { formatter: (p: unknown) => string } }[];
  for (const id of ["c0", "c1"]) expect(series.reduce((s, x) => s + x.data.find((d) => d.cfg === id)!.value, 0)).toBeCloseTo(1);
  const at = series[2].data.findIndex((d) => d.cfg === "c1");
  expect(series[2].label!.formatter({ dataIndex: at })).toBe("120k");
  expect(series[0].label!.formatter({ dataIndex: at })).toBe("");
});

it("names a token bar's end the sum of its parts' medians, and a time bar's the total of their means", () => {
  /** The hover text of card *id*'s first bar, as ECharts passes its parts. */
  const phases = ["setup_seconds", "agent_setup_seconds", "agent_execution_seconds", "verifier_seconds"];
  const v = patched({ configs: [...stored.configs, ...phases.map((k, i) => configRow(k, "c0", 10 * (i + 1)))] });
  const hover = (id: string) => {
    const { opt } = CARDS.find((c) => c.id === id)!.build!(v, { scope: "all", metric: "", tau: "0.5" }, null);
    const series = opt.series as { name: string; data: { value: number }[] }[], label = (opt.yAxis as { data: string[] }).data[0];
    return (opt.tooltip as { formatter: (ps: unknown[]) => string }).formatter(series.map((s) => ({ seriesName: s.name, value: s.data[0].value, axisValue: label })));
  };
  expect(hover("c-tokens")).toMatch(/Sum of medians/);
  expect(hover("c-tokens")).not.toMatch(/Total/);
  expect(hover("c-tokens")).toMatch(/Cached input[\s\S]*· \d+%/);
  expect(hover("t-split")).toMatch(/Total/);
});

it("keeps a share bar whose run group did not record every part, and names the part it lacks", () => {
  // Nine stored run groups record no environment setup time (production, 2026-11-01).
  const phases = ["setup_seconds", "agent_setup_seconds", "agent_execution_seconds", "verifier_seconds"];
  const configs = [...stored.configs, ...phases.map((k, i) => configRow(k, "c0", 10 * (i + 1))), ...phases.slice(1).map((k, i) => configRow(k, "c1", 10 * (i + 2)))];
  const built = CARDS.find((c) => c.id === "t-split")!.build!(patched({ configs }), { scope: "all", metric: "", tau: "0.5" }, null);
  expect((built.opt.yAxis as { data: string[] }).data).toHaveLength(2);
  expect(built.note).toMatch(/Environment setup/);
  expect(built.note).toContain(patched({}).m.label["c1"]);
  expect(built.note).not.toContain(patched({}).m.label["c0"]);
  const series = built.opt.series as { name: string; data: { value: number | null }[] }[], c1 = (built.opt.yAxis as { data: string[] }).data.indexOf(patched({}).m.label["c1"]);
  const hover = (built.opt.tooltip as { formatter: (ps: unknown[]) => string }).formatter(series.map((x) => ({ seriesName: x.name, value: x.data[c1].value, axisValue: patched({}).m.label["c1"] })));
  expect(hover).toMatch(/Environment setup[\s\S]*not recorded/);
});

it("orders tasks by the lineup's own median when no run group is complete to give a field median", () => {
  // Medians 0.6, 0.5, 0.2: by mean (0.4, 0.5, 0.2) or by lowest value (0, 0.5, 0.1) the order would differ.
  const v = split();
  expect((linesByTask(v, "reward").opt.xAxis as { data: string[] }).data).toEqual([2, 1, 0].map((i) => v.m.taskShort(modelTasks()[i])));
});

it("lays out the frontier scatter's names on each series, where ECharts reads a label layout", () => {
  const { opt } = frontierScatter(patched({}), "cost", "cost_frontier", { scope: "all", unit: "usd", xName: "x" });
  expect(opt.labelLayout).toBeUndefined();
  expect((opt.series as { type: string; labelLayout?: unknown }[]).filter((s) => s.type === "scatter").every((s) => s.labelLayout)).toBe(true);
});

it("leaves out a measure holding one value for every run group on every task, and names it", () => {
  const [task] = modelTasks();
  const v = patched({ configs: [...stored.configs, configRow("models_used", "c0", 1), configRow("models_used", "c1", 1), configRow("turns", "c0", 5), configRow("turns", "c1", 9)],
    cells: [...stored.cells, taskCell("models_used", "c0", task, 1), taskCell("models_used", "c1", task, 1), taskCell("turns", "c0", task, 5), taskCell("turns", "c1", task, 9)] });
  const card = CARDS.find((c) => c.id === "b-rank")!;
  expect(card.list!(v, null)).toContain("turns");
  expect(card.list!(v, null)).not.toContain("models_used");
  expect(card.flat!(v)).toEqual(["models_used"]);
  // A model group's lone row on two tasks with one value is flat as well; a single cell is not.
  const [, other] = modelTasks();
  expect(patched({ cells: [...stored.cells, taskCell("models_used", "c0", task, 1), taskCell("models_used", "c0", other, 1)] }).m.flat("models_used")).toBe(true);
  expect(patched({ cells: [...stored.cells, taskCell("models_used", "c0", task, 1)] }).m.flat("models_used")).toBe(false);
});

it("keeps offering the headline reward when every run group scored the same on every task", () => {
  const v = rewards([1, 1, 1]);
  expect(v.m.flat("reward")).toBe(true);
  expect(CARDS.find((c) => c.id === "q-rank")!.list!(v, null)).toContain("reward");
  expect(CARDS.find((c) => c.id === "q-rank")!.flat!(v)).not.toContain("reward");
});

it("names a provider's default effort in words, not as its stored value", () => {
  expect(labelFor({ model: "claude-haiku-5-5", effort: "provider_default" })).toBe("Haiku 5.5 default effort");
});

it("names a default by the level its runs ran at, and an explicit request as requested", () => {
  expect(labelFor({ model: "claude-haiku-5-5", effort: "provider_default", effort_label: "medium" })).toBe("Haiku 5.5 medium");
  expect(labelFor({ model: "claude-haiku-5-5", effort: "provider_default", effort_label: "Mixed (low, medium)" })).toBe("Haiku 5.5 Mixed (low, medium)");
  expect(labelFor({ model: "claude-haiku-5-5", effort: "high", effort_label: "medium" })).toBe("Haiku 5.5 high");
});

it("tells a default that ran at medium from a requested medium by whether it was requested", () => {
  const [a] = stored.configurations;
  const asked = { ...a, id: "sha256:asked", key: "asked", effort: "medium" };
  const ran = { ...a, id: "sha256:ran", key: "ran", effort: "provider_default", effort_label: "medium" };
  const { m } = patched({ configurations: [asked, ran] });
  expect([m.label.asked, m.label.ran]).toEqual(["Model a medium · requested", "Model a medium · not requested"]);
});

it("prints a rate under 0.1 with a third decimal, so it neither reads as zero nor as its neighbour", () => {
  expect([0.005, 0.76, 0].map((x) => fmt("fraction", x))).toEqual(["0.005", "0.76", "0.00"]);
  // RandomBench's model groups fail 0.0121 and 0.0144 of their trials; two decimals printed both "0.01" (2026-11-02).
  expect([0.0121, 0.0144].map((x) => fmt("fraction", x))).toEqual(["0.012", "0.014"]);
  // Stored edit shares run as low as 0.00002 (production, 2026-11-01); one significant digit keeps them off 0.000.
  expect([0.0002175, 0.00005038, -0.0003].map((x) => fmt("fraction", x))).toEqual(["0.0002", "0.00005", "-0.0003"]);
});

it("prints a fraction under 0.001 with one significant digit, not rounded up to 0.001", () => {
  // 41 stored cell means lie between 0.0005 and 0.001, such as edit shares of 0.000504 and 0.000844 (production, 2026-11-02).
  expect([0.0005037783375314861, 0.0008438818565400843, 0.0005].map((x) => fmt("fraction", x))).toEqual(["0.0005", "0.0008", "0.0005"]);
});

it("counts the run groups that record a failure signal over every run group, complete or not", () => {
  const v = patched({ configurations: stored.configurations.map((c) => ({ ...c, complete: false })) });
  expect(CARDS.find((c) => c.id === "r-fail")!.sub!(v, "agent_failure", "0.5")).toContain("Recorded for 2 of 2 run groups");
});

it("offers only the reliability measures some run group has a value for, and says who reran only some tasks", () => {
  const config = { ...stored.stats.config, c0: { ...stored.stats.config.c0, k_max: 2, run_sd: 0.14 } };
  const v = patched({ stats: { ...stored.stats, config } });
  const card = CARDS.find((c) => c.id === "r-measures")!;
  expect(card.list!(v, null)).toContain("run_sd");
  expect(card.list!(v, null)).not.toContain("retry_gain");
  expect(card.sub!(v, "retry_gain", "0.5")).toContain("did not rerun every task");
});

it("says pass@k needs every task rerun when none of the lineup did", () => {
  const built = CARDS.find((c) => c.id === "r-passk")!.build!(patched({}), { scope: "all", metric: "", tau: "0.5" }, null);
  expect(built.empty).toContain("None of these run groups reran every task");
});

it("heads the task heatmap with run group names, and orders tasks by their mean across run groups when no field mean is stored", () => {
  // Means 0.4, 0.5, 0.2 put task 1 first; by median (0.6, 0.5, 0.2) task 0 would lead.
  const v = split();
  const { xAxis, yAxis } = taskGrid(v, "reward").opt as { xAxis: { position: string }; yAxis: { data: string[] } };
  expect(xAxis.position).toBe("top");
  expect(yAxis.data).toEqual([1, 0, 2].map((i) => v.m.taskShort(modelTasks()[i])));
});

it("draws length bias on a log axis of output tokens and names the trials with none", () => {
  const v = patched({ stats: { ...stored.stats, length_bias: { n: 3, p: 0.5, spearman: 0.1, points: [[0, 1], [1200, 0.5], [450000, 0]] } } });
  const built = lengthBias(v);
  expect((built.opt.xAxis as { type: string }).type).toBe("log");
  expect((built.opt.series as { data: unknown[] }[])[0].data).toHaveLength(2);
  expect(built.note).toContain("1 trial with no output tokens");
});

it("prints a partial run group's ranked value with no coverage caveat beside it", /** The bar label is the formatted value alone. */ () => {
  // `tasks` is the leaderboard's covered_tasks: tasks with a scored attempt, so a task the run group only failed is not in it.
  const v = patched({ configurations: stored.configurations.map((c, i) => (i ? c : { ...c, complete: false, tasks: 3, task_count: 5 })) });
  const rows = metricRows(v, "reward", "all");
  expect(rows.find(/** Pick the partial run group's row. */ (r) => r.config === "c0")!.note).toBeUndefined();
  const [bars] = ranked(v, rows, "reward").opt.series as { label: { formatter: (p: unknown) => string }; data: { cfg: string }[] }[];
  expect(bars.label.formatter({ dataIndex: bars.data.findIndex(/** Pick the partial run group's bar. */ (d) => d.cfg === "c0"), value: 0.6 })).toBe("0.60");
});

it("states the time split's denominator as the three phases, not wall time", () => {
  const sub = CARDS.find((c) => c.id === "t-split")!.sub!(patched({}), "", "0.5");
  expect(sub).toMatch(/out of the three together/);
  expect(sub).not.toMatch(/share of the trial's wall time/i);
});

it("names a flat rest among the reasons a task has no discrimination", () => {
  // Three groups score one task 0.2, 0.5 and 0.8 and the other 0.5 each: the varying task's rest is flat.
  const [a, b] = stored.tasks.map((t) => t.task);
  const tasks = [{ task: a, field_mean: 0.5, spread: 0.3, discrimination: null, saturated: false }, { task: b, field_mean: 0.5, spread: 0, discrimination: null, saturated: true }];
  const { graphic } = taskQuality(patched({ stats: { ...stored.stats, tasks } })).opt as { graphic?: { style: { text: string } } };
  // The empty state wraps its text onto lines, so spaces are compared loosely.
  expect(graphic?.style.text.replace(/\s+/g, " ")).toMatch(/other tasks that do not vary/);
});

it("names the sign test a pair of equal differences joins Holm with", () => {
  expect(whatWhy(patched({}).m, "gap").what).toMatch(/exact sign test when every difference is equal/);
});

it("explains cost per 0.1 reward in its own (i), not as the cost of a trial", () => {
  expect(CARDS.find((c) => c.id === "c-tenth")!.info).toBe("cost_per_tenth");
  expect(whatWhy(patched({}).m, "cost_per_tenth").what).toMatch(/divided by its mean reward/);
});

/** The `split` board with a field stored on the model's first two tasks only, as a compared set that shares them stores it. */
const partlyFielded = () => {
  const v = split(), [t0, t1] = modelTasks();
  /** A reward field row on *task* with every quantile at *mean*. */
  const row = (task: string, mean: number) => ({ key: "reward", task, n: 3, mean, sd: null, lo: mean, q1: mean, median: mean, q3: mean, hi: mean });
  return patched({ ...v.m.d, task_field: [row(t0, 0.1), row(t1, 0.9)] });
};

it("orders By task by the field where the compared set shares a task, and by the lineup's own median elsewhere", () => {
  // Field medians 0.1 and 0.9 on tasks 0 and 1; task 2 has only the lineup's median, 0.2.
  const v = partlyFielded();
  expect((linesByTask(v, "reward").opt.xAxis as { data: string[] }).data).toEqual([0, 2, 1].map((i) => v.m.taskShort(modelTasks()[i])));
});

it("orders the heatmap by the field mean where stored, and by the mean across run groups elsewhere", () => {
  // Field means 0.1 and 0.9 on tasks 0 and 1; task 2's mean across its run groups is 0.2.
  const v = partlyFielded();
  expect((taskGrid(v, "reward").opt as { yAxis: { data: string[] } }).yAxis.data).toEqual([1, 2, 0].map((i) => v.m.taskShort(modelTasks()[i])));
});

it("names a share part measured on fewer tasks than the run group's other parts", () => {
  // Production (2026-11-01): seven run groups time environment setup on 2 to 7 tasks and the rest on 23 to 256.
  const phases = ["setup_seconds", "agent_setup_seconds", "agent_execution_seconds", "verifier_seconds"];
  const configs = [...stored.configs, ...phases.map((k, i) => configRow(k, "c0", 10 * (i + 1), i ? 225 : 5)), ...phases.map((k, i) => configRow(k, "c1", 10 * (i + 1), 3))];
  const built = CARDS.find((c) => c.id === "t-split")!.build!(patched({ configs }), { scope: "all", metric: "", tau: "0.5" }, null);
  const { label } = patched({}).m;
  expect(built.note).toContain(`Environment setup for ${label.c0} (5 of 225 tasks)`);
  expect(built.note).not.toContain(label.c1);
});

it("leaves a task off a one-run-group By task when neither the field nor that run group measured it", () => {
  const v = partlyFielded(), [t0, t1, t2] = modelTasks();
  const one = patched({ ...v.m.d, cells: v.m.d.cells.filter((c) => !(c.config === "c0" && c.key === "reward" && c.task === t2)) });
  expect((linesByTask({ ...one, lineup: ["c0"] }, "reward").opt.xAxis as { data: string[] }).data).toEqual([t0, t1].map(one.m.taskShort));
});

it("says a complete run group's measure was recorded on fewer tasks than it ran", () => {
  // Production (2026-11-01): 368 stored rows of complete run groups cover fewer tasks than the run group ran.
  const v = patched({ configs: [...stored.configs.filter((r) => !(r.key === "cost_usd" && r.config === "c0")), configRow("cost_usd", "c0", 0.2, 2)] });
  const rows = metricRows(v, "cost_usd", "all");
  expect(rows.find((r) => r.config === "c0")!.note).toBe("recorded on 2 of 3 tasks");
  expect(rows.find((r) => r.config === "c1")!.note).toBeUndefined();
});

it("reads the verdict's held pairs from the compared set when no run group is complete", () => {
  const omnibus = { tasks: 3, configs: 3, holm_family: 3, friedman_chi2: 13.72, friedman_df: 2, friedman_p: 0.0329, kendall_w: 0.457, anova_f: 2.09, anova_df: [2, 4], anova_p: 0.092 };
  const d = threeGroups(omnibus, 2).m.d;
  const v = patched({ ...d, configurations: d.configurations.map((c) => ({ ...c, complete: false })), compared: { configs: ["c0", "c1", "c2"], tasks: 3 } });
  render(createElement(Fragment, null, CARDS.find((c) => c.id === "s-omnibus")!.table!(v, {} as never, null, noDraw)));
  expect(screen.getByText((text) => text.includes(`2 of the 3 pairs hold after the Holm adjustment: ${v.m.label.c0} over ${v.m.label.c1}`))).toBeTruthy();
});

it("names the compared set in the significance captions, and takes the complete run groups for a board stored before it", () => {
  const d = threeGroups({ tasks: 2, configs: 3, holm_family: 3, friedman_chi2: 1, friedman_df: 2, friedman_p: 0.6, kendall_w: 0.25, anova_f: 1, anova_df: [2, 2], anova_p: 0.5 }, 0).m.d;
  const v = patched({ ...d, configurations: d.configurations.map((c) => ({ ...c, complete: false })), compared: { configs: ["c0", "c1", "c2"], tasks: 2 } });
  expect(v.m.compared).toEqual(["c0", "c1", "c2"]);
  expect(CARDS.find((c) => c.id === "s-omnibus")!.sub!(v, "", "0.5")).toMatch(/^Over 3 run groups on 2 shared tasks, those covering the most tasks, as fewer than three ran every task; the lineup does not change it\./);
  // Discrimination reads the compared set, and is drawn against each task's field mean on it.
  expect(CARDS.find((c) => c.id === "k-diff")!.sub!(v, "", "0.5")).toMatch(/^Over 3 run groups on 2 shared tasks[\s\S]*discrimination across the compared run groups against its field mean reward/);
  expect(patched({}).m.compared).toEqual(patched({}).m.complete);
});

it("names a rank in its hover as taken on the shared tasks", () => {
  const ranks = { c0: { point: 1, low: 1, high: 2, p_first: 0.6 }, c1: { point: 2, low: 1, high: 2, p_first: 0.4 } };
  const { opt } = rankChart(patched({ stats: { ...stored.stats, ranks, tiers: { c0: 1, c1: 1 } } }));
  expect((opt.tooltip as { formatter: (p: unknown) => string }).formatter({ dataIndex: 0 })).toMatch(/Rank on the shared tasks/);
});

it("names the heatmap's tasks outside the compared set whatever the lineup holds, as it draws every run group", () => {
  const v = partlyFielded(), [, , t2] = modelTasks();
  const sub = (x: View) => CARDS.find((c) => c.id === "k-grid")!.sub!(x, "", "0.5");
  expect(sub({ ...v, lineup: [] })).toMatch(/then the tasks outside the compared set/);
  // c0 has no value on the unfielded task, which the heatmap still draws for the other run groups.
  const lacks = patched({ ...v.m.d, cells: v.m.d.cells.filter((c) => !(c.config === "c0" && c.key === "reward" && c.task === t2)) });
  expect(sub({ ...lacks, lineup: ["c0"] })).toMatch(/then the tasks outside the compared set/);
});

it("says By task orders the tasks with no field median by the lineup, only where the lineup drew one", () => {
  // RandomBench (2026-11-02): read_edit_ratio has a lineup value but no field row on 6 shared tasks; grader criteria have no value off their tasks.
  /** The cost sector's By task subtitle for *v*, read on reward. */
  const rest = (v: View) => CARDS.find((c) => c.id === "c-task")!.sub!(v, "reward", "0.5");
  const v = partlyFielded(), [, , t2] = modelTasks();
  expect(rest(v)).toMatch(/then the tasks with no field median by the lineup's own median/);
  expect(rest(patched({ ...v.m.d, cells: v.m.d.cells.filter((c) => !(c.key === "reward" && c.task === t2)) }))).not.toMatch(/then the tasks/);
});

it("names a model board's compared set as its groups with attempts in the help, and keeps Standard's rule", () => {
  const modelBoard = patched({ group: { ...stored.group, kind: "model" } }).m, standard = patched({}).m;
  for (const key of ["omnibus", "tests", "task_corr"]) {
    expect(whatWhy(modelBoard, key).what).toMatch(/model groups with attempts/);
    expect(whatWhy(modelBoard, key).what).not.toMatch(/compared run groups|leading ones by tasks covered/);
    expect(whatWhy(standard, key).what).toMatch(/compared run groups/);
  }
  expect(whatWhy(standard, "omnibus").what).toMatch(/: the complete ones, or with fewer than three, the leading ones by tasks covered\./);
});

it("names a model board's compared set in the significance captions, with no Standard fallback", () => {
  const d = threeGroups({ tasks: 2, configs: 3, holm_family: 3, friedman_chi2: 1, friedman_df: 2, friedman_p: 0.6, kendall_w: 0.25, anova_f: 1, anova_df: [2, 2], anova_p: 0.5 }, 0).m.d;
  const v = patched({ ...d, group: { ...d.group, kind: "model" }, configurations: d.configurations.map((c) => ({ ...c, complete: false, compared: true })), compared: { configs: ["c0", "c1", "c2"], tasks: 2 } });
  expect(CARDS.find((c) => c.id === "s-omnibus")!.sub!(v, "", "0.5")).toMatch(/^Over 3 model groups with attempts on 2 shared tasks; the lineup does not change it\. Run before/);
});

/** The stored board as a model board: each row a saved model group, as #1382's builder writes it. */
const modelBoard = (configurations: Record<string, unknown>[] = stored.configurations.map((c, i) => ({ ...c, name: `Model group ${i + 1}`, complete: false, compared: true }))) =>
  patched({ group: { ...stored.group, kind: "model" }, configurations });

it("names a model board's rows by model and effort, and by saved name only between groups of one model", () => {
  expect(modelBoard().m.ids.map((id) => modelBoard().m.label[id])).toEqual(["Model a high", "Model b high"]);
  const [a, b] = stored.configurations;
  const twins = modelBoard([{ ...a, name: "Fast lane" }, { ...b, model: a.model, name: "Slow lane" }]).m;
  expect(twins.ids.map((id) => twins.label[id])).toEqual(["Model a high · Fast lane", "Model a high · Slow lane"]);
});

it("calls a model board's rows model groups in the text it draws, and leaves Standard's run groups", () => {
  expect(say(modelBoard().m, "Run groups that ran each task once; every run group")).toBe("Model groups that ran each task once; every model group");
  expect(say(patched({}).m, "every run group")).toBe("every run group");
  expect(whatWhy(modelBoard().m, "run_sd").why).toMatch(/one model group's score/);
});

it("prints twin task names by the part of their orgs that differs, and the full name in tooltips", () => {
  const twin = (org: string, name: string) => ({ org, case: null, dimensions: [], name, task: `${org}/${name}` });
  const tasks = [twin("writing-article", "wordcraft"), twin("writing-landing", "wordcraft"), twin("writing-article", "the-elements-of-style")];
  const { m } = patched({ tasks });
  expect(tasks.map((t) => m.taskShort(t.task))).toEqual(["article/wordcraft", "landing/wordcraft", "the-elements-of-style"]);
  expect(m.taskName(tasks[0].task)).toBe("writing-article/wordcraft");
});

it("prints axis ticks to their own precision, so 0.010 and 0.015 never both read 0.01", () => {
  expect([0, 0.005, 0.01, 0.015, 0.25, 1, 1500].map(tick)).toEqual(["0", "0.005", "0.01", "0.015", "0.25", "1", "1500"]);
  const v = patched({});
  const axis = ranked(v, v.m.ids.map((config, i) => ({ config, value: 0.004 + 0.01 * i })), "agent_failure").opt.xAxis as { axisLabel: { formatter: (n: number) => string } };
  expect([0.01, 0.015].map(axis.axisLabel.formatter)).toEqual(["0.01", "0.015"]);
});

it("names every point on the cost frontier, over a backing the dashed step cannot run through", () => {
  const v = { ...patched({}), lineup: [] };
  const points = (frontierScatter(v, "cost", "cost_frontier", { scope: "all", unit: "usd", xName: "Cost" }).opt.series as Option[]).filter((s) => s.type === "scatter");
  expect(points.map((s) => (s.label as { show: boolean }).show)).toEqual([true, true]);
  expect(points.map((s) => (s.label as { backgroundColor: string }).backgroundColor)).toEqual([T.panel, T.panel]);
  // A fixed width is the box ECharts judges overlap on, so a short name takes none and hides no neighbour.
  expect(points.map((s) => (s.label as { width?: number }).width)).toEqual([undefined, undefined]);
});

it("says a tied rank is tied, and that its chance of first counts the ties", () => {
  const at = { low: 1, high: 1, point: 1, median: 1, p_first: 1 };
  const v = patched({ stats: { ...stored.stats, ranks: { c0: at, c1: at }, tiers: { c0: 1, c1: 1 } } });
  const opt = rankChart(v).opt;
  expect(((opt.yAxis as Option[])[1] as { data: string[] }).data).toEqual(["#1 tied  1–1  tier 1", "#1 tied  1–1  tier 1"]);
  const html = (opt.tooltip as { formatter: (p: unknown) => string }).formatter({ dataIndex: 0, data: { value: [1, 0] } });
  expect(html).toContain("tied with 1 other");
  expect(html).toContain("Chance of ranking first or tied for first");
});

it("says a high task correlation may be chance when few run groups stand behind it", () => {
  const card = CARDS.find((c) => c.id === "k-corr")!;
  expect(card.sub!(patched({}), "", "0.5")).toMatch(/may duplicate each other; with few run groups, unrelated pairs reach that by chance/);
  expect(whatWhy(patched({}).m, "task_corr").what).not.toMatch(/behave like duplicates/);
});

it("says one round sums the counted attempts and leaves retried ones to their own card", () => {
  for (const id of ["c-round", "c-shared"]) expect(CARDS.find((c) => c.id === id)!.sub!(patched({}), "cost_usd", "0.5")).toMatch(/counted attempts/);
  expect(whatWhy(patched({}).m, "round_total").what).toMatch(/Retried attempts are left out/);
  expect(whatWhy(patched({}).m, "retried_total").what).toMatch(/on top of Per round/);
});

it("explains each chart in its own (i), not one of the measures it draws", () => {
  for (const id of ["c-round", "c-retried", "c-shared", "c-frontier", "t-frontier", "c-tokens", "t-split", "r-outcomes", "b-mix"]) {
    const card = CARDS.find((c) => c.id === id)!;
    expect([id, whatWhy(patched({}).m, card.info!).label]).toEqual([id, card.title]);
  }
});

it("draws a long task chart a window of 30 tasks at a time, with a slider for the rest", () => {
  const tasks = Array.from({ length: 40 }, (_, i) => ({ org: "o", case: null, dimensions: [], name: `t${String(i).padStart(2, "0")}`, task: `o/t${String(i).padStart(2, "0")}` }));
  const cells = tasks.flatMap((t, i) => stored.configurations.map((c) => ({ config: c.key, task: t.task, key: "reward", mean: (i % 10) / 10, n: 1, lo: null, hi: null, sd: null })));
  const built = taskGrid(patched({ tasks, cells, task_field: [] }), "reward");
  expect(built.h).toBe(30 * 30 + 160);
  expect(built.opt.dataZoom).toEqual([expect.objectContaining({ type: "slider", yAxisIndex: 0, startValue: 0, endValue: 29 })]);
  expect(taskGrid(patched({}), "reward").opt.dataZoom).toBeUndefined();
});

it("cuts a task axis's names as it cuts run group names, so a long task name leaves the plot its room", () => {
  const v = patched({ stats: { ...stored.stats, tasks: stored.tasks.map((t, i) => ({ task: t.task, field_mean: 0.5, spread: 0.1, discrimination: i / 10, saturated: false })),
    task_corr: stored.tasks.flatMap((a) => stored.tasks.map((b) => ({ a: a.task, b: b.task, r: a === b ? 1 : 0.5 }))) } });
  /** The label settings of every category axis a built chart has. */
  const labels = (opt: Option) => [opt.xAxis, opt.yAxis].flat().filter((a) => (a as Option)?.type === "category" && !(a as Option).position).map((a) => (a as { axisLabel: Option }).axisLabel);
  const all = [taskGrid(v, "reward").opt, taskQuality(v).opt, taskCorr(v).opt].flatMap((o) => labels({ ...o, xAxis: (o.xAxis as Option).position === "top" ? undefined : o.xAxis }));
  // The heatmap's task axis, discrimination's, and correlation's two.
  expect(all.map((label) => [label.width, label.overflow])).toEqual(Array(4).fill([180, "truncate"]));
});

/** Tasks of the stored board with the given discrimination rows; production writes `discrimination_significant` beside `discrimination` (analyze_statistics `_task_quality`). */
const withTasks = (rows: { discrimination: number | null; field_mean?: number; discrimination_significant?: boolean; saturated?: boolean }[]) =>
  patched({ stats: { ...stored.stats, tasks: rows.map((r, i) => ({ task: stored.tasks[i % stored.tasks.length].task + (i >= stored.tasks.length ? `-${i}` : ""), field_mean: 0.5, spread: 0.2, saturated: false, ...r })) } });

it("draws a discrimination bar that is not significant for the group count grey, not hidden", () => {
  const v = withTasks([{ discrimination: 0.9, discrimination_significant: true }, { discrimination: 0.3, discrimination_significant: false }, { discrimination: 0.1 }]);
  const built = taskQuality(v);
  const bars = (built.opt.series as { data: { value: number; itemStyle: { color: string } }[] }[])[0].data;
  expect(bars).toHaveLength(3);
  const grey = bars.filter((b) => b.itemStyle.color === "#b9c0c8");
  expect(grey.map((b) => b.value)).toEqual([0.3]);
  expect((built.opt.xAxis as { name: string }).name).toContain("not significant");
});

it("names an unsaturated task with no discrimination in the listing instead of dropping it", () => {
  const v = withTasks([{ discrimination: 0.5 }, { discrimination: null, saturated: false }]);
  expect(taskQuality(v).listed?.items).toHaveLength(1);
});

it("plots field mean against discrimination, names only the outliers and keeps one overlap option", () => {
  const rows = [0.1, 0.12, 0.15, 0.11, 0.13, 0.14, 0.9].map((d, i) => ({ discrimination: d, field_mean: i / 10 }));
  const built = taskDifficulty(withTasks(rows));
  const [series] = built.opt.series as { data: { value: number[]; label: { show: boolean } }[]; labelLayout: Record<string, unknown> }[];
  expect(series.data.map((d) => d.value[0])).toEqual(rows.map((r) => r.field_mean));
  expect(series.data.filter((d) => d.label.show).map((d) => d.value[1])).toEqual([0.9]);
  expect(series.labelLayout).toEqual({ hideOverlap: true });
  expect(outliers([1, 2, 3, 4, 5]).size).toBe(0);
});

it("marks a task pair as a duplicate in dark only when it is significant, and states the chance count", () => {
  const [a, b] = stored.tasks.map((t) => t.task);
  const pairs = [{ a, b, r: 0.95 }, { a: b, b: a, r: 0.95 }, { a, b: a, r: 1 }, { a: b, b, r: 1 }];
  const marks = (list: [string, string][]) => ({ threshold: 0.9, groups: 3, pairs: 1, chance: 0.4, marks: list });
  const grey = taskCorr(patched({ stats: { ...stored.stats, task_corr: pairs, task_corr_marks: marks([]) } }));
  const dark = taskCorr(patched({ stats: { ...stored.stats, task_corr: pairs, task_corr_marks: marks([[a, b]]) } }));
  const dots = (b: typeof grey) => (b.opt.series as { name?: string; data: { itemStyle: { color: string } }[] }[]).find((x) => x.name === "may duplicate")!.data;
  expect(dots(grey).map((d) => d.itemStyle.color)).toEqual(["#b9c0c8", "#b9c0c8"]);
  expect(dots(dark).map((d) => d.itemStyle.color === "#b9c0c8")).toEqual([false, false]);
  expect(grey.note).toContain("0 are significant for 3 run groups");
  expect(grey.note).toContain("Chance alone would give about 0 among 1");
});

it("draws the length plot's reward axis from its own values, not a fixed 0 to 1, and names the within-task statistic", () => {
  const v = patched({ stats: { ...stored.stats, length_bias: { n: 6, p: 0.04, rho: 0.3, tasks: 3, points: [[1000, -0.405], [2000, 0.5], [3000, 0.9]] } } });
  const y = lengthBias(v).opt.yAxis as { min?: number; max?: number; scale?: boolean; name: string };
  expect(y.min).toBeUndefined();
  expect(y.max).toBeUndefined();
  expect(y.name).toContain("within each task");
  expect(whatWhy(v.m, "length_bias").why).not.toMatch(/grading length/);
});

it("shows a paired test's task count beside a gap on fewer than five tasks and no p for equal differences", () => {
  expect(gapN({ delta: 1, n: 2 })).toBe("+1.00 (n = 2)");
  expect(gapN({ delta: 1, n: 5 })).toBe("+1.00");
  expect(rawP({ p_t: null, delta: 1 })).toBe("all differences equal");
  expect(rawP({ p_t: 1, delta: 0 })).toBe("p = 1.000");
  const pairs = stored.stats.pairs.map((p) => ({ ...p, n: 2, p_t: null, p_holm: undefined, delta: 1 }));
  const row = headToHead({ ...patched({ stats: { ...stored.stats, pairs } }), lineup: ["c0", "c1"] });
  const [heat] = row.opt.series as { data: unknown[]; label: { formatter: (p: unknown) => string } }[];
  expect(heat.label.formatter({ data: heat.data[0] })).toBe("+1.00 (n = 2)\nall equal*");
  expect((row.opt.tooltip as { formatter: (p: unknown) => string }).formatter({ data: heat.data[0] })).toContain("all differences equal");
});

it("marks a Rasch ability placed on under five tasks with its count, and a tail of one value, on their rows", () => {
  const v = patched({ stats: { ...stored.stats, irt_ability: { c0: { ability: 0.5, se: 3, tasks: 1 }, c1: { ability: -0.2, se: 0.4, tasks: 254 } },
    config: { ...stored.stats.config, c0: { ...stored.stats.config.c0, cvar20_flat: true, cvar20: 0 } } } });
  const card = (id: string) => CARDS.find((c) => c.id === id)!;
  const state = { scope: "all", metric: "cvar20", tau: "0.5" };
  const labels = (id: string) => { const [bars] = card(id).build!(v, state, null).opt.series as { label?: { formatter: (p: unknown) => string }; data: { cfg: string }[] }[]; return bars; };
  const irt = labels("q-irt"), tail = labels("r-measures");
  const text = (bars: ReturnType<typeof labels>, cfg: string) => bars.label?.formatter({ dataIndex: bars.data.findIndex((d) => d.cfg === cfg), value: 0 }) ?? JSON.stringify(bars);
  const irtOpt = JSON.stringify(card("q-irt").build!(v, state, null).opt);
  expect(irtOpt).toContain("(n = 1)");
  expect(irtOpt).not.toContain("(n = 254)");
  expect(text(tail, "c0")).toContain("worst 20% all equal (0.00)");
  expect(irt).toBeDefined();
});

it("splits a trial's wall time into setup and agent work and puts grading after it as its own span", () => {
  const timed = ["setup_seconds", "agent_setup_seconds", "agent_execution_seconds", "verifier_seconds", "wall_seconds"].flatMap((key) =>
    // RandomBench's shape (2026-11-03): about ten minutes of agent work, then 75 s of grading.
    ["c0", "c1"].map((config) => ({ ...stored.configs[0], key, config, value: { verifier_seconds: 75, agent_execution_seconds: 600 }[key] ?? 10, mean: 10 })));
  const v = patched({ configs: [...stored.configs.filter((c) => c.key !== "wall_seconds"), ...timed] });
  const built = CARDS.find((c) => c.id === "t-split")!.build!(v, { scope: "all", metric: "", tau: "0.5" }, null);
  const series = built.opt.series as { name: string; label?: { formatter: (p: unknown) => string } }[];
  expect(series.map((x) => x.name)).not.toContain("Grading");
  const end = series.map((x) => x.label?.formatter({ dataIndex: 0 })).join("");
  expect(end).toMatch(/then .* grading/);
  // The right margin fits the end label at about 6.5 px a character, so it is never cut.
  expect((built.opt.grid as { right: number }).right).toBeGreaterThanOrEqual(end.length * 6.5);
});

it("divides the attempt-level agent failure rate by counted attempts only, as the stored measure does", () => {
  const scored = stored.outcomes.find((o) => o.outcome_class === "scored")!;
  const row = (outcome_class: string, fclass: string | null) => ({ ...scored, config: "c0", outcome_class, fclass, trials: 1, tasks: 1 });
  const v = patched({ outcomes: [row("scored", null), row("failed", "agent_error"), row("failed", "system"), row("void", null)] });
  const html = tooltipHtml(CARDS.find((c) => c.id === "r-fail")!.build!(v, { scope: "all", metric: "agent_failure", tau: "0.5" }, null).opt);
  expect(html).toContain("(1 of 2 attempts)");
});

it("counts every attempt in Trial outcomes and gives Failure signals the attempt-level rate beside the task average", () => {
  const v = patched({ outcomes: [...stored.outcomes, { config: "c0", outcome_class: "failed", fclass: "agent_error", no_answer: false, trials: 1, tasks: 1 }] });
  expect(CARDS.find((c) => c.id === "r-outcomes")!.sub!(v, "", "0.5")).toContain("including those a retry replaced");
  expect(tooltipHtml(CARDS.find((c) => c.id === "r-fail")!.build!(v, { scope: "all", metric: "agent_failure", tau: "0.5" }, null).opt)).toContain("Attempt-level rate");
});

it("draws length bias one series per run group, in each group's colour", () => {
  const v = view();
  const [a, b] = v.m.ids;
  const points: [number, number, string][] = [[100, 0.2, a], [300, 0.6, a], [200, 0.5, b]];
  const d = { ...v.m.d, stats: { ...v.m.d.stats, length_bias: { rho: 0.4, p: 0.2, n: 3, tasks: 2, points } } };
  const colours: Record<string, string> = { [a]: "#ff0000", [b]: "#00ff00" };
  const built = lengthBias({ ...v, m: buildModel(d), colorOf: (id: string) => colours[id] });
  const series = built.opt.series as { name: string; data: number[][]; itemStyle: { color: string } }[];
  expect(series.map((s) => [s.name, s.data.length])).toEqual([[v.m.label[a], 2], [v.m.label[b], 1]]);
  expect(series[0].itemStyle.color).not.toEqual(series[1].itemStyle.color);
});

/** An axis of ten sectors stored as `analyze_sectors` writes them: largest first, so the hues run in their validated order. */
function tenSectors(): SectorAxis {
  const term = (key: string, tasks: number) => ({ key, label: key, tasks, thin: tasks < 5, task_keys: [] });
  return { axis: "domain", primaries: true, unlabelled: 1, overall_order: [], cells: [], marks: [], ranks: [], balanced: [],
    terms: [40, 20, 12, 9, 6, 4, 3, 2, 2, 1].map((n, i) => term(`s${i}`, n)) };
}
/** The ring's one series as `sectorPie` builds it. */
type Ring = { type: string; radius: string[]; startAngle: number; minShowLabelAngle: number; labelLayout: { hideOverlap: boolean };
  label: { show: boolean; position: string; formatter: (p: { value: number }) => string; textBorderColor?: string; textBorderWidth?: number };
  data: { name: string; value: number; cfg?: string; itemStyle: { color: string; decal?: unknown; borderWidth?: number } }[] };

// Review finding (move the ring and upright cases out of this oversized file) does not hold: they build on this file's
// `view`, `patched` and `T` fixtures, which a split would copy, and no repository rule caps a test file's length.
it("draws every sector of an axis as a solid slice of a ring in the board's order: the eight hues, then their second steps", () => {
  const v = view();
  const [series] = sectorPie(v, tenSectors(), 320).opt.series as Ring[];
  expect(series.data.map((d) => d.name)).toEqual([...Array.from({ length: 10 }, (_, i) => `s${i}`), "No label"]);
  expect(series.data.map((d) => d.itemStyle.color)).toEqual([...SECTOR_HUES.light, SECTOR_SECOND_STEPS.light[1], SECTOR_SECOND_STEPS.light[3], T.grey]);
  expect(series.data.every((d) => d.itemStyle.decal === undefined)).toBe(true);
  // Sixteen sectors, the most the taxonomy has on a ring axis (capability), get sixteen different colours in each theme.
  const sixteen = { ...tenSectors(), unlabelled: 0, terms: Array.from({ length: 16 }, (_, i) => ({ key: `s${i}`, label: `s${i}`, tasks: 16 - i, thin: false, task_keys: [] })) };
  for (const T2 of [T, { ...T, panel: "#1f2329" }]) {
    const colours = (sectorPie({ ...v, T: T2 }, sixteen, 320).opt.series as Ring[])[0].data.map((d) => d.itemStyle.color);
    expect(new Set(colours).size).toBe(16);
  }
  // A slice is no click target, so it carries no key and no slice is outlined as a pick.
  expect(series.data.every((d) => d.cfg === undefined && d.itemStyle.borderWidth === undefined)).toBe(true);
});

it("draws the ring at the size it is given with each slice's share on it, leaving a label off a slice too narrow to hold it", () => {
  const v = view();
  const built = sectorPie(v, tenSectors(), 480);
  const [series] = built.opt.series as Ring[];
  expect(built.h).toBe(480);
  expect([series.type, series.radius, series.startAngle, series.label.show, series.label.position]).toEqual(["pie", ["56%", "88%"], 90, true, "inside"]);
  // 40 of the axis's 100 tasks, as the slice's own label.
  expect(series.label.formatter({ value: 40 })).toBe("40%");
  // Solid slices need no outline round their labels.
  expect([series.label.textBorderColor, series.label.textBorderWidth]).toEqual([undefined, undefined]);
  expect(series.labelLayout.hideOverlap).toBe(true);
  // The angle a label needs falls as the ring grows, since the same label spans less of a wider arc.
  const small = (sectorPie(v, tenSectors(), 240).opt.series as Ring[])[0].minShowLabelAngle;
  expect(series.minShowLabelAngle).toBeGreaterThan(0);
  expect(small).toBeCloseTo(series.minShowLabelAngle * 2, 5);
});

it("works out WCAG contrast, laying a translucent colour over the panel under it", () => {
  expect(contrast("#000", "#fff")).toBeCloseTo(21, 5);
  expect(contrast("#777777", "#777777")).toBeCloseTo(1, 5);
  // Half-clear black over white is the mid grey #808080 (3.95:1 against white).
  expect(contrast("#fff", "rgba(0,0,0,0.5)", "#fff")).toBeCloseTo(contrast("#fff", "#808080"), 1);
});

it("prints each slice's share in whichever of the text colour and the darker background reads better on it, in both themes", () => {
  const v = view();
  // The app's page, panel and text tokens as the canvas resolves them, light then dark: the dark page is darker than its
  // panel, so it is the dark theme's dark candidate; the light page is white, lighter than the panel, so the panel stays.
  const themes = [{ ...T, bg: "rgb(255,255,255)", panel: "rgb(252,253,254)", ink: "rgb(13,24,36)", grey: "rgba(91,107,122,0.4)" },
    { ...T, bg: "rgb(25,31,35)", panel: "rgb(33,40,46)", ink: "rgb(237,243,247)", grey: "rgba(150,163,175,0.4)" }];
  const deep = [themes[0].panel, themes[1].bg];
  const sixteen = { ...tenSectors(), terms: Array.from({ length: 16 }, (_, i) => ({ key: `s${i}`, label: `s${i}`, tasks: 16 - i, thin: false, task_keys: [] })) };
  themes.forEach((T2, t) => {
    const [series] = sectorPie({ ...v, T: T2 }, sixteen, 320).opt.series as Ring[];
    for (const d of series.data) {
      const ink = (d as { label?: { color?: string } }).label?.color ?? "";
      const other = ink === deep[t] ? T2.ink : deep[t];
      expect([deep[t], T2.ink]).toContain(ink);
      expect(contrast(ink, d.itemStyle.color, T2.panel)).toBeGreaterThanOrEqual(contrast(other, d.itemStyle.color, T2.panel));
    }
  });
  // The dark theme's pale blue second step (#92c1fd) takes the page colour, not the panel's.
  const [dark] = sectorPie({ ...v, T: themes[1] }, sixteen, 320).opt.series as Ring[];
  expect((dark.data[8] as { label?: { color?: string } }).label?.color).toBe(themes[1].bg);
  // Amber (#eda100) took white ink at about 2.2:1 before; dark text reads on it.
  const [light] = sectorPie({ ...v, T: themes[0] }, sixteen, 320).opt.series as Ring[];
  expect((light.data[3] as { label?: { color?: string } }).label?.color).toBe(themes[0].ink);
});

it("names the hovered slice's sector in a card with its definition, tasks and share, as the original pie did", () => {
  const v = view();
  const built = sectorPie(v, tenSectors(), 320, new Map([["domain|s1", "What s1 covers."]]));
  const tip = built.opt.tooltip as { formatter: (p: unknown) => string };
  const [series] = built.opt.series as Ring[];
  const card = tip.formatter({ data: series.data[1] });
  expect(card).toContain("s1");
  expect(card).toContain("What s1 covers.");
  expect(card).toMatch(/Tasks.*20/);
  expect(card).toMatch(/Share.*20%/);
});

/** The stored board with one domain of six tasks whose run groups score *cells* as reward, parsed as the page parses it. */
const withTerm = (cells: { config: string; mean: number; n_tasks: number }[]) => patched({ sectors: {
  gate: { ok: true, tasks: 30, labelled: 30, sectors: 3, min_tasks: 30, min_sectors: 3, thin: 5 }, cross: [],
  axes: [{ axis: "domain", primaries: true, unlabelled: 0, overall_order: [], marks: [], ranks: [], balanced: [],
    terms: [{ key: "s1", label: "s1", tasks: 6, thin: false, task_keys: [] }],
    cells: cells.map((c) => ({ ...c, term: "s1", key: "reward", sd: null })) }] } });
/** *v*'s one term drawn as upright bars on a 1440 px row. */
const termBars = (v: View) => termScores(v, v.m.d.sectors!.axes[0], v.m.d.sectors!.axes[0].terms[0], "all", (n, chars) => rowFit(n, 1440, { chars }));
/** A term's bars: each bar's label as drawn and its hover card, by run group. */
function barsOf(v: View) {
  const built = termBars(v);
  const series =(built.opt.series as { data: { cfg: string; value: number }[]; label: { formatter: (p: unknown) => string } }[])[0];
  const tooltip = built.opt.tooltip as { formatter: (p: unknown) => string };
  return Object.fromEntries(series.data.map((d, dataIndex) =>
    [d.cfg, { label: series.label.formatter({ dataIndex, value: d.value }), tip: tooltip.formatter({ dataIndex, data: d }) }]));
}

it("labels a term's bar with its value alone, and gives every bar its scored-task count on hover", /** A bar over fewer tasks prints its value with no note. */ () => {
  const [a, b] = stored.configurations.map((c) => c.key);
  const bars = barsOf(withTerm([{ config: a, mean: 0.5, n_tasks: 6 }, { config: b, mean: 0.9, n_tasks: 1 }]));
  // A task the run group only failed has no reward, so the count is of scored tasks, not of tasks it ran.
  expect(bars[b].label).toBe("0.90");
  expect(bars[a].label).toBe("0.50");
  expect(bars[b].tip).toMatch(/Scored tasks[\s\S]*1 of 6/);
  expect(bars[a].tip).toMatch(/Scored tasks[\s\S]*6 of 6/);
});

it("draws the All chip's bars as a term's, from each run group's overall mean reward: value alone, scored tasks of the board's on hover", () => {
  const v = withTerm([]);
  const built = overallScores(v, "all", (n, chars) => rowFit(n, 1440, { chars }));
  const series = (built.opt.series as { type: string; data: { cfg: string; value: number }[]; label: { formatter: (p: unknown) => string } }[])[0];
  const tooltip = built.opt.tooltip as { formatter: (p: unknown) => string };
  const outcome = metricRows(v, "reward", "all").sort((x, y) => y.value! - x.value!);
  expect([series.type, built.fit !== undefined]).toEqual(["bar", true]);
  expect(series.data.map((d) => [d.cfg, d.value])).toEqual(outcome.map((r) => [r.config, r.value]));
  series.data.forEach((d, dataIndex) => {
    expect(series.label.formatter({ dataIndex, value: d.value })).toBe(d.value.toFixed(2));
    expect(tooltip.formatter({ dataIndex, data: d })).toMatch(new RegExp(`Scored tasks[\\s\\S]*${v.m.row("reward", d.cfg)!.n} of 30`));
  });
});

it("draws a term's bars upright as the public page does: best first from the left, in each run group's colour, value above", () => {
  const [a, b] = stored.configurations.map((c) => c.key);
  const v = withTerm([{ config: a, mean: 0.5, n_tasks: 6 }, { config: b, mean: 0.9, n_tasks: 6 }]);
  const colours: Record<string, string> = { [a]: PALETTE[3], [b]: PALETTE[5] };
  const built = termBars({ ...v, colorOf: (id) => colours[id] ?? null });
  const x = built.opt.xAxis as { type: string; data: string[]; axisLabel: { rotate: number; interval: number; overflow: string; width?: number; formatter: (name: string) => string } };
  const y = built.opt.yAxis as { type: string; min: number; max: number; interval: number; axisLabel: { show: boolean } };
  // Names stand whole under the axis, leaning 20 degrees off upright to one row of swatches under it: no width to cut them to.
  expect([x.type, x.data, x.axisLabel.rotate, x.axisLabel.interval]).toEqual(["category", [v.m.label[b], v.m.label[a]], 70, 0]);
  expect([x.axisLabel.overflow, x.axisLabel.width]).toEqual(["none", undefined]);
  // The swatch ends the name, so with the name turned to read up every swatch sits at the axis.
  expect(x.axisLabel.formatter(v.m.label[b])).toMatch(new RegExp(`^\\{[bn]u\\|${v.m.label[b]}\\}\\{s5\\|\\}$`));
  const rich = x.axisLabel as unknown as { rich: Record<string, { padding: number[] }> };
  expect([rich.rich.nu.padding, rich.rich.bu.padding]).toEqual([[0, 6, 0, 0], [0, 6, 0, 0]]);
  expect([y.type, y.min, y.max, y.interval, y.axisLabel.show]).toEqual(["value", 0, 1, 0.25, false]);
  const [bars] = built.opt.series as { type: string; barWidth: number; barMaxWidth?: number; label: { position: string }; data: { cfg: string; itemStyle: { color: string; borderRadius: number[] } }[] }[];
  expect([bars.type, bars.barWidth, bars.barMaxWidth, bars.label.position]).toEqual(["bar", 48, undefined, "top"]);
  expect(bars.data.map((d) => [d.cfg, d.itemStyle.color, d.itemStyle.borderRadius])).toEqual([[b, PALETTE[5], [3, 3, 0, 0]], [a, PALETTE[3], [3, 3, 0, 0]]]);
  // Two 64 px slots, the plot's 8 px sides and the first names' lean: the chart is as wide as its bars need, as tall as the row.
  const fit = rowFit(2, 1440, { chars: [v.m.label[b].length, v.m.label[a].length] });
  expect([built.w, built.h, built.fit]).toEqual([2 * 64 + 16 + fit.lean, 472, fit]);
  // The plot starts past the lean, and the names are held inside the canvas rather than inside the plot.
  const grid = built.opt.grid as { left: number; containLabel?: boolean; outerBoundsMode: string };
  expect([grid.left, grid.containLabel, grid.outerBoundsMode]).toEqual([8 + fit.lean, undefined, "auto"]);
});

it("grows the upright chart for a name too long for the row, so the plot keeps its least height under the means", () => {
  const [a, b] = stored.configurations.map((c) => c.key);
  const v = withTerm([{ config: a, mean: 0.5, n_tasks: 6 }, { config: b, mean: 0.9, n_tasks: 6 }]);
  /** The term's upright chart with run group *a* named *name*. */
  const named = (name: string) => termBars({ ...v, m: { ...v.m, label: { ...v.m.label, [a]: name } } });
  // A 31 character name fits the 472 px row.
  expect(named("Opus 5.5 high · antigravity-cli").h).toBe(472);
  // An 80 character name takes 7 px a character plus its gap and swatch, leaning 20 degrees, and half its 14 px line;
  // the chart grows so 200 px of plot stay above it, under the 26 px the means use and the 10 px margin.
  const lean = Math.PI / 9;
  expect(named("x".repeat(80)).h).toBe(Math.ceil(26 + 200 + 10 + Math.cos(lean) * (80 * 7 + 6 + 9) + Math.sin(lean) * 7));
});

it("sizes the card's row by run group count and width: the ring 28% of the row at any count, the bars thinning beside it", /** Fails if the ring beside the bars is not 28% of the row held to 320 to 472 px, or a row's slot, bar or scroll differs from the table. */ () => {
  // [groups, row width, beside, slot, bar, gap, ring, scrolls]; widths are the row's own, not the page's.
  const table = [
    [1, 390, 0, 64, 48, 16, 390, 0], [5, 390, 0, 64, 48, 16, 390, 0], [11, 390, 0, 40, 30, 10, 390, 1],
    [15, 390, 0, 40, 30, 10, 390, 1], [20, 390, 0, 40, 30, 10, 390, 1], [30, 390, 0, 40, 30, 10, 390, 1],
    [1, 1024, 1, 64, 48, 16, 320, 0], [5, 1024, 1, 64, 48, 16, 320, 0], [11, 1024, 1, 58, 44, 14, 320, 0],
    [15, 1024, 1, 43, 32, 11, 320, 0], [20, 1024, 1, 40, 30, 10, 320, 1], [30, 1024, 1, 40, 30, 10, 320, 1],
    [1, 1440, 1, 64, 48, 16, 403, 0], [5, 1440, 1, 64, 48, 16, 403, 0], [11, 1440, 1, 64, 48, 16, 403, 0],
    [15, 1440, 1, 64, 48, 16, 403, 0], [20, 1440, 1, 49, 37, 12, 403, 0], [30, 1440, 1, 40, 30, 10, 403, 1],
    [1, 1920, 1, 64, 48, 16, 472, 0], [5, 1920, 1, 64, 48, 16, 472, 0], [11, 1920, 1, 64, 48, 16, 472, 0],
    [15, 1920, 1, 64, 48, 16, 472, 0], [20, 1920, 1, 64, 48, 16, 472, 0], [30, 1920, 1, 46, 35, 11, 472, 0],
  ];
  for (const [n, width, ...want] of table) {
    const f = rowFit(n, width);
    expect([n, width, Number(f.beside), f.slot, f.bar, f.gap, f.ring, Number(f.scrolls)]).toEqual([n, width, ...want]);
    // Beside the ring the bars take the room the ring and the 40 px gap leave, scrolling past it; stacked on a phone,
    // each takes the row's width or less.
    expect(f.chart).toBe(n * f.slot + 16);
    expect(f.bars).toBe(Math.min(f.chart, f.beside ? width - 40 - f.ring : width));
    if (f.beside) expect(f.ring).toBe(Math.min(472, Math.max(320, Math.round(width * 0.28))));
    else expect(f.ring).toBeLessThanOrEqual(width);
  }
  // A 1440 px page's row is 1376 px wide: 20 run groups fit unscrolled at 46 px a slot beside its 385 px ring.
  expect(rowFit(20, 1376)).toMatchObject({ slot: 46, bar: 35, gap: 11, ring: 385, scrolls: false });
  expect(rowFit(11, 1376)).toMatchObject({ slot: 64, bar: 48, gap: 16, ring: 385, scrolls: false });
  // With no ring the bars measure their slots against the whole row. A notice in the bars' place keeps the ring at 28% of the
  // row beside it; with no bars and no notice the ring stands alone at its largest, as the public page's does.
  expect(rowFit(30, 1440, { ringed: false })).toMatchObject({ beside: false, slot: 47, ring: 0, scrolls: false });
  expect(rowFit(0, 1440, { notice: true })).toMatchObject({ beside: true, bars: 0, chart: 0, ring: 403 });
  expect(rowFit(0, 1440)).toMatchObject({ beside: false, bars: 0, chart: 0, ring: 472 });
  expect(rowFit(0, 390)).toMatchObject({ beside: false, ring: 390 });
});

it("gives the bars the widest slot whose bars and lean fit their room in every layout, scrolling only at 40 px slots", /** Fails if bars scroll above 40 px slots, or take a slot under 64 px while a slot 1 px wider would still fit. */ () => {
  /** *n* names of 10 characters, but one of *long* characters at *at*, left to right. */
  const names = (n: number, at: number, long: number) => Array.from({ length: n }, (_, i) => (i === at ? long : 10));
  /** How far names *chars* long lean past the plot's 8 px left side at *slot* px slots: each reaches left of its tick sin 20 deg
      of its run (7 px a character plus 15 px) and cos 20 deg of half its 14 px line, and tick i sits (i + 0.5) slots in. */
  const leanAt = (chars: number[], slot: number) => Math.max(0, Math.ceil(Math.max(0, ...chars.map((c, i) => Math.sin(Math.PI / 9) * (c * 7 + 15) + Math.cos(Math.PI / 9) * 7 - slot * (i + 0.5))) - 8));
  let checked = 0, stacked = 0;
  for (const width of [390, 600, 700, 800, 1024, 1376, 1920]) for (const ringed of [true, false]) for (const n of [1, 3, 5, 8, 10, 12, 15, 20, 30]) for (const [at, long] of [[0, 10], [0, 60], [2, 80], [4, 120]]) {
    const chars = names(n, at, long);
    const fit = rowFit(n, width, { ringed, chars });
    const where = `${width} px, ${ringed ? "ringed" : "no ring"}, ${n} groups, a ${long}-character name at ${at}`;
    // Stacked or ringless the bars have the whole row; beside the ring, the row less the ring and the gap.
    const room = fit.beside ? width - fit.ring - 40 : width;
    if (fit.scrolls) expect(fit.slot, where).toBe(40);
    // Under 64 px, a slot 1 px wider would overflow the room: its n slots, the plot's 16 px of sides and its names' lean.
    else if (fit.slot < 64) expect(n * (fit.slot + 1) + 16 + leanAt(chars, fit.slot + 1), where).toBeGreaterThan(room);
    checked++;
    if (!fit.beside) stacked++;
  }
  expect(checked).toBeGreaterThan(400);
  expect(stacked).toBeGreaterThan(100);
});

it("reserves a leaning name's reach left of the bars out of the bars' room, never out of the ring", /** Fails if a leaning name's reach comes out of the ring instead of the bars' room, or neighbouring names touch. */ () => {
  // A 31 character name first reaches sin 20 deg of its 232 px plus cos 20 deg of half its line left of its tick: 86 px,
  // past the first half slot and the plot's 8 px side by 46 px at 64 px slots, and by 57 px at 43 px slots.
  const long = [31, 20, 20, 20, 20, 20, 20, 20, 20, 20, 20];
  expect(rowFit(11, 1374, { chars: long })).toMatchObject({ slot: 64, bar: 48, lean: 46, chart: 11 * 64 + 16 + 46, bars: 766, ring: 385, scrolls: false });
  const twenty = [31, 31, ...Array(18).fill(20)];
  expect(rowFit(20, 1374)).toMatchObject({ slot: 46, ring: 385, scrolls: false });
  expect(rowFit(20, 1374, { chars: twenty })).toMatchObject({ slot: 43, lean: 57, chart: 20 * 43 + 16 + 57, bars: 933, ring: 385, scrolls: false });
  // Stacked on a phone the bars keep the row's width and scroll; a name that ends past the first slots adds nothing.
  expect(rowFit(11, 390, { chars: long })).toMatchObject({ beside: false, slot: 40, lean: 58, bars: 390, ring: 390, scrolls: true });
  expect(rowFit(11, 1374, { chars: [6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 31] })).toMatchObject({ lean: 0, chart: 11 * 64 + 16 });
  // Neighbouring names lie slot x cos 20 deg apart across their lines: past their 14 px line by 20 px or more at every fit.
  for (const [n, width] of [[11, 1374], [15, 1374], [20, 1374], [11, 390], [30, 390]])
    expect(rowFit(n, width).slot * Math.cos(Math.PI / 9) - 14).toBeGreaterThan(20);
});

it("keeps the ring's size beside the bars however far a long name leans, the bars scrolling instead", /** Fails if a long first name shrinks or stacks the ring: its lean must come out of the bars' room, which then scrolls. */ () => {
  for (const n of [8, 10]) for (const width of [680, 800, 1024]) for (const first of [60, 80, 150, 200]) {
    const f = rowFit(n, width, { chars: [first, ...Array(n - 1).fill(20)] });
    expect([n, width, first, f.beside, f.ring, f.bars, f.scrolls]).toEqual([n, width, first, true, 320, Math.min(f.chart, width - 360), f.chart > width - 360]);
  }
  // A 150 character first name took the ring to -23 px beside eight bars in a 680 px row; the ring now keeps 320 px.
  expect(rowFit(8, 680, { chars: [150, ...Array(7).fill(20)] })).toMatchObject({ beside: true, ring: 320, bars: 320, scrolls: true });
  // At a 1374 px row the ring keeps 385 px beside 11 run groups and beside 20 with two 31 character names.
  expect(rowFit(11, 1374, { chars: [31, ...Array(10).fill(20)] })).toMatchObject({ beside: true, ring: 385 });
  expect(rowFit(20, 1374, { chars: [31, 31, ...Array(18).fill(20)] })).toMatchObject({ beside: true, ring: 385 });
});

it("opens an upright chart's hover card whole: left of the pointer beside the ring, centred on stacked bars, confined when they scroll", () => {
  const v = view();
  const rows = v.m.ids.map((config) => ({ config, value: 0.4 }));
  type Tip = { confine: boolean; extraCssText: string; position?: (pt: number[], p: unknown, d: unknown, r: unknown, size: { contentSize: number[]; viewSize: number[] }) => number[] };
  // Beside the ring the bars sit against the card's right edge, so the card opens to their left, centred on the pointer.
  const beside = ranked(v, rows, "reward", { unit: "fraction", upright: (n, chars) => rowFit(n, 1440, { chars }) }).opt.tooltip as Tip;
  expect(beside.confine).toBe(false);
  // The card sits inside an 80 px chart, which would squeeze it to that width; it takes its own width, up to 340 px.
  expect(beside.extraCssText).toMatch(/max-width:340px;.*width:max-content;$/);
  expect(beside.position!([40, 200], null, null, null, { contentSize: [150, 60], viewSize: [80, 472] })).toEqual([40 - 150 - 12, 170]);
  // Stacked under the ring on a phone the bars are centred in the row, so the card centres on them.
  const stacked = ranked(v, rows, "reward", { unit: "fraction", upright: (n, chars) => rowFit(n, 390, { chars }) }).opt.tooltip as Tip;
  expect([stacked.confine, stacked.extraCssText.endsWith("width:max-content;")]).toEqual([false, true]);
  expect(stacked.position!([40, 200], null, null, null, { contentSize: [150, 60], viewSize: [80, 472] })).toEqual([(80 - 150) / 2, 170]);
  // Scrolling bars keep the card inside the chart, as before.
  for (const width of [60, 1024]) {
    const fit = (n: number, chars: number[]) => rowFit(width === 1024 ? 30 : n, width, { chars });
    const kept = ranked(v, rows, "reward", { unit: "fraction", upright: fit }).opt.tooltip as Tip;
    expect([width, kept.confine, kept.position]).toEqual([width, true, undefined]);
  }
});

it("hangs a negative upright bar below the line with its value under it, and leaves both ends of an unbounded axis to the chart", () => {
  const v = view();
  const [first, ...rest] = v.m.ids;
  const built = ranked(v, [{ config: first, value: -0.3 }, ...rest.map((config) => ({ config, value: 0.4 }))], "reward", { unit: "fraction", upright: (n, chars) => rowFit(n, 1440, { chars }) });
  const [bars] = built.opt.series as { data: { cfg: string; label?: { position: string }; itemStyle: { borderRadius: number[] } }[] }[];
  const low = bars.data.find((d) => d.cfg === first)!;
  expect([low.label?.position, low.itemStyle.borderRadius]).toEqual(["bottom", [0, 0, 3, 3]]);
  const y = built.opt.yAxis as { min?: number; max?: number };
  expect([y.min, y.max]).toEqual([undefined, undefined]);
});

it("prints a thin term's bar values in the muted ink, as its row is greyed in the grid, and any other term's as before", () => {
  const [a] = stored.configurations.map((c) => c.key);
  const v = withTerm([{ config: a, mean: 0.5, n_tasks: 3 }]);
  const label = () => (termBars(v).opt.series as { label: { color?: string } }[])[0].label.color;
  expect(label()).not.toBe(v.T.muted);
  v.m.d.sectors!.axes[0].terms[0].thin = true;
  expect(label()).toBe(v.T.muted);
});

it("draws a term's bars from its own reward cells alone, never another term's or another measure's", () => {
  const [a, b] = stored.configurations.map((c) => c.key);
  const v = withTerm([{ config: a, mean: 0.5, n_tasks: 6 }]);
  v.m.d.sectors!.axes[0].cells.push({ config: b, term: "s2", key: "reward", mean: 0.9, n_tasks: 6, sd: null },
    { config: b, term: "s1", key: "input_tokens", mean: 1200, n_tasks: 6, sd: null });
  expect((termBars(v).opt.series as { data: { cfg: string; value: number }[] }[])[0].data.map((d) => [d.cfg, d.value])).toEqual([[a, 0.5]]);
});
