import { expect, it } from "vitest";
import { boardSchema } from "@/data/analyze-board";
import { buildModel } from "./board-model";
import { CARDS, SECTORS } from "./board-cards";
import { curveLine, frontierScatter, headToHead, judgeDumbbell, linesByTask, metricRows, outcomes, ranked, taskCorr, taskGrid, taskQuality, type Option, type View } from "./board-charts";
import stored from "./fixtures/stored-board.json";

const ATTACK = `<img src=x onerror="alert(1)">`;
const T = { ink: "#000", muted: "#666", rule: "#ccc", panel: "#fff", grey: "#999", dot: "#333", font: "sans-serif", mono: "monospace" };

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

it("lists every stored task when no configuration is complete, so the task field is empty", () => {
  const { m } = patched({ task_field: [] });
  expect(m.tasks).toEqual(stored.tasks.map((t) => t.task).sort());
});

it("shows a task's name, and org/name only where two orgs' tasks share the name", () => {
  const [a, b, c] = stored.tasks;
  const twin = { ...b, org: "other-org", name: a.name, task: `other-org/${a.name}` };
  const { m } = patched({ tasks: [a, twin, c] });
  expect([a, twin, c].map((t) => m.taskShort(t.task))).toEqual([a.task, twin.task, c.name]);
});

