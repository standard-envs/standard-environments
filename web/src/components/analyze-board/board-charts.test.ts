import { render, screen } from "@testing-library/react";
import { createElement, Fragment } from "react";
import { expect, it, vi } from "vitest";
import { boardSchema } from "@/data/analyze-board";
import { buildModel, fmt, gapN, labelFor, meta, pIs, rawP, say, whatWhy } from "./board-model";
import { CARDS, SECTORS } from "./board-cards";
import { coverBars, frontierScatter, outliers, passBars, referenceJudgeBars, taskBars, taskDifficulty, taskGaps, stacked, headToHead, judgeCases, judgeDumbbell, metricRows, outcomes, rankChart, ranked, taskQuality, tick, typicalTask } from "./board-charts";
import { overallScores, termScores } from "./board-sector-charts";
import { contrast, PALETTE } from "./board-theme";
import * as echarts from "echarts";
import { rowFit, uprightFormat, type Built, type FigureOf, type Option, type View } from "./chart-primitives";
import { moved } from "./fixtures/frontier-rows";
import stored from "./fixtures/stored-board.json";
import { rewardMetricBoard } from "./fixtures/reward-metric-board";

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
  // Every task discriminates, so the discrimination chart's tooltip names each one.
  const tasks = v.m.tasks.map((task, i) => ({ task, field_mean: 0.5, spread: 0.1, discrimination: (i + 1) / 10, saturated: false }));
  const discriminating = { ...v, m: buildModel({ ...v.m.d, stats: { ...v.m.d.stats, tasks } }) };
  for (const html of [tooltipHtml(ranked(v, rows, "reward").opt), tooltipHtml(taskQuality(discriminating).opt)]) {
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

/** The stored board with a third run group, a copy of the first. */
const withThird = () => patched({ configurations: [...stored.configurations, { ...stored.configurations[0], key: "c2", id: "c2" }] });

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

it("keeps a recorded $0 on a linear ranking from zero instead of skipping it", () => {
  const v = patched({});
  const [zero, ...rest] = v.m.ids;
  const built = ranked(v, [{ config: zero, value: 0 }, ...rest.map((config) => ({ config, value: 1.5 }))], "cost_usd", { unit: "usd", upright: wide });
  expect(built.skipped).toBeUndefined();
  expect(drawnBars(built)[0]).toEqual([zero, 0]);
  const allZero = ranked(v, v.m.ids.map((config) => ({ config, value: 0 })), "cost_usd", { unit: "usd", upright: wide });
  expect(drawnBars(allZero)).toEqual(v.m.ids.map((id) => [id, 0]));
});

it("ranks a median-aggregated metric by its stored value, with no interval", () => {
  const [first] = stored.configurations;
  const v = patched({ configs: stored.configs.map((r) => (r.config === first.key && r.key === "input_tokens" ? { ...r, mean: 34000, value: 1000 } : r)) });
  const [row] = metricRows(v, "input_tokens", "all").filter((r) => r.config === first.key);
  expect([row.value, row.low, row.high]).toEqual([1000, null, null]);
});

/** Upright bars fitted to a 1440 px row with no ring, as a bar card lays them out on a desktop. */
const wide = (n: number, chars: number[]) => rowFit(n, 1440, { ringed: false, chars });
/** *v*'s bars of *key* on Time and speed's Ranked, over every run group. */
const onRanked = (v: View, key: string) => CARDS.find((c) => c.id === "t-rank")!.upright!(v, { scope: "all", metric: key, tau: "0.5" }, wide);
/** A built bar chart's bars, as run group and value, left to right, or its one figure, as run group and printed value. */
const drawnBars = (built: { opt: Option; figure?: FigureOf }) => built.figure ? [[built.figure.config, built.figure.values[0][1]]] : (built.opt.series as { type: string; data: { cfg: string; value: number }[] }[])[0].data.map((d) => [d.cfg, d.value]);

it("ranks only present native precision, recall and F1 as upright bars with measured coverage", () => {
  const card = CARDS.find((c) => c.id === "q-agent-metrics")!;
  const v = patched(rewardMetricBoard());
  const [a, b] = v.m.ids;
  expect(card.list!(patched({}), null)).toEqual([]);
  expect(card.list!(patched(rewardMetricBoard(["findings", "validator/recall"])), null)).toEqual([]);
  expect(card.list!(v, null)).toEqual(["reward:precision", "reward:recall", "reward:f1"]);
  /** Draw the card's selected dimension for the given scope. */
  const draw = (metric: string, scope = "all") => card.upright!(v, { metric, scope, tau: "0.5" }, wide);
  const recall = draw("reward:recall");
  expect(recall.opt.yAxis).toMatchObject({ type: "value", min: 0, max: 1 });
  expect(recall.opt.xAxis).toMatchObject({ type: "category" });
  expect(drawnBars(recall)).toEqual([[b, 0.75], [a, 0]]);
  expect(drawnBars(draw("reward:f1"))).toEqual([[a, 0.5], [b, 0.5]]);
  const precision = draw("reward:precision", "lineup");
  expect(drawnBars(precision)).toEqual([[b, "0.80"]]);
  expect(precision.missing).toEqual([a]);
  expect(precision.figure!.lines).toEqual(expect.arrayContaining([["Coverage", expect.stringMatching(/recorded on 2 of 3 tasks/)], ["Trials", "2"]]));
  expect(card.detail!(v, "reward:precision", "0.5")).toContain("1 of 2 run groups");
});

/** The stored board with both run groups scored on 362 tasks, as RandomBench's groups were (2026-12-22, STA-1218), and *patch* on it. */
const scoredOn362 = (patch: Record<string, unknown>) => patched({ configurations: stored.configurations.map((c) => ({ ...c, tasks: 362, task_count: 362 })), ...patch });

it("offers no precision when every run group measured it on 3 of its 362 scored tasks, though the tasks differ", () => {
  const key = "reward:precision", tasks = modelTasks();
  const v = scoredOn362({ configs: [...stored.configs, configRow(key, "c0", 2 / 3), configRow(key, "c1", 2 / 3)],
    cells: [...stored.cells, ...["c0", "c1"].flatMap((c) => tasks.map((t, i) => taskCell(key, c, t, i < 2 ? 1 : 0)))] });
  expect(v.m.flat(key)).toBe(false);
  expect(CARDS.find((c) => c.id === "q-agent-metrics")!.list!(v, null)).toEqual([]);
});

it("offers recall on exactly half of the scored tasks, and names the precision beside it with its best count", () => {
  const v = scoredOn362({ configs: [...stored.configs, configRow("reward:recall", "c0", 0.5, 181), configRow("reward:recall", "c1", 0.9, 180),
    configRow("reward:precision", "c0", 0.7, 3), configRow("reward:precision", "c1", 0.7, 10)] });
  const card = CARDS.find((c) => c.id === "q-agent-metrics")!;
  expect(card.list!(v, null)).toEqual(["reward:recall"]);
  expect(card.thin!(v)).toEqual([["reward:precision", "10 of 362 tasks"]]);
  const built = card.upright!(v, { metric: "reward:recall", scope: "all", tau: "0.5" }, wide);
  expect(drawnBars(built)).toEqual([["c0", "0.50"]]);
  expect([built.missing, built.thin]).toEqual([["c1"], { c1: "180 of 362 tasks" }]);
  // (i) counts the run groups that recorded it at all, the thin one too.
  expect(card.detail!(v, "reward:recall", "0.5")).toContain("2 of 2 run groups");
});

it("draws reasoning tokens per round only for a run group that recorded them on half of its scored tasks", () => {
  const round = (config: string, key: string, tasks: number, retried_tasks = 0) => ({ config, key, total: 100 * tasks, tasks, retried: 0, retried_tasks });
  const v = scoredOn362({ usage: { rounds: [round("c0", "reasoning_tokens", 57, 2), round("c1", "reasoning_tokens", 362), round("c0", "cached_tokens", 9, 1)] } });
  const [card, retries] = ["c-round", "c-retried"].map((id) => CARDS.find((c) => c.id === id)!);
  const ask = { metric: "reasoning_tokens", scope: "all", tau: "0.5" };
  for (const c of [card, retries]) {
    expect(c.list!(v, null)).toEqual(["reasoning_tokens"]);
    expect(c.thin!(v)).toEqual([["cached_tokens", "9 of 362 tasks"]]);
    const built = c.upright!(v, ask, wide);
    // c1 did not retry, so Retries and relaunches per round has no bar for it either.
    if (c === card) expect(drawnBars(built).map(([id]) => id)).toEqual(["c1"]);
    else expect(built.empty).toMatch(/under half/);
    expect(built.thin).toEqual({ c0: "57 of 362 tasks" });
  }
  // The only retries sit in rounds too thin to draw, so Retries and relaunches per round would open on $0 bars alone.
  expect(retries.show!(v, null)).toBe(false);
  // A lineup of thin run groups alone did record the measure, so the empty chart must not say otherwise.
  expect(card.upright!({ ...v, lineup: ["c0"] }, { ...ask, scope: "lineup" }, wide).empty).toMatch(/under half/);
});

it("takes a measure recorded on 1 task off Ranked, even one with a single value, and keeps it on By task", () => {
  const [t0, t1] = modelTasks();
  const v = scoredOn362({ configs: [...stored.configs, configRow("turns", "c0", 5, 1), configRow("turns", "c1", 9, 1), configRow("models_used", "c0", 1, 2)],
    cells: [...stored.cells, taskCell("turns", "c0", t0, 5), taskCell("turns", "c1", t0, 9), taskCell("models_used", "c0", t0, 1), taskCell("models_used", "c0", t1, 1)] });
  const [ranks, byTask] = ["b-rank", "b-task"].map((id) => CARDS.find((c) => c.id === id)!);
  expect(ranks.list!(v, null)).toEqual([]);
  // `models_used` is flat too; the card names it once, as too thin.
  expect([ranks.flat!(v), ranks.thin!(v)]).toEqual([[], [["turns", "1 of 362 tasks"], ["models_used", "2 of 362 tasks"]]]);
  expect(byTask.list!(v, null)).toEqual(["turns"]);
  expect(drawnBars(taskBars(v, "turns", t0, wide))).toEqual([["c1", 9], ["c0", 5]]);
});

it("shows invented claims only for a run group assessed on half of its scored attempts", () => {
  const card = CARDS.find((c) => c.id === "q-invented-claims")!;
  /** The board with c0 assessed on *assessed* attempts of its *of*, and c1 on none. */
  const claims = (assessed: number, of: number) => patched({ stats: { ...stored.stats, invented_claims: { total: { invented: 1, assessed, unknown: 2 * of - assessed, rate: 1 / assessed },
    configs: [{ config: "c0", invented: 1, assessed, unknown: of - assessed, rate: 1 / assessed }, { config: "c1", invented: 0, assessed: 0, unknown: of, rate: null }] } } });
  expect(card.show!(claims(1, 362), null)).toBe(false);
  expect(card.show!(claims(4, 6), null)).toBe(true);
  /** The card drawn over every run group. */
  const draw = (v: View) => card.upright!(v, { metric: "", scope: "all", tau: "0.5" }, wide);
  const built = draw(claims(4, 6));
  expect(drawnBars(built)).toEqual([["c0", "25%"]]);
  expect([built.missing, built.thin]).toEqual([["c1"], {}]);
  expect(draw(claims(1, 362)).thin).toEqual({ c0: "1 of 362 attempts" });
});

it("leaves a run group's median wall time out when under half of its scored tasks recorded one", () => {
  const configs = [...stored.configs.filter((r) => r.key !== "wall_seconds"), configRow("wall_seconds", "c0", 40, 362), configRow("wall_seconds", "c1", 7, 57)];
  const built = onRanked(scoredOn362({ configs }), "wall_seconds");
  expect(drawnBars(built)).toEqual([["c0", "40 s"]]);
  expect(built.thin).toEqual({ c1: "57 of 362 tasks" });
});

it("says a time phase was recorded on too few tasks, never that it was not recorded", () => {
  const phases = ["setup_seconds", "agent_setup_seconds", "agent_execution_seconds"];
  const v = scoredOn362({ configs: [...stored.configs, ...phases.map((k, i) => configRow(k, "c0", 10 * (i + 1), i ? 362 : 5)), ...phases.map((k) => configRow(k, "c1", 10, 5))] });
  const built = CARDS.find((c) => c.id === "t-split")!.build!(v, { scope: "all", metric: "", tau: "0.5" }, null);
  expect(built.note).toBe(`Recorded on under half of the tasks, so these bars share out the other parts: Environment setup for ${v.m.label.c0} (5 of 362 tasks).`);
  const series = built.opt.series as { name: string; data: { value: number | null }[] }[];
  const hover = (built.opt.tooltip as { formatter: (ps: unknown[]) => string }).formatter(series.map((s) => ({ seriesName: s.name, value: s.data[0].value, axisValue: v.m.label.c0 })));
  expect(hover).toMatch(/Environment setup[\s\S]*>5 of 362 tasks</);
  expect(hover).not.toMatch(/not recorded/);
  // c1 has no part to draw, so the card names it with its count instead.
  expect([built.missing, built.thin]).toEqual([["c1"], { c1: "5 of 362 tasks" }]);
});

it("draws By task as one upright bar per lineup run group on the task picked, its stored mean there, best first", () => {
  const v = patched({ task_field: [] });
  for (const { task } of stored.tasks) {
    const means = stored.cells.filter((c) => c.key === "reward" && c.task === task).map((c) => [c.config, c.mean] as [string, number]).sort((a, b) => b[1] - a[1]);
    const built = taskBars(v, "reward", task, wide);
    expect(built.fit).toBeDefined();
    expect((built.opt.series as { type: string }[]).map((s) => s.type)).toEqual(["bar"]);
    expect(drawnBars(built)).toEqual(means);
  }
});

it("draws a recorded zero on By task as a bar from 0, since the bars are linear", () => {
  const [first] = stored.configurations;
  const [task] = stored.tasks;
  const v = patched({ cells: stored.cells.map((c) => (c.config === first.key && c.key === "cost_usd" && c.task === task.task ? { ...c, mean: 0 } : c)) });
  const built = taskBars(v, "cost_usd", task.task, wide);
  expect(built.skipped ?? []).toEqual([]);
  expect(drawnBars(built)).toContainEqual([first.key, 0]);
  expect((built.opt.yAxis as { type: string }).type).toBe("value");
});

it("gives each By task bar its trials on the task and the field's median and range there on hover", () => {
  const [task] = stored.tasks;
  const field = { key: "reward", task: task.task, n: 3, mean: 0.5, sd: null, lo: 0.1, q1: 0.2, median: 0.4, q3: 0.7, hi: 0.9 };
  const v = patched({ task_field: [...stored.task_field.filter((r) => !(r.key === "reward" && r.task === task.task)), field] });
  const html = tooltipHtml(taskBars(v, "reward", task.task, wide).opt);
  expect(html).toMatch(/Field median · range[\s\S]*0\.40 · 0\.10–0\.90/);
  expect(html).toMatch(/Trials/);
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

it("keeps a computed interval below zero around its own point when a drawn value lies below zero", () => {
  const v = patched({});
  const [first, ...rest] = v.m.ids;
  const rows = [{ config: first, value: -0.3, low: -0.6, high: -0.1 }, ...rest.map((config) => ({ config, value: 0.4, low: 0.2, high: 0.6 }))];
  const [whiskers] = ranked(v, rows, "reward", { ci: true }).opt.series as { data: number[][] }[];
  expect(Math.min(...whiskers.data.map((d) => d[0]))).toBe(-0.6);
});

it("shows the frontier tooltip's reward interval within 0 to 1, as its whisker is drawn", () => {
  // The stored fixture's c0 points have a t interval of -0.39 to 1.59; five tasks draw it.
  const v = patched({ frontier: stored.frontier.map((r) => moved(r, {}, { tasks: 5 })) });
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
const STEPPED = stored.frontier.map((r) => (r.config === "c1" ? moved(r, { cost: 0.1, wall: 30, cost_frontier: true, time_frontier: true }) : r));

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
  const frontier = stored.frontier.map((r) => (r.config === "c0" ? moved(r, { cost: 0, cost_frontier: true }) : { ...r, cost_frontier: false }));
  const built = frontierScatter(patched({ configurations: running, frontier }), "cost", "cost_frontier", { scope: "all", unit: "usd", xName: "Cost" });
  expect(built.note).toBe("A run group on the frontier is listed above as not drawn, since a log axis needs a value above zero.");
  expect(built.skipped?.map((s) => s.config)).toEqual(["c0"]);
});

it("keeps the off-axis frontier note when no scoped run group is on the log axis at all", () => {
  // A lineup of complete self-hosted groups only: every point is off the axis, so the card is the empty state.
  const frontier = stored.frontier.map((r) => moved(r, { cost: 0, cost_frontier: r.config === "c0" }));
  const built = frontierScatter(patched({ frontier }), "cost", "cost_frontier", { scope: "all", unit: "usd", xName: "Cost" });
  expect(built.empty).toBe("No run group here has a value above zero, which a log axis needs");
  expect(built.note).toBe("A run group on the frontier is listed above as not drawn, since a log axis needs a value above zero.");
});

it("says under the chart why no frontier is drawn when no drawn run group is complete", () => {
  const none = stored.configurations.map((c) => ({ ...c, complete: false }));
  const frontier = stored.frontier.map((r) => ({ ...r, cost_frontier: false, time_frontier: false }));
  const v = patched({ configurations: none, frontier });
  expect(frontierScatter(v, "cost", "cost_frontier", { scope: "all", unit: "usd", xName: "Cost" }).note).toBe("No frontier yet: no complete run group to rank.");
  expect(frontierScatter(v, "cost", "cost_frontier", { scope: "lineup", unit: "usd", xName: "Cost" }).note).toBe("No frontier: no complete run group in the lineup to rank.");
  expect(frontierScatter(patched({}), "cost", "cost_frontier", { scope: "all", unit: "usd", xName: "Cost" }).note).toBeUndefined();
});

/** The board as if its groups were scored on 362 tasks, with *frontier* rows. */
const onMany = (frontier: unknown[], more: Record<string, unknown> = {}) => patched({ configurations: stored.configurations.map((c) => ({ ...c, tasks: 362, task_count: 362 })), frontier, ...more });
/** A frontier card's chart over every run group. */
const frontierOf = (v: View, id: "c-frontier" | "t-frontier") => CARDS.find((c) => c.id === id)!.build!(v, { scope: "all", metric: "", tau: "0.5" }, null);
/** The hover card of run group *cfg* on a frontier chart. */
const hoverOf = (built: Built, cfg: string) => (built.opt.tooltip as { formatter: (p: unknown) => string }).formatter({ data: { cfg } });

it("draws a run group's dot, whisker and step where the shared tasks put them, and says how many tasks those are", () => {
  // Its own cost and reward over all its tasks stay 0.25 and 0.27; the card reads the point.
  const at = { value: 0.1, reward: 0.7, ci_low: 0.65, ci_high: 0.75, tasks: 348, shared: true };
  const built = frontierOf(onMany(stored.frontier.map((r) => (r.config === "c1" ? moved(r, { cost_frontier: true }, at) : moved(r, {}, { tasks: 348 })))), "c-frontier");
  const series = built.opt.series as { type: string; id?: string; data: unknown[] }[];
  expect(series.find((s) => s.id === "c1")!.data).toEqual([expect.objectContaining({ value: [0.1, 0.7] })]);
  expect(series.find((s) => s.type === "custom")!.data).toContainEqual([0.1, 0.65, 0.75]);
  expect(series.find((s) => s.type === "line")!.data).toEqual([[0.1, 0.7], [0.25, 0.6]]);
  for (const id of ["c0", "c1"]) expect(hoverOf(built, id)).toMatch(/Shared tasks<\/span><span[^>]*>348 of 362</);
  expect(hoverOf(built, "c1")).toContain("0.65 to 0.75");
});

it("draws no dot and no Cost per 0.1 reward for a run group left out of the cost card, and counts its scored tasks with a cost", () => {
  // One of c1's three scored tasks has a cost, and so has a task it has no reward on, which does not count.
  const costed = stored.cells.find((c) => c.config === "c1" && c.key === "cost_usd")!;
  const cells = [...stored.cells.filter((c) => c.config !== "c1" || c.key !== "cost_usd"), costed, { ...costed, task: "dev-contributor/t-unscored" }];
  const v = patched({ cells, frontier: stored.frontier.map((r) => (r.config === "c1" ? { ...r, cost_per_tenth: null, points: { ...r.points, cost: null } } : r)) });
  const cost = frontierOf(v, "c-frontier");
  expect([cost.figure!.config, cost.opt.series]).toEqual(["c0", undefined]);
  expect(cost.skipped).toEqual([{ config: "c1", value: 0.25, why: "1 of 3 tasks" }]);
  const tenth = CARDS.find((c) => c.id === "c-tenth")!.upright!(v, { scope: "all", metric: "", tau: "0.5" }, wide);
  expect(tenth.missing).toEqual(["c1"]);
  expect(tenth.thin).toEqual({ c1: "1 of 3 tasks" });
  expect(tenth.figure!.lines).toContainEqual(["Shared tasks", "3 of 3"]);
  // Its times are complete, so the other card still draws it.
  expect(frontierOf(v, "t-frontier").skipped).toEqual([]);
});

it("counts a left-out run group's tasks from the first view, on a board that holds no cells", () => {
  const first_view = { cell_range: {}, later: "d", frontier_tasks: { c0: { reward: 3, cost: 3, wall: 3 }, c1: { reward: 3, cost: 1, wall: 2 } } };
  const v = patched({ cells: [], first_view, frontier: stored.frontier.map((r) => (r.config === "c1" ? { ...r, cost_per_tenth: null, points: { cost: null, wall: null } } : r)) });
  expect(frontierOf(v, "c-frontier").skipped).toEqual([{ config: "c1", value: 0.25, why: "1 of 3 tasks" }]);
  expect(frontierOf(v, "t-frontier").skipped).toEqual([{ config: "c1", value: 60, why: "2 of 3 tasks" }]);
});

it("gives no count beside Cost per 0.1 reward on a board stored before points, which says nothing on coverage", () => {
  const v = patched({ frontier: stored.frontier.map((r) => ({ ...r, points: undefined, ...(r.config === "c1" ? { cost: null, cost_per_tenth: null } : {}) })) });
  const tenth = CARDS.find((c) => c.id === "c-tenth")!.upright!(v, { scope: "all", metric: "", tau: "0.5" }, wide);
  expect(tenth.missing).toEqual(["c1"]);
  expect(tenth.thin).toEqual({});
});

it("ties the shared tasks to the dashed step in both frontier cards' (i), since a hollow dot, or any dot with no step, uses its own", () => {
  for (const key of ["cost_frontier", "time_frontier"]) {
    const said = whatWhy(patched({}).m, key).what.split(/(?<=\.) /).filter((x) => /tasks every ranked/.test(x));
    expect(said).toEqual([expect.stringMatching(/^The dashed step joins .+, on the tasks every ranked run group has both for;/)]);
  }
});

it("says a card is empty for coverage, not for a zero, when each run group's measure covers under half of its scored tasks", () => {
  const v = patched({ frontier: stored.frontier.map((r) => ({ ...r, points: { cost: null, wall: null } })) });
  expect(frontierOf(v, "c-frontier").empty).toBe("No run group here has a cost above zero on at least half of its scored tasks");
  expect(frontierOf(v, "t-frontier").empty).toBe("No run group here has a waiting time above zero on at least half of its scored tasks");
});

it("says the run groups share too few tasks when none is ranked for that, and draws each on its own", () => {
  const v = onMany(stored.frontier.map((r) => moved(r, { cost_frontier: false, time_frontier: false }, { tasks: 200, shared: false })));
  for (const [id, both] of [["c-frontier", "cost"], ["t-frontier", "waiting time"]] as const) {
    const built = frontierOf(v, id);
    expect(built.note).toBe(`No frontier: the run groups share a ${both} on under half of the tasks.`);
    expect(built.key).toEqual([]);
    expect(hoverOf(built, "c0")).toMatch(/Own tasks<\/span><span[^>]*>200 of 362</);
  }
  // A lineup off the frontier of a board that has one is not told that.
  const off = onMany(stored.frontier.map((r) => ({ ...r, cost_frontier: false })));
  expect(frontierOf(off, "c-frontier").note).toBeUndefined();
});

it("draws a board stored before its points on each run group's own means, until its rebuild", () => {
  const before = stored.frontier.map((r) => ({ ...r, points: undefined, ...(r.config === "c1" ? { cost: null } : {}) }));
  const v = patched({ frontier: before, configs: stored.configs.map((c) => (c.key === "reward" ? { ...c, n: 5 } : c)) }), built = frontierOf(v, "c-frontier");
  expect([built.figure!.config, ...built.figure!.values.map(([, x]) => x)]).toEqual(["c0", "0.60", "$0.25"]);
  expect(built.skipped).toEqual([{ config: "c1", value: null, why: "no value" }]);
  // Its interval stops at 0 and 1, and no line counts shared or own tasks.
  expect(built.figure!.lines).toEqual([["95% interval", "0.00 to 1.00"], ["On the frontier", "yes"]]);
});

it("explains the frontier in (i) without a shared-task caveat, since it ranks the means it draws", () => {
  const running = stored.configurations.map((c) => (c.key === "c1" ? { ...c, complete: false } : c));
  const v = patched({ configurations: [...running, { ...stored.configurations[1], id: "sha256:third", key: "c2", model: "model-c" }],
    compared: { configs: ["c0", "c1", "c2"], tasks: 2 } });
  for (const id of ["c-frontier", "t-frontier"]) expect(whatWhy(v.m, CARDS.find((c) => c.id === id)!.info!).what).not.toContain("judged on");
  // A hollow point may sit cheaper and higher than the step, so the (i) note names complete groups only.
  expect(whatWhy(v.m, "cost_frontier").what).toContain("complete run groups no cheaper one outscores");
  expect(whatWhy(v.m, "time_frontier").what).toContain("complete run groups no faster one outscores");
});

it("draws Coverage at the line picked as each lineup run group's stored share of tasks reaching it, on a 0 to 1 axis", () => {
  const v = patched({});
  const cover = stored.stats.config as Record<string, { cover: Record<string, number> }>;
  for (const tau of ["0.2", "0.85"]) {
    const shares = v.lineup.map((id) => [id, cover[id].cover[tau]] as [string, number]).sort((a, b) => b[1] - a[1]);
    expect(drawnBars(coverBars(v, tau, wide))).toEqual(shares);
  }
  const axis = coverBars(v, "0.5", wide).opt.yAxis as { min?: number; max?: number };
  expect([axis.min, axis.max]).toEqual([0, 1]);
});

it("names the saturated tasks no discrimination is defined for, opened from a count instead of listed in the card", () => {
  const [a, b] = stored.tasks.map((t) => t.task);
  const rows = [{ task: a, field_mean: 0.5, spread: 0.1, discrimination: 0.4, saturated: false }, { task: b, field_mean: 1, spread: 0, discrimination: null, saturated: true }];
  const v = patched({ stats: { ...stored.stats, tasks: rows } });
  expect(taskQuality(v).note).toBeUndefined();
  expect(taskQuality(v).listed).toEqual({ summary: "1 task with no discrimination: saturated, scored alike by every compared run group, or ranked against other tasks that do not vary", items: [v.m.taskName(b)] });
  expect(taskQuality(patched({ stats: { ...stored.stats, tasks: [rows[1]] } })).empty).toContain("no task discriminates");
});

it("draws the best discriminating task at the top on a board stored before the significance test", () => {
  const rows = stored.tasks.map((t, i) => ({ task: t.task, field_mean: 0.5, spread: 0.1, discrimination: i / 10, saturated: false }));
  const v = patched({ stats: { ...stored.stats, tasks: rows } });
  const axis = taskQuality(v).opt.yAxis as { data: string[]; inverse?: boolean };
  expect(axis.inverse).toBe(true);
  expect(axis.data).toEqual([...stored.tasks].reverse().map((t) => v.m.taskShort(t.task)));
});

it("says in Difficulty against discrimination's help how many tasks it draws no dot for and why, from the board drawn", () => {
  const card = CARDS.find((c) => c.id === "k-diff")!;
  const why = "not drawn, having no discrimination: saturated, scored alike by every compared run group, or ranked against other tasks that do not vary.";
  /** The card's help over tasks with these discrimination values. */
  const help = (...values: (number | null)[]) => card.detail!(withTasks(values.map((discrimination) => ({ discrimination }))), "", "0.5") ?? "";
  expect(help(0.5, null, null)).toContain(`2 of 3 tasks are ${why}`);
  expect(help(0.5, null)).toContain(`1 of 2 tasks is ${why}`);
  expect(help(0.5, 0.4)).not.toContain("not drawn");
});

it("says why an empty Difficulty card is empty, as Task discrimination does", () => {
  const flat = withTasks([{ discrimination: null }, { discrimination: null }]);
  expect(taskDifficulty(flat).empty).toBe(taskQuality(flat).empty);
  expect(taskDifficulty(flat).empty).toMatch(/so no task discriminates/);
  expect(taskDifficulty(withTasks([])).empty).toMatch(/^Needs three or more run groups/);
});

it("names Trial outcomes' axis Attempts, and leaves another stacked chart's axis unnamed", () => {
  const v = patched({});
  /** A built stacked chart's x axis name. */
  const axisName = (built: Built) => (built.opt.xAxis as { name?: string }).name;
  expect(axisName(outcomes(v, "all"))).toBe("Attempts");
  const part = [{ key: "x", label: "X", color: "#000", get: () => 1 }];
  for (const share of [true, false]) expect(axisName(stacked(v, part, { scope: "all", unit: "seconds", share }))).toBeUndefined();
});

it("names the share of tasks at or above τ in its title, its (i), its bars' hover and its empty card", () => {
  const v = patched({});
  expect([CARDS.find((c) => c.id === "q-cover")!.title, whatWhy(v.m, "cover").label]).toEqual(["Share of tasks at or above τ", "Share of tasks at or above τ"]);
  expect(tooltipHtml(coverBars(v, "0.5", wide).opt)).toContain("Share of tasks at or above 0.50");
  expect(coverBars({ ...v, lineup: [] }, "0.5", wide).empty).toBe("Add a run group to see its share of tasks");
});

it("opens Task discrimination on the clearest separating tasks: significant and positive first, then high to low", () => {
  // A high correlation that ties hold at insignificance, and a significant negative one, both on production's shape.
  const v = withTasks([{ discrimination: -0.7, discrimination_significant: true }, { discrimination: 1, discrimination_significant: false },
    { discrimination: 0.3, discrimination_significant: false }, { discrimination: 0.8, discrimination_significant: true }]);
  const bars = (taskQuality(v).opt.series as { data: { value: number }[] }[])[0].data;
  expect(bars.map((b) => b.value)).toEqual([0.8, 1, 0.3, -0.7]);
});

/** The stored board with c0 rerunning every task three times and c1 twice, each with its pass@k and pass^k at line 0.5. */
const rerun = () => {
  const config = stored.stats.config as Record<string, { pass: Record<string, object> }>;
  /** Run group *id*'s stats with *at* and *hat* (k to rate) stored at line 0.5. */
  const withRates = (id: string, at: Record<string, number>, hat: Record<string, number>) =>
    ({ ...config[id], k_min: Object.keys(at).length, pass: { ...config[id].pass, "0.5": { ...config[id].pass["0.5"], k: Object.keys(at).length, pass_at_k: at, pass_hat_k: hat } } });
  return patched({ stats: { ...stored.stats, config: { c0: withRates("c0", { 1: 0.5, 2: 0.7, 3: 0.8 }, { 1: 0.5, 2: 0.3, 3: 0.2 }), c1: withRates("c1", { 1: 0.4, 2: 0.6 }, { 1: 0.4, 2: 0.25 }) } } });
};

it("draws pass@k or pass^k at the k picked as each lineup run group's stored rate, naming one that stores none at that k", () => {
  const v = rerun();
  expect(drawnBars(passBars(v, "0.5", "2", false, wide))).toEqual([["c0", 0.7], ["c1", 0.6]]);
  expect(drawnBars(passBars(v, "0.5", "2", true, wide))).toEqual([["c0", 0.3], ["c1", 0.25]]);
  const three = passBars(v, "0.5", "3", true, wide);
  expect(drawnBars(three)).toEqual([["c0", "0.20"]]);
  expect(three.missing).toEqual(["c1"]);
});

it("says no lineup run group reran every task instead of drawing empty pass@k bars, naming those that did", () => {
  const v = rerun();
  const built = passBars({ ...v, lineup: [] }, "0.5", "1", false, wide);
  expect(built.empty).toContain("None of these run groups reran every task");
  expect(built.empty).toContain(v.m.label.c0);
  expect(passBars(patched({}), "0.5", "1", false, wide).missing).toEqual(["c0", "c1"]);
});

it("says why a lineup of several run groups has no head-to-head gaps", () => {
  const v = patched({ stats: { ...stored.stats, pairs: [] } });
  expect(v.lineup.length).toBeGreaterThan(1);
  expect(headToHead(v).empty).toContain("shares fewer than two tasks");
});


it("names two models that shorten alike apart by their full names, not their keys", () => {
  const [a, b] = stored.configurations;
  const v = patched({ configurations: [{ ...a, model: "gpt-4o", effort: "high" }, { ...b, model: "claude-4o", effort: "high", provider: a.provider, harness: a.harness, harness_version: a.harness_version }] });
  const [x, y] = v.m.ids;
  expect(v.m.label[x]).toContain("gpt-4o");
  expect(v.m.label[y]).toContain("claude-4o");
});

it("says in (i) that a ranking of a measure with no better direction orders by size alone", () => {
  const v = patched({});
  const card = CARDS.find((c) => c.id === "b-rank")!;
  expect(card.detail!(v, "turns", "0.5")).toContain("Neither direction is better");
  expect(card.detail!(v, "reward", "0.5")).toBe("Each bar is the mean of the task means.");
});

it("leaves the rerun rule to pass@k's bars, not the consistency sector's blurb", () => {
  expect(SECTORS.find((s) => s.id === "reliability")!.blurb).not.toMatch(/reran/);
});

it("draws the bar pickers' cards under their title alone, with no caption on their figures (UI rule 2)", () => {
  for (const id of ["t-task", "b-task", "q-cover", "r-passk"]) {
    const card = CARDS.find((c) => c.id === id)!;
    expect([id, "sub" in card, "why" in card]).toEqual([id, false, false]);
  }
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

it("draws a failure while grading as its own outcome segment, not the agent's", () => {
  const [first] = stored.configurations;
  const failed = (fclass: string, trials: number) => ({ config: first.key, outcome_class: "failed", fclass, no_answer: false, trials, tasks: 1 });
  const series = outcomes(patched({ outcomes: [failed("agent", 1), failed("grader", 5), failed("system", 2)] }), "all").opt.series as { name: string; data: { value: number }[] }[];
  expect(series.map((s) => [s.name, s.data[0].value])).toEqual([["Failed (agent)", 1], ["Failed (grading)", 5], ["Failed (system)", 2]]);
});

it("starts the outcome bars under every row its legend wraps to", () => {
  const [first] = stored.configurations;
  const row = (outcome_class: string, over = {}) => ({ config: first.key, outcome_class, fclass: null, no_answer: false, refusal: false, trials: 1, tasks: 1, ...over });
  const { h, opt } = outcomes(patched({ outcomes: [row("scored"), row("scored", { no_answer: true }), row("scored", { refusal: true }),
    ...["agent", "grader", "system"].map((fclass) => row("failed", { fclass })), row("unscored"), row("void")] }), "all");
  /** Where ECharts puts the top of the bars in a card *width* pixels wide. */
  const top = (width: number) => {
    const chart = echarts.init(null, null, { renderer: "svg", ssr: true, width, height: h });
    chart.setOption(opt);
    const { y } = (chart as unknown as { getModel(): { getComponent(name: string): { coordinateSystem: { getRect(): { y: number } } } } }).getModel().getComponent("grid").coordinateSystem.getRect();
    chart.dispose();
    return Math.round(y);
  };
  // A phone's card is 326 px wide inside and wraps the eight names to three rows of 20 px.
  expect([top(1000), top(326)]).toEqual([34, 74]);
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

it("draws no line chart: a line is drawn only as the frontier's step or the grader diagonal over a scatter", () => {
  const v = rerun();
  const lined = CARDS.filter((c) => c.build && (c.show?.(v, null) ?? true)).flatMap((c) => {
    const metric = c.list?.(v, null)[0] ?? c.info ?? "";
    const series = (c.build!(v, { scope: "all", metric, tau: "0.5" }, null).opt.series ?? []) as { type: string }[];
    return series.some((s) => s.type === "line") ? [c.id] : [];
  });
  expect(lined.filter((id) => !["c-frontier", "t-frontier"].includes(id))).toEqual([]);
  for (const id of ["t-task", "b-task", "q-cover", "r-passk"]) expect(CARDS.find((c) => c.id === id)!.chart).toBeDefined();
});

it("names the field's median and range on a By task bar's hover only where the board stores them", () => {
  const [task] = stored.tasks;
  expect(tooltipHtml(taskBars(patched({}), "reward", task.task, wide).opt)).toMatch(/Field median/);
  expect(tooltipHtml(taskBars(patched({ task_field: [] }), "reward", task.task, wide).opt)).not.toMatch(/Field median/);
});

it("describes the agent failure rate as the per-task average the board stores", () => {
  expect(whatWhy(patched({}).m, "agent_failure").what).toMatch(/averaged over tasks/);
});

it("says what to do when the frontier's lineup is empty, instead of drawing bare axes", () => {
  const v = { ...patched({}), lineup: [] };
  const built = frontierScatter(v, "cost", "cost_frontier", { scope: "lineup", unit: "usd", xName: "Cost" });
  expect(built.empty).toBe("Add a run group to compare it");
});

it("names the waiting-time frontier's x value in (i) as the median task's wall time", () => {
  const card = CARDS.find((c) => c.id === "t-frontier")!;
  expect(whatWhy(patched({}).m, card.info!).what).toMatch(/median task wall time/);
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

it("draws wall time per trial as upright bars coloured by run group, with lineup names emphasised", () => {
  const base = patched({}), v = { ...base, lineup: ["c1"], colorOf: (id: string) => PALETTE[base.m.ids.indexOf(id)] };
  const built = onRanked(v, "wall_seconds");
  const [bars] = built.opt.series as { data: { cfg: string; itemStyle: { color: string } }[] }[];
  expect(bars.data.find((d) => d.cfg === "c0")!.itemStyle.color).toBe(PALETTE[0]);
  const fmtName = (built.opt.xAxis as { axisLabel: { formatter: (n: string) => string } }).axisLabel.formatter;
  expect(fmtName(v.m.label.c1)).toMatch(/^\{name\|/);
  expect(fmtName(v.m.label.c0)).toMatch(/^\{dim\|/);
});

it("opens on sector, then cost, time, outcome, reliability and behaviour, folding significance, judge and tasks", () => {
  expect(SECTORS.map((s) => s.name)).toEqual(["Sector", "Cost and tokens", "Time and speed", "Outcome and quality",
    "Consistency and reruns", "Behaviour", "Head to head and significance", "Grader agreement", "Tasks"]);
  expect(SECTORS.filter((s) => s.detailed).map((s) => s.id)).toEqual(["significance", "judge", "tasks"]);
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

it("names a lineup run group the ranking, stacked, frontier and coverage cards have no value for", () => {
  const [, absent] = patched({}).m.ids;
  /** The stored board with *absent*'s stored rows for *keys* removed. */
  const without = (keys: string[]) => patched({ configs: stored.configs.filter((c) => !(c.config === absent && keys.includes(c.key))) });
  expect(onRanked(without(["reward"]), "reward").missing).toEqual([absent]);
  const parts = [{ key: "uncached_input_tokens", label: "Uncached input", color: "#3fa7d6" }, { key: "cached_tokens", label: "Cached input", color: "#a9d8ee" }];
  expect(stacked(without(["uncached_input_tokens", "cached_tokens"]), parts, { scope: "all", unit: "tokens" }).missing).toEqual([absent]);
  const front = patched({ frontier: stored.frontier.filter((r) => r.config !== absent) });
  expect(frontierScatter(front, "cost", "cost_frontier", { scope: "all", unit: "usd", xName: "Cost" }).missing).toEqual([absent]);
  const config = Object.fromEntries(Object.entries(stored.stats.config).filter(([id]) => id !== absent));
  expect(coverBars(patched({ stats: { ...stored.stats, config } }), "0.5", wide).missing).toEqual([absent]);
});

it("names the lineup run groups a ranking, frontier or pass@k card draws nothing for", () => {
  const v = patched({}), [zero, ...rest] = v.lineup;
  const built = ranked(v, [{ config: zero, value: 0 }], "cost_usd", { upright: wide });
  expect(built.missing).toEqual(rest);
  const front = patched({ frontier: stored.frontier.filter((r) => r.config === zero).map((r) => moved(r, { cost: 0 })) });
  expect(frontierScatter(front, "cost", "cost_frontier", { scope: "all", unit: "usd", xName: "Cost" }).missing).toEqual(rest);
  expect(passBars(v, "0.5", "1", false, wide).missing).toEqual(v.lineup);
});

it("names the lineup run groups a ranking, stacked or by-task card draws nothing for", () => {
  const keys = ["uncached_input_tokens", "cached_tokens", "cost_usd", "reward"];
  const v = patched({ configs: stored.configs.filter((c) => !keys.includes(c.key)), cells: stored.cells.filter((c) => !keys.includes(c.key)),
    task_field: stored.task_field.filter((r) => !keys.includes(r.key)) });
  expect(onRanked(v, "reward").missing).toEqual(v.lineup);
  const parts = [{ key: "uncached_input_tokens", label: "Uncached input", color: "#3fa7d6" }, { key: "cached_tokens", label: "Cached input", color: "#a9d8ee" }];
  expect(stacked(v, parts, { scope: "all", unit: "tokens" }).missing).toEqual(v.lineup);
  expect(taskBars(v, "cost_usd", stored.tasks[0].task, wide).missing).toEqual(v.lineup);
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
  const v = withThird(), [first, second, absent] = v.m.ids;
  const built = ranked(v, [{ config: first, value: 0.5 }, { config: second, value: 0.4 }], "reward");
  expect(built.missing).toEqual([absent]);
  expect((built.opt.series as { data: unknown[] }[])[0].data).toHaveLength(2);
});

it("names a lineup run group with no value on the task picked, and says so instead of an empty plot when it is the only one", () => {
  const base = patched({}), [absent, drawn] = base.m.ids, task = stored.tasks[0].task;
  const v = patched({ cells: stored.cells.filter((c) => !(c.config === absent && c.key === "cost_usd" && c.task === task)) });
  expect(taskBars(v, "cost_usd", task, wide).missing).toEqual([absent]);
  const alone = taskBars({ ...v, lineup: [absent] }, "cost_usd", task, wide);
  expect(alone.empty).toBeTruthy();
  expect(alone.missing).toEqual([absent]);
  expect(taskBars({ ...v, lineup: [drawn] }, "cost_usd", task, wide).missing ?? []).toEqual([]);
});

/** A stored usage section: c0 and c1's one-round totals, with c0's retried spend beside its total. */
const usage = () => ({
  rounds: [{ config: "c0", key: "cost_usd", total: 3, tasks: 3, retried: 0.6, retried_tasks: 2 },
    { config: "c1", key: "cost_usd", total: 1.5, tasks: 2, retried: 0, retried_tasks: 0 }],
});

it("ranks each run group's one-round cost as upright linear-from-0 bars, with tasks summed on hover only", /** Bar labels print fitted totals alone. */ () => {
  const v = patched({ usage: usage() });
  const built = CARDS.find((c) => c.id === "c-round")!.upright!(v, { scope: "all", metric: "cost_usd", tau: "0.5" }, wide);
  const [series] = built.opt.series as { data: { value: number; cfg: string }[]; label: { formatter: (p: { value: number }) => string } }[];
  expect(series.data.map((p) => [p.cfg, p.value])).toEqual([["c1", 1.5], ["c0", 3]]);
  expect(tooltipHtml(built.opt)).toContain("2 of");
  expect(series.data.map((p) => series.label.formatter({ value: p.value }))).toEqual(["$1.5", "$3"]);
});

it("ranks each run group's retried attempts for one round apart from its Per round total", () => {
  const v = patched({ usage: usage() });
  const card = CARDS.find((c) => c.id === "c-retried")!;
  expect(card.show!(v, null)).toBe(true);
  const built = card.upright!(v, { scope: "all", metric: "cost_usd", tau: "0.5" }, wide);
  // c1 retried nothing, so c0 stands alone as a figure: $0.60 on 2 of its 3 tasks, 20% on top of its $3.00 round.
  expect([built.figure!.config, built.figure!.values[0][1]]).toEqual(["c0", "$0.60"]);
  expect(built.figure!.lines).toEqual(expect.arrayContaining([["Tasks retried or relaunched", "2 of 3"], ["Added to it", "20.0%"]]));
  expect([built.note, built.missing]).toEqual(["1 run group had no retry or relaunch.", []]);
  const none = usage();
  none.rounds[0] = { ...none.rounds[0], retried: 0, retried_tasks: 0 };
  expect(card.show!(patched({ usage: none }), null)).toBe(false);
});

it("shows Retries and relaunches per round where the only retry recorded no usage, at $0 with its task named", () => {
  // As the API stores it for an earlier attempt whose agent started but recorded nothing.
  const bare = usage();
  bare.rounds = bare.rounds.map((r) => ({ ...r, retried: 0, retried_tasks: 0 }));
  bare.rounds[0] = { ...bare.rounds[0], retried_tasks: 1 };
  const v = patched({ usage: bare });
  const card = CARDS.find((c) => c.id === "c-retried")!;
  expect(card.show!(v, null)).toBe(true);
  const built = card.upright!(v, { scope: "all", metric: bare.rounds[0].key, tau: "0.5" }, wide);
  expect(built.figure!.values[0][1]).toBe("$0");
  expect(built.figure!.lines).toContainEqual(["Tasks retried or relaunched", "1 of 3"]);
});

it("says a board stored before usage totals, or with retries inside them, is being rebuilt", () => {
  const ask = { scope: "all", metric: "cost_usd", tau: "0.5" };
  const old = usage();
  // Stored before `retried`: its totals summed retries in, so they are not drawn as counted ones.
  const summed = { ...old, rounds: old.rounds.map(({ config, key, total, tasks }) => ({ config, key, total, tasks })) };
  for (const v of [patched({}), patched({ usage: summed })]) {
    expect(CARDS.find((c) => c.id === "c-round")!.upright!(v, ask, wide).empty).toMatch(/rebuilt/);
    expect(CARDS.find((c) => c.id === "c-retried")!.upright!(v, ask, wide).empty).toMatch(/rebuilt/);
  }
});

/** A stored run-group row of *key* for run group *config*, every statistic at *value*. */
const configRow = (key: string, config: string, value: number, n = 3) =>
  ({ key, config, n, attempts: n, value, mean: value, median: value, lo: value, hi: value, q1: value, q3: value, sd: 0, ci_low: value, ci_high: value });
/** One task cell of *key* for run group *config* on *task*, holding a single value. */
const taskCell = (key: string, config: string, task: string, mean: number) => ({ key, config, task, n: 1, mean, lo: mean, hi: mean, sd: null });
/** The stored board's tasks in the order the model lists them. */
const modelTasks = () => patched({}).m.tasks;
/** Three run groups' rewards per task whose medians, means and lowest values each order the tasks differently. */
const SPLIT = [[0, 0.6, 0.6], [0.5, 0.5, 0.5], [0.1, 0.2, 0.3]];
/** The board with a third run group c2 and every reward cell from `SPLIT`, with no field stored. */
const split = () => {
  const [, b] = stored.configurations;
  return patched({ task_field: [], configurations: [...stored.configurations, { ...b, id: "sha256:third", key: "c2", model: "model-c" }],
    cells: [...stored.cells.filter((c) => c.key !== "reward"), ...modelTasks().flatMap((t, i) => ["c0", "c1", "c2"].map((c, j) => taskCell("reward", c, t, SPLIT[i][j])))] });
};

it("draws Behaviour Ranked as upright linear-from-0 bars even for counts spanning ten times or more", () => {
  const card = CARDS.find((c) => c.id === "b-rank")!;
  /** The y axis of the behaviour ranking for *key* with run groups at *a* and *b*. */
  const axis = (key: string, a: number, b: number) => (card.upright!(patched({ configs: [...stored.configs, configRow(key, "c0", a), configRow(key, "c1", b)] }),
    { scope: "all", metric: key, tau: "0.5" }, wide).opt.yAxis as { type: string; min?: number });
  expect(axis("turns", 11, 1411)).toMatchObject({ type: "value", min: 0 });
  expect(axis("skills_used", 1, 3)).toMatchObject({ type: "value", min: 0 });
  expect(axis("mcp_calls", 0, 66)).toMatchObject({ type: "value", min: 0 });
});

/** The Behaviour measures the shell-read rule covers, and two it leaves alone. */
const SHELL_READS = ["share_read", "share_search", "share_run", "read_edit_ratio"], COUNTED = ["tool_calls", "share_edit"];
/** The label the build gives a run group that itself merges two harnesses (`merged_field_label`). */
const BOTH = "Mixed (claude-code, codex)";
/** A board of three run groups, one per entry of *harnesses*, whose read share climbs in stored order. */
const readers = (harnesses: string[]) => {
  const [t0, t1] = modelTasks(), [a, b] = stored.configurations;
  const keys = harnesses.map((_, i) => `c${i}`);
  return patched({
    configurations: harnesses.map((harness, i) => ({ ...(i ? b : a), id: `sha256:${i}`, key: keys[i], model: `model-${i}`, harness })),
    configs: [...SHELL_READS, ...COUNTED].flatMap((key) => keys.map((c, i) => configRow(key, c, 0.1 + i / 10))),
    cells: [...SHELL_READS, ...COUNTED].flatMap((key) => keys.flatMap((c, i) => [taskCell(key, c, t0, 0.1 + i / 10), taskCell(key, c, t1, 0.2 + i / 10)])),
  });
};

it("offers the measures built on shell reads only where every run group runs one harness", () => {
  for (const id of ["b-rank", "b-task"]) {
    const card = CARDS.find((c) => c.id === id)!;
    /** The measures the card offers or names, in the sorted order both lists compare in. */
    const offered = (harnesses: string[]) => [...card.list!(readers(harnesses), null), ...card.flat!(readers(harnesses))].sort();
    expect([id, offered(["codex", "codex", "codex"])]).toEqual([id, [...SHELL_READS, ...COUNTED].sort()]);
    expect([id, offered(["codex", "goose", "codex"])]).toEqual([id, [...COUNTED].sort()]);
    expect([id, offered([BOTH, BOTH, BOTH])]).toEqual([id, [...COUNTED].sort()]);
  }
});

it("uses the paper palette for stacked time and tool series", () => {
  const theme = { ...T, chart: ["#123456", "#234567", "#345678", "#456789", "#567890", "#678901", "#789012"] };
  /** Read the displayed fill of each stack by its legend name. */
  const fills = (id: string, v: View) => {
    const { opt } = CARDS.find((c) => c.id === id)!.build!({ ...v, T: theme }, { scope: "all", metric: "", tau: "0.5" }, null);
    const series = opt.series as { name: string; itemStyle: { color: string } }[];
    return Object.fromEntries(series.map((s) => [s.name, s.itemStyle.color]));
  };
  const configs = ["c0", "c1"].flatMap((id) => ["agent_execution_seconds", "wall_seconds"].map((key) => configRow(key, id, 30)));
  expect(fills("t-split", patched({ configs }))).toMatchObject({ "Agent working": "#123456" });
  expect(fills("b-mix", readers(["codex", "codex", "codex"]))).toMatchObject({ Read: "#123456", Run: "#678901", Edit: "#567890" });
});

it("orders Tool mix by read share on a one-harness board and as the lineup stands on a mixed one", () => {
  const card = CARDS.find((c) => c.id === "b-mix")!;
  /** The run groups Tool mix draws, top to bottom, with the lineup set to *lineup*. */
  const drawn = (harnesses: string[], lineup: string[]) => {
    const v = { ...readers(harnesses), lineup };
    const axis = card.build!(v, { scope: "lineup", metric: "", tau: "0.5" }, null).opt.yAxis as { data: string[] };
    return axis.data.map((label) => v.m.byLabel[label]);
  };
  expect(drawn(["codex", "codex", "codex"], ["c1", "c0", "c2"])).toEqual(["c2", "c1", "c0"]);
  expect(drawn(["codex", "goose", "codex"], ["c1", "c0", "c2"])).toEqual(["c1", "c0", "c2"]);
  expect(drawn([BOTH, BOTH, BOTH], ["c1", "c0", "c2"])).toEqual(["c1", "c0", "c2"]);
});

it("draws By task's bars from 0 on a linear axis, even for a count spanning ten times or more, as the public page does", () => {
  const [t0] = modelTasks();
  const v = patched({ cells: [...stored.cells, taskCell("turns", "c0", t0, 4), taskCell("turns", "c1", t0, 400)] });
  const axis = taskBars(v, "turns", t0, wide).opt.yAxis as { type: string; min?: number; scale?: boolean };
  expect([axis.type, axis.min ?? 0, axis.scale ?? false]).toEqual(["value", 0, false]);
});

it("draws Failure signals as upright linear-from-0 bars even when counts span ten times or more", () => {
  const card = CARDS.find((c) => c.id === "r-fail")!;
  const v = patched({ configs: [...stored.configs, configRow("tool_errors", "c0", 1), configRow("tool_errors", "c1", 50)] });
  expect(card.upright!(v, { scope: "all", metric: "tool_errors", tau: "0.5" }, wide).opt.yAxis).toMatchObject({ type: "value", min: 0 });
});

it("draws wall time per trial as upright bars from 0 on a linear axis", () => {
  expect(onRanked(patched({}), "wall_seconds").opt.yAxis).toMatchObject({ type: "value", min: 0 });
});

it("names a time bar's end the total of its parts' means", () => {
  /** The hover text of card *id*'s first bar, as ECharts passes its parts. */
  const phases = ["setup_seconds", "agent_setup_seconds", "agent_execution_seconds", "verifier_seconds"];
  const v = patched({ configs: [...stored.configs, ...phases.map((k, i) => configRow(k, "c0", 10 * (i + 1)))] });
  const hover = (id: string) => {
    const { opt } = CARDS.find((c) => c.id === id)!.build!(v, { scope: "all", metric: "", tau: "0.5" }, null);
    const series = opt.series as { name: string; data: { value: number }[] }[], label = (opt.yAxis as { data: string[] }).data[0];
    return (opt.tooltip as { formatter: (ps: unknown[]) => string }).formatter(series.map((s) => ({ seriesName: s.name, value: s.data[0].value, axisValue: label })));
  };
  expect(hover("t-split")).toMatch(/Mean total/);
});

it("shares, totals and orders a trial's time by means, whose parts add up, though wall and agent time are medians elsewhere", () => {
  // One runaway task gives c0 the longer mean and the shorter median.
  /** A `configRow` whose mean and median differ. */
  const row = (key: string, config: string, mean: number, median: number) => ({ ...configRow(key, config, median), mean });
  const configs = [...stored.configs.filter((r) => r.key !== "wall_seconds"),
    ...["setup_seconds", "agent_setup_seconds"].flatMap((key) => ["c0", "c1"].map((id) => configRow(key, id, 60))),
    row("agent_execution_seconds", "c0", 480, 60), row("agent_execution_seconds", "c1", 120, 90),
    row("wall_seconds", "c0", 600, 180), row("wall_seconds", "c1", 240, 210)];
  const v = patched({ configs });
  const { opt } = CARDS.find((c) => c.id === "t-split")!.build!(v, { scope: "all", metric: "", tau: "0.5" }, null);
  expect((opt.yAxis as { data: string[] }).data).toEqual([v.m.label.c0, v.m.label.c1]);
  const series = opt.series as { data: { value: number }[]; label: { formatter: (p: unknown) => string } }[];
  expect(series.map((s) => s.data[0].value)).toEqual([0.1, 0.1, 0.8]);
  expect([0, 1].map((dataIndex) => series.map((s) => s.label.formatter({ dataIndex })).join(""))).toEqual(["10.0 min", "4.0 min"]);
});

it("says which average a card draws: the time split in its title, a ranking in its (i) and on a bar's hover", () => {
  const v = patched({ configs: [...stored.configs, configRow("turns", "c0", 5), configRow("turns", "c1", 9), configRow("setup_seconds", "c0", 5), configRow("setup_seconds", "c1", 9)] });
  /** A card by its id. */
  const card = (id: string) => CARDS.find((c) => c.id === id)!;
  expect(card("t-split").title).toBe("Where the time goes, mean per trial");
  for (const [id, key, name, average] of [["t-rank", "wall_seconds", "Wall time", "median"], ["t-rank", "setup_seconds", "Environment setup time", "mean"], ["b-rank", "turns", "Turns", "mean"]]) {
    expect([key, card(id).detail!(v, key, "0.5")]).toEqual([key, expect.stringContaining(`Each bar is the ${average} of the task means.`)]);
    expect(tooltipHtml(card(id).upright!(v, { scope: "all", metric: key, tau: "0.5" }, wide).opt)).toContain(`${name}, ${average}`);
  }
  expect(card("t-rank").detail!(v, "wall_seconds", "0.5")).toBe("Each bar is the median of the task means. Hover a bar for the quartiles and the highest and lowest tasks, unless a sector is picked.");
});

it("says in the Sector card's (i) that a measure's bars are medians, once its stored cells hold them", () => {
  const card = CARDS.find((c) => c.id === "sec-mix")!, v = withTerm([{ config: "c0", mean: 0.5, n_tasks: 6 }]), [axis] = v.m.d.sectors!.axes;
  /** The board whose cells hold the registry's aggregate, as every build since STA-1224 writes them. */
  const rebuilt = patched({ sectors: { ...v.m.d.sectors!, axes: [{ ...axis, cells: axis.cells.map((c) => ({ ...c, value: c.mean })) }] } });
  expect(["wall_seconds", "output_tokens"].map((key) => card.detail!(rebuilt, key, "0.5"))).toEqual(Array(2).fill("Each bar is the median of the task means."));
  expect([card.detail!(rebuilt, "reward", "0.5"), card.detail!(v, "wall_seconds", "0.5")]).toEqual([undefined, undefined]);
});

it("leaves the first-token measures out of Time and speed's Ranked, whose own card keeps them", () => {
  const wall = stored.metrics.find((r) => r.key === "wall_seconds")!, keys = ["ttft_p50_ms", "ttft_p90_ms"];
  const v = patched({ metrics: [...stored.metrics, ...keys.map((key) => ({ ...wall, key, label: key, unit: "milliseconds" }))],
    configs: [...stored.configs, ...[...keys, "setup_seconds"].flatMap((key) => [configRow(key, "c0", 600), configRow(key, "c1", 700)])] });
  /** The measures card *id* offers. */
  const offered = (id: string) => CARDS.find((c) => c.id === id)!.list!(v, null);
  expect(offered("t-first-token")).toEqual(keys);
  expect(offered("t-rank")).toEqual(["setup_seconds"]);
});

it("ranks total tokens fewest first by the one direction its measure states", () => {
  const usage = { rounds: [["c0", 900], ["c1", 300]].map(([config, total]) => ({ config, key: "total_tokens", total, tasks: 3, retried: 0, retried_tasks: 0 })) };
  const v = patched({ usage });
  expect(meta(v.m, "total_tokens").direction).toBe("lower");
  expect(drawnBars(CARDS.find((c) => c.id === "c-round")!.upright!(v, { scope: "all", metric: "total_tokens", tau: "0.5" }, wide))).toEqual([["c1", 300], ["c0", 900]]);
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

it("measures how far run groups differ on each task as By task's table and picker order it: by difference, or by ratio past ten times", () => {
  const v = split(), [t0, t1, t2] = modelTasks();
  const { ratio, gaps } = taskGaps(v, "reward", ["c0", "c1", "c2"]);
  expect(ratio).toBe(false);
  expect(gaps.map((g) => g.task)).toEqual([t0, t1, t2]);
  [0.6, 0, 0.2].forEach((gap, i) => expect(gaps[i].gap).toBeCloseTo(gap));
  const cost = taskGaps(patched({ cells: [...stored.cells.filter((c) => c.key !== "cost_usd"), taskCell("cost_usd", "c0", t0, 1), taskCell("cost_usd", "c1", t0, 10)] }), "cost_usd", ["c0", "c1"]);
  expect([cost.ratio, cost.gaps.map((g) => [g.task, g.gap])]).toEqual([true, [[t0, 10]]]);
});

it("compares cost by difference when a run cost $0, which has no ratio, so its task keeps a gap", () => {
  const [t0] = modelTasks();
  const free = taskGaps(patched({ cells: [...stored.cells.filter((c) => c.key !== "cost_usd"), taskCell("cost_usd", "c0", t0, 0), taskCell("cost_usd", "c1", t0, 10)] }), "cost_usd", ["c0", "c1"]);
  expect([free.ratio, free.gaps.map((g) => [g.task, g.gap])]).toEqual([false, [[t0, 10]]]);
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
  expect(card.flat!(v)).toEqual([["models_used", "1.0"]]);
  // A model group's lone row on two tasks with one value is flat as well; a single cell is not.
  const [, other] = modelTasks();
  expect(patched({ cells: [...stored.cells, taskCell("models_used", "c0", task, 1), taskCell("models_used", "c0", other, 1)] }).m.flat("models_used")).toBe(true);
  expect(patched({ cells: [...stored.cells, taskCell("models_used", "c0", task, 1)] }).m.flat("models_used")).toBe(false);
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

it("prints a first-token delay in milliseconds below a second and in seconds above", () => {
  // Gateway calls' median first-token delays run 579 to 721 ms (production, 2026-12-11).
  expect([554, 999.4, 999.5, 999.6, 999.999, 1000, 1234, 12345].map((x) => fmt("milliseconds", x))).toEqual(["554 ms", "999 ms", "999 ms", "999 ms", "999 ms", "1.00 s", "1.23 s", "12.3 s"]);
});

it("offers a millisecond measure in Time and speed's By task, beside the seconds ones", () => {
  const wall = stored.metrics.find((r) => r.key === "wall_seconds")!;
  const row = { ...wall, key: "ttft_p50_ms", label: "Time to first token, p50", unit: "milliseconds", config_aggregate: "median" };
  const base = stored.configs.find((c) => c.key === "wall_seconds")!;
  const values = ["c0", "c1"].map((config, i) => ({ ...base, key: row.key, config, value: 600 + 100 * i, mean: 600 + 100 * i, median: 600 + 100 * i }));
  const v = patched({ metrics: [...stored.metrics, row], configs: [...stored.configs, ...values] });
  expect(CARDS.find((c) => c.id === "t-task")!.list!(v, null)).toContain("ttft_p50_ms");
});

it("prints a fraction under 0.001 with one significant digit, not rounded up to 0.001", () => {
  // 41 stored cell means lie between 0.0005 and 0.001, such as edit shares of 0.000504 and 0.000844 (production, 2026-11-02).
  expect([0.0005037783375314861, 0.0008438818565400843, 0.0005].map((x) => fmt("fraction", x))).toEqual(["0.0005", "0.0008", "0.0005"]);
});

it("counts the run groups that record a failure signal over every run group, complete or not, in (i)", () => {
  const v = patched({ configurations: stored.configurations.map((c) => ({ ...c, complete: false })) });
  expect(CARDS.find((c) => c.id === "r-fail")!.detail!(v, "agent_failure", "0.5")).toContain("Recorded for 2 of 2 run groups");
});

it("prints a partial run group's ranked value with no coverage caveat beside it", /** The bar label is the formatted value alone. */ () => {
  // `tasks` is the leaderboard's covered_tasks: tasks with a scored attempt, so a task the run group only failed is not in it.
  const v = patched({ configurations: stored.configurations.map((c, i) => (i ? c : { ...c, complete: false, tasks: 3, task_count: 5 })) });
  const rows = metricRows(v, "reward", "all");
  expect(rows.find(/** Pick the partial run group's row. */ (r) => r.config === "c0")!.note).toBeUndefined();
  const [bars] = ranked(v, rows, "reward").opt.series as { label: { formatter: (p: unknown) => string }; data: { cfg: string }[] }[];
  expect(bars.label.formatter({ dataIndex: bars.data.findIndex(/** Pick the partial run group's bar. */ (d) => d.cfg === "c0"), value: 0.6 })).toBe("0.60");
});

it("states the time split's denominator in (i) as the three phases, not wall time", () => {
  const what = whatWhy(patched({}).m, CARDS.find((c) => c.id === "t-split")!.info!).what;
  expect(what).toMatch(/shares of the first three/);
  expect(what).not.toMatch(/share of the trial's wall time/i);
});

it("names a flat rest among the reasons a task has no discrimination", () => {
  // Three groups score one task 0.2, 0.5 and 0.8 and the other 0.5 each: the varying task's rest is flat.
  const [a, b] = stored.tasks.map((t) => t.task);
  const tasks = [{ task: a, field_mean: 0.5, spread: 0.3, discrimination: null, saturated: false }, { task: b, field_mean: 0.5, spread: 0, discrimination: null, saturated: true }];
  expect(taskQuality(patched({ stats: { ...stored.stats, tasks } })).empty).toMatch(/other tasks that do not vary/);
});

it("names the sign test a pair of equal differences joins Holm with", () => {
  expect(whatWhy(patched({}).m, "gap").what).toMatch(/exact sign test when every difference is equal/);
});

it("explains cost per 0.1 reward in its own (i), not as the cost of a trial", () => {
  expect(CARDS.find((c) => c.id === "c-tenth")!.info).toBe("cost_per_tenth");
  expect(whatWhy(patched({}).m, "cost_per_tenth").what).toMatch(/divided by its mean reward/);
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

it("leaves a task off By task's list when none of the run groups drawn measured it, and gives one value no gap", () => {
  const v = split(), [t0, t1, t2] = modelTasks();
  const one = patched({ ...v.m.d, cells: v.m.d.cells.filter((c) => !(c.config === "c0" && c.key === "reward" && c.task === t2)) });
  expect(taskGaps(one, "reward", ["c0"]).gaps.map((g) => [g.task, g.gap])).toEqual([[t0, null], [t1, null]]);
});

it("says a complete run group's measure was recorded on fewer tasks than it ran", () => {
  // Production (2026-11-01): 368 stored rows of complete run groups cover fewer tasks than the run group ran.
  const v = patched({ configs: [...stored.configs.filter((r) => !(r.key === "cost_usd" && r.config === "c0")), configRow("cost_usd", "c0", 0.2, 2)] });
  const rows = metricRows(v, "cost_usd", "all");
  expect(rows.find((r) => r.config === "c0")!.note).toBe("recorded on 2 of 3 tasks");
  expect(rows.find((r) => r.config === "c1")!.note).toBeUndefined();
});

it("reads the verdict's held pairs from the compared set on a legacy board with incomplete rows", () => {
  const omnibus = { tasks: 3, configs: 3, holm_family: 3, friedman_chi2: 13.72, friedman_df: 2, friedman_p: 0.0329, kendall_w: 0.457, anova_f: 2.09, anova_df: [2, 4], anova_p: 0.092 };
  const d = threeGroups(omnibus, 2).m.d;
  const v = patched({ ...d, configurations: d.configurations.map((c) => ({ ...c, complete: false })), compared: { configs: ["c0", "c1", "c2"], tasks: 3 } });
  render(createElement(Fragment, null, CARDS.find((c) => c.id === "s-omnibus")!.table!(v, {} as never, null, noDraw)));
  expect(screen.getByText((text) => text.includes(`2 of the 3 pairs hold after the Holm adjustment: ${v.m.label.c0} over ${v.m.label.c1}`))).toBeTruthy();
});

it("preserves legacy compared-set fallback details without full_rounds, and uses complete-only wording with full_rounds", () => {
  const d = threeGroups({ tasks: 2, configs: 3, holm_family: 3, friedman_chi2: 1, friedman_df: 2, friedman_p: 0.6, kendall_w: 0.25, anova_f: 1, anova_df: [2, 2], anova_p: 0.5 }, 0).m.d;
  const legacy = patched({ ...d, configurations: d.configurations.map((c) => ({ ...c, complete: false })), compared: { configs: ["c0", "c1", "c2"], tasks: 2 } });
  expect(legacy.m.compared).toEqual(["c0", "c1", "c2"]);
  expect(CARDS.find((c) => c.id === "s-omnibus")!.detail!(legacy, "", "0.5")).toMatch(/^Over 3 run groups on 2 shared tasks, those covering the most tasks, as fewer than three ran every task; the lineup does not change it\./);
  expect(CARDS.find((c) => c.id === "k-diff")!.detail!(legacy, "", "0.5")).toMatch(/^Over 3 run groups on 2 shared tasks/);
  expect(patched({}).m.compared).toEqual(patched({}).m.complete);

  const rebuilt = patched({ ...d, full_rounds: true, compared: { configs: ["c0", "c1", "c2"], tasks: 2 } });
  expect(CARDS.find((c) => c.id === "s-omnibus")!.detail!(rebuilt, "", "0.5")).toMatch(/^Over 3 run groups on 2 shared tasks; the lineup does not change it\./);
  expect(CARDS.find((c) => c.id === "s-omnibus")!.detail!(rebuilt, "", "0.5")).not.toMatch(/fewer than three/);
});

it("names a rank in its hover as taken on the shared tasks", () => {
  const ranks = { c0: { point: 1, low: 1, high: 2, p_first: 0.6 }, c1: { point: 2, low: 1, high: 2, p_first: 0.4 } };
  const { opt } = rankChart(patched({ stats: { ...stored.stats, ranks, tiers: { c0: 1, c1: 1 } } }));
  expect((opt.tooltip as { formatter: (p: unknown) => string }).formatter({ dataIndex: 0 })).toMatch(/Rank on the shared tasks/);
});

it("keeps legacy omnibus help wording without full_rounds, and names complete groups with full_rounds", () => {
  const legacyModel = patched({ group: { ...stored.group, kind: "model" } }).m;
  const legacyStandard = patched({}).m;
  expect(whatWhy(legacyModel, "omnibus").what).toMatch(/model groups with attempts/);
  expect(whatWhy(legacyModel, "omnibus").what).not.toMatch(/compared run groups|leading ones by tasks covered/);
  expect(whatWhy(legacyStandard, "omnibus").what).toMatch(/compared run groups/);
  expect(whatWhy(legacyStandard, "omnibus").what).toMatch(/: the complete ones, or with fewer than three, the leading ones by tasks covered\./);

  const newModel = patched({ full_rounds: true, group: { ...stored.group, kind: "model" } }).m;
  const newStandard = patched({ full_rounds: true }).m;
  expect(whatWhy(newModel, "omnibus").what).toMatch(/complete model groups/);
  expect(whatWhy(newModel, "omnibus").what).not.toMatch(/with attempts|leading ones by tasks covered/);
  expect(whatWhy(newStandard, "omnibus").what).toMatch(/complete run groups/);
  expect(whatWhy(newStandard, "omnibus").what).not.toMatch(/leading ones by tasks covered/);
});

it("names a legacy model board's compared set truthfully (with and without d.compared) and a new board's as complete", () => {
  const d = threeGroups({ tasks: 2, configs: 3, holm_family: 3, friedman_chi2: 1, friedman_df: 2, friedman_p: 0.6, kendall_w: 0.25, anova_f: 1, anova_df: [2, 2], anova_p: 0.5 }, 0).m.d;
  const legacyWithCompared = patched({ ...d, group: { ...d.group, kind: "model" }, configurations: d.configurations.map((c) => ({ ...c, complete: false, compared: true })), compared: { configs: ["c0", "c1", "c2"], tasks: 2 } });
  expect(CARDS.find((c) => c.id === "s-omnibus")!.detail!(legacyWithCompared, "", "0.5")).toMatch(/^Over 3 model groups with attempts on 2 shared tasks; the lineup does not change it\./);

  const legacyWithoutCompared = patched({ ...d, group: { ...d.group, kind: "model" }, configurations: d.configurations.map((c) => ({ ...c, complete: false, compared: true })), compared: undefined });
  expect(legacyWithoutCompared.m.compared).toEqual(["c0", "c1", "c2"]);
  expect(CARDS.find((c) => c.id === "s-omnibus")!.detail!(legacyWithoutCompared, "", "0.5")).toMatch(/^Over 3 model groups with attempts on their shared tasks; the lineup does not change it\./);

  const rebuiltModel = patched({ ...d, full_rounds: true, group: { ...d.group, kind: "model" }, configurations: d.configurations.map((c) => ({ ...c, complete: true, compared: true })), compared: { configs: ["c0", "c1", "c2"], tasks: 2 } });
  expect(CARDS.find((c) => c.id === "s-omnibus")!.detail!(rebuiltModel, "", "0.5")).toMatch(/^Over 3 complete model groups on 2 shared tasks; the lineup does not change it\./);
});

/** The stored board as a legacy model board: each row a saved model group, as #1382's builder wrote it. */
const modelBoard = (configurations: Record<string, unknown>[] = stored.configurations.map((c, i) => ({ ...c, name: `Model group ${i + 1}`, complete: false, compared: true }))) =>
  patched({ group: { ...stored.group, kind: "model" }, configurations });

it("says in the board's own word how many groups a task's discrimination is not significant for", () => {
  for (const [v, groups] of [[patched({}), "2 run groups"], [modelBoard(), "2 model groups with attempts"]] as const) {
    const tasks = v.m.tasks.map((task, i) => ({ task, field_mean: 0.5, spread: 0.1, discrimination: (i + 1) / 10, discrimination_significant: false, saturated: false }));
    const { opt } = taskQuality({ ...v, m: buildModel({ ...v.m.d, stats: { ...v.m.d.stats, tasks } }) });
    expect((opt.xAxis as { name: string }).name).toBe(`Item-rest correlation (grey: not significant for ${groups})`);
    expect(tooltipHtml(opt)).toContain(`not significant for ${groups}<br>`);
  }
});

it("names a model board's rows by model and effort, and by saved name only between groups of one model", () => {
  expect(modelBoard().m.ids.map((id) => modelBoard().m.label[id])).toEqual(["Model a high", "Model b high"]);
  const [a, b] = stored.configurations;
  const twins = modelBoard([{ ...a, name: "Fast lane" }, { ...b, model: a.model, name: "Slow lane" }]).m;
  expect(twins.ids.map((id) => twins.label[id])).toEqual(["Model a high · Fast lane", "Model a high · Slow lane"]);
});

it("calls a model board's rows model groups in the text it draws, and leaves Standard's run groups", () => {
  expect(say(modelBoard().m, "Run groups that ran each task once; every run group")).toBe("Model groups that ran each task once; every model group");
  expect(say(patched({}).m, "every run group")).toBe("every run group");
  expect(whatWhy(modelBoard().m, "ability").why).toMatch(/Puts model groups on one scale/);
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

it("names every point on the cost frontier, in a column right of the plot the dashed step cannot run through", () => {
  const v = { ...patched({}), lineup: [] };
  const { opt } = frontierScatter(v, "cost", "cost_frontier", { scope: "all", unit: "usd", xName: "Cost" });
  const points = (opt.series as Option[]).filter((s) => s.type === "scatter");
  expect(points.map((s) => (s.label as { show: boolean }).show)).toEqual([true, true]);
  // The plot stops short of the column, and a short name takes no fixed width.
  const right = (opt.grid as { right: number }).right;
  expect(points.map((s) => { const at = s.labelLayout as { x: string; dx: number }; return at.x === "100%" && right > -at.dx; })).toEqual([true, true]);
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

it("says one round sums the counted attempts and leaves retried ones to their own card", () => {
  expect(whatWhy(patched({}).m, "round_total").what).toMatch(/counted attempts/);
  expect(whatWhy(patched({}).m, "round_total").what).toMatch(/Retried attempts are left out/);
  expect(whatWhy(patched({}).m, "retried_total").what).toMatch(/by a retry or a new launch.*on top of Per round.*grading and account trouble/);
});

it("explains each chart in its own (i), not one of the measures it draws", () => {
  for (const id of ["c-round", "c-retried", "c-frontier", "t-frontier", "t-split", "r-outcomes", "b-mix"]) {
    const card = CARDS.find((c) => c.id === id)!;
    expect([id, whatWhy(patched({}).m, card.info!).label]).toEqual([id, card.title]);
  }
});

it("draws a long task chart a window of 30 tasks at a time, with a slider for the rest", () => {
  /** The discrimination chart over *n* tasks, every one discriminating. */
  const chart = (n: number) => taskQuality(withTasks(Array.from({ length: n }, (_, i) => ({ discrimination: i / n }))));
  const built = chart(40);
  expect(built.h).toBe(chart(30).h);
  expect(built.opt.dataZoom).toEqual([expect.objectContaining({ type: "slider", yAxisIndex: 0, startValue: 0, endValue: 29 })]);
  expect(chart(30).opt.dataZoom).toBeUndefined();
});

it("cuts a task axis's names as it cuts run group names, so a long task name leaves the plot its room", () => {
  const v = patched({ stats: { ...stored.stats, tasks: stored.tasks.map((t, i) => ({ task: t.task, field_mean: 0.5, spread: 0.1, discrimination: i / 10, saturated: false })) } });
  /** The label settings of every category axis a built chart has. */
  const labels = (opt: Option) => [opt.xAxis, opt.yAxis].flat().filter((a) => (a as Option)?.type === "category" && !(a as Option).position).map((a) => (a as { axisLabel: Option }).axisLabel);
  const all = labels(taskQuality(v).opt);
  // The discrimination chart is the one chart left that cuts task names at 180 px.
  expect(all.map((label) => [label.width, label.overflow])).toEqual([[180, "truncate"]]);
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

it("marks a Rasch ability placed on under five tasks with its count on its row", () => {
  const v = patched({ stats: { ...stored.stats, irt_ability: { c0: { ability: 0.5, se: 3, tasks: 1 }, c1: { ability: -0.2, se: 0.4, tasks: 254 } } } });
  const irtOpt = JSON.stringify(CARDS.find((c) => c.id === "q-irt")!.build!(v, { scope: "all", metric: "", tau: "0.5" }, null).opt);
  expect(irtOpt).toContain("(n = 1)");
  expect(irtOpt).not.toContain("(n = 254)");
});

/** The x values a card's whisker series draws for each row, null where it draws nothing. */
function whiskerRows(opt: Option, at: number) {
  const series = (opt.series as { data: unknown[][]; renderItem: (p: unknown, api: unknown) => unknown }[])[at];
  return series.data.map((d, dataIndex) => (series.renderItem({ dataIndex }, {
    // ECharts reads a missing value as NaN and places it on the axis all the same.
    value: (i: number) => d[i] ?? NaN, coord: ([x, y]: number[]) => [x, y], size: () => [1, 1] }) ? d.slice(0, 2) : null));
}

it("draws a Rasch ability with no standard error without an interval, alone or beside another run group", () => {
  const card = CARDS.find((c) => c.id === "q-irt")!, choice = { scope: "all" as const, metric: "", tau: "0.5" };
  const one = card.build!(patched({ matched_intervals: true, stats: { ...stored.stats, irt_ability: { c0: { ability: 0.43, se: null, tasks: 11 } } } }), choice, null);
  expect([one.figure!.values[0][1], one.figure!.lines.map(([k]) => k)]).toEqual(["0.43", expect.not.arrayContaining(["95% interval"])]);
  const two = card.build!(patched({ stats: { ...stored.stats, irt_ability: { c0: { ability: 1, se: 0.5, tasks: 11 }, c1: { ability: 0.43, se: null, tasks: 11 } } } }), choice, null);
  expect((two.opt.series as { data: { value: number[] }[] }[])[1].data.map((d) => d.value[0])).toEqual([1, 0.43]);
  expect(whiskerRows(two.opt, 0)).toEqual([[1 - 0.98, 1 + 0.98], null]);
});

it("calls only a Holm family pair's interval adjusted, and draws none for equal differences", () => {
  const [first] = stored.stats.pairs;
  const pair = { ...first, a: "c0", b: "c1", n: 5, delta: 0.3, ci_low: 0.1, ci_high: 0.5, p_t: 0.01, p_holm: 0.03 };
  /** The forest's whisker and tooltip for one pair of c0 over c1. */
  const forest = (p: object, matched = true) => {
    const { opt } = headToHead({ ...patched({ matched_intervals: matched, stats: { ...stored.stats, pairs: [{ ...pair, ...p }] } }), lineup: ["c0"] });
    return [whiskerRows(opt, 1)[0], (opt.tooltip as { formatter: (p: unknown) => string }).formatter({ dataIndex: 0 })] as const;
  };
  const [drawn, family] = forest({});
  expect(drawn).toEqual([0.1, 0.5]);
  expect(family).toContain("Adjusted paired t interval");
  expect(forest({ p_holm: undefined })[1]).toContain("95% paired t interval");
  expect(forest({}, false)[1]).toContain("95% paired t interval");
  const [none, equal] = forest({ ci_low: null, ci_high: null, mde: null, p_t: null, p_holm: 0.0625 });
  expect(none).toBeNull();
  // The sign test judged it, so no t interval is named as its own, adjusted or not.
  expect(equal).toMatch(/>Paired t interval<.*none/);
  expect(equal).not.toMatch(/Adjusted paired t|95% paired t/);
});

it.each([
  [0.002, 0.15, "+0.002 to +0.150"], [-0.15, -0.0004, "-0.1500 to -0.0004"], [0.1, 0.5, "+0.10 to +0.50"], [-0.2, 0.2, "-0.20 to +0.20"], [0, 0.2, "0.00 to +0.20"],
])("prints a pair's interval %f to %f with the decimals that keep a nonzero end from reading 0.00", (ci_low, ci_high, printed) => {
  const pair = { ...stored.stats.pairs[0], a: "c0", b: "c1", n: 5, delta: 0.3, ci_low, ci_high, p_t: 0.01, p_holm: 0.03 };
  const { opt } = headToHead({ ...patched({ stats: { ...stored.stats, pairs: [pair] } }), lineup: ["c0"] });
  expect((opt.tooltip as { formatter: (p: unknown) => string }).formatter({ dataIndex: 0 })).toContain(`>${printed}<`);
});

it("says how the two intervals are drawn, and keeps the old wording until a board is rebuilt", () => {
  const old = patched({}), rebuilt = patched({ matched_intervals: true });
  const detail = CARDS.find((c) => c.id === "s-gap")!.detail!;
  expect(whatWhy(rebuilt.m, "ability").what).toMatch(/distance from the average/);
  expect(whatWhy(rebuilt.m, "gap").what).toMatch(/exact sign test when every difference is equal.*widened for the number of comparisons/);
  expect(detail({ ...rebuilt, lineup: ["c0"] }, "", "0.5")).not.toMatch(/95%/);
  // The caption names the marks; how they are widened is the (i)'s to say.
  expect(detail({ ...rebuilt, lineup: ["c0"] }, "", "0.5")).not.toMatch(/widened/);
  expect(whatWhy(old.m, "ability").what).not.toMatch(/average of all/);
  expect(whatWhy(old.m, "gap").what).toMatch(/95% paired t interval/);
  expect(detail({ ...old, lineup: ["c0"] }, "", "0.5")).toMatch(/95% paired t interval/);
});

it("splits a trial's wall time into setup and agent work and puts grading after it as its own span", () => {
  const timed = ["setup_seconds", "agent_setup_seconds", "agent_execution_seconds", "verifier_seconds", "wall_seconds"].flatMap((key) =>
    // RandomBench's shape (2026-11-03): about ten minutes of agent work, then 75 s of grading.
    ["c0", "c1"].map((config) => ({ ...stored.configs[0], key, config, mean: { verifier_seconds: 75, agent_execution_seconds: 600 }[key] ?? 10 })));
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
  const v = patched({ outcomes: [row("scored", null), row("failed", "agent"), row("failed", "system"), row("failed", "grader"), row("void", null)] });
  const html = tooltipHtml(CARDS.find((c) => c.id === "r-fail")!.upright!(v, { scope: "all", metric: "agent_failure", tau: "0.5" }, wide).opt);
  expect(html).toContain("(1 of 2 attempts)");
});

it("counts every attempt in Trial outcomes and gives Failure signals the attempt-level rate beside the task average", () => {
  const v = patched({ outcomes: [...stored.outcomes, { config: "c0", outcome_class: "failed", fclass: "agent_error", no_answer: false, trials: 1, tasks: 1 }] });
  expect(whatWhy(v.m, "trial_outcomes").what).toContain("including those a retry or a new launch replaced");
  expect(tooltipHtml(CARDS.find((c) => c.id === "r-fail")!.upright!(v, { scope: "all", metric: "agent_failure", tau: "0.5" }, wide).opt)).toContain("Attempt-level rate");
});

it("works out WCAG contrast, laying a translucent colour over the panel under it", () => {
  expect(contrast("#000", "#fff")).toBeCloseTo(21, 5);
  expect(contrast("#777777", "#777777")).toBeCloseTo(1, 5);
  // Half-clear black over white is the mid grey #808080 (3.95:1 against white).
  expect(contrast("#fff", "rgba(0,0,0,0.5)", "#fff")).toBeCloseTo(contrast("#fff", "#808080"), 1);
});

/** The stored board with one domain of six tasks whose run groups score *cells* as reward, parsed as the page parses it. */
const withTerm = (cells: { config: string; mean: number; n_tasks: number }[]) => patched({ sectors: {
  gate: { ok: true, tasks: 30, labelled: 30, sectors: 3, min_tasks: 30, min_sectors: 3, thin: 5 }, cross: [],
  axes: [{ axis: "domain", primaries: true, unlabelled: 0, overall_order: [], marks: [], ranks: [], balanced: [],
    terms: [{ key: "s1", label: "s1", tasks: 6, thin: false, task_keys: [] }],
    cells: cells.map((c) => ({ ...c, term: "s1", key: "reward", sd: null })) }] } });
/** *v*'s one term's *metric* drawn as upright bars on a 1440 px row. */
const termBars = (v: View, metric = "reward") => termScores(v, v.m.d.sectors!.axes[0], v.m.d.sectors!.axes[0].terms[0], metric, "all", (n, chars) => rowFit(n, 1440, { chars }));
/** A term's bars of *metric*: each bar's label as drawn and its hover card, by run group. */
function barsOf(v: View, metric = "reward") {
  const built = termBars(v, metric);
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

it("counts a term's bar of any other measure as tasks measured on hover, never as scored tasks", () => {
  const [a, b] = stored.configurations.map((c) => c.key), base = withTerm([{ config: a, mean: 0.5, n_tasks: 6 }, { config: b, mean: 0.5, n_tasks: 6 }]);
  const [axis] = base.m.d.sectors!.axes;
  const cells = [...axis.cells, { config: a, term: "s1", key: "output_tokens", mean: 900, n_tasks: 4, sd: null }, { config: b, term: "s1", key: "output_tokens", mean: 700, n_tasks: 6, sd: null }];
  const { tip } = barsOf(patched({ sectors: { ...base.m.d.sectors!, axes: [{ ...axis, cells }] } }), "output_tokens")[a];
  expect(tip).toMatch(/Tasks measured[\s\S]*4 of 6/);
  expect(tip).not.toMatch(/Scored tasks/);
});

it("judges a term's bar against the tasks its own run group was scored on there, not the term's", () => {
  const base = withTerm([{ config: "c0", mean: 0.5, n_tasks: 6 }, { config: "c1", mean: 0.9, n_tasks: 1 }]);
  const [axis] = base.m.d.sectors!.axes;
  /** c0's cost on *n* of its 6 scored tasks, and c1's on the 1 task it was scored on. */
  const costed = (n: number) => patched({ sectors: { ...base.m.d.sectors!, axes: [{ ...axis, cells: [...axis.cells,
    { config: "c0", term: "s1", key: "cost_usd", mean: 4, n_tasks: n, sd: null }, { config: "c1", term: "s1", key: "cost_usd", mean: 2, n_tasks: 1, sd: null }] }] } });
  expect(drawnBars(termBars(costed(2), "cost_usd"))).toEqual([["c1", "$2.00"]]);
  expect(termBars(costed(2), "cost_usd").thin).toEqual({ c0: "2 of 6 tasks" });
  expect(drawnBars(termBars(costed(3), "cost_usd"))).toEqual([["c1", 2], ["c0", 4]]);
  expect(drawnBars(termBars(costed(2)))).toEqual([["c1", 0.9], ["c0", 0.5]]);
});

it("draws no figure for a run group with no scored task, over the board or on a term, and gives no count out of 0", () => {
  const round = (config: string, key: string, tasks: number) => ({ config, key, total: 5, tasks, retried: 0, retried_tasks: 0 });
  const v = patched({ configurations: stored.configurations.map((c) => ({ ...c, tasks: c.key === "c0" ? 0 : 3 })),
    usage: { rounds: [round("c0", "cost_usd", 3), round("c1", "cost_usd", 3), round("c0", "cached_tokens", 3), round("c1", "cached_tokens", 1)] } });
  const card = CARDS.find((c) => c.id === "c-round")!;
  const cost = card.upright!(v, { metric: "cost_usd", scope: "all", tau: "0.5" }, wide);
  expect(drawnBars(cost)).toEqual([["c1", "$5.00"]]);
  expect([cost.missing, cost.thin]).toEqual([["c0"], {}]);
  expect(card.thin!(v)).toEqual([["cached_tokens", "1 of 3 tasks"]]);
  const base = withTerm([{ config: "c1", mean: 0.9, n_tasks: 6 }]);
  const [axis] = base.m.d.sectors!.axes;
  /** *config*'s cost on *n_tasks* of the term's tasks. */
  const costed = (config: string, n_tasks: number) => ({ config, term: "s1", key: "cost_usd", mean: 4, n_tasks, sd: null });
  const term = termBars(patched({ sectors: { ...base.m.d.sectors!, axes: [{ ...axis, cells: [...axis.cells, costed("c0", 2), costed("c1", 6)] }] } }), "cost_usd");
  expect(drawnBars(term)).toEqual([["c1", "$4.00"]]);
  expect([term.missing, term.thin]).toEqual([["c0"], {}]);
});

it("offers the sector card a measure only when a run group covers half of its scored tasks, over the board or on a term", () => {
  const base = withTerm([{ config: "c0", mean: 0.5, n_tasks: 6 }]);
  const [axis] = base.m.d.sectors!.axes, card = CARDS.find((c) => c.id === "sec-mix")!;
  /** The board with turns on *n* of c0's 6 scored tasks in the term and on 2 of its 362 overall. */
  const turns = (n: number) => scoredOn362({ configs: [...stored.configs.map((r) => ({ ...r, n: 362 })), configRow("turns", "c0", 5, 2)],
    sectors: { ...base.m.d.sectors!, axes: [{ ...axis, cells: [...axis.cells, { config: "c0", term: "s1", key: "turns", mean: 5, n_tasks: n, sd: null }] }] } });
  expect(card.list!(turns(2), null)).toEqual(["reward"]);
  expect(card.thin!(turns(2))).toEqual([["turns", "2 of 362 tasks"]]);
  expect(card.list!(turns(3), null)).toEqual(["reward", "turns"]);
  expect(card.thin!(turns(3))).toEqual([]);
  // The All chip draws no bar for it, and says what it has.
  expect(overallScores(turns(3), "turns", "all", wide).thin).toEqual({ c0: "2 of 362 tasks" });
});

it("draws the All chip's bars as a term's, from each run group's overall mean reward: value alone, scored tasks of the board's on hover", () => {
  const v = withTerm([]);
  const built = overallScores(v, "reward", "all", (n, chars) => rowFit(n, 1440, { chars }));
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

it("draws any stored sector measure by the registry's aggregate, on All and on a term, best first by direction", () => {
  // Each figure's mean orders the two run groups the other way, as RandomBench's wall time does (2026-12-22).
  const [a, b] = stored.configurations.map((c) => c.key), base = withTerm([a, b].map((config) => ({ config, mean: 0.5, n_tasks: 6 })));
  const [axis] = base.m.d.sectors!.axes;
  const fit = (n: number, chars: number[]) => rowFit(n, 1440, { chars });
  /** The bars of *key* on All and on the one term, whose cells are *cells*. */
  const drawn = (key: string, cells: { config: string; value?: number; mean: number }[]) => {
    const configs = [...stored.configs.filter((r) => r.key !== key), { ...configRow(key, a, 100), mean: 800 }, { ...configRow(key, b, 200), mean: 500 }];
    const v = patched({ configs, sectors: { ...base.m.d.sectors!, axes: [{ ...axis, cells: [...axis.cells, ...cells.map((c) => ({ ...c, term: "s1", key, n_tasks: 6, sd: null }))] }] } });
    const [at] = v.m.d.sectors!.axes;
    return [drawnBars(overallScores(v, key, "all", fit)), drawnBars(termScores(v, at, at.terms[0], key, "all", fit))];
  };
  for (const key of ["wall_seconds", "agent_execution_seconds", "output_tokens"]) {
    expect(drawn(key, [{ config: a, value: 30, mean: 900 }, { config: b, value: 40, mean: 300 }]), key).toEqual([[[a, 100], [b, 200]], [[a, 30], [b, 40]]]);
  }
  // A board stored before cells kept `value` draws means on All and on a term until its rebuild.
  expect(drawn("output_tokens", [{ config: a, mean: 900 }, { config: b, mean: 300 }])).toEqual([[[b, 500], [a, 800]], [[b, 300], [a, 900]]]);
});

it("gives a term's reward bar its stored interval on hover, which the bars do not draw", () => {
  const [a, b] = stored.configurations.map((c) => c.key);
  const base = withTerm([{ config: a, mean: 0.5, n_tasks: 6 }, { config: b, mean: 0.4, n_tasks: 6 }]);
  const [axis] = base.m.d.sectors!.axes;
  const v = patched({ sectors: { ...base.m.d.sectors!, axes: [{ ...axis, cells: axis.cells.map((c) => ({ ...c, lo: 0.42, hi: 0.61 })) }] } });
  expect(barsOf(v)[a].tip).toMatch(/95% interval[\s\S]*0\.42 to 0\.61/);
  // A t interval over a few tasks can pass 0 and 1, where a mean of rewards cannot go.
  const wide = patched({ sectors: { ...base.m.d.sectors!, axes: [{ ...axis, cells: axis.cells.map((c) => ({ ...c, lo: -0.12, hi: 1.12 })) }] } });
  expect(barsOf(wide)[a].tip).toMatch(/95% interval[\s\S]*0\.00 to 1\.00/);
});

it("draws a term's bars upright as the public page does: best first from the left, in each run group's colour, value above", () => {
  const [a, b] = stored.configurations.map((c) => c.key);
  const v = withTerm([{ config: a, mean: 0.5, n_tasks: 6 }, { config: b, mean: 0.9, n_tasks: 6 }]);
  const colours: Record<string, string> = { [a]: PALETTE[3], [b]: PALETTE[5] };
  const built = termBars({ ...v, colorOf: (id) => colours[id] ?? null });
  const x = built.opt.xAxis as { type: string; data: string[]; axisLabel: { rotate: number; interval: number; overflow: string; width?: number; formatter: (name: string) => string; rich: Record<string, { color: string; align: string }> } };
  const y = built.opt.yAxis as { type: string; min: number; max: number; interval: number; axisLabel: { show: boolean } };
  // Names stand whole under the axis, leaning 20 degrees off upright as model name over muted harness · reasoning.
  expect([x.type, x.data, x.axisLabel.rotate, x.axisLabel.interval]).toEqual(["category", [v.m.label[b], v.m.label[a]], 70, 0]);
  expect([x.axisLabel.overflow, x.axisLabel.width]).toEqual(["none", undefined]);
  expect(x.axisLabel.formatter(v.m.label[b])).toBe("{name|Model b}\n{meta|codex · high}");
  expect([x.axisLabel.rich.name.align, x.axisLabel.rich.meta.color]).toEqual(["right", v.T.muted]);
  expect([y.type, y.min, y.max, y.interval, y.axisLabel.show]).toEqual(["value", 0, 1, 0.25, false]);
  const [bars] = built.opt.series as { type: string; barWidth: number; barMaxWidth?: number; label: { position: string }; data: { cfg: string; itemStyle: { color: string; borderRadius: number[] } }[] }[];
  expect([bars.type, bars.barWidth, bars.barMaxWidth, bars.label.position]).toEqual(["bar", 48, undefined, "top"]);
  expect(bars.data.map((d) => [d.cfg, d.itemStyle.color, d.itemStyle.borderRadius])).toEqual([[b, PALETTE[5], [3, 3, 0, 0]], [a, PALETTE[3], [3, 3, 0, 0]]]);
  // Two 64 px slots, the plot's 8 px sides and the first names' lean: the chart is as wide as its bars need, and as tall as
  // the means' 26 px, the 240 px plot and the names: a 10 px margin, cos 20 deg of 77 px and sin 20 deg of two 13 px lines.
  const fit = rowFit(2, 1440, { chars: [11, 11] });
  expect([built.w, built.h, built.fit]).toEqual([2 * 64 + 16 + fit.lean, 358, fit]);
  // The plot starts past the lean, and the names are held inside the canvas rather than inside the plot.
  const grid = built.opt.grid as { left: number; containLabel?: boolean; outerBoundsMode: string };
  expect([grid.left, grid.containLabel, grid.outerBoundsMode]).toEqual([8 + fit.lean, undefined, "auto"]);
});

it("gives every upright chart the same 240 px plot whatever its names' length, no taller than the ring beside it", /** Fails if short names leave the bars a taller plot than long ones, or the plot stands taller than the ring drawn in its row. */ () => {
  const [a, b] = stored.configurations.map((c) => c.key);
  const v = withTerm([{ config: a, mean: 0.5, n_tasks: 6 }, { config: b, mean: 0.9, n_tasks: 6 }]);
  /** The term's upright chart with run group *a*'s model named *model*. */
  const named = (model: string) => termBars({ ...v, m: buildModel({ ...v.m.d, configurations: v.m.d.configurations.map((c) => (c.key === a ? { ...c, model } : c)) }) });
  // Past the means' 26 px and the names (a 10 px margin, cos 20 deg of the longest line's 7 px a character and sin 20 deg of
  // its two 13 px lines), 240 px are left for the plot.
  const lean = Math.PI / 9;
  for (const chars of [20, 40, 80])
    expect(named("x".repeat(chars)).h, `${chars} characters`).toBe(Math.ceil(26 + 240 + 10 + Math.cos(lean) * chars * 7 + Math.sin(lean) * 26));
  // The ring is drawn to 88% of its box, at a 360 px phone's 294 px row and up.
  for (const width of [294, 324, 680, 1131, 1374, 1854]) expect(rowFit(16, width).ring * 0.88, `${width} px`).toBeGreaterThan(240);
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

it("draws a term's bars from its own reward cells alone, never another term's or another measure's", () => {
  const [a, b] = stored.configurations.map((c) => c.key);
  const v = withTerm([{ config: a, mean: 0.5, n_tasks: 6 }]);
  v.m.d.sectors!.axes[0].cells.push({ config: b, term: "s2", key: "reward", mean: 0.9, n_tasks: 6, sd: null },
    { config: b, term: "s1", key: "input_tokens", mean: 1200, n_tasks: 6, sd: null });
  expect(drawnBars(termBars(v))).toEqual([[a, "0.50"]]);
});

it("builds all six ranking cards as upright linear-from-0 bar charts with fitted labels and two-line model names", () => {
  const usage = { rounds: [
    { config: "c0", key: "cost_usd", total: 229.25, tasks: 3, retried: 12.5, retried_tasks: 1 },
    { config: "c1", key: "cost_usd", total: 0, tasks: 3, retried: 0, retried_tasks: 1 },
  ] };
  const configs = [
    ...stored.configs,
    configRow("turns", "c0", 11), configRow("turns", "c1", 1411),
    configRow("tool_errors", "c0", 1), configRow("tool_errors", "c1", 50),
  ];
  const v = patched({ usage, configs });
  const cases: [string, string][] = [
    ["c-round", "cost_usd"], ["c-retried", "cost_usd"], ["c-tenth", "cost_per_tenth"],
    ["t-rank", "wall_seconds"], ["b-rank", "turns"], ["r-fail", "tool_errors"],
  ];
  for (const [id, metric] of cases) {
    const card = CARDS.find((c) => c.id === id)!;
    const upright = (card as { upright?: (v: View, c: { scope: string; metric: string; tau: string }, fit: typeof wide) => { opt: Option; fit?: unknown; skipped?: unknown[] } }).upright;
    expect(upright, id).toBeTypeOf("function");
    const built = upright!(v, { scope: "all", metric, tau: "0.5" }, wide);
    const [series] = built.opt.series as { type: string; data: { cfg: string; value: number }[]; label: { position: string; formatter: (p: { value: number; dataIndex: number }) => string } }[];
    const y = built.opt.yAxis as { type: string; min?: number };
    const x = built.opt.xAxis as { type: string; axisLabel: { rotate: number; formatter: (name: string) => string } };
    expect([id, series.type, y.type, y.min, built.fit !== undefined]).toEqual([id, "bar", "value", 0, true]);
    expect([id, x.type, x.axisLabel.rotate, series.label.position]).toEqual([id, "category", 70, "top"]);
    const first = series.data[0].cfg;
    expect(x.axisLabel.formatter(v.m.label[first]), id).toContain("\n{meta|");
  }
  const roundCard = CARDS.find((c) => c.id === "c-round") as { upright?: (v: View, c: { scope: string; metric: string; tau: string }, fit: typeof wide) => { opt: Option; skipped?: unknown[] } };
  const round = roundCard.upright!(v, { scope: "all", metric: "cost_usd", tau: "0.5" }, wide);
  expect(round.skipped).toBeUndefined();
  expect(drawnBars(round)).toEqual([["c1", 0], ["c0", 229.25]]);
  // Narrow 40 px slots fit compact 3 sig figs ("$229") and step down to "<1¢" when sub-cent figures overflow.
  const narrow = (n: number, chars: number[]) => rowFit(n, 40 * n + 16, { ringed: false, chars });
  const tight = roundCard.upright!(v, { scope: "all", metric: "cost_usd", tau: "0.5" }, narrow);
  const labelFmt = (tight.opt.series as { label: { formatter: (p: { value: number }) => string } }[])[0].label.formatter;
  expect(labelFmt({ value: 229.25 })).toBe("$229");
  expect(labelFmt({ value: 0.0025 })).toBe("<1¢");
  expect(tooltipHtml(tight.opt)).toContain("$229");
});

it("draws wall time per trial as upright median bars with quartile spread in the tooltip", () => {
  const v = patched({});
  const card = CARDS.find((c) => c.id === "t-rank") as { detail?: (v: View, metric: string, tau: string) => string | undefined; upright?: (v: View, c: { scope: string; metric: string; tau: string }, fit: typeof wide) => { opt: Option } };
  expect(card.detail?.(v, "wall_seconds", "0.5")).toMatch(/median.*quartiles.*highest and lowest/i);
  const built = card.upright!(v, { scope: "all", metric: "wall_seconds", tau: "0.5" }, wide);
  const [series] = built.opt.series as { type: string; data: { cfg: string; value: number }[] }[];
  expect(series.type).toBe("bar");
  const expected = v.m.ids.map((id) => [id, v.m.row("wall_seconds", id)!.median]).sort((a, b) => (a[1] as number) - (b[1] as number));
  expect(series.data.map((d) => [d.cfg, d.value])).toEqual(expected);
  const tip = tooltipHtml(built.opt);
  expect(tip).toContain("Highest task");
  expect(tip).toContain("Upper quartile");
  expect(tip).toContain("Lower quartile");
  expect(tip).toContain("Lowest task");
});

/** A 40 px slot an upright bar, the narrowest the rows lay out. */
const slot40 = (n: number, chars: number[]) => rowFit(n, 40 * n + 16, { ringed: false, chars });
/** What the upright bars of the fixture's two run groups print for *values* in *unit*, and the plot's top margin. */
function printed(unit: string, values: [number, number]) {
  const built = ranked(patched({}), stored.configurations.map((c, i) => ({ config: c.key, value: values[i] })), "reward", { unit, dir: "lower", upright: slot40 });
  const [series] = built.opt.series as { label: { formatter: (p: { value: number }) => string } }[];
  return { labels: values.map((value) => series.label.formatter({ value })), top: (built.opt.grid as { top: number }).top };
}

it.each([
  ["count", [0, 1], ["0.0", "1.0"]], ["count", [1, 12], ["1.0", "12.0"]], ["count", [3, 12], ["3.0", "12.0"]], ["count", [12, 40], ["12", "40"]],
  ["fraction", [0.0042, 0.85], ["0.004", "0.850"]], ["fraction", [0.45, 0.85], ["0.45", "0.85"]], ["percent", [0.014, 0.35], ["1.4%", "35.0%"]],
] as [string, [number, number], string[]][])("prints every upright %s bar of a chart to the decimals its finest value needs: %j", (unit, values, labels) => {
  expect(printed(unit, values).labels).toEqual(labels);
});

it("prints one time wording on every upright bar, on two lines for all of them when one does not fit its slot on one", () => {
  expect(printed("seconds", [45, 120])).toEqual({ labels: ["45 s", "2 min"], top: 26 });
  // 1.5 min runs past a 40 px slot, so both bars take the two-line form and the plot leaves a second line's room.
  expect(printed("seconds", [90, 120])).toEqual({ labels: ["1.5\nmin", "2.0\nmin"], top: 40 });
  expect(printed("seconds", [45, 5400])).toEqual({ labels: ["45 s", "1.5 h"], top: 26 });
});

it("ticks a percent axis and a dollar axis in one form each", () => {
  const v = patched({});
  /** The value axis labels of a horizontal ranking in *unit*. */
  const ticks = (unit: string, values: number[]) => {
    const axis = ranked(v, stored.configurations.map((c, i) => ({ config: c.key, value: values[i] })), "reward", { unit, dir: "lower" }).opt.xAxis as { axisLabel: { formatter: (n: number) => string } };
    return [0, values[0], values[1]].map(axis.axisLabel.formatter);
  };
  expect(ticks("percent", [0.05, 0.1])).toEqual(["0%", "5%", "10%"]);
  expect(ticks("usd", [0.05, 0.15])).toEqual(["$0", "$0.05", "$0.15"]);
});

it("compacts large reward counts, token rates, and ratios to fit a 40 px upright slot", () => {
  const [a, b] = stored.configurations;
  const v = patched({});
  const narrow = (n: number, chars: number[]) => rowFit(n, 40 * n + 16, { ringed: false, chars });
  const labelOf = (unit: string, value: number) => {
    const built = ranked(v, [{ config: a.key, value }, { config: b.key, value }], "reward", { unit, upright: narrow });
    return (built.opt.series as { label: { formatter: (p: { value: number }) => string } }[])[0].label.formatter({ value });
  };
  expect(labelOf("reward", 125000)).toBe("125K");
  expect(labelOf("tokens_per_second", 125000)).toBe("125K");
  expect(labelOf("ratio", 12500)).toBe("13K×");
  expect(labelOf("milliseconds", 999.5)).toBe("999ms");
  expect(labelOf("milliseconds", 999.999)).toBe("999ms");
  expect(labelOf("milliseconds", 1000)).toBe("1.00s");
  expect(labelOf("milliseconds", 123456)).toBe("123s");
});

it.each([["milliseconds", 1050, 1150, ["1.05s", "1.15s"]], ["milliseconds", 875, 1220, ["875ms", "1.22s"]],
  ["tokens_per_second", 4.6, 5.1, ["4.6/s", "5.1/s"]]] as [string, number, number, string[]][])(
  "keeps two %s values apart in the narrowest slot, as they are with room to spare: %d and %d", (unit, a, b, labels) => {
    // 16 and 20 bars take 38 px slots on a phone, and 38 or 39 px in Ranked's half of a 1440 px page.
    for (const [n, width] of [[16, 324], [20, 324], [16, 662], [20, 662]]) {
      const slot = rowFit(n, width, { ringed: false, chars: Array<number>(n).fill(13) }).slot, values = [a, b];
      expect(values.map(uprightFormat(unit, values, slot, "monospace")), `${n} bars in ${width} px`).toEqual(labels);
    }
  });

it("keeps every card free of card-face sub and why captions (UI rule 2)", () => {
  for (const card of CARDS) {
    expect([card.id, (card as { sub?: unknown }).sub, (card as { why?: unknown }).why]).toEqual([card.id, undefined, undefined]);
  }
});

it("keeps upright two-line bar labels distinct via id fallback when every metadata field collides", () => {
  const [a] = stored.configurations;
  const twin = { ...a, key: "twin-cfg", id: "twin-cfg" };
  const v = patched({ configurations: [a, twin] });
  const built = ranked(v, [{ config: a.key, value: 1 }, { config: twin.key, value: 2 }], "cost_usd", { unit: "usd", upright: wide });
  const xAxis = built.opt.xAxis as { data: string[]; axisLabel: { formatter: (n: string) => string } };
  const [first, second] = xAxis.data.map((n) => xAxis.axisLabel.formatter(n));
  expect(first).not.toBe(second);
  expect(first).toContain(a.key);
  expect(second).toContain(twin.key);
});

it("precomputes upright bar label parts once per board instead of scanning every config per bar", () => {
  const [base] = stored.configurations;
  const configs = Array.from({ length: 40 }, (_, i) => ({
    ...base,
    key: `cfg-${i}`,
    id: `cfg-${i}`,
    model: i === 0 ? "openai/alpha-1" : i === 1 ? "anthropic/alpha-1" : `vendor-${i}/model-${i}`,
    provider: i === 2 ? "p1" : i === 3 ? "p2" : base.provider,
  }));
  const v = patched({ configurations: configs });
  let modelReads = 0;
  const countedCfg = Object.fromEntries(Object.entries(v.m.cfg).map(([k, cfg]) => [k, new Proxy(cfg, {
    get(target, prop, receiver) {
      if (prop === "model") modelReads += 1;
      return Reflect.get(target, prop, receiver);
    },
  })]));
  const countedView = { ...v, m: { ...v.m, cfg: countedCfg } };
  const rows = configs.map((c, i) => ({ config: c.key, value: i + 1 }));
  const built = ranked(countedView, rows, "cost_usd", { unit: "usd", upright: wide });
  const xAxis = built.opt.xAxis as { data: string[]; axisLabel: { formatter: (n: string) => string } };
  const labels = xAxis.data.map((n) => xAxis.axisLabel.formatter(n));
  expect(new Set(labels).size).toBe(configs.length);
  expect(labels.some((l) => l.includes("openai/alpha-1"))).toBe(true);
  expect(labels.some((l) => l.includes("anthropic/alpha-1"))).toBe(true);
  expect(modelReads).toBeLessThanOrEqual(configs.length);
});

it("measures upright two-line label widths with canvas measureText so wide glyphs expand left lean and chart height", () => {
  const [a, b] = stored.configurations;
  const wideModel = "W".repeat(40);
  const v = patched({ configurations: [{ ...a, model: wideModel }, b] });
  const fonts: string[] = [];
  const spy = vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockImplementation(() => {
    let currentFont = "";
    return {
      get font() { return currentFont; },
      set font(value: string) { currentFont = value; fonts.push(value); },
      measureText: (text: string) => ({ width: text.length * (currentFont.startsWith("400 10.5px") ? 12 : 14) }),
    } as unknown as CanvasRenderingContext2D;
  });
  try {
    const built = ranked(v, [{ config: a.key, value: 1 }, { config: b.key, value: 2 }], "cost_usd", { unit: "usd", upright: wide });
    const lean = Math.PI / 9;
    const expectedPx = wideModel.length * 14;
    const expectedH = Math.ceil(26 + 240 + 10 + Math.cos(lean) * expectedPx + Math.sin(lean) * 26);
    const expectedLean = Math.max(0, Math.ceil(Math.sin(lean) * expectedPx + Math.cos(lean) * 13 - 64 * 0.5 - 8));
    expect(fonts.some((f) => f.startsWith("600 12px "))).toBe(true);
    expect(fonts.some((f) => f.startsWith("400 10.5px "))).toBe(true);
    expect(built.h).toBe(expectedH);
    expect(built.fit?.lean).toBe(expectedLean);
  } finally {
    spy.mockRestore();
  }
});

it("measures a name holding braces as it is drawn, in full-width braces, under a bar and beside a scatter", () => {
  const [a, b] = stored.configurations;
  // A full-width brace is twice as wide as a typed one, as in the fonts the board uses.
  const spy = vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockImplementation(() => ({ font: "",
    measureText: (text: string) => ({ width: [...text].reduce((n, c) => n + (c > "\uFF00" ? 12 : 6), 0) }) }) as unknown as CanvasRenderingContext2D);
  /** The bar name's lean and the scatter's space right of its plot, with one run group's model named *model*. */
  const room = (model: string) => {
    const v = patched({ configurations: [{ ...a, model }, b] });
    return { lean: ranked(v, [{ config: a.key, value: 1 }, { config: b.key, value: 2 }], "cost_usd", { unit: "usd", upright: wide }).fit?.lean,
      right: (frontierScatter(v, "cost", "cost_frontier", { scope: "all", unit: "usd", xName: "Cost" }).opt.grid as { right: number }).right };
  };
  try {
    const typed = room("{{odd}}model"), drawn = room("\uFF5B\uFF5Bodd\uFF5D\uFF5Dmodel"), plain = room("((odd))model");
    expect(typed).toEqual(drawn);
    expect(typed.lean).toBeGreaterThan(plain.lean!);
    expect(typed.right).toBeGreaterThan(plain.right);
  } finally {
    spy.mockRestore();
  }
});

it("measures upright bar value labels with the label's own monospace font rather than the body font", () => {
  const [a, b] = stored.configurations;
  const v = { ...patched({}), T: { ...patched({}).T, font: "PropSans", mono: "WideMono" } };
  const fonts: string[] = [];
  const spy = vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockImplementation(() => {
    let currentFont = "";
    return {
      get font() { return currentFont; },
      set font(value: string) { currentFont = value; fonts.push(value); },
      measureText: (text: string) => ({ width: text.length * (currentFont.includes("WideMono") ? 10 : 6) }),
    } as unknown as CanvasRenderingContext2D;
  });
  try {
    const narrow = (n: number, chars: number[]) => rowFit(n, 40 * n + 16, { ringed: false, chars });
    const built = ranked(v, [{ config: a.key, value: 12.3 }, { config: b.key, value: 12.3 }], "cost_usd", { unit: "usd", upright: narrow });
    const [series] = built.opt.series as { label: { fontFamily: string; formatter: (p: { value: number }) => string } }[];
    expect(series.label.fontFamily).toBe("WideMono");
    fonts.length = 0;
    // In WideMono (10 px/char), "$12.3" (50 px) overflows the 40 px slot and must step down to "$12" (30 px).
    expect(series.label.formatter({ value: 12.3 })).toBe("$12");
    expect(fonts).toEqual(["600 12px WideMono"]);
  } finally {
    spy.mockRestore();
  }
});

it("wires an upright ranked chart's xAxis tooltip and missing lineup list through uprightBarOption", () => {
  const v = withThird();
  const [first, second, ...rest] = v.m.ids;
  const built = ranked(v, [{ config: first, value: 0.75 }, { config: second, value: 0.5 }], "reward", { unit: "fraction", upright: wide });
  const xAxis = built.opt.xAxis as { tooltip?: { show?: boolean; formatter?: (p: { value: string }) => string } };
  expect(xAxis.tooltip?.show).toBe(true);
  const axisHtml = xAxis.tooltip!.formatter!({ value: v.m.label[first] });
  expect(axisHtml).toContain(v.m.label[first]);
  expect(axisHtml).toContain(v.m.cfg[first].harness);
  expect(built.missing).toEqual(rest);
  expect(tooltipHtml(built.opt)).toContain("0.75");
});

it("ranks candidate judges by agreement with a named reference judge and handles unavailable metrics", () => {
  const v = patched({});
  const entry = {
    reference: "openai/byok/anthropic/claude-opus-5-5 task_default high",
    threshold: 0.5,
    candidates: [
      { judge: "codex gpt-6-luna", runs: 5, reference_positive: 3, reference_negative: 2, roc_auc: 0.75, precision: 0.67, recall: 0.67 },
      { judge: "openai/byok/anthropic/claude-haiku-5-5 task_default medium", runs: 5, reference_positive: 3, reference_negative: 2, roc_auc: 0.92, precision: 0.85, recall: 1.0 },
    ],
  };
  const built = referenceJudgeBars(v, entry, "roc_auc", wide);
  const series = (built.opt.series as { data: { name: string; value: number; itemStyle: { color: string } }[] }[])[0];
  expect(series.data.map((d) => [d.name, d.value])).toEqual([
    ["claude-haiku-5-5 task_default medium", 0.92],
    ["codex gpt-6-luna", 0.75],
  ]);
  const byRecall = (referenceJudgeBars(v, entry, "recall", wide).opt.series as { data: { name: string; itemStyle: { color: string } }[] }[])[0];
  expect(byRecall.data.map((d) => [d.name, d.itemStyle.color])).toEqual(series.data.map((d) => [d.name, d.itemStyle.color]));
  const html = tooltipHtml(built.opt);
  expect(html).toContain("claude-opus-5-5 task_default high");
  expect(html).not.toContain("openai/byok/");
  expect(html).toContain("0.50");
  expect(html).toContain("Pairs");
  expect(html).toContain("Reference ≥ 0.50");
  expect(html).toContain("Reference &#60; 0.50");

  const singleClass = {
    reference: "codex gpt-6-luna",
    threshold: 0.5,
    candidates: [{ judge: "claude-code claude-haiku-5-5", runs: 2, reference_positive: 2, reference_negative: 0, roc_auc: null, precision: 1.0, recall: 1.0 }],
  };
  expect(referenceJudgeBars(v, singleClass, "roc_auc", wide).empty).toContain("ROC-AUC is unavailable");
});

/** The OKLab distance ×100 between hex colours *a* and *b*. */
function deltaE(a: string, b: string): number {
  /** A hex colour in OKLab. */
  const lab = (hex: string) => {
    const [r, g, bl] = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255).map((c) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
    const [l, m, s] = [0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * bl, 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * bl, 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * bl].map(Math.cbrt);
    return [0.2104542553 * l + 0.793617785 * m - 0.0040720468 * s, 1.9779984951 * l - 2.428592205 * m + 0.4505937099 * s, 0.0259040371 * l + 0.7827717662 * m - 0.808675766 * s];
  };
  return 100 * Math.hypot(...lab(a).map((x, i) => x - lab(b)[i]));
}

/** The stored board with every time phase, tool share and trial outcome the three stacked cards draw. */
function stackable(): View {
  const keys = ["setup_seconds", "agent_setup_seconds", "agent_execution_seconds", "verifier_seconds", "wall_seconds", "share_read", "share_search", "share_edit", "share_run", "share_other"];
  const row = { config: "c0", tasks: 1, trials: 1, fclass: "", no_answer: false, refusal: false };
  const outcomes = [{ ...row, outcome_class: "scored" }, { ...row, outcome_class: "scored", no_answer: true }, { ...row, outcome_class: "scored", refusal: true },
    { ...row, outcome_class: "failed", fclass: "agent" }, { ...row, outcome_class: "failed", fclass: "grader" }, { ...row, outcome_class: "failed", fclass: "system" },
    { ...row, outcome_class: "unscored" }, { ...row, outcome_class: "void" }];
  return patched({ outcomes, configs: [...stored.configs.filter((c) => c.key !== "wall_seconds"), ...["c0", "c1"].flatMap((c) => keys.map((k) => configRow(k, c, 0.2, 362)))] });
}

it.each([["light", "#ffffff", "#000000"], ["dark", "#20272d", "#ffffff"]])("steps the stacked cards' greys and search blue for the %s panel, each 3:1 or more on it, and keeps a refusal and a void apart from failures", (_, panel, ink) => {
  const v = { ...stackable(), T: { ...T, panel, bg: panel, ink } };
  /** Card *id*'s part colours by part name. */
  const fills = (id: string) => Object.fromEntries((CARDS.find((c) => c.id === id)!.build!(v, { scope: "all", metric: "", tau: "0.5" }, null).opt.series as { name: string; itemStyle: { color: string } }[])
    .map((s) => [s.name, s.itemStyle.color]));
  const time = fills("t-split"), mix = fills("b-mix"), outcome = fills("r-outcomes");
  for (const color of [time["Environment setup"], time["Agent setup"], mix.Search, mix.Other, outcome.Void]) expect(contrast(color, panel)).toBeGreaterThanOrEqual(3);
  expect(deltaE(mix.Search, mix.Read)).toBeGreaterThanOrEqual(15);
  expect(deltaE(outcome["Scored, refusal"], outcome["Failed (agent)"])).toBeGreaterThanOrEqual(15);
  expect(deltaE(outcome.Void, outcome["Failed (system)"])).toBeGreaterThanOrEqual(15);
});

it("keeps a group outside the lineup dimmer with a panel-colour line between its segments, and a lineup group at full strength", () => {
  const v = stackable();
  const series = CARDS.find((c) => c.id === "t-split")!.build!({ ...v, lineup: ["c0"] }, { scope: "all", metric: "", tau: "0.5" }, null).opt.series as
    { data: { cfg: string; itemStyle: { opacity: number; borderColor: string; borderWidth: number } }[] }[];
  const styles = Object.fromEntries(series[0].data.map((d) => [d.cfg, d.itemStyle]));
  expect(styles.c0).toMatchObject({ opacity: 1, borderColor: T.panel, borderWidth: 1 });
  expect(styles.c1).toMatchObject({ opacity: 0.65, borderColor: T.panel, borderWidth: 1 });
});

it("draws no line round a segment under 1% of the axis, which the line would paint out", () => {
  const row = { config: "c0", tasks: 1, fclass: "", no_answer: false, refusal: false };
  const v = patched({ outcomes: [{ ...row, outcome_class: "scored", trials: 300 }, { ...row, outcome_class: "void", trials: 1 }] });
  const series = outcomes(v, "all").opt.series as { name: string; data: { value: number; itemStyle: { borderWidth: number } }[] }[];
  expect(series.map((s) => [s.name, s.data[0].value, s.data[0].itemStyle.borderWidth])).toEqual([["Scored", 300, 1], ["Void", 1, 0]]);
});

it("ticks Tool mix's share axis in quarters, ending on 1", () => {
  const built = CARDS.find((c) => c.id === "b-mix")!.build!(stackable(), { scope: "all", metric: "", tau: "0.5" }, null);
  expect(built.opt.xAxis).toMatchObject({ min: 0, max: 1, interval: 0.25 });
});

it("fits a lower-is-better rate's bar axis to its values, and keeps a higher-is-better share's at 0 to 1", () => {
  /** The bar axis ends of an upright ranking of *key* with values 0.004 and 0.073. */
  const ends = (key: string) => {
    const rows = stored.configurations.map((c, i) => ({ config: c.key, value: [0.004, 0.073][i] }));
    const { min, max } = ranked(patched({}), rows, key, { upright: wide }).opt.yAxis as { min?: number; max?: number };
    return [min, max];
  };
  expect(ends("agent_failure")).toEqual([0, undefined]);
  expect(ends("reward")).toEqual([0, 1]);
});

/** The values and hover lines a one-row chart shows as a figure, with whether it still holds a chart. */
const figured = (built: ReturnType<typeof ranked>) => ({ group: built.figure?.config, values: built.figure?.values, lines: built.figure?.lines, series: built.opt.series });

it("shows one bar or one dot as a figure that keeps its interval, coverage and hover lines, and two rows as a chart", () => {
  const v = patched({}), row = { config: "c0", value: 0.41, low: 0.36, high: 0.47, note: "recorded on 2 of 3 tasks", extra: [["Trials", "6"]] as [string, string][] };
  const lines = [["95% interval", "0.36 to 0.47"], ["Coverage", "recorded on 2 of 3 tasks"], ["Trials", "6"]];
  expect(figured(ranked(v, [row], "reward", { ci: true, label: "Pass rate" }))).toEqual({ group: "c0", values: [["Pass rate", "0.41"]], lines, series: undefined });
  expect(figured(ranked(v, [row], "reward", { upright: wide }))).toMatchObject({ group: "c0", lines: lines.slice(1), series: undefined });
  for (const o of [{ ci: true }, { upright: wide }]) {
    const two = ranked(v, [row, { ...row, config: "c1" }], "reward", o);
    expect(two.figure).toBeUndefined();
    expect((two.opt.series as unknown[]).length).toBeGreaterThan(0);
  }
});

it("draws a figure for the one group with a value, naming a lineup group without one, and a notice when no group has one", () => {
  const v = patched({});
  const half = ranked(v, [{ config: "c0", value: 0.5 }, { config: "c1", value: null }], "reward", { upright: wide });
  expect([half.figure!.config, half.missing]).toEqual(["c0", ["c1"]]);
  const none = ranked(v, [{ config: "c0", value: null }, { config: "c1", value: null }], "reward", { upright: wide });
  expect([none.figure, none.empty, none.missing]).toEqual([undefined, "No values recorded for these run groups", ["c0", "c1"]]);
});

it("shows a scatter's one dot as its reward beside its cost, still naming the group its log axis cannot hold", () => {
  const [a, b] = stored.frontier;
  const built = frontierScatter(patched({ frontier: [moved(a, { cost: 0.24 }, { reward: 0.73 }), moved(b, { cost: 0, cost_frontier: false })] }), "cost", "cost_frontier",
    { scope: "all", unit: "usd", xName: "Mean cost per trial (log)" });
  expect(built.figure!.values).toEqual([["Mean reward", "0.73"], ["Mean cost per trial", "$0.24"]]);
  expect([built.opt.series, built.skipped!.map((r) => r.config), built.key]).toEqual([undefined, ["c1"], undefined]);
});

it.each([["c-frontier", "$0.31"], ["t-frontier", "45 s"]] as const)("shows %s's one dot at the shared tasks' figures the dot had, not the group's own means", (id, shown) => {
  // Its own means are a reward of 0.60, $0.25 and 60 s.
  const value = id === "c-frontier" ? 0.31 : 45;
  const v = patched({ frontier: [moved(stored.frontier[0], {}, { value, reward: 0.66, tasks: 3 })] }), { figure } = frontierOf(v, id);
  expect(figure!.values.map(([, x]) => x)).toEqual(["0.66", shown]);
  expect(figure!.lines).toEqual([["95% interval", "too few tasks"], ["Shared tasks", "3 of 3"], ["On the frontier", "yes"]]);
});

it("says a one-group board needs a second group for Gap on shared tasks, not that it shares too few tasks", () => {
  const alone = patched({ configurations: stored.configurations.slice(0, 1) });
  expect(headToHead(alone).empty).toBe("Needs two or more run groups");
});

it("says none of these groups retried when the lineup holds only groups that did not", () => {
  const built = CARDS.find((c) => c.id === "c-retried")!.upright!({ ...patched({ usage: usage() }), lineup: ["c1"] }, { scope: "lineup", metric: "cost_usd", tau: "0.5" }, wide);
  expect([built.empty, built.figure]).toEqual(["None of these run groups had a retry or relaunch", undefined]);
});

it("opens By task on the task closest to each group's own median, among the tasks the most groups measured", () => {
  // Medians 10 and 20: the second task misses them by 1 and 2, the first by 90 and 180. The third matches c0's exactly, but c1 never ran it.
  const [t0, t1, t2] = modelTasks(), at = [[t0, 100, 200], [t1, 11, 22]] as const;
  const row = (config: string, median: number) => ({ ...configRow("turns", config, median), median });
  const v = patched({ configs: [...stored.configs, row("c0", 10), row("c1", 20)],
    cells: [...stored.cells, ...at.flatMap(([t, a, b]) => [taskCell("turns", "c0", t, a), taskCell("turns", "c1", t, b)]), taskCell("turns", "c0", t2, 10)] });
  expect(typicalTask(v, "turns", ["c0", "c1"])).toBe(t1);
  expect(typicalTask(v, "turns", ["c0"])).toBe(t2);
  expect(typicalTask(v, "turns", [])).toBeUndefined();
});

it("weighs each group's distance against its own size, so one group's large values do not pick the typical task", () => {
  const [t0, t1] = modelTasks();
  /** The task picked when c0's median is *mid*, c1's is 1000, and the two tasks hold these values of theirs. */
  const pick = (mid: number, first: [number, number], second: [number, number]) => typicalTask(patched({
    configs: [...stored.configs, { ...configRow("turns", "c0", mid), median: mid }, { ...configRow("turns", "c1", 1000), median: 1000 }],
    cells: [...stored.cells, ...[first, second].flatMap(([a, b], i) => [taskCell("turns", "c0", [t0, t1][i], a), taskCell("turns", "c1", [t0, t1][i], b)])],
  }), "turns", ["c0", "c1"]);
  // The first task is three times c0's median and only 20 away; the second is c0's median, and a tenth above c1's.
  expect(pick(10, [30, 1000], [10, 1100])).toBe(t1);
  // A median of 0 met exactly is no distance, so c1 decides; missed by a little, it is the most there is.
  expect([pick(0, [0, 1100], [0, 1000]), pick(0, [0.1, 1000], [0, 1100])]).toEqual([t1, t1]);
});

it("leaves a ranked measure out when every group's bar would print one value, and still offers it by task", () => {
  const [t0, t1] = modelTasks();
  /** The board with c0 and c1 averaging these many models per task. */
  const used = (a: number, b: number) => patched({
    configs: [...stored.configs, configRow("models_used", "c0", a), configRow("models_used", "c1", b)],
    cells: [...stored.cells, taskCell("models_used", "c0", t0, 1), taskCell("models_used", "c1", t1, 2)] });
  const [card, byTask] = ["b-rank", "b-task"].map((id) => CARDS.find((c) => c.id === id)!);
  // RandomBench's 16 groups average 1.000 to 1.039 models and every bar prints 1.0 (2026-12-22).
  const same = used(1, 1.039), differ = used(1, 1.2);
  expect([card.list!(same, null).includes("models_used"), card.flat!(same)]).toEqual([false, [["models_used", "1.0"]]]);
  expect([card.list!(differ, null).includes("models_used"), card.flat!(differ)]).toEqual([true, []]);
  expect(byTask.list!(same, null)).toContain("models_used");
});

/** The board with a third run group c2 and *key* at one figure per run group, each figure on every task unless *tasks* gives a task's own. */
const three = (key: string, figures: number[], tasks = modelTasks().map(() => figures), metrics: unknown[] = []) => patched({
  configurations: [...stored.configurations, { ...stored.configurations[1], id: "sha256:third", key: "c2", model: "model-c" }],
  metrics: [...stored.metrics, ...metrics],
  configs: [...stored.configs.filter((r) => r.key !== key), ...figures.map((x, i) => configRow(key, `c${i}`, x))],
  cells: [...stored.cells.filter((c) => c.key !== key), ...modelTasks().flatMap((t, row) => tasks[row].map((x, i) => taskCell(key, `c${i}`, t, x)))] });

it.each([["b-rank", "skill_calls", 3, "0.00"], ["r-fail", "tool_error_rate", 0.4, "0%"], ["t-first-token", "ttft_p50_ms", 90, "0 ms"]])(
  "judges %s by the bars it draws: two groups at 0 are listed under Lineup, and offered under All or once a third differs", (id, key, other, value) => {
    const ttft = { key: "ttft_p50_ms", label: "Time to first token, p50", unit: "milliseconds", direction: "lower", group: "Efficiency and cost", method: "The median first-token delay.", config_aggregate: "median" };
    const card = CARDS.find((c) => c.id === id)!, v = three(key, [0, 0, other], undefined, [ttft]);
    /** Whether the card offers *key* with *lineup* under *scope*, and how it lists it when not. */
    const at = (lineup: string[], scope: string) => {
      const board = { ...v, lineup };
      return [card.list!(board, null, scope).includes(key), card.flat!(board, scope).filter(([k]) => k === key)];
    };
    expect(at(["c0", "c1"], "lineup")).toEqual([false, [[key, value]]]);
    expect(at(["c0", "c1"], "all")).toEqual([true, []]);
    expect(at(["c0", "c2"], "lineup")).toEqual([true, []]);
    // One group is a figure, and an empty lineup draws nothing: neither is alike.
    expect([at(["c0"], "lineup"), at([], "lineup")]).toEqual([[true, []], [true, []]]);
  });

it("opens By task on the nearest task whose bars print two values, not on a nearer one where they all print 1.0", () => {
  // Every median is 1. The first task meets them all and the second prints 1.0 three times; only the third tells a group apart.
  const [t0, , t2] = modelTasks(), v = three("skill_calls", [1, 1, 1], [[1, 1, 1], [1, 1.01, 1.02], [1, 1, 3]]);
  expect(typicalTask(v, "skill_calls", ["c0", "c1", "c2"])).toBe(t2);
  // c0 and c1 print one value on every task, and one group has none to differ from: the nearest task, as before.
  expect([typicalTask(v, "skill_calls", ["c0", "c1"]), typicalTask(v, "skill_calls", ["c2"])]).toEqual([t0, t0]);
});

it("leaves a measure out of By task when no task tells the drawn groups apart, with its value or its range across tasks", () => {
  const card = CARDS.find((c) => c.id === "b-task")!, key = "skill_calls";
  /** Whether By task offers *key* over *tasks* to the run groups *lineup*, and how it lists it when not. */
  const at = (tasks: number[][], lineup: string[]) => {
    const v = { ...three(key, [0, 0, 0], tasks), lineup };
    return [card.list!(v, null).includes(key), card.flat!(v).filter(([k]) => k === key)];
  };
  const tasks = [[0, 0, 0], [1, 1.01, 1], [1, 1, 3]];
  expect(at(tasks, ["c0", "c1"])).toEqual([false, [[key, "0.0 to 1.0 across tasks"]]]);
  expect(at([[1, 1, 1], [1, 1.01, 1], [1, 1, 3]], ["c0", "c1"])).toEqual([false, [[key, "1.0"]]]);
  expect(at(tasks, ["c0", "c1", "c2"])).toEqual([true, []]);
  expect([at(tasks, ["c0"]), at(tasks, [])]).toEqual([[true, []], [true, []]]);
});

it("lists a By task measure's value on a board of more cells than one call takes as arguments", () => {
  const v = three("skill_calls", [0, 0, 0]), [t0] = modelTasks();
  const large = { ...v, m: { ...v.m, tasks: Array<string>(200_000).fill(t0) } };
  expect(CARDS.find((c) => c.id === "b-task")!.flat!(large)).toContainEqual(["skill_calls", "0.00"]);
});

it("judges a Failure signals rate by the percent its bars print, and lists it as that percent", () => {
  const [t0, t1] = modelTasks(), card = CARDS.find((c) => c.id === "r-fail")!;
  /** The board with c0 and c1 failing these shares of their tool calls. */
  const rates = (a: number, b: number) => patched({
    configs: [...stored.configs.filter((r) => r.key !== "tool_error_rate"), configRow("tool_error_rate", "c0", a), configRow("tool_error_rate", "c1", b)],
    cells: [...stored.cells, taskCell("tool_error_rate", "c0", t0, a), taskCell("tool_error_rate", "c1", t1, b)] });
  // As fractions 0.0006 and 0.0007 print apart; the bars draw percents, where both read 0.1%.
  const tiny = rates(0.0006, 0.0007), differ = rates(0.012, 0.014);
  expect([card.list!(tiny, null).includes("tool_error_rate"), card.flat!(tiny).filter(([k]) => k === "tool_error_rate")]).toEqual([false, [["tool_error_rate", "0.1%"]]]);
  expect([card.list!(differ, null).includes("tool_error_rate"), card.flat!(differ).filter(([k]) => k === "tool_error_rate")]).toEqual([true, []]);
});

it.each(["matrix", "forest"])("names changed seats and both runtimes in a team gap %s", (chart) => {
  const configurations = stored.configurations.map((c, i) => ({
    ...c, team: { lineup_label: i ? "Second team" : "First team", n_seats: 2, seats: {
      reviewer: { cli: "codex", model: i ? "anthropic/claude-review" : "openai/gpt-review" },
      builder: { cli: "codex", model: "openai/gpt-builder" },
    } },
  }));
  const v = patched({ configurations });
  const { opt } = headToHead({ ...v, lineup: chart === "matrix" ? ["c0", "c1"] : ["c0"] });
  const series = opt.series as { data: unknown[] }[];
  const html = (opt.tooltip as { formatter: (params: unknown) => string }).formatter({ dataIndex: 0, data: series[0].data[0] });
  const body = new DOMParser().parseFromString(html, "text/html").body;
  expect(body.textContent).toMatch(/Changed seats:?\s*reviewer/);
  expect(body.textContent).toContain("gpt-review");
  expect(body.textContent).toContain("claude-review");
  expect(body.textContent?.match(/gpt-builder/g)).toHaveLength(2);
});

it.each(["b-rank", "b-task"])("a team with an unknown seat CLI omits shell measures from %s", (id) => {
  const { m: { d } } = readers(["team-harness", "codex"]);
  const [team, solo] = d.configurations;
  const card = CARDS.find((entry) => entry.id === id)!;
  /** Give the team one known CLI and vary the other seat's recorded runtime. */
  const offered = (cli: string | null) => {
    const configurations = [{ ...team, team: { lineup_label: "Team", n_seats: 2,
      seats: { reviewer: { cli: "codex" }, builder: { cli } } } }, solo];
    const v = patched({ ...d, configurations });
    return [...card.list!(v, null), ...card.flat!(v)].sort();
  };
  expect(offered("codex")).toEqual([...SHELL_READS, ...COUNTED].sort());
  expect(offered("claude-code")).toEqual([...COUNTED].sort());
  expect(offered(null)).toEqual([...COUNTED].sort());
});

it.each(["c0", "c1"])("names the matched changed seat for gap direction %s with equal displayed runtimes", (baseline) => {
  const configurations = stored.configurations.map((config, index) => ({
    ...config,
    team: { lineup_label: index ? "Second team" : "First team", n_seats: 2, seats: {
      reviewer: { cli: "codex", model: "openai/gpt-review" },
      builder: { cli: "codex", model: "openai/gpt-builder" },
    } },
  }));
  const v = patched({ configurations, team_roles: { appearances: [], matched_substitutions: [
    { config_a: "c0", config_b: "c1", seat_name: "reviewer", fixed_seats: 1,
      metrics: { reward: { shared_tasks: 3, mean_a: 0.3, mean_b: 0.5, delta: 0.2 } } },
  ] } });
  const html = tooltipHtml(headToHead({ ...v, lineup: [baseline] }).opt);
  const body = new DOMParser().parseFromString(html, "text/html").body;
  expect(body.textContent).toMatch(/Changed seats:?\s*reviewer/);
  expect(body.textContent?.match(/gpt-review/g)).toHaveLength(2);
  expect(body.textContent?.match(/gpt-builder/g)).toHaveLength(2);
});

it("offers the 4 efficiency metrics on c-efficiency, explains each in (i), and hides when absent", () => {
  const card = CARDS.find((entry) => entry.id === "c-efficiency")!;
  expect(card).toMatchObject({ sector: "cost", title: "Efficiency", wide: true, sectored: true, scope: true });
  const keys = ["cache_write_tokens", "uncached_input_tokens", "cache_hit_rate", "thinking_share"] as const;
  const tasks = modelTasks();
  const baseConfigs = stored.configs.filter((row) => !keys.includes(row.key as (typeof keys)[number]));
  const baseCells = stored.cells.filter((row) => !keys.includes(row.key as (typeof keys)[number]));
  const populated = patched({
    configs: [
      ...baseConfigs,
      configRow("cache_write_tokens", "c0", 120), configRow("cache_write_tokens", "c1", 340),
      configRow("uncached_input_tokens", "c0", 400), configRow("uncached_input_tokens", "c1", 800),
      configRow("cache_hit_rate", "c0", 0.65), configRow("cache_hit_rate", "c1", 0.25),
      configRow("thinking_share", "c0", 0.4), configRow("thinking_share", "c1", 0.1),
    ],
    cells: [
      ...baseCells,
      taskCell("cache_write_tokens", "c0", tasks[0], 120), taskCell("cache_write_tokens", "c1", tasks[0], 340),
      taskCell("uncached_input_tokens", "c0", tasks[0], 400), taskCell("uncached_input_tokens", "c1", tasks[0], 800),
      taskCell("cache_hit_rate", "c0", tasks[0], 0.65), taskCell("cache_hit_rate", "c1", tasks[0], 0.25),
      taskCell("thinking_share", "c0", tasks[0], 0.4), taskCell("thinking_share", "c1", tasks[0], 0.1),
    ],
  });
  expect(card.list!(populated, null)).toEqual([...keys]);
  expect(drawnBars(card.upright!(populated, { scope: "all", metric: "cache_hit_rate", tau: "0.5" }, wide))).toEqual([["c0", 0.65], ["c1", 0.25]]);
  expect(card.detail!(populated, "cache_write_tokens", "0.5")).toMatch(/median.*quartiles.*Neither direction is better/);
  expect(card.detail!(populated, "uncached_input_tokens", "0.5")).toMatch(/median.*quartiles/);
  expect(card.detail!(populated, "uncached_input_tokens", "0.5")).not.toMatch(/Neither direction is better/);
  expect(card.detail!(populated, "thinking_share", "0.5")).toMatch(/mean.*Neither direction is better/);
  for (const key of keys) expect(whatWhy(populated.m, key).why.length).toBeGreaterThan(0);
  // Boards stored before those 4 efficiency metrics offer none and list none as flat.
  const older = patched({ configs: baseConfigs, cells: baseCells });
  expect([card.list!(older, null), card.flat!(older)]).toEqual([[], []]);
});

it("includes cache_write_tokens on Per round and Retries and relaunches per round when populated", () => {
  const round = (config: string, key: string, total: number, retried = 0, retried_tasks = 0) => ({ config, key, total, tasks: 3, retried, retried_tasks });
  const v = patched({ usage: { rounds: [round("c0", "cache_write_tokens", 1200, 300, 1), round("c1", "cache_write_tokens", 800, 0, 0)] } });
  const [roundCard, retryCard] = ["c-round", "c-retried"].map((id) => CARDS.find((entry) => entry.id === id)!);
  expect(roundCard.list!(v, null)).toContain("cache_write_tokens");
  expect(retryCard.list!(v, null)).toContain("cache_write_tokens");
  // cache_write_tokens is direction "neutral", so Per round orders by size descending.
  expect(drawnBars(roundCard.upright!(v, { scope: "all", metric: "cache_write_tokens", tau: "0.5" }, wide))).toEqual([["c0", 1200], ["c1", 800]]);
});
