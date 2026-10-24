import { expect, it } from "vitest";
import { boardSchema } from "@/data/analyze-board";
import { buildModel } from "./board-model";
import { judgeDumbbell, linesByTask, metricRows, ranked, taskGrid, type Option, type View } from "./board-charts";
import stored from "./fixtures/stored-board.json";

const ATTACK = `<img src=x onerror="alert(1)">`;
const T = { ink: "#000", muted: "#666", rule: "#ccc", panel: "#fff", grey: "#999", dot: "#333", font: "sans-serif", mono: "monospace" };

/** The stored board with a model and a task named as markup, as a user could name them. */
function view(): View {
  const [task] = stored.tasks;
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
    { config: "gpt-6-luna|codex|high", recall: 0.6, judge: { reward: 0.5 } },
    { config: "gpt-6-luna|claude-code|high", recall: 0.4, judge: { reward: 0.3 } },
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