it("names a judged configuration's agent where two share a model and effort", () => {
  const v = patched({});
  const judge = { recall_key: "weighted_recall", criteria: {}, configs: [
    { config: "gpt-6-luna|codex|high", recall: { reward: 0.6 }, judge: { reward: 0.5 } },
    { config: "gpt-6-luna|claude-code|high", recall: { reward: 0.4 }, judge: { reward: 0.3 } },
  ] };
  const names = (judgeDumbbell(v, judge, "reward").opt.yAxis as { data: string[] }).data;
  expect(new Set(names).size).toBe(2);
  expect(names.every((n) => n.includes("·"))).toBe(true);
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

it("draws a group of incomplete configurations task by task, without the field's bands", () => {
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

it("names a zero waiting time on the time frontier by its time, not as a $0 cost", () => {
  const v = patched({ frontier: stored.frontier.map((r) => (r.config === "c0" ? { ...r, wall: 0, time_frontier: false } : r)) });
  const built = frontierScatter(v, "wall", "time_frontier", { scope: "all", unit: "seconds", xName: "Median wall time per trial (log)" });
  expect(built.skipped).toEqual([{ config: "c0", value: 0, why: "0 s" }]);
});

it("says no task correlation is defined when every stored correlation is blank", () => {
  const tasks = stored.tasks.map((t) => t.task);
  const v = patched({ stats: { ...stored.stats, task_corr: tasks.flatMap((a) => tasks.map((b) => ({ a, b, r: null }))) } });
  const { graphic } = taskCorr(v).opt as { graphic?: { style: { text: string } } };
  expect(graphic?.style.text).toContain("no correlation is defined");
});

it("lets a negative fraction, such as an ICC below zero, reach past the axis origin", () => {
  const v = patched({});
  const [first, ...rest] = v.m.ids;
  const built = ranked(v, [{ config: first, value: -0.3 }, ...rest.map((config) => ({ config, value: 0.4 }))], "reward", { unit: "fraction" });
  expect((built.opt.xAxis as { min?: number }).min ?? -Infinity).toBeLessThanOrEqual(-0.3);
});

it("leaves the coverage curve's thresholds their fractional ticks", () => {
  const card = CARDS.find((c) => c.id === "q-cover")!;
  const axis = card.build!(patched({}), { scope: "all", metric: "", tau: "0.5" }, null).opt.xAxis as { minInterval?: number };
  expect(axis.minInterval).toBeUndefined();
});

it("names the saturated tasks no discrimination is defined for", () => {
  const [a, b] = stored.tasks.map((t) => t.task);
  const rows = [{ task: a, field_mean: 0.5, spread: 0.1, discrimination: 0.4, saturated: false }, { task: b, field_mean: 1, spread: 0, discrimination: null, saturated: true }];
  const v = patched({ stats: { ...stored.stats, tasks: rows } });
  expect(taskQuality(v).note).toContain(v.m.taskShort(b));
  const { graphic } = taskQuality(patched({ stats: { ...stored.stats, tasks: [rows[1]] } })).opt as { graphic?: { style: { text: string } } };
  expect(graphic?.style.text).toContain("no task discriminates");
});

it("ranks every judge criterion the board stores, not only the known ones", () => {
  const [first] = stored.configurations;
  const config = stored.configs.find((c) => c.config === first.key)!;
  const v = patched({ configs: [...stored.configs, { ...config, key: "judge:custom_rubric", value: 0.7 }] });
  expect(CARDS.find((c) => c.id === "q-rank")!.list!(v, null)).toContain("judge:custom_rubric");
});

it("draws the weakest discriminating task at the top", () => {
  const rows = stored.tasks.map((t, i) => ({ task: t.task, field_mean: 0.5, spread: 0.1, discrimination: i / 10, saturated: false }));
  const axis = taskQuality(patched({ stats: { ...stored.stats, tasks: rows } })).opt.yAxis as { data: string[]; inverse?: boolean };
  expect(axis.inverse).toBe(true);
});

it("lets a judge pairing's dots select the board configuration of that identity", () => {
  const [first] = stored.configurations;
  const judge = { recall_key: "weighted_recall", criteria: {}, configs: [{ config: first.identity, recall: { reward: 0.6 }, judge: { reward: 0.5 } }] };
  const series = judgeDumbbell(patched({}), judge, "reward").opt.series as { data: { cfg?: string }[] }[];
  expect(series.slice(1).map((s) => s.data[0].cfg)).toEqual([first.key, first.key]);
});

it("says a reliability measure needs reruns only when a single-attempt configuration lacks it", () => {
  const card = CARDS.find((c) => c.id === "r-measures")!;
  expect(card.sub(patched({}), "cvar20", "0.5")).not.toMatch(/no value/);
  expect(card.sub(patched({}), "stable_share", "0.5")).toMatch(/no value/);
});

it("pairs a judge criterion with the key's recall on that criterion's own cases", () => {
  const [first] = stored.configurations;
  const judge = { recall_key: "weighted_recall", criteria: {}, configs: [
    { config: first.identity, recall: { "judge:a": 0.9, "judge:b": 0.1 }, judge: { "judge:a": 0.8, "judge:b": 0.2 } }] };
  const series = judgeDumbbell(patched({}), judge, "judge:b").opt.series as { data: { value: number[] }[] }[];
  expect(series[2].data[0].value[0]).toBe(0.1);
});

it("draws every reviewer whose findings the board stores", () => {
  const [first] = stored.configurations;
  const keys = ["reward:architecture/findings", "reward:performance/findings"];
  const config = stored.configs.find((c) => c.config === first.key)!;
  // As the API stores them: the dimensions reach the value rows, never the registry list.
  const v = patched({ configs: [...stored.configs, ...keys.map((key) => ({ ...config, key, value: 1 }))] });
  const card = CARDS.find((c) => c.id === "q-findings")!;
  expect(card.show!(v, null)).toBe(true);
  const series = card.build!(v, { scope: "all", metric: "", tau: "0.5" }, null).opt.series as { name: string }[];
  expect(series.map((s) => s.name)).toEqual(["architecture", "performance"]);
});

it("names its configuration on every point of a curve, the dashed pass^k line included", () => {
  const v = patched({});
  const [id] = v.m.ids;
  for (const dashed of [false, true]) {
    const { data } = curveLine(v, id, "label", [[1, 0.5], [2, 0.75]], dashed) as { data: { cfg?: string }[] };
    expect(data.map((point) => point.cfg)).toEqual([id, id]);
  }
});

it("says why a lineup of several configurations has no head-to-head gaps", () => {
  const v = patched({ stats: { ...stored.stats, pairs: [] } });
  expect(v.lineup.length).toBeGreaterThan(1);
  const { graphic } = headToHead(v).opt as { graphic?: { style: { text: string } } };
  expect(graphic?.style.text).toContain("shares fewer than two tasks");
});


it("says one configuration's rerun range covers only the tasks it ran more than once", () => {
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

it("leaves a judge row that pools several lineup configurations uncoloured", () => {
  const v = patched({ configurations: stored.configurations.map((c) => ({ ...c, identity: "model-a|codex|high" })) });
  const judge = { recall_key: "weighted_recall", criteria: {}, configs: [{ config: "model-a|codex|high", recall: { reward: 0.6 }, judge: { reward: 0.5 } }] };
  const [connector] = judgeDumbbell(v, judge, "reward").opt.series as { renderItem: (p: unknown, api: unknown) => { style: { stroke: string } } }[];
  const api = { value: () => 0, coord: () => [0, 0], size: () => [0, 10] };
  expect(connector.renderItem({ dataIndex: 0 }, api).style.stroke).toBe(T.grey);
});

it("names two judged models that shorten alike apart by their full names", () => {
  const judge = { recall_key: "weighted_recall", criteria: {}, configs: [
    { config: "gpt-4o|codex|high", recall: { reward: 0.6 }, judge: { reward: 0.5 } },
    { config: "claude-4o|codex|high", recall: { reward: 0.4 }, judge: { reward: 0.3 } },
  ] };
  const names = (judgeDumbbell(patched({}), judge, "reward").opt.yAxis as { data: string[] }).data;
  expect(names.some((n) => n.includes("gpt-4o"))).toBe(true);
  expect(names.some((n) => n.includes("claude-4o"))).toBe(true);
});

it("says a ranking of a measure with no better direction orders by size alone", () => {
  const v = patched({});
  for (const id of ["q-rank", "c-rank", "b-rank"]) {
    const card = CARDS.find((c) => c.id === id)!;
    expect(card.sub(v, "submitted_findings", "0.5")).toContain("Neither direction is better");
    expect(card.sub(v, "reward", "0.5")).not.toContain("Neither direction is better");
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

it("counts an unscored attempt in the outcome stack as its own segment", () => {
  const [first] = stored.configurations;
  const v = patched({ outcomes: [...stored.outcomes, { config: first.key, outcome_class: "unscored", fclass: "", no_answer: false, trials: 2, tasks: 1 }] });
  const series = outcomes(v, "all").opt.series as { name: string; data: (number | null | { value: number | null })[] }[];
  const unscored = series.find((s) => s.name === "Unscored");
  expect(unscored).toBeDefined();
});
