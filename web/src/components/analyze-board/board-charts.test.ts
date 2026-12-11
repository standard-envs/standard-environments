import { render, screen } from "@testing-library/react";
import { createElement, Fragment } from "react";
import { expect, it, vi } from "vitest";
import { boardSchema } from "@/data/analyze-board";
import { buildModel, fmt, gapN, labelFor, pIs, rawP, say, whatWhy } from "./board-model";
import { CARDS, SECTORS } from "./board-cards";
import { coverBars, frontierScatter, outliers, passBars, spread, taskBars, taskDifficulty, taskGaps, stacked, headToHead, judgeCases, judgeDumbbell, metricRows, outcomes, rankChart, ranked, taskQuality, tick, type Option, type View, rowFit } from "./board-charts";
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
/** A built bar chart's bars, as run group and value, left to right. */
const drawnBars = (built: { opt: Option }) => (built.opt.series as { type: string; data: { cfg: string; value: number }[] }[])[0].data.map((d) => [d.cfg, d.value]);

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

it("explains the frontier in (i) without a shared-task caveat, since it ranks the means it draws", () => {
  const running = stored.configurations.map((c) => (c.key === "c1" ? { ...c, complete: false } : c));
  const v = patched({ configurations: [...running, { ...stored.configurations[1], id: "sha256:third", key: "c2", model: "model-c" }],
    compared: { configs: ["c0", "c1", "c2"], tasks: 2 } });
  for (const id of ["c-frontier", "t-frontier"]) expect(whatWhy(v.m, CARDS.find((c) => c.id === id)!.info!).what).not.toContain("judged on");
  // A hollow point may sit cheaper and higher than the step, so the (i) note names complete groups only.
  expect(whatWhy(v.m, "cost_frontier").what).toContain("complete run groups no cheaper complete run group outscores");
  expect(whatWhy(v.m, "time_frontier").what).toContain("complete run groups no faster complete run group outscores");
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
  const { graphic } = taskQuality(patched({ stats: { ...stored.stats, tasks: [rows[1]] } })).opt as { graphic?: { style: { text: string } } };
  expect(graphic?.style.text).toContain("no task discriminates");
});

