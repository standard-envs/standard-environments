"use client";

import { BarChart, BoxplotChart, CustomChart, HeatmapChart, LineChart, PieChart, ScatterChart } from "echarts/charts";
import { AriaComponent, DataZoomComponent, GraphicComponent, GridComponent, LegendComponent, MarkLineComponent, TooltipComponent, VisualMapComponent } from "echarts/components";
import * as echarts from "echarts/core";
import { LabelLayout } from "echarts/features";
import { CanvasRenderer } from "echarts/renderers";
import { useEffect, useRef, useState } from "react";
import type { Built } from "./board-charts";

echarts.use([BarChart, BoxplotChart, CustomChart, HeatmapChart, LineChart, PieChart, ScatterChart, AriaComponent, DataZoomComponent, GraphicComponent, GridComponent,
  LegendComponent, MarkLineComponent, TooltipComponent, VisualMapComponent, LabelLayout, CanvasRenderer]);

/** Every mounted chart on the board, so hovering a run group in one highlights it in all. */
export type ChartHub = Set<echarts.ECharts>;

interface EventParams { componentType?: string; value?: unknown; data?: unknown; seriesId?: string }

/** One lazily mounted chart: initialised when it nears the viewport, redrawn when *built* changes;
    clicking a run group's mark or name calls *onPick* with its key, hovering it highlights it by *labelOf* and calls *onHover*.
    *highlight* names a point of the first series to hold highlighted, or null for none. */
export function EChart({ built, hub, configOf, labelOf, onPick, onHover, highlight, label }: {
  built: Built; hub: ChartHub; configOf: (name: string | undefined, seriesId: string | undefined, cfg: string | undefined) => string | null;
  labelOf: (key: string) => string; onPick: (key: string) => void; onHover?: (key: string | null) => void; highlight?: number | null; label: string;
}) {
  const box = useRef<HTMLDivElement>(null);
  const chart = useRef<echarts.ECharts | null>(null);
  // Without IntersectionObserver (tests, old browsers) every chart mounts at once.
  const [visible, setVisible] = useState(() => typeof IntersectionObserver === "undefined");
  const pick = useRef(onPick);
  const hover = useRef(onHover);
  const resolve = useRef(configOf);
  const named = useRef(labelOf);
  const series = useRef(built.opt.series);
  useEffect(() => { pick.current = onPick; hover.current = onHover; resolve.current = configOf; named.current = labelOf; series.current = built.opt.series; });

  useEffect(() => {
    const el = box.current;
    if (!el || visible) return;
    const io = new IntersectionObserver((entries) => { if (entries.some((e) => e.isIntersecting)) setVisible(true); }, { rootMargin: "400px 0px" });
    io.observe(el);
    return () => io.disconnect();
  }, [visible]);

  useEffect(() => {
    const el = box.current;
    if (!el || !visible) return;
    const instance = echarts.init(el, null, { renderer: "canvas" });
    chart.current = instance;
    hub.add(instance);
    /** The run group a chart event names: an axis label, its point's `cfg` or its series id. */
    const keyOf = (p: EventParams) => {
      const name = p.componentType === "xAxis" || p.componentType === "yAxis" ? String(p.value) : undefined;
      return resolve.current(name, p.seriesId, (p.data as { cfg?: string } | undefined)?.cfg);
    };
    /** Run *fn* on every other chart in the board's hub, in every sector. */
    const others = (fn: (c: echarts.ECharts) => void) => { for (const c of hub) if (c !== instance) fn(c); };
    instance.on("click", (p) => { const key = keyOf(p as EventParams); if (key) pick.current(key); });
    // A legend click fires no click event: a run group's line, known by its series id, picks it and stays drawn; any other
    // entry toggles as ECharts does, so a part named like a run group never picks one.
    instance.on("legendselectchanged", (p) => {
      const { name } = p as { name: string };
      const same = ([] as { id?: unknown; name?: unknown }[]).concat((series.current as never) ?? []).filter((x) => x.name === name);
      const key = same.map((x) => (typeof x.id === "string" ? resolve.current(undefined, x.id, undefined) : null)).find(Boolean) ?? null;
      if (!key) return;
      instance.dispatchAction({ type: "legendSelect", name });
      pick.current(key);
    });
    // A point's own name can be its task or x value, so the run group is named from its key.
    instance.on("mouseover", (p) => {
      const key = keyOf(p as EventParams);
      if (!key) return;
      hover.current?.(key);
      const name = named.current(key);
      others((c) => {
        c.dispatchAction({ type: "downplay" });
        for (const target of [{ name }, { seriesName: name }, { seriesId: key }]) c.dispatchAction({ type: "highlight", ...target });
      });
    });
    instance.on("mouseout", () => { hover.current?.(null); others((c) => c.dispatchAction({ type: "downplay" })); });
    const ro = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(() => instance.resize());
    ro?.observe(el);
    return () => { ro?.disconnect(); hub.delete(instance); instance.dispose(); chart.current = null; };
  }, [visible, hub]);

  useEffect(() => {
    const instance = chart.current;
    if (!instance) return;
    instance.resize();
    // Screen readers get the chart's data under its title, or the reason it has none.
    const aria = { enabled: true, decal: { show: false }, label: built.empty ? { enabled: true, description: `${label}. ${built.empty}` } : { enabled: true, general: { withoutTitle: `${label}. ` } } };
    instance.setOption({ ...built.opt, aria } as echarts.EChartsCoreOption, { notMerge: true });
  }, [built, visible, label]);

  // Runs after the option is set, since a new option clears ECharts' highlight, and once the lazy chart starts.
  useEffect(() => {
    const instance = chart.current;
    if (!instance || highlight === undefined) return;
    instance.dispatchAction({ type: "downplay", seriesIndex: 0 });
    if (highlight !== null) instance.dispatchAction({ type: "highlight", seriesIndex: 0, dataIndex: highlight });
  }, [highlight, built, visible]);

  // A chart that asks more width than its card has scrolls sideways in its own frame, so the page never does.
  return <div className={built.w ? "overflow-x-auto" : ""}>
    <div ref={box} role="img" aria-label={label} style={{ height: built.h, minWidth: built.w }} className="w-full" /></div>;
}
