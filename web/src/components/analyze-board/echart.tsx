"use client";

import { BarChart, BoxplotChart, CustomChart, HeatmapChart, LineChart, ScatterChart } from "echarts/charts";
import { DataZoomComponent, GraphicComponent, GridComponent, LegendComponent, MarkLineComponent, TooltipComponent, VisualMapComponent } from "echarts/components";
import * as echarts from "echarts/core";
import { LabelLayout } from "echarts/features";
import { CanvasRenderer } from "echarts/renderers";
import { useEffect, useRef, useState } from "react";
import type { Built } from "./board-charts";

echarts.use([BarChart, BoxplotChart, CustomChart, HeatmapChart, LineChart, ScatterChart, DataZoomComponent, GraphicComponent, GridComponent,
  LegendComponent, MarkLineComponent, TooltipComponent, VisualMapComponent, LabelLayout, CanvasRenderer]);

/** Every mounted chart on the board, so hovering a configuration in one highlights it in all. */
export type ChartHub = Set<echarts.ECharts>;

interface EventParams { componentType?: string; value?: unknown; data?: unknown; seriesId?: string }

/** One lazily mounted chart: initialised when it nears the viewport, redrawn when *built* changes;
    clicking a configuration's mark or name calls *onPick* with its key, hovering it highlights it by *labelOf*. */
export function EChart({ built, hub, configOf, labelOf, onPick, label }: {
  built: Built; hub: ChartHub; configOf: (name: string | undefined, seriesId: string | undefined, cfg: string | undefined) => string | null;
  labelOf: (key: string) => string; onPick: (key: string) => void; label: string;
}) {
  const box = useRef<HTMLDivElement>(null);
  const chart = useRef<echarts.ECharts | null>(null);
  // Without IntersectionObserver (tests, old browsers) every chart mounts at once.
  const [visible, setVisible] = useState(() => typeof IntersectionObserver === "undefined");
  const pick = useRef(onPick);
  const resolve = useRef(configOf);
  const named = useRef(labelOf);
  useEffect(() => { pick.current = onPick; resolve.current = configOf; named.current = labelOf; });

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
    /** The configuration a chart event names: an axis label, its point's `cfg` or its series id. */
    const keyOf = (p: EventParams) => {
      const name = p.componentType === "xAxis" || p.componentType === "yAxis" ? String(p.value) : undefined;
      return resolve.current(name, p.seriesId, (p.data as { cfg?: string } | undefined)?.cfg);
    };
    /** Run *fn* on every other chart in this sector's hub. */
    const others = (fn: (c: echarts.ECharts) => void) => { for (const c of hub) if (c !== instance) fn(c); };
    instance.on("click", (p) => { const key = keyOf(p as EventParams); if (key) pick.current(key); });
    // A point's own name can be its task or x value, so the configuration is named from its key.
    instance.on("mouseover", (p) => {
      const key = keyOf(p as EventParams);
      if (!key) return;
      const name = named.current(key);
      others((c) => {
        c.dispatchAction({ type: "downplay" });
        for (const target of [{ name }, { seriesName: name }, { seriesId: key }]) c.dispatchAction({ type: "highlight", ...target });
      });
    });
    instance.on("mouseout", () => others((c) => c.dispatchAction({ type: "downplay" })));
    const ro = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(() => instance.resize());
    ro?.observe(el);
    return () => { ro?.disconnect(); hub.delete(instance); instance.dispose(); chart.current = null; };
  }, [visible, hub]);

  useEffect(() => {
    const instance = chart.current;
    if (!instance) return;
    instance.resize();
    instance.setOption(built.opt as echarts.EChartsCoreOption, { notMerge: true });
  }, [built, visible]);

  return <div ref={box} role="img" aria-label={label} style={{ height: built.h }} className="w-full" />;
}