it("draws the weakest discriminating task at the top", () => {
  const rows = stored.tasks.map((t, i) => ({ task: t.task, field_mean: 0.5, spread: 0.1, discrimination: i / 10, saturated: false }));
  const axis = taskQuality(patched({ stats: { ...stored.stats, tasks: rows } })).opt.yAxis as { data: string[]; inverse?: boolean };
  expect(axis.inverse).toBe(true);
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
  expect(drawnBars(three)).toEqual([["c0", 0.2]]);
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
  const { graphic } = headToHead(v).opt as { graphic?: { style: { text: string } } };
  expect(graphic?.style.text).toContain("shares fewer than two tasks");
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
  expect(card.detail!(v, "reward", "0.5")).toBeUndefined();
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
  const built = spread(v, "wall_seconds", "all", wide);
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

it("names a lineup run group the spread, stacked, frontier and coverage cards have no value for", () => {
  const [, absent] = patched({}).m.ids;
  /** The stored board with *absent*'s stored rows for *keys* removed. */
  const without = (keys: string[]) => patched({ configs: stored.configs.filter((c) => !(c.config === absent && keys.includes(c.key))) });
  expect(spread(without(["reward"]), "reward", "all", wide).missing).toEqual([absent]);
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
  const front = patched({ frontier: stored.frontier.filter((r) => r.config === zero).map((r) => ({ ...r, cost: 0 })) });
  expect(frontierScatter(front, "cost", "cost_frontier", { scope: "all", unit: "usd", xName: "Cost" }).missing).toEqual(rest);
  expect(passBars(v, "0.5", "1", false, wide).missing).toEqual(v.lineup);
});

it("names the lineup run groups a spread, stacked or by-task card draws nothing for", () => {
  const keys = ["uncached_input_tokens", "cached_tokens", "cost_usd", "reward"];
  const v = patched({ configs: stored.configs.filter((c) => !keys.includes(c.key)), cells: stored.cells.filter((c) => !keys.includes(c.key)),
    task_field: stored.task_field.filter((r) => !keys.includes(r.key)) });
  expect(spread(v, "reward", "all", wide).missing).toEqual(v.lineup);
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
  const v = patched({}), [drawn, absent] = v.m.ids;
  const built = ranked(v, [{ config: drawn, value: 0.5 }], "reward");
  expect(built.missing).toEqual([absent]);
  expect((built.opt.series as { data: unknown[] }[])[0].data).toHaveLength(1);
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
  const bars = (built.opt.series as { data: { value: number; cfg: string }[] }[]).at(-1)!.data;
  expect(bars.map((p) => [p.cfg, p.value])).toEqual([["c1", 0], ["c0", 0.6]]);
  // c0's $0.60 of retries on 2 of its 3 tasks adds 20% to its $3.00 round.
  expect(tooltipHtml(built.opt)).toContain("2 of 3");
  expect(tooltipHtml(built.opt)).toContain("20.0%");
  const none = usage();
  none.rounds[0] = { ...none.rounds[0], retried: 0, retried_tasks: 0 };
  expect(card.show!(patched({ usage: none }), null)).toBe(false);
});

it("shows Retries per round where the only retry recorded no usage, at $0 with its task named", () => {
  // As the API stores it for an earlier attempt whose agent started but recorded nothing.
  const bare = usage();
  bare.rounds = bare.rounds.map((r) => ({ ...r, retried: 0, retried_tasks: 0 }));
  bare.rounds[0] = { ...bare.rounds[0], retried_tasks: 1 };
  const v = patched({ usage: bare });
  const card = CARDS.find((c) => c.id === "c-retried")!;
  expect(card.show!(v, null)).toBe(true);
  const built = card.upright!(v, { scope: "all", metric: bare.rounds[0].key, tau: "0.5" }, wide);
  expect(tooltipHtml(built.opt)).toContain("1 of 3");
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
  expect(spread(patched({}), "wall_seconds", "all", wide).opt.yAxis).toMatchObject({ type: "value", min: 0 });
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
  expect(card.flat!(v)).toEqual(["models_used"]);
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

it("reads the verdict's held pairs from the compared set when no run group is complete", () => {
  const omnibus = { tasks: 3, configs: 3, holm_family: 3, friedman_chi2: 13.72, friedman_df: 2, friedman_p: 0.0329, kendall_w: 0.457, anova_f: 2.09, anova_df: [2, 4], anova_p: 0.092 };
  const d = threeGroups(omnibus, 2).m.d;
  const v = patched({ ...d, configurations: d.configurations.map((c) => ({ ...c, complete: false })), compared: { configs: ["c0", "c1", "c2"], tasks: 3 } });
  render(createElement(Fragment, null, CARDS.find((c) => c.id === "s-omnibus")!.table!(v, {} as never, null, noDraw)));
  expect(screen.getByText((text) => text.includes(`2 of the 3 pairs hold after the Holm adjustment: ${v.m.label.c0} over ${v.m.label.c1}`))).toBeTruthy();
});

it("names the compared set in the significance (i) details, and takes the complete run groups for a board stored before it", () => {
  const d = threeGroups({ tasks: 2, configs: 3, holm_family: 3, friedman_chi2: 1, friedman_df: 2, friedman_p: 0.6, kendall_w: 0.25, anova_f: 1, anova_df: [2, 2], anova_p: 0.5 }, 0).m.d;
  const v = patched({ ...d, configurations: d.configurations.map((c) => ({ ...c, complete: false })), compared: { configs: ["c0", "c1", "c2"], tasks: 2 } });
  expect(v.m.compared).toEqual(["c0", "c1", "c2"]);
  expect(CARDS.find((c) => c.id === "s-omnibus")!.detail!(v, "", "0.5")).toMatch(/^Over 3 run groups on 2 shared tasks, those covering the most tasks, as fewer than three ran every task; the lineup does not change it\./);
  expect(CARDS.find((c) => c.id === "k-diff")!.detail!(v, "", "0.5")).toMatch(/^Over 3 run groups on 2 shared tasks/);
  expect(patched({}).m.compared).toEqual(patched({}).m.complete);
});

it("names a rank in its hover as taken on the shared tasks", () => {
  const ranks = { c0: { point: 1, low: 1, high: 2, p_first: 0.6 }, c1: { point: 2, low: 1, high: 2, p_first: 0.4 } };
  const { opt } = rankChart(patched({ stats: { ...stored.stats, ranks, tiers: { c0: 1, c1: 1 } } }));
  expect((opt.tooltip as { formatter: (p: unknown) => string }).formatter({ dataIndex: 0 })).toMatch(/Rank on the shared tasks/);
});

it("names a model board's compared set as its groups with attempts in the help, and keeps Standard's rule", () => {
  const modelBoard = patched({ group: { ...stored.group, kind: "model" } }).m, standard = patched({}).m;
  expect(whatWhy(modelBoard, "omnibus").what).toMatch(/model groups with attempts/);
  expect(whatWhy(modelBoard, "omnibus").what).not.toMatch(/compared run groups|leading ones by tasks covered/);
  expect(whatWhy(standard, "omnibus").what).toMatch(/compared run groups/);
  expect(whatWhy(standard, "omnibus").what).toMatch(/: the complete ones, or with fewer than three, the leading ones by tasks covered\./);
});

it("names a model board's compared set in the significance (i) details, with no Standard fallback", () => {
  const d = threeGroups({ tasks: 2, configs: 3, holm_family: 3, friedman_chi2: 1, friedman_df: 2, friedman_p: 0.6, kendall_w: 0.25, anova_f: 1, anova_df: [2, 2], anova_p: 0.5 }, 0).m.d;
  const v = patched({ ...d, group: { ...d.group, kind: "model" }, configurations: d.configurations.map((c) => ({ ...c, complete: false, compared: true })), compared: { configs: ["c0", "c1", "c2"], tasks: 2 } });
  expect(CARDS.find((c) => c.id === "s-omnibus")!.detail!(v, "", "0.5")).toMatch(/^Over 3 model groups with attempts on 2 shared tasks; the lineup does not change it\./);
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

it("says one round sums the counted attempts and leaves retried ones to their own card", () => {
  expect(whatWhy(patched({}).m, "round_total").what).toMatch(/counted attempts/);
  expect(whatWhy(patched({}).m, "round_total").what).toMatch(/Retried attempts are left out/);
  expect(whatWhy(patched({}).m, "retried_total").what).toMatch(/on top of Per round/);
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
  const html = tooltipHtml(CARDS.find((c) => c.id === "r-fail")!.upright!(v, { scope: "all", metric: "agent_failure", tau: "0.5" }, wide).opt);
  expect(html).toContain("(1 of 2 attempts)");
});

it("counts every attempt in Trial outcomes and gives Failure signals the attempt-level rate beside the task average", () => {
  const v = patched({ outcomes: [...stored.outcomes, { config: "c0", outcome_class: "failed", fclass: "agent_error", no_answer: false, trials: 1, tasks: 1 }] });
  expect(whatWhy(v.m, "trial_outcomes").what).toContain("including those a retry replaced");
  expect(tooltipHtml(CARDS.find((c) => c.id === "r-fail")!.upright!(v, { scope: "all", metric: "agent_failure", tau: "0.5" }, wide).opt)).toContain("Attempt-level rate");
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
  const base = withTerm([]), [a] = base.m.ids;
  const [axis] = base.m.d.sectors!.axes;
  const cells = [{ config: a, term: "s1", key: "output_tokens", mean: 900, n_tasks: 4, sd: null }];
  const { tip } = barsOf(patched({ sectors: { ...base.m.d.sectors!, axes: [{ ...axis, cells }] } }), "output_tokens")[a];
  expect(tip).toMatch(/Tasks measured[\s\S]*4 of 6/);
  expect(tip).not.toMatch(/Scored tasks/);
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

it("draws any stored sector measure: a term's cells and, on All, the mean of each run group's task means, best first by direction", () => {
  // A sector cell averages task means (`analyze_sectors`), so All takes a config row's `mean`, not a median-aggregated `value`.
  const base = withTerm([]), [a, b] = base.m.ids;
  const [axis] = base.m.d.sectors!.axes;
  const cells = [{ config: a, term: "s1", key: "output_tokens", mean: 900, n_tasks: 6, sd: null }, { config: b, term: "s1", key: "output_tokens", mean: 300, n_tasks: 5, sd: null }];
  const configs = [...stored.configs.filter((r) => r.key !== "output_tokens"), { ...configRow("output_tokens", a, 100), mean: 800 }, { ...configRow("output_tokens", b, 900), mean: 200 }];
  const v = patched({ configs, sectors: { ...base.m.d.sectors!, axes: [{ ...axis, cells }] } });
  const fit = (n: number, chars: number[]) => rowFit(n, 1440, { chars });
  expect(drawnBars(termScores(v, v.m.d.sectors!.axes[0], v.m.d.sectors!.axes[0].terms[0], "output_tokens", "all", fit))).toEqual([[b, 300], [a, 900]]);
  expect(drawnBars(overallScores(v, "output_tokens", "all", fit))).toEqual([[b, 200], [a, 800]]);
});

it("gives a term's reward bar its stored interval on hover, which the bars do not draw", () => {
  const [a] = stored.configurations.map((c) => c.key);
  const base = withTerm([{ config: a, mean: 0.5, n_tasks: 6 }]);
  const [axis] = base.m.d.sectors!.axes;
  const v = patched({ sectors: { ...base.m.d.sectors!, axes: [{ ...axis, cells: axis.cells.map((c) => ({ ...c, lo: 0.42, hi: 0.61 })) }] } });
  expect(barsOf(v)[a].tip).toMatch(/95% interval[\s\S]*0\.42 to 0\.61/);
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
  // Two 64 px slots, the plot's 8 px sides and the first names' lean: the chart is as wide as its bars need, as tall as the row.
  const fit = rowFit(2, 1440, { chars: [11, 11] });
  expect([built.w, built.h, built.fit]).toEqual([2 * 64 + 16 + fit.lean, 472, fit]);
  // The plot starts past the lean, and the names are held inside the canvas rather than inside the plot.
  const grid = built.opt.grid as { left: number; containLabel?: boolean; outerBoundsMode: string };
  expect([grid.left, grid.containLabel, grid.outerBoundsMode]).toEqual([8 + fit.lean, undefined, "auto"]);
});

it("grows the upright chart for a name too long for the row, so the plot keeps its least height under the means", () => {
  const [a, b] = stored.configurations.map((c) => c.key);
  const v = withTerm([{ config: a, mean: 0.5, n_tasks: 6 }, { config: b, mean: 0.9, n_tasks: 6 }]);
  /** The term's upright chart with run group *a*'s model named *model*. */
  const named = (model: string) => termBars({ ...v, m: buildModel({ ...v.m.d, configurations: v.m.d.configurations.map((c) => (c.key === a ? { ...c, model } : c)) }) });
  // A short model name fits the 472 px row.
  expect(named("opus-5-5").h).toBe(472);
  // An 80 character model name grows the chart so 200 px of plot stay above its two-line rotated label.
  const lean = Math.PI / 9;
  expect(named("x".repeat(80)).h).toBe(Math.ceil(26 + 200 + 10 + Math.cos(lean) * (80 * 7 + 6 + 9) + Math.sin(lean) * 7 + 13));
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

it("builds all six ranking cards as upright linear-from-0 bar charts with fitted labels and two-line model names", () => {
  const usage = { rounds: [
    { config: "c0", key: "cost_usd", total: 229.25, tasks: 3, retried: 12.5, retried_tasks: 1 },
    { config: "c1", key: "cost_usd", total: 0, tasks: 3, retried: 0, retried_tasks: 0 },
  ] };
  const configs = [
    ...stored.configs,
    configRow("turns", "c0", 11), configRow("turns", "c1", 1411),
    configRow("tool_errors", "c0", 1), configRow("tool_errors", "c1", 50),
  ];
  const v = patched({ usage, configs });
  const cases: [string, string][] = [
    ["c-round", "cost_usd"], ["c-retried", "cost_usd"], ["c-tenth", "cost_per_tenth"],
    ["t-spread", "wall_seconds"], ["b-rank", "turns"], ["r-fail", "tool_errors"],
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
  const card = CARDS.find((c) => c.id === "t-spread") as { detail?: (v: View, metric: string, tau: string) => string | undefined; upright?: (v: View, c: { scope: string; metric: string; tau: string }, fit: typeof wide) => { opt: Option } };
  expect(card.detail?.(v, "wall_seconds", "0.5")).toMatch(/median.*quartiles.*fastest and slowest/i);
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

it("keeps one-decimal compact minutes (1.5m) for 90s at a 40 px slot instead of rounding up to 2m", () => {
  const [a] = stored.configurations;
  const v = patched({});
  const narrow = (n: number, chars: number[]) => rowFit(n, 40 * n + 16, { ringed: false, chars });
  const built = ranked(v, [{ config: a.key, value: 90 }], "wall_seconds", { unit: "seconds", upright: narrow });
  const [series] = built.opt.series as { label: { formatter: (p: { value: number }) => string } }[];
  expect(series.label.formatter({ value: 90 })).toBe("1.5m");
  expect(series.label.formatter({ value: 120 })).toBe("2m");
});

it("compacts large reward counts, token rates, and ratios to fit a 40 px upright slot", () => {
  const [a] = stored.configurations;
  const v = patched({});
  const narrow = (n: number, chars: number[]) => rowFit(n, 40 * n + 16, { ringed: false, chars });
  const labelOf = (unit: string, value: number) => {
    const built = ranked(v, [{ config: a.key, value }], "reward", { unit, upright: narrow });
    return (built.opt.series as { label: { formatter: (p: { value: number }) => string } }[])[0].label.formatter({ value });
  };
  expect(labelOf("reward", 125000)).toBe("125K");
  expect(labelOf("tokens_per_second", 125000)).toBe("125K");
  expect(labelOf("ratio", 12500)).toBe("13K×");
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
    const expectedH = Math.ceil(26 + 200 + 10 + Math.cos(lean) * (expectedPx + 6 + 9) + Math.sin(lean) * 7 + 13);
    const expectedLean = Math.max(0, Math.ceil(Math.sin(lean) * (expectedPx + 6 + 9) + Math.cos(lean) * 7 - 64 * 0.5 - 8));
    expect(fonts.some((f) => f.startsWith("600 12px "))).toBe(true);
    expect(fonts.some((f) => f.startsWith("400 10.5px "))).toBe(true);
    expect(built.h).toBe(expectedH);
    expect(built.fit?.lean).toBe(expectedLean);
  } finally {
    spy.mockRestore();
  }
});

it("measures upright bar value labels with the label's own monospace font rather than the body font", () => {
  const [a] = stored.configurations;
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
    const built = ranked(v, [{ config: a.key, value: 12.3 }], "cost_usd", { unit: "usd", upright: narrow });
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
