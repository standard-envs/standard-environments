import { cleanup, render } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { type ChartHub, EChart } from "./echart";

// A stand-in for each chart ECharts would draw: its handlers and the actions sent to it.
const charts = vi.hoisted(() => [] as { on: Record<string, (p: unknown) => void>; dispatchAction: ReturnType<typeof vi.fn> }[]);
vi.mock("echarts/core", () => ({
  use: () => undefined,
  init: () => {
    const chart = { on: {} as Record<string, (p: unknown) => void>, dispatchAction: vi.fn() };
    charts.push(chart);
    return { ...chart, on: (event: string, fn: (p: unknown) => void) => { chart.on[event] = fn; }, setOption: () => undefined, resize: () => undefined, dispose: () => undefined };
  },
}));

afterEach(() => { cleanup(); charts.length = 0; });

it("highlights the hovered configuration on the other charts, not the task it was hovered on", () => {
  const hub: ChartHub = new Set();
  const props = { built: { h: 100, opt: {} }, hub, onPick: () => undefined, label: "chart",
    configOf: (_name: string | undefined, seriesId: string | undefined) => (seriesId === "c0" ? "c0" : null), labelOf: (key: string) => `Model ${key}` };
  render(<><EChart {...props} /><EChart {...props} /></>);
  // A by-task line chart reports the task category as the point's name.
  charts[0].on.mouseover({ componentType: "series", seriesId: "c0", name: "org/task-a" });
  expect(charts[1].dispatchAction).toHaveBeenCalledWith({ type: "highlight", seriesName: "Model c0" });
  expect(charts[1].dispatchAction).toHaveBeenCalledWith({ type: "highlight", seriesId: "c0" });
  expect(charts[1].dispatchAction).not.toHaveBeenCalledWith({ type: "highlight", name: "org/task-a" });
});
