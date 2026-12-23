import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { empty, rowFit, type View } from "./chart-primitives";
import { type ChartHub, EChart } from "./echart";
import { LaterLine } from "./later-values";

// A stand-in for each chart ECharts would draw: its handlers and the actions sent to it.
const charts = vi.hoisted(() => [] as { on: Record<string, (p: unknown) => void>; dispatchAction: ReturnType<typeof vi.fn>; setOption: ReturnType<typeof vi.fn> }[]);
vi.mock("echarts/core", () => ({
  use: () => undefined,
  init: () => {
    const chart = { on: {} as Record<string, (p: unknown) => void>, dispatchAction: vi.fn(), setOption: vi.fn() };
    charts.push(chart);
    return { ...chart, on: (event: string, fn: (p: unknown) => void) => { chart.on[event] = fn; }, resize: () => undefined, dispose: () => undefined };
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

it("highlights the point its owner names once the chart starts, and again after each redraw, and lets it go", () => {
  const props = { hub: new Set() as ChartHub, onPick: () => undefined, label: "ring", configOf: () => null, labelOf: (key: string) => key };
  const { rerender } = render(<EChart {...props} built={{ h: 100, opt: {} }} highlight={2} />);
  expect(charts[0].dispatchAction).toHaveBeenLastCalledWith({ type: "highlight", seriesIndex: 0, dataIndex: 2 });
  charts[0].dispatchAction.mockClear();
  // A new option clears ECharts' highlight, so the same point is lit again.
  rerender(<EChart {...props} built={{ h: 100, opt: { series: [] } }} highlight={2} />);
  expect(charts[0].dispatchAction).toHaveBeenLastCalledWith({ type: "highlight", seriesIndex: 0, dataIndex: 2 });
  rerender(<EChart {...props} built={{ h: 100, opt: { series: [] } }} highlight={null} />);
  expect(charts[0].dispatchAction).toHaveBeenLastCalledWith({ type: "downplay", seriesIndex: 0 });
});

it("shows the hover card of the point its owner names, as a pointer would, and hides it once the owner names none", () => {
  const props = { hub: new Set<never>(), onPick: () => undefined, label: "ring", configOf: () => null, labelOf: (key: string) => key };
  const { rerender } = render(<EChart {...props} built={{ h: 100, opt: {} }} tip={3} />);
  expect(charts[0].dispatchAction).toHaveBeenLastCalledWith({ type: "showTip", seriesIndex: 0, dataIndex: 3 });
  rerender(<EChart {...props} built={{ h: 100, opt: {} }} tip={null} />);
  expect(charts[0].dispatchAction).toHaveBeenLastCalledWith({ type: "hideTip" });
});

it("holds a highlight named before a lazy chart starts and lights it once the chart nears the viewport", () => {
  let intersect: (entries: { isIntersecting: boolean }[]) => void = () => undefined;
  vi.stubGlobal("IntersectionObserver", class {
    /** Keep the callback so the test decides when the chart comes into view. */
    constructor(fn: typeof intersect) { intersect = fn; }
    /** Watch nothing; the test calls the callback itself. */
    observe() {}
    /** Stop watching. */
    disconnect() {}
  });
  try {
    render(<EChart built={{ h: 100, opt: {} }} hub={new Set()} onPick={() => undefined} label="ring" configOf={() => null} labelOf={(key) => key} highlight={2} />);
    expect(charts).toHaveLength(0);
    act(() => intersect([{ isIntersecting: true }]));
    expect(charts[0].dispatchAction).toHaveBeenLastCalledWith({ type: "highlight", seriesIndex: 0, dataIndex: 2 });
  } finally {
    vi.unstubAllGlobals();
  }
});

it("watches from the box the page scrolls in, so its margin reaches past that box, not from the frame that scrolls a wide chart sideways", () => {
  const roots: unknown[] = [];
  vi.stubGlobal("IntersectionObserver", class {
    /** Note the box it watches from. */
    constructor(_seen: unknown, options: IntersectionObserverInit) { roots.push((options.root as HTMLElement | null)?.dataset.testid ?? null); }
    /** Watch nothing. */
    observe() {}
    /** Stop watching. */
    disconnect() {}
  });
  // A sideways frame computes to `overflow-y: auto` too, but its content is no taller than it.
  vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockImplementation(function (this: HTMLElement) { return this.dataset.testid ? 5000 : 100; });
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(100);
  const chart = (w?: number) => <EChart built={{ h: 100, w, opt: {} }} hub={new Set()} onPick={() => undefined} label="bars" configOf={() => null} labelOf={(key) => key} />;
  try {
    render(<div data-testid="clipped" style={{ overflowY: "clip" }}><div data-testid="page" style={{ overflowY: "auto" }}><div style={{ overflowY: "auto" }}>{chart(480)}</div></div></div>);
    render(chart());
    expect(roots).toEqual(["page", null]);
  } finally {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});

it("asks for the task values a whole screen ahead, since they have to travel, and starts a chart 400 px ahead", () => {
  const margins: unknown[] = [];
  vi.stubGlobal("IntersectionObserver", class {
    /** Note how far past its box it looks. */
    constructor(_seen: unknown, options: IntersectionObserverInit) { margins.push(options.rootMargin); }
    /** Watch nothing. */
    observe() {}
    /** Stop watching. */
    disconnect() {}
  });
  // A tall, narrow screen: the margin is its height, not its width.
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(900);
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(300);
  try {
    render(<><LaterLine name="task values" /><EChart built={{ h: 100, opt: {} }} hub={new Set()} onPick={() => undefined} label="bars" configOf={() => null} labelOf={(key) => key} /></>);
    expect(margins).toEqual(["900px 0px", "400px 0px"]);
  } finally { vi.restoreAllMocks(); vi.unstubAllGlobals(); }
});

it("draws a chart that names its width at exactly that width, in a frame that scrolls it sideways when the card is narrower", () => {
  const props = { hub: new Set() as ChartHub, onPick: () => undefined, label: "bars", configOf: () => null, labelOf: (key: string) => key };
  render(<EChart {...props} built={{ h: 100, w: 480, opt: {} }} />);
  const chart = screen.getByRole("img", { name: "bars" });
  // Not stretched to a wider card, so bars keep their gap instead of spreading.
  expect([chart.style.width, chart.style.minWidth, chart.className]).toEqual(["480px", "", ""]);
  expect(chart.parentElement!.className).toBe("overflow-x-auto");
  cleanup();
  render(<EChart {...props} built={{ h: 100, opt: {} }} />);
  expect(screen.getByRole("img", { name: "bars" }).parentElement!.className).toBe("");
});

it("clips a sized chart's frame only when its fit scrolls, so a hover card wider than one bar shows whole", () => {
  const props = { hub: new Set() as ChartHub, onPick: () => undefined, label: "bars", configOf: () => null, labelOf: (key: string) => key };
  const fits = rowFit(1, 1440);
  render(<EChart {...props} built={{ h: 100, w: fits.chart, fit: fits, opt: {} }} />);
  expect(screen.getByRole("img", { name: "bars" }).parentElement!.className).toBe("");
  cleanup();
  const scrolls = rowFit(30, 390);
  render(<EChart {...props} built={{ h: 100, w: scrolls.chart, fit: scrolls, opt: {} }} />);
  expect(screen.getByRole("img", { name: "bars" }).parentElement!.className).toBe("overflow-x-auto");
});

it("shows the hover card its owner named again after a redraw, which clears ECharts' own", () => {
  const props = { hub: new Set<never>(), onPick: () => undefined, label: "ring", configOf: () => null, labelOf: (key: string) => key };
  const { rerender } = render(<EChart {...props} built={{ h: 100, opt: {} }} tip={3} />);
  charts[0].dispatchAction.mockClear();
  rerender(<EChart {...props} built={{ h: 100, opt: { series: [] } }} tip={3} />);
  expect(charts[0].dispatchAction).toHaveBeenLastCalledWith({ type: "showTip", seriesIndex: 0, dataIndex: 3 });
});

it("holds a hover card named before a lazy chart starts and shows it once the chart nears the viewport", () => {
  let intersect: (entries: { isIntersecting: boolean }[]) => void = () => undefined;
  vi.stubGlobal("IntersectionObserver", class {
    /** Keep the callback so the test decides when the chart comes into view. */
    constructor(fn: typeof intersect) { intersect = fn; }
    /** Watch nothing; the test calls the callback itself. */
    observe() {}
    /** Stop watching. */
    disconnect() {}
  });
  try {
    render(<EChart built={{ h: 100, opt: {} }} hub={new Set()} onPick={() => undefined} label="ring" configOf={() => null} labelOf={(key) => key} tip={4} />);
    expect(charts).toHaveLength(0);
    act(() => intersect([{ isIntersecting: true }]));
    expect(charts[0].dispatchAction).toHaveBeenLastCalledWith({ type: "showTip", seriesIndex: 0, dataIndex: 4 });
  } finally {
    vi.unstubAllGlobals();
  }
});

it("lays a chart out for its own width, and draws it as given again once the card is wide", () => {
  let width = 324;
  const observers: (() => void)[] = [];
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockImplementation(() => width);
  vi.stubGlobal("ResizeObserver", class {
    /** Keep the callback so the test decides when the card changes width. */
    constructor(fn: () => void) { observers.push(fn); }
    /** Watch nothing; the test calls the callback itself. */
    observe() {}
    /** Stop watching. */
    disconnect() {}
  });
  try {
    const built = { h: 100, opt: { textStyle: { fontFamily: "sans-serif" }, grid: { top: 10, bottom: 10, right: 100 }, xAxis: { type: "value" },
      yAxis: { type: "category", inverse: true, data: ["A"] }, series: [{ type: "bar", data: [1] }] } };
    render(<EChart built={built} hub={new Set()} onPick={() => undefined} label="rows" configOf={() => null} labelOf={(key) => key} />);
    /** The grid the chart was last drawn with. */
    const grid = () => (charts[0].setOption.mock.calls.at(-1)![0] as { grid: object }).grid;
    expect(grid()).toMatchObject({ left: 8, right: 12 });
    expect(screen.getByRole("img", { name: "rows" }).style.height).toBe("77px");
    width = 662;
    act(() => observers.forEach((fn) => fn()));
    expect(grid()).toEqual(built.opt.grid);
    expect(screen.getByRole("img", { name: "rows" }).style.height).toBe("100px");
  } finally {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  }
});

it("gives screen readers each chart's data, or the reason it has none, under its title", () => {
  const props = { hub: new Set() as ChartHub, onPick: () => undefined, configOf: () => null, labelOf: (key: string) => key };
  render(<><EChart {...props} label="By task" built={{ h: 100, opt: { series: [] } }} />
    <EChart {...props} label="Every task" built={{ h: 100, opt: {}, empty: "No graded trials in this group" }} /></>);
  /** The aria option a chart was last drawn with. */
  const aria = (i: number) => (charts[i].setOption.mock.calls.at(-1)![0] as { aria: { enabled: boolean; label: { general?: { withoutTitle: string } } } }).aria;
  expect(aria(0).enabled).toBe(true);
  expect(aria(0).label.general?.withoutTitle).toMatch(/^By task/);
  expect(screen.getByRole("img", { name: "Every task. No graded trials in this group" })).toBeTruthy();
});

// Review finding (PR 4358, assert the wrap) does not hold: jsdom has no layout, so no line breaks here;
// the browser run measures it.
it("says why a chart has nothing to draw in page text, and draws no chart", () => {
  const why = "None of these run groups reran every task. Run groups that did: Sonnet 5.5 high, Luna 6 high";
  const v = { m: { d: { group: { kind: "run" } } }, T: { ink: "#000", muted: "#666", rule: "#ccc", panel: "#fff", font: "sans-serif" } } as unknown as View;
  render(<EChart built={empty(v, why)} hub={new Set()} onPick={() => undefined} label="pass@k" configOf={() => null} labelOf={(key) => key} />);
  expect(screen.getByRole("img", { name: `pass@k. ${why}` }).textContent).toBe(why);
  expect(charts).toHaveLength(0);
});

it("drops its chart while it has nothing to draw, and starts a fresh one when it has again", () => {
  const props = { hub: new Set() as ChartHub, onPick: () => undefined, label: "bars", configOf: () => null, labelOf: (key: string) => key };
  const { rerender } = render(<EChart {...props} built={{ h: 100, opt: {} }} />);
  rerender(<EChart {...props} built={{ h: 100, opt: {}, empty: "Add a run group" }} />);
  expect(props.hub.size).toBe(0);
  rerender(<EChart {...props} built={{ h: 100, opt: { series: [] } }} />);
  expect(props.hub.size).toBe(1);
  expect(charts).toHaveLength(2);
  expect(charts[1].setOption.mock.calls.at(-1)![0]).toMatchObject({ series: [] });
});

it("picks a run group named in a legend, as its line and axis names do, and keeps its line drawn", () => {
  const picked: string[] = [];
  render(<EChart built={{ h: 100, opt: { series: [{ type: "line", id: "c0", name: "Model c0" }, { type: "bar", name: "Cached input" }] } }} hub={new Set()}
    onPick={(key) => picked.push(key)} label="By task" configOf={(name, seriesId) => (name === "Model c0" || seriesId === "c0" ? "c0" : null)} labelOf={(key) => `Model ${key}`} />);
  charts[0].on.legendselectchanged({ name: "Model c0", selected: { "Model c0": false } });
  expect(picked).toEqual(["c0"]);
  expect(charts[0].dispatchAction).toHaveBeenCalledWith({ type: "legendSelect", name: "Model c0" });
  // A legend of parts, not run groups, keeps ECharts' own toggle.
  charts[0].on.legendselectchanged({ name: "Cached input", selected: {} });
  expect(picked).toEqual(["c0"]);
});

it("picks the run group whose line shares its legend name with a helper series", () => {
  const picked: string[] = [];
  const opt = { series: [{ type: "line", name: "Field median" }, { type: "line", id: "c0", name: "Field median" }] };
  render(<EChart built={{ h: 100, opt }} hub={new Set()} onPick={(key) => picked.push(key)} label="By task"
    configOf={(_name, seriesId) => (seriesId === "c0" ? "c0" : null)} labelOf={(key) => `Model ${key}`} />);
  charts[0].on.legendselectchanged({ name: "Field median", selected: { "Field median": false } });
  expect(picked).toEqual(["c0"]);
});

it("toggles a legend part named like a run group, since only a run group's own line picks it", () => {
  const picked: string[] = [];
  const opt = { series: [{ type: "bar", name: "Read" }, { type: "line", id: "c0", name: "Model c0" }] };
  render(<EChart built={{ h: 100, opt }} hub={new Set()} onPick={(key) => picked.push(key)} label="Tool mix"
    configOf={(name, seriesId) => (name === "Read" || seriesId === "c0" ? "c0" : null)} labelOf={(key) => `Model ${key}`} />);
  charts[0].on.legendselectchanged({ name: "Read", selected: { Read: false } });
  expect(picked).toEqual([]);
  charts[0].on.legendselectchanged({ name: "Model c0", selected: { "Model c0": false } });
  expect(picked).toEqual(["c0"]);
});
