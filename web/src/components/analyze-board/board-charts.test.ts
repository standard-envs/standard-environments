import { expect, it } from "vitest";
import { boardSchema } from "@/data/analyze-board";
import { buildModel } from "./board-model";
import { ranked, taskGrid, type Option, type View } from "./board-charts";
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
